# NL-to-SQL

A multi-stage natural-language-to-SQL pipeline. It plans the query with explicit reasoning, generates SQL, validates it against the user's schema, and returns a read-only query with a plain-English explanation. Generation never touches a user's database.

Python · Flask · sqlparse · SQLite (validation + evaluation) · OpenAI-compatible LLM API (Z.AI `glm-4.7-flash`)

## Pipeline

```
request ─► input guard ─► schema parse ─► reasoning (CoT) ─► SQL generation
        ─► read-only guard ─► schema validation ◄─► targeted correction ─► explanation
```

| Stage | What it does |
| --- | --- |
| Input guard | Injection patterns, typoglycemia variants and Base64/hex payload decoding on both the question and the schema; length and shape limits at the API |
| Schema processing | Parses `CREATE TABLE` into tables, columns, primary and foreign keys, and renders a structured prompt with a relationship summary |
| Reasoning | Numbered plan: tables, columns, join conditions, filters, aggregations, NULL and duplicate handling |
| Generation | SQL from the plan; code-fence aware extraction |
| Read-only guard | Token-level check that the output is exactly one `SELECT` / `WITH … SELECT` with no DML, DDL, `INTO`, `ATTACH` or `PRAGMA`, including DML hidden inside CTEs; a violation is rejected, never "corrected" |
| Schema validation | The DDL is loaded into an in-memory SQLite database and the query is planned with `EXPLAIN` under an authorizer (never executed); unknown tables, unknown columns and ambiguous columns come back as exact errors |
| Correction | The concrete error goes back to the model; at most three attempts; the result reports how many were used |
| Explanation | Two to three sentences on what the query returns |

## Design decisions

- **Safety is enforced in code, not in the prompt.** The prompts ask for `SELECT` only, but the guarantee comes from the read-only guard, which parses the generated SQL.
- **Validation is grounded in the real schema.** Checking identifiers with an actual planner avoids false alarms that regex checks produce (CTE names, aliases, subqueries) and gives the corrector a precise error instead of a guess.
- **Dialect-aware by omission.** Only resolution errors trigger corrections, so valid MySQL or Postgres functions are never rewritten because SQLite does not know them. If any `CREATE TABLE` in the schema cannot load into SQLite, table and column checks are skipped and the response says so (`verification.schema_checked: false`).
- **Inputs are not rewritten.** The sanitiser normalises whitespace and runaway repeated letters, and leaves digits alone, so `1000000` reaches the model intact.
- **Upstream failures are typed.** Authentication, rate-limit, timeout and not-found errors map to distinct messages and a `502`; the client has a 60 s timeout and bounded retries.

## API

`POST /generate` with `{"schema": "CREATE TABLE …", "question": "…"}`

```json
{
  "success": true,
  "sql": "SELECT name FROM customers WHERE country = 'DE';",
  "reasoning": "1. …",
  "answer": "Lists the names of customers located in Germany.",
  "verification": {"is_valid": true, "corrections_made": 0, "notes": [], "schema_checked": true},
  "disclaimer": "…"
}
```

| Status | Meaning |
| --- | --- |
| `400` | Malformed body, blocked input (`security_blocked: true`), or generated SQL rejected as not read-only |
| `413` | Input over the length limit |
| `502` | Model API unavailable, rate limited, or timed out |

`GET /health` is a liveness probe.

## Evaluation harness

`benchmarks/` evaluates the pipeline on the Spider dataset with three independent scorers:

| Metric | Protocol |
| --- | --- |
| Text match | Quote-aware comparison: quoted text and identifiers keep their case, whitespace and delimiters; comments are stripped only outside quotes (protocol v2) |
| Execution agreement | Read-only SQLite (`mode=ro`, `query_only`, an authorizer that rejects DDL/DML, transactions, `ATTACH` and `PRAGMA`); typed and order-aware result comparison; a progress-handler deadline per query; row and byte caps (protocol v2, see [benchmarks/EXECUTION-PROTOCOL.md](benchmarks/EXECUTION-PROTOCOL.md)) |
| LLM judge | Semantic equivalence, with exact text matches short-circuited |

```bash
uv run python benchmarks/download_spider.py
uv run python benchmarks/run_benchmark.py --num-samples 100 --llm-judge \
  --execution --databases-dir benchmarks/spider/database
```

Reports record the protocol versions used for each metric.

## Quality gates

CI runs `ruff` and the test suite. The 105 tests run offline with a scripted stand-in for the model, and cover the read-only guard (allowed and rejected statements, CTE-hidden DML, stacked statements), schema validation (unknown and ambiguous columns, CTEs, dialect fallbacks, authorizer behaviour), the correction loop and its budget, request validation and error mapping in the Flask app, the injection filter, the text normaliser and the execution evaluator.

```bash
uv sync
uv run ruff check . && uv run pytest -q
```

## Setup

```bash
uv sync
echo "ZAI_API_KEY=your-key" > .env      # key from https://z.ai
uv run python app.py                    # http://localhost:5000
```

Optional environment: `MODEL_NAME`, `ZAI_BASE_URL`, `LLM_TIMEOUT_S`, `FLASK_DEBUG=1`, `PORT`. A `requirements.txt` is included so Vercel installs Linux wheels.

## Layout

```
app.py                  Flask API and static serving
config.py               settings and prompts
security.py             injection filter, output validator
pipeline/
  core.py               orchestration shared by the app and benchmarks
  schema_processor.py   DDL parsing and prompt rendering
  reasoning.py          chain-of-thought planning
  sql_generator.py      generation and extraction
  sql_guard.py          read-only enforcement
  schema_check.py       schema-grounded validation
  verifier.py           validate and correct loop
  answer_generator.py   plain-English explanation
benchmarks/             Spider evaluation (text, execution, judge)
tests/                  offline test suite
```
