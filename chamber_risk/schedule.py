"""Independent shift directory updates, idempotent applications and bookings."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .model import APPROVAL_LINE, digest_json


class ShiftDirectory:
    """Current shift quotas and removable-chamber authorization.

    Quota and authorization arrive as independent workstation updates and are
    replayed by original visible time.
    """

    def __init__(self, shifts: dict[str, dict[str, Any]], updates: list[dict[str, Any]] | None = None):
        self.shifts: dict[str, dict[str, Any]] = {}
        for shift_id, shift in shifts.items():
            self.shifts[shift_id] = {
                "shift_id": shift_id,
                "name": shift.get("name", shift_id),
                "capacity": int(shift["capacity"]),
                "authorized": set(shift.get("authorized_chamber_ids", [])),
                "version": int(shift.get("version", 1)),
                "source": shift.get("source", "shift-directory"),
                "visible_t": int(shift.get("visible_t", 0)),
            }
        self.updates = sorted(updates or [], key=lambda u: (int(u.get("visible_t", 0)), int(u.get("version", 0))))
        for update in self.updates:
            self._apply(update)

    @classmethod
    def from_case(cls, case_dir: str, as_of_visible_t: int | None = None) -> "ShiftDirectory":
        import os
        from .model import load_json, iter_jsonl

        shifts_path = os.path.join(case_dir, "directory.json")
        shifts = load_json(shifts_path).get("shifts", {})
        updates_path = os.path.join(case_dir, "directory_updates.jsonl")
        updates: list[dict[str, Any]] = []
        if os.path.exists(updates_path):
            for update in iter_jsonl(updates_path):
                if as_of_visible_t is None or int(update.get("visible_t", 0)) <= as_of_visible_t:
                    updates.append(update)
        directory = cls(shifts, updates)
        if as_of_visible_t is not None:
            # Base directory is itself a snapshot at directory.visible_t; include
            # it only if the requested as-of is at or after that base snapshot.
            base_visible = min((s["visible_t"] for s in directory.shifts.values()), default=0)
            if as_of_visible_t < base_visible:
                raise ValueError("directory base snapshot is later than requested as-of")
        return directory

    def _apply(self, update: dict[str, Any]) -> None:
        update_type = update.get("type")
        shift_id = update["shift_id"]
        if shift_id not in self.shifts:
            self.shifts[shift_id] = {
                "shift_id": shift_id,
                "name": update.get("name", shift_id),
                "capacity": int(update.get("capacity", 0)),
                "authorized": set(),
                "version": 0,
                "source": update.get("source", "independent-workstation"),
                "visible_t": int(update.get("visible_t", 0)),
            }
        shift = self.shifts[shift_id]
        shift["version"] = max(shift["version"], int(update.get("version", shift["version"] + 1)))
        shift["source"] = update.get("source", shift["source"])
        if update_type == "quota":
            shift["capacity"] = int(update["capacity"])
        elif update_type == "authorization":
            chamber_id = update["chamber_id"]
            if bool(update["authorized"]):
                shift["authorized"].add(chamber_id)
            else:
                shift["authorized"].discard(chamber_id)
        else:
            raise ValueError(f"unknown directory update type: {update_type}")

    def authorized(self, shift_id: str, chamber_id: str) -> bool:
        shift = self.shifts.get(shift_id)
        return bool(shift and chamber_id in shift["authorized"])

    def capacity(self, shift_id: str) -> int:
        return int(self.shifts.get(shift_id, {}).get("capacity", 0))

    def snapshot(self) -> dict[str, Any]:
        return {
            shift_id: {
                **{k: v for k, v in shift.items() if k != "authorized"},
                "authorized_chamber_ids": sorted(shift["authorized"]),
            }
            for shift_id, shift in sorted(self.shifts.items())
        }


@dataclass
class ApplicationStore:
    applications: dict[str, dict[str, Any]] = field(default_factory=dict)
    duplicate_submissions: int = 0
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_jsonl(cls, path: str, as_of_visible_t: int | None = None) -> "ApplicationStore":
        import os
        from .model import iter_jsonl

        store = cls()
        if not os.path.exists(path):
            return store
        for event in iter_jsonl(path):
            if as_of_visible_t is not None and int(event.get("submitted_t", 0)) > as_of_visible_t:
                continue
            app_id = event["application_id"]
            payload = {k: v for k, v in event.items() if k not in {"ingest_seq"}}
            if app_id in store.applications:
                old_digest = digest_json(store.applications[app_id])
                new_digest = digest_json(payload)
                if old_digest == new_digest:
                    store.duplicate_submissions += 1
                    continue
                store.conflicts.append({"application_id": app_id, "reason": "CONFLICTING_RESUBMISSION"})
                continue
            store.applications[app_id] = payload
        return store

    def ordered(self) -> list[dict[str, Any]]:
        return sorted(
            self.applications.values(),
            key=lambda app: (int(app.get("submitted_t", 0)), str(app["application_id"])),
        )


class BookingLedger:
    """Immutable issued receipts plus idempotent application occupancy."""

    def __init__(self) -> None:
        self.decisions: list[dict[str, Any]] = []
        self.receipts_by_application: dict[str, dict[str, Any]] = {}
        self.receipts_by_id: dict[str, dict[str, Any]] = {}

    def occupancy(self, shift_id: str) -> int:
        return sum(
            1
            for receipt in self.receipts_by_application.values()
            if receipt["shift_id"] == shift_id and receipt["status"] == "ISSUED"
        )

    def add_decision(self, decision: dict[str, Any], receipt: dict[str, Any] | None = None) -> None:
        self.decisions.append(decision)
        if receipt is not None:
            self.receipts_by_application[receipt["application_id"]] = receipt
            self.receipts_by_id[receipt["receipt_id"]] = receipt

    def replay_application(self, application_id: str) -> dict[str, Any] | None:
        return self.receipts_by_application.get(application_id)


def _seal_receipt(receipt: dict[str, Any]) -> str:
    sealed = {k: v for k, v in receipt.items() if k != "seal"}
    return digest_json(sealed)


def run_schedule(
    run_id: str,
    applications: list[dict[str, Any]],
    risks: dict[str, dict[str, Any]],
    directory: ShiftDirectory,
    ledger: BookingLedger | None = None,
    *,
    approval_line: float = APPROVAL_LINE,
    now_wall: float | None = None,
) -> tuple[BookingLedger, list[dict[str, Any]]]:
    """Apply threshold, authorization and quota rules in deterministic order."""
    ledger = ledger or BookingLedger()
    decisions: list[dict[str, Any]] = []
    wall = time.time() if now_wall is None else now_wall

    for app in applications:
        app_id = app["application_id"]
        chamber_id = app["chamber_id"]
        shift_id = app["shift_id"]
        units = int(app.get("slot_units", app.get("requested_units", 1)))
        existing = ledger.replay_application(app_id)
        if existing is not None:
            decision = {
                "run_id": run_id,
                "application_id": app_id,
                "chamber_id": chamber_id,
                "shift_id": shift_id,
                "decision": "ISSUED",
                "reason_code": "IDEMPOTENT_REPLAY",
                "receipt_id": existing["receipt_id"],
                "occupancy_after": ledger.occupancy(shift_id),
                "wall_time": wall,
                "replayed": True,
            }
            decisions.append(decision)
            ledger.decisions.append(decision)
            continue

        risk = risks.get(chamber_id)
        decision_base = {
            "run_id": run_id,
            "application_id": app_id,
            "chamber_id": chamber_id,
            "shift_id": shift_id,
            "slot_units": units,
            "submitted_t": app.get("submitted_t"),
            "wall_time": wall,
        }

        if risk is None or risk.get("status") != "SCORED" or risk.get("risk_stop") is None:
            reason = (risk or {}).get("reason_code", "RISK_UNAVAILABLE")
            decision = {**decision_base, "decision": "REJECTED", "reason_code": f"PENDING_REVIEW:{reason}"}
            ledger.add_decision(decision)
            decisions.append(decision)
            continue

        risk_value = float(risk["risk_stop"])
        if risk_value < approval_line:
            decision = {
                **decision_base,
                "decision": "REJECTED",
                "reason_code": "BELOW_APPROVAL_LINE",
                "risk_stop": risk_value,
                "approval_line": approval_line,
                "report_batch_ids": risk.get("report_batch_ids", []),
            }
            ledger.add_decision(decision)
            decisions.append(decision)
            continue

        if not directory.authorized(shift_id, chamber_id):
            decision = {
                **decision_base,
                "decision": "REJECTED",
                "reason_code": "UNAUTHORIZED",
                "risk_stop": risk_value,
                "approval_line": approval_line,
                "report_batch_ids": risk.get("report_batch_ids", []),
                "directory_version": directory.shifts[shift_id]["version"],
            }
            ledger.add_decision(decision)
            decisions.append(decision)
            continue

        occupied = ledger.occupancy(shift_id)
        capacity = directory.capacity(shift_id)
        if occupied + units > capacity:
            decision = {
                **decision_base,
                "decision": "REJECTED",
                "reason_code": "SHIFT_FULL",
                "risk_stop": risk_value,
                "approval_line": approval_line,
                "capacity": capacity,
                "occupied_before": occupied,
                "available_before": capacity - occupied,
                "report_batch_ids": risk.get("report_batch_ids", []),
            }
            ledger.add_decision(decision)
            decisions.append(decision)
            continue

        receipt_id = f"RCP-{run_id}-{app_id}"
        receipt = {
            "receipt_id": receipt_id,
            "run_id": run_id,
            "application_id": app_id,
            "chamber_id": chamber_id,
            "shift_id": shift_id,
            "slot_units": units,
            "status": "ISSUED",
            "decision": "ISSUED",
            "reason_code": "APPROVED_HIGH_RISK",
            "risk_stop": risk_value,
            "approval_line": approval_line,
            "risk_snapshot_digest": digest_json(
                {
                    "chamber_id": chamber_id,
                    "risk_stop": risk_value,
                    "report_batch_ids": risk.get("report_batch_ids", []),
                    "input_digest": risk.get("input_digest"),
                }
            ),
            "report_batch_ids": risk.get("report_batch_ids", []),
            "terminal_report_id": risk.get("terminal", {}).get("report_id"),
            "directory_version": directory.shifts[shift_id]["version"],
            "issued_wall_time": wall,
            "issued_logical_t": app.get("decision_t", app.get("submitted_t")),
        }
        receipt["seal"] = _seal_receipt(receipt)
        occupancy_after = occupied + units
        decision = {
            **decision_base,
            "decision": "ISSUED",
            "reason_code": "APPROVED_HIGH_RISK",
            "receipt_id": receipt_id,
            "risk_stop": risk_value,
            "capacity": capacity,
            "occupied_before": occupied,
            "occupancy_after": occupancy_after,
            "receipt_seal": receipt["seal"],
        }
        ledger.add_decision(decision, receipt)
        decisions.append(decision)

    return ledger, decisions


def decision_summary(decisions: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {"total": len(decisions), "issued": 0, "rejected": 0, "replayed": 0, "by_reason": {}}
    for decision in decisions:
        if decision.get("replayed"):
            summary["replayed"] += 1
        if decision["decision"] == "ISSUED":
            summary["issued"] += 1
        else:
            summary["rejected"] += 1
        reason = decision.get("reason_code", "UNKNOWN")
        summary["by_reason"][reason] = summary["by_reason"].get(reason, 0) + 1
    return summary
