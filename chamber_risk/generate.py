"""Generate the deterministic 32-chamber overnight case and edge scenarios.

The fixture is self-contained: every table value, report batch, duplicate,
missing event, correction, directory update and application is written as
ordinary JSON/JSONL that the terminal replay can read.
"""
from __future__ import annotations

import json
import os
import random
from typing import Any

from .model import ANCHOR_BLOCK, evaluate_reports, write_jsonl

SEED = 20261210
N_BENCHMARK = 32
VALID_PER_CHAMBER = 4800
DT_SECONDS = 10
CASE_START = "2026-12-09T18:00:00+08:00"

T_INITIAL = VALID_PER_CHAMBER * DT_SECONDS  # 48000 site-clock seconds
T_TABLE_UPDATE = 48600
T_LATE_OLD_READING = 48700
T_CORRECTION = 49200
T_QUOTA_UPDATE = 49700
T_ROSTER_UPDATE = 49800
T_APP_A_NEW = 49860
T_ROUND1 = 48200
T_ROUND2 = 50000

GROUPS = [
    "Q_A", "Q_B", "Q_C",
    "S_A", "S_B",
    "R_A", "R_B", "NIGHT_R",
    "TINY_Q", "TINY_S",
]
Q_NORMAL = ["Q_A", "Q_B", "Q_C"]
S_NORMAL = ["S_A", "S_B", "R_A", "R_B"]


def write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")


def normalized_columns(q_weights: list[float], s_weights: list[float]) -> dict[str, list[float]]:
    q_sum = sum(q_weights)
    s_sum = sum(s_weights)
    return {
        "q": [w / q_sum for w in q_weights],
        "s": [w / s_sum for w in s_weights],
    }


def night_table(cid: str, version: str = "v1", rng: random.Random | None = None) -> dict[str, Any]:
    rng = rng or random.Random(f"table-{cid}-{version}")
    qw = [55.0, 25.0, 12.0, 2.0, 1.0, 0.6, 0.4, 1e-10, 1e-300, 1e-8]
    sw = [0.5, 0.3, 0.2, 55.0, 27.0, 8.0, 5.0, 22.0, 1e-8, 1e-300]
    # Small deterministic per-chamber variation while preserving risk semantics.
    qw = [max(1e-300, w * rng.uniform(0.92, 1.08)) if w > 1 else w for w in qw]
    sw = [max(1e-300, w * rng.uniform(0.92, 1.08)) if w > 1 else w for w in sw]
    cols = normalized_columns(qw, sw)
    emission = {group: [cols["q"][i], cols["s"][i]] for i, group in enumerate(GROUPS)}
    return {
        "table_id": f"T-{cid}-{version}",
        "chamber_id": cid,
        "version": version,
        "approved": True,
        "effective_t": 0 if version == "v1" else 24000,
        "source_workstation": "approved-table-service",
        "transition": [[0.995, 0.005], [0.012, 0.988]],
        "emission": emission,
    }


def quiet_table(cid: str) -> dict[str, Any]:
    qw = [62.0, 24.0, 10.0, 1.8, 1.0, 0.6, 0.4, 1e-8, 1e-300, 1e-12]
    sw = [1.0, 0.8, 0.5, 58.0, 27.0, 7.0, 4.0, 2.0, 1e-12, 1e-300]
    cols = normalized_columns(qw, sw)
    return {
        "table_id": f"T-{cid}-v1",
        "chamber_id": cid,
        "version": "v1",
        "approved": True,
        "effective_t": 0,
        "source_workstation": "approved-table-service",
        "transition": [[0.998, 0.002], [0.02, 0.98]],
        "emission": {group: [cols["q"][i], cols["s"][i]] for i, group in enumerate(GROUPS)},
    }


