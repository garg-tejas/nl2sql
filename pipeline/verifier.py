"""SQL verification and correction.

Each candidate is checked for read-only safety first (never "corrected": a write
statement is rejected), then resolved against the user's schema. Syntax and resolution
errors are fed back to the model verbatim so corrections target a concrete fault. SQL that
still cannot be parsed after the last attempt is withheld: it was never shown to be read-only.
"""

from typing import List, Optional

from config import MAX_CORRECTION_ATTEMPTS, SQL_CORRECTION_PROMPT, dialect_hint
from pipeline.schema_check import SchemaDB, build_schema_db, repair_hint, resolution_errors
from pipeline.sql_guard import NotReadOnlyError, UnparseableSQLError, check_read_only
from pipeline.sql_generator import extract_sql_from_response
from utils.openai_client import get_client

UNVERIFIED_NOTE = (
    "Schema could not be fully loaded for validation (unrecognised DDL); "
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
        parseable: bool = True,
    ):
        self.is_valid = is_valid
        self.sql = sql
        self.errors = errors or []
        self.corrections_made = corrections_made
        self.read_only = read_only
        self.schema_checked = schema_checked
        self.parseable = parseable


def attempt_correction(
    sql: str, error: str, question: str, schema: str, dialect: Optional[str] = None, hint: str = ""
) -> str:
    """Ask the model to fix `sql` given a concrete error and, when known, what the schema offers instead."""
    prompt = SQL_CORRECTION_PROMPT.format(
        schema=schema, question=question, sql=sql, error=error,
        hint=f"{hint}\n" if hint else "", dialect_hint=dialect_hint(dialect),
    )
    return extract_sql_from_response(get_client().generate_text(prompt))


def verify_and_correct(
    sql: str, question: str, schema: str, dialect: Optional[str] = None
) -> SQLVerificationResult:
    """Verify `sql` against the schema, correcting up to MAX_CORRECTION_ATTEMPTS times."""
    db: SchemaDB = build_schema_db(schema, dialect)
    try:
        notes: List[str] = [] if db.complete else [UNVERIFIED_NOTE]
        current = sql
        corrections = 0
        for attempt in range(MAX_CORRECTION_ATTEMPTS + 1):
            try:
                check_read_only(current, dialect)
                errors, parseable = resolution_errors(db, current), True
            except UnparseableSQLError as exc:
                errors, parseable = [str(exc)], False
            except NotReadOnlyError as exc:
                return SQLVerificationResult(
                    False, current, notes + [str(exc)], corrections,
                    read_only=False, schema_checked=db.complete,
                )

            if not errors:
                return SQLVerificationResult(
                    True, current, notes, corrections, schema_checked=db.complete
                )
            notes.append(f"Attempt {attempt + 1}: {errors[0]}")
            if attempt == MAX_CORRECTION_ATTEMPTS:
                break
            current = attempt_correction(
                current, errors[0], question, schema, dialect, repair_hint(db, current, errors[0])
            )
            corrections += 1

        return SQLVerificationResult(
            False, current, notes, corrections,
            read_only=parseable, schema_checked=db.complete, parseable=parseable,
        )
    finally:
        db.close()
