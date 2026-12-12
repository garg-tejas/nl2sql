"""SQL verification and correction.

Each candidate is checked for read-only safety first (never "corrected": a write
statement is rejected), then resolved against the user's schema. Resolution errors are
fed back to the model verbatim so corrections target a concrete fault.
"""

from typing import List, Optional

from config import MAX_CORRECTION_ATTEMPTS, SQL_CORRECTION_PROMPT
from pipeline.schema_check import SchemaDB, build_schema_db, resolution_errors
from pipeline.sql_guard import NotReadOnlyError, check_read_only
from pipeline.sql_generator import extract_sql_from_response
from utils.openai_client import get_client

UNVERIFIED_NOTE = (
    "Schema could not be fully loaded for validation (dialect-specific DDL); "
    "table and column references were not checked."
)


class SQLVerificationResult:
    def __init__(
        self,
        is_valid: bool,
        sql: str,
        errors: Optional[List[str]] = None,
        corrections_made: int = 0,
        read_only: bool = True,
        schema_checked: bool = True,
    ):
        self.is_valid = is_valid
        self.sql = sql
        self.errors = errors or []
        self.corrections_made = corrections_made
        self.read_only = read_only
        self.schema_checked = schema_checked


def attempt_correction(sql: str, error: str, question: str, schema: str) -> str:
    """Ask the model to fix `sql` given a concrete error."""
    prompt = SQL_CORRECTION_PROMPT.format(schema=schema, question=question, sql=sql, error=error)
    return extract_sql_from_response(get_client().generate_text(prompt))


def verify_and_correct(sql: str, question: str, schema: str) -> SQLVerificationResult:
    """Verify `sql` against the schema, correcting up to MAX_CORRECTION_ATTEMPTS times."""
    db: SchemaDB = build_schema_db(schema)
    try:
        notes: List[str] = [] if db.complete else [UNVERIFIED_NOTE]
        current = sql
        corrections = 0
        for attempt in range(MAX_CORRECTION_ATTEMPTS + 1):
            try:
                check_read_only(current)
            except NotReadOnlyError as exc:
                return SQLVerificationResult(
                    False, current, notes + [str(exc)], corrections,
                    read_only=False, schema_checked=db.complete,
                )

            errors = resolution_errors(db, current)
            if not errors:
                return SQLVerificationResult(
                    True, current, notes, corrections, schema_checked=db.complete
                )
            notes.append(f"Attempt {attempt + 1}: {errors[0]}")
            if attempt == MAX_CORRECTION_ATTEMPTS:
                break
            current = attempt_correction(current, errors[0], question, schema)
            corrections += 1

        return SQLVerificationResult(
            False, current, notes, corrections, schema_checked=db.complete
        )
    finally:
        db.close()
