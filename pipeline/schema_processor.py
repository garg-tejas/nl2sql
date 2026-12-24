"""
Schema Processor Module

Parses and formats database schemas (CREATE TABLE statements) for LLM consumption.
"""

import re
from typing import Dict, List, Optional

import sqlglot
import sqlparse
from sqlglot import exp

DDL_DIALECTS = ("sqlite", "postgres", "mysql", "tsql")
_CREATE_TABLE = re.compile(
    r"CREATE\s+(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE\b", re.IGNORECASE
)
_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)+", re.DOTALL)


class TableInfo:
    """Represents a parsed database table."""
    
    def __init__(self, name: str):
        self.name = name
        self.columns: List[Dict] = []
        self.qualifier = ""  # "public" in CREATE TABLE public.users
        self.primary_keys: List[str] = []
        self.foreign_keys: List[Dict] = []
    
    @property
    def primary_key(self) -> Optional[str]:
        return ", ".join(self.primary_keys) or None

    def add_column(self, name: str, data_type: str, constraints: str = ""):
        self.columns.append({
            "name": name,
            "type": data_type,
            "constraints": constraints
        })
    
    def add_foreign_key(self, column: str, ref_table: str, ref_column: str):
        foreign_key = {
            "column": column,
            "references_table": ref_table,
            "references_column": ref_column
        }
        if foreign_key not in self.foreign_keys:  # declared both inline and as a table constraint
            self.foreign_keys.append(foreign_key)
    
    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "columns": self.columns,
            "primary_key": self.primary_key,
            "foreign_keys": self.foreign_keys
        }


def quote_name(name: str) -> str:
    """Quote names such as "unit price" so the model sees that they need quoting."""
    return name if re.fullmatch(r"\w+", name) else f'"{name}"'


def create_table_statements(schema_text: str) -> List[str]:
    """The CREATE TABLE statements in the schema text, without leading comments or exact repeats."""
    statements = []
    seen = set()
    for statement in sqlparse.split(schema_text or ""):
        text = _LEADING_COMMENTS.sub("", statement).strip()
        fingerprint = " ".join(text.rstrip(";").split()).lower()
        if _CREATE_TABLE.match(text) and fingerprint not in seen:
            seen.add(fingerprint)
            statements.append(text)
    return statements


def parse_table(statement: str, dialect: Optional[str] = None) -> Optional[TableInfo]:
    """Parse one CREATE TABLE with the first dialect that reads it (the caller's first), or None."""
    for candidate in dict.fromkeys(([dialect] if dialect else []) + list(DDL_DIALECTS)):
        try:
            tree = sqlglot.parse_one(statement, read=candidate)
        except Exception:  # ParseError, TokenError or RecursionError: try the next dialect
            continue
        if isinstance(tree, exp.Create) and isinstance(tree.this, exp.Schema):
            table = _table_from_ast(tree.this)
            if table.columns:
                return table
    return None


def _table_from_ast(schema: exp.Schema) -> TableInfo:
    table = TableInfo(schema.this.name)
    table.qualifier = schema.this.db
    for item in schema.expressions:
        if isinstance(item, exp.Identifier):  # SQLite allows columns without a type
            table.add_column(item.name, "")
        elif isinstance(item, exp.ColumnDef):
            kind = item.args.get("kind")
            table.add_column(
                item.name,
                kind.sql() if kind else "",
                " ".join(c.sql() for c in item.args.get("constraints") or []),
            )
            for constraint in item.args.get("constraints") or []:
                if isinstance(constraint.kind, exp.PrimaryKeyColumnConstraint):
                    table.primary_keys.append(item.name)
                elif isinstance(constraint.kind, exp.Reference):
                    _add_reference(table, [item.name], constraint.kind)
        else:  # table-level constraint, possibly wrapped in CONSTRAINT name (...)
            for key in item.find_all(exp.PrimaryKey):
                table.primary_keys.extend(column.name for column in key.expressions)
            for key in item.find_all(exp.ForeignKey):
                if key.args.get("reference"):
                    _add_reference(table, [c.name for c in key.expressions], key.args["reference"])
    return table


def _add_reference(table: TableInfo, columns: List[str], reference: exp.Reference) -> None:
    target = reference.this
    referenced = target.expressions if isinstance(target, exp.Schema) else []
    parent = target.this if isinstance(target, exp.Schema) else target
    table.add_foreign_key(", ".join(columns), parent.name, ", ".join(c.name for c in referenced))


def parse_schema(schema_text: str, dialect: Optional[str] = None) -> List[TableInfo]:
    """Parse every CREATE TABLE statement that a supported dialect can read."""
    parsed = (parse_table(statement, dialect) for statement in create_table_statements(schema_text))
    return [table for table in parsed if table]


def format_schema_for_prompt(schema_text: str, dialect: Optional[str] = None) -> str:
    """
    Format schema into a clear, structured format for the LLM prompt.
    
    Args:
        schema_text: Raw SQL schema
        
    Returns:
        Formatted schema string
    """
    tables = parse_schema(schema_text, dialect)

    # A table the parser could not read must not vanish from the prompt.
    if not tables or len(tables) != len(create_table_statements(schema_text)):
        return f"Raw Schema:\n{schema_text}"
    
    output = []
    output.append("DATABASE SCHEMA:")
    output.append("=" * 50)
    
    for table in tables:
        qualifier = f"{table.qualifier}." if table.qualifier else ""
        output.append(f"\nTable: {qualifier}{quote_name(table.name)}")
        output.append("-" * 30)
        
        # Columns
        output.append("Columns:")
        for col in table.columns:
            pk_marker = " [PK]" if col["name"] in table.primary_keys else ""
            output.append(f"  - {quote_name(col['name'])}: {col['type'] or 'ANY'}{pk_marker}")
        
        # Foreign Keys
        if table.foreign_keys:
            output.append("Foreign Keys:")
            for fk in table.foreign_keys:
                output.append(
                    f"  - {fk['column']} -> {reference_target(fk)}"
                )
    
    output.append("\n" + "=" * 50)
    
    # Also include relationships summary
    relationships = extract_relationships(tables)
    if relationships:
        output.append("\nRELATIONSHIPS:")
        for rel in relationships:
            output.append(f"  {rel}")
    
    return "\n".join(output)


def reference_target(foreign_key: Dict) -> str:
    column = foreign_key["references_column"]
    return foreign_key["references_table"] + (f".{column}" if column else "")


def extract_relationships(tables: List[TableInfo]) -> List[str]:
    """
    Extract and describe relationships between tables.
    
    Args:
        tables: List of parsed TableInfo objects
        
    Returns:
        List of relationship descriptions
    """
    relationships = []
    
    for table in tables:
        for fk in table.foreign_keys:
            relationships.append(
                f"{table.name}.{fk['column']} references {reference_target(fk)}"
            )
    
    return relationships
