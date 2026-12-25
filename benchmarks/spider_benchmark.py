"""
Spider Benchmark Runner

Main benchmark runner that coordinates data loading, pipeline execution, and evaluation.
Uses modular evaluators for different metrics.
"""

import hashlib
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional

from .core import BenchmarkResult, BenchmarkReport, SpiderDataLoader
from .core.results import wilson_interval
from .evaluators import evaluate_exact_match
from .core.normalizer import TEXT_MATCH_PROTOCOL


RESULTS_DIR = Path(__file__).parent / "results"


class PredictionStore:
    """Append-only JSONL of predictions, so a run can resume or be rescored without the model.

    The first line records the settings that shaped the predictions; a file written with other
    settings is refused rather than silently mixed into one score.
    """

    def __init__(self, path: str, settings: Dict):
        self.path = Path(path)
        self.saved: Dict[tuple, Dict] = {}
        if self.path.exists():
            text = self.path.read_text(encoding="utf-8")
            if text and not text.endswith("\n"):  # or the next entry would be glued to the cut-off line
                with self.path.open("a", encoding="utf-8") as f:
                    f.write("\n")
            header, *lines = text.splitlines() or ["{}"]
            if json.loads(header) != settings:
                raise ValueError(f"{path} was written with different settings: {header}")
            for line in lines:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:  # a line cut short by an interrupted run
                    continue
                self.saved[entry["db_id"], entry["question"]] = entry
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(settings) + "\n", encoding="utf-8")

    def get(self, sample: Dict) -> Optional[Dict]:
        return self.saved.get((sample["db_id"], sample["question"]))

    def add(self, sample: Dict, prediction: Dict) -> None:
        entry = {"db_id": sample["db_id"], "question": sample["question"], **prediction}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


