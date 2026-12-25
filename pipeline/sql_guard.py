"""Deterministic read-only enforcement for generated SQL.

Prompts ask the model for SELECT only; this module is what actually guarantees it. Two
independent layers must both pass:

1. a token scan (sqlparse) for write keywords anywhere in the statement;
2. a syntax-tree check (sqlglot) under every supported dialect. Dialects disagree about
   where strings and comments end, so SQL that is one harmless SELECT to one engine can be
   a SELECT plus a DROP to another. If any dialect reads something other than a single
   side-effect-free query, the SQL is rejected.
"""

import logging
import re
from typing import Optional

import sqlglot
import sqlparse
from sqlglot import exp
from sqlglot.tokens import TokenType
from sqlparse import tokens as T

logging.getLogger("sqlglot").setLevel(logging.ERROR)  # it warns whenever it falls back to exp.Command

GUARD_DIALECTS = ("sqlite", "postgres", "mysql", "tsql", "snowflake", "bigquery", "oracle", "duckdb")

_FORBIDDEN_KEYWORDS = {
    "INTO", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "GRANT", "REVOKE",
    "EXEC", "EXECUTE", "REINDEX", "TRUNCATE",
}
# sqlparse tags these as DML, but after a leading SELECT they can only be column names or aliases.
_HARMLESS_DML = {"SELECT", "START"}
_ALLOWED_START = {"SELECT", "WITH", ""}  # "" = a parenthesised query; contents are scanned below

_FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.TruncateTable, exp.Command, exp.Into, exp.Lock, exp.NextValueFor,
)

# A SELECT can still write, read server files, stall a connection or run dynamic SQL through these.
_FORBIDDEN_FUNCTION = re.compile(
    r"""
    pg_sleep\w* | sleep | benchmark | get_lock | release_lock | release_all_locks
    | pg_(?:try_)?advisory\w* | pg_(?:terminate|cancel)_backend | pg_(?:reload_conf|rotate_logfile|switch_wal)
    | pg_(?:create|drop|copy|alter)_\w+ | pg_replication_\w+ | pg_logical_slot_get_\w+ | pg_sync_replication_slots
    | pg_promote | pg_wal_replay_(?:pause|resume) | pg_stat_reset\w* | pg_notify | pg_export_snapshot
    | pg_(?:start|stop)_backup | pg_backup_(?:start|stop) | pg_log_backend_memory_contexts
    | (?:master|source)_pos_wait | wait_for_executed_gtid_set | wait_until_sql_thread_after_gtids
    | pg_read_(?:binary_)?file | pg_ls_\w+ | pg_stat_file | pg_file_\w+ | pg_logical_emit_message
    | load_file | readfile | writefile | load_extension | fts3_tokenizer | edit
    | lo_\w+ | dblink\w* | nextval | setval | set_config
    | (?:query|cursor|table|schema|database)_to_xml\w* | query_to_json
    | sys_exec | sys_eval | xp_\w+ | sp_\w+ | openrowset | openquery | opendatasource
    | utl_\w+ | dbms_\w+ | read_(?:csv|parquet|json|text|blob)\w*
    """,
    re.IGNORECASE | re.VERBOSE,
)


# DuckDB opens a quoted table name that looks like a path: FROM '/etc/passwd', FROM "data.csv".
_FILE_NAME = re.compile(r"/|\.(?:csv|tsv|txt|json|jsonl|ndjson|parquet|xlsx|db|duckdb)(?:\.\w+)?\Z", re.IGNORECASE)


class NotReadOnlyError(ValueError):
    """The SQL is not a single read-only statement."""


class UnparseableSQLError(NotReadOnlyError):
    """No supported dialect can parse the SQL, so it cannot be shown to be read-only."""


def check_read_only(sql: str, dialect: Optional[str] = None) -> None:
    """Raise NotReadOnlyError unless `sql` is exactly one side-effect-free SELECT / WITH ... SELECT."""
    try:
        _check_tokens(sql or "")
        _check_syntax_trees(sql, dialect)
    except (RecursionError, sqlparse.exceptions.SQLParseError):
        raise NotReadOnlyError("The query is nested too deeply to verify") from None


def _check_tokens(sql: str) -> None:
    if re.search(r"/\*M?!", sql):
        raise NotReadOnlyError("MySQL executable comments are not allowed")

    statements = [s for s in sqlparse.parse(sql) if str(s).strip().strip(";").strip()]
    if len(statements) != 1:
        raise NotReadOnlyError("Expected exactly one SQL statement")

    statement = statements[0]
    first = statement.token_first(skip_cm=True)
    if first is None or first.normalized.upper().split("(")[0].strip() not in _ALLOWED_START:
        raise NotReadOnlyError("Only SELECT queries are allowed")

    for token in statement.flatten():
        word = token.normalized.upper()
        if token.ttype in (T.Keyword.DDL,) or (
            token.ttype is T.Keyword.DML and word not in _HARMLESS_DML
        ):
            raise NotReadOnlyError(f"{word} statements are not allowed")
        if token.ttype in T.Keyword and word in _FORBIDDEN_KEYWORDS:
            raise NotReadOnlyError(f"{word} is not allowed in a read-only query")


def _check_syntax_trees(sql: str, dialect: Optional[str]) -> None:
    dialects = dict.fromkeys(([dialect] if dialect else []) + list(GUARD_DIALECTS))
    first_error = None
    parsed = 0
    for name in dialects:
        try:
            tokens = sqlglot.tokenize(sql, read=name)
            _check_function_calls(tokens)
            trees = [tree for tree in sqlglot.parse(sql, read=name) if tree is not None]
        except sqlglot.errors.SqlglotError as exc:
            first_error = first_error or exc
            continue
        parsed += 1
        # A trailing comment after ";" parses as an empty statement.
        trees = [tree for tree in trees if not isinstance(tree, exp.Semicolon)]
        if len(trees) != 1:
            raise NotReadOnlyError(f"Expected exactly one SQL statement ({name} reads {len(trees)})")
        if not isinstance(trees[0], exp.Query):
            raise NotReadOnlyError("Only SELECT queries are allowed")
        for node in trees[0].walk():
            if isinstance(node, _FORBIDDEN_NODES):
                raise NotReadOnlyError(f"{node.key.upper()} is not allowed in a read-only query")
            if isinstance(node, exp.Table) and _FILE_NAME.search(node.name):
                raise NotReadOnlyError("Reading files is not allowed in a read-only query")
    if not parsed:
        raise UnparseableSQLError(_syntax_message(first_error))


def _check_function_calls(tokens) -> None:
    for token, following in zip(tokens, tokens[1:]):
        if (
            following.token_type == TokenType.L_PAREN
            and token.token_type != TokenType.STRING
            and _FORBIDDEN_FUNCTION.fullmatch(token.text)
        ):
            raise NotReadOnlyError(f"{token.text.lower()}() is not allowed in a read-only query")


def _syntax_message(error: Exception) -> str:
    details = getattr(error, "errors", None)
    if details:
        return f"syntax error: {details[0]['description']} (line {details[0]['line']}, column {details[0]['col']})"
    return "syntax error: unterminated quote or comment"
