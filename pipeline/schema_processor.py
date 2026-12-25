"""
Schema Processor Module

Parses and formats database schemas (CREATE TABLE statements) for LLM consumption.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

import sqlglot
import sqlparse
from sqlglot import exp

DDL_DIALECTS = ("sqlite", "postgres", "mysql", "tsql")
_CREATE_TABLE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:GLOBAL|LOCAL|TEMP|TEMPORARY|UNLOGGED|FOREIGN|EXTERNAL|VIRTUAL|TRANSIENT)\s+)*TABLE\b",
    re.IGNORECASE,
)
_CREATE_VIEW = re.compile(
    r"CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:(?:TEMP|TEMPORARY|MATERIALIZED|RECURSIVE|"
    r"ALGORITHM\s*=\s*\w+|DEFINER\s*=\s*\S+|SQL\s+SECURITY\s+\w+)\s+)*VIEW\b",
    re.IGNORECASE,
)
_ALTER_TABLE = re.compile(r"ALTER\s+(?:FOREIGN\s+)?TABLE\b", re.IGNORECASE)
# ALTERs that add keys or change names matter; OWNER TO, ENABLE TRIGGER and the like do not.
_CHANGE = re.compile(r"\b(?:ADD|DROP|RENAME|CHANGE)\b", re.IGNORECASE)
_NAME_CHANGE = re.compile(
    r"\b(?:RENAME|CHANGE|(?:ADD|DROP)\b(?!\s+(?:CONSTRAINT|PRIMARY|FOREIGN|UNIQUE|INDEX|KEY|CHECK|FULLTEXT"
    r"|SPATIAL|DEFAULT|NOT|IDENTITY|EXPRESSION)\b))",
    re.IGNORECASE,
)
_ADD_INDEX = re.compile(r"\bADD\s+(?:INDEX|KEY)\s+\S+\s*\(\s*[^\d\s)]", re.IGNORECASE)
_WITH_DATA = re.compile(r"\s+WITH\s+(?:NO\s+)?DATA\s*;?\s*\Z", re.IGNORECASE)
_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)+", re.DOTALL)


class TableInfo:
    """Represents a parsed database table."""
    
    def __init__(self, name: str):
        self.name = name
        self.columns: List[Dict] = []
        self.qualifier = ""  # "public" in CREATE TABLE public.users
        self.primary_keys: List[str] = []
        self.foreign_keys: List[Dict] = []
        self.ddl = ""  # the statement as written; empty once an ALTER TABLE has added columns
    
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


@dataclass
class ParsedSchema:
    tables: List[TableInfo] = field(default_factory=list)
    views: List[str] = field(default_factory=list)
    unread_tables: List[str] = field(default_factory=list)  # CREATE TABLEs no dialect can read
    unread_changes: List[str] = field(default_factory=list)  # ALTER TABLEs not folded into a table

    @property
    def names_known(self) -> bool:
        return not any(_NAME_CHANGE.search(change) for change in self.unread_changes)


def _statements(schema_text: str) -> Iterator[str]:
    """Statements without leading comments or exact repeats."""
    seen = set()
    for statement in sqlparse.split(schema_text or ""):
        text = _LEADING_COMMENTS.sub("", statement).strip()
        fingerprint = " ".join(text.rstrip(";").split()).lower()
        if fingerprint not in seen:
            seen.add(fingerprint)
            yield text


def _syntax_trees(statement: str, dialect: Optional[str]) -> Iterator[exp.Expression]:
    """The statement as each supported dialect that can parse it reads it, the caller's first."""
    for candidate in dict.fromkeys(([dialect] if dialect else []) + list(DDL_DIALECTS)):
        try:
            tree = sqlglot.parse_one(statement, read=candidate)
        except Exception:  # ParseError, TokenError or RecursionError: try the next dialect
            continue
        yield tree


