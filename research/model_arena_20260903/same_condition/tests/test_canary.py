"""RTR-10 canary orchestrator: refusal paths first, then one offline end-to-end run.

No network, no key, no pod: the fake wire and fake CLI of ``dry_run`` answer every call.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter
from same_condition import canary, dry_run, runner
from same_condition.canary import Config
from same_condition.ledger import BudgetExceeded, Ledger

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
ENV_OK = {
    "MISTRAL_API_KEY": "x",
    "GEMINI_API_KEY": "x",
    "AKC_BENCHMARK_PROVIDER_TOKEN": "x",
}  # present-by-name only; these fakes are never sent anywhere
HOURLY = 0.59


def _pdf(tag: int) -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200 + tag, height=300)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _sha(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """A 2-source, 4-page-run mini corpus with the pins patched to match it."""
    prof = tmp_path / "prof"
    (prof / "corpus").mkdir(parents=True)
    recs, docs = [], []
    for i in range(2):
        src, name = _pdf(i), f"sec-0000{i}-22-000001.pdf"
        (prof / "corpus" / name).write_bytes(src)
        base = {"doc_id": name, "source_sha256": _sha(src), "byte_size": len(src)}
        recs.append(base)
        docs.append(base)
        deg, dname = _pdf(10 + i), f"sec-0000{i}-22-000001-scan_poor.pdf"
        (prof / "corpus" / dname).write_bytes(deg)
        recs.append(
            {
                "doc_id": dname,
                "source_sha256": _sha(deg),
                "byte_size": len(deg),
                "derived_from": base["source_sha256"],
                "degradation": {"level": "scan_poor"},
            }
        )
    (prof / "records.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), "utf-8")
    man = tmp_path / "manifest.json"
    man.write_text(json.dumps({"manifest_sha256": "sha256:" + "c" * 64, "documents": docs}))
    monkeypatch.setattr(
        canary, "MANIFEST_FILE_SHA256", hashlib.sha256(man.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(canary, "MANIFEST_DIGEST", "sha256:" + "c" * 64)
    monkeypatch.setattr(canary, "N_SOURCE", 2)
    monkeypatch.setattr(canary, "FIRST_N", 2)
    monkeypatch.setattr(canary, "CHUNK", 1)
    env = tmp_path / "envelope.json"
    env.write_text(
        json.dumps(
            {
                "envelope_id": canary.ENVELOPE_ID,
                "benchmark_id": canary.BENCHMARK_ID,
                "cap_usd": 20,
                "expires_at": "2099-01-01T00:00:00Z",
                "phases": ["P2"],
            }
        )
    )
    return Config(
        path=tmp_path / "c.json",
        envelope=env,
        ledger=tmp_path / "run" / "ledger.jsonl",
        pods=tmp_path / "run" / "pods.jsonl",
        profile_dir=prof,
        manifest=man,
        run_dir=tmp_path / "run",
        arms=canary.ARM_ORDER,
    )


def _with_pods(cfg: Config, now: datetime = NOW) -> None:
    for arm, pid in (
        ("mineru", "aaaaaa111"),
        ("mineru_vlm", "bbbbbb222"),
        ("ovisocr3", "cccccc333"),
    ):
        canary.pod_add(cfg, arm, pid, HOURLY, now)
    canary.pod_inventory(cfg, ["aaaaaa111", "bbbbbb222", "cccccc333"], now)


def _probs(cfg: Config, environ: dict[str, str] = ENV_OK, now: datetime = NOW) -> list[str]:
    return canary.preflight(cfg, environ, now)[0]


def test_ready_state_has_no_blockers(cfg: Config) -> None:
    _with_pods(cfg)
    probs = _probs(cfg)
    assert [p for p in probs if "claude CLI" not in p] == []  # the CLI may be absent on CI


def test_upper_bound_matches_the_published_table(cfg: Config) -> None:
    total, per = canary.upper_bound_micro(cfg, set())
    assert total == sum(
        round((v["pages_upper_usd"] + v["pod_lifetime_reserve_usd"]) * 1e6) for v in per.values()
    )
    assert total <= canary.CAP_MICRO


def test_config_cap_must_be_twenty(tmp_path: Path, cfg: Config) -> None:
    body = {
        k: str(getattr(cfg, k))
        for k in ("envelope", "ledger", "pods", "profile_dir", "manifest", "run_dir")
    }
    body.update(canary_id="RTR-10", envelope_id=canary.ENVELOPE_ID, arms=["mistral_ocr_4"])
    path = tmp_path / "bad.json"
    for cap in (25, 20.5, "20", None, float("nan")):
        path.write_text(json.dumps({**body, "cap_usd": cap}))
        with pytest.raises((runner.Refused, BudgetExceeded)):
            canary.load_config(path)
    path.write_text(json.dumps({**body, "cap_usd": 20}))
    assert canary.load_config(path).arms == ("mistral_ocr_4",)


def test_envelope_cap_not_twenty_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    doc = json.loads(cfg.envelope.read_text())
    cfg.envelope.write_text(json.dumps({**doc, "cap_usd": 50}))
    assert any("envelope cap_usd is not 20" in p for p in _probs(cfg))


def test_expired_envelope_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    doc = json.loads(cfg.envelope.read_text())
    cfg.envelope.write_text(json.dumps({**doc, "expires_at": "2026-01-01T00:00:00Z"}))
    assert any("expired" in p for p in _probs(cfg))


def test_manifest_hash_mismatch_is_refused(cfg: Config) -> None:
    cfg.manifest.write_text(cfg.manifest.read_text() + " ")
    probs = _probs(cfg)
    assert any("manifest file sha256 differs" in p for p in probs)


def test_manifest_digest_inside_the_file_is_checked(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canary, "MANIFEST_DIGEST", "sha256:" + "d" * 64)
    assert any("content digest" in p for p in _probs(cfg))


def test_a_page_missing_from_the_profile_is_refused(cfg: Config) -> None:
    lines = (cfg.profile_dir / "records.jsonl").read_text().splitlines()
    (cfg.profile_dir / "records.jsonl").write_text("\n".join(lines[:-1]) + "\n")
    assert _probs(cfg)


def test_a_changed_page_byte_is_refused(cfg: Config) -> None:
    first = next((cfg.profile_dir / "corpus").iterdir())
    first.write_bytes(first.read_bytes() + b"\n")
    assert any("bytes differ" in p for p in _probs(cfg))


@pytest.mark.parametrize(
    "missing", ["MISTRAL_API_KEY", "GEMINI_API_KEY", "AKC_BENCHMARK_PROVIDER_TOKEN"]
)
def test_missing_env_name_is_refused_by_name(cfg: Config, missing: str) -> None:
    _with_pods(cfg)
    env = {k: v for k, v in ENV_OK.items() if k != missing}
    assert any(missing in p for p in _probs(cfg, env))
    assert not any("=" in p for p in _probs(cfg, env))  # a name, never a value


def test_anthropic_key_in_the_shell_refuses_the_subscription_arm(cfg: Config) -> None:
    _with_pods(cfg)
    assert any("ANTHROPIC_API_KEY" in p for p in _probs(cfg, {**ENV_OK, "ANTHROPIC_API_KEY": "x"}))


def test_pods_must_be_registered(cfg: Config) -> None:
    probs = _probs(cfg)
    assert sum("no pod registered" in p for p in probs) == 3


def test_inventory_with_a_pod_that_has_no_ledger_row_is_refused(cfg: Config) -> None:
    canary.pod_add(cfg, "mineru", "aaaaaa111", HOURLY, NOW)
    with pytest.raises(runner.Refused, match="without a ledger row"):
        canary.pod_inventory(cfg, ["aaaaaa111", "zzzzzz999"], NOW)


def test_stale_inventory_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    later = NOW + canary.INVENTORY_MAX_AGE + timedelta(seconds=1)
    assert any("inventory" in p for p in _probs(cfg, now=later))


def test_pod_too_old_to_finish_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    later = NOW + timedelta(hours=canary.POD_START_MAX_AGE_H, minutes=1)
    probs = _probs(cfg, now=later)
    assert any("too old" in p for p in probs)


def test_pod_add_refuses_a_changed_price_and_a_duplicate(cfg: Config) -> None:
    with pytest.raises(runner.Refused, match="price"):
        canary.pod_add(cfg, "mineru", "aaaaaa111", 0.89, NOW)
    canary.pod_add(cfg, "mineru", "aaaaaa111", HOURLY, NOW)
    with pytest.raises(runner.Refused, match="already"):
        canary.pod_add(cfg, "mineru", "dddddd444", HOURLY, NOW)
    with pytest.raises(runner.Refused, match="not a pod arm"):
        canary.pod_add(cfg, "mistral_ocr_4", "eeeeee555", HOURLY, NOW)


def test_pod_reservation_is_counted_at_its_lifetime_cap_and_settles(cfg: Config) -> None:
    canary.pod_add(cfg, "mineru", "aaaaaa111", HOURLY, NOW)
    ledger = Ledger(cfg.ledger, canary.ENVELOPE_ID, 20)
    assert ledger.committed_micro() == 1_180_000
    with pytest.raises(BudgetExceeded):  # billing above the reservation: recorded, run stops
        canary.pod_settle(cfg, "aaaaaa111", 1.5, NOW)
    assert Ledger(cfg.ledger, canary.ENVELOPE_ID, 20).committed_micro() == 1_500_000
    with pytest.raises(runner.Refused):  # the settle that raised did not close the pod row
        canary.pod_settle(cfg, "unknown1", 0.1, NOW)


def test_the_ledger_refuses_a_pod_that_does_not_fit_under_the_cap(cfg: Config) -> None:
    ledger = Ledger(cfg.ledger, canary.ENVELOPE_ID, 20)
    ledger.reserve("filler", 19.5)
    with pytest.raises(BudgetExceeded):
        canary.pod_add(cfg, "mineru", "aaaaaa111", HOURLY, NOW)
    assert not cfg.pods.exists()  # no pod row without its reservation


def test_committed_plus_worst_case_over_the_cap_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    Ledger(cfg.ledger, canary.ENVELOPE_ID, 20).reserve("filler", 16.3)
    assert any("exceeds the USD 20 cap" in p for p in _probs(cfg))


def test_plan_and_run_without_execute_write_no_journal(
    cfg: Config, capsys: Any, tmp_path: Path
) -> None:
    body = {
        k: str(getattr(cfg, k))
        for k in ("envelope", "ledger", "pods", "profile_dir", "manifest", "run_dir")
    }
    body.update(canary_id="RTR-10", envelope_id=canary.ENVELOPE_ID, cap_usd=20, arms=list(cfg.arms))
    path = tmp_path / "c.json"
    path.write_text(json.dumps(body))
    for cmd in (["plan"], ["run"]):
        assert canary.main([*cmd, "--config", str(path)]) == canary.EXIT_OK
        assert json.loads(capsys.readouterr().out)["mode"] == "DRY_RUN"
    assert not cfg.ledger.exists()


def test_execute_refuses_while_any_blocker_exists(cfg: Config) -> None:
    assert canary.execute(cfg, ENV_OK) == canary.EXIT_REFUSED  # pods are not registered
    assert not cfg.ledger.exists()


@pytest.mark.parametrize(
    ("tot", "expect"),
    [
        ({"pages": 30, "usd": 0.0, "operational": {"x": 8}, "semantic": {}}, "operational"),
        (
            {"pages": 30, "usd": 0.0, "operational": {}, "semantic": {"served_model_differs": 1}},
            "pin",
        ),
        ({"pages": 30, "usd": 30 * 0.004 * 3.1, "operational": {}, "semantic": {}}, "measured USD"),
        ({"pages": 30, "usd": 0.12, "operational": {"x": 7}, "semantic": {"y": 20}}, None),
    ],
)
def test_stop_tests(tot: dict[str, Any], expect: str | None) -> None:
    arm = canary.arms_table()["mistral_ocr_4"]
    got = canary.stop_reason(arm, tot)
    assert (got is None) if expect is None else (expect in (got or ""))


def test_subscription_arm_is_never_cost_stopped() -> None:
    arm = canary.arms_table()["claude_cli_subscription"]
    tot = {"pages": 30, "usd": 99.0, "operational": {}, "semantic": {}}
    assert canary.stop_reason(arm, tot) is None


def _run(cfg: Config, wire: Any = None) -> int:
    with dry_run.fake_world(wire):
        return canary.execute(cfg, ENV_OK)


def test_end_to_end_offline_run_books_every_arm_and_scans_clean(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    assert _run(cfg) == canary.EXIT_OK
    summary = json.loads((cfg.run_dir / "RUN_SUMMARY.json").read_text())
    assert summary["credential_scan"] == "clean"
    assert {a: r["status"] for a, r in summary["arms"].items()} == {
        a: "COMPLETED" for a in cfg.arms
    }
    assert all(r["pages_done"] == 4 for r in summary["arms"].values())
    rec = json.loads((cfg.run_dir / "collection.mistral_ocr_4.json").read_text())
    assert rec["usd_ledger"] == pytest.approx(4 * 0.004)
    assert rec["raw_outputs_manifest_sha256"].startswith("sha256:")
    assert rec["pins"]["revision"] == "mistral-ocr-4-1"
    cli = json.loads((cfg.run_dir / "collection.claude_cli_subscription.json").read_text())
    assert cli["usd_ledger"] == 0 and cli["measured"]["rows"] == 4
    ledger = Ledger(cfg.ledger, canary.ENVELOPE_ID, 20)
    assert ledger.committed_micro() <= canary.CAP_MICRO
    assert len(ledger.open_refs()) == 3  # only the three pod lifetime reservations stay open
    assert "no pod" not in json.dumps(summary)


def test_a_failing_arm_is_stopped_and_the_others_finish(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    inner = dry_run._fake_wire

    def wire(
        config: Any, body: bytes, headers: dict[str, str], **kw: Any
    ) -> tuple[int, str, bytes]:
        if config.provider == "mistral_ocr_4":
            return 400, "application/json", b"{}"  # an answered refusal of the request: not retried
        return inner(config, body, headers, **kw)

    code = _run(cfg, wire)
    summary = json.loads((cfg.run_dir / "RUN_SUMMARY.json").read_text())
    states = {a: r["status"] for a, r in summary["arms"].items()}
    assert states["mistral_ocr_4"] == "STOPPED_TEST" or states["mistral_ocr_4"].startswith(
        "STOPPED"
    )
    assert states["gemini_4_hydrogen"] == "COMPLETED"
    assert code == canary.EXIT_STOPPED


def test_a_pod_past_its_lifetime_cap_stops_its_arm(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    rows = canary.read_pods(cfg.pods)
    old = (datetime.now(UTC) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg.pods.write_text(
        "".join(
            json.dumps({**r, "created_at": old} if r["kind"] == "pod" else r) + "\n" for r in rows
        )
    )
    probs = _probs(cfg, now=datetime.now(UTC))
    assert any("too old" in p for p in probs)  # preflight already refuses it
    pod = next(r for r in canary.read_pods(cfg.pods) if r["kind"] == "pod")
    arm = canary.arms_table()[pod["arm"]]
    pages, _ = canary.load_pages(cfg)
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    rec = canary.run_arm(arm, cfg, pages, pod)
    assert rec["status"] == "STOPPED_POD_LIFETIME" and rec["pages_done"] == 0