def random_table(cid: str, rng: random.Random, version: str = "v1") -> dict[str, Any]:
    qw = [rng.uniform(20, 70), rng.uniform(10, 35), rng.uniform(5, 20),
          rng.uniform(0.2, 4), rng.uniform(0.1, 2), rng.uniform(0.05, 1.5),
          rng.uniform(0.02, 1), rng.uniform(1e-10, 0.5), 10 ** rng.uniform(-300, -20),
          10 ** rng.uniform(-24, -8)]
    sw = [rng.uniform(0.2, 4), rng.uniform(0.1, 2), rng.uniform(0.05, 1.5),
          rng.uniform(20, 70), rng.uniform(10, 35), rng.uniform(5, 20),
          rng.uniform(0.02, 1), rng.uniform(1, 12), 10 ** rng.uniform(-24, -8),
          10 ** rng.uniform(-300, -20)]
    cols = normalized_columns(qw, sw)
    stay_q = rng.uniform(0.93, 0.999)
    stay_s = rng.uniform(0.90, 0.995)
    return {
        "table_id": f"T-{cid}-{version}",
        "chamber_id": cid,
        "version": version,
        "approved": True,
        "effective_t": 0 if version == "v1" else 24000,
        "source_workstation": "approved-table-service",
        "transition": [[stay_q, 1 - stay_q], [1 - stay_s, stay_s]],
        "emission": {group: [cols["q"][i], cols["s"][i]] for i, group in enumerate(GROUPS)},
    }


CORRECTION_GROUPS = [
    "Q_A", "Q_B", "Q_C", "S_A", "S_B",
    "MIX_A", "MIX_B", "FINAL_Q", "FINAL_S", "TINY",
]


def correction_table(cid: str) -> dict[str, Any]:
    qw = [45.0, 25.0, 3.5, 1.0, 0.5, 8.0, 8.0, 20.0, 1e-18, 1e-300]
    sw = [1.0, 0.5, 3.5, 45.0, 25.0, 8.0, 8.0, 1e-18, 20.0, 1e-300]
    cols = normalized_columns(qw, sw)
    return {
        "table_id": f"T-{cid}-v1",
        "chamber_id": cid,
        "version": "v1",
        "approved": True,
        "effective_t": 0,
        "source_workstation": "approved-table-service",
        "transition": [[0.97, 0.03], [0.04, 0.96]],
        "emission": {group: [cols["q"][i], cols["s"][i]] for i, group in enumerate(CORRECTION_GROUPS)},
    }


def sample_group(rng: random.Random, groups: list[str], probabilities: list[float]) -> str:
    return rng.choices(groups, weights=probabilities, k=1)[0]


def sample_path(rng: random.Random, n: int, table: dict[str, Any], pi: list[float]) -> list[str]:
    groups = list(table["emission"].keys())
    q_dist = [table["emission"][g][0] for g in groups]
    s_dist = [table["emission"][g][1] for g in groups]
    transition = table["transition"]
    state = rng.choices([0, 1], weights=pi, k=1)[0]
    result: list[str] = []
    for _ in range(n):
        result.append(sample_group(rng, groups, q_dist if state == 0 else s_dist))
        state = rng.choices([0, 1], weights=transition[state], k=1)[0]
    return result


def force_range(rng: random.Random, groups: list[str], start: int, end: int, choices: list[str], table: dict[str, Any], state: int) -> None:
    probs = [table["emission"][g][state] for g in choices]
    for i in range(start, min(end, len(groups))):
        groups[i] = sample_group(rng, choices, probs)


def make_report(
    cid: str,
    index: int,
    group: str,
    table_id: str,
    *,
    batch_id: str,
    visible_t: int = T_INITIAL,
    report_id: str | None = None,
    replaces: str | None = None,
    revision: int = 1,
) -> dict[str, Any]:
    return {
        "event_type": "report",
        "report_id": report_id or f"R-{cid}-{index:05d}",
        "batch_id": batch_id,
        "chamber_id": cid,
        "t": index * DT_SECONDS,
        "seq": index,
        "group": group,
        "table_id": table_id,
        "received_t": index * DT_SECONDS + DT_SECONDS,
        "visible_t": visible_t,
        "revision": revision,
        **({"replaces_report_id": replaces} if replaces else {}),
        "source": "simulated-sensor-array",
        "signed": True,
    }


def missing_event(cid: str, index: int, t: int | None = None) -> dict[str, Any]:
    return {
        "event_type": "missing",
        "chamber_id": cid,
        "t": t if t is not None else index * DT_SECONDS + 5,
        "slot_index": index,
        "reason": "sensor_no_reading",
        "visible_t": T_INITIAL,
    }


def write_chamber_file(out_dir: str, cid: str, events: list[dict[str, Any]], rng: random.Random | None = None) -> None:
    if rng is not None:
        events = list(events)
        rng.shuffle(events)
    path = os.path.join(out_dir, "reports", f"{cid}.jsonl")
    write_jsonl(path, events)


