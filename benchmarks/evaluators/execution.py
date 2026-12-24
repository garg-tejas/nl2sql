"""Bounded, read-only SQLite result agreement (not general SQL equivalence).

See benchmarks/EXECUTION-PROTOCOL.md for ordering, types, and limitations.
"""

from collections import Counter
from contextlib import closing
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, List, Optional, Tuple


EXECUTION_PROTOCOL = {
    "version": "sqlite-result-agreement-v2",
    "scope": "one_database_instance_not_semantic_equivalence_or_official_spider",
    "values": "strict_sqlite_storage_types_exact_text_blob_and_float",
    "columns": "positional_including_empty_result_arity",
    "rows": "ordered_if_gold_has_top_level_order_by_else_duplicate_preserving_multiset",
    "execution": "read_only_authorized_select_progress_deadline_bounded_rows",
}


def has_top_level_order_by(sql: str) -> bool:
    """Find ORDER BY outside parentheses, comments, and SQLite quoted tokens.

    This lexical check selects a comparison policy, not SQL semantic equivalence.
    SQLite itself validates the query before this policy is used.
    """
    depth = 0
    tokens = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if sql.startswith("--", index):
            end = sql.find("\n", index + 2)
            index = len(sql) if end == -1 else end + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = len(sql) if end == -1 else end + 2
            continue
        if char in "'\"`[":
            closer = "]" if char == "[" else char
            if depth == 0:
                tokens.append("<quoted>")
            index += 1
            while index < len(sql):
                if sql[index] == closer:
                    if closer != "]" and index + 1 < len(sql) and sql[index + 1] == closer:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "(":
            if depth == 0:
                tokens.append("<parenthesis>")
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and (char.isalpha() or char == "_"):
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            tokens.append(sql[index:end].upper())
            index = end
            continue
        elif depth == 0 and not char.isspace():
            tokens.append(char)
        index += 1
    return any(first == "ORDER" and second == "BY" for first, second in zip(tokens, tokens[1:]))


def spider_style_match(gold: List, predicted: List, ordered: bool) -> bool:
    """Result comparison with the conventions of Spider's published test-suite evaluator.

    Column order is ignored, 1 equals 1.0, and two empty results agree. Reimplemented from the
    documented behaviour so scores are closer to published ones; it is not the official script
    (which also strips DISTINCT by default and can test several database instances).
    """
    if not gold and not predicted:
        return True
    if len(gold) != len(predicted) or len(gold[0]) != len(predicted[0]):
        return False

    def key(rows):
        return list(rows) if ordered else Counter(rows)

    gold_columns = [key((value,) for value in column) for column in zip(*gold)]
    predicted_columns = [key((value,) for value in column) for column in zip(*predicted)]
    candidates = [
        [j for j, column in enumerate(predicted_columns) if column == wanted] for wanted in gold_columns
    ]
    target = key(tuple(row) for row in gold)
    budget = 10_000  # permutations to try before giving up on pathological duplicate columns

    def search(order: tuple) -> bool:
        nonlocal budget
        if len(order) == len(candidates):
            budget -= 1
            return key(tuple(row[j] for j in order) for row in predicted) == target
        return any(
            search((*order, j)) for j in candidates[len(order)] if j not in order and budget > 0
        )

    return search(())


def _typed_value(value: Any) -> tuple:
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("integer", value)
    if isinstance(value, float):
        # SQLite does not preserve NaN, but callers of results_match may supply it.
        if math.isnan(value):
            raise ValueError("NaN is not a comparable SQLite result value")
        return ("real", value.hex())
    if isinstance(value, str):
        return ("text", value)
    if isinstance(value, bytes):
        return ("blob", value)
    raise ValueError(f"Unsupported result value type: {type(value).__name__}")


