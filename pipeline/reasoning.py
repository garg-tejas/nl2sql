"""Chain-of-thought planning."""

from config import REASONING_PROMPT
from utils.openai_client import get_client


def plan_query(question: str, formatted_schema: str) -> str:
    """Plan the query step by step."""
    client = get_client()
    
    prompt = REASONING_PROMPT.format(
        schema=formatted_schema,
        question=question
    )
    
    reasoning = client.generate_text(prompt)
    
    return reasoning
