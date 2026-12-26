#!/usr/bin/env python
"""Single prompt vs the pipeline, on the same Spider dev questions and the same model.

Arms:
  baseline    one call: the CREATE TABLE statements and the question
  pipeline    the app as shipped: one generation call, checks and corrections
  planned     the pipeline with a planning call first (off in the app)

Predictions are appended to a JSONL file per model, so a run resumes where it stopped.
Spend is read from the cost each response reports (Hugging Face router, OpenRouter) and the
run stops at --budget. Scores come from this repository's two scorers and, with
--official-eval, from Spider's own execution evaluator (a checkout of
https://github.com/taoyds/test-suite-sql-eval, keep_distinct off, one database per schema).

  ZAI_BASE_URL=https://router.huggingface.co/v1 ZAI_API_KEY=... \\
  uv run python benchmarks/compare_baseline.py --model <id> --out benchmarks/results/<name>.jsonl

A committed report can be rescored without a model: --score-only --model <id> --out <report>.json
"""

import argparse
import hashlib
import itertools
import json
import math
import random
import shutil
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ARMS = ("baseline", "pipeline", "planned")
BASELINE_PROMPT = """Database schema:
{schema}

Question: {question}

Write one SQL query that answers the question. Reply with only the SQL."""


class BudgetExceeded(BaseException):  # not an Exception: the pipeline must not swallow it
    pass


class Meter:
    """The app's client, plus token and cost accounting for the call made on this thread."""

    def __init__(self, budget: float, spent: float):
        from utils.openai_client import OpenAIClient

        self.client = OpenAIClient()
        self.local = threading.local()
        self.lock = threading.Lock()
        self.budget, self.spent = budget, spent
        create = self.client.client.chat.completions.create

        def metered(**kwargs):
            if self.spent >= self.budget:
                raise BudgetExceeded
            response = create(**kwargs)
            usage = response.usage
            cost = (usage.model_extra or {}).get("cost") if usage else None
            if cost is None:
                raise BudgetExceeded("the endpoint reports no cost, so the budget cannot be enforced")
            with self.lock:
                self.spent += cost
            total = self.local.usage
            total["calls"] += 1
            total["prompt_tokens"] += usage.prompt_tokens
            total["completion_tokens"] += usage.completion_tokens
            total["cost"] += cost
            total["truncated"] += response.choices[0].finish_reason == "length"
            return response

        self.client.client.chat.completions.create = metered

    def start(self):
        self.local.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "truncated": 0}


def predict(arm, sample, schema, meter, pipelines):
    """One question through one arm. Returns None if the API failed, so a rerun asks again."""
    from pipeline.sql_generator import extract_sql_from_response
    from utils.openai_client import LLMError

    meter.start()
    started = time.time()
    record = {"arm": arm, "index": sample["index"], "sql": "", "error": None, "corrections": 0}
    try:
        if arm == "baseline":
            prompt = BASELINE_PROMPT.format(schema=schema, question=sample["question"])
            record["sql"] = extract_sql_from_response(meter.client.generate_text(prompt))
        else:
            result = pipelines[arm].generate(sample["question"], schema, include_answer=False)
            if result.upstream_error:
                raise LLMError(result.error)
            record.update(sql=result.sql, corrections=result.corrections_made, error=result.error or None)
    except LLMError as exc:
        if "empty response" not in str(exc):  # an empty reply is the model's answer; anything else is transport
            print(f"  [{arm} {sample['index']}] {exc}", flush=True)
            return None
        record["error"] = str(exc)
    except ValueError as exc:
        record["error"] = str(exc)
    record.update(meter.local.usage, seconds=round(time.time() - started, 2))
    return record


def official_scorer(checkout: Path, databases: Path):
    """Spider's exec_eval, run on a throwaway copy of the databases."""
    sys.path.insert(0, str(checkout))
    from exec_eval import eval_exec_match

    scratch = Path(tempfile.mkdtemp(prefix="spider-db-"))

    def score(gold, predicted, db_id):
        from pipeline.sql_guard import check_read_only

        try:
            check_read_only(predicted)  # exec_eval opens databases read-write
        except ValueError:
            return False
        target = scratch / db_id
        if not target.exists():
            shutil.copytree(databases / db_id, target)
        try:
            return bool(eval_exec_match(
                db=str(target / f"{db_id}.sqlite"), p_str=predicted, g_str=gold,
                plug_value=False, keep_distinct=False, progress_bar_for_each_datapoint=False,
            ))
        except Exception:  # its own SQL rewriting can fail on malformed predictions
            return False

    return score


