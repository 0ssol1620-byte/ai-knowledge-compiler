"""WO-RTR-11b: power statement, H2 plan, custody and the fake-transport dry run.

Offline, synthetic data only.

No real H2 gold, no dev2 matrix, no Mistral number is used here: fixtures are made up and say so.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from same_condition import custodian, h2_dry_run, h2_plan, h2_power
from same_condition.custodian import AccessLog, CustodyError

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
SHA = "sha256:" + "a" * 64
PREREG = (
    Path(__file__).resolve().parents[4]
    / "docs"
    / "audit"
    / "ARENA_PREREG_H1_H5_PROPOSED_20261207.json"
)

MEASURED: dict[
    str, Any
] = {  # synthetic: shapes and magnitudes of measured_inputs.json, not receipts
    "page_runs_h2": 450,
    "hosted_usd_per_page_run": {
        "mistral_ocr_4": 0.004,
        "gemini_4_hydrogen_sync": 0.01,
        "basis": "synthetic",
    },
    "pod_timing_s_per_page_run": {
        "mineru": {"mean": 16.0, "p95": 18.0},
        "mineru_vlm": {"mean": 39.0, "p95": 57.0},
        "ovisocr3": {"mean": 6.0, "p95": 9.0},
    },
    "h3_anthropic_api": {
        "usd_per_page_run_low": 0.013,
        "usd_per_page_run_high": 0.0145,
        "plan_usd_per_page_run": 0.024,
    },
}


# ---------------------------------------------------------------- power


def test_mcnemar_power_matches_a_brute_force_enumeration() -> None:
    n, pd, d = 12, 0.5, 0.3
    from math import comb

    p_b, p_c, p_0 = (pd + d) / 2, (pd - d) / 2, 1 - pd
    brute = 0.0
    for b in range(n + 1):
        for c in range(n - b + 1):
            nd = b + c
            k = min(b, c)
            tail = sum(comb(nd, i) for i in range(k + 1)) / 2**nd if nd else 1.0
            if nd and min(1.0, 2 * tail) <= 0.05:
                brute += comb(n, b) * comb(n - b, c) * p_b**b * p_c**c * p_0 ** (n - nd)
    assert h2_power.mcnemar_power(n, pd, d) == pytest.approx(brute, abs=1e-9)


def test_power_grows_with_effect_and_pages_and_has_a_floor_at_no_effect() -> None:
    assert h2_power.mcnemar_power(225, 0.2, 0.0) < 0.05
    assert h2_power.mcnemar_power(225, 0.2, 0.05) < h2_power.mcnemar_power(225, 0.2, 0.10)
    assert h2_power.mcnemar_power(60, 0.2, 0.1) < h2_power.mcnemar_power(225, 0.2, 0.1)


def test_min_detectable_is_none_when_the_discordance_cannot_carry_it() -> None:
    assert h2_power.min_detectable_d(20, 0.05) is None
    got = h2_power.min_detectable_d(225, 0.3)
    assert got is not None and 0 < got <= 0.3


@pytest.mark.parametrize(
    "n,pd,d", [(0, 0.2, 0.1), (10, 0.0, 0.0), (10, 0.2, 0.3), (10, 0.2, -0.1), (10, 1.5, 0.1)]
)
def test_bad_power_inputs_are_refused(n: int, pd: float, d: float) -> None:
    with pytest.raises(h2_power.PowerError):
        h2_power.mcnemar_power(n, pd, d)


def _pages(flags: list[int], n_fields: int = 10) -> list[h2_power.Page]:
    return [(n_fields if f else n_fields - 3, n_fields, bool(f)) for f in flags]


def test_projection_shrinks_with_sqrt_of_pages_and_underpowered_is_declared() -> None:
    assert h2_power.project(0.03) == pytest.approx(0.03 * (60 / 225) ** 0.5)
    se = h2_power.project(0.05)
    assert h2_power.verdict(h2_power.resolvable(se) + 1e-9, se) == "RESOLVABLE"
    assert h2_power.verdict(h2_power.resolvable(se) - 1e-9, se) == "UNDERPOWERED"
    with pytest.raises(h2_power.PowerError):
        h2_power.project(0.03, h2_pages=0)


def test_resolvable_margin_carries_the_power_term() -> None:
    # alpha 0.025 one-sided + power 0.80 (1.959964 + 0.841621), not alpha alone
    assert h2_power.resolvable(0.01) == pytest.approx(0.02801585)


def test_bootstrap_is_deterministic_and_pairs_must_match() -> None:
    a, b = _pages([1, 1, 0, 1, 0, 1] * 10), _pages([1, 0, 0, 1, 1, 1] * 10)
    one = h2_power.yield_diff_se(a, b, boot=200)
    assert one == h2_power.yield_diff_se(a, b, boot=200)
    with pytest.raises(h2_power.PowerError):
        h2_power.yield_diff_se(a, b[:-1])
    with pytest.raises(h2_power.PowerError):
        h2_power.log_trusted_ratio_se(_pages([0, 0, 0]), _pages([1, 1, 1]))


# ---------------------------------------------------------------- plan


def test_pod_cap_comes_from_p95_and_never_exceeds_the_limit() -> None:
    k, cap = h2_plan.pod_split(450, 57.0)
    assert k == 3 and cap <= h2_plan.CAP_MAX_H
    assert h2_plan.pod_split(450, 18.0)[0] == 1
    assert h2_plan.pod_cap_h(150, 57.0) == pytest.approx(0.75 + 150 * 57 / 3600 + 0.25)


def test_split_that_cannot_fit_is_refused_by_name() -> None:
    with pytest.raises(h2_plan.PlanError, match="POD_SPLIT_IMPOSSIBLE"):
        h2_plan.pod_split(450, 600.0)
    with pytest.raises(h2_plan.PlanError, match="BAD_INPUT"):
        h2_plan.pod_cap_h(0, 10.0)


def test_reserve_is_gpu_plus_disk_and_covers_the_rtr10_billed_pod() -> None:
    assert h2_plan.ALL_IN_HOURLY > h2_plan.GPU_HOURLY
    assert h2_plan.reserve_usd(2.0) == pytest.approx(2.0 * h2_plan.ALL_IN_HOURLY)
    # RTR-10 billed 1.205827 USD for 7,251,655 ms: the all-in rate must cover it (GPU-only did not)
    billed_rate = 1.205827 / (7_251_655 / 3_600_000)
    assert h2_plan.ALL_IN_HOURLY >= billed_rate > h2_plan.GPU_HOURLY


def test_shards_are_stable_disjoint_complete_and_stratum_balanced() -> None:
    ids = [f"d{i:03d}.pdf" for i in range(40)] + [f"d{i:03d}-scan_poor.pdf" for i in range(40)]
    s = h2_plan.shard(ids, 3)
    assert s == h2_plan.shard(list(reversed(ids)), 3)
    assert sorted(x for part in s for x in part) == sorted(ids)
    for part in s:
        h = sum(1 for x in part if x.endswith("-scan_poor.pdf"))
        assert abs(h - (len(part) - h)) <= 1
    with pytest.raises(h2_plan.PlanError):
        h2_plan.shard(ids + ids[:1], 3)


def test_cost_table_without_and_with_h3_and_the_subscription_arm_is_free() -> None:
    no, yes = (
        h2_plan.cost_table(MEASURED, with_h3=False),
        h2_plan.cost_table(MEASURED, with_h3=True),
    )
    assert not any(line["arm"].startswith("h3_") for line in no["lines"])
    h3 = next(line for line in yes["lines"] if line["arm"].startswith("h3_"))
    assert yes["expected_usd"] == pytest.approx(no["expected_usd"] + h3["usd"])
    assert (
        next(line for line in no["lines"] if line["arm"] == "claude_cli_subscription")["usd"] == 0.0
    )
    assert no["expected_usd"] == pytest.approx(
        450 * 0.004 + 450 * 0.01 + sum(no["pods"][a]["expected_usd"] for a in h2_plan.POD_ARMS)
    )
    assert no["pod_reservations_usd"] > sum(no["pods"][a]["expected_usd"] for a in h2_plan.POD_ARMS)


def _shards(tmp: Path) -> dict[str, dict[str, Any]]:
    return {
        "mineru-p0": {
            "pod_id": "podA",
            "created_at": "2026-12-08T09:00:00Z",
            "lifetime_cap_h": 3.0,
        },
        "ovisocr3-p0": {
            "pod_id": "podB",
            "created_at": "2026-12-08T09:00:00Z",
            "lifetime_cap_h": 2.0,
        },
    }


def test_teardown_is_triggered_by_files_and_by_the_cap_never_by_nothing(tmp_path: Path) -> None:
    s, t0 = _shards(tmp_path), datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
    assert h2_plan.teardown_due(tmp_path, s, t0 + timedelta(hours=1)) == {}
    (tmp_path / "collection.ovisocr3-p0.json").write_text("{}", encoding="utf-8")
    assert h2_plan.teardown_due(tmp_path, s, t0 + timedelta(hours=1)) == {
        "podB": "SHARD_COLLECTION_PRESENT"
    }
    late = h2_plan.teardown_due(tmp_path, s, t0 + timedelta(hours=3, minutes=1))
    assert late["podA"] == "LIFETIME_CAP_PASSED_OVERDUE"
    (tmp_path / "RUN_SUMMARY.json").write_text("{}", encoding="utf-8")
    assert set(h2_plan.teardown_due(tmp_path, s, t0)) == {"podA", "podB"}


@pytest.mark.parametrize("marker", ["STOP", "STOPPED_BY_SIGNAL"])  # STOP is the runbook command
def test_a_hard_kill_marker_ends_every_pod(tmp_path: Path, marker: str) -> None:
    (tmp_path / marker).write_text("", encoding="utf-8")
    due = h2_plan.teardown_due(tmp_path, _shards(tmp_path), datetime(2026, 12, 8, 9, 5, tzinfo=UTC))
    assert set(due.values()) == {f"STOP_MARKER_PRESENT:{marker}"}


# ---------------------------------------------------------------- custody


SCORER = b"# synthetic scorer v1\n"
# the pin format: sha256 of "<file sha256>  <file name>\n" lines (stated here so a change shows)
SCORER_SHA = (
    "sha256:"
    + hashlib.sha256(f"{hashlib.sha256(SCORER).hexdigest()}  scorer.py\n".encode()).hexdigest()
)


def _open(log: AccessLog, grant: str, path: Path, **kw: Any) -> bytes:
    return custodian.open_gold(
        log, grant, path, scorer_paths=[log.path.parent / "scorer.py"], now=NOW, **kw
    )


def _sealed(tmp: Path, content: bytes = b"synthetic gold\n") -> tuple[AccessLog, Path]:
    gold = tmp / "synthetic.jsonl"
    gold.write_bytes(content)
    (tmp / "scorer.py").write_bytes(SCORER)
    log = AccessLog(tmp / "access.jsonl")
    custodian.seal(
        log,
        gold_sha256="sha256:" + hashlib.sha256(content).hexdigest(),
        manifest_sha256=custodian.H2_MANIFEST_SHA256,
        custodian="cust",
        now=NOW,
    )
    return log, gold


def _pre() -> dict[str, Any]:
    return {
        "prereg_sha256": SHA,
        "prereg_frozen_at": "2026-12-08T08:00:00Z",
        "independent_review_receipt_sha256": SHA,
        "policies_sha256": SHA,
        "runner_code_sha256": SHA,
        "a0_raw_manifest_sha256": SHA,
        "scorer_code_sha256": SCORER_SHA,
        "h2_manifest_sha256": custodian.H2_MANIFEST_SHA256,
        "arm_raw_manifests": {
            "a": {"sha256": SHA, "created_at": "2026-12-08T09:00:00Z"},
            "b": {"sha256": SHA, "created_at": "2026-12-08T10:00:00Z"},
        },
    }


def test_happy_path_opens_once_and_logs_every_step(tmp_path: Path) -> None:
    log, gold = _sealed(tmp_path)
    grant = custodian.request_open(log, _pre(), requester="lead", now=NOW)
    assert _open(log, grant, gold) == b"synthetic gold\n"
    assert [e["event"] for e in AccessLog(log.path).events] == ["seal", "grant", "open"]


def test_a_second_open_is_refused_even_with_fresh_preconditions(tmp_path: Path) -> None:
    log, gold = _sealed(tmp_path)
    grant = custodian.request_open(log, _pre(), requester="lead", now=NOW)
    _open(log, grant, gold)
    with pytest.raises(CustodyError) as e1:
        custodian.request_open(log, _pre(), requester="lead", now=NOW)
    with pytest.raises(CustodyError) as e2:
        _open(log, grant, gold)
    assert e1.value.code == e2.value.code == "ALREADY_OPENED"
    assert log.of("refused")  # refusals are touches too


@pytest.mark.parametrize(
    "field",
    [
        "prereg_sha256",
        "independent_review_receipt_sha256",
        "policies_sha256",
        "runner_code_sha256",
        "a0_raw_manifest_sha256",
        "scorer_code_sha256",
        "prereg_frozen_at",
        "arm_raw_manifests",
    ],
)
def test_every_missing_precondition_refuses_by_name(tmp_path: Path, field: str) -> None:
    log, _ = _sealed(tmp_path)
    pre = _pre()
    del pre[field]
    with pytest.raises(CustodyError) as e:
        custodian.request_open(log, pre, requester="lead", now=NOW)
    assert e.value.code == f"PRECONDITION_MISSING:{field}"
    assert not log.of("grant")


def test_malformed_and_wrong_manifest_preconditions_refuse(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    bad = _pre() | {"policies_sha256": "not-a-hash"}
    with pytest.raises(CustodyError, match="PRECONDITION_BAD:policies_sha256"):
        custodian.request_open(log, bad, requester="lead", now=NOW)
    wrong = _pre() | {"h2_manifest_sha256": SHA}
    with pytest.raises(CustodyError, match="PRECONDITION_BAD:h2_manifest_sha256"):
        custodian.request_open(log, wrong, requester="lead", now=NOW)
    one = _pre() | {
        "arm_raw_manifests": {"a": {"sha256": SHA, "created_at": "2026-12-08T09:00:00Z"}}
    }
    with pytest.raises(CustodyError, match="PRECONDITION_MISSING:arm_raw_manifests"):
        custodian.request_open(log, one, requester="lead", now=NOW)


def test_margins_frozen_after_an_arm_ran_is_refused(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    late = _pre() | {"prereg_frozen_at": "2026-12-08T09:30:00Z"}  # arm a ran at 09:00
    with pytest.raises(CustodyError) as e:
        custodian.request_open(log, late, requester="lead", now=NOW)
    assert e.value.code == "FREEZE_NOT_BEFORE_RUN"
    same = _pre() | {"prereg_frozen_at": "2026-12-08T09:00:00Z"}  # equal is not before
    with pytest.raises(CustodyError, match="FREEZE_NOT_BEFORE_RUN"):
        custodian.request_open(log, same, requester="lead", now=NOW)


def test_the_custodian_cannot_request_their_own_open_and_an_unsealed_log_refuses(
    tmp_path: Path,
) -> None:
    log, _ = _sealed(tmp_path)
    with pytest.raises(CustodyError, match="SELF_CUSTODY"):
        custodian.request_open(log, _pre(), requester="cust", now=NOW)
    empty = AccessLog(tmp_path / "other.jsonl")
    with pytest.raises(CustodyError, match="NOT_SEALED"):
        custodian.request_open(empty, _pre(), requester="lead", now=NOW)
    with pytest.raises(CustodyError, match="GRANT_UNKNOWN"):
        _open(log, "nope", tmp_path / "synthetic.jsonl")


def test_a_file_that_is_not_the_sealed_one_is_refused_after_the_open_is_logged(
    tmp_path: Path,
) -> None:
    log, gold = _sealed(tmp_path)
    grant = custodian.request_open(log, _pre(), requester="lead", now=NOW)
    gold.write_bytes(b"tampered\n")
    with pytest.raises(CustodyError, match="GOLD_SHA_MISMATCH"):
        _open(log, grant, gold)
    assert log.of("open")  # write-ahead: the attempt stays on record and H2 cannot be opened again


def test_the_open_line_is_written_before_the_file_is_read(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    grant = custodian.request_open(log, _pre(), requester="lead", now=NOW)
    with pytest.raises(FileNotFoundError):
        _open(log, grant, tmp_path / "missing.jsonl")
    assert log.of("open")  # the read failed, the attempt is still on record


def test_a_broken_or_edited_log_refuses_to_load(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    lines = log.path.read_text(encoding="utf-8").splitlines()
    log.path.write_text(lines[0].replace("cust", "evil") + "\n", encoding="utf-8")
    with pytest.raises(CustodyError, match="LOG_CHAIN_BROKEN"):
        AccessLog(log.path)
    log.path.write_text("not json\n", encoding="utf-8")
    with pytest.raises(CustodyError, match="LOG_CHAIN_BROKEN"):
        AccessLog(log.path)


def test_a_dry_run_never_names_the_real_h2_file_or_bytes(tmp_path: Path) -> None:
    log, gold = _sealed(tmp_path)
    grant = custodian.request_open(log, _pre(), requester="lead", now=NOW)
    real = tmp_path / "build" / "eg04" / "gold.sealed.jsonl"
    with pytest.raises(CustodyError, match="DRYRUN_TOUCHES_H2"):
        _open(log, grant, real, dry_run=True)
    assert not log.of("open")  # refused before anything was read or logged
    assert custodian.H2_GOLD_SEALED_SHA256.startswith("sha256:34cb15b4")
    assert gold.exists()


def test_seal_is_once_and_validated(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    with pytest.raises(CustodyError, match="ALREADY_SEALED"):
        custodian.seal(log, gold_sha256=SHA, manifest_sha256=SHA, custodian="x", now=NOW)
    with pytest.raises(CustodyError, match="BAD_SEAL"):
        custodian.seal(
            AccessLog(tmp_path / "n.jsonl"),
            gold_sha256="abc",
            manifest_sha256=SHA,
            custodian="x",
            now=NOW,
        )


# ---------------------------------------------------------------- dry run


def test_dry_run_reproduces_the_sc1_p3_cost_table(tmp_path: Path) -> None:
    r = h2_dry_run.reproduce_plan_table(tmp_path)
    assert r["reproduced"] is True
    assert r["plan_required_usd"] == pytest.approx(19.5817, abs=1e-4)
    assert r["plan_required_plus_30pct"] == 25.46


def test_dry_run_of_the_measured_plan_balances_to_the_cent_and_leaves_no_open_reservation(
    tmp_path: Path,
) -> None:
    for name, h3, cap in (("a", False, 20.0), ("b", True, 30.0)):
        (tmp_path / name).mkdir()
        r = h2_dry_run.run_measured(MEASURED, tmp_path / name, with_h3=h3, cap=cap)
        assert r["within_chunk_rounding"] and r["open_reservations"] == 0
        assert r["teardown_before_any_collection"] == {} and r["pods"] == 5


def test_dry_run_opens_no_socket_and_custody_runs_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("the dry run must not open a socket")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    out = h2_dry_run.custody_dry_run(tmp_path)
    assert out["second_open"] == "ALREADY_OPENED"
    assert out["log_events"] == ["seal", "grant", "open", "refused"]
    (tmp_path / "x").mkdir()
    h2_dry_run.run_measured(MEASURED, tmp_path / "x", with_h3=False, cap=20.0)


def test_budget_cap_below_the_pod_reservations_is_refused(tmp_path: Path) -> None:
    from same_condition.ledger import BudgetExceeded

    with pytest.raises(BudgetExceeded):
        h2_dry_run.run_measured(MEASURED, tmp_path, with_h3=False, cap=5.0)


# ---------------------------------------------------------------- the proposed preregistration


def test_prereg_is_a_proposal_not_a_freeze_and_nothing_is_calibrated() -> None:
    doc = json.loads(PREREG.read_text(encoding="utf-8"))
    assert doc["status"] == "PROPOSED_NOT_FROZEN"
    assert doc["frozen_at"] is None and doc["frozen_by"] is None
    assert doc["calibrated"] is False
    assert [h["id"] for h in doc["hypotheses"]] == ["H1", "H2", "H3", "H4", "H5"]
    for h in doc["hypotheses"]:
        assert h["margin_status"] == "UNCALIBRATED_PROPOSAL"
        assert (
            "pooled" not in h["strata"] or "never pooled" in h["strata"]
        )  # no hypothesis pools R with H
    assert doc["strata"].startswith("R and H are reported and decided separately")
    assert (
        doc["hypotheses"][0]["strata"]
        == doc["hypotheses"][1]["strata"]
        == "R and H separately, never pooled"
    )


# ---------------------------------------------------------------- review r1 fixes


def _granted(tmp: Path) -> tuple[AccessLog, Path, str]:
    log, gold = _sealed(tmp)
    return log, gold, custodian.request_open(log, _pre(), requester="lead", now=NOW)


def test_a_stale_instance_cannot_open_after_another_instance_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_a, gold, grant = _granted(tmp_path)
    log_b = AccessLog(log_a.path)  # loaded before A opens: B holds the grant too
    _open(log_a, grant, gold)
    reads: list[Path] = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or real(self))
    with pytest.raises(CustodyError, match="LOG_STALE"):
        _open(log_b, grant, gold)
    assert gold not in reads  # refused before the gold was read
    assert [e["event"] for e in AccessLog(log_a.path).events] == ["seal", "grant", "open"]


def test_a_stale_instance_cannot_request_or_seal_and_a_fresh_one_is_refused_by_name(
    tmp_path: Path,
) -> None:
    log_a, gold, grant = _granted(tmp_path)
    log_b = AccessLog(log_a.path)
    _open(log_a, grant, gold)
    with pytest.raises(CustodyError, match="LOG_STALE"):
        custodian.request_open(log_b, _pre(), requester="lead", now=NOW)
    with pytest.raises(CustodyError, match="ALREADY_OPENED"):
        custodian.request_open(AccessLog(log_a.path), _pre(), requester="lead", now=NOW)


def test_a_held_lock_refuses_every_touch_and_writes_nothing(tmp_path: Path) -> None:
    log, gold, grant = _granted(tmp_path)
    lock = log.path.with_name(log.path.name + ".lock")
    lock.write_text("", encoding="utf-8")  # another process, or a crash
    before = log.path.read_bytes()
    with pytest.raises(CustodyError, match="LOG_LOCKED"):
        _open(log, grant, gold)
    assert log.path.read_bytes() == before and lock.exists()
    lock.unlink()
    _open(log, grant, gold)
    assert not lock.exists()  # released after a successful touch


def test_the_lock_is_released_when_a_touch_is_refused_as_stale(tmp_path: Path) -> None:
    log_a, gold, grant = _granted(tmp_path)
    log_b = AccessLog(log_a.path)
    _open(log_a, grant, gold)
    with pytest.raises(CustodyError, match="LOG_STALE"):
        log_b.append("refused", NOW, code="X", requester="?")
    assert not log_a.path.with_name(log_a.path.name + ".lock").exists()


def test_the_open_line_is_fsynced_before_the_gold_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, gold, grant = _granted(tmp_path)
    order: list[str] = []
    real_fsync, real_read = os.fsync, Path.read_bytes
    monkeypatch.setattr(os, "fsync", lambda fd: order.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: order.append(f"read:{self.name}") or real_read(self)
    )
    _open(log, grant, gold)
    assert order.index("fsync") < order.index("read:synthetic.jsonl")


def test_the_scorer_must_be_the_pinned_one_before_anything_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, gold, grant = _granted(tmp_path)
    (tmp_path / "scorer.py").write_bytes(SCORER + b"# edited\n")
    reads: list[Path] = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or real(self))
    with pytest.raises(CustodyError, match="SCORER_HASH_MISMATCH"):
        _open(log, grant, gold)
    assert gold not in reads and not log.of("open")  # gold untouched, H2 still unopened
    assert log.of("refused")[-1]["code"] == "SCORER_HASH_MISMATCH"
    (tmp_path / "scorer.py").write_bytes(SCORER)
    assert _open(log, grant, gold) == b"synthetic gold\n"  # the right scorer still opens


def test_the_grant_records_the_scorer_pin_and_a_bad_pin_is_refused(tmp_path: Path) -> None:
    log, _, _ = _granted(tmp_path)
    assert log.of("grant")[0]["scorer_code_sha256"] == SCORER_SHA
    log2, _ = _sealed(tmp_path / "x") if (tmp_path / "x").mkdir() is None else (None, None)
    assert log2 is not None
    with pytest.raises(CustodyError, match="PRECONDITION_BAD:scorer_code_sha256"):
        custodian.request_open(
            log2, _pre() | {"scorer_code_sha256": "nope"}, requester="lead", now=NOW
        )


def test_timestamps_must_be_fixed_width_utc(tmp_path: Path) -> None:
    log, _ = _sealed(tmp_path)
    with pytest.raises(CustodyError, match="PRECONDITION_MISSING:prereg_frozen_at"):
        custodian.request_open(
            log,
            _pre() | {"prereg_frozen_at": "2026-12-08T17:00:00+09:00"},
            requester="lead",
            now=NOW,
        )
    pre = _pre()
    pre["arm_raw_manifests"]["a"]["created_at"] = "2026-12-08T18:00:00+09:00"
    with pytest.raises(CustodyError, match=r"PRECONDITION_BAD:arm_raw_manifests\.a"):
        custodian.request_open(log, pre, requester="lead", now=NOW)


def test_a_renamed_copy_of_the_real_h2_bytes_is_refused_in_a_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, gold, grant = _granted(tmp_path)
    digest = "sha256:" + hashlib.sha256(gold.read_bytes()).hexdigest()
    monkeypatch.setattr(custodian, "H2_GOLD_SEALED_SHA256", digest)  # "the real digest"
    with pytest.raises(CustodyError, match="DRYRUN_TOUCHES_H2"):
        _open(log, grant, gold, dry_run=True)


def test_h3_is_capped_and_priced_so_the_plan_price_fits_the_thirty_dollar_cap() -> None:
    yes = h2_plan.cost_table(MEASURED, with_h3=True)
    no = h2_plan.cost_table(MEASURED, with_h3=False)
    h3 = next(line for line in yes["lines"] if line["arm"].startswith("h3_"))
    assert h3["page_runs"] == h2_plan.H3_MAX_PAGE_RUNS == 360
    assert h3["usd_per_page_run"] == 0.024  # the plan price, above the 0.0145 token estimate
    assert h3["usd"] == pytest.approx(360 * 0.024)
    assert yes["expected_plus_contingency_usd"] <= yes["proposed_cap_usd"] == 30.0
    assert yes["fits_cap_with_contingency"] and no["fits_cap_with_contingency"]
    assert no["proposed_cap_usd"] == 20.0


def test_h3_on_all_page_runs_at_the_plan_price_is_a_declared_breach() -> None:
    full = h2_plan.cost_table(MEASURED, with_h3=True)["h3_all_page_runs_at_plan_price"]
    assert full["page_runs"] == 450
    assert full["expected_plus_contingency_usd"] > 30.0 and full["breaches_cap"] is True
    assert "explicit cost decision" in full["needs"]
    assert "h3_all_page_runs_at_plan_price" not in h2_plan.cost_table(MEASURED, with_h3=False)


def test_dry_run_h3_arm_books_only_its_capped_page_runs(tmp_path: Path) -> None:
    r = h2_dry_run.run_measured(MEASURED, tmp_path, with_h3=True, cap=30.0)
    table = h2_plan.cost_table(MEASURED, with_h3=True)
    assert r["ledger_usd"] == pytest.approx(table["expected_usd"], abs=1e-3)
    assert r["fits_cap_with_contingency"] is True


def test_the_prereg_is_hashed_byte_for_byte_on_every_platform() -> None:
    attrs = (PREREG.parents[2] / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "docs/audit/ARENA_PREREG_H1_H5_PROPOSED_20261207.json -text" in attrs


def test_scorer_digest_is_order_independent_and_pins_names_and_bytes(tmp_path: Path) -> None:
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_bytes(b"one\n")
    b.write_bytes(b"two\n")
    d = custodian.scorer_digest([a, b])
    assert d == custodian.scorer_digest([b, a])
    b.write_bytes(b"two!\n")
    assert custodian.scorer_digest([a, b]) != d


def test_fits_cap_is_computed_not_asserted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(h2_plan, "CAP_USD", {False: 10.0, True: 25.0})
    assert h2_plan.cost_table(MEASURED, with_h3=False)["fits_cap_with_contingency"] is False
    assert h2_plan.cost_table(MEASURED, with_h3=True)["fits_cap_with_contingency"] is False
