"""Warm-up and repeated end-to-end benchmark for the 32 x 4800 workload."""
from __future__ import annotations

import argparse
import gc
import json
import os
import resource
import sys
import time
from typing import Any

from .pipeline import run_full_pipeline
from .schedule import decision_summary


def _proc_hwm_mib() -> float:
    """Actual resident-set high-water for this exec'd process (Linux)."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, IndexError, ValueError):
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _memory_diagnostics() -> dict[str, Any]:
    diag: dict[str, Any] = {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "ru_maxrss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0,
        "ld_preload": os.environ.get("LD_PRELOAD"),
        "pythonpath": os.environ.get("PYTHONPATH"),
        "pythonmalloc": os.environ.get("PYTHONMALLOC"),
        "sys_executable": sys.executable,
        "sys_path": sys.path,
        "proc_status": {},
    }
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith(("VmPeak:", "VmSize:", "VmRSS:", "VmHWM:", "RssAnon:", "RssFile:")):
                    key, value = line.split(":", 1)
                    diag["proc_status"][key] = value.strip()
    except OSError:
        pass
    return diag


def run_benchmark(case_dir: str, runs: int = 3, warmup: int = 1) -> dict[str, Any]:
    diagnostics_start = _memory_diagnostics()
    warmup_seconds: list[float] = []
    for index in range(warmup):
        started = time.perf_counter()
        warm = run_full_pipeline(case_dir, run_id=f"WARMUP-{index + 1}", query=True)
        warmup_seconds.append(warm["elapsed_seconds"])
        del warm
        gc.collect()

    measured: list[dict[str, Any]] = []
    max_rss_mib = _proc_hwm_mib()
    for index in range(runs):
        pipe = run_full_pipeline(case_dir, run_id=f"BENCH-{index + 1}", query=True)
        summary = decision_summary(pipe["decisions"])
        measured.append(
            {
                "run": index + 1,
                "elapsed_seconds": pipe["elapsed_seconds"],
                "query_count": pipe["query_count"],
                "result_count": len(pipe["results"]),
                "benchmark_chamber_count": sum(
                    1 for r in pipe["results"].values() if r.get("cohort") == "benchmark"
                ),
                "benchmark_valid_moments": sum(
                    int(r.get("report_count", 0))
                    for r in pipe["results"].values()
                    if r.get("cohort") == "benchmark" and r.get("status") == "SCORED"
                ),
                "application_count": len(pipe["applications"]),
                "application_duplicates": pipe["application_duplicates"],
                "decision_summary": summary,
                "peak_rss_mib_after_run": _proc_hwm_mib(),
            }
        )
        max_rss_mib = max(max_rss_mib, measured[-1]["peak_rss_mib_after_run"])
        del pipe
        gc.collect()

    elapsed_values = [row["elapsed_seconds"] for row in measured]
    return {
        "command": "python -m chamber_risk benchmark",
        "case_dir": case_dir,
        "runs": runs,
        "warmup": warmup,
        "warmup_seconds": warmup_seconds,
        "measured_runs": measured,
        "max_elapsed_seconds": max(elapsed_values),
        "min_elapsed_seconds": min(elapsed_values),
        "all_under_8_seconds": all(value < 8.0 for value in elapsed_values),
        "peak_rss_mib": max_rss_mib,
        "resource_ru_maxrss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0,
        "rss_limit_mib": 80.0,
        "rss_within_limit": max_rss_mib <= 80.0,
        "diagnostics_end": _memory_diagnostics(),
        "diagnostics_start": diagnostics_start,
        "passed": all(value < 8.0 for value in elapsed_values) and max_rss_mib <= 80.0,
        "rss_note": "peak_rss_mib is Linux /proc VmHWM for the benchmark process after exec; resource_ru_maxrss_mib is also recorded.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark read-to-arrange-and-query pipeline")
    default_case = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "case")
    parser.add_argument("--case", default=default_case)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    report = run_benchmark(args.case, runs=args.runs, warmup=args.warmup)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