def mcnemar_p(only_a: int, only_b: int) -> float:
    """Exact two-sided McNemar test on the discordant pairs."""
    n = only_a + only_b
    if not n:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(only_a, only_b) + 1))
    return min(1.0, 2 * tail / 2 ** n)


def paired(a: list, b: list, resamples: int = 10_000) -> dict:
    """Accuracy of b minus accuracy of a on the same questions, with a bootstrap 95% interval."""
    rng = random.Random(0)
    deltas = [int(y) - int(x) for x, y in zip(a, b)]
    means = sorted(sum(rng.choices(deltas, k=len(deltas))) / len(deltas) for _ in range(resamples))
    only_a = sum(d == -1 for d in deltas)
    only_b = sum(d == 1 for d in deltas)
    return {
        "difference_points": round(100 * sum(deltas) / len(deltas), 2),
        "ci95_points": [round(100 * means[int(resamples * q)], 2) for q in (0.025, 0.975)],
        "only_first_correct": only_a,
        "only_second_correct": only_b,
        "mcnemar_p": float(f"{mcnemar_p(only_a, only_b):.3g}"),
    }


def extra_columns_only(gold: list, predicted: list) -> bool:
    """The gold rows are all there, next to columns the question did not ask for (up to 8 in all)."""
    if not gold or len(gold) != len(predicted) or not len(gold[0]) < len(predicted[0]) <= 8:
        return False
    wanted = Counter(gold)
    return any(
        Counter(tuple(row[i] for i in columns) for row in predicted) == wanted
        for columns in itertools.permutations(range(len(predicted[0])), len(gold[0]))
    )


def score_run(records, samples, databases, official):
    from benchmarks.core.results import wilson_interval
    from benchmarks.evaluators.execution import ExecutionEvaluator

    evaluator = ExecutionEvaluator(str(databases))
    scored = {}
    for key, record in records.items():
        sample = samples[record["index"]]
        verdict = {"strict": False, "spider_style": False, "message": record["error"] or "no SQL"}
        if record["sql"]:
            gold_ok, strict, message, spider_style = evaluator.evaluate_both(
                sample["query"], record["sql"], sample["db_id"])
            if not gold_ok:
                verdict["message"] = message
            else:
                verdict = {"strict": strict, "spider_style": bool(spider_style), "message": message}
        if official:
            verdict["official"] = bool(record["sql"]) and official(sample["query"], record["sql"], sample["db_id"])
        verdict["extra_columns"] = False
        if record["sql"] and not verdict.get("official", verdict["spider_style"]):
            (gold_ok, gold, _), (ok, predicted, _) = (
                evaluator.execute_sql(sql, sample["db_id"]) for sql in (sample["query"], record["sql"]))
            verdict["extra_columns"] = bool(gold_ok and ok) and extra_columns_only(gold, predicted)
        scored[key] = {**record, **verdict}

    # Arms from older reports (such as earlier_no_plan) are scored too, after the current ones.
    arms = sorted(dict.fromkeys(a for a, _ in scored), key=lambda a: ARMS.index(a) if a in ARMS else len(ARMS))
    indices = sorted(set.intersection(*({i for a, i in scored if a == arm} for arm in arms)))
    metrics = ["official", "spider_style", "strict"] if official else ["spider_style", "strict"]
    summary = {"questions": len(indices), "arms": {}, "comparisons": {}}
    for arm in arms:
        rows = [scored[arm, i] for i in indices]
        entry = {}
        for metric in metrics:
            correct = sum(r[metric] for r in rows)
            entry[metric] = {
                "correct": correct,
                "accuracy": round(100 * correct / len(rows), 2),
                "ci95": [round(100 * x, 2) for x in wilson_interval(correct, len(rows))],
            }
        entry["wrong_only_for_extra_columns"] = sum(r["extra_columns"] for r in rows)
        entry["no_answer"] = sum(not r["sql"] for r in rows)
        entry["questions_corrected"] = sum(bool(r["corrections"]) for r in rows)
        for field in ("calls", "prompt_tokens", "completion_tokens", "truncated"):
            entry[field] = sum(r[field] for r in rows)
        entry["cost_usd"] = round(sum(r["cost"] for r in rows), 4)
        summary["arms"][arm] = entry
    for first, second in itertools.combinations(arms, 2):
        summary["comparisons"][f"{second} - {first}"] = {
            metric: paired([scored[first, i][metric] for i in indices],
                           [scored[second, i][metric] for i in indices])
            for metric in metrics
        }
    return summary, [scored[arm, i] for i in indices for arm in arms]