def build_benchmark_case(out_dir: str) -> dict[str, Any]:
    rng = random.Random(SEED)
    os.makedirs(os.path.join(out_dir, "reports"), exist_ok=True)
    registration: dict[str, Any] = {
        "case_id": "overnight-chamber-risk-acceptance",
        "seed": SEED,
        "case_start": CASE_START,
        "dt_seconds": DT_SECONDS,
        "approval_line": 0.85,
        "state_names": {"0": "STATIC_持续静置", "1": "STOPPED_停转"},
        "chambers": {},
        "tables": {},
    }
    manifest_special: dict[str, Any] = {}
    c001_groups: list[str] | None = None

    for number in range(1, N_BENCHMARK + 1):
        cid = f"CH-{number:03d}"
        crng = random.Random(SEED + number)
        alias = None
        pi = [0.999, 0.001]
        table_version = "v1"

        if cid == "CH-001":
            alias = "过夜极少见读数 concatenation / 末段停转"
            table = night_table(cid, "v1", crng)
            pi = [1.0 - 1e-12, 1e-12]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            # Short initial check is normal; the overnight rare run starts near
            # the beginning of the retained long tape and is followed by a long
            # stopped-like terminal segment.
            force_range(crng, groups, 0, 100, Q_NORMAL, table, 0)
            for i in range(100, 148):
                groups[i] = "NIGHT_R"
            force_range(crng, groups, 148, 2400, S_NORMAL + ["NIGHT_R"], table, 1)
            for i in range(2400, 2448):
                groups[i] = "NIGHT_R"
            force_range(crng, groups, 2448, 3200, S_NORMAL + ["NIGHT_R"], table, 1)
            force_range(crng, groups, 3200, 4800, S_NORMAL + ["NIGHT_R"], table, 1)
            force_range(crng, groups, 4560, 4800, ["S_A", "S_B", "NIGHT_R"], table, 1)
            c001_groups = list(groups)
            manifest_special[cid] = {"expected": "high_stop", "design": "near-certain Q initial; rare overnight run; long S terminal block"}
        elif cid == "CH-002":
            alias = "前半段近似 CH-001；正序末端静置，倒序末端停转"
            table = night_table(cid, "v1", crng)
            pi = [0.999, 0.001]
            if c001_groups is not None:
                # The anomalous first-half material is close to CH-001's rare-run
                # segment.  Placed at CH-002's original start it becomes the
                # terminal evidence when the same tape is analyzed backwards.
                risky_prefix = list(c001_groups[100:2400])
                groups = risky_prefix + sample_path(crng, VALID_PER_CHAMBER - len(risky_prefix), table, pi)
                force_range(crng, groups, len(risky_prefix), 2400, S_NORMAL + ["NIGHT_R"], table, 1)
            else:
                groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
                force_range(crng, groups, 0, 2400, S_NORMAL + ["NIGHT_R"], table, 1)
            force_range(crng, groups, 2400, 4700, Q_NORMAL, table, 0)
            force_range(crng, groups, 4700, 4800, ["Q_A", "Q_B", "Q_C"], table, 0)
            manifest_special[cid] = {"expected": "correct_low_stop_reversed_high"}
        elif cid == "CH-003":
            alias = "末段更正跨批准线"
            table = correction_table(cid)
            pi = [0.5, 0.5]
            groups = sample_path(crng, 4300, table, pi)
            mix_choices = ["MIX_A", "MIX_B"]
            mix_probs = [table["emission"][g][0] for g in mix_choices]
            for i in range(4300, 4799):
                groups.append(sample_group(crng, mix_choices, mix_probs))
            # Original signed final report is strongly static-favoring.
            groups.append("FINAL_Q")
            manifest_special[cid] = {
                "expected_initial": "below_line",
                "corrected_final_group": "FINAL_S",
                "correction_batch": "B-CH-003-CORR",
            }
        elif cid == "CH-004":
            alias = "甲舱：撤权后新申请退回，旧签安排保留"
            table = night_table(cid, "v1", crng)
            pi = [0.995, 0.005]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            force_range(crng, groups, 0, 3600, Q_NORMAL, table, 0)
            force_range(crng, groups, 3600, 4800, S_NORMAL + ["NIGHT_R"], table, 1)
            manifest_special[cid] = {"expected": "high_stop_permission_withdrawn"}
        elif cid in {"CH-005", "CH-010", "CH-012"}:
            alias = "同班合法高风险舱" if cid != "CH-012" else "撤权后新增的合法同班舱"
            table = night_table(cid, "v1", crng)
            pi = [0.99, 0.01]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            force_range(crng, groups, 0, 3000, Q_NORMAL, table, 0)
            force_range(crng, groups, 3000, 4800, S_NORMAL + ["NIGHT_R"], table, 1)
            manifest_special[cid] = {"expected": "high_stop_legal_shift_a"}
        elif cid in {"CH-006", "CH-007", "CH-008"}:
            alias = "二班名额竞争舱"
            table = night_table(cid, "v1", crng)
            pi = [0.99, 0.01]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            force_range(crng, groups, 0, 2600, Q_NORMAL, table, 0)
            force_range(crng, groups, 2600, 4800, S_NORMAL + ["NIGHT_R"], table, 1)
            manifest_special[cid] = {"expected": "high_stop_shift_b_capacity_two"}
        elif cid == "CH-009":
            alias = "低于批准线"
            table = quiet_table(cid)
            pi = [0.999, 0.001]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            force_range(crng, groups, 0, 4800, Q_NORMAL, table, 0)
            manifest_special[cid] = {"expected": "below_line"}
        elif cid == "CH-011":
            alias = "表更新后抵达的旧读数"
            table = random_table(cid, crng, "v1")
            table_v2 = random_table(cid, random.Random(SEED + 11011), "v2")
            pi = [0.99, 0.01]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)
            manifest_special[cid] = {"expected": "versioned_late_old_report"}
        else:
            table = random_table(cid, crng)
            pi = [crng.choice([0.999999999999, 0.999, 0.99, 0.5, 0.01, 1e-12]), crng.choice([1e-12, 0.001, 0.01, 0.5, 0.99, 1 - 1e-12])]
            pi_sum = sum(pi)
            pi = [x / pi_sum for x in pi]
            groups = sample_path(crng, VALID_PER_CHAMBER, table, pi)

        registration["chambers"][cid] = {
            "alias": alias,
            "cohort": "benchmark",
            "initial": {"pi": pi, "record_id": f"INIT-USE-{cid}", "source_batch": f"B-INIT-{cid}"},
            "table_ids": [table["table_id"]] + ([table_v2["table_id"]] if cid == "CH-011" else []),
        }
        registration["tables"][table["table_id"]] = table
        if cid == "CH-011":
            registration["tables"][table_v2["table_id"]] = table_v2

        events: list[dict[str, Any]] = []
        initial_batch = "B-CH-003-INIT" if cid == "CH-003" else f"B-{cid}-NIGHT"
        for i, group in enumerate(groups):
            this_table = table["table_id"]
            if cid == "CH-011" and i >= 2400:
                this_table = table_v2["table_id"]
            visible = T_LATE_OLD_READING if cid == "CH-011" and i == 500 else T_INITIAL
            event = make_report(cid, i, group, this_table, batch_id=initial_batch, visible_t=visible)
            if cid == "CH-003" and i == 4799:
                event["report_id"] = f"R-{cid}-04799-v1"
            events.append(event)

        if cid == "CH-001":
            # Exact redelivery of an existing signed report id.
            events.append(dict(events[1234]))
            events.append(missing_event(cid, 123))
            events.append(missing_event(cid, 2000, t=20005))
            write_chamber_file(out_dir, cid, events, rng=random.Random(SEED + 9001))
        elif cid == "CH-003":
            correction = make_report(
                cid,
                4799,
                "FINAL_S",
                table["table_id"],
                batch_id="B-CH-003-CORR",
                visible_t=T_CORRECTION,
                report_id=f"R-{cid}-04799-v2",
                replaces=f"R-{cid}-04799-v1",
                revision=2,
            )
            events.append(correction)
            write_chamber_file(out_dir, cid, events)
        elif cid in {"CH-005", "CH-010"}:
            events.append(missing_event(cid, 777))
            events.append(dict(events[333]))
            write_chamber_file(out_dir, cid, events, rng=random.Random(SEED + number + 700))
        elif cid == "CH-011":
            events.append(missing_event(cid, 42))
            write_chamber_file(out_dir, cid, events, rng=random.Random(SEED + 1100))
        else:
            if number % 5 == 0:
                events.append(missing_event(cid, number % 100))
            write_chamber_file(out_dir, cid, events)

    build_edge_cases(out_dir, registration)
    build_directory_and_applications(out_dir)
    write_json(os.path.join(out_dir, "registration.json"), registration)
    write_json(os.path.join(out_dir, "case_manifest.json"), {
        "generated_by": "chamber_risk.generate",
        "seed": SEED,
        "n_benchmark_chambers": N_BENCHMARK,
        "valid_moments_per_benchmark": VALID_PER_CHAMBER,
        "dt_seconds": DT_SECONDS,
        "anchor_block": ANCHOR_BLOCK,
        "times": {
            "round1": T_ROUND1, "initial_visible": T_INITIAL,
            "table_update": T_TABLE_UPDATE, "late_old_reading": T_LATE_OLD_READING,
            "correction": T_CORRECTION, "quota_update": T_QUOTA_UPDATE,
            "roster_update": T_ROSTER_UPDATE, "app_a_new": T_APP_A_NEW,
            "round2": T_ROUND2,
        },
        "special": manifest_special,
    })
    write_table_update_log(out_dir)
    return registration


