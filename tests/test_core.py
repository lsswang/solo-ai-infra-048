import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chamber_risk.model import (
    decimal_reference,
    evaluate_reports,
    parse_chamber_lines,
    replay_from_anchor,
    select_effective_reports,
)
from chamber_risk.schedule import ApplicationStore, BookingLedger, ShiftDirectory, run_schedule


def make_registration():
    return {
        "approval_line": 0.85,
        "chambers": {
            "T": {"initial": {"pi": [0.5, 0.5]}, "table_ids": ["T-v1"]},
            "NOREG": {"initial": {"pi": [0.5, 0.5]}, "table_ids": []},
        },
        "tables": {
            "T-v1": {
                "chamber_id": "T",
                "transition": [[0.9, 0.1], [0.1, 0.9]],
                "emission": {
                    "A": [0.9, 0.1],
                    "B": [0.1, 0.9],
                    "RARE": [1e-300, 1e-12],
                },
            }
        },
    }


def report(index, group="A", table="T-v1", batch="B1"):
    return {
        "event_type": "report",
        "report_id": f"R{index}",
        "batch_id": batch,
        "chamber_id": "T",
        "t": index * 10,
        "seq": index,
        "group": group,
        "table_id": table,
        "visible_t": 1000,
    }


class ModelTests(unittest.TestCase):
    def test_log_domain_matches_decimal_reference(self):
        reg = make_registration()
        reports = [report(i, "A" if i < 20 else ("B" if i < 40 else "RARE")) for i in range(60)]
        result = evaluate_reports("T", reg, reports, anchor_every=16)
        self.assertEqual(result["status"], "SCORED")
        text = json.dumps(reg)
        ref = decimal_reference("T", text, reports, precision=60)
        self.assertLess(abs(result["risk_stop"] - float(ref)), 1e-12)
        self.assertGreater(result["risk_stop"], 0.99)

    def test_unknown_group_and_missing_registration_are_pending(self):
        reg = make_registration()
        unknown = [report(0, "NOT_A_GROUP")]
        result = evaluate_reports("T", reg, unknown)
        self.assertEqual(result["status"], "PENDING")
        self.assertEqual(result["reason_code"], "UNKNOWN_READING_GROUP")

        missing = evaluate_reports("NO-CHAMBER", reg, [report(0, table="X")])
        self.assertEqual(missing["reason_code"], "MISSING_REGISTRATION")

    def test_duplicate_ids_collapse_and_order_aligns_by_time(self):
        lines = [
            json.dumps(report(2, "B")),
            json.dumps(report(0, "A")),
            json.dumps(report(1, "A")),
            json.dumps(report(0, "A")),  # exact redelivery
            json.dumps({"event_type": "missing", "t": 5}),
        ]
        parsed = parse_chamber_lines(lines)
        self.assertEqual(parsed["duplicate_count"], 1)
        self.assertEqual(len(parsed["reports"]), 3)
        selected = select_effective_reports(parsed)
        self.assertEqual([r["seq"] for r in selected], [0, 1, 2])

    def test_anchor_replay_equals_full_result(self):
        reg = make_registration()
        reports = [report(i, "A" if i % 3 else "B") for i in range(600)]
        full = evaluate_reports("T", reg, reports, anchor_every=256)
        anchor = full["anchors"][-1]
        self.assertEqual(anchor["processed"], 512)
        suffix = reports[anchor["processed"]:]
        replay = replay_from_anchor("T", reg, anchor, suffix)
        self.assertEqual(replay["risk_stop"], full["risk_stop"])
        self.assertEqual(len(suffix), 88)


class ScheduleTests(unittest.TestCase):
    def test_threshold_authorization_capacity_and_idempotent_resend(self):
        directory = ShiftDirectory({
            "S1": {"capacity": 1, "authorized_chamber_ids": ["A", "B", "E"], "visible_t": 0},
            "S2": {"capacity": 2, "authorized_chamber_ids": ["C"]},
        })
        risks = {
            "A": {"status": "SCORED", "risk_stop": 0.99, "report_batch_ids": ["BA"]},
            "B": {"status": "SCORED", "risk_stop": 0.98, "report_batch_ids": ["BB"]},
            "C": {"status": "PENDING", "reason_code": "MISSING_READ_PAYLOAD"},
            "D": {"status": "SCORED", "risk_stop": 0.10, "report_batch_ids": ["BD"]},
            "E": {"status": "SCORED", "risk_stop": 0.97, "report_batch_ids": ["BE"]},
        }
        apps = [
            {"application_id": "APP-A", "chamber_id": "A", "shift_id": "S1", "slot_units": 1, "submitted_t": 1},
            {"application_id": "APP-B", "chamber_id": "B", "shift_id": "S1", "slot_units": 1, "submitted_t": 2},
            {"application_id": "APP-C", "chamber_id": "C", "shift_id": "S2", "slot_units": 1, "submitted_t": 3},
            {"application_id": "APP-D", "chamber_id": "D", "shift_id": "S1", "slot_units": 1, "submitted_t": 4},
            {"application_id": "APP-E", "chamber_id": "E", "shift_id": "S1", "slot_units": 1, "submitted_t": 5},
        ]
        ledger = BookingLedger()
        _, decisions = run_schedule("R1", apps, risks, directory, ledger, approval_line=0.85, now_wall=1.0)
        by_app = {d["application_id"]: d for d in decisions}
        self.assertEqual(by_app["APP-A"]["decision"], "ISSUED")
        self.assertEqual(by_app["APP-B"]["reason_code"], "SHIFT_FULL")
        self.assertTrue(by_app["APP-C"]["reason_code"].startswith("PENDING_REVIEW:"))
        self.assertEqual(by_app["APP-D"]["reason_code"], "BELOW_APPROVAL_LINE")
        # E is authorized but S1 is already full; add an unauthorized case separately.
        self.assertEqual(by_app["APP-E"]["reason_code"], "SHIFT_FULL")
        self.assertEqual(ledger.occupancy("S1"), 1)

        directory.shifts["S1"]["authorized"].discard("E")
        apps.append({"application_id": "APP-E2", "chamber_id": "E", "shift_id": "S1", "slot_units": 1})
        _, decisions2 = run_schedule("R2", apps, risks, directory, ledger, approval_line=0.85, now_wall=2.0)
        by_app2 = {d["application_id"]: d for d in decisions2}
        self.assertTrue(by_app2["APP-A"]["replayed"])
        self.assertEqual(by_app2["APP-E2"]["reason_code"], "UNAUTHORIZED")
        self.assertEqual(len(ledger.receipts_by_application), 1)
        self.assertEqual(ledger.occupancy("S1"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
