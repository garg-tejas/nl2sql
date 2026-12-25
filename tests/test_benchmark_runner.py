"""Benchmark harness tests on a miniature Spider-shaped dataset; no model or download."""

import json
import sqlite3
import zipfile

import pytest

from benchmarks.core import SpiderDataLoader
from benchmarks.core.results import wilson_interval
from benchmarks.download_spider import extract_databases
from benchmarks.evaluators.execution import ExecutionEvaluator, spider_style_match
from benchmarks.offline_eval import evaluate
from benchmarks.run_benchmark import build_parser
from benchmarks.spider_benchmark import RESULTS_DIR, PredictionStore, SpiderBenchmark
from pipeline.schema_check import build_schema_db
from utils.openai_client import LLMError

TABLES = [
    {
        "db_id": "shop",
        "table_names_original": ["customers", "order", "lines", "sqlite_sequence"],
        "column_names_original": [
            [-1, "*"], [0, "id"], [0, "name"], [1, "id"], [1, "customer_id"], [1, "unit price"],
            [2, "order_id"], [2, "n"], [3, "name"],
        ],
        "column_types": ["text", "number", "text", "number", "number", "number", "number", "number", "text"],
        "primary_keys": [1, 3, 6, 7],
        "foreign_keys": [[4, 1], [6, 3]],
    }
]
DEV = [
    {"db_id": "shop", "question": "How many customers?", "query": "SELECT count(*) FROM customers"},
    {"db_id": "shop", "question": "Customer names?", "query": "SELECT name FROM customers"},
    {"db_id": "shop", "question": "Order ids?", "query": 'SELECT T1.id FROM "order" AS T1'},
]


@pytest.fixture
def spider(tmp_path):
    (tmp_path / "dev.json").write_text(json.dumps(DEV))
    (tmp_path / "tables.json").write_text(json.dumps(TABLES))
    folder = tmp_path / "database" / "shop"
    folder.mkdir(parents=True)
    conn = sqlite3.connect(folder / "shop.sqlite")
    conn.executescript(
        """CREATE TABLE customers (id INTEGER, name TEXT);
        INSERT INTO customers VALUES (1, 'Ann'), (2, CAST(x'4A6F73E9' AS TEXT));  -- "José" in Latin-1
        CREATE TABLE "order" (id INTEGER, customer_id INTEGER, "unit price" REAL);
        INSERT INTO "order" VALUES (7, 1, 2.5);
        CREATE TABLE lines (order_id INTEGER, n INTEGER);"""
    )
    conn.close()
    return tmp_path


def run(spider, pipeline_func, **kwargs):
    benchmark = SpiderBenchmark(str(spider), pipeline_func)
    benchmark.enable_execution_eval(str(spider / "database"))
    return benchmark.run(n_samples=3, shuffle=False, verbose=False, save_results=False, **kwargs)


def answers(question, _schema):
    return next(sample["query"] for sample in DEV if sample["question"] == question)


def test_schema_text_keeps_keys_and_quotes_awkward_names(spider):
    loader = SpiderDataLoader(str(spider))
    assert loader.load()
    schema = loader.get_schema("shop")
    assert "PRIMARY KEY (order_id, n)" in schema
    assert "FOREIGN KEY (customer_id) REFERENCES customers(id)" in schema
    assert 'CREATE TABLE "order"' in schema and '"unit price"' in schema
    assert "sqlite_sequence" not in schema
    database = build_schema_db(schema)
    try:
        assert database.complete and database.tables == 3
    finally:
        database.close()


def test_failed_predictions_count_as_wrong_for_execution_accuracy(spider):
    def flaky(question, schema):
        if question == "Order ids?":
            raise ValueError("refused")
        return answers(question, schema)

    report = run(spider, flaky)
    assert report.error_count == 1
    assert report.execution_evaluated == 3
    assert report.execution_accuracy == pytest.approx(2 / 3)
    low, high = report.to_dict()["execution_accuracy_ci95"]
    assert low < 66.67 < high


def test_parallel_run_keeps_sample_order(spider):
    report = run(spider, answers, workers=3)
    assert [r.question for r in report.results] == [s["question"] for s in DEV]
    assert report.execution_accuracy == 1.0


def test_run_resumes_from_saved_predictions_and_retries_only_api_failures(spider, tmp_path):
    path = str(tmp_path / "predictions.jsonl")

    def rate_limited(question, schema):
        if question == "Order ids?":
            raise LLMError("Rate limit exceeded.")
        return answers(question, schema)

    assert run(spider, rate_limited, predictions_path=path, settings={"model": "a"}).error_count == 1
    asked = []
    report = run(spider, lambda q, s: asked.append(q) or answers(q, s), predictions_path=path, settings={"model": "a"})
    assert asked == ["Order ids?"] and report.execution_accuracy == 1.0
    with pytest.raises(ValueError, match="different settings"):
        run(spider, answers, predictions_path=path, settings={"model": "b"})


