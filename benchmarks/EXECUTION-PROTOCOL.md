# SQLite execution agreement protocol v2

This evaluator measures returned-result agreement on one fixed SQLite database instance. It is a local diagnostic, not the official Spider evaluator and not proof that two SQL programs are equivalent for every valid database. Historical results from the former lowercase/string-normalized comparator must not be pooled with v2 results.

## Comparison rules

- SQLite INTEGER, REAL, TEXT, BLOB, and NULL values remain distinct. INTEGER `1`, REAL `1.0`, and TEXT `'1'` do not match under this deliberately strict protocol. Text retains case and whitespace. NULL does not match TEXT `'null'`. Floats use their exact Python hexadecimal representation; there is no implicit tolerance or numeric rounding. This conservative policy can reject numerically interchangeable expressions.
- Column positions matter; aliases do not. Query metadata preserves column count, including when both queries return zero rows. Equal empty results with the same column count can still match for semantically different queries; this is instance agreement only.
- Without a top-level `ORDER BY` in the gold query, rows compare as duplicate-preserving multisets. With one, the complete returned row sequence must match. The lexical policy ignores quoted strings/identifiers, comments, window clauses, and nested subquery ordering. It does not prove that the sort key uniquely orders rows. Ties can produce conservative false negatives; callers may explicitly override `evaluate(..., ordered=False)` when the task's documented protocol permits it. A gold query without `ORDER BY` does not impose the predicted query's order.
- Nondeterministic expressions, concurrent fixture updates, under-specified `LIMIT`/ordering, collation, and alternate database contents can all change agreement. Use fixed trusted fixtures and record their hashes for any reported benchmark. Do not infer generic SQL equivalence from an instance-level match.

## Execution controls

Databases open through SQLite URI `mode=ro`. Query-only mode and an authorizer independently reject DDL/DML, transactions, ATTACH/DETACH, PRAGMA statements, and extension/file-I/O functions. Queries run one statement at a time and connections close on both success and failure. Fixture names must be simple identifiers and resolved files must remain inside the database root. Prompt-injection heuristics in `security.py` are not the SQL execution boundary; this evaluator applies its own database controls. Production generation is unchanged.

The default budget is 30 seconds **per query**, with a monotonic deadline checked every 1,000 SQLite VM instructions and between fetched rows. The old `sqlite3.connect(timeout=...)` parameter only limits database lock waits; it is not the execution deadline. Progress-handler cancellation covers long computations and result fetching, but is cooperative rather than an OS-enforced hard timeout: one uninterruptible native operation, filesystem stall, or SQL preparation can exceed the interval. This is not a sandbox for malicious database files or native extensions. No user-defined functions or extensions are installed.

Results are bounded to 100,000 rows and 16 MiB of cumulative value payload; SQLite additionally limits each value/row and SQL text size. Limit failures return errors, never truncated successful matches. These limits do not describe total Python/SQLite process memory, which also includes row objects and query working memory. Gold and predicted queries get separate connections and budgets; fixture files must remain unchanged during the comparison.

## Results and compatibility

`execute_sql(sql, db_id, timeout)` retains `(success, rows, error)`. `evaluate(gold, predicted, db_id)` retains the legacy tuple behavior: a gold failure returns `(False, None, reason)` and is excluded from evaluated predictions; a prediction failure after successful gold returns `(True, False, reason)` and counts as incorrect. The first flag therefore means **gold evaluable**, rather than both queries executable. The convenience `evaluate_execution` retains `(match_or_none, message)`.

Benchmark JSON includes the protocol identifier in `summary.execution_protocol` and the execution reason in each detail row. Aggregate execution accuracy uses cases with non-null `execution_match` as its denominator, reported as `execution_evaluated`. Only a gold query that cannot run is excluded; a prediction that errors, is refused by the pipeline, or never arrives because the model API failed counts as incorrect. (Before December 2026 those pipeline failures were left out of the denominator, which inflated the percentage, so older scores must not be compared with new ones.) Every percentage is reported with a 95% Wilson confidence interval. Exact textual matching and LLM judging are separate existing metrics with separate limitations; v2 does not validate those evaluators.

Run the temporary-fixture checks using only Python's standard library, without a model, API key, Spider dataset, or download:

```sh
python -m unittest discover -s tests -p test_execution.py -v
```

No model call is needed for these checks.

## Spider-style comparison

`spider_style_match` compares the same two result sets using the conventions of Spider's published test-suite evaluator: columns may appear in any order, `1` equals `1.0`, and two empty results agree. Row order still matters when the gold query has a top-level `ORDER BY`. It exists so that scores can be read next to published ones; it is a reimplementation of the documented behaviour, not the official script, which also strips `DISTINCT` by default and can test several database instances. Reports always show both the strict and the Spider-style percentage.

Text stored as invalid UTF-8 (some Spider databases contain Latin-1 bytes) is decoded with `surrogateescape`, identically for both queries, instead of making the gold query unevaluable.

## Offline evaluation

`benchmarks/offline_eval.py` measures the checks and the scorer themselves, without a model. It counts how many of Spider's gold queries each check wrongly rejects, how many deliberately injected naming faults the schema check catches, and whether every gold query scores as correct against its own reformatted text. It also scores each gold query against the gold query of a neighbouring question on the same database: the matches it finds are a reminder that agreement on one database instance is not equivalence. The committed report is [reports/offline_spider.json](reports/offline_spider.json).

## Separate textual match protocol v2

The old regular-expression normalizer lowercased literals, collapsed whitespace inside strings, removed comment-looking text inside quotes, and conflated double-quoted identifiers with single-quoted strings. For example, it could credit `SELECT 'Alice'` against `SELECT 'alice'`. Text protocol v2 tokenizes SQLite-oriented SQL and preserves quoted strings/identifiers exactly, including case, escaped delimiters, internal whitespace and comment markers. It folds only ASCII unquoted words, ignores comments outside quotes, normalizes inter-token spacing and removes one optional final semicolon. Named parameter identity and multi-character operator boundaries are preserved. Unterminated quotes/comments and empty text cannot receive a match.

New benchmark summaries identify this separately as `text_match_protocol`. Historical exact-match and derived judge-shortcut scores must not be pooled with v2 results without rescoring saved predictions. This is conservative local lexical agreement, not a SQL parser, syntax validator, proof of semantic equivalence or official Spider exact-set evaluation. Equivalent queries using different aliases, expressions, quote styles or numeric spellings can receive different scores. Non-SQLite quoting extensions such as PostgreSQL dollar-quoted strings are outside its scope. Execution agreement remains a separate metric with the constraints above.

Run text-only regression tests with `python -m unittest discover -s tests -p test_normalizer.py -v`.
