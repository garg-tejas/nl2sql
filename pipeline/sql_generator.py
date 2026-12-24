"""
SQL Generator Module

Generates SQL queries from natural language questions using LLM.
"""

import re

import sqlparse

from config import SQL_GENERATION_PROMPT, dialect_hint
from utils.openai_client import get_client


def generate_sql(question: str, formatted_schema: str, reasoning: str, dialect: str | None = None) -> str:
    """
    Generate a SQL query based on the question, schema, and reasoning.
    
    Args:
        question: Natural language question
        formatted_schema: Formatted database schema
        reasoning: Chain-of-thought reasoning steps
        dialect: Target SQL dialect, if the caller chose one
        
    Returns:
        Generated SQL query
    """
    client = get_client()
    
    prompt = SQL_GENERATION_PROMPT.format(
        schema=formatted_schema,
        question=question,
        reasoning=reasoning,
        dialect_hint=dialect_hint(dialect),
    )
    
    response = client.generate_text(prompt)
    
    # Extract SQL from response
    sql = extract_sql_from_response(response)
    
    return sql


_FENCED = re.compile(r"```[ \t]*[\w+-]*[ \t]*\n?(.*?)(?:```|\Z)", re.DOTALL)
_THINKING = re.compile(r"<think>.*?(?:</think>|\Z)", re.DOTALL | re.IGNORECASE)
# "WITH" must introduce a CTE, so prose such as "With this approach ..." is not taken for SQL.
_SQL_START = re.compile(
    r"""^[ \t]*(?:\(\s*)*(?:
        WITH\s+(?:RECURSIVE\s+)?["`\[]?\w+["`\]]?\s*(?:\([^)]*\)\s*)?AS\b
        | (?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)\b
    )""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
_STATEMENT = re.compile(
    r"(?:--|/\*|\(|(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|"
    r"COPY|CALL|EXEC|EXECUTE|ATTACH|DETACH|PRAGMA|VACUUM|SET|BEGIN|COMMIT)\b)",
    re.IGNORECASE,
)
# A paragraph after the final semicolon is commentary unless it starts another statement.
_TRAILING_PROSE = re.compile(r";[ \t]*\n\s*(?=\S)", re.DOTALL)


def extract_sql_from_response(response: str) -> str:
    """
    Pull the SQL out of a model reply.

    Handles raw SQL, fenced code in any language tag (closed or cut off), a leading
    <think> block, and SQL surrounded by explanations. Extra statements are kept so that
    the read-only guard sees, and rejects, everything the model tried to run.
    """
    response = _THINKING.sub("", response).strip()
    fenced = _FENCED.search(response)
    if fenced and fenced.group(1).strip():
        return fenced.group(1).strip()

    start = _SQL_START.search(response)
    if not start:
        return response
    sql = response[start.start():].strip()
    for boundary in _TRAILING_PROSE.finditer(sql):
        if not _STATEMENT.match(sql[boundary.end():]):
            sql = sql[: boundary.start()]
            break
    return sql.rstrip().rstrip(";") + ";"


def format_sql(sql: str) -> str:
    """Reindent only. Changing case is unsafe: table names are case-sensitive in MySQL on Linux,
    and sqlparse takes names such as `audit` for keywords."""
    return sqlparse.format(sql, reindent=True)
