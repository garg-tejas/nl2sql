"""Flask app: validates requests and exposes the NL-to-SQL pipeline as a JSON API."""

import logging
import os

from flask import Flask, abort, jsonify, render_template, request, send_from_directory

from config import ENABLE_SECURITY_LOGGING, MAX_INPUT_LENGTH
from pipeline.core import NL2SQLPipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4 * MAX_INPUT_LENGTH

pipeline = NL2SQLPipeline(enable_security_logging=ENABLE_SECURITY_LOGGING)

STATIC_EXTENSIONS = (".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".eot")


def _error(message: str, status: int, **extra):
    return jsonify({"success": False, "error": message, **extra}), status


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/generate", methods=["POST"])
def generate():
    """Body: {"schema": CREATE TABLE statements, "question": natural language, "dialect": optional}."""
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

    result = pipeline.generate(question, schema, include_answer=True, dialect=dialect)
    if not result.success:
        if result.upstream_error:
            return _error(result.error, 502)
        extra = {"security_blocked": True} if result.security_blocked else {}
        return _error(result.error, 400, **extra)

    return jsonify(
        {
            "success": True,
            "sql": result.sql,
            "reasoning": result.reasoning,
            "answer": result.answer,
            "verification": {
                "is_valid": result.is_valid,
                "corrections_made": result.corrections_made,
                "notes": result.verification_notes,
                "schema_checked": result.schema_checked,
            },
            "disclaimer": result.disclaimer,
        }
    )


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.errorhandler(404)
def not_found(_):
    return _error("Not found.", 404)


@app.errorhandler(405)
def method_not_allowed(_):
    return _error("Method not allowed.", 405)


@app.errorhandler(413)
def too_large(_):
    return _error("Request body too large.", 413)


@app.errorhandler(Exception)
def unexpected(exc):
    logger.exception("Unhandled error: %s", exc)
    return _error("An unexpected error occurred.", 500)


# Registered last so the specific routes above win; mirrors how Vercel serves public/.
@app.route("/<path:filename>")
def serve_public(filename):
    if not filename.lower().endswith(STATIC_EXTENSIONS):
        abort(404)
    public_dir = os.path.join(os.path.dirname(__file__), "public")
    if not os.path.isfile(os.path.join(public_dir, filename)):
        abort(404)
    return send_from_directory(public_dir, filename)


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG") == "1", port=int(os.getenv("PORT", "5000")))
