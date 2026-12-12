"""Deterministic read-only enforcement for generated SQL.

Prompts ask the model for SELECT only; this module is what actually guarantees it.
"""

import sqlparse
from sqlparse import tokens as T

_FORBIDDEN_KEYWORDS = {
    "INTO", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "GRANT", "REVOKE", "COPY", "CALL",
    "EXEC", "EXECUTE", "REINDEX", "TRUNCATE",
}
_ALLOWED_START = {"SELECT", "WITH", ""}  # "" = a parenthesised query; contents are scanned below


class NotReadOnlyError(ValueError):
    """The SQL is not a single read-only statement."""


def check_read_only(sql: str) -> None:
    """Raise NotReadOnlyError unless `sql` is exactly one SELECT / WITH ... SELECT statement."""
    statements = [s for s in sqlparse.parse(sql or "") if str(s).strip().strip(";").strip()]
    if len(statements) != 1:
        raise NotReadOnlyError("Expected exactly one SQL statement")

    statement = statements[0]
    first = statement.token_first(skip_cm=True)
    if first is None or first.normalized.upper().split("(")[0].strip() not in _ALLOWED_START:
        raise NotReadOnlyError("Only SELECT queries are allowed")

    for token in statement.flatten():
        word = token.normalized.upper()
        if token.ttype in (T.Keyword.DDL,) or (
            token.ttype is T.Keyword.DML and word != "SELECT"
        ):
            raise NotReadOnlyError(f"{word} statements are not allowed")
        if token.ttype in T.Keyword and word in _FORBIDDEN_KEYWORDS:
            raise NotReadOnlyError(f"{word} is not allowed in a read-only query")
