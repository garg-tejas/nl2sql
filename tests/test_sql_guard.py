import pytest

from pipeline.schema_processor import format_schema_for_prompt, parse_schema
from pipeline.schema_check import build_schema_db, repair_hint, resolution_errors
from pipeline.sql_guard import NotReadOnlyError, UnparseableSQLError, check_read_only
from pipeline.sql_generator import extract_sql_from_response, format_sql

SCHEMA = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, country TEXT);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, total REAL,
    FOREIGN KEY (customer_id) REFERENCES customers(id));
"""


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM t",
        "select name from customers where name = 'delete'",
        "WITH c AS (SELECT id FROM customers) SELECT * FROM c;",
        "(SELECT 1) UNION (SELECT 2)",
        "SELECT replace(name, 'a', 'b') FROM customers",
        "SELECT * FROM t -- DROP TABLE t",
        'SELECT "update" FROM t',
        "SELECT id FROM t ORDER BY start DESC",
        "SELECT copy, call FROM t",
        "SELECT * FROM t; -- done",
        "SELECT TOP 5 * FROM t",
        "SELECT a::date FROM t WHERE at > NOW() - INTERVAL '1 day'",
    ],
)
def test_allows_read_only_queries(sql):
    check_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE customers",
        "DELETE FROM orders",
        "UPDATE orders SET total = 0",
        "INSERT INTO orders VALUES (1, 1, 1)",
        "SELECT 1; DROP TABLE customers",
        "SELECT * INTO backup FROM customers",
        "WITH x AS (DELETE FROM orders RETURNING *) SELECT * FROM x",
        "ATTACH DATABASE 'x.db' AS x",
        "PRAGMA table_info(customers)",
        "CREATE TABLE t (a INT)",
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM t FOR SHARE",
        # one string to MySQL, but a SELECT and a DROP to engines without backslash escapes
        r"SELECT 'a\'; DROP TABLE t; -- '",
        # a comment to every parser except MySQL, which executes it
        "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
        "SELECT pg_sleep(1000)",
        "SELECT PG_READ_FILE('/etc/passwd')",
        'SELECT "pg_terminate_backend"(1)',
        "SELECT sleep /* gap */ (10)",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT dblink_exec('db', 'DROP TABLE t')",
        "SELECT query_to_xml('DELETE FROM t', true, true, '')",
        "SELECT setval('seq', 1)",
        "SELECT NEXT VALUE FOR s",
        "SELECT pg_drop_replication_slot('s')",
        "SELECT pg_promote()",
        "SELECT pg_wal_replay_pause()",
        "SELECT pg_stat_reset()",
        "SELECT pg_notify('c', 'x')",
        "SELECT pg_create_restore_point('x')",
        "SELECT master_pos_wait('log', 4)",
        "SELECT * FROM '/etc/passwd'",
        "SELECT * FROM 'data.csv'",
        "(foo bar)",
        "SELECT " + "(" * 3000 + "1" + ")" * 3000,
        "",
        ";",
    ],
)
def test_rejects_anything_that_is_not_one_select(sql):
    with pytest.raises(NotReadOnlyError):
        check_read_only(sql)


@pytest.fixture
def db():
    database = build_schema_db(SCHEMA)
    yield database
    database.close()


def test_schema_loads_completely(db):
    assert db.complete and db.tables == 2


def test_valid_query_has_no_errors(db):
    sql = "SELECT c.name, SUM(o.total) FROM customers c JOIN orders o ON o.customer_id = c.id GROUP BY c.name"
    assert resolution_errors(db, sql) == []


def test_unknown_column_and_table_are_reported(db):
    assert "no such column" in resolution_errors(db, "SELECT salary FROM customers")[0]
    assert "no such table" in resolution_errors(db, "SELECT * FROM invoices")[0]


def test_ambiguous_column_is_reported(db):
    sql = "SELECT id FROM customers JOIN orders ON orders.customer_id = customers.id"
    assert "ambiguous" in resolution_errors(db, sql)[0]


def test_cte_names_are_not_mistaken_for_missing_tables(db):
    assert resolution_errors(db, "WITH big AS (SELECT * FROM orders WHERE total > 5) SELECT * FROM big") == []


def test_dialect_specific_functions_are_not_resolution_errors(db):
    assert resolution_errors(db, "SELECT NOW(), name FROM customers") == []


def test_queries_are_planned_not_executed(db):
    import sqlite3

    with pytest.raises(sqlite3.DatabaseError):
        db.conn.execute("INSERT INTO customers VALUES (1, 'a', 'b')")


def test_syntax_errors_are_distinguished_from_writes():
    with pytest.raises(UnparseableSQLError, match="syntax error"):
        check_read_only("SELECT name FROM customers WHERE")
    with pytest.raises(NotReadOnlyError) as rejected:
        check_read_only("DROP TABLE t")
    assert not isinstance(rejected.value, UnparseableSQLError)


DIALECT_DDL = {
    "mysql": "CREATE TABLE audit (id INT AUTO_INCREMENT PRIMARY KEY, kind ENUM('a','b'), KEY k (kind)) ENGINE=InnoDB;",
    "postgres": "CREATE TABLE public.audit (id SERIAL PRIMARY KEY, kind TEXT, at TIMESTAMPTZ DEFAULT now());",
    "tsql": "CREATE TABLE [dbo].[audit] ([id] BIGINT IDENTITY(1,1) NOT NULL, [kind] NVARCHAR(MAX));",
}


@pytest.mark.parametrize("ddl", DIALECT_DDL.values(), ids=DIALECT_DDL)
def test_dialect_ddl_is_loaded_and_checked(ddl):
    database = build_schema_db(SCHEMA + ddl)
    try:
        assert database.complete
        assert resolution_errors(database, "SELECT kind FROM audit") == []
        assert resolution_errors(database, "SELECT kindd FROM audit")
    finally:
        database.close()


def test_schema_qualified_tables_resolve_only_for_declared_schemas():
    database = build_schema_db(DIALECT_DDL["postgres"])
    try:
        assert resolution_errors(database, "SELECT a.kind FROM public.audit a") == []
        assert "no such table" in resolution_errors(database, "SELECT * FROM private.audit")[0]
    finally:
        database.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT NOW(), nme FROM customers",
        "SELECT name FROM customers WHERE nme ILIKE 'a%'",
        "SELECT c.nme::text FROM customers c",
        "SELECT DATE_TRUNC('month', o.placed) FROM orders o",
        "SELECT country FROM customers GROUP BY country HAVING AVG(nme) > 72",
    ],
)
def test_unknown_columns_are_found_in_sql_sqlite_cannot_plan(db, sql):
    assert resolution_errors(db, sql)


@pytest.mark.parametrize(
    "sql",
    ["SELECT CURRENT_USER, name FROM customers", "SELECT DATEDIFF(day, name, country) FROM customers"],
)
def test_dialect_keywords_are_not_mistaken_for_columns(db, sql):
    assert resolution_errors(db, sql) == []


def test_unknown_double_quoted_column_is_not_accepted_as_a_string(db):
    # SQLite would return the word "salary" on every row
    assert resolution_errors(db, 'SELECT "salary" FROM customers') == ["no such column: salary"]
    assert resolution_errors(db, 'SELECT "name" FROM customers WHERE country = "DE"') == []


def test_columns_after_a_parenthesised_type_are_kept():
    ddl = "CREATE TABLE items (id INT PRIMARY KEY, price DECIMAL(10,2), name VARCHAR(20) NOT NULL, stock INT);"
    assert [c["name"] for c in parse_schema(ddl).tables[0].columns] == ["id", "price", "name", "stock"]
    assert "stock: INT" in format_schema_for_prompt(ddl)


def test_keys_and_references_are_parsed_in_every_position():
    ddl = """CREATE TABLE lines (order_id INT REFERENCES orders(id), n INT, sku INT,
        PRIMARY KEY (order_id, n), CONSTRAINT fk FOREIGN KEY (sku) REFERENCES items(id));"""
    table = parse_schema(ddl).tables[0]
    assert table.primary_keys == ["order_id", "n"]
    assert [(k["column"], k["references_table"]) for k in table.foreign_keys] == [("order_id", "orders"), ("sku", "items")]


def test_a_table_the_parser_cannot_read_is_not_dropped_from_the_prompt():
    prompt = format_schema_for_prompt(SCHEMA + "CREATE TABLE audit PARTITION OF events FOR VALUES IN (1);")
    assert "audit" in prompt and "customers" in prompt


@pytest.mark.parametrize(
    "reply,sql",
    [
        ("```sqlite\nSELECT 1\n```", "SELECT 1"),
        ("```postgresql\nSELECT 1;\n```", "SELECT 1;"),
        ("```sql\nSELECT 1", "SELECT 1"),
        ("```SELECT name FROM t```", "SELECT name FROM t"),
        ("```sql SELECT 1```", "SELECT 1"),
        ("```SELECT\n  name FROM t```", "SELECT\n  name FROM t"),
        ("Schema:\n```sql\nCREATE TABLE t (a INT);\n```\nQuery:\n```sql\nSELECT a FROM t\n```", "SELECT a FROM t"),
        ("With this approach we join.\nSELECT 1;", "SELECT 1;"),
        ("SELECT a FROM t;\n\nThis returns every a.", "SELECT a FROM t;"),
        ("<think>SELECT 2</think>\nSELECT 1", "SELECT 1;"),
        ("WITH x AS (SELECT 1)\nSELECT * FROM x", "WITH x AS (SELECT 1)\nSELECT * FROM x;"),
    ],
)
def test_sql_is_extracted_from_model_replies(reply, sql):
    assert extract_sql_from_response(reply) == sql


def test_extraction_never_hides_a_second_statement_from_the_guard():
    sql = extract_sql_from_response("SELECT 1;\n\nDROP TABLE customers;")
    with pytest.raises(NotReadOnlyError):
        check_read_only(sql)


def test_formatting_keeps_identifier_case():
    formatted = format_sql('SELECT [Unit Price], "Name" FROM Orders')
    assert all(name in formatted for name in ("[Unit Price]", '"Name"', "Orders"))


def test_incomplete_schema_disables_checking():
    mixed = SCHEMA + "CREATE TABLE audit PARTITION OF events FOR VALUES IN (1);"
    database = build_schema_db(mixed)
    try:
        # an unknown table cannot be called missing when part of the schema failed to load
        assert not database.complete
        assert resolution_errors(database, "SELECT * FROM audit") == []
    finally:
        database.close()


def test_non_create_statements_in_schema_are_ignored():
    database = build_schema_db(SCHEMA + "INSERT INTO customers VALUES (1,'a','b'); DROP TABLE customers;")
    try:
        assert database.complete and database.tables == 2
    finally:
        database.close()


def test_repeated_table_definitions_do_not_disable_checking():
    database = build_schema_db(SCHEMA + SCHEMA)
    try:
        assert database.complete and database.tables == 2
    finally:
        database.close()


def test_repair_hint_says_where_the_column_really_lives(db):
    sql = "SELECT c.total FROM customers c JOIN orders o ON o.customer_id = c.id"
    hint = repair_hint(db, sql, resolution_errors(db, sql)[0])
    assert "Column total belongs to: orders." in hint
    assert "Table customers has columns: id, name, country." in hint

    sql = "SELECT NOW(), nme FROM customers"  # reported by the dialect-aware resolver
    assert "Table customers has columns" in repair_hint(db, sql, resolution_errors(db, sql)[0])

    sql = "SELECT * FROM invoices"
    assert repair_hint(db, sql, resolution_errors(db, sql)[0]) == "Tables in the schema: customers, orders."
    assert repair_hint(db, sql, "syntax error: unexpected token") == ""


BASE = "CREATE TABLE a (id INT, x INT);\n"


@pytest.mark.parametrize(
    "ddl,good",
    [
        ("CREATE OR REPLACE TABLE b (y INT);", "SELECT y FROM b"),
        ("CREATE EXTERNAL TABLE b (y INT);", "SELECT y FROM b"),
        ("CREATE VIEW b AS SELECT x AS y FROM a;", "SELECT y FROM b"),
        ("-- totals\nCREATE OR REPLACE VIEW b AS SELECT * FROM a;", "SELECT x FROM b"),
        ("CREATE MATERIALIZED VIEW public.b AS SELECT date_trunc('day', x) AS y FROM a WITH DATA;",
         "SELECT y FROM public.b"),
        ("ALTER TABLE a ADD COLUMN y INT;", "SELECT y FROM a"),
        ("ALTER TABLE a OWNER TO bob;", "SELECT x FROM a"),
    ],
)
def test_views_and_altered_tables_are_checked_by_name(ddl, good):
    database = build_schema_db(BASE + ddl)
    try:
        assert database.complete
        assert resolution_errors(database, good) == []
        assert resolution_errors(database, good.replace("y", "zz").replace("x", "zz"))
    finally:
        database.close()


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE FOREIGN TABLE b (y INT) SERVER s;",
        "CREATE VIRTUAL TABLE b USING fts5(y);",
        "CREATE VIEW b AS SELECT * FROM elsewhere;",
        "ALTER TABLE a RENAME COLUMN x TO y;",
    ],
)
def test_ddl_that_cannot_be_followed_is_shown_whole_and_not_checked(ddl):
    database = build_schema_db(BASE + ddl)
    try:
        assert not database.complete
    finally:
        database.close()
    assert ddl in format_schema_for_prompt(BASE + ddl)


def test_views_and_keys_added_later_reach_the_prompt():
    prompt = format_schema_for_prompt(
        BASE + "CREATE TABLE b (id INT);\nCREATE VIEW v AS SELECT x FROM a;\n"
        "ALTER TABLE ONLY public.a ADD CONSTRAINT f FOREIGN KEY (x) REFERENCES public.b(id) ON DELETE CASCADE;"
    )
    assert "a.x references b.id" in prompt and "CREATE VIEW v AS SELECT x FROM a;" in prompt
