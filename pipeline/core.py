"""
NL2SQL Core Pipeline

The core pipeline logic used by both the Flask app and benchmarks.
This ensures consistent behavior across all execution paths.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from config import SUPPORTED_DIALECTS
from utils.openai_client import LLMError, LLMRateLimitError

from pipeline.schema_processor import format_schema_for_prompt
from pipeline.reasoning import plan_query
from pipeline.sql_generator import generate_sql, format_sql
from pipeline.verifier import verify_and_correct
from pipeline.answer_generator import generate_answer
from security import SecureLLMPipeline, SQL_SAFETY_DISCLAIMER

logger = logging.getLogger(__name__)


@dataclass
class PipelineResult:
    """Result from the NL2SQL pipeline."""
    success: bool
    sql: str = ""
    reasoning: str = ""
    answer: str = ""
    is_valid: bool = True
    corrections_made: int = 0
    verification_notes: list = field(default_factory=list)
    error: str = ""
    security_blocked: bool = False
    disclaimer: str = SQL_SAFETY_DISCLAIMER
    schema_checked: bool = True
    upstream_error: bool = False
    rate_limited: bool = False
    answer_error: str = ""


class NL2SQLPipeline:
    """Converts natural language to SQL."""
    
    def __init__(self, enable_security_logging: bool = False, use_reasoning: bool = False):
        # Planning lowered accuracy on Spider, so it is off unless a benchmark asks for it.
        self.use_reasoning = use_reasoning
        self.security = SecureLLMPipeline(enable_logging=enable_security_logging)
    
    def generate(
        self,
        question: str,
        schema: str,
        include_answer: bool = True,
        dialect: Optional[str] = None,
    ) -> PipelineResult:
        """Run the pipeline.
        schema: DDL (tables, views, ALTER TABLE).
        dialect: a key of SUPPORTED_DIALECTS, or None to leave it open."""
        if not schema or not schema.strip():
            return PipelineResult(
                success=False,
                error="Please provide a database schema"
            )
        
        if not question or not question.strip():
            return PipelineResult(
                success=False,
                error="Please provide a question"
            )
        
        if dialect is not None and dialect not in SUPPORTED_DIALECTS:
            return PipelineResult(
                success=False,
                error=f"Unsupported dialect. Choose one of: {', '.join(SUPPORTED_DIALECTS)}."
            )

        question = question.strip()
        schema = schema.strip()
        
        validation = self.security.validate_input(question, schema)
        
        if not validation.is_safe:
            return PipelineResult(
                success=False,
                error=validation.rejection_reason,
                security_blocked=True
            )
        
        question = validation.sanitized_input
        
        try:
            formatted_schema = format_schema_for_prompt(schema, dialect)
            
            plan = plan_query(question, formatted_schema) if self.use_reasoning else ""

            # Security: the leakage filter applies to what the user sees. Generation gets the
            # original plan, or a filtered one would silently replace it with a refusal.
            reasoning = self.security.validate_output(plan)

            sql = generate_sql(question, formatted_schema, plan, dialect)
            
            verification = verify_and_correct(sql, question, schema, dialect)

            if not verification.parseable:
                return PipelineResult(
                    success=False,
                    error="The model did not produce SQL that could be parsed, so nothing was returned.",
                    reasoning=reasoning,
                )
            if not verification.read_only:
                return PipelineResult(
                    success=False,
                    error="The generated query was rejected because it is not a read-only SELECT.",
                    security_blocked=True,
                    reasoning=reasoning,
                )

            final_sql = format_sql(verification.sql)

            answer = answer_error = ""
            if include_answer:
                try:
                    answer = self.security.validate_output(generate_answer(question, final_sql, plan))
                except LLMError as exc:  # the verified SQL is still worth returning
                    logger.warning("Explanation failed: %s", exc)
                    answer_error = str(exc)
            
            return PipelineResult(
                success=True,
                sql=final_sql,
                reasoning=reasoning,
                answer=answer,
                is_valid=verification.is_valid,
                corrections_made=verification.corrections_made,
                verification_notes=verification.errors,
                schema_checked=verification.schema_checked,
                answer_error=answer_error,
            )

        except LLMError as e:
            return PipelineResult(
                success=False, error=str(e), upstream_error=True, rate_limited=isinstance(e, LLMRateLimitError)
            )
