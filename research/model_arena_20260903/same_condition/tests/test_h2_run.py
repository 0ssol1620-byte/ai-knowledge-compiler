"""RTR-12 runner: 450 page-runs per arm, sharded pods, pod-level accounting (8 tests).

Every test is offline: the hosted arms' provider is a fake registered in ``runner.PROVIDERS`` and
the pod arms' adapter is replaced, so nothing here opens a socket, creates a pod or reads a secret.
The ledger, the farm table, the shard split, the collection files and the teardown judgement are
the real ones.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from same_condition import h2_pods, h2_run, runner
from same_condition.ledger import Ledger

T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
ARMS = ("mistral_ocr_4", "mineru", "mineru_vlm", "ovisocr3")


def _write(path: Path, doc: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(doc, sort_keys=True).encode())
    return path


def _setup(tmp: Path, *, docs: int = 450) -> dict[str, Any]:
    """A corpus, a manifest, a farm table and a config, all synthetic but shape-identical."""
    import hashlib

    corpus = tmp / "corpus"
    documents = []
    for i in range(docs):
        name = f"sec-{i:04d}.pdf" if i % 2 == 0 else f"sec-{i:04d}-scan_poor.pdf"
        data = f"page {i}".encode()
        _write(corpus / name, {})
        (corpus / name).write_bytes(data)
        documents.append(
            {
                "doc_id": name,
                "source_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                "stratum": "H" if name.endswith("-scan_poor.pdf") else "R",
            }
        )
    manifest = _write(tmp / "manifest.h2_450.json", {"documents": documents,
                                                     "manifest_sha256": "sha256:" + "a" * 64})
    farm = _write(tmp / "farm.json", {
        "format": "h2-pod-farm/v1", "all_in_hourly": 0.5987, "page_runs": docs,
        "arms": [
            {"arm": "mineru", "pods": 1, "pages_per_pod": docs, "lifetime_cap_h": 3.25},
            {"arm": "mineru_vlm", "pods": 3, "pages_per_pod": docs // 3, "lifetime_cap_h": 3.375},
            {"arm": "ovisocr3", "pods": 1, "pages_per_pod": docs, "lifetime_cap_h": 2.125},
        ]})  # fmt: skip
    farm_sha = "sha256:" + hashlib.sha256(farm.read_bytes()).hexdigest()
    envelope = _write(tmp / "envelope.json", {
        "envelope_id": h2_pods.RTR12_ENVELOPE_ID, "benchmark_id": h2_pods.RTR12_BENCHMARK_ID,
        "phases": ["H2"], "cap_usd": 20.0, "page_runs": docs, "pod_farm_sha256": farm_sha,
        "manifest_sha256": "sha256:" + "a" * 64, "expires_at": "2027-01-31T00:00:00Z"})  # fmt: skip
    config = _write(tmp / "h2_config.json", {
        "envelope_id": h2_pods.RTR12_ENVELOPE_ID, "cap_usd": 20.0, "disk_hourly_usd": 0.0087,
        "envelope": str(envelope), "ledger": str(tmp / "ledger.jsonl"),
        "pods": str(tmp / "pods.jsonl"), "run_dir": str(tmp / "run"), "farm": str(farm),
        "farm_sha256": farm_sha, "manifest": str(manifest), "corpus": str(corpus),
        "arms": list(ARMS), "run_id": "test-run"})  # fmt: skip
    run = h2_run.load_run(config)
    farm_table = h2_pods.load_farm_table(farm, farm_sha)
    return {"run": run, "config": config, "farm": farm_table, "docs": docs}


def _register_pods(s: dict[str, Any]) -> None:
    """Register one pod per shard, as the lead does after creating it."""
    cfg = s["run"].pods_cfg
    for shard in h2_pods.farm_shards(s["farm"]):
        h2_pods.pod_add_shard(cfg, s["farm"], shard, f"pod{shard[-2:]}xx{len(shard)}", 0.5987, T0)


class _Fake:
    """A provider that stores a row per page and never touches the network."""

    def __init__(self, plan: dict[str, Any]) -> None:
        from same_condition.outputs import OutputStore

        self.plan = plan
        self.store = OutputStore(plan.get("outputs_dir"), plan["candidate"]["registry_id"])

    def run(self, page_id: str) -> runner.PageResult:
        self.store.put(page_id, {"text": "Revenue 1", "benchmark_case_id": page_id})
        return runner.PageResult(0.0)


def test_the_pages_are_the_manifest_and_the_shards_are_the_farm(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    pages, probs = h2_run.load_pages(s["run"])
    assert probs == [] and len(pages) == s["docs"]
    assert {p["stratum"] for p in pages} == {"R", "H"}
    shards = h2_run.shard_pages(s["farm"], pages)
    assert sorted(shards) == ["mineru-p0", "mineru_vlm-p0", "mineru_vlm-p1", "mineru_vlm-p2",
                             "ovisocr3-p0"]
    assert sum(len(v) for k, v in shards.items() if k.startswith("mineru_vlm")) == s["docs"]
    (tmp_path / "corpus" / "sec-0000.pdf").write_bytes(b"tampered")
    _, probs = h2_run.load_pages(s["run"])
    assert any("bytes differ" in p for p in probs)


def test_a_missing_pod_registration_stops_the_run_before_any_call(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    assert any("no pod registered" in p for p in h2_run.preflight(s["run"], s["farm"], T0))
    _register_pods(s)
    probs = h2_run.preflight(s["run"], s["farm"], T0)
    assert probs == [], probs


def test_a_pod_older_than_the_start_limit_is_refused(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    late = T0 + timedelta(minutes=55)
    assert all("start limit" in p for p in h2_run.preflight(s["run"], s["farm"], late))


def test_an_existing_output_row_refuses_a_second_run(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    out = s["run"].outputs / "mistral_ocr_4"
    out.mkdir(parents=True)
    (out / "mistral_ocr_4.sec-0000.pdf.json").write_text("{}", "utf-8")
    assert any("already holds rows" in p for p in h2_run.preflight(s["run"], s["farm"], T0))


def test_a_stop_marker_refuses_a_new_run(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    (s["run"].run_dir / h2_run.STOP_FILE).parent.mkdir(parents=True, exist_ok=True)
    (s["run"].run_dir / h2_run.STOP_FILE).write_text("", "utf-8")
    assert any(h2_run.STOP_FILE in p for p in h2_run.preflight(s["run"], s["farm"], T0))


def test_a_shard_run_writes_its_collection_and_no_per_page_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    monkeypatch.setattr(h2_run.adapters, "FACTORIES", {a: _Fake for a in ARMS})
    pages, _ = h2_run.load_pages(s["run"])
    shards = h2_run.shard_pages(s["farm"], pages)
    rec = h2_run.run_shard(s["run"], "mineru-p0", s["farm"], shards["mineru-p0"])
    assert rec["status"] == "COMPLETED" and rec["pages"] == s["docs"]
    assert (s["run"].run_dir / "collection.mineru-p0.json").is_file()
    stored = sorted((s["run"].outputs / "mineru").glob("mineru.*.json"))
    assert len(stored) == s["docs"]
    ledger = Ledger(s["run"].pods_cfg.ledger, h2_pods.RTR12_ENVELOPE_ID, 20.0)
    assert {e["event"] for e in ledger.events} <= {"reserve", "alert"}  # no per-page booking
    assert all(e["ref"].startswith("pod:") for e in ledger.events if e["event"] == "reserve")
    due = h2_pods.teardown_due(s["run"].run_dir, s["farm"],
                               h2_pods.read_pods(s["run"].pods_cfg.pods), T0, "test-run")  # fmt: skip
    assert due[rec["pod_id"]] == "SHARD_COLLECTION_PRESENT"


def test_a_shard_stops_inside_the_projection_margin(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    monkeypatch.setattr(h2_run.adapters, "FACTORIES", {a: _Fake for a in ARMS})
    pages, _ = h2_run.load_pages(s["run"])
    shards = h2_run.shard_pages(s["farm"], pages)
    # pretend the pod is 3.3 h old: C3's cap is 3.375 h, inside the 0.15 h margin
    later = T0 + timedelta(hours=3.3)
    monkeypatch.setattr(h2_run, "_now", lambda: later)
    rec = h2_run.run_shard(s["run"], "mineru_vlm-p0", s["farm"], shards["mineru_vlm-p0"])
    assert rec["status"] == "STOPPED_PROJECTED_OVER_CAP" and rec["pages"] == 0


def test_the_arms_copy_is_what_custody_joins(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    s = _setup(tmp_path)
    _register_pods(s)
    monkeypatch.setattr(h2_run.adapters, "FACTORIES", {a: _Fake for a in ARMS})
    pages, _ = h2_run.load_pages(s["run"])
    shard = h2_run.shard_pages(s["farm"], pages)["ovisocr3-p0"]
    h2_run.run_shard(s["run"], "ovisocr3-p0", s["farm"], shard)
    made = h2_run.arms_copy(s["run"])
    assert made["ovisocr3"]["pages"] == s["docs"]
    dest = s["run"].run_dir / "arms" / "ovisocr3"
    assert (dest / "sec-0000.pdf.json").is_file()  # document id, not <arm>.<doc>
    manifest = json.loads((dest / "manifest.json").read_text("utf-8"))
    assert manifest["arm"] == "ovisocr3" and manifest["created_at"].endswith("Z")


def test_the_whole_run_writes_a_summary_with_this_runs_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted arms go through runner.execute (real ledger, fake provider); pods through the adapter."""
    s = _setup(tmp_path)
    _register_pods(s)
    monkeypatch.setattr(h2_run.adapters, "FACTORIES", {a: _Fake for a in ARMS})

    class _FakeHosted:
        def run(self, page_id: str) -> runner.PageResult:
            return runner.PageResult(0.0)

    monkeypatch.setattr(runner, "PROVIDERS", {a: (lambda plan: _FakeHosted()) for a in ARMS})
    code = h2_run.execute(s["run"], s["farm"], {})
    assert code == h2_run.EXIT_OK
    summary = json.loads((s["run"].run_dir / h2_run.SUMMARY_FILE).read_text("utf-8"))
    assert summary["run_id"] == "test-run"
    assert summary["page_runs_per_arm"] == s["docs"]
    assert set(summary["arms"]) == set(h2_pods.farm_shards(s["farm"])) | {"mistral_ocr_4"}
    assert all(v == "COMPLETED" for v in summary["arms"].values())
    assert summary["committed_usd"] == pytest.approx(9.279849)
    assert summary["open_reservations"] and all(
        r.startswith("pod:") for r in summary["open_reservations"]
    )
    assert summary["custody_arms"]["mineru_vlm"]["pages"] == s["docs"]
    due = h2_pods.teardown_due(s["run"].run_dir, s["farm"],
                               h2_pods.read_pods(s["run"].pods_cfg.pods), T0, "test-run")  # fmt: skip
    assert set(due.values()) == {"RUN_SUMMARY_PRESENT"}
