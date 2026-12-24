#!/usr/bin/env python
"""
Offline Spider evaluation: measures the deterministic parts of the pipeline. No model, no API key.

The gold queries are known to be good, so every one that a check rejects is a false alarm; a
gold query with one deliberate fault must be caught. Together these say how far the read-only
guard, the schema check and the execution scorer can be trusted.

Usage:
    python benchmarks/download_spider.py --databases
    python benchmarks/offline_eval.py --output benchmarks/reports/offline_spider.json
"""

import argparse
import json
import random
import sys
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from benchmarks.core import SpiderDataLoader
from benchmarks.core.results import wilson_interval
from benchmarks.evaluators.execution import ExecutionEvaluator
from pipeline.schema_check import SchemaDB, build_schema_db, resolution_errors
from pipeline.sql_generator import format_sql
from pipeline.sql_guard import NotReadOnlyError, check_read_only
from security import PromptInjectionFilter

SEED = 42


def rate(hits: int, total: int) -> Dict:
    low, high = wilson_interval(hits, total)
    return {
        "count": hits,
        "total": total,
        "percent": round(100 * hits / total, 2) if total else 0.0,
        "ci95": [round(100 * low, 2), round(100 * high, 2)],
    }


def false_alarms(samples: List[Dict], schemas: Dict[str, SchemaDB]) -> Dict:
    """How many known-good questions and queries each check wrongly rejects."""
    injection_filter = PromptInjectionFilter()
    counts, examples = Counter(), {}
    for sample in samples:
        flagged = {"injection_filter": injection_filter.detect_injection(sample["question"])[1]}
        try:
            check_read_only(sample["query"])
        except NotReadOnlyError as exc:
            flagged["read_only_guard"] = [str(exc)]
        flagged["schema_check"] = resolution_errors(schemas[sample["db_id"]], sample["query"])
        for check, reasons in flagged.items():
            counts[check] += bool(reasons)
            if reasons:
                examples.setdefault(check, []).append({"db_id": sample["db_id"], "query": sample["query"],
                                                       "reason": reasons[0]})
    return {
        check: {**rate(counts[check], len(samples)), "examples": examples.get(check, [])[:5]}
        for check in ("read_only_guard", "schema_check", "injection_filter")
    }


def inject_fault(sql: str, fault: str, columns: Dict[str, Dict], rng: random.Random) -> Optional[str]:
    """Return `sql` with one deliberate naming fault, or None if the fault does not apply."""
    tree = sqlglot.parse_one(sql, read="sqlite")
    if fault == "unknown_table":
        table = rng.choice(list(tree.find_all(exp.Table)))
        table.this.set("this", table.name + "_archive")
        return tree.sql("sqlite")
    if fault == "unknown_column":
        candidates = [c for c in tree.find_all(exp.Column) if isinstance(c.this, exp.Identifier)
                      and not c.this.args.get("quoted")]
        if not candidates:
            return None
        rng.choice(candidates).this.set("this", "no_such_field")
        return tree.sql("sqlite")

    # column_of_another_table: a real column name, attached to an alias whose table lacks it
    options = []
    for scope in traverse_scope(tree):
        for column in scope.columns:
            source = scope.sources.get(column.table)
            if isinstance(source, exp.Table) and source.name.lower() in columns:
                own = columns[source.name.lower()]
                foreign = sorted({name for table in columns.values() for name in table} - set(own))
                if foreign:
                    options.append((column, foreign))
    if not options:
        return None
    column, foreign = rng.choice(options)
    column.set("this", exp.to_identifier(rng.choice(foreign), quoted=True))
    return tree.sql("sqlite")


def fault_detection(samples: List[Dict], schemas: Dict[str, SchemaDB]) -> Dict:
    report = {}
    for fault in ("unknown_table", "unknown_column", "column_of_another_table"):
        rng = random.Random(SEED)
        caught, missed, total = 0, [], 0
        for sample in samples:
            db = schemas[sample["db_id"]]
            faulty = inject_fault(sample["query"], fault, db.columns, rng)
            if faulty is None:
                continue
            total += 1
            if resolution_errors(db, faulty):
                caught += 1
            else:
                missed.append({"db_id": sample["db_id"], "query": faulty})
        report[fault] = {**rate(caught, total), "missed_examples": missed[:5]}
    return report


def scorer_check(samples: List[Dict], databases_dir: Path) -> Dict:
    """Score each gold query against its own reformatted text (must match) and against the
    next question's gold query for the same database (should usually not match)."""
    evaluator = ExecutionEvaluator(str(databases_dir))
    self_match, strict_other, relaxed_other, others = 0, 0, 0, 0
    following: Dict[str, List[Dict]] = {}
    for sample in samples:
        following.setdefault(sample["db_id"], []).append(sample)
    for group in following.values():
        for sample, other in zip(group, group[1:] + group[:1]):
            _, match, _ = evaluator.evaluate(sample["query"], format_sql(sample["query"]), sample["db_id"])
            self_match += bool(match)
            if other["query"].strip().lower() == sample["query"].strip().lower():
                continue
            _, strict, _, relaxed = evaluator.evaluate_both(sample["query"], other["query"], sample["db_id"])
            others += 1
            strict_other += bool(strict)
            relaxed_other += bool(relaxed)
    return {
        "gold_agrees_with_itself_after_formatting": rate(self_match, len(samples)),
        "different_question_scored_as_match_strict": rate(strict_other, others),
        "different_question_scored_as_match_spider_style": rate(relaxed_other, others),
    }


def evaluate(spider_dir: Path, databases_dir: Optional[Path] = None) -> Dict:
    loader = SpiderDataLoader(str(spider_dir))
    if not loader.load():
        raise SystemExit(1)
    schemas = {db_id: build_schema_db(loader.get_schema(db_id)) for db_id in loader.tables}
    report = {
        "seed": SEED,
        "versions": {package: version(package) for package in ("sqlglot", "sqlparse")},
        "schemas_fully_loaded": rate(sum(db.complete for db in schemas.values()), len(schemas)),
        "false_alarms": {"dev": false_alarms(loader.dev_data, schemas)},
        "fault_detection_dev": fault_detection(loader.dev_data, schemas),
    }
    train = spider_dir / "train_spider.json"
    if train.exists():
        report["false_alarms"]["train"] = false_alarms(json.loads(train.read_text(encoding="utf-8")), schemas)
    if databases_dir and databases_dir.exists():
        report["execution_scorer_dev"] = scorer_check(loader.dev_data, databases_dir)
    for db in schemas.values():
        db.close()
    return report


def main() -> int:
    default = Path(__file__).parent / "spider"
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spider-dir", type=Path, default=default)
    parser.add_argument("--output", type=Path, help="Write the full report as JSON")
    args = parser.parse_args()

    report = evaluate(args.spider_dir, args.spider_dir / "database")
    text = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