def test_prediction_after_an_interrupted_write_survives_the_next_resume(tmp_path):
    path = tmp_path / "predictions.jsonl"
    samples = [{"db_id": "d", "question": q} for q in ("q1", "q2", "q3")]
    PredictionStore(str(path), {}).add(samples[0], {"sql": "1"})
    with path.open("a") as f:
        f.write('{"db_id": "d", "quest')
    store = PredictionStore(str(path), {})
    store.add(samples[1], {"sql": "2"})
    store.add(samples[2], {"sql": "3"})
    resumed = PredictionStore(str(path), {})
    assert [resumed.get(s)["sql"] for s in samples] == ["1", "2", "3"]


def judged(spider, monkeypatch, reply):
    class Judge:
        def generate_text(self, *_, **__):
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr("benchmarks.evaluators.llm_judge.create_judge_client", Judge)
    # Parenthesised, so it is never an exact text match and has to be recognised as SQL.
    return run(spider, lambda q, s: f"({answers(q, s)})", use_llm_judge=True)


@pytest.mark.parametrize("reply", [LLMError("Rate limit exceeded."), "no idea", "[]", '{"is_equivalent": true}'])
def test_failed_judge_calls_are_counted_not_scored_as_wrong(spider, monkeypatch, reply):
    report = judged(spider, monkeypatch, reply)
    assert report.llm_judge_error_count == 3 and report.to_dict()["llm_judge_error_count"] == 3
    assert all(result.llm_judge_match is None for result in report.results)


def test_quoted_judge_values_are_read_as_what_they_say(spider, monkeypatch):
    report = judged(spider, monkeypatch, '{"is_equivalent": "false", "total_score": "3"}')
    assert report.llm_judge_accuracy == 0 and report.llm_judge_avg_score == 3
    assert report.valid_sql_rate == 1


def test_results_folder_does_not_depend_on_the_working_directory():
    assert RESULTS_DIR.is_absolute() and RESULTS_DIR.parts[-2:] == ("benchmarks", "results")


def test_spider_style_match_ignores_column_order_and_numeric_type():
    assert spider_style_match([(1, "a"), (2, "b")], [("b", 2.0), ("a", 1.0)], ordered=False)
    assert not spider_style_match([(1, "a"), (2, "b")], [("b", 1), ("a", 2)], ordered=False)
    assert not spider_style_match([(1, "a"), (2, "b")], [(2, "b"), (1, "a")], ordered=True)
    assert not spider_style_match([(1,)], [(1,), (1,)], ordered=False)
    assert not spider_style_match([(1,)], [(1, 1)], ordered=False)
    assert spider_style_match([], [], ordered=True)


def test_spider_style_match_requires_a_one_to_one_column_mapping():
    assert not spider_style_match([(1, 1, 2)], [(1, 2, 2)], ordered=False)
    assert spider_style_match([(1, 1, 2)], [(2, 1, 1)], ordered=False)


def test_databases_with_latin1_text_can_be_scored(spider):
    evaluator = ExecutionEvaluator(str(spider / "database"))
    assert evaluator.evaluate(DEV[1]["query"], DEV[1]["query"], "shop")[1] is True


def test_wilson_interval_matches_reference_values():
    assert wilson_interval(78, 100) == pytest.approx((0.6893, 0.8501), abs=1e-3)
    assert wilson_interval(0, 0) == (0.0, 0.0)
    assert wilson_interval(10, 10)[1] == 1.0


def test_documented_cli_flags_parse():
    args = build_parser().parse_args(
        "--num-samples 100 --llm-judge --execution --databases-dir benchmarks/spider/database".split()
    )
    assert args.samples == 100 and args.execution and args.llm_judge


def test_offline_evaluation_reports_false_alarms_and_detects_injected_faults(spider):
    report = evaluate(spider, spider / "database")
    assert report["schemas_fully_loaded"]["percent"] == 100
    assert all(check["count"] == 0 for check in report["false_alarms"]["dev"].values())
    faults = report["fault_detection_dev"]
    assert faults["unknown_table"]["percent"] == 100 and faults["unknown_table"]["total"] == 3
    assert faults["unknown_column"]["percent"] == 100
    assert report["execution_scorer_dev"]["gold_agrees_with_itself_after_formatting"]["percent"] == 100


def test_archive_extraction_takes_only_databases_and_stays_inside_the_folder(tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("spider_data/database/shop/shop.sqlite", "db")
        bundle.writestr("spider_data/database/../../escape.sqlite", "bad")
        bundle.writestr("spider_data/README.txt", "skip")
    out = tmp_path / "out"
    out.mkdir()
    extract_databases(archive, out)
    assert (out / "database/shop/shop.sqlite").read_text() == "db"
    assert not (tmp_path / "escape.sqlite").exists() and not (out / "README.txt").exists()
