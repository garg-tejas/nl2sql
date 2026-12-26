# NL-to-SQL

[![CI](https://github.com/garg-tejas/nl2sql/actions/workflows/ci.yml/badge.svg)](https://github.com/garg-tejas/nl2sql/actions/workflows/ci.yml) · [Live app](https://lang-2-sql.vercel.app) · [Saved example](https://lang-2-sql.vercel.app/demo)

**Ask a question in English, get SQL you can trust before you run it.** A language model writes the query; deterministic code decides whether you ever see it.

- **Safe:** the read-only guard parses every query under eight SQL dialects and rejects it if any of them sees more than one harmless `SELECT`. It wrongly rejects **0 of Spider's 8,034 human-written queries**.
- **Grounded:** every table and column is checked against your schema, whether it is SQLite, PostgreSQL, MySQL or SQL Server. The check catches **all 2,436 naming mistakes** injected into Spider's dev queries.
- **Measured:** both numbers come from a [committed report](benchmarks/reports/offline_spider.json) that anyone can regenerate in about a minute, without an API key.

A multi-stage natural-language-to-SQL pipeline. It generates SQL, validates it against the user's schema, and returns a read-only query with a plain-English explanation. Generation never touches a user's database.

Python · Flask · sqlglot · sqlparse · SQLite (validation + evaluation) · OpenAI-compatible LLM API (Z.AI `glm-4.7-flash`)

## Pipeline

```
request ─► input guard ─► schema parse ─► SQL generation
        ─► read-only guard ─► schema validation ◄─► targeted correction ─► explanation
```

| Stage | What it does |
| --- | --- |
| Input guard | Injection patterns, typoglycemia variants and Base64/hex payload decoding on both the question and the schema; length and shape limits at the API |
| Schema processing | Parses `CREATE TABLE` from SQLite, PostgreSQL, MySQL or SQL Server into tables, columns, primary and foreign keys (inline, composite or table-level), and renders a structured prompt with a relationship summary; `ALTER TABLE` columns and keys are folded in, and views are shown and checked too; a statement it cannot read is passed through as raw DDL, never dropped |
| Generation | One call that asks for exactly the columns in the question, for a target dialect if you name one; code-fence aware extraction |
| Read-only guard | Token-level check that the output is exactly one `SELECT` / `WITH … SELECT` with no DML, DDL, `INTO`, `ATTACH` or `PRAGMA`, including DML hidden inside CTEs; a violation is rejected, never "corrected". A second layer checks the syntax tree under eight dialects and blocks functions with side effects (`pg_read_file`, `LOAD_FILE`, `dblink`, `pg_sleep`, `xp_cmdshell`, …), row locks and MySQL executable comments |
| Schema validation | The DDL is loaded into an in-memory SQLite database and the query is planned with `EXPLAIN` under an authorizer (never executed); unknown tables, unknown columns and ambiguous columns come back as exact errors. SQL that SQLite cannot plan, such as `ILIKE` or `DATE_TRUNC`, is resolved by a dialect-aware name resolver instead |
| Correction | The concrete syntax or resolution error goes back to the model, with the columns that do exist and the table that owns the missing one; at most three attempts; the result reports how many were used |
| Explanation | Two to three sentences on what the query returns |

A planning (chain-of-thought) call before generation is still in the code (`NL2SQLPipeline(use_reasoning=True)`), but off: it lowered accuracy ([below](#planning-made-it-worse)).

## Design decisions

- **Safety is enforced in code, not in the prompt.** The prompts ask for `SELECT` only, but the guarantee comes from the read-only guard, which parses the generated SQL. What cannot be parsed cannot be shown to be read-only, so it is withheld.
- **One query can mean two things.** `SELECT 'a\'; DROP TABLE t; -- '` is a single string to MySQL, but a `SELECT` followed by a `DROP` to PostgreSQL. The guard does not guess which engine you use: it rejects SQL that any supported dialect reads as unsafe.
- **Validation is grounded in the real schema.** Checking identifiers with an actual planner avoids false alarms that regex checks produce (CTE names, aliases, subqueries) and gives the corrector a precise error instead of a guess.
- **Dialect-aware by omission.** Only resolution errors, and SQL that no dialect can parse, trigger corrections, so valid MySQL or Postgres functions are never rewritten because SQLite does not know them. DDL that SQLite rejects (`SERIAL`, `AUTO_INCREMENT`, `ENUM`, `[dbo].[t]`) is reloaded as table and column names, so checking still works. If any table or view in the schema cannot load into SQLite even then, table and column checks are skipped and the response says so (`verification.schema_checked: false`).
- **Inputs are not rewritten.** The sanitiser normalises whitespace and runaway repeated letters, and leaves digits alone, so `1000000` reaches the model intact.
- **Upstream failures are typed.** Authentication, rate-limit, timeout and not-found errors map to distinct messages and a `502` (`429` for a rate limit); the client has a 60 s timeout and bounded retries.

## API

`POST /generate` with `{"schema": "CREATE TABLE …", "question": "…"}`, and optionally `"dialect"`: `sqlite`, `postgres`, `mysql` or `tsql`. With `"stream": true` the reply is one JSON object per line: the verified SQL first, then the same object with its explanation.

```json
{
  "success": true,
  "sql": "SELECT name FROM customers WHERE country = 'DE';",
  "reasoning": "",
  "answer": "Lists the names of customers located in Germany.",
  "answer_error": "",
  "verification": {"is_valid": true, "corrections_made": 0, "notes": [], "schema_checked": true},
  "disclaimer": "…"
}
```

| Status | Meaning |
| --- | --- |
| `400` | Malformed body, unknown dialect, blocked input (`security_blocked: true`), or generated SQL rejected as not read-only or not parseable |
| `413` | Input over the length limit |
| `429` | The model provider is rate limiting the API key, or its quota is used up |
| `502` | Model API unavailable or timed out. If only the explanation fails, the verified SQL is still returned, with an empty `answer` and the reason in `answer_error` |

`GET /health` is a liveness probe. `GET /demo` opens the app on recorded runs from [`public/samples.json`](public/samples.json), labelled with their date and model; the page also offers them when a live request fails.

## Results

The checks around the model are measured on [Spider](https://yale-lily.github.io/spider), using its human-written queries as ground truth:

| What | Result | 95% interval |
| --- | --- | --- |
| Correct queries rejected by the read-only guard (dev + train) | 0 / 8,034 | |
| Correct queries flagged by the schema check (dev + train) | 1 / 8,034, which names a table missing from Spider's own schema file | |
| Real questions blocked by the injection filter (dev + train) | 0 / 8,034 | |
| Injected unknown tables caught (dev) | 1,034 / 1,034 | 99.6–100% |
| Injected unknown columns caught (dev) | 992 / 992 | 99.6–100% |
| Real columns attached to the wrong table caught (dev) | 410 / 410 | 99.1–100% |
| Spider database schemas loaded in full | 166 / 166 | 97.7–100% |
| Gold queries that score as correct against their own reformatted text (dev) | 1,034 / 1,034 | 99.6–100% |

```bash
uv run python benchmarks/download_spider.py --databases      # about 200 MB, checksum verified
uv run python benchmarks/offline_eval.py                     # no model, no API key
```

### Accuracy: the pipeline against a single prompt

Spider dev, December 2026, scored with [Spider's execution evaluator](https://github.com/taoyds/test-suite-sql-eval) (one database per schema, `DISTINCT` ignored, its default). The baseline is one call with the `CREATE TABLE` statements and the question. Temperature 0.1, models served through the Hugging Face router.

| Model | Questions | Single prompt | Pipeline | Paired difference (95% interval) |
| --- | --- | --- | --- | --- |
| DeepSeek-V4.1-Flash | 1,034 | 80.7% | **82.6%** | +1.9 (0.5 to 3.4), McNemar p = 0.012 |
| GLM-4.7-Flash (the app's default model) | 150, random | 82.7% | 82.7% | 0.0 (-4.7 to 4.7) |

- The generation prompt was chosen on 300 questions from Spider **train** (+3.0 points over the single prompt there). Dev questions were not used to tune it, although an earlier dev run is what showed that extra columns were the problem.
- The gain comes from returning only what was asked: 2 DeepSeek failures are right rows with extra columns, against 9 for the single prompt.
- It is small, measured on one model, and not visible on GLM at this sample size. Corrections did not fire in either run.

#### Planning made it worse

The earlier version planned each query first. On the same dev questions (old generation prompt):

| Model | Questions | Single prompt | With planning | Without planning |
| --- | --- | --- | --- | --- |
| DeepSeek-V4.1-Flash | 1,034 | 80.5% | 76.3% | 80.9% |
| GLM-4.7-Flash | 120, random | 81.7% | 80.8% | 82.5% |
| Llama-3.1-8B-Instruct | 1,034 | 70.1% | 43.7% | 64.8% |

Plans lead the model to select columns that were not asked for, so planning is now off.

[`benchmarks/reports/`](benchmarks/reports) holds every prediction, verdict and summary (`compare_*.json`, `ablation_planning_*.json`). To rescore one without a model, or to repeat a run:

```bash
uv run python benchmarks/download_spider.py --databases
git clone https://github.com/taoyds/test-suite-sql-eval ../spider-eval   # needs sqlparse and tqdm
uv run --with tqdm python benchmarks/compare_baseline.py --score-only --model saved --arms baseline pipeline \
  --out benchmarks/reports/compare_deepseek-v4.1-flash.json --official-eval ../spider-eval
ZAI_BASE_URL=https://router.huggingface.co/v1 ZAI_API_KEY=$HF_TOKEN uv run --with tqdm \
  python benchmarks/compare_baseline.py --model deepseek-ai/DeepSeek-V4.1-Flash:wafer --arms baseline pipeline \
  --out benchmarks/results/deepseek.jsonl --budget 1.0 --official-eval ../spider-eval
```

## Evaluation harness

`benchmarks/` evaluates the pipeline on the Spider dataset with three independent scorers:

| Metric | Protocol |
| --- | --- |
| Text match | Quote-aware comparison: quoted text and identifiers keep their case, whitespace and delimiters; comments are stripped only outside quotes (protocol v2) |
| Execution agreement | Read-only SQLite (`mode=ro`, `query_only`, an authorizer that rejects DDL/DML, transactions, `ATTACH` and `PRAGMA`); typed and order-aware result comparison; a progress-handler deadline per query; row and byte caps (protocol v2) |
| LLM judge | Semantic equivalence, with exact text matches short-circuited |

```bash
uv run python benchmarks/download_spider.py --databases
uv run python benchmarks/run_benchmark.py --num-samples 100 --llm-judge \
  --execution --databases-dir benchmarks/spider/database
```

Reports record the protocol versions used for each metric, the model and settings, the dataset checksum, and a 95% confidence interval for every execution score. Execution is scored twice: under the strict protocol above, and with Spider's published conventions (column order ignored, `1` = `1.0`). A query that errors or is refused counts as wrong, so failures cannot raise the score. A judge call that fails is counted separately (`llm_judge_error_count`), not as a wrong answer.

Useful flags: `--full` runs all 1,034 dev questions, `--workers N` asks several at once, `--predictions run.jsonl` makes a run resumable and lets it be rescored without calling the model again, and `--reasoning` adds the planning stage.

## Quality gates

CI runs `ruff` and the test suite. The 208 tests run offline with a scripted stand-in for the model, and cover the read-only guard (allowed and rejected statements, CTE-hidden DML, stacked statements, dialect-confusion and side-effect-function bypasses), schema validation (unknown and ambiguous columns, CTEs, MySQL, PostgreSQL and SQL Server DDL, dialect fallbacks, authorizer behaviour), the correction loop and its budget, request validation and error mapping in the Flask app, the injection filter, the text normaliser, the execution evaluator and the benchmark runner.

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

Any OpenAI-compatible endpoint works. To run fully locally, point `ZAI_BASE_URL` at a llama.cpp or Ollama server and set `ZAI_API_KEY` to any value.

To use Hugging Face Inference Providers instead (locally or in Vercel's environment variables):

| Variable | Z.AI (default) | Hugging Face |
| --- | --- | --- |
| `ZAI_API_KEY` | Z.AI key | HF token with "Inference Providers" permission |
| `ZAI_BASE_URL` | leave unset | `https://router.huggingface.co/v1` |
| `MODEL_NAME` | leave unset (`glm-4.7-flash`) | required, e.g. `deepseek-ai/DeepSeek-V4.1-Flash:wafer` (measured above) or `zai-org/GLM-4.7-Flash` |

Optional environment: `MODEL_NAME`, `ZAI_BASE_URL`, `LLM_TIMEOUT_S`, `FLASK_DEBUG=1`, `PORT`. A `requirements.txt` is included so Vercel installs Linux wheels.

## Layout

```
app.py                  Flask API and static serving
config.py               settings and prompts
security.py             injection filter, output validator
pipeline/
  core.py               orchestration shared by the app and benchmarks
  schema_processor.py   DDL parsing and prompt rendering
  reasoning.py          optional chain-of-thought planning (off)
  sql_generator.py      generation and extraction
  sql_guard.py          read-only enforcement
  schema_check.py       schema-grounded validation
  verifier.py           validate and correct loop
  answer_generator.py   plain-English explanation
benchmarks/             Spider evaluation (text, execution, judge)
  compare_baseline.py   single prompt against the pipeline
  offline_eval.py       measures the guard, schema check and scorer without a model
  reports/              committed results
tests/                  offline test suite
```