class ExecutionEvaluator:
    """Evaluate strict result agreement on one trusted, existing SQLite fixture."""

    def __init__(self, databases_dir: str, *, query_timeout: float = 30.0, max_rows: int = 100_000):
        self.databases_dir = Path(databases_dir).resolve()
        if not math.isfinite(query_timeout) or query_timeout <= 0:
            raise ValueError("query_timeout must be finite and positive")
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
            raise ValueError("max_rows must be a positive integer")
        self.query_timeout = query_timeout
        self.max_rows = max_rows

    def get_database_path(self, db_id: str) -> Optional[Path]:
        """Resolve supported fixture names without traversal or symlink escape."""
        if not isinstance(db_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", db_id):
            return None
        for name in (f"{db_id}.sqlite", "database.sqlite"):
            candidate = (self.databases_dir / db_id / name).resolve()
            if candidate.is_relative_to(self.databases_dir) and candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _authorize(action, first, second, database, trigger):
        # Deny all DDL, DML, transactions, ATTACH/DETACH, PRAGMA, and external I/O.
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if (second or "").lower() in {
                "load_extension", "readfile", "writefile", "fts3_tokenizer"
            } else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_OK if database in {"main", None} else sqlite3.SQLITE_DENY
        if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def _execute_sql(self, sql: str, db_id: str, timeout: float):
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            return False, None, "Execution Error: timeout must be finite and positive", None
        db_path = self.get_database_path(db_id)
        if db_path is None:
            return False, None, f"Database not found or invalid identifier: {db_id}", None
        deadline = time.monotonic() + timeout
        timed_out = False

        def expired():
            nonlocal timed_out
            timed_out = time.monotonic() >= deadline
            return int(timed_out)

        try:
            # sqlite's timeout only controls busy/lock waits. The progress handler
            # below is the actual SQL execution deadline, including row fetching.
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True,
                                         timeout=min(timeout, 0.1))) as conn:
                # Some Spider databases hold Latin-1 bytes; both queries decode them the same way.
                conn.text_factory = lambda raw: raw.decode("utf-8", "surrogateescape")
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA trusted_schema = OFF")
                conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
                conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 100_000)
                conn.set_authorizer(self._authorize)
                conn.set_progress_handler(expired, 1000)
                if expired():
                    return False, None, "SQL execution timed out", None
                cursor = conn.execute(sql)
                if cursor.description is None:
                    return False, None, "Only result-producing read-only queries are allowed", None
                column_count = len(cursor.description)
                results = []
                result_bytes = 0
                while True:
                    if expired():
                        return False, None, "SQL execution timed out", None
                    row = cursor.fetchone()
                    if row is None:
                        break
                    result_bytes += sum(
                        len(value.encode("utf-8", "surrogateescape")) if isinstance(value, str)
                        else len(value) if isinstance(value, bytes) else 8
                        for value in row
                    )
                    if result_bytes > 16 * 1024 * 1024:
                        return False, None, "Result value-size limit exceeded (16 MiB)", None
                    results.append(row)
                    if len(results) > self.max_rows:
                        return False, None, f"Result row limit exceeded ({self.max_rows})", None
                if expired():
                    return False, None, "SQL execution timed out", None
                return True, results, None, column_count
        except sqlite3.Error as error:
            if timed_out or time.monotonic() >= deadline:
                return False, None, "SQL execution timed out", None
            return False, None, f"SQL Error: {error}", None
        except Exception as error:
            return False, None, f"Execution Error: {error}", None

    def execute_sql(self, sql: str, db_id: str, timeout: float = 30.0) -> Tuple[bool, Optional[List], Optional[str]]:
        """Preserve the original (success, rows, error) interface."""
        success, rows, error, _ = self._execute_sql(sql, db_id, timeout)
        return success, rows, error

    def normalize_results(self, results: List, ordered: bool = False) -> str:
        """Typed serialization for compatibility, never lowercasing or trimming values."""
        if results is None:
            return "<unavailable>"
        rows = [tuple(_typed_value(value) for value in row) for row in results]
        return repr(rows if ordered else sorted(rows))

    def results_match(self, results1: List, results2: List, ordered: bool = False) -> bool:
        """Strict typed rows; unordered comparison retains duplicate multiplicities."""
        if results1 is None or results2 is None:
            return False
        try:
            first = [tuple(_typed_value(value) for value in row) for row in results1]
            second = [tuple(_typed_value(value) for value in row) for row in results2]
            return first == second if ordered else Counter(first) == Counter(second)
        except ValueError:
            return False

    def evaluate(self, gold_sql: str, predicted_sql: str, db_id: str, *, ordered: Optional[bool] = None) -> Tuple[bool, Optional[bool], str]:
        """Preserve legacy tuple semantics: first flag means gold was evaluable.

        A failing predicted query returns (True, False, message) and counts as an
        incorrect prediction. A failing gold query returns (False, None, message).
        """
        return self.evaluate_both(gold_sql, predicted_sql, db_id, ordered=ordered)[:3]

    def evaluate_both(
        self, gold_sql: str, predicted_sql: str, db_id: str, *, ordered: Optional[bool] = None
    ) -> Tuple[bool, Optional[bool], str, Optional[bool]]:
        """`evaluate` plus the Spider-style verdict on the same two result sets."""
        gold_ok, gold_rows, gold_error, gold_width = self._execute_sql(gold_sql, db_id, self.query_timeout)
        if not gold_ok:
            return False, None, f"Gold query failed: {gold_error}", None
        pred_ok, pred_rows, pred_error, pred_width = self._execute_sql(predicted_sql, db_id, self.query_timeout)
        if not pred_ok:
            return True, False, f"Predicted query failed: {pred_error}", False
        preserve_order = has_top_level_order_by(gold_sql) if ordered is None else ordered
        spider_style = spider_style_match(gold_rows, pred_rows, preserve_order)
        if gold_width != pred_width:
            return True, False, f"Result column counts differ (gold: {gold_width}, predicted: {pred_width})", spider_style
        match = self.results_match(gold_rows, pred_rows, ordered=preserve_order)
        policy = "ordered" if preserve_order else "multiset"
        if match:
            return True, True, f"Results match ({policy}, strict types; one database instance)", spider_style
        return True, False, f"Results differ ({policy}; gold: {len(gold_rows)} rows, predicted: {len(pred_rows)} rows)", spider_style


def evaluate_execution(gold_sql: str, predicted_sql: str, db_id: str, databases_dir: str) -> Tuple[Optional[bool], str]:
    """Return (None, reason) for unavailable gold, otherwise (match, reason)."""
    could_execute, match, message = ExecutionEvaluator(databases_dir).evaluate(gold_sql, predicted_sql, db_id)
    return (match if could_execute else None), message


def evaluate_execution_both(
    gold_sql: str, predicted_sql: str, db_id: str, databases_dir: str
) -> Tuple[Optional[bool], Optional[bool], str]:
    """Return (strict match, Spider-style match, reason); both are None when the gold cannot run."""
    could_execute, match, message, spider_style = ExecutionEvaluator(databases_dir).evaluate_both(
        gold_sql, predicted_sql, db_id
    )
    return (match, spider_style, message) if could_execute else (None, None, message)