def build_edge_cases(out_dir: str, registration: dict[str, Any]) -> None:
    # CH-MISS: prior valid readings plus an unreadable final report payload.
    cid = "CH-MISS"
    table = quiet_table(cid)
    registration["chambers"][cid] = {
        "alias": "缺读待核舱", "cohort": "edge",
        "initial": {"pi": [0.99, 0.01], "record_id": f"INIT-USE-{cid}", "source_batch": f"B-INIT-{cid}"},
        "table_ids": [table["table_id"]],
    }
    registration["tables"][table["table_id"]] = table
    events = [make_report(cid, i, "Q_A", table["table_id"], batch_id=f"B-{cid}-PARTIAL") for i in range(120)]
    events.append({
        "event_type": "report", "report_id": f"R-{cid}-00120-UNREADABLE",
        "batch_id": f"B-{cid}-FINAL-MISSING", "chamber_id": cid, "t": 1200, "seq": 120,
        "group": None, "table_id": table["table_id"], "visible_t": T_INITIAL,
        "status": "unreadable", "source": "simulated-sensor-array",
    })
    write_chamber_file(out_dir, cid, events)

    # CH-UNKNOWN: a legal-looking report uses a group absent from the table.
    cid = "CH-UNKNOWN"
    table = quiet_table(cid)
    registration["chambers"][cid] = {
        "alias": "机会表无法解释的报告", "cohort": "edge",
        "initial": {"pi": [0.99, 0.01], "record_id": f"INIT-USE-{cid}", "source_batch": f"B-INIT-{cid}"},
        "table_ids": [table["table_id"]],
    }
    registration["tables"][table["table_id"]] = table
    events = [make_report(cid, i, "Q_A", table["table_id"], batch_id=f"B-{cid}-PARTIAL") for i in range(200)]
    events.append(make_report(cid, 200, "G_NOT_IN_APPROVED_OPPORTUNITY_TABLE", table["table_id"], batch_id=f"B-{cid}-BAD"))
    write_chamber_file(out_dir, cid, events)

    # CH-NOREG: reports exist but the chamber has no approved registration/table.
    cid = "CH-NOREG"
    events = [make_report(cid, i, "Q_A", "T-CH-NOREG-v1", batch_id=f"B-{cid}-ORPHAN") for i in range(80)]
    write_chamber_file(out_dir, cid, events)

    # CH-DUP conflict: same report id signed with two different payloads.
    cid = "CH-DUPCONFLICT"
    table = quiet_table(cid)
    registration["chambers"][cid] = {
        "alias": "同编号冲突", "cohort": "edge",
        "initial": {"pi": [0.99, 0.01], "record_id": f"INIT-USE-{cid}", "source_batch": f"B-INIT-{cid}"},
        "table_ids": [table["table_id"]],
    }
    registration["tables"][table["table_id"]] = table
    events = [make_report(cid, i, "Q_A", table["table_id"], batch_id=f"B-{cid}-DUP") for i in range(100)]
    conflict = make_report(cid, 10, "S_A", table["table_id"], batch_id=f"B-{cid}-DUP-CONFLICT")
    conflict["report_id"] = events[10]["report_id"]
    events.append(conflict)
    write_chamber_file(out_dir, cid, events)


