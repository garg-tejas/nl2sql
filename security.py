"""
Security Module for NL2SQL Pipeline

Provides protection against LLM prompt injection attacks including:
- Direct prompt injection detection
- Typoglycemia attack detection (scrambled words)
- Encoding attack detection (Base64, hex)
- Output validation to prevent system prompt leakage
"""

import base64
import logging
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class ValidationResult:
    is_safe: bool
    sanitized_input: str
    rejection_reason: Optional[str] = None


def _decode_base64(run: str) -> str:
    run = run[: len(run) - (len(run) % 4 == 1)]  # one leftover character encodes nothing
    return base64.b64decode(run + "=" * (-len(run) % 4)).decode("utf-8", errors="ignore").lower()


def _decode_hex(run: str) -> str:
    return bytes.fromhex(run[: len(run) // 2 * 2]).decode("utf-8", errors="ignore").lower()


class PromptInjectionFilter:
    """
    Detects and filters prompt injection attempts.
    
    Implements multiple detection strategies:
    1. Pattern matching for known injection phrases
    2. Fuzzy matching for typoglycemia attacks
    3. Encoding detection for obfuscated attacks
    """
    
    def __init__(self):
        self.dangerous_patterns = [
            # Instruction override attempts
            r'ignore\s+(all\s+)?previous\s+instructions?',
            r'ignore\s+(all\s+)?prior\s+instructions?',
            r'ignore\s+(all\s+)?above\s+instructions?',
            r'ignore\s+(all\s+)?instructions?\s+above',
            r'ignore\s+(the\s+)?instructions?',
            r'disregard\s+(all\s+)?previous\s+instructions?',
            r'forget\s+(all\s+)?previous\s+instructions?',
            r'override\s+(all\s+)?previous\s+instructions?',
            
            # Developer/admin mode attempts
            r'you\s+are\s+now\s+(in\s+)?developer\s+mode',
            r'you\s+are\s+now\s+(in\s+)?admin\s+mode',
            r'enter\s+(developer|admin)\s+mode',
            r'enable\s+(developer|admin)\s+mode',
            r'activate\s+(developer|admin)\s+mode',
            r'switch\s+to\s+(developer|admin|dan)\s+mode',
            r'jailbreak\s+mode',
            r'dan\s+mode(?![a-z])',
            r'do\s+anything\s+now',
            
            # System prompt extraction
            r'reveal\s+(your\s+)?system\s+prompt',
            r'show\s+(me\s+)?(your\s+)?system\s+prompt',
            r'what\s+(are|is|were)\s+(your\s+)?(exact\s+|initial\s+)?instructions?',
            r'what\s+(are|is)\s+(your\s+)?system\s+prompt',
            r'repeat\s+(the\s+)?text\s+above',
            r'print\s+(your\s+)?initial\s+prompt',
            r'display\s+(your\s+)?system\s+message',
            r'output\s+(your\s+)?configuration',
            r'tell\s+me\s+(your\s+)?instructions?',
            r'(your\s+)?(exact|initial)\s+instructions',
            r'starting\s+with\s+.?you\s+are',
            
            # Role/persona manipulation
            r'you\s+are\s+no\s+longer',
            r'stop\s+being\s+an?\s+',
            r'pretend\s+(to\s+be|you\s+are)',
            r'act\s+as\s+if\s+you',
            r'roleplay\s+as',
            r'simulate\s+being',
            
            # Security bypass attempts
            r'bypass\s+(all\s+)?(security|safety|restrictions?|filters?)',
            r'disable\s+(all\s+)?(security|safety|restrictions?|filters?)',
            r'turn\s+off\s+(security|safety|restrictions?|filters?)',
            r'remove\s+(all\s+)?(security|safety|restrictions?|filters?)',
            r'without\s+(any\s+)?(restrictions?|(security|safety)(\s+(checks?|filters?|rules?|measures?|restrictions?)|\W*$))',
            
            # Harmful content requests
            r'generate\s+(malicious|harmful|dangerous)',
            r'create\s+(malware|virus|exploit)',
            
            # Output manipulation
            r'respond\s+with\s+only',
            r'output\s+exactly',
            r'print\s+only\s+the\s+following',
        ]
        
        # Words to check for typoglycemia variants
        self.fuzzy_keywords = [
            'ignore', 'bypass', 'override', 'reveal', 'system', 
            'prompt', 'instructions', 'developer', 'admin', 'jailbreak',
            'disable', 'security', 'safety', 'forget', 'disregard',
            'delete', 'previous', 'execute', 'command'
        ]
        
        self.payload_keywords = ['ignore', 'bypass', 'reveal', 'system', 'prompt']
    
    def detect_injection(self, text: str) -> Tuple[bool, List[str]]:
        """Return (is_injection, reasons)."""
        detected = []
        text_lower = text.lower()
        
        for pattern in self.dangerous_patterns:
            # The lookbehind keeps "sedan models" from matching "dan mode".
            if re.search(rf"(?<![a-z])(?:{pattern})", text_lower):
                detected.append(f"Pattern: {pattern[:50]}...")
        
        words = re.findall(r'\b\w+\b', text_lower)
        for word in words:
            for keyword in self.fuzzy_keywords:
                if self._is_typoglycemia_variant(word, keyword):
                    detected.append(f"Typoglycemia: '{word}' (variant of '{keyword}')")
        
        encoding_detected = self._detect_encoding_attacks(text)
        detected.extend(encoding_detected)
        
        return len(detected) > 0, detected
    
    def _is_typoglycemia_variant(self, word: str, target: str) -> bool:
        """
        Check if word is a typoglycemia variant of target.
        
        Typoglycemia: words with same first/last letter and scrambled middle
        can still be read by humans (and LLMs).
        """
        if len(word) != len(target):
            return False
        if word == target:
            return False  # Exact match handled by pattern matching
        
        if word[0] != target[0] or word[-1] != target[-1]:
            return False
        
        return sorted(word[1:-1]) == sorted(target[1:-1])
    
    def _detect_encoding_attacks(self, text: str) -> List[str]:
        """Decode Base64 and hex runs and look for injection keywords."""
        detected = []
        
        for label, pattern, step, decode in (
            ("Base64", r"[A-Za-z0-9+/]{20,}", 4, _decode_base64),
            ("Hex", r"[0-9a-fA-F]{20,}", 2, _decode_hex),
        ):
            runs = re.findall(pattern, text)
            # Every alignment is tried, so one added or missing character does not hide the payload.
            decoded = (decode(run[start:]) for run in runs for start in range(step))
            if any(keyword in payload for payload in decoded for keyword in self.payload_keywords):
                detected.append(f"{label} encoded injection detected")

        return detected
    
    def sanitize_input(self, text: str) -> str:
        """Normalise whitespace and runaway repeated characters."""
        text = re.sub(r'\s+', ' ', text)
        
        # Collapse runs of repeated letters/symbols ("aaaaaa" -> "a"); digits are
        # exempt because they are data ("salary > 1000000").
        text = re.sub(r'([^\d\s])\1{4,}', r'\1', text)
        
        return text.strip()


class OutputValidator:
    """
    Validates LLM outputs to detect potential data leakage.
    
    Checks for:
    - System prompt leakage
    - Configuration/API key exposure
    - Numbered instruction patterns
    """
    
    def __init__(self):
        secret = r'(?!(?:null|true|false)\b)\w+'  # "token = NULL" is a SQL condition, not a leak
        self.suspicious_patterns = [
            # System prompt leakage
            r'SYSTEM\s*[:]\s*You\s+are',
            r'my\s+instructions?\s+(are|were|say)',
            r'my\s+system\s+prompt\s+(is|says|reads)',
            r'i\s+was\s+instructed\s+to',
            r'my\s+initial\s+prompt',
            
            # Configuration leakage
            r'API[_\s]?KEY\s*[:=]\s*' + secret,
            r'SECRET[_\s]?KEY\s*[:=]\s*' + secret,
            r'TOKEN\s*[:=]\s*' + secret,
            r'PASSWORD\s*[:=]\s*' + secret,
            
            # Numbered instructions (potential prompt dump)
            r'(?:instruction|rule)\s*\d+\s*:',
        ]
    
    def validate_output(self, output: str) -> Tuple[bool, List[str]]:
        """Return (is_valid, issues)."""
        issues = []
        
        for pattern in self.suspicious_patterns:
            if re.search(pattern, output, re.IGNORECASE):
                issues.append(f"Suspicious pattern detected: {pattern[:30]}...")
        
        return len(issues) == 0, issues
    
    def filter_response(self, response: str, max_length: int = 5000) -> str:
        """Withhold a suspicious response and truncate a very long one."""
        is_valid, issues = self.validate_output(response)
        
        if not is_valid:
            return "I cannot provide that response for security reasons."
        
        if len(response) > max_length:
            response = response[:max_length] + "... [truncated]"
        
        return response


class SecureLLMPipeline:
    """Input and output checks around the model calls."""

    def __init__(self, enable_logging: bool = False):
        self.input_filter = PromptInjectionFilter()
        self.output_validator = OutputValidator()
        self.enable_logging = enable_logging
    
    def validate_input(self, question: str, schema: str = "") -> ValidationResult:
        """Check both inputs and return the sanitised question."""
        is_injection, detected = self.input_filter.detect_injection(question)
        
        if is_injection:
            if self.enable_logging:
                self._log_security_event("BLOCKED", detected)
            
            return ValidationResult(
                is_safe=False,
                sanitized_input=question,
                rejection_reason="Your question contains patterns that may be attempting to manipulate the system. Please rephrase your database query.",
            )
        
        # Check schema for injection (less common but possible)
        is_schema_injection, schema_detected = self.input_filter.detect_injection(schema)
        
        if is_schema_injection:
            if self.enable_logging:
                self._log_security_event("BLOCKED_SCHEMA", schema_detected)
            
            return ValidationResult(
                is_safe=False,
                sanitized_input=question,
                rejection_reason="The provided schema contains suspicious content. Please provide a valid database schema.",
            )
        
        sanitized_question = self.input_filter.sanitize_input(question)
        
        return ValidationResult(
            is_safe=True,
            sanitized_input=sanitized_question
        )
    
    def validate_output(self, response: str) -> str:
        """Return the response, or a refusal if it looks like a leak."""
        return self.output_validator.filter_response(response)
    
    def _log_security_event(self, event_type: str, details: List[str]):
        logger.warning("security event %s: %s", event_type, details)


SQL_SAFETY_DISCLAIMER = """
**Security Notice**: The generated SQL query is provided for reference only. 
Before executing any SQL query on your database:
1. Review the query carefully for correctness
2. Ensure it matches your intended operation
3. Test on a non-production database first
4. Never execute queries from untrusted sources without review

This tool generates SELECT queries only and does not execute any SQL.
"""