class SpiderBenchmark:
    """Main benchmark runner for Spider evaluation."""
    
    def __init__(self, spider_dir: str, pipeline_func: Callable[[str, str], str] = None):
        """
        Args:
            spider_dir: Path to Spider dataset directory
            pipeline_func: Function that takes (question, schema) and returns SQL
        """
        self.loader = SpiderDataLoader(spider_dir)
        self.pipeline_func = pipeline_func
        self.spider_dir = Path(spider_dir)
        
        # Optional evaluators (set via methods)
        self._use_llm_judge = False
        self._use_execution = False
        self._databases_dir = None
        self._judge_client = None
    
    def set_pipeline(self, pipeline_func: Callable[[str, str], str]):
        """Set the pipeline function to benchmark."""
        self.pipeline_func = pipeline_func
    
    def enable_llm_judge(self, enabled: bool = True):
        """Enable LLM-as-judge evaluation."""
        self._use_llm_judge = enabled
        if enabled:
            from .evaluators.llm_judge import create_judge_client
            self._judge_client = create_judge_client()
    
    def enable_execution_eval(self, databases_dir: str):
        """
        Enable execution accuracy evaluation.
        
        Args:
            databases_dir: Path to Spider databases directory
        """
        self._use_execution = True
        self._databases_dir = databases_dir
    
    def run(
        self,
        n_samples: int = 100,
        shuffle: bool = True,
        seed: int = 42,
        verbose: bool = True,
        save_results: bool = True,
        output_dir: Path = RESULTS_DIR,
        use_llm_judge: bool = False,
        workers: int = 1,
        predictions_path: Optional[str] = None,
        settings: Optional[Dict] = None,
    ) -> BenchmarkReport:
        """
        Run the benchmark.
        
        Args:
            n_samples: Number of samples to evaluate
            shuffle: Whether to shuffle samples
            seed: Random seed for reproducibility
            verbose: Whether to print progress
            save_results: Whether to save results to file
            output_dir: Directory to save results
            use_llm_judge: Whether to use LLM as judge for semantic equivalence
            workers: Number of questions sent to the model concurrently
            predictions_path: JSONL file to resume from and append to
            settings: Model settings to record in the report and the predictions file
        
        Returns:
            BenchmarkReport with aggregated results
        """
        if self.pipeline_func is None:
            raise ValueError("Pipeline function not set. Call set_pipeline() first.")
        
        if not self.loader.load():
            raise RuntimeError("Failed to load Spider dataset")
        
        # Enable LLM judge if requested
        if use_llm_judge:
            self.enable_llm_judge(True)
        
        samples = self.loader.get_samples(n_samples, shuffle, seed)
        report = BenchmarkReport()
        report.text_match_protocol = dict(TEXT_MATCH_PROTOCOL)
        if self._use_execution:
            from .evaluators.execution import EXECUTION_PROTOCOL
            report.execution_protocol = dict(EXECUTION_PROTOCOL)
        
        if verbose:
            self._print_config(len(samples))
        
        report.run_config = {
            **(settings or {}),
            "seed": seed if shuffle else None,
            "dev_sha256": hashlib.sha256((self.spider_dir / "dev.json").read_bytes()).hexdigest(),
            "git_commit": _git_commit(),
        }
        store = PredictionStore(predictions_path, settings or {}) if predictions_path else None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            # Only the model calls run in parallel; scoring stays on this thread, in sample order.
            predictions = pool.map(lambda sample: self._predict(sample, store), samples)
            self._score_all(samples, predictions, store, report, verbose)
        if verbose:
            print("-" * 60)
            self._print_report(report)
        
        if save_results:
            self._save_results(report, output_dir)
        
        return report
    
    def _score_all(self, samples, predictions, store, report: BenchmarkReport, verbose: bool):
        for i, (sample, prediction) in enumerate(zip(samples, predictions)):
            if store and not prediction.pop("reused", False) and not prediction["upstream_error"]:
                store.add(sample, prediction)
            result = self._score(sample, prediction, report)
            report.results.append(result)
            report.total_samples += 1
            report.total_latency_ms += result.latency_ms

            if verbose and (i + 1) % 10 == 0:
                self._print_progress(i + 1, len(samples), report)

    def _predict(self, sample: dict, store: Optional[PredictionStore] = None) -> Dict:
        """Run the pipeline on one question; failures are recorded, never raised."""
        saved = store.get(sample) if store else None
        if saved:
            return {**saved, "reused": True}

        prediction = {"sql": "", "error": None, "corrections_made": 0, "upstream_error": False}
        start_time = time.time()
        try:
            output = self.pipeline_func(sample["question"], self.loader.get_schema(sample["db_id"]))
            if isinstance(output, str):
                prediction["sql"] = output
            else:
                prediction["sql"] = output.sql
                prediction["corrections_made"] = output.corrections_made
        except Exception as e:
            prediction["error"] = str(e)
            prediction["upstream_error"] = type(e).__name__ == "LLMError"
        prediction["latency_ms"] = (time.time() - start_time) * 1000
        return prediction

    def _score(self, sample: dict, prediction: Dict, report: BenchmarkReport) -> BenchmarkResult:
        """Score one prediction. A failed prediction is a wrong answer for every metric."""
        sql = prediction["sql"]
        result = BenchmarkResult(
            question=sample["question"],
            db_id=sample["db_id"],
            gold_sql=sample["query"],
            predicted_sql=sql,
            exact_match=bool(sql) and evaluate_exact_match(sample["query"], sql),
            is_valid_sql=bool(sql) and self._is_valid_sql(sql),
            error=prediction["error"],
            latency_ms=prediction["latency_ms"],
            corrections_made=prediction["corrections_made"],
        )
        if self._use_llm_judge:
            self._evaluate_llm_judge(result, result.exact_match, report)
        if self._use_execution and self._databases_dir:
            self._evaluate_execution(result, report)
        report.exact_match_count += result.exact_match
        report.valid_sql_count += result.is_valid_sql
        report.error_count += prediction["error"] is not None
        return result

    def _evaluate_llm_judge(self, result: BenchmarkResult, exact_match: bool, report: BenchmarkReport):
        """Run LLM judge evaluation on a result."""
        if exact_match:
            # Exact match implies LLM judge match
            result.llm_judge_match = True
            result.llm_judge_score = 5
            result.llm_judge_reasoning = "Exact match"
            report.llm_judge_match_count += 1
            report.llm_judge_total_score += 5
        elif result.is_valid_sql:
            from .evaluators.llm_judge import judge_sql_equivalence
            judge_result = judge_sql_equivalence(
                question=result.question,
                gold_sql=result.gold_sql,
                predicted_sql=result.predicted_sql,
                client=self._judge_client
            )
            report.llm_judge_error_count += judge_result.is_equivalent is None
            result.llm_judge_match = judge_result.is_equivalent
            result.llm_judge_score = judge_result.score
            result.llm_judge_reasoning = judge_result.reasoning
            
            if judge_result.is_equivalent:
                report.llm_judge_match_count += 1
            report.llm_judge_total_score += judge_result.score
        else:
            result.llm_judge_match = False
            result.llm_judge_reasoning = "No valid SQL to judge"

    
    def _evaluate_execution(self, result: BenchmarkResult, report: BenchmarkReport):
        """Run execution accuracy evaluation."""
        from .evaluators.execution import evaluate_execution_both
        match, spider_style, message = evaluate_execution_both(
            result.gold_sql,
            result.predicted_sql,
            result.db_id,
            self._databases_dir
        )
        result.execution_match = match
        result.spider_style_match = spider_style
        result.execution_message = message
        if match:
            report.execution_match_count += 1
    
    def _is_valid_sql(self, sql: str) -> bool:
        """Legacy field: recognize a statement type, not full SQL validity."""
        try:
            import sqlparse
            parsed = sqlparse.parse(sql.lstrip("( \t\r\n"))  # sqlparse has no type for "(SELECT ...)"
            return len(parsed) > 0 and parsed[0].get_type() != 'UNKNOWN'
        except Exception:
            return False
    
    def _print_config(self, n_samples: int):
        """Print benchmark configuration."""
        print(f"\nRunning benchmark on {n_samples} samples...")
        if self._use_llm_judge:
            print("  LLM Judge: enabled")
        if self._use_execution:
            print("  Execution Eval: local SQLite result agreement v2 (not official Spider)")
        print("-" * 60)
    
    def _print_progress(self, current: int, total: int, report: BenchmarkReport):
        """Print progress update."""
        em = report.exact_match_count / report.total_samples * 100
        if self._use_llm_judge:
            llm = report.llm_judge_accuracy * 100
            print(f"  [{current}/{total}] EM: {em:.1f}% | LLM Judge: {llm:.1f}% | Errors: {report.error_count}")
        else:
            execution = f" | Execution: {report.execution_accuracy * 100:.1f}%" if self._use_execution else ""
            print(f"  [{current}/{total}] Exact Match: {em:.1f}%{execution} | Errors: {report.error_count}")
    
    def _print_report(self, report: BenchmarkReport):
        """Print benchmark report."""
        print("\n" + "=" * 60)
        print("BENCHMARK RESULTS")
        print("=" * 60)
        print(f"  Total Samples:       {report.total_samples}")
        print(f"  Exact Match:         {report.exact_match_accuracy * 100:.2f}%")
        
        if self._use_llm_judge:
            print(f"  LLM Judge Match:     {report.llm_judge_accuracy * 100:.2f}%")
            print(f"  LLM Judge Avg Score: {report.llm_judge_avg_score:.2f}/5")
            print(f"  LLM Judge Failures:  {report.llm_judge_error_count} (not scored)")
        
        if self._use_execution:
            for label, count, rate in (
                ("Execution (strict): ", report.execution_match_count, report.execution_accuracy),
                ("Execution (Spider): ", report.spider_style_count, report.spider_style_accuracy),
            ):
                low, high = wilson_interval(count, report.execution_evaluated)
                print(
                    f"  {label} {rate * 100:.2f}% ({count}/{report.execution_evaluated}, "
                    f"95% CI {low * 100:.1f}-{high * 100:.1f})"
                )
        
        print(f"  SQL-type Recognition: {report.valid_sql_rate * 100:.2f}%")
        print(f"  Errors:              {report.error_count}")
        print(f"  Avg Latency:         {report.avg_latency_ms:.0f}ms")
        print("=" * 60)
    
    def _save_results(self, report: BenchmarkReport, output_dir: Path):
        """Save results to JSON file."""
        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = output_path / f"benchmark_{timestamp}.json"
        
        results_dict = {
            "summary": report.to_dict(),
            "timestamp": timestamp,
            "config": {
                **report.run_config,
                "llm_judge_enabled": self._use_llm_judge,
                "execution_eval_enabled": self._use_execution,
            },
            "details": [
                {
                    "question": r.question,
                    "db_id": r.db_id,
                    "gold_sql": r.gold_sql,
                    "predicted_sql": r.predicted_sql,
                    "exact_match": r.exact_match,
                    "execution_match": r.execution_match,
                    "spider_style_match": r.spider_style_match,
                    "execution_message": r.execution_message,
                    "corrections_made": r.corrections_made,
                    "llm_judge_match": r.llm_judge_match,
                    "llm_judge_score": r.llm_judge_score,
                    "llm_judge_reasoning": r.llm_judge_reasoning,
                    "is_valid_sql": r.is_valid_sql,
                    "error": r.error,
                    "latency_ms": r.latency_ms
                }
                for r in report.results
            ]
        }
        
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(results_dict, f, indent=2)
        
        print(f"\nResults saved to: {filename}")


def _git_commit() -> Optional[str]:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def create_pipeline_wrapper(use_reasoning: bool = True):
    """
    Wrap the NL2SQL pipeline for benchmarking.

    Uses the same core pipeline as app.py to ensure identical behavior; use_reasoning=False
    skips the planning stage so its contribution can be measured.
    """
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))

    from pipeline.core import NL2SQLPipeline
    from utils.openai_client import LLMError

    pipeline = NL2SQLPipeline(enable_security_logging=False, use_reasoning=use_reasoning)

    def run(question: str, schema: str):
        result = pipeline.generate(question, schema, include_answer=False)
        if not result.success:
            raise (LLMError if result.upstream_error else ValueError)(result.error)
        return result

    return run
