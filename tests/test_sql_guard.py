import pytest

from pipeline.schema_check import build_schema_db, resolution_errors
from pipeline.sql_guard import NotReadOnlyError, check_read_only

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


def test_incomplete_schema_disables_checking():
    mixed = SCHEMA + "CREATE TABLE audit (id INT AUTO_INCREMENT PRIMARY KEY, payload JSON) ENGINE=InnoDB;"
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
