"""Flask app: validates requests and exposes the NL-to-SQL pipeline as a JSON API."""

import logging
import os
from itertools import chain

from flask import Flask, Response, jsonify, make_response, render_template, request
from werkzeug.exceptions import HTTPException

from config import ENABLE_SECURITY_LOGGING, MAX_INPUT_LENGTH
from pipeline.core import NL2SQLPipeline, PipelineResult

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder="public", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 4 * MAX_INPUT_LENGTH

pipeline = NL2SQLPipeline(enable_security_logging=ENABLE_SECURITY_LOGGING)

def _error(message: str, status: int, **extra):
    return jsonify({"success": False, "error": message, **extra}), status


def _page(demo: bool):
    # The page is the same for everyone, so Vercel's CDN can serve it without waking the function.
    # Browsers still revalidate, and a new deployment clears the CDN copy.
    response = make_response(render_template("index.html", demo=demo))
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=86400"
    return response


@app.route("/")
def index():
    return _page(demo=False)


@app.route("/demo")
def demo():
    """The same page, opened on a saved example. It needs no model."""
    return _page(demo=True)


@app.route("/generate", methods=["POST"])
def generate():
    """Body: {"schema": CREATE TABLE statements, "question": natural language, "dialect": optional,
    "stream": optional}. With "stream": true the reply is one JSON object per line: the SQL as soon as
    it is verified ("explaining": true), then the same object with the explanation."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error("Request body must be a JSON object.", 400)

    schema, question = data.get("schema", ""), data.get("question", "")
    if not isinstance(schema, str) or not isinstance(question, str):
        return _error("'schema' and 'question' must be strings.", 400)
    dialect = data.get("dialect") or None
    if dialect is not None and not isinstance(dialect, str):
        return _error("'dialect' must be a string.", 400)
    if len(schema) > MAX_INPUT_LENGTH or len(question) > MAX_INPUT_LENGTH:
        return _error(f"Inputs are limited to {MAX_INPUT_LENGTH} characters.", 413)

    results = pipeline.generate_steps(question, schema, include_answer=True, dialect=dialect)
    result = next(results)
    if not result.success:
        if result.rate_limited:
            return _error(result.error, 429)
        if result.upstream_error:
            return _error(result.error, 502)
        extra = {"security_blocked": True} if result.security_blocked else {}
        return _error(result.error, 400, **extra)

    if data.get("stream") is True:
        lines = (app.json.dumps(_payload(step)) + "\n" for step in chain([result], results))
        return Response(lines, mimetype="application/x-ndjson", headers={"X-Accel-Buffering": "no"})
    *_, result = chain([result], results)  # run to the end and answer once
    return jsonify(_payload(result))


def _payload(result: PipelineResult) -> dict:
    body = {
        "success": True,
        "sql": result.sql,
        "reasoning": result.reasoning,
        "answer": result.answer,
        "answer_error": result.answer_error,
        "verification": {
            "is_valid": result.is_valid,
            "corrections_made": result.corrections_made,
            "notes": result.verification_notes,
            "schema_checked": result.schema_checked,
        },
        "disclaimer": result.disclaimer,
    }
    if result.explaining:
        body["explaining"] = True
    return body


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.errorhandler(HTTPException)
def http_error(exc):
    return _error(f"{exc.name}.", exc.code)


@app.errorhandler(Exception)
def unexpected(exc):
    logger.exception("Unhandled error: %s", exc)
    return _error("An unexpected error occurred.", 500)


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG") == "1", port=int(os.getenv("PORT", "5000")))
