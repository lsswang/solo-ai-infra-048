"""End-to-end read -> risk -> schedule -> query pipeline used by CLI/benchmark."""
from __future__ import annotations

import os
import resource
import time
from typing import Any

from .model import (
    evaluate_reports,
    load_chamber_events,
    load_json,
    select_effective_reports,
)
from .schedule import ApplicationStore, BookingLedger, ShiftDirectory, _seal_receipt, run_schedule


def chamber_report_paths(case_dir: str) -> list[str]:
    report_dir = os.path.join(case_dir, "reports")
    if not os.path.isdir(report_dir):
        return []
    return sorted(
        os.path.join(report_dir, name)
        for name in os.listdir(report_dir)
        if name.endswith(".jsonl")
    )


def chamber_id_from_path(path: str) -> str:
    return os.path.basename(path).removesuffix(".jsonl")


def load_risk_for_chamber(
    case_dir: str,
    chamber_id: str,
    *,
    as_of_visible_t: int | None = None,
    anchor_every: int = 256,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    registration = load_json(os.path.join(case_dir, "registration.json"))
    path = os.path.join(case_dir, "reports", f"{chamber_id}.jsonl")
    parsed = load_chamber_events(path)
    reports = select_effective_reports(parsed, as_of_visible_t)
    result = evaluate_reports(chamber_id, registration, reports, anchor_every=anchor_every)
    if parsed["conflicts"]:
        result = {
            "chamber_id": chamber_id,
            "alias": registration.get("chambers", {}).get(chamber_id, {}).get("alias"),
            "cohort": registration.get("chambers", {}).get(chamber_id, {}).get("cohort", "standard"),
            "status": "PENDING",
            "reason_code": "DUPLICATE_ID_CONFLICT",
            "detail": parsed["conflicts"][:5],
            "risk_stop": None,
            "report_count": len(reports),
            "anchors": [],
        }
    result["ingest"] = {
        "raw_count": parsed["raw_count"],
        "duplicate_count": parsed["duplicate_count"],
        "missing_event_count": len(parsed["missing"]),
        "conflict_count": len(parsed["conflicts"]),
        "issue_count": len(parsed["issues"]),
    }
    return result, reports, registration


def evaluate_all(
    case_dir: str,
    *,
    cohort: str | None = "benchmark",
    as_of_visible_t: int | None = None,
    anchor_every: int = 256,
) -> dict[str, dict[str, Any]]:
    registration = load_json(os.path.join(case_dir, "registration.json"))
    results: dict[str, dict[str, Any]] = {}
    for path in chamber_report_paths(case_dir):
        chamber_id = chamber_id_from_path(path)
        chamber_reg = registration.get("chambers", {}).get(chamber_id, {})
        if cohort is not None and chamber_reg.get("cohort", "standard") != cohort:
            continue
        parsed = load_chamber_events(path)
        reports = select_effective_reports(parsed, as_of_visible_t)
        result = evaluate_reports(chamber_id, registration, reports, anchor_every=anchor_every)
        if parsed["conflicts"]:
            result = {
                "chamber_id": chamber_id,
                "alias": chamber_reg.get("alias"),
                "cohort": chamber_reg.get("cohort", "standard"),
                "status": "PENDING",
                "reason_code": "DUPLICATE_ID_CONFLICT",
                "detail": parsed["conflicts"][:5],
                "risk_stop": None,
                "report_count": len(reports),
                "anchors": [],
            }
        result["ingest"] = {
            "raw_count": parsed["raw_count"],
            "duplicate_count": parsed["duplicate_count"],
            "missing_event_count": len(parsed["missing"]),
            "conflict_count": len(parsed["conflicts"]),
            "issue_count": len(parsed["issues"]),
        }
        results[chamber_id] = result
    return results


def rank_results(results: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    scored = [r for r in results.values() if r.get("status") == "SCORED"]
    scored.sort(key=lambda r: (-float(r["risk_stop"]), r["chamber_id"]))
    for index, result in enumerate(scored, 1):
        result["rank"] = index
    pending = sorted(
        (r for r in results.values() if r.get("status") != "SCORED"),
        key=lambda r: (r.get("reason_code") or "", r["chamber_id"]),
    )
    return scored + pending


def run_full_pipeline(
    case_dir: str,
    *,
    as_of_visible_t: int | None = None,
    run_id: str = "BENCH",
    query: bool = True,
    now_wall: float | None = None,
) -> dict[str, Any]:
    """One measured read-to-arrangement-and-query pass."""
    started = time.perf_counter()
    results = evaluate_all(case_dir, cohort=None, as_of_visible_t=as_of_visible_t)
    directory = ShiftDirectory.from_case(case_dir, as_of_visible_t=as_of_visible_t)
    apps = ApplicationStore.from_jsonl(os.path.join(case_dir, "applications.jsonl"), as_of_visible_t)
    approval_line = float(load_json(os.path.join(case_dir, "registration.json")).get("approval_line", 0.85))
    ledger, decisions = run_schedule(
        run_id,
        apps.ordered(),
        results,
        directory,
        BookingLedger(),
        approval_line=approval_line,
        now_wall=now_wall,
    )

    queries: list[dict[str, Any]] = []
    if query:
        for chamber_id, result in results.items():
            queries.append(
                {
                    "type": "risk_by_chamber",
                    "chamber_id": chamber_id,
                    "status": result["status"],
                    "risk_stop": result.get("risk_stop"),
                    "reason_code": result.get("reason_code"),
                }
            )
        for receipt in ledger.receipts_by_application.values():
            queries.append(
                {
                    "type": "receipt_by_application",
                    "application_id": receipt["application_id"],
                    "receipt_id": receipt["receipt_id"],
                    "chamber_id": receipt["chamber_id"],
                    "report_batch_ids": receipt["report_batch_ids"],
                    "seal_ok": receipt["seal"] == __import__("chamber_risk.schedule", fromlist=["_seal_receipt"])._seal_receipt(receipt),
                }
            )
        for decision in decisions:
            if decision["decision"] == "REJECTED":
                queries.append(
                    {
                        "type": "rejection_reason",
                        "application_id": decision["application_id"],
                        "chamber_id": decision["chamber_id"],
                        "reason_code": decision["reason_code"],
                    }
                )

    elapsed = time.perf_counter() - started
    rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "elapsed_seconds": elapsed,
        "peak_rss_mib": rss_kib / 1024.0,
        "results": results,
        "ranked": rank_results(results),
        "directory": directory.snapshot(),
        "applications": apps.ordered(),
        "application_duplicates": apps.duplicate_submissions,
        "decisions": decisions,
        "receipts": list(ledger.receipts_by_application.values()),
        "queries": queries,
        "query_count": len(queries),
    }
