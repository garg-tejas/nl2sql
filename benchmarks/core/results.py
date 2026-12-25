"""
Benchmark Data Classes

Defines result and report structures for benchmarking.
"""

import math
from dataclasses import dataclass, field
from typing import List, Dict, Optional


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple:
    """95% confidence interval for a proportion; stays sensible for small samples and near 0 or 1."""
    if total == 0:
        return (0.0, 0.0)
    rate = successes / total
    denominator = 1 + z * z / total
    centre = (rate + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


@dataclass
class BenchmarkResult:
    """Result of a single benchmark example."""
    question: str
    db_id: str
    gold_sql: str
    predicted_sql: str
    exact_match: bool
    execution_match: Optional[bool] = None
    llm_judge_match: Optional[bool] = None
    llm_judge_score: int = 0
    llm_judge_reasoning: str = ""
    is_valid_sql: bool = True
    error: Optional[str] = None
    latency_ms: float = 0.0
    execution_message: str = ""
    spider_style_match: Optional[bool] = None
    corrections_made: int = 0


@dataclass
class BenchmarkReport:
    """Aggregated benchmark results."""
    total_samples: int = 0
    exact_match_count: int = 0
    execution_match_count: int = 0
    llm_judge_match_count: int = 0
    llm_judge_total_score: int = 0
    llm_judge_error_count: int = 0  # judge calls that failed; left out of the judge accuracy
    valid_sql_count: int = 0
    error_count: int = 0
    total_latency_ms: float = 0.0
    results: List[BenchmarkResult] = field(default_factory=list)
    execution_protocol: Optional[Dict] = None
    text_match_protocol: Optional[Dict] = None
    run_config: Dict = field(default_factory=dict)
    
    @property
    def exact_match_accuracy(self) -> float:
        return self.exact_match_count / self.total_samples if self.total_samples > 0 else 0.0
    
    @property
    def execution_accuracy(self) -> float:
        executed = sum(1 for r in self.results if r.execution_match is not None)
        if executed == 0:
            return 0.0
        return self.execution_match_count / executed
    
    @property
    def execution_evaluated(self) -> int:
        """Samples whose gold query ran; a failed or refused prediction still counts here."""
        return sum(1 for r in self.results if r.execution_match is not None)

    @property
    def spider_style_count(self) -> int:
        return sum(1 for r in self.results if r.spider_style_match)

    @property
    def spider_style_accuracy(self) -> float:
        return self.spider_style_count / self.execution_evaluated if self.execution_evaluated else 0.0

    def latency_percentile(self, fraction: float) -> float:
        ordered = sorted(r.latency_ms for r in self.results)
        return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))] if ordered else 0.0

    @property
    def llm_judge_accuracy(self) -> float:
        judged = sum(1 for r in self.results if r.llm_judge_match is not None)
        if judged == 0:
            return 0.0
        return self.llm_judge_match_count / judged
    
    @property
    def llm_judge_avg_score(self) -> float:
        judged = sum(1 for r in self.results if r.llm_judge_match is not None)
        if judged == 0:
            return 0.0
        return self.llm_judge_total_score / judged
    
    @property
    def valid_sql_rate(self) -> float:
        return self.valid_sql_count / self.total_samples if self.total_samples > 0 else 0.0
    
    @property
    def avg_latency_ms(self) -> float:
        return self.total_latency_ms / self.total_samples if self.total_samples > 0 else 0.0
    
    def to_dict(self) -> Dict:
        return {
            "total_samples": self.total_samples,
            "exact_match_accuracy": round(self.exact_match_accuracy * 100, 2),
            "execution_accuracy": round(self.execution_accuracy * 100, 2),
            "execution_evaluated": self.execution_evaluated,
            "execution_accuracy_ci95": _percent_interval(self.execution_match_count, self.execution_evaluated),
            "spider_style_execution_accuracy": round(self.spider_style_accuracy * 100, 2),
            "spider_style_execution_accuracy_ci95": _percent_interval(
                self.spider_style_count, self.execution_evaluated
            ),
            "llm_judge_accuracy": round(self.llm_judge_accuracy * 100, 2),
            "llm_judge_avg_score": round(self.llm_judge_avg_score, 2),
            "llm_judge_error_count": self.llm_judge_error_count,
            "valid_sql_rate": round(self.valid_sql_rate * 100, 2),
            "error_count": self.error_count,
            "samples_corrected": sum(1 for r in self.results if r.corrections_made),
            "avg_latency_ms": round(self.avg_latency_ms, 2),
            "p50_latency_ms": round(self.latency_percentile(0.5), 2),
            "p95_latency_ms": round(self.latency_percentile(0.95), 2),
            "execution_protocol": self.execution_protocol,
            "text_match_protocol": self.text_match_protocol,
        }


def _percent_interval(successes: int, total: int) -> List[float]:
    return [round(bound * 100, 2) for bound in wilson_interval(successes, total)]
