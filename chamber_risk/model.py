"""Core chamber risk model: aligned HMM forward scoring, anchors and references."""
from __future__ import annotations

import hashlib
import json
import math
import os
from decimal import Decimal, localcontext
from typing import Any, Iterable

STATIC = 0
STOPPED = 1
STATE_NAMES = ("STATIC", "STOPPED")
APPROVAL_LINE = 0.85
ANCHOR_BLOCK = 256


def digest_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def iter_jsonl(path: str) -> Iterable[dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def write_jsonl(path: str, rows: Iterable[dict[str, Any]]) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    count = 0
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
    return count


def log_prob(value: Any) -> float:
    """Log a probability. Zero and non-positive values are explicitly impossible."""
    p = float(value)
    if not math.isfinite(p) or p <= 0.0:
        return -math.inf
    return math.log(p)


def logsumexp(values: Iterable[float]) -> float:
    vals = list(values)
    if not vals:
        return -math.inf
    peak = max(vals)
    if math.isinf(peak) and peak < 0:
        return -math.inf
    if math.isinf(peak):
        return peak
    total = 0.0
    for value in vals:
        if math.isfinite(value):
            total += math.exp(value - peak)
    return peak + math.log(total)


def parse_chamber_lines(lines: Iterable[str]) -> dict[str, Any]:
    """Parse one chamber's raw JSONL lines.

    Exact repeated report IDs are redelivery duplicates and collapse.  Same ID
    with different content is an unresolved identity conflict.
    """
    reports: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    duplicate_count = 0
    raw_count = 0

    for line_number, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        raw_count += 1
        event = json.loads(line)
        event_type = event.get("event_type", event.get("type", "report"))
        if event_type == "missing":
            missing.append(event)
            continue
        if event_type != "report":
            issues.append({"code": "UNKNOWN_EVENT_TYPE", "line": line_number, "type": event_type})
            continue

        report_id = event.get("report_id")
        if not report_id:
            issues.append({"code": "MISSING_REPORT_ID", "line": line_number})
            continue

        payload_digest = digest_json(event)
        if report_id in seen:
            if seen[report_id] == payload_digest:
                duplicate_count += 1
                continue
            conflicts.append({"report_id": report_id, "line": line_number})
            continue
        seen[report_id] = payload_digest
        reports.append(event)

    return {
        "reports": reports,
        "missing": missing,
        "issues": issues,
        "conflicts": conflicts,
        "duplicate_count": duplicate_count,
        "raw_count": raw_count,
    }


def load_chamber_events(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return parse_chamber_lines(handle)


def select_effective_reports(
    parsed: dict[str, Any], as_of_visible_t: int | None = None
) -> list[dict[str, Any]]:
    """Select the confirmed current logical reports and align by site time.

    Correction batches explicitly replace an old report id.  Reception order is
    never used for ordering; ``t`` is the original site timeline offset.
    """
    reports = parsed["reports"]
    if as_of_visible_t is not None:
        reports = [r for r in reports if int(r.get("visible_t", 0)) <= as_of_visible_t]

    replaced: set[str] = set()
    for report in reports:
        old_id = report.get("replaces_report_id")
        if old_id:
            replaced.add(str(old_id))

    current = [r for r in reports if r.get("report_id") not in replaced]
    current.sort(key=lambda r: (int(r["t"]), int(r.get("seq", 0)), str(r["report_id"])))
    return current


def get_table(registration: dict[str, Any], chamber_id: str, table_id: str) -> dict[str, Any] | None:
    table = registration.get("tables", {}).get(table_id)
    if table is None or table.get("chamber_id") != chamber_id:
        return None
    return table


def _validate_registration(registration: dict[str, Any], chamber_id: str) -> tuple[dict[str, Any] | None, str | None]:
    chamber = registration.get("chambers", {}).get(chamber_id)
    if not chamber:
        return None, "MISSING_REGISTRATION"
    initial = chamber.get("initial")
    pi = initial.get("pi") if isinstance(initial, dict) else None
    if not isinstance(pi, list) or len(pi) != 2:
        return None, "MISSING_INITIAL_RECORD"
    try:
        values = [float(x) for x in pi]
    except (TypeError, ValueError):
        return None, "INVALID_INITIAL_RECORD"
    if any(not math.isfinite(x) or x < 0 for x in values) or sum(values) <= 0:
        return None, "INVALID_INITIAL_RECORD"
    return chamber, None


class ForwardEngine:
    """Two-state log-forward engine with resumable block anchors."""

    def __init__(
        self,
        chamber_id: str,
        registration: dict[str, Any],
        anchor_every: int = ANCHOR_BLOCK,
    ) -> None:
        self.chamber_id = chamber_id
        self.registration = registration
        self.anchor_every = anchor_every
        chamber, error = _validate_registration(registration, chamber_id)
        if error:
            raise ValueError(error)
        assert chamber is not None
        self.pi = [float(x) for x in chamber["initial"]["pi"]]
        self._table_logs: dict[str, dict[str, Any]] = {}
        self.log_alpha: list[float] | None = None
        self.processed = 0
        self.anchors: list[dict[str, Any]] = []
        self.steps: list[dict[str, Any]] = []

    def table_log(self, table_id: str) -> dict[str, Any]:
        cached = self._table_logs.get(table_id)
        if cached is not None:
            return cached
        table = get_table(self.registration, self.chamber_id, table_id)
        if table is None:
            raise KeyError(table_id)
        transition = table["transition"]
        if len(transition) != 2 or any(len(row) != 2 for row in transition):
            raise ValueError("INVALID_TRANSITION_TABLE")
        emission = table["emission"]
        log_transition = [[log_prob(x) for x in row] for row in transition]
        log_emission = {
            str(group): [log_prob(probs[STATIC]), log_prob(probs[STOPPED])]
            for group, probs in emission.items()
        }
        cached = {"table": table, "log_T": log_transition, "log_E": log_emission}
        self._table_logs[table_id] = cached
        return cached

    def start(self, report: dict[str, Any]) -> None:
        table_id = str(report.get("table_id", ""))
        cached = self.table_log(table_id)
        group = str(report["group"])
        if group not in cached["log_E"]:
            raise KeyError(f"UNKNOWN_READING_GROUP:{group}")
        logs_e = cached["log_E"][group]
        self.log_alpha = [
            log_prob(self.pi[STATIC]) + logs_e[STATIC],
            log_prob(self.pi[STOPPED]) + logs_e[STOPPED],
        ]
        self.processed = 1
        self.steps.append(report)
        self._maybe_anchor(report)

    def update(self, report: dict[str, Any]) -> None:
        if self.log_alpha is None:
            self.start(report)
            return
        cached = self.table_log(str(report.get("table_id", "")))
        group = str(report["group"])
        if group not in cached["log_E"]:
            raise KeyError(f"UNKNOWN_READING_GROUP:{group}")
        logs_e = cached["log_E"][group]
        new_alpha = [0.0, 0.0]
        for destination in (STATIC, STOPPED):
            prediction = logsumexp(
                [
                    self.log_alpha[source] + cached["log_T"][source][destination]
                    for source in (STATIC, STOPPED)
                ]
            )
            new_alpha[destination] = prediction + logs_e[destination]
        self.log_alpha = new_alpha
        self.processed += 1
        self.steps.append(report)
        self._maybe_anchor(report)

    def feed(self, report: dict[str, Any]) -> None:
        if self.log_alpha is None:
            self.start(report)
        else:
            self.update(report)

    def feed_chunks(self, chunks: Iterable[list[dict[str, Any]]]) -> None:
        for chunk in chunks:
            for report in chunk:
                self.feed(report)

    def _maybe_anchor(self, report: dict[str, Any]) -> None:
        if self.anchor_every > 0 and self.processed % self.anchor_every == 0:
            assert self.log_alpha is not None
            self.anchors.append(
                {
                    "after_index": self.processed - 1,
                    "processed": self.processed,
                    "t": int(report["t"]),
                    "report_id": report["report_id"],
                    "table_id": report.get("table_id"),
                    "log_alpha": list(self.log_alpha),
                    "digest": digest_json(list(self.log_alpha)),
                }
            )

    def snapshot(self) -> dict[str, Any]:
        assert self.log_alpha is not None
        lse = logsumexp(self.log_alpha)
        log_post = [self.log_alpha[STATIC] - lse, self.log_alpha[STOPPED] - lse]
        risk_stop = math.exp(log_post[STOPPED]) if log_post[STOPPED] > -745.0 else 0.0
        risk_static = math.exp(log_post[STATIC]) if log_post[STATIC] > -745.0 else 0.0
        return {
            "risk_stop": risk_stop,
            "risk_static": risk_static,
            "log_odds_stop": log_post[STOPPED] - log_post[STATIC],
            "log_post": log_post,
            "log_alpha": list(self.log_alpha),
            "log_normalizer": lse,
            "processed": self.processed,
            "anchors": [dict(a) for a in self.anchors],
        }


def evaluate_reports(
    chamber_id: str,
    registration: dict[str, Any],
    reports: list[dict[str, Any]],
    anchor_every: int = ANCHOR_BLOCK,
) -> dict[str, Any]:
    """Evaluate an already aligned report list and return a traceable result."""
    chamber, registration_error = _validate_registration(registration, chamber_id)
    if registration_error:
        return {
            "chamber_id": chamber_id,
            "status": "PENDING",
            "reason_code": registration_error,
            "risk_stop": None,
            "report_count": len(reports),
        }

    assert chamber is not None
    if not reports:
        return {
            "chamber_id": chamber_id,
            "status": "PENDING",
            "reason_code": "NO_CONFIRMED_REPORTS",
            "risk_stop": None,
            "report_count": 0,
        }

    # Pre-flight every table/group so one unexplained report blocks the chamber.
    for report in reports:
        table_id = str(report.get("table_id", ""))
        group = report.get("group")
        if group is None:
            return {
                "chamber_id": chamber_id,
                "status": "PENDING",
                "reason_code": "MISSING_READ_PAYLOAD",
                "detail": f"report_id={report.get('report_id')}",
                "risk_stop": None,
                "report_count": len(reports),
            }
        group = str(group)
        table = get_table(registration, chamber_id, table_id)
        if table is None:
            return {
                "chamber_id": chamber_id,
                "status": "PENDING",
                "reason_code": "TABLE_NOT_REGISTERED",
                "detail": f"table_id={table_id}",
                "risk_stop": None,
                "report_count": len(reports),
            }
        probs = table.get("emission", {}).get(group)
        if probs is None:
            return {
                "chamber_id": chamber_id,
                "status": "PENDING",
                "reason_code": "UNKNOWN_READING_GROUP",
                "detail": f"group={group}; report_id={report.get('report_id')}",
                "risk_stop": None,
                "report_count": len(reports),
            }
        if all(float(p) <= 0.0 for p in probs):
            return {
                "chamber_id": chamber_id,
                "status": "PENDING",
                "reason_code": "NO_STATE_EXPLAINS_REPORT",
                "detail": f"group={group}; report_id={report.get('report_id')}",
                "risk_stop": None,
                "report_count": len(reports),
            }

    engine = ForwardEngine(chamber_id, registration, anchor_every=anchor_every)
    try:
        for report in reports:
            engine.feed(report)
    except (KeyError, ValueError, TypeError) as exc:
        return {
            "chamber_id": chamber_id,
            "status": "PENDING",
            "reason_code": "EVALUATION_ERROR",
            "detail": str(exc),
            "risk_stop": None,
            "report_count": len(reports),
        }

    snap = engine.snapshot()
    terminal = reports[-1]
    terminal_table = engine.table_log(str(terminal.get("table_id", "")))
    terminal_group = str(terminal["group"])
    terminal_log_e = terminal_table["log_E"][terminal_group]
    batch_ids = sorted({str(r.get("batch_id")) for r in reports if r.get("batch_id")})
    result = {
        "chamber_id": chamber_id,
        "alias": chamber.get("alias"),
        "cohort": chamber.get("cohort", "standard"),
        "status": "SCORED",
        "reason_code": None,
        "risk_stop": snap["risk_stop"],
        "risk_static": snap["risk_static"],
        "log_odds_stop": snap["log_odds_stop"],
        "approval_line": registration.get("approval_line", APPROVAL_LINE),
        "approval_eligible": snap["risk_stop"] >= float(registration.get("approval_line", APPROVAL_LINE)),
        "report_count": len(reports),
        "report_batch_ids": batch_ids,
        "terminal": {
            "t": int(terminal["t"]),
            "report_id": terminal["report_id"],
            "batch_id": terminal.get("batch_id"),
            "group": terminal_group,
            "table_id": terminal.get("table_id"),
            "log_lr_stop_vs_static": terminal_log_e[STOPPED] - terminal_log_e[STATIC],
        },
        "anchor_block": anchor_every,
        "anchor_count": len(snap["anchors"]),
        "anchors": snap["anchors"],
        "input_digest": digest_json(
            [
                [r.get("report_id"), r.get("t"), r.get("group"), r.get("table_id"), r.get("batch_id")]
                for r in reports
            ]
        ),
    }
    return result


def replay_from_anchor(
    chamber_id: str,
    registration: dict[str, Any],
    anchor: dict[str, Any],
    suffix_reports: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resume a log-forward engine at an anchor and replay a local suffix."""
    engine = ForwardEngine(chamber_id, registration, anchor_every=0)
    engine.log_alpha = [float(x) for x in anchor["log_alpha"]]
    engine.processed = int(anchor["processed"])
    for report in suffix_reports:
        engine.update(report)
    snap = engine.snapshot()
    return {"risk_stop": snap["risk_stop"], "log_odds_stop": snap["log_odds_stop"], "processed": engine.processed}


def decimal_reference(
    chamber_id: str,
    registration_text: str,
    reports: list[dict[str, Any]],
    precision: int = 70,
) -> Decimal:
    """Independent high-precision normalized-filter reference.

    Unlike the production log accumulation, this recurrence renormalizes the
    filtered state distribution after every observation and uses Decimal.
    """
    registration = json.loads(registration_text, parse_float=Decimal)
    chamber = registration["chambers"][chamber_id]
    pi = [Decimal(str(x)) if not isinstance(x, Decimal) else x for x in chamber["initial"]["pi"]]
    with localcontext() as ctx:
        ctx.prec = precision
        filtered = [pi[STATIC], pi[STOPPED]]
        first = reports[0]
        table = registration["tables"][first["table_id"]]
        emission = table["emission"][first["group"]]
        unnormalized = [filtered[STATIC] * emission[STATIC], filtered[STOPPED] * emission[STOPPED]]
        total = sum(unnormalized, Decimal(0))
        filtered = [value / total for value in unnormalized]

        for report in reports[1:]:
            table = registration["tables"][report["table_id"]]
            transition = table["transition"]
            emission = table["emission"][report["group"]]
            predicted = [
                filtered[STATIC] * transition[STATIC][STATIC]
                + filtered[STOPPED] * transition[STOPPED][STATIC],
                filtered[STATIC] * transition[STATIC][STOPPED]
                + filtered[STOPPED] * transition[STOPPED][STOPPED],
            ]
            unnormalized = [
                predicted[STATIC] * emission[STATIC],
                predicted[STOPPED] * emission[STOPPED],
            ]
            total = sum(unnormalized, Decimal(0))
            if total == 0:
                raise ValueError("reference found a report explained by neither state")
            filtered = [value / total for value in unnormalized]
        return filtered[STOPPED]