def build_directory_and_applications(out_dir: str) -> None:
    directory = {
        "approval_line": 0.85,
        "generated_by": "independent-shift-workstation",
        "shifts": {
            "SHIFT-A": {
                "name": "夜检一班（提前拆检）",
                "capacity": 6,
                "authorized_chamber_ids": [
                    "CH-001", "CH-003", "CH-004", "CH-005", "CH-009", "CH-010",
                    "CH-012", "CH-MISS", "CH-UNKNOWN",
                ],
                "version": 1,
                "source": "roster-and-quota-workstation",
                "visible_t": 47000,
            },
            "SHIFT-B": {
                "name": "夜检二班（名额2）",
                "capacity": 2,
                "authorized_chamber_ids": ["CH-006", "CH-007", "CH-008"],
                "version": 1,
                "source": "roster-and-quota-workstation",
                "visible_t": 47000,
            },
        },
    }
    write_json(os.path.join(out_dir, "directory.json"), directory)
    updates = [
        {"type": "quota", "update_id": "QUOTA-A-002", "shift_id": "SHIFT-A", "capacity": 6,
         "version": 2, "visible_t": T_QUOTA_UPDATE, "source": "quota-workstation",
         "note": "名额复核：仍为6"},
        {"type": "authorization", "update_id": "AUTH-A-REMOVE-CH004", "shift_id": "SHIFT-A",
         "chamber_id": "CH-004", "authorized": False, "version": 2,
         "visible_t": T_ROSTER_UPDATE, "source": "removable-roster-workstation",
         "note": "另一工位独立撤去甲舱 CH-004 拆检许可"},
    ]
    write_jsonl(os.path.join(out_dir, "directory_updates.jsonl"), updates)

    apps = [
        ("APP-CH001-A", "CH-001", "SHIFT-A", 48100),
        ("APP-CH003-A", "CH-003", "SHIFT-A", 48100),
        ("APP-CH004-ORIG", "CH-004", "SHIFT-A", 48100),
        ("APP-CH005-A", "CH-005", "SHIFT-A", 48100),
        ("APP-CH006-B", "CH-006", "SHIFT-B", 48100),
        ("APP-CH007-B", "CH-007", "SHIFT-B", 48100),
        ("APP-CH008-B", "CH-008", "SHIFT-B", 48100),
        ("APP-CH009-A", "CH-009", "SHIFT-A", 48100),
        ("APP-CH010-A", "CH-010", "SHIFT-A", 48100),
        ("APP-CH-MISS-A", "CH-MISS", "SHIFT-A", 48100),
        ("APP-CH-UNKNOWN-A", "CH-UNKNOWN", "SHIFT-A", 48100),
        ("APP-CH-NOREG-A", "CH-NOREG", "SHIFT-A", 48100),
        ("APP-CH004-NEW", "CH-004", "SHIFT-A", T_APP_A_NEW),
        ("APP-CH012-A", "CH-012", "SHIFT-A", 49900),
    ]
    rows = []
    for app_id, cid, shift, submitted_t in apps:
        rows.append({
            "application_id": app_id,
            "chamber_id": cid,
            "shift_id": shift,
            "slot_units": 1,
            "submitted_t": submitted_t,
            "requested_by": "experiment-administrator",
            "fixed_application": True,
            "payload_digest": "fixed-original-request",
        })
    # Exact redelivery of APP-CH006-B: resend must be idempotent.
    rows.append(dict(rows[5]))
    write_jsonl(os.path.join(out_dir, "applications.jsonl"), rows)


def write_table_update_log(out_dir: str) -> None:
    updates = [
        {
            "update_id": "TABLE-CH011-V2",
            "chamber_id": "CH-011",
            "table_id": "T-CH-011-v2",
            "supersedes_table_id": "T-CH-011-v1",
            "effective_site_t": 24000,
            "published_visible_t": T_TABLE_UPDATE,
            "source": "approved-table-service",
            "note": "旧读数 R-CH-011-00500 在更新发布后才抵达，仍按其签署的 v1 表对齐",
        }
    ]
    write_jsonl(os.path.join(out_dir, "table_updates.jsonl"), updates)


def generate_case(out_dir: str) -> dict[str, Any]:
    os.makedirs(out_dir, exist_ok=True)
    return build_benchmark_case(out_dir)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Generate deterministic chamber risk case")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "case"))
    args = parser.parse_args()
    registration = generate_case(args.out)
    print(f"generated case at {args.out}")
    print(f"benchmark chambers: {N_BENCHMARK} x {VALID_PER_CHAMBER} valid moments")
    print(f"registered chambers: {len(registration['chambers'])}; tables: {len(registration['tables'])}")


if __name__ == "__main__":
    main()
