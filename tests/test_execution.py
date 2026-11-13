"""Offline evaluator checks against disposable SQLite fixtures; no LLM or Spider data."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.evaluators.execution import ExecutionEvaluator, evaluate_execution, has_top_level_order_by
from benchmarks.core.results import BenchmarkReport, BenchmarkResult
from benchmarks.spider_benchmark import SpiderBenchmark


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "databases # fixture"
        self.path = self.root / "fixture" / "fixture.sqlite"
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE items (id INTEGER, name TEXT)")
            conn.executemany("INSERT INTO items VALUES (?, ?)", [(1, "Alice"), (2, "alice"), (3, None)])
            conn.commit()
        self.evaluator = ExecutionEvaluator(str(self.root))

    def tearDown(self):
        self.temp.cleanup()

    def test_read_only_select_and_cte_still_work(self):
        success, rows, error = self.evaluator.execute_sql("WITH x AS (SELECT id FROM items) SELECT SUM(id) FROM x", "fixture")
        self.assertTrue(success, error)
        self.assertEqual(rows, [(6,)])

    def test_mutations_and_connection_commands_cannot_modify_fixture(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        statements = [
            "DELETE FROM items RETURNING id", "UPDATE items SET name='changed' RETURNING id",
            "INSERT INTO items VALUES (4, 'new') RETURNING id", "CREATE TABLE bad (id INT)",
            "DROP TABLE items", "PRAGMA writable_schema = ON", "PRAGMA query_only = OFF",
            "BEGIN", "SELECT load_extension('nonexistent')", "SELECT 1; DELETE FROM items",
        ]
        for sql in statements:
            with self.subTest(sql=sql):
                self.assertFalse(self.evaluator.execute_sql(sql, "fixture")[0])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_attach_and_vacuum_cannot_create_files(self):
        target = Path(self.temp.name) / "created.sqlite"
        escaped = str(target).replace("'", "''")
        for sql in [f"ATTACH DATABASE '{escaped}' AS other", f"VACUUM INTO '{escaped}'"]:
            self.assertFalse(self.evaluator.execute_sql(sql, "fixture")[0])
        self.assertFalse(target.exists())

    def test_error_connections_are_closed(self):
        self.evaluator.execute_sql("SELECT missing FROM items", "fixture")
        # A new exclusive transaction can immediately acquire the fixture lock.
        with closing(sqlite3.connect(self.path, timeout=0.1)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("UPDATE items SET name = 'test' WHERE id = 1")
            conn.rollback()

    def test_execution_deadline_interrupts_recursive_computation(self):
        sql = "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x) SELECT sum(n) FROM x"
        start = time.monotonic()
        success, rows, error = self.evaluator.execute_sql(sql, "fixture", timeout=0.02)
        self.assertFalse(success)
        self.assertIsNone(rows)
        self.assertIn("timed out", error)
        self.assertLess(time.monotonic() - start, 2)

    def test_execution_deadline_applies_during_row_fetch(self):
        sql = "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x) SELECT n FROM x"
        success, rows, error = self.evaluator.execute_sql(sql, "fixture", timeout=0.002)
        self.assertFalse(success)
        self.assertIsNone(rows)
        self.assertIn("timed out", error)

    def test_row_limit_is_an_error_not_partial_success(self):
        evaluator = ExecutionEvaluator(str(self.root), max_rows=2)
        success, rows, error = evaluator.execute_sql("SELECT * FROM items", "fixture")
        self.assertFalse(success)
        self.assertIsNone(rows)
        self.assertIn("row limit", error)

    def test_exact_row_limit_is_valid(self):
        evaluator = ExecutionEvaluator(str(self.root), max_rows=3)
        self.assertTrue(evaluator.execute_sql("SELECT * FROM items", "fixture")[0])

    def test_missing_or_traversal_database_does_not_create_file(self):
        for db_id in ["../fixture", "..", "fixture/../fixture", "missing", "C:\\fixture"]:
            self.assertFalse(self.evaluator.execute_sql("SELECT 1", db_id)[0])
        self.assertFalse((self.root / "missing").exists())

    def test_alternative_fixture_name(self):
        self.path.rename(self.path.with_name("database.sqlite"))
        self.assertTrue(self.evaluator.execute_sql("SELECT 1", "fixture")[0])

    def test_type_null_case_and_whitespace_are_preserved(self):
        for first, second in [(None, "null"), (1, "1"), (1, 1.0), (b"x", "x"), ("Alice", "alice"), (" x ", "x")]:
            with self.subTest(first=first, second=second):
                self.assertFalse(self.evaluator.results_match([(first,)], [(second,)]))
                self.assertNotEqual(self.evaluator.normalize_results([(first,)]), self.evaluator.normalize_results([(second,)]))

    def test_unordered_rows_preserve_duplicates_and_columns(self):
        self.assertTrue(self.evaluator.results_match([(1,), (2,), (1,)], [(2,), (1,), (1,)]))
        self.assertFalse(self.evaluator.results_match([(1,), (1,)], [(1,)]))
        self.assertFalse(self.evaluator.results_match([(1, "a")], [("a", 1)]))
        self.assertFalse(self.evaluator.results_match(None, []))

    def test_gold_order_by_requires_exact_row_sequence(self):
        gold = "SELECT id FROM items ORDER BY id ASC"
        predicted = "SELECT id FROM items ORDER BY id DESC"
        self.assertEqual(self.evaluator.evaluate(gold, predicted, "fixture")[:2], (True, False))
        self.assertEqual(self.evaluator.evaluate(gold, predicted, "fixture", ordered=False)[:2], (True, True))

    def test_unordered_gold_allows_reordered_prediction(self):
        self.assertEqual(self.evaluator.evaluate("SELECT id FROM items", "SELECT id FROM items ORDER BY id DESC", "fixture")[:2], (True, True))

    def test_empty_results_keep_column_arity(self):
        self.assertEqual(self.evaluator.evaluate("SELECT id FROM items WHERE 0", "SELECT id, name FROM items WHERE 0", "fixture")[:2], (True, False))
        self.assertEqual(self.evaluator.evaluate("SELECT id FROM items WHERE 0", "SELECT name FROM items WHERE 0", "fixture")[:2], (True, True))

    def test_failure_interface_preserves_denominator_semantics(self):
        self.assertEqual(self.evaluator.evaluate("SELECT missing FROM items", "SELECT 1", "fixture")[:2], (False, None))
        self.assertEqual(self.evaluator.evaluate("SELECT 1", "SELECT missing FROM items", "fixture")[:2], (True, False))
        self.assertEqual(evaluate_execution("SELECT 1", "SELECT 1", "fixture", str(self.root))[0], True)

    def test_invalid_deadline_rejected(self):
        for timeout in [0, -1, float("nan"), float("inf")]:
            self.assertFalse(self.evaluator.execute_sql("SELECT 1", "fixture", timeout)[0])

    def test_order_by_lexing_ignores_nested_queries_strings_and_comments(self):
        for sql in ["SELECT 'ORDER BY'", 'SELECT 1 AS "ORDER BY"', "SELECT 1 -- ORDER BY id\n", "SELECT 1 /* ORDER BY id */", "SELECT * FROM (SELECT id FROM items ORDER BY id)", "SELECT row_number() OVER (ORDER BY id) FROM items"]:
            self.assertFalse(has_top_level_order_by(sql), sql)
        for sql in ["SELECT id FROM items ORDER /* a */ BY id", "WITH x AS (SELECT 'order by') SELECT * FROM x ORDER\nBY 1", "SELECT 'it''s order by' ORDER BY 1"]:
            self.assertTrue(has_top_level_order_by(sql), sql)

    def test_runner_saves_protocol_and_execution_failures_without_model(self):
        runner = SpiderBenchmark(str(self.root), pipeline_func=lambda question, schema: "SELECT 1")
        runner.enable_execution_eval(str(self.root))
        result = BenchmarkResult("fixture", "fixture", "SELECT 1", "DELETE FROM items", False)
        report = BenchmarkReport()
        runner._evaluate_execution(result, report)
        self.assertFalse(result.execution_match)
        self.assertIn("Predicted query failed", result.execution_message)
        report.results.append(result)
        report.total_samples = 1
        from benchmarks.evaluators.execution import EXECUTION_PROTOCOL
        report.execution_protocol = dict(EXECUTION_PROTOCOL)
        runner._save_results(report, self.temp.name)
        files = list(Path(self.temp.name).glob("*.json"))
        self.assertEqual(len(files), 1)
        saved = json.loads(files[0].read_text())
        self.assertIn("execution_protocol", saved["summary"])
        self.assertIn("Predicted query failed", saved["details"][0]["execution_message"])


if __name__ == "__main__":
    unittest.main()
