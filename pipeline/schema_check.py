"""Schema-grounded validation: resolve a query's tables and columns against the user's DDL.

The DDL is loaded into an in-memory SQLite database and the query is planned with EXPLAIN
(never executed). Only resolution errors (unknown table/column, ambiguous column) are
reported: other SQLite errors are often just dialect differences and must not trigger
"corrections" of valid MySQL/Postgres SQL.
"""

import re
import sqlite3
from typing import List, Optional

import sqlparse

_RESOLUTION_ERROR = re.compile(r"no such (table|column)|ambiguous column name", re.IGNORECASE)

_DDL_OPS = {
    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION,
}
_CATALOG_TABLES = {"sqlite_master", "sqlite_temp_master", "sqlite_schema"}
_QUERY_OPS = {
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
}


def _allow(ops, catalog_writes=False):
    """Authorizer permitting `ops`; optionally catalog writes (what CREATE TABLE itself performs)."""

    def authorizer(action, arg1, *_):
        if action in ops:
            return sqlite3.SQLITE_OK
        if catalog_writes and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE):
            return sqlite3.SQLITE_OK if arg1 in _CATALOG_TABLES else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY

    return authorizer


class SchemaDB:
    """An in-memory stand-in for the user's database; holds structure only."""

    def __init__(self, conn: sqlite3.Connection, tables: int, expected_tables: int):
        self.conn = conn
        self.tables = tables
        self.expected_tables = expected_tables

    @property
    def complete(self) -> bool:
        """True when every CREATE TABLE in the schema loaded, so absence means absence."""
        return self.tables > 0 and self.tables == self.expected_tables

    def close(self) -> None:
        self.conn.close()


def build_schema_db(schema_text: str) -> SchemaDB:
    conn = sqlite3.connect(":memory:")
    conn.set_authorizer(_allow(_DDL_OPS, catalog_writes=True))
    created = expected = 0
    for statement in sqlparse.split(schema_text or ""):
        text = statement.strip()
        if not re.match(r"CREATE\b", text, re.IGNORECASE):
            continue
        is_table = bool(re.match(r"CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\b", text, re.IGNORECASE))
        expected += is_table
        try:
            conn.execute(text)
            created += is_table
        except sqlite3.Error:
            continue
    conn.set_authorizer(_allow(_QUERY_OPS))
    return SchemaDB(conn, created, expected)


def resolution_errors(db: SchemaDB, sql: str) -> List[str]:
    """Return table/column resolution errors for `sql`, or [] if none (or not verifiable)."""
    if not db.complete:
        return []
    try:
        db.conn.execute("EXPLAIN " + sql.strip().rstrip(";"))
    except sqlite3.Error as exc:
        message = str(exc)
        return [message] if _RESOLUTION_ERROR.search(message) else []
    return []


def first_error(db: SchemaDB, sql: str) -> Optional[str]:
    errors = resolution_errors(db, sql)
    return errors[0] if errors else None
