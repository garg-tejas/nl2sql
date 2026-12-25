"""Explain the SQL in plain English."""

from config import ANSWER_GENERATION_PROMPT
from utils.openai_client import get_client


def generate_answer(question: str, sql: str, reasoning: str) -> str:
    """Explain what the SQL query does."""
    client = get_client()
    
    prompt = ANSWER_GENERATION_PROMPT.format(
        question=question,
        sql=sql,
        reasoning=reasoning
    )
    
    response = client.generate_text(prompt, max_tokens=512)
    
    return clean_answer(response)


def clean_answer(answer: str) -> str:
    """Strip a leading label."""
    answer = answer.strip()
    
    prefixes_to_remove = [
        "Here's the explanation:",
        "Here is the explanation:",
        "Answer:",
        "Explanation:",
    ]
    
    for prefix in prefixes_to_remove:
        if answer.lower().startswith(prefix.lower()):
            answer = answer[len(prefix):].strip()
    
    return answer
