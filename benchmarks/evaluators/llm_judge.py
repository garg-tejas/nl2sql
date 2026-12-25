"""
LLM-as-Judge for SQL Semantic Equivalence

Implements semantic SQL comparison using LLM as a judge.
Based on best practices from "How to Use LLM as a Judge (Without Getting Burned)".

Key principles applied:
1. Reference-based evaluation (compare against gold SQL)
2. Require reasoning before scores
3. Clear rubric with specific criteria
4. Structured output format
"""

import re
import json
from dataclasses import dataclass
from typing import Optional


@dataclass
class JudgeResult:
    is_equivalent: Optional[bool]  # None when the judge call failed or its reply was unusable
    score: int  # 0-5 scale
    reasoning: str


# Reference-based SQL equivalence prompt with clear rubric
SQL_JUDGE_PROMPT = """You are an expert SQL evaluator. Your task is to determine if two SQL queries are SEMANTICALLY EQUIVALENT - meaning they would return the same results when executed on the same database.

## Evaluation Criteria

Analyze these components:

### 1. Tables & Joins (0-1 points)
- 0: Different tables or incompatible join logic
- 1: Same tables with equivalent join conditions

### 2. Selected Columns (0-1 points)  
- 0: Different columns or aggregations
- 1: Same columns/aggregations (order doesn't matter)

### 3. WHERE Conditions (0-1 points)
- 0: Different filter logic
- 1: Equivalent filter conditions

### 4. GROUP BY / ORDER BY (0-1 points)
- 0: Different grouping or ordering that changes results
- 1: Equivalent grouping and ordering

### 5. Overall Logic (0-1 points)
- 0: Queries would return different results
- 1: Queries are logically equivalent

## Important Notes
- IGNORE differences in: capitalization, whitespace, alias names, quote styles
- Column order in SELECT doesn't matter for equivalence
- Different syntax for same logic (e.g., INNER JOIN vs JOIN) is equivalent

## Input

**Question:** {question}

**Gold SQL (Reference):**
```sql
{gold_sql}
```

**Predicted SQL (To Evaluate):**
```sql
{predicted_sql}
```

## Instructions
1. Analyze each component systematically
2. Provide specific reasoning with examples from both queries
3. Score each criterion
4. Determine overall equivalence

## Output Format (JSON)

```json
{{
    "analysis": {{
        "tables_joins": {{
            "gold": "<tables and joins in gold>",
            "predicted": "<tables and joins in predicted>",
            "equivalent": true/false,
            "score": 0 or 1,
            "reason": "<explanation>"
        }},
        "selected_columns": {{
            "gold": "<columns in gold>",
            "predicted": "<columns in predicted>", 
            "equivalent": true/false,
            "score": 0 or 1,
            "reason": "<explanation>"
        }},
        "where_conditions": {{
            "gold": "<conditions in gold>",
            "predicted": "<conditions in predicted>",
            "equivalent": true/false,
            "score": 0 or 1,
            "reason": "<explanation>"
        }},
        "groupby_orderby": {{
            "gold": "<grouping/ordering in gold>",
            "predicted": "<grouping/ordering in predicted>",
            "equivalent": true/false,
            "score": 0 or 1,
            "reason": "<explanation>"
        }},
        "overall_logic": {{
            "equivalent": true/false,
            "score": 0 or 1,
            "reason": "<final determination>"
        }}
    }},
    "total_score": <0-5>,
    "is_equivalent": true/false,
    "confidence": "high" | "medium" | "low",
    "summary": "<one sentence summary>"
}}
```

Respond ONLY with the JSON object, no other text."""


def create_judge_client():
    """Create the OpenAI client for judging."""
    from utils.openai_client import OpenAIClient
    return OpenAIClient()


def parse_judge_response(response: str) -> dict:
    """Parse JSON from judge response, handling markdown code blocks."""
    response = response.strip()
    if response.startswith("```"):
        match = re.search(r'```(?:json)?\s*(.*?)```', response, re.DOTALL)
        if match:
            response = match.group(1).strip()
    
    try:
        return json.loads(response)
    except json.JSONDecodeError:
        # Try to find JSON object in response
        match = re.search(r'\{.*\}', response, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
    
    raise ValueError("no JSON object in the reply")


def judge_sql_equivalence(
    question: str,
    gold_sql: str,
    predicted_sql: str,
    client=None
) -> JudgeResult:
    """Use LLM to judge if two SQL queries are semantically equivalent."""
    if client is None:
        client = create_judge_client()
    
    prompt = SQL_JUDGE_PROMPT.format(
        question=question,
        gold_sql=gold_sql,
        predicted_sql=predicted_sql
    )
    
    try:
        response = client.generate_text(prompt, max_tokens=1500, temperature=0.0)
        result = parse_judge_response(response)
        # Models sometimes quote the values: "false" must not count as a match.
        verdict = {"true": True, "false": False}[str(result["is_equivalent"]).lower()]
        score = int(result["total_score"])
        if not 0 <= score <= 5:
            raise ValueError(f"score {score} is outside 0-5")

        return JudgeResult(
            is_equivalent=verdict,
            score=score,
            reasoning=result.get("summary", ""),
        )

    except Exception as e:
        return JudgeResult(
            is_equivalent=None,
            score=0,
            reasoning=f"Judge error: {type(e).__name__}: {e}",
        )
