"""Schema-grounded validation: resolve a query's tables and columns against the user's DDL.

The DDL is loaded into an in-memory SQLite database and the query is planned with EXPLAIN
(never executed). When SQLite cannot decide because the query uses another dialect, or
blames a column that is really dialect syntax (CURRENT_USER, DATEDIFF(day, ...)), sqlglot's
dialect-aware name resolver gives the second opinion.

Only resolution errors (unknown table/column, ambiguous column) are reported: other SQLite
errors are often just dialect differences and must not trigger "corrections" of valid SQL.
"""

import re
import sqlite3
from typing import Dict, List, Optional

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from pipeline.schema_processor import DDL_DIALECTS, TableInfo, parse_schema, parse_view

_RESOLUTION_ERROR = re.compile(r"no such (table|column)|ambiguous column name", re.IGNORECASE)

# The culprit in a planner or resolver message, e.g. "no such column: T1.x" or "Column 'x' could not be ..."
_MISSING_NAME = re.compile(
    r"(?:no such (?:table|column)|ambiguous column name|unknown column): ([^\s,]+)|column '([^']+)' could not",
    re.IGNORECASE,
)

_DDL_OPS = {
    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_PRAGMA,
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

    def __init__(self, conn: sqlite3.Connection, dialect: Optional[str] = None):
        self.conn = conn
        self.dialect = dialect
        self.tables = 0  # tables and views that loaded
        self.expected_tables = 0
        self.columns: Dict[str, Dict[str, str]] = {}  # what the sqlglot resolver sees
        self.qualifiers = set()

    @property
    def complete(self) -> bool:
        """True when every table and view in the schema loaded, so absence means absence."""
        return self.tables > 0 and self.tables == self.expected_tables

    def close(self) -> None:
        self.conn.close()


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _portable_ddl(table: TableInfo) -> str:
    """The same table and column names as plain SQLite DDL, without dialect-specific types."""
    return f"CREATE TABLE {_quoted(table.name)} ({', '.join(_quoted(c['name']) for c in table.columns)})"


def build_schema_db(schema_text: str, dialect: Optional[str] = None) -> SchemaDB:
    conn = sqlite3.connect(":memory:")
    conn.set_authorizer(_allow(_DDL_OPS, catalog_writes=True))
    db = SchemaDB(conn, dialect)

    def load(statement: str) -> bool:
        try:
            conn.execute(statement)
            return True
        except sqlite3.Error:
            return False

    def loaded(table: TableInfo) -> None:
        db.tables += 1
        db.columns[table.name.lower()] = {c["name"].lower(): "text" for c in table.columns}
        if table.qualifier:
            db.qualifiers.add(table.qualifier.lower())

    schema = parse_schema(schema_text, dialect)
    db.expected_tables = (
        len(schema.tables) + len(schema.unread_tables) + len(schema.views) + (not schema.names_known)
    )
    for table in schema.tables:
        # MySQL, Postgres and SQL Server DDL that SQLite rejects is reloaded as names only.
        if (table.ddl and load(table.ddl)) or load(_portable_ddl(table)):
            loaded(table)
    for statement in schema.unread_tables:
        db.tables += load(statement)
    for statement in schema.views:
        view = _load_view(conn, statement, dialect)
        if view:
            loaded(view)
    conn.set_authorizer(_allow(_QUERY_OPS))
    return db


def _load_view(conn: sqlite3.Connection, statement: str, dialect: Optional[str]) -> Optional[TableInfo]:
    """Load a view under the names it exposes, asking SQLite to expand SELECT *. None if they stay unknown."""
    parsed = parse_view(statement, dialect)
    if not parsed:
        return None
    view, query = parsed
    try:
        if view.columns:
            conn.execute(_portable_ddl(view))
        else:
            for table in query.find_all(exp.Table):
                table.set("db", None)
            conn.execute(f"CREATE VIEW {_quoted(view.name)} AS {query.sql('sqlite')}")
            for _, name, *_ in conn.execute(f"PRAGMA table_info({_quoted(view.name)})"):
                view.add_column(name, "")
    except sqlite3.Error:
        return None
    return view


def resolution_errors(db: SchemaDB, sql: str) -> List[str]:
    """Return table/column resolution errors for `sql`, or [] if none (or not verifiable)."""
    if not db.complete:
        return []
    try:
        db.conn.execute("EXPLAIN " + sql.strip().rstrip(";"))
    except sqlite3.Error as exc:
        message = str(exc)
        blamed = re.search(r"no such column: (?:.*\.)?(.+)", message)
        second_opinion = _resolve_with_sqlglot(db, sql, blamed.group(1).lower() if blamed else None)
        if _RESOLUTION_ERROR.search(message) and second_opinion != []:
            return [message]
        return second_opinion or []
    return _literal_projections(db, sql)


def _literal_projections(db: SchemaDB, sql: str) -> List[str]:
    """Catch SELECT "salary" where no such column exists.

    SQLite silently reads an unknown double-quoted name as a string, so the planner accepts a
    query that would return the word "salary" on every row (and that Postgres would reject).
    Only selected columns are examined: country = "DE" is a common, working way to write a value.
    """
    if '"' not in sql or db.dialect == "mysql" or len(db.columns) != db.expected_tables:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return []
    known = {name for table in db.columns.values() for name in table}
    known.update(alias.alias.lower() for alias in tree.find_all(exp.Alias))
    known.update(column.name.lower() for alias in tree.find_all(exp.TableAlias) for column in alias.columns)
    for select in tree.find_all(exp.Select):
        for projection in select.expressions:
            column = projection.unalias()
            if isinstance(column, exp.AggFunc):
                column = column.this
            if (
                isinstance(column, exp.Column)
                and not column.table
                and column.this.args.get("quoted")
                and column.name.lower() not in known
            ):
                return [f"no such column: {column.name}"]
    return []


def _resolve_with_sqlglot(db: SchemaDB, sql: str, blamed: Optional[str]) -> Optional[List[str]]:
    """[] if some dialect resolves every name, the errors if none does, None if undecidable.

    `blamed` is the column SQLite could not find. A dialect only clears it by reading it as
    something other than a column, such as the unit in DATEDIFF(day, ...).
    """
    if len(db.columns) != db.expected_tables:
        return None
    first_errors = None
    for dialect in (db.dialect,) if db.dialect else DDL_DIALECTS:
        try:
            tree = sqlglot.parse_one(sql, read=dialect)
            if not isinstance(tree, exp.Query):
                continue
            columns = {column.name.lower() for column in tree.find_all(exp.Column)}
            errors = _unresolved_names(db, tree, dialect)
            if not errors and blamed in columns:
                errors = [f"no such column: {blamed}"]
        except (sqlglot.errors.SqlglotError, RecursionError):
            continue
        if not errors:
            return []
        first_errors = first_errors or errors
    return first_errors


def _unresolved_names(db: SchemaDB, tree: exp.Query, dialect: str) -> List[str]:
    for identifier in tree.find_all(exp.Identifier):
        identifier.set("this", identifier.name.lower())
        identifier.set("quoted", False)
    for node in tree.find_all(exp.Table, exp.Column):
        if node.args.get("db") and node.text("db") in db.qualifiers:
            node.set("db", None)

    for scope in traverse_scope(tree):
        for source in scope.sources.values():
            if (
                isinstance(source, exp.Table)
                and isinstance(source.this, exp.Identifier)
                and (source.args.get("db") or source.name not in db.columns)
            ):
                return [f"no such table: {source.sql()}"]
    try:
        qualify(tree, schema=db.columns, dialect=dialect, quote_identifiers=False)
    except sqlglot.errors.OptimizeError as exc:
        return [re.sub(r"\s*Line: \d+, Col: \d+.*", "", str(exc), flags=re.DOTALL).strip()]
    return []


def repair_hint(db: SchemaDB, sql: str, error: str) -> str:
    """Tell the corrector what the schema does contain: the error alone only says what it lacks."""
    if not db.complete or not (blamed := _MISSING_NAME.search(error)):
        return ""
    missing = (blamed.group(1) or blamed.group(2)).split(".")[-1].strip("\"'`[]").lower()
    if "no such table" in error:
        return f"Tables in the schema: {', '.join(db.columns)}."

    lines = []
    owners = [table for table, columns in db.columns.items() if missing in columns]
    if owners:
        lines.append(f"Column {missing} belongs to: {', '.join(owners)}.")
    mentioned = set(re.findall(r"\w+", sql.lower()))
    lines += [
        f"Table {table} has columns: {', '.join(columns)}."
        for table, columns in db.columns.items()
        if table in mentioned
    ]
    return "\n".join(lines)