def load_records(path: Path) -> dict:
    """Predictions keyed by (arm, question), from a run's JSONL file or a committed report."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".json":
        entries = [json.loads(line) for line in text.splitlines()]
    else:
        report = json.loads(text)
        entries = [
            {"arm": arm, "index": index, "sql": sql, "corrections": 0, "error": None, "calls": 0,
             "prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "truncated": 0}
            for arm, predictions in report["sql"].items()
            for index, sql in zip(report["indices"], predictions)
        ]
    return {(entry["arm"], entry["index"]): entry for entry in entries}


def write_report(path: Path, head: dict, rows: list) -> None:
    """Settings, summary, and per arm one SQL string and one verdict digit per question."""
    arms = list(dict.fromkeys(r["arm"] for r in rows))
    by_arm = {arm: [r for r in rows if r["arm"] == arm] for arm in arms}
    report = {
        **head,
        "indices": [r["index"] for r in by_arm[arms[0]]],
        "correct": {
            arm: "".join("1" if r.get("official", r["spider_style"]) else "0" for r in by_arm[arm]) for arm in arms
        },
        "sql": {arm: [r["sql"] for r in by_arm[arm]] for arm in arms},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, indent=1)
    path.write_text(text + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="model id on the endpoint in ZAI_BASE_URL")
    parser.add_argument("--out", required=True, help="predictions JSONL; rerun with the same file to resume")
    parser.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    parser.add_argument("--limit", type=int, help="only the first N questions of the seeded order")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--budget", type=float, default=0.25, help="stop at this many US dollars for this file")
    parser.add_argument("--spider-dir", default=str(ROOT / "benchmarks" / "spider"))
    parser.add_argument("--official-eval", help="checkout of taoyds/test-suite-sql-eval")
    parser.add_argument("--report", help="write the summary and per-question verdicts to this JSON file")
    parser.add_argument("--score-only", action="store_true", help="rescore saved predictions, no model calls")
    args = parser.parse_args()

    import config
    config.MODEL_NAME = args.model
    import utils.openai_client as llm
    llm.MODEL_NAME = args.model
    from benchmarks.core.data_loader import SpiderDataLoader
    from pipeline.core import NL2SQLPipeline

    spider = Path(args.spider_dir)
    loader = SpiderDataLoader(str(spider))
    if not loader.load():
        return 1
    samples = [{**s, "index": i} for i, s in enumerate(loader.dev_data)]
    order = random.Random(args.seed).sample(samples, len(samples))[: args.limit]

    out = Path(args.out)
    records = {}
    if out.exists():
        records = load_records(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    todo = [] if args.score_only else [
        (arm, s) for s in order for arm in args.arms if (arm, s["index"]) not in records]
    if todo:
        meter = Meter(args.budget, sum(r["cost"] for r in records.values()))
        llm._client = meter.client
        pipelines = {"pipeline": NL2SQLPipeline(), "planned": NL2SQLPipeline(use_reasoning=True)}
        stopped = threading.Event()

        def run(job):
            arm, sample = job
            if stopped.is_set():
                return None
            try:
                return predict(arm, sample, loader.get_schema(sample["db_id"]), meter, pipelines)
            except BudgetExceeded as exc:
                stopped.set()
                print(f"  budget stop: {exc or args.budget}", flush=True)
                return None

        with ThreadPoolExecutor(args.workers) as pool, out.open("a", encoding="utf-8") as f:
            for done, record in enumerate(pool.map(run, todo), 1):
                if record:
                    records[record["arm"], record["index"]] = record
                    f.write(json.dumps(record) + "\n")
                    f.flush()
                if done % 100 == 0 or done == len(todo):
                    print(f"  {done}/{len(todo)} jobs, ${meter.spent:.4f} spent", flush=True)

    wanted = {(arm, s["index"]) for s in order for arm in args.arms}
    if args.score_only and out.suffix == ".json":
        wanted = set(records)
    records = {k: v for k, v in records.items() if k in wanted}
    if not records:
        return 1
    official = official_scorer(Path(args.official_eval).resolve(), (spider / "database").resolve()) \
        if args.official_eval else None
    summary, rows = score_run(records, {s["index"]: s for s in samples}, spider / "database", official)
    print(json.dumps(summary, indent=2))
    if args.report:
        write_report(Path(args.report), {
            "model": args.model,
            "temperature": config.TEMPERATURE,
            "max_tokens": config.MAX_NEW_TOKENS,
            "seed": args.seed,
            "dev_sha256": hashlib.sha256((spider / "dev.json").read_bytes()).hexdigest(),
            "summary": summary,
        }, rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
