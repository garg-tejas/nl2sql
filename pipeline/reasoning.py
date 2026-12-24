"""
Chain-of-Thought Reasoning Module

Breaks down natural language questions into logical steps for SQL generation.
"""

from config import REASONING_PROMPT
from utils.openai_client import get_client


def plan_query(question: str, formatted_schema: str) -> str:
    """
    Generate step-by-step reasoning for how to construct the SQL query.
    
    Uses chain-of-thought prompting to break down:
    1. Required tables
    2. Columns to select
    3. Joins needed
    4. Filters/conditions
    5. Aggregations/groupings
    
    Args:
        question: Natural language question
        formatted_schema: Formatted database schema
        
    Returns:
        Step-by-step reasoning text
    """
    client = get_client()
    
    prompt = REASONING_PROMPT.format(
        schema=formatted_schema,
        question=question
    )
    
    reasoning = client.generate_text(prompt)
    
    return reasoning
