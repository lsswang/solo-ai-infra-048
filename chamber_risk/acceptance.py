"""One-command acceptance: numerical accuracy, replay properties, scheduling and performance."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

from .model import (
    ForwardEngine,
    decimal_reference,
    evaluate_reports,
    load_chamber_events,
    load_json,
    parse_chamber_lines,
    replay_from_anchor,
    select_effective_reports,
    write_jsonl,
)
from .pipeline import evaluate_all, load_risk_for_chamber
from .schedule import ApplicationStore, BookingLedger, ShiftDirectory, _seal_receipt, run_schedule

ACCURACY_LIMIT = 1e-9
PERFORMANCE_LIMIT_SECONDS = 8.0
RSS_LIMIT_MIB = 80.0
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CheckBook:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def add(self, check_id: str, name: str, passed: bool, **detail: Any) -> bool:
        row = {"id": check_id, "name": name, "passed": bool(passed), "detail": detail}
        self.checks.append(row)
        return bool(passed)

    @property
    def passed(self) -> bool:
        return all(row["passed"] for row in self.checks)


def _write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")


def _decision(app_id: str, decisions: list[dict[str, Any]]) -> dict[str, Any] | None:
    for decision in reversed(decisions):
        if decision.get("application_id") == app_id:
            return decision
    return None


def run_acceptance(case_dir: str = "data/case", out_dir: str = "reports/acceptance") -> dict[str, Any]:
    started_wall = datetime.now(timezone.utc).isoformat()
    started_mono = time.perf_counter()
    os.makedirs(out_dir, exist_ok=True)
    if not os.path.exists(os.path.join(case_dir, "registration.json")):
        from .generate import generate_case

        generate_case(case_dir)
    checks = CheckBook()

    # Run the timed benchmark as a clean child before the orchestrator retains
    # any full-sequence objects.  This keeps the child's measured process RSS
    # independent of the acceptance parent's high-precision working set.
    benchmark_path = os.path.join(out_dir, "benchmark.json")
    benchmark_cmd = [
        sys.executable, "-m", "chamber_risk.benchmark",
        "--case", case_dir, "--runs", "3", "--warmup", "1", "--out", benchmark_path,
    ]
    benchmark_proc = subprocess.run(
        benchmark_cmd, cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=180
    )
    benchmark_error = benchmark_proc.stderr[-4000:] if benchmark_proc.returncode != 0 else ""
    benchmark_report = load_json(benchmark_path) if os.path.exists(benchmark_path) else None

    manifest = load_json(os.path.join(case_dir, "case_manifest.json"))
    times = manifest["times"]
    registration_path = os.path.join(case_dir, "registration.json")
    registration_text = open(registration_path, "r", encoding="utf-8").read()
    registration = json.loads(registration_text)
    benchmark_ids = [f"CH-{i:03d}" for i in range(1, 33)]

    # ---------- 1. High-precision accuracy and risk ordering ----------
    accuracy_rows: list[dict[str, Any]] = []
    reference_values: dict[str, float] = {}
    final_results: dict[str, dict[str, Any]] = {}
    max_error = 0.0
    max_error_chamber = None

    for cid in benchmark_ids:
        parsed = load_chamber_events(os.path.join(case_dir, "reports", f"{cid}.jsonl"))
        reports = select_effective_reports(parsed)
        result = evaluate_reports(cid, registration, reports)
        if result["status"] != "SCORED":
            checks.add(f"accuracy-status-{cid}", f"{cid} scored", False, reason=result.get("reason_code"))
            continue
        ref_decimal = decimal_reference(cid, registration_text, reports)
        ref_float = float(ref_decimal)
        error = abs(float(result["risk_stop"]) - ref_float)
        if error > max_error:
            max_error = error
            max_error_chamber = cid
        reference_values[cid] = ref_float
        final_results[cid] = result
        accuracy_rows.append({
            "chamber_id": cid,
            "production_risk_stop": result["risk_stop"],
            "decimal_reference": str(ref_decimal),
            "float_reference": ref_float,
            "absolute_error": error,
            "report_count": len(reports),
            "tiny_log_evidence": result["terminal"]["log_lr_stop_vs_static"],
        })
    del parsed, reports

    checks.add(
        "accuracy-all-32-within-1e-9",
        "32 chambers vs independent Decimal normalized reference",
        len(accuracy_rows) == 32 and max_error <= ACCURACY_LIMIT,
        max_absolute_error=max_error,
        max_error_chamber=max_error_chamber,
        tolerance=ACCURACY_LIMIT,
        compared=len(accuracy_rows),
    )
    write_jsonl(os.path.join(out_dir, "accuracy_reference.jsonl"), accuracy_rows)

    ordered_production = sorted(benchmark_ids, key=lambda cid: (-float(final_results[cid]["risk_stop"]), cid))
    ordering_inversions: list[dict[str, Any]] = []
    for earlier, later in zip(ordered_production, ordered_production[1:]):
        if reference_values[earlier] < reference_values[later] - 1e-12:
            ordering_inversions.append({
                "earlier": earlier, "later": later,
                "production_earlier": final_results[earlier]["risk_stop"],
                "reference_earlier": reference_values[earlier],
                "reference_later": reference_values[later],
            })
    checks.add(
        "risk-order-interpretable",
        "descending credible shares agree with high-precision order",
        not ordering_inversions,
        order=ordered_production,
        inversions=ordering_inversions,
        top_5=[(cid, final_results[cid]["risk_stop"]) for cid in ordered_production[:5]],
    )

    risk_rows = []
    anchor_rows = []
    for cid in ordered_production:
        result = final_results[cid]
        risk_rows.append({k: v for k, v in result.items() if k != "anchors"})
        for anchor in result.get("anchors", []):
            anchor_rows.append({"chamber_id": cid, **anchor})
    write_jsonl(os.path.join(out_dir, "risk_results_final.jsonl"), risk_rows)
    write_jsonl(os.path.join(out_dir, "segment_anchors.jsonl"), anchor_rows)

    checks.add(
        "special-night-ch001-high",
        "CH-001 overnight rare concatenation ends stopped",
        final_results["CH-001"]["risk_stop"] > 0.99 and final_results["CH-001"]["approval_eligible"],
        risk=final_results["CH-001"]["risk_stop"],
        terminal_group=final_results["CH-001"]["terminal"]["group"],
    )
    checks.add(
        "special-quiet-ch009-low",
        "CH-009 remains below approval line",
        final_results["CH-009"]["risk_stop"] < 0.01 and not final_results["CH-009"]["approval_eligible"],
        risk=final_results["CH-009"]["risk_stop"],
    )

    # ---------- 2. Reordering, segmentation, duplicates and anchor replay ----------
    reorder_max_diff = 0.0
    chunk_max_diff = 0.0
    consistency_rows = []
    for index, cid in enumerate(benchmark_ids, 1):
        path = os.path.join(case_dir, "reports", f"{cid}.jsonl")
        with open(path, "r", encoding="utf-8") as handle:
            raw_lines = handle.readlines()
        shuffled_lines = list(raw_lines)
        random.Random(SEED_REORDER + index).shuffle(shuffled_lines)
        shuffled_parsed = parse_chamber_lines(shuffled_lines)
        shuffled_reports = select_effective_reports(shuffled_parsed)
        shuffled_result = evaluate_reports(cid, registration, shuffled_reports)
        canonical_risk = float(final_results[cid]["risk_stop"])
        shuffled_risk = float(shuffled_result["risk_stop"]) if shuffled_result["status"] == "SCORED" else None
        diff = abs(canonical_risk - shuffled_risk) if shuffled_risk is not None else float("inf")
        reorder_max_diff = max(reorder_max_diff, diff)

        canonical_parsed = parse_chamber_lines(raw_lines)
        reports = select_effective_reports(canonical_parsed)
        engine = ForwardEngine(cid, registration, anchor_every=0)
        boundaries = [1, 13, 256, 1000]
        pos = 0
        chunk_index = 0
        while pos < len(reports):
            size = boundaries[chunk_index % len(boundaries)]
            engine.feed_chunks([reports[pos:pos + size]])
            pos += size
            chunk_index += 1
        chunk_risk = engine.snapshot()["risk_stop"]
        chunk_diff = abs(canonical_risk - chunk_risk)
        chunk_max_diff = max(chunk_max_diff, chunk_diff)
        consistency_rows.append({
            "chamber_id": cid,
            "reorder_abs_diff": diff,
            "chunk_abs_diff": chunk_diff,
            "duplicate_count": shuffled_parsed["duplicate_count"],
            "conflict_count": len(shuffled_parsed["conflicts"]),
        })

    write_jsonl(os.path.join(out_dir, "consistency_checks.jsonl"), consistency_rows)
    checks.add(
        "reception-order-and-duplicates-invariant",
        "shuffled JSONL reception order and exact duplicate redelivery align to site time",
        reorder_max_diff == 0.0,
        max_abs_diff=reorder_max_diff,
    )
    checks.add(
        "legal-segmentation-invariant",
        "variable legal chunks fed sequentially match full-sequence log forward",
        chunk_max_diff == 0.0,
        max_abs_diff=chunk_max_diff,
    )

    ch002_parsed = load_chamber_events(os.path.join(case_dir, "reports", "CH-002.jsonl"))
    ch002_reports = select_effective_reports(ch002_parsed)
    ch002_reverse = evaluate_reports("CH-002", registration, list(reversed(ch002_reports)))
    checks.add(
        "reverse-tape-trap",
        "CH-002 correct chronological endpoint is quiet; reversed analysis is stopped",
        final_results["CH-002"]["risk_stop"] < 0.01 and ch002_reverse["risk_stop"] > 0.9,
        chronological_risk=final_results["CH-002"]["risk_stop"],
        reversed_risk=ch002_reverse["risk_stop"],
        reversed_terminal_report=ch002_reverse.get("terminal"),
    )

    old_ch003, old_ch003_reports, _ = load_risk_for_chamber(case_dir, "CH-003", as_of_visible_t=times["round1"])
    corrected_ch003 = final_results["CH-003"]
    checks.add(
        "correction-crosses-line",
        "CH-003 signed final report correction changes below-line to above-line",
        old_ch003["risk_stop"] < 0.80 and corrected_ch003["risk_stop"] >= 0.99,
        old_risk=old_ch003["risk_stop"],
        old_final_report=old_ch003["terminal"]["report_id"],
        old_final_group=old_ch003["terminal"]["group"],
        corrected_risk=corrected_ch003["risk_stop"],
        corrected_final_report=corrected_ch003["terminal"]["report_id"],
        corrected_final_group=corrected_ch003["terminal"]["group"],
        correction_batch="B-CH-003-CORR",
    )

    ch003_parsed = load_chamber_events(os.path.join(case_dir, "reports", "CH-003.jsonl"))
    ch003_reports = select_effective_reports(ch003_parsed)
    last_anchor = corrected_ch003["anchors"][-1]
    suffix = ch003_reports[last_anchor["processed"]:]
    anchor_replay = replay_from_anchor("CH-003", registration, last_anchor, suffix)
    anchor_diff = abs(anchor_replay["risk_stop"] - corrected_ch003["risk_stop"])
    checks.add(
        "segment-anchor-local-replay",
        "last block anchor replays only corrected suffix and equals full recomputation",
        anchor_diff == 0.0 and len(suffix) == 192,
        anchor_processed=last_anchor["processed"],
        anchor_after_index=last_anchor["after_index"],
        suffix_steps=len(suffix),
        full_steps=len(ch003_reports),
        replay_risk=anchor_replay["risk_stop"],
        full_risk=corrected_ch003["risk_stop"],
        abs_diff=anchor_diff,
        strategy="retain 256-step log-alpha anchors; correct final block replays 192 steps instead of 4800",
    )

    # ---------- 3. Edge/pending chambers ----------
    all_final = evaluate_all(case_dir, cohort=None)
    edge_expectations = {
        "CH-MISS": "MISSING_READ_PAYLOAD",
        "CH-UNKNOWN": "UNKNOWN_READING_GROUP",
        "CH-NOREG": "MISSING_REGISTRATION",
        "CH-DUPCONFLICT": "DUPLICATE_ID_CONFLICT",
    }
    edge_detail = {}
    edge_ok = True
    for cid, expected_reason in edge_expectations.items():
        actual = all_final[cid]
        edge_detail[cid] = {"status": actual["status"], "reason_code": actual.get("reason_code"), "detail": actual.get("detail")}
        edge_ok = edge_ok and actual["status"] == "PENDING" and actual.get("reason_code") == expected_reason
    checks.add("pending-edge-reasons", "missing payload, unexplained group, missing registration and duplicate conflict are isolated", edge_ok, **edge_detail)

    # ---------- 4. Round 1 scheduling before correction/withdrawal ----------
    results_r1 = evaluate_all(case_dir, cohort=None, as_of_visible_t=times["round1"])
    directory_r1 = ShiftDirectory.from_case(case_dir, as_of_visible_t=times["round1"])
    apps_r1 = ApplicationStore.from_jsonl(os.path.join(case_dir, "applications.jsonl"), as_of_visible_t=times["round1"])
    ledger_r1 = BookingLedger()
    _, decisions_r1 = run_schedule(
        "ROUND1-INITIAL", apps_r1.ordered(), results_r1, directory_r1, ledger_r1,
        approval_line=registration.get("approval_line", 0.85),
    )
    write_jsonl(os.path.join(out_dir, "decisions_round1.jsonl"), decisions_r1)
    write_jsonl(os.path.join(out_dir, "receipts_round1.jsonl"), list(ledger_r1.receipts_by_application.values()))

    d1_ch003 = _decision("APP-CH003-A", decisions_r1)
    d1_ch008 = _decision("APP-CH008-B", decisions_r1)
    d1_miss = _decision("APP-CH-MISS-A", decisions_r1)
    d1_unknown = _decision("APP-CH-UNKNOWN-A", decisions_r1)
    d1_noreg = _decision("APP-CH-NOREG-A", decisions_r1)
    d1_ch009 = _decision("APP-CH009-A", decisions_r1)
    old_a_receipt = ledger_r1.receipts_by_application.get("APP-CH004-ORIG")

    checks.add(
        "round1-correction-ch003-rejected-below-line",
        "original signed CH-003 report produces below-line rejection",
        d1_ch003 is not None and d1_ch003["reason_code"] == "BELOW_APPROVAL_LINE" and d1_ch003["decision"] == "REJECTED",
        decision=d1_ch003,
    )
    checks.add(
        "round1-shift-b-full",
        "two Shift-B slots go to CH-006/CH-007; CH-008 gets SHIFT_FULL",
        d1_ch008 is not None and d1_ch008["reason_code"] == "SHIFT_FULL"
        and ledger_r1.occupancy("SHIFT-B") == 2
        and "APP-CH006-B" in ledger_r1.receipts_by_application
        and "APP-CH007-B" in ledger_r1.receipts_by_application,
        decision=d1_ch008,
        shift_b_occupancy=ledger_r1.occupancy("SHIFT-B"),
    )
    checks.add(
        "round1-pending-reasons",
        "missing read, unknown report and missing registration produce distinct pending reasons",
        d1_miss["reason_code"].startswith("PENDING_REVIEW:MISSING_READ_PAYLOAD")
        and d1_unknown["reason_code"].startswith("PENDING_REVIEW:UNKNOWN_READING_GROUP")
        and d1_noreg["reason_code"].startswith("PENDING_REVIEW:MISSING_REGISTRATION"),
        missing=d1_miss, unknown=d1_unknown, no_registration=d1_noreg,
    )
    checks.add(
        "round1-below-line-reason",
        "CH-009 rejected with BELOW_APPROVAL_LINE",
        d1_ch009 is not None and d1_ch009["reason_code"] == "BELOW_APPROVAL_LINE",
        decision=d1_ch009,
    )
    checks.add(
        "round1-a-old-signed-receipt",
        "CH-004 original application has a sealed old arrangement before permission withdrawal",
        old_a_receipt is not None and old_a_receipt["decision"] == "ISSUED"
        and old_a_receipt["receipt_id"] == "RCP-ROUND1-INITIAL-APP-CH004-ORIG"
        and old_a_receipt["report_batch_ids"] == ["B-CH-004-NIGHT"]
        and old_a_receipt["seal"] == _seal_receipt(old_a_receipt),
        receipt=old_a_receipt,
    )

    # ---------- 5. Correction visibility and round 2 after independent updates ----------
    report_visibility = {
        "event": "effective_final_report_correction_visible",
        "batch_id": "B-CH-003-CORR",
        "report_id": "R-CH-003-04799-v2",
        "replaces_report_id": "R-CH-003-04799-v1",
        "logical_visible_t": times["correction"],
        "wall_visible_at": datetime.now(timezone.utc).isoformat(),
        "monotonic_ns": time.monotonic_ns(),
    }
    results_r2 = evaluate_all(case_dir, cohort=None, as_of_visible_t=times["round2"])
    directory_r2 = ShiftDirectory.from_case(case_dir, as_of_visible_t=times["round2"])
    apps_r2_store = ApplicationStore.from_jsonl(os.path.join(case_dir, "applications.jsonl"), as_of_visible_t=times["round2"])
    apps_r2 = apps_r2_store.ordered()
    checks.add(
        "independent-roster-withdrawal-applied",
        "independent workstation removes CH-004 authorization while quota remains six",
        directory_r2.authorized("SHIFT-A", "CH-001")
        and not directory_r2.authorized("SHIFT-A", "CH-004")
        and directory_r2.capacity("SHIFT-A") == 6,
        directory=directory_r2.snapshot()["SHIFT-A"],
        application_duplicates_collapsed=apps_r2_store.duplicate_submissions,
    )

    _, decisions_r2 = run_schedule(
        "ROUND2-CORRECTED", apps_r2, results_r2, directory_r2, ledger_r1,
        approval_line=registration.get("approval_line", 0.85),
    )
    arrangement_visibility = {
        "event": "round2_arrangement_visible",
        "run_id": "ROUND2-CORRECTED",
        "logical_round_t": times["round2"],
        "wall_visible_at": datetime.now(timezone.utc).isoformat(),
        "monotonic_ns": time.monotonic_ns(),
        "issued_receipt_ids": [
            receipt["receipt_id"]
            for receipt in ledger_r1.receipts_by_application.values()
            if receipt["run_id"] == "ROUND2-CORRECTED"
        ],
    }
    write_jsonl(os.path.join(out_dir, "decisions_round2.jsonl"), decisions_r2)
    write_jsonl(os.path.join(out_dir, "receipts_round2.jsonl"), list(ledger_r1.receipts_by_application.values()))

    d2_ch003 = _decision("APP-CH003-A", decisions_r2)
    d2_a_new = _decision("APP-CH004-NEW", decisions_r2)
    d2_ch012 = _decision("APP-CH012-A", decisions_r2)
    d2_a_orig = _decision("APP-CH004-ORIG", decisions_r2)
    d2_ch008 = _decision("APP-CH008-B", decisions_r2)

    new_ch003_receipt = ledger_r1.receipts_by_application.get("APP-CH003-A")
    new_ch012_receipt = ledger_r1.receipts_by_application.get("APP-CH012-A")
    checks.add(
        "round2-corrected-ch003-issued",
        "same fixed CH-003 application is now issued after the final-report correction",
        d2_ch003 is not None and d2_ch003["decision"] == "ISSUED" and d2_ch003["reason_code"] == "APPROVED_HIGH_RISK"
        and new_ch003_receipt is not None
        and "B-CH-003-CORR" in new_ch003_receipt["report_batch_ids"]
        and new_ch003_receipt["seal"] == _seal_receipt(new_ch003_receipt),
        decision=d2_ch003, receipt=new_ch003_receipt,
    )
    checks.add(
        "round2-a-new-application-unauthorized",
        "CH-004's new application is returned as UNAUTHORIZED; its report and old receipt remain",
        d2_a_new is not None and d2_a_new["decision"] == "REJECTED" and d2_a_new["reason_code"] == "UNAUTHORIZED"
        and all_final["CH-004"]["status"] == "SCORED" and all_final["CH-004"]["risk_stop"] > 0.99
        and old_a_receipt is not None and old_a_receipt["receipt_id"] == "RCP-ROUND1-INITIAL-APP-CH004-ORIG",
        decision=d2_a_new,
        retained_report_risk=all_final["CH-004"]["risk_stop"],
        retained_old_receipt_id=old_a_receipt["receipt_id"] if old_a_receipt else None,
    )
    checks.add(
        "round2-legal-shift-a-chamber-processed",
        "after A withdrawal, newly added legal CH-012 is issued into the same shift",
        d2_ch012 is not None and d2_ch012["decision"] == "ISSUED"
        and new_ch012_receipt is not None and new_ch012_receipt["shift_id"] == "SHIFT-A"
        and ledger_r1.occupancy("SHIFT-A") == 6,
        decision=d2_ch012,
        shift_a_occupancy=ledger_r1.occupancy("SHIFT-A"),
    )
    checks.add(
        "old-signed-arrangement-replayed-not-reoccupied",
        "round1 CH-004/CH-001/CH-005/CH-010 receipts replay by stable application id",
        d2_a_orig is not None and d2_a_orig.get("replayed") is True
        and d2_a_orig["receipt_id"] == old_a_receipt["receipt_id"]
        and ledger_r1.occupancy("SHIFT-A") == 6
        and ledger_r1.occupancy("SHIFT-B") == 2,
        ch004_orig_decision=d2_a_orig,
        shift_a_occupancy=ledger_r1.occupancy("SHIFT-A"),
        shift_b_occupancy=ledger_r1.occupancy("SHIFT-B"),
    )
    checks.add(
        "round2-ch008-still-full-reason-queryable",
        "CH-008 rejection remains independently explainable as SHIFT_FULL",
        d2_ch008 is not None and d2_ch008["reason_code"] == "SHIFT_FULL"
        and d2_ch008.get("capacity") == 2 and d2_ch008.get("occupied_before") == 2,
        decision=d2_ch008,
    )

    # Resend the complete fixed application set against the same booking ledger.
    _, decisions_resend = run_schedule(
        "ROUND2-RESEND", apps_r2, results_r2, directory_r2, ledger_r1,
        approval_line=registration.get("approval_line", 0.85),
    )
    receipt_count_after_resend = len(ledger_r1.receipts_by_application)
    checks.add(
        "resend-idempotent-no-double-occupancy",
        "resubmitting fixed applications replays receipts and never adds slots",
        receipt_count_after_resend == 8
        and ledger_r1.occupancy("SHIFT-A") == 6
        and ledger_r1.occupancy("SHIFT-B") == 2
        and all(
            decision.get("replayed") or decision["decision"] == "REJECTED"
            for decision in decisions_resend
        ),
        receipt_count=receipt_count_after_resend,
        shift_a_occupancy=ledger_r1.occupancy("SHIFT-A"),
        shift_b_occupancy=ledger_r1.occupancy("SHIFT-B"),
        duplicate_application_lines=apps_r2_store.duplicate_submissions,
    )

    visibility = {"report_correction": report_visibility, "arrangement_round2": arrangement_visibility}
    _write_json(os.path.join(out_dir, "visibility.json"), visibility)
    stage_snapshots = [
        {"stage": "ROUND1", "chamber_id": "CH-003", "report_batch_ids": old_ch003["report_batch_ids"],
         "risk_stop": old_ch003["risk_stop"], "terminal_report_id": old_ch003["terminal"]["report_id"]},
        {"stage": "ROUND2", "chamber_id": "CH-003", "report_batch_ids": corrected_ch003["report_batch_ids"],
         "risk_stop": corrected_ch003["risk_stop"], "terminal_report_id": corrected_ch003["terminal"]["report_id"]},
        {"stage": "ROUND1", "chamber_id": "CH-004", "report_batch_ids": results_r1["CH-004"]["report_batch_ids"],
         "risk_stop": results_r1["CH-004"]["risk_stop"], "receipt_id": old_a_receipt["receipt_id"] if old_a_receipt else None},
    ]
    write_jsonl(os.path.join(out_dir, "stage_risk_snapshots.jsonl"), stage_snapshots)

    # ---------- 6. Benchmark child result (executed up front) ----------
    checks.add(
        "benchmark-three-runs-under-8s-rss-80MiB",
        "warmup then three read->schedule->query runs; clean child RSS",
        benchmark_proc.returncode == 0 and benchmark_report is not None and benchmark_report["passed"],
        command=benchmark_cmd,
        returncode=benchmark_proc.returncode,
        stderr_tail=benchmark_error,
        benchmark=benchmark_report,
    )

    elapsed_total = time.perf_counter() - started_mono
    report = {
        "acceptance_passed": checks.passed,
        "started_at": started_wall,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": elapsed_total,
        "case_dir": case_dir,
        "out_dir": out_dir,
        "criteria": {
            "accuracy_abs_error_limit": ACCURACY_LIMIT,
            "benchmark_run_seconds_limit": PERFORMANCE_LIMIT_SECONDS,
            "extra_peak_rss_mib_limit": RSS_LIMIT_MIB,
            "workload": "32 chambers x 4800 valid moments",
        },
        "checks": checks.checks,
        "accuracy_summary": {
            "compared": len(accuracy_rows),
            "max_absolute_error": max_error,
            "max_error_chamber": max_error_chamber,
        },
        "numerical_strategy": {
            "production": "log-domain forward with stable logsumexp; 256-step log-alpha anchors",
            "reference": "independent Decimal precision-70 normalized filtered recurrence",
            "tradeoff": "log accumulation avoids long-product underflow; anchors make final correction replay 192 steps; compact summaries alone would force 4800-step recomputation",
        },
        "visibility": visibility,
        "artifacts": [
            "accuracy_reference.jsonl", "risk_results_final.jsonl", "segment_anchors.jsonl",
            "consistency_checks.jsonl", "decisions_round1.jsonl", "receipts_round1.jsonl",
            "decisions_round2.jsonl", "receipts_round2.jsonl", "stage_risk_snapshots.jsonl",
            "visibility.json", "benchmark.json",
        ],
        "terminal_commands": [
            "python -m chamber_risk.generate --out data/case",
            "python -m chamber_risk.accept --case data/case --out reports/acceptance",
            "python -m chamber_risk.replay --case data/case",
            "python -m chamber_risk.benchmark --case data/case --runs 3",
        ],
    }
    _write_json(os.path.join(out_dir, "acceptance_report.json"), report)
    return report


# Deterministic shuffle seed separate from case generation.
SEED_REORDER = 2026121001


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run all acceptance checks")
    default_case = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "case")
    default_out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports", "acceptance")
    parser.add_argument("--case", default=default_case)
    parser.add_argument("--out", default=default_out)
    args = parser.parse_args()
    report = run_acceptance(args.case, args.out)
    print(json.dumps({
        "acceptance_passed": report["acceptance_passed"],
        "checks_total": len(report["checks"]),
        "checks_failed": sum(1 for c in report["checks"] if not c["passed"]),
        "max_absolute_error": report["accuracy_summary"]["max_absolute_error"],
        "visibility": report["visibility"],
        "report": os.path.join(args.out, "acceptance_report.json"),
    }, ensure_ascii=False, indent=2))
    for check in report["checks"]:
        if not check["passed"]:
            print(f"FAIL {check['id']}: {check['name']}", file=sys.stderr)
            print(json.dumps(check["detail"], ensure_ascii=False, indent=2, default=str)[:6000], file=sys.stderr)
    if not report["acceptance_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
