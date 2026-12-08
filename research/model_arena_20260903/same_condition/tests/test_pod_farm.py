"""RTR-12 pod ledger: farm table, shard pods, all-in price, caps and teardown (13 tests).

Synthetic configs only: no pod, no network, no secret, no bill. The expected reservation values
(1.945775 / 2.020612 / 1.272238, sum 9.279849) are the ones in H2_PLAN.json.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from same_condition import h2_pods
from same_condition.h2_pods import H2Config, PodFarm, pod_add_shard, pod_reserve_usd
from same_condition.ledger import BudgetExceeded, Ledger
from same_condition.runner import Refused

T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
FARM: dict[str, Any] = {
    "format": "h2-pod-farm/v1",
    "all_in_hourly": 0.5987,
    "page_runs": 450,
    "arms": [
        {"arm": "mineru", "pods": 1, "pages_per_pod": 450, "lifetime_cap_h": 3.25},
        {"arm": "mineru_vlm", "pods": 3, "pages_per_pod": 150, "lifetime_cap_h": 3.375},
        {"arm": "ovisocr3", "pods": 1, "pages_per_pod": 450, "lifetime_cap_h": 2.125},
    ],
}
PODS = {
    "mineru-p0": "podmin0001",
    "mineru_vlm-p0": "podvlm0001",
    "mineru_vlm-p1": "podvlm0002",
    "mineru_vlm-p2": "podvlm0003",
    "ovisocr3-p0": "podovi0001",
}


def _farm(tmp: Path, doc: dict[str, Any] | None = None) -> tuple[Path, str]:
    path = tmp / "h2_pod_farm.json"
    path.write_bytes(json.dumps(FARM if doc is None else doc, sort_keys=True).encode())
    return path, "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _cfg(tmp: Path, *, doc: dict[str, Any] | None = None, cap: float = 20.0) -> H2Config:
    path, sha = _farm(tmp, doc)
    return H2Config(
        envelope=tmp / "envelope.json",
        ledger=tmp / "ledger.jsonl",
        pods=tmp / "pods.jsonl",
        run_dir=tmp / "run",
        farm=path,
        farm_sha256=sha,
        disk_hourly_usd=0.0087,
        cap_usd=cap,
    )


def _load(tmp: Path, **kw: Any) -> tuple[H2Config, dict[str, PodFarm]]:
    cfg = _cfg(tmp, **kw)
    return cfg, h2_pods.load_farm_table(cfg.farm, cfg.farm_sha256)


def _add(
    cfg: H2Config, farm: dict[str, PodFarm], shard: str, pod: str, hour: float = 0.0
) -> dict[str, Any]:
    return pod_add_shard(cfg, farm, shard, pod, 0.5987, T0 + timedelta(hours=hour))


def _all_five(cfg: H2Config, farm: dict[str, PodFarm]) -> None:
    for shard, pod in PODS.items():
        _add(cfg, farm, shard, pod)


# 1 ---------------------------------------------------------------------------------------------


def test_the_farm_table_is_the_plan_and_covers_450_page_runs(tmp_path: Path) -> None:
    _, farm = _load(tmp_path)
    assert {a: f.pods for a, f in farm.items()} == {"mineru": 1, "mineru_vlm": 3, "ovisocr3": 1}
    assert {a: f.lifetime_cap_h for a, f in farm.items()} == {
        "mineru": 3.25,
        "mineru_vlm": 3.375,
        "ovisocr3": 2.125,
    }
    for f in farm.values():
        assert f.pods * f.pages_per_pod == h2_pods.PAGE_RUNS
    assert h2_pods.farm_shards(farm) == [
        "mineru-p0",
        "mineru_vlm-p0",
        "mineru_vlm-p1",
        "mineru_vlm-p2",
        "ovisocr3-p0",
    ]
    assert h2_pods.parse_shard_id("mineru_vlm-p2") == ("mineru_vlm", 2)
    with pytest.raises(Refused):
        h2_pods.parse_shard_id("mineru_p2")


# 2 ---------------------------------------------------------------------------------------------


def test_a_changed_missing_or_unreadable_farm_table_is_refused(tmp_path: Path) -> None:
    changes = [
        {"format": "h2-pod-farm/v2"},
        {"all_in_hourly": 0.59},
        {"page_runs": 120},
        {"arms": FARM["arms"][:2]},  # a pod arm missing
        {"arms": [FARM["arms"][0], {
            "arm": "gemini_4_hydrogen", "pods": 1, "pages_per_pod": 450, "lifetime_cap_h": 2.0
        }]},  # fmt: skip
        {"arms": [FARM["arms"][0], {
            "arm": "mineru_vlm", "pods": 3, "pages_per_pod": 450, "lifetime_cap_h": 3.375
        }]},  # pods x pages != 450
        {"arms": [FARM["arms"][0], {
            "arm": "mineru_vlm", "pods": 3, "pages_per_pod": 150, "lifetime_cap_h": 4.5
        }]},  # above the 4 h absolute cap
        {"arms": [FARM["arms"][0], {
            "arm": "mineru_vlm", "pods": 3, "pages_per_pod": 150, "lifetime_cap_h": 0
        }]},
    ]
    pinned = "sha256:" + hashlib.sha256(json.dumps(FARM, sort_keys=True).encode()).hexdigest()
    for change in changes:
        path, _ = _farm(tmp_path, {**FARM, **change})
        with pytest.raises(Refused):
            h2_pods.load_farm_table(path, pinned)  # the pin does not name this file
        with pytest.raises(Refused):
            h2_pods.load_farm_table(
                path, "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            )
    with pytest.raises(Refused):
        h2_pods.load_farm_table(tmp_path / "absent.json", "sha256:" + "0" * 64)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(Refused):
        h2_pods.load_farm_table(bad, "sha256:" + hashlib.sha256(bad.read_bytes()).hexdigest())


# 3 ---------------------------------------------------------------------------------------------


def test_reservations_are_the_plan_values_and_a_tie_goes_half_to_even() -> None:
    assert pod_reserve_usd(0.5987, 3.25) == 1.945775
    assert pod_reserve_usd(0.5987, 3.375) == 2.020612  # 2.0206125 exactly: the plan's value
    assert pod_reserve_usd(0.5987, 2.125) == 1.272238  # 1.2722375 exactly
    total = (
        pod_reserve_usd(0.5987, 3.25)
        + 3 * pod_reserve_usd(0.5987, 3.375)
        + pod_reserve_usd(0.5987, 2.125)
    )
    assert round(total, 6) == 9.279849  # H2_PLAN.json pod_reservations_usd
    assert h2_pods.ABSOLUTE_CAP_H == 4.0
    for bad in (4.5, 0.0, -1.0):
        with pytest.raises(Refused):
            pod_reserve_usd(0.5987, bad)
    with pytest.raises(Refused):
        pod_reserve_usd(0.0, 3.375)


# 4 ---------------------------------------------------------------------------------------------


def _envelope(cfg: H2Config, **over: Any) -> None:
    env = {
        "envelope_id": h2_pods.RTR12_ENVELOPE_ID,
        "benchmark_id": h2_pods.RTR12_BENCHMARK_ID,
        "phases": ["H2"],
        "cap_usd": 20.0,
        "page_runs": 450,
        "pod_farm_sha256": cfg.farm_sha256,
        "manifest_sha256": "sha256:" + "7" * 64,
        "expires_at": "2027-01-31T00:00:00Z",
        **over,
    }
    cfg.envelope.write_text(json.dumps(env), encoding="utf-8")


def test_the_only_price_and_envelope_are_the_pinned_ones(tmp_path: Path) -> None:
    assert h2_pods.all_in_hourly(0.0087) == 0.5987
    for other in (0.0104, 0.0, 0.00862):  # the billing page's other figures
        with pytest.raises(Refused):
            h2_pods.all_in_hourly(other)
    cfg, farm = _load(tmp_path)
    for price in (0.59, 0.6004):
        with pytest.raises(Refused, match="pinned all-in price"):
            pod_add_shard(cfg, farm, "mineru-p0", "pod000001", price, T0)
    doc = {
        "envelope_id": h2_pods.RTR12_ENVELOPE_ID,
        "envelope": str(cfg.envelope),
        "ledger": str(cfg.ledger),
        "pods": str(cfg.pods),
        "run_dir": str(cfg.run_dir),
        "farm": str(cfg.farm),
        "farm_sha256": cfg.farm_sha256,
        "disk_hourly_usd": 0.0104,
    }
    path = tmp_path / "h2_config.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(Refused):
        h2_pods.all_in_hourly(h2_pods.load_config(path).disk_hourly_usd)
    other = tmp_path / "other_config.json"
    other.write_text(json.dumps({**doc, "cap_usd": 30.0, "disk_hourly_usd": 0.0087}), "utf-8")
    with pytest.raises(Refused, match="cap_usd"):
        h2_pods.load_config(other)  # the cap is the confirmed 20 USD, not a parameter
    assert any("unreadable" in p for p in h2_pods.envelope_problems(cfg, T0))  # no envelope yet
    _envelope(cfg)
    assert h2_pods.envelope_problems(cfg, T0) == []
    for bad in (
        {"envelope_id": "ARENA-SC1-P2-RTR10"},
        {"cap_usd": 30.0},
        {"phases": ["P2"]},
        {"page_runs": 120},
        {"pod_farm_sha256": "sha256:" + "8" * 64},
        {"manifest_sha256": None},
        {"expires_at": "2026-12-08T08:00:00Z"},
    ):
        _envelope(cfg, **bad)
        assert h2_pods.envelope_problems(cfg, T0), bad


# 5 ---------------------------------------------------------------------------------------------


def test_every_farm_slot_can_be_registered_and_nothing_outside_it(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    for i in range(3):
        row = _add(cfg, farm, f"mineru_vlm-p{i}", PODS[f"mineru_vlm-p{i}"])
        assert row["shard"] == f"mineru_vlm-p{i}"
        assert row["pages"] == 150 and row["lifetime_cap_h"] == 3.375
        assert row["reserved_usd"] == 2.020612
        assert row["farm_table_sha256"] == cfg.farm_sha256
    assert _add(cfg, farm, "mineru-p0", PODS["mineru-p0"])["pages"] == 450
    assert _add(cfg, farm, "ovisocr3-p0", PODS["ovisocr3-p0"])["lifetime_cap_h"] == 2.125
    with pytest.raises(Refused, match="outside"):
        _add(cfg, farm, "mineru_vlm-p3", "podvlm0009")
    with pytest.raises(Refused, match="outside"):
        _add(cfg, farm, "mineru-p1", "podmin0009")
    with pytest.raises(Refused):
        _add(cfg, farm, "gemini_4-hydrogen-p0", "podbad0001")
    with pytest.raises(Refused, match="plain RunPod id"):
        _add(cfg, farm, "ovisocr3-p0", "not a pod id")


# 6 ---------------------------------------------------------------------------------------------


def test_a_second_pod_for_one_shard_or_one_pod_id_is_refused(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    _add(cfg, farm, "mineru_vlm-p1", PODS["mineru_vlm-p1"])
    with pytest.raises(Refused, match="already has a ledger row"):
        _add(cfg, farm, "mineru_vlm-p1", "podvlm0008")
    with pytest.raises(Refused, match="already has a ledger row"):
        _add(cfg, farm, "mineru_vlm-p0", PODS["mineru_vlm-p1"])


# 7 ---------------------------------------------------------------------------------------------


def test_an_rtr10_ledger_is_refused_and_needs_a_new_run_directory(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    legacy = {
        "kind": "pod",
        "pod_id": "podlegacy1",
        "arm": "mineru",
        "hourly_usd": 0.59,
        "lifetime_cap_h": 2.0,
        "created_at": "2026-12-06T09:00:00Z",
        "endpoint": "https://x",
        "reserved_usd": 1.18,
    }
    cfg.pods.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    with pytest.raises(Refused, match="legacy"):
        _add(cfg, farm, "mineru_vlm-p0", "podnew0001")
    assert any("legacy" in p for p in h2_pods.pod_preflight(cfg, farm, T0))


# 8 ---------------------------------------------------------------------------------------------


def test_five_pods_reserve_the_plan_total_and_book_nothing_per_page(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    _envelope(cfg)
    _all_five(cfg, farm)
    ledger = Ledger(cfg.ledger, h2_pods.RTR12_ENVELOPE_ID, cfg.cap_usd)
    assert ledger.committed() == pytest.approx(9.279849)
    assert sorted(ledger.open_refs()) == sorted(f"pod:{p}" for p in PODS.values())
    assert h2_pods.pod_preflight(cfg, farm, T0) == []
    h2_pods.pod_settle_shard(cfg, PODS["mineru_vlm-p0"], 2.0, T0 + timedelta(hours=3))
    ledger = Ledger(cfg.ledger, h2_pods.RTR12_ENVELOPE_ID, cfg.cap_usd)
    assert ledger.committed() == pytest.approx(9.279849 - 2.020612 + 2.0)
    assert "mineru_vlm-p0" not in h2_pods.live_shard_pods(h2_pods.read_pods(cfg.pods))
    with pytest.raises(Refused, match="no unsettled shard pod"):
        h2_pods.pod_settle_shard(cfg, PODS["mineru_vlm-p0"], 1.0, T0 + timedelta(hours=4))


# 9 ---------------------------------------------------------------------------------------------


def test_a_booking_past_the_cap_is_refused(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path, cap=9.0)
    for shard in ("mineru-p0", "mineru_vlm-p0", "mineru_vlm-p1", "ovisocr3-p0"):
        _add(cfg, farm, shard, PODS[shard])  # 7.23 USD together
    with pytest.raises(BudgetExceeded):  # the last C3 pod would take it past 9 USD
        _add(cfg, farm, "mineru_vlm-p2", PODS["mineru_vlm-p2"])


# 10 --------------------------------------------------------------------------------------------


def test_each_shard_runs_to_its_own_cap_and_teardown_fires_on_the_farm_cap(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    for shard in ("mineru-p0", "mineru_vlm-p0", "ovisocr3-p0"):
        _add(cfg, farm, shard, PODS[shard])
    rows = h2_pods.read_pods(cfg.pods)
    run = tmp_path / "run"
    run.mkdir()
    # 2.0 h is RTR-10's whole cap; inside H2 it ends nothing
    assert h2_pods.teardown_due(run, farm, rows, T0 + timedelta(hours=2.0), "run-1") == {}
    # each shard stops on its OWN cap: C7 at 2.125 h, C0 at 3.25 h, C3 at 3.375 h
    assert h2_pods.teardown_due(run, farm, rows, T0 + timedelta(hours=2.2), "run-1") == {
        PODS["ovisocr3-p0"]: "LIFETIME_CAP_PASSED_OVERDUE"
    }
    assert h2_pods.teardown_due(run, farm, rows, T0 + timedelta(hours=3.3), "run-1") == {
        PODS["mineru-p0"]: "LIFETIME_CAP_PASSED_OVERDUE",
        PODS["ovisocr3-p0"]: "LIFETIME_CAP_PASSED_OVERDUE",
    }
    assert len(h2_pods.teardown_due(run, farm, rows, T0 + timedelta(hours=3.4), "run-1")) == 3


# 11 --------------------------------------------------------------------------------------------


def test_a_pod_must_start_within_the_0_9_hour_limit(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    _envelope(cfg)
    _all_five(cfg, farm)
    assert h2_pods.pod_preflight(cfg, farm, T0 + timedelta(hours=0.9)) == []
    late = h2_pods.pod_preflight(cfg, farm, T0 + timedelta(minutes=55))
    assert len(late) == 5 and all("start limit" in p for p in late)
    with pytest.raises(Refused):
        h2_pods.cap_for_shard(farm, "mineru_vlm-p3")  # no slot, no default cap


# 12 --------------------------------------------------------------------------------------------


def test_teardown_listens_to_this_runs_summary_and_to_each_shards_collection(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    for shard in ("mineru-p0", "ovisocr3-p0"):
        _add(cfg, farm, shard, PODS[shard])
    rows = h2_pods.read_pods(cfg.pods)
    run = tmp_path / "run"
    run.mkdir()
    summary = run / h2_pods.SUMMARY_FILE
    summary.write_text(json.dumps({"run_id": "an-older-run"}), "utf-8")
    assert h2_pods.teardown_due(run, farm, rows, T0, "this-run") == {}  # stale: deletes nothing
    summary.write_text("not json", "utf-8")
    assert h2_pods.teardown_due(run, farm, rows, T0, "this-run") == {}
    summary.write_text(json.dumps({"run_id": "this-run"}), "utf-8")
    assert set(h2_pods.teardown_due(run, farm, rows, T0, "this-run").values()) == {
        "RUN_SUMMARY_PRESENT"
    }
    summary.unlink()
    (run / "collection.mineru-p0.json").write_text("{}", "utf-8")
    assert h2_pods.teardown_due(run, farm, rows, T0, "this-run") == {
        PODS["mineru-p0"]: "SHARD_COLLECTION_PRESENT"
    }
    for marker in h2_pods.STOP_MARKERS:
        (run / marker).write_text("", "utf-8")
        assert len(h2_pods.teardown_due(run, farm, rows, T0, "this-run")) == 2
        (run / marker).unlink()


# 13 --------------------------------------------------------------------------------------------


def test_preflight_refuses_a_tampered_or_foreign_row(tmp_path: Path) -> None:
    cfg, farm = _load(tmp_path)
    _add(cfg, farm, "mineru_vlm-p0", PODS["mineru_vlm-p0"])
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)

    def rewrite(**fields: Any) -> None:
        row = json.loads(cfg.pods.read_text("utf-8").splitlines()[0])
        cfg.pods.write_text(json.dumps({**row, **fields}) + "\n", "utf-8")

    rewrite(lifetime_cap_h=4.0)
    assert any("lifetime cap differs" in p for p in h2_pods.pod_preflight(cfg, farm, T0))
    rewrite(lifetime_cap_h=4.0, farm_table_sha256="sha256:" + "9" * 64)
    assert any("different farm table" in p for p in h2_pods.pod_preflight(cfg, farm, T0))
    rewrite(endpoint="https://evil.example/parse")
    assert any("endpoint" in p for p in h2_pods.pod_preflight(cfg, farm, T0))
    rewrite(lifetime_cap_h=4.0)
    due = h2_pods.teardown_due(run, farm, h2_pods.read_pods(cfg.pods), T0, "run-1")
    assert due == {PODS["mineru_vlm-p0"]: "POD_ROW_CAP_TAMPERED"}
