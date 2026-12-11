"""Command-line entry point for terminal replay and acceptance."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .benchmark import run_benchmark
from .generate import generate_case
from .pipeline import load_risk_for_chamber, run_full_pipeline
from .schedule import _seal_receipt, decision_summary
from .model import evaluate_reports, load_chamber_events, write_jsonl

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CASE = os.path.join(ROOT, "data", "case")
DEFAULT_ACCEPTANCE = os.path.join(ROOT, "reports", "acceptance")


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _fmt_risk(value: float | None) -> str:
    if value is None:
        return "  PENDING"
    if value == 0.0:
        return "0.000000"
    if value < 1e-6:
        return f"{value:.3e}"
    return f"{value:.6f}"


def _cmd_generate(args: argparse.Namespace) -> int:
    registration = generate_case(args.out)
    print(f"generated {len(registration['chambers'])} chambers at {args.out}")
    return 0


def _cmd_accept(args: argparse.Namespace) -> int:
    from .acceptance import run_acceptance

    report = run_acceptance(args.case, args.out)
    print(json.dumps({
        "acceptance_passed": report["acceptance_passed"],
        "checks_total": len(report["checks"]),
        "checks_failed": sum(1 for check in report["checks"] if not check["passed"]),
        "max_absolute_error": report["accuracy_summary"]["max_absolute_error"],
        "report": os.path.join(args.out, "acceptance_report.json"),
    }, ensure_ascii=False, indent=2))
    if not report["acceptance_passed"]:
        for check in report["checks"]:
            if not check["passed"]:
                print(f"FAIL {check['id']}: {check['name']}", file=sys.stderr)
        return 1
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    report = run_benchmark(args.case, runs=args.runs, warmup=args.warmup)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
    print(json.dumps({
        "passed": report["passed"],
        "max_elapsed_seconds": report["max_elapsed_seconds"],
        "peak_rss_mib": report["peak_rss_mib"],
        "measured": [
            {"run": row["run"], "elapsed_seconds": row["elapsed_seconds"], "query_count": row["query_count"]}
            for row in report["measured_runs"]
        ],
    }, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


def _load_artifact_rows(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _query_application(args: argparse.Namespace) -> int:
    out = args.acceptance_out
    found = []
    for filename in ("decisions_round2.jsonl", "decisions_round1.jsonl"):
        for row in _load_artifact_rows(os.path.join(out, filename)):
            if row.get("application_id") == args.application:
                found.append({"artifact": filename, **row})
    for receipt in _load_artifact_rows(os.path.join(out, "receipts_round2.jsonl")) + _load_artifact_rows(
        os.path.join(out, "receipts_round1.jsonl")
    ):
        if receipt.get("application_id") == args.application:
            found.append({"artifact": "receipt", **receipt})
    if not found:
        print(f"no decision/receipt found for application {args.application} in {out}", file=sys.stderr)
        return 2
    _print_json(found)
    return 0


def _query_batch(args: argparse.Namespace) -> int:
    path = os.path.join(args.case, "reports", f"{args.chamber}.jsonl")
    parsed = load_chamber_events(path)
    batch_reports = [r for r in parsed["reports"] if r.get("batch_id") == args.batch]
    if not batch_reports:
        print(f"no reports for chamber={args.chamber} batch={args.batch}", file=sys.stderr)
        return 2

    # A signed batch is queried at the visibility time of that batch.  This
    # reconstructs the complete confirmed record visible then; a correction
    # batch therefore includes the preceding signed reports, while the old
    # initial batch excludes a later correction.
    batch_visible = max(int(r.get("visible_t", 0)) for r in batch_reports)
    result, _, registration = load_risk_for_chamber(
        args.case, args.chamber, as_of_visible_t=batch_visible
    )
    payload = {
        "query": {"chamber_id": args.chamber, "report_batch_id": args.batch, "as_of_visible_t": batch_visible},
        "batch_report_count": len(batch_reports),
        "batch_terminal_reports": [
            {"report_id": r.get("report_id"), "t": r.get("t"), "group": r.get("group"), "visible_t": r.get("visible_t")}
            for r in sorted(batch_reports, key=lambda r: int(r.get("t", 0)))[-3:]
        ],
        "risk_view": result if args.json else {
            "chamber_id": result["chamber_id"],
            "status": result["status"],
            "reason_code": result.get("reason_code"),
            "risk_stop": result.get("risk_stop"),
            "report_count": result.get("report_count"),
            "report_batch_ids": result.get("report_batch_ids"),
            "terminal": result.get("terminal"),
        },
    }
    _print_json(payload)
    return 0 if result["status"] == "SCORED" else 1


def _show_chamber(args: argparse.Namespace) -> int:
    result, reports, registration = load_risk_for_chamber(
        args.case, args.chamber, as_of_visible_t=args.as_of
    )
    if args.json:
        _print_json(result)
        return 0 if result["status"] == "SCORED" else 1
    print(f"舱 {args.chamber}  {result.get('alias') or ''}")
    print(f"状态: {result['status']}" + (f"  原因: {result.get('reason_code')} {result.get('detail') or ''}" if result["status"] != "SCORED" else ""))
    if result["status"] == "SCORED":
        print(f"末端停转可信份额 P(STOPPED|confirmed) = {result['risk_stop']:.12f}")
        print(f"对数赔率 log odds = {result['log_odds_stop']:.6f}; 批准线 = {result['approval_line']:.2f}; 可安排 = {result['approval_eligible']}")
        print(f"有效时刻 = {result['report_count']}; 批次 = {', '.join(result['report_batch_ids'])}")
        print(f"末端报告 = {result['terminal']['report_id']} @t={result['terminal']['t']} group={result['terminal']['group']} table={result['terminal']['table_id']}")
        print(f"末端证据 log LR(停转/静置) = {result['terminal']['log_lr_stop_vs_static']:.6f}")
        print(f"分段锚点 = {result['anchor_count']} x block={result['anchor_block']}")
        print("摄入核对:", json.dumps(result.get("ingest", {}), ensure_ascii=False))
    return 0 if result["status"] == "SCORED" else 1


def _show_staged(args: argparse.Namespace) -> int:
    out = args.acceptance_out
    report_path = os.path.join(out, "acceptance_report.json")
    report = json.load(open(report_path, encoding="utf-8")) if os.path.exists(report_path) else {}
    print("=" * 100)
    print("更正/撤权前后的两轮已签安排回放")
    print("=" * 100)
    for stage, filename in (("ROUND1 原报告/原许可", "decisions_round1.jsonl"), ("ROUND2 末段更正/独立撤权后", "decisions_round2.jsonl")):
        rows = _load_artifact_rows(os.path.join(out, filename))
        print(f"\n[{stage}] {filename}")
        print(f"{'application':<20} {'chamber':<13} {'shift':<11} {'decision':<9} reason")
        for row in rows:
            print(f"{row.get('application_id',''):<20} {row.get('chamber_id',''):<13} {row.get('shift_id',''):<11} "
                  f"{row.get('decision',''):<9} {row.get('reason_code','')}")
    receipts = _load_artifact_rows(os.path.join(out, "receipts_round2.jsonl"))
    print("\n可独立回查的回执（按 application/receipt/chamber/batch）")
    for receipt in receipts:
        seal_ok = receipt.get("seal") == _seal_receipt(receipt)
        print(f"{receipt['receipt_id']} app={receipt['application_id']} chamber={receipt['chamber_id']} "
              f"shift={receipt['shift_id']} p={receipt['risk_stop']:.9f} batches={','.join(receipt['report_batch_ids'])} seal={'OK' if seal_ok else 'BAD'}")
    vis_path = os.path.join(out, "visibility.json")
    if os.path.exists(vis_path):
        print("\n可见时刻")
        print(json.dumps(json.load(open(vis_path, encoding="utf-8")), ensure_ascii=False, indent=2))
    print(f"\nacceptance_passed={report.get('acceptance_passed')}  report={report_path}")
    return 0 if report.get("acceptance_passed", False) else 1


def _cmd_replay(args: argparse.Namespace) -> int:
    if args.staged:
        return _show_staged(args)
    if args.application:
        return _query_application(args)
    if args.batch:
        if not args.chamber:
            print("--batch requires --chamber", file=sys.stderr)
            return 2
        return _query_batch(args)
    if args.chamber:
        return _show_chamber(args)

    pipe = run_full_pipeline(args.case, run_id="TERMINAL-REPLAY", query=True)
    if args.json:
        _print_json({"elapsed_seconds": pipe["elapsed_seconds"], "ranked": pipe["ranked"], "decisions": pipe["decisions"], "receipts": pipe["receipts"]})
        return 0

    print("=" * 104)
    print("试验舱夜间记录风险重放  (两状态: STATIC=持续静置, STOPPED=停转)")
    print(f"case={args.case}  读取-计算-安排-回查耗时 {pipe['elapsed_seconds']:.3f}s  查询项 {pipe['query_count']}")
    print("=" * 104)
    print(f"{'rank':>4} {'chamber':<12} {'P(stop)':>12} {'line':>6} {'eligible':>9} {'status/reason':<28} alias")
    for row in pipe["ranked"]:
        risk = _fmt_risk(row.get("risk_stop"))
        eligible = ""
        if row.get("status") == "SCORED":
            eligible = "YES" if row.get("approval_eligible") else "no"
            status = "SCORED"
        else:
            status = row.get("reason_code", "PENDING")
        alias = (row.get("alias") or "")[:34]
        print(f"{row.get('rank', '-'):>4} {row['chamber_id']:<12} {risk:>12} {row.get('approval_line', 0.85):>6.2f} {eligible:>9} {status:<28} {alias}")

    summary = decision_summary(pipe["decisions"])
    print("\n班次办理（当前最终视图，全新账本；历史轮次见 reports/acceptance）")
    print(f"total={summary['total']} issued={summary['issued']} rejected={summary['rejected']} replay={summary['replayed']}")
    print(f"{'application':<20} {'chamber':<13} {'shift':<12} {'decision':<9} reason")
    for decision in pipe["decisions"]:
        print(f"{decision['application_id']:<20} {decision['chamber_id']:<13} {decision['shift_id']:<12} "
              f"{decision['decision']:<9} {decision['reason_code']}")

    acceptance_report = os.path.join(args.acceptance_out, "acceptance_report.json")
    if os.path.exists(acceptance_report):
        report = json.load(open(acceptance_report, encoding="utf-8"))
        vis = report.get("visibility", {})
        print("\n更正与安排可见时刻")
        print("  report:", json.dumps(vis.get("report_correction", {}), ensure_ascii=False))
        print("  arrangement:", json.dumps(vis.get("arrangement_round2", {}), ensure_ascii=False))
        print(f"\n完整验收报告: {acceptance_report}  passed={report.get('acceptance_passed')}")
    else:
        print(f"\n未发现验收产物；先运行: python -m chamber_risk.accept --case {args.case}")
    print("\n单舱明细: python -m chamber_risk.replay --chamber CH-003")
    print("批次回查: python -m chamber_risk.replay --chamber CH-003 --batch B-CH-003-INIT")
    print("申请回查: python -m chamber_risk.replay --application APP-CH004-NEW")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chamber_risk", description="Terminal replayable chamber risk and scheduling")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="generate deterministic simulation case")
    p_gen.add_argument("--out", default=DEFAULT_CASE)
    p_gen.set_defaults(func=_cmd_generate)

    p_acc = sub.add_parser("accept", help="run all acceptance checks")
    p_acc.add_argument("--case", default=DEFAULT_CASE)
    p_acc.add_argument("--out", default=DEFAULT_ACCEPTANCE)
    p_acc.set_defaults(func=_cmd_accept)

    p_bench = sub.add_parser("benchmark", help="run timed pipeline benchmark")
    p_bench.add_argument("--case", default=DEFAULT_CASE)
    p_bench.add_argument("--runs", type=int, default=3)
    p_bench.add_argument("--warmup", type=int, default=1)
    p_bench.add_argument("--out", default=None)
    p_bench.set_defaults(func=_cmd_benchmark)

    p_replay = sub.add_parser("replay", help="replay risk and arrangements from terminal")
    p_replay.add_argument("--case", default=DEFAULT_CASE)
    p_replay.add_argument("--acceptance-out", default=DEFAULT_ACCEPTANCE)
    p_replay.add_argument("--chamber", default=None)
    p_replay.add_argument("--batch", default=None)
    p_replay.add_argument("--application", default=None)
    p_replay.add_argument("--staged", action="store_true", help="show signed round1/round2 artifacts from acceptance run")
    p_replay.add_argument("--as-of", type=int, default=None, help="visible_t cutoff for report selection")
    p_replay.add_argument("--json", action="store_true")
    p_replay.set_defaults(func=_cmd_replay)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
