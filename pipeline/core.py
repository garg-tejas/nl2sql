"""
NL2SQL Core Pipeline

The core pipeline logic used by both the Flask app and benchmarks.
This ensures consistent behavior across all execution paths.
"""

import logging
from dataclasses import dataclass
from typing import Optional

from config import SUPPORTED_DIALECTS
from utils.openai_client import LLMError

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
    verification_notes: list = None
    error: str = ""
    security_blocked: bool = False
    disclaimer: str = SQL_SAFETY_DISCLAIMER
    schema_checked: bool = True
    upstream_error: bool = False

    def __post_init__(self):
        if self.verification_notes is None:
            self.verification_notes = []


class NL2SQLPipeline:
    """
    Core NL2SQL pipeline that converts natural language to SQL.
    
    This class encapsulates the entire pipeline flow and is used by:
    - Flask app (/generate endpoint)
    - Benchmark suite
    - Any other consumers
    
    This ensures identical behavior across all execution contexts.
    """
    
    def __init__(self, enable_security_logging: bool = False, use_reasoning: bool = True):
        """
        Initialize the pipeline.
        
        Args:
            enable_security_logging: Whether to log security events
            use_reasoning: Plan before generating SQL; disabled only for benchmark ablations
        """
        self.use_reasoning = use_reasoning
        self.security = SecureLLMPipeline(enable_logging=enable_security_logging)
    
    def generate(
        self,
        question: str,
        schema: str,
        include_answer: bool = True,
        dialect: Optional[str] = None,
    ) -> PipelineResult:
        """
        Run the full NL2SQL pipeline.
        
        Args:
            question: Natural language question
            schema: Database schema (CREATE TABLE statements)
            include_answer: Whether to generate human-readable answer
            dialect: Target SQL dialect (a key of SUPPORTED_DIALECTS), or None to leave it open
            
        Returns:
            PipelineResult with SQL, reasoning, and metadata
        """
        # Validate inputs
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
        
        # Step 1: Security Layer - Validate and sanitize inputs
        validation = self.security.validate_input(question, schema)
        
        if not validation.is_safe:
            return PipelineResult(
                success=False,
                error=validation.rejection_reason,
                security_blocked=True
            )
        
        # Use sanitized input
        question = validation.sanitized_input
        
        try:
            # Step 2: Process and format the schema
            formatted_schema = format_schema_for_prompt(schema, dialect)
            
            # Step 3: Generate chain-of-thought reasoning
            plan = plan_query(question, formatted_schema) if self.use_reasoning else ""

            # Security: the leakage filter applies to what the user sees. Generation gets the
            # original plan, or a filtered one would silently replace it with a refusal.
            reasoning = self.security.validate_output(plan)

            # Step 4: Generate SQL based on reasoning
            sql = generate_sql(question, formatted_schema, plan, dialect)
            
            # Step 5: Verify and correct SQL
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

            # Step 6: Generate human-readable answer (optional)
            answer = ""
            if include_answer:
                answer = generate_answer(question, final_sql, plan)
                # Security: Validate answer output
                answer = self.security.validate_output(answer)
            
            return PipelineResult(
                success=True,
                sql=final_sql,
                reasoning=reasoning,
                answer=answer,
                is_valid=verification.is_valid,
                corrections_made=verification.corrections_made,
                verification_notes=verification.errors,
                schema_checked=verification.schema_checked,
            )

        except LLMError as e:
            return PipelineResult(success=False, error=str(e), upstream_error=True)
        except Exception:
            logger.exception("Pipeline failed")
            return PipelineResult(success=False, error="The query could not be generated.")
    
    def generate_sql_only(self, question: str, schema: str) -> str:
        """
        Convenience method that returns just the SQL string.
        
        Useful for benchmarking where we only need the SQL output.
        Raises ValueError on failure.
        
        Args:
            question: Natural language question
            schema: Database schema
            
        Returns:
            Generated SQL string
            
        Raises:
            LLMError: If the model API failed
            ValueError: If generation fails for any other reason
        """
        result = self.generate(question, schema, include_answer=False)
        
        if not result.success:
            raise (LLMError if result.upstream_error else ValueError)(result.error)
        
        return result.sql