def parse_schema(schema_text: str, dialect: Optional[str] = None) -> ParsedSchema:
    """Read tables and views, folding ALTER TABLE into the tables. What cannot be read is kept as text."""
    schema = ParsedSchema()
    changes = []
    for statement in _statements(schema_text):
        if _CREATE_TABLE.match(statement):
            table = _parse_table(statement, dialect)
            if table:
                schema.tables.append(table)
            else:
                schema.unread_tables.append(statement)
        elif _CREATE_VIEW.match(statement):
            schema.views.append(statement)
        elif _ALTER_TABLE.match(statement) and _CHANGE.search(statement):
            changes.append(statement)

    tables = {table.name.lower(): table for table in schema.tables}
    schema.unread_changes = [change for change in changes if not _apply_change(change, tables, dialect)]
    return schema


def _parse_table(statement: str, dialect: Optional[str]) -> Optional[TableInfo]:
    for tree in _syntax_trees(statement, dialect):
        if isinstance(tree, exp.Create) and isinstance(tree.this, exp.Schema):
            table = TableInfo(tree.this.this.name)
            table.qualifier = tree.this.this.db
            table.ddl = statement
            for item in tree.this.expressions:
                _add_item(table, item)
            if table.columns:
                return table
    return None


def _apply_change(statement: str, tables: Dict[str, TableInfo], dialect: Optional[str]) -> bool:
    """Add the columns and keys of an ALTER TABLE to its table; False if it does anything else."""
    if _ADD_INDEX.search(statement):  # some dialects read "ADD KEY k (a)" as a column named KEY
        return True
    for tree in _syntax_trees(statement, dialect):
        table = tables.get(tree.this.name.lower()) if isinstance(tree, exp.Alter) else None
        if not table:
            continue
        items = [
            item
            for action in tree.args["actions"]
            for item in (action.expressions if isinstance(action, exp.Schema) else [action])
        ]
        if all(isinstance(item, (exp.ColumnDef, exp.AddConstraint)) for item in items):
            known = {column["name"].lower() for column in table.columns}
            for item in items:
                if isinstance(item, exp.AddConstraint):
                    _add_item(table, item)
                elif item.name.lower() not in known:  # ADD COLUMN IF NOT EXISTS
                    _add_item(table, item)
                    table.ddl = ""
            return True
    return False


def parse_view(statement: str, dialect: Optional[str] = None) -> Optional[Tuple[TableInfo, exp.Query]]:
    """A view and its query. The view has no columns when the statement does not name them all."""
    for tree in _syntax_trees(_WITH_DATA.sub("", statement), dialect):
        if isinstance(tree, exp.Create) and isinstance(tree.expression, exp.Query):
            named = isinstance(tree.this, exp.Schema)
            target, query = tree.this.this if named else tree.this, tree.expression
            view = TableInfo(target.name)
            view.qualifier = target.db
            names = [c.name for c in tree.this.expressions] if named else query.named_selects
            if named or (not query.is_star and all(names)):
                for name in names:
                    view.add_column(name, "")
            return view, query
    return None


def _add_item(table: TableInfo, item: exp.Expression) -> None:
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


def _add_reference(table: TableInfo, columns: List[str], reference: exp.Reference) -> None:
    target = reference.this
    referenced = target.expressions if isinstance(target, exp.Schema) else []
    parent = target.this if isinstance(target, exp.Schema) else target
    table.add_foreign_key(", ".join(columns), parent.name, ", ".join(c.name for c in referenced))


def format_schema_for_prompt(schema_text: str, dialect: Optional[str] = None) -> str:
    """
    Format schema into a clear, structured format for the LLM prompt.
    
    Args:
        schema_text: Raw SQL schema
        
    Returns:
        Formatted schema string
    """
    schema = parse_schema(schema_text, dialect)
    tables = schema.tables

    # A table the parser could not read must not vanish from the prompt.
    if not tables or schema.unread_tables:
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

    for title, statements in (("VIEWS:", schema.views), ("SCHEMA CHANGES:", schema.unread_changes)):
        if statements:
            output.extend([f"\n{title}", *statements])
    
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
