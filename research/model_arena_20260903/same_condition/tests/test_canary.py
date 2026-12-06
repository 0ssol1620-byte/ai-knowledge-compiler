"""RTR-10 canary orchestrator: refusal paths first, then one offline end-to-end run.

No network, no key, no pod: the fake wire and fake CLI of ``dry_run`` answer every call.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter
from same_condition import adapters, canary, dry_run, runner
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


# -- review r1 of PR #187 --------------------------------------------------
# Every test below failed on head 1d98856 (the lead kept the red run) and passes on the fix.


def _sha_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


def _send(cfg: Config, rid: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run ONE page through the real adapter and return (the plan's conditions, what was sent)."""
    pages, _ = canary.load_pages(cfg)
    arm = canary.arms_table()[rid]
    pod = {"endpoint": canary.pod_endpoint(arm, "aaaaaa111")} if arm.kind == "self_hosted" else None
    ids = [canary.page_ref(rid, pages[0]["doc_id"])]
    plan = canary.build_plan(arm, cfg, pages, ids, pod)
    seen: dict[str, Any] = {}

    def wire(
        config: Any, body: bytes, headers: dict[str, str], **kw: Any
    ) -> tuple[int, str, bytes]:
        seen["body"] = json.loads(body)
        return dry_run._fake_wire(config, body, headers, **kw)

    def spawn(argv: Any, stdin: bytes, env: dict[str, str], cwd: str, timeout: float) -> Any:
        seen["argv"] = list(argv)
        seen["stdin"] = [json.loads(x) for x in stdin.decode().splitlines() if x.strip()]
        return dry_run._fake_spawn(argv, stdin, env, cwd, timeout)

    with dry_run.fake_world(wire, spawn):
        adapters.RunnerProvider(rid, plan).run(ids[0])
    return plan["conditions"], seen


def _cond_max(cond: dict[str, Any]) -> Any:
    return cond["decoding"]["max_output_tokens"]


# -- B1: each arm's pin is what that arm's adapter really sends --------------------------------


def test_b1_mistral_sends_no_prompt_and_pins_none(cfg: Config) -> None:
    cond, seen = _send(cfg, "mistral_ocr_4")
    assert set(seen["body"]) == {"model", "document", "include_image_base64"}  # no prompt field
    assert seen["body"]["document"]["image_url"].startswith("data:image/png;base64,")
    assert cond["input_mode"] == "page_image_png"
    assert cond["prompt"]["id"] == "none" and cond["prompt"]["sha256"] == _sha_text("none")
    assert _cond_max(cond) is None


@pytest.mark.parametrize("rid", ["mineru", "mineru_vlm"])
def test_b1_c0_c3_receive_the_pdf_and_pin_native_pdf_without_prompt(cfg: Config, rid: str) -> None:
    cond, seen = _send(cfg, rid)
    source = seen["body"]["source"]
    assert source["content_type"] == "application/pdf"  # the PDF travels, no PC-side render
    assert not {"prompt", "messages", "generation"} & set(seen["body"])
    assert cond["input_mode"] == "native_pdf" and "render" not in cond
    assert cond["prompt"]["id"] == "none"
    assert _cond_max(cond) is None and cond["decoding"]["temperature"] is None


def test_b1_c7_pins_its_own_prompt_and_16384_cap(cfg: Config) -> None:
    cond, seen = _send(cfg, "ovisocr3")
    sent = {_sha_text(s) for s in _strings(seen["body"]["messages"])}
    assert cond["prompt"]["sha256"] in sent  # the pinned prompt is a string that was sent
    assert cond["prompt"]["id"] != "vlm.GENERIC_PROMPT"
    assert seen["body"]["max_tokens"] == 16384 == _cond_max(cond)
    assert seen["body"]["temperature"] == cond["decoding"]["temperature"] == 0
    assert cond["input_mode"] == "page_image_png"


def test_b1_gemini_pin_equals_the_request(cfg: Config) -> None:
    cond, seen = _send(cfg, "gemini_4_hydrogen")
    parts = seen["body"]["contents"][0]["parts"]
    assert cond["prompt"]["sha256"] in {_sha_text(p["text"]) for p in parts if "text" in p}
    gen = seen["body"]["generationConfig"]
    assert gen["maxOutputTokens"] == _cond_max(cond)
    assert gen["temperature"] == cond["decoding"]["temperature"]
    assert cond["input_mode"] == "page_image_png"


def test_b1_cli_pin_equals_the_stream_json_it_sends(cfg: Config) -> None:
    cond, seen = _send(cfg, "claude_cli_subscription")
    text = [s for s in _strings(seen["stdin"]) if s.strip()]
    assert cond["prompt"]["sha256"] in {_sha_text(s) for s in text}
    assert cond["decoding"]["temperature"] is None  # the CLI has no temperature flag
    assert cond["decoding"]["max_output_tokens"] is None
    assert cond["input_mode"] == "page_image_png"
    assert "--system-prompt" in seen["argv"]


def test_b1_every_arm_condition_set_is_a_valid_plan(cfg: Config) -> None:
    pages, _ = canary.load_pages(cfg)
    for rid, arm in canary.arms_table().items():
        plan = canary.build_plan(arm, cfg, pages, [canary.page_ref(rid, pages[0]["doc_id"])], None)
        assert runner.plan_errors(plan) == []


def test_b1_collection_records_the_arms_own_pins(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world():
        assert canary.execute(cfg, ENV_OK) == canary.EXIT_OK
    recs = {a: json.loads((cfg.run_dir / f"collection.{a}.json").read_text()) for a in cfg.arms}
    prompts = {a: r["pins"]["prompt"]["id"] for a, r in recs.items()}
    assert prompts["mistral_ocr_4"] == prompts["mineru"] == prompts["mineru_vlm"] == "none"
    assert (
        len({r["pins"]["prompt"]["sha256"] for r in recs.values()}) == 3
    )  # none, generic, C7's own
    assert recs["mineru"]["pins"]["input_mode"] == "native_pdf"
    assert recs["ovisocr3"]["pins"]["decoding"]["max_output_tokens"] == 16384
    assert recs["gemini_4_hydrogen"]["pins"]["runner_config_sha256"].startswith("sha256:")


# -- N1: a call that may have been billed is never booked at 0 on a paid hosted arm ------------


def _provider(cfg: Config, rid: str) -> tuple[adapters.RunnerProvider, str]:
    pages, _ = canary.load_pages(cfg)
    ids = [canary.page_ref(rid, pages[0]["doc_id"])]
    arm = canary.arms_table()[rid]
    plan = canary.build_plan(arm, cfg, pages, ids, None)
    return adapters.RunnerProvider(rid, plan), ids[0]


def _raises(cause: BaseException | None) -> Any:
    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        exc = runner_unavailable()
        raise exc from cause

    return wire


def runner_unavailable() -> Exception:
    from benchmark.runners.base import RunnerUnavailable

    return RunnerUnavailable("benchmark provider is unavailable")


@pytest.mark.parametrize("rid", ["gemini_4_hydrogen", "mistral_ocr_4"])
@pytest.mark.parametrize("cause", [TimeoutError(), ConnectionResetError(), OSError("x")])
def test_n1_timeout_or_reset_books_the_upper_bound(cfg: Config, rid: str, cause: Exception) -> None:
    provider, page = _provider(cfg, rid)
    with dry_run.fake_world(_raises(cause)):
        res = provider.run(page)
    assert res.failure == "operational" and res.usd_actual == provider.upper > 0
    assert "may have been billed" in (res.note or "")


def test_n1_connection_refused_is_provably_unsent_and_says_so(cfg: Config) -> None:
    provider, page = _provider(cfg, "gemini_4_hydrogen")
    with dry_run.fake_world(_raises(ConnectionRefusedError())):
        res = provider.run(page)
    assert res.usd_actual == 0.0 and "provably unsent" in (res.note or "")


def test_n1_a_429_answer_is_not_billed(cfg: Config) -> None:
    provider, page = _provider(cfg, "mistral_ocr_4")
    with dry_run.fake_world(lambda *a, **k: (429, "application/json", b"{}")):
        res = provider.run(page)
    assert res.usd_actual == 0.0 and "429" in (res.note or "")


def test_n1_a_partial_200_body_books_the_upper_bound(cfg: Config) -> None:
    provider, page = _provider(cfg, "gemini_4_hydrogen")
    with dry_run.fake_world(lambda *a, **k: (200, "application/json", b'{"candidates": [{"fin')):
        res = provider.run(page)
    assert res.failure is not None and res.usd_actual == provider.upper


def test_n1_pod_arms_are_not_booked_per_page_on_unavailability(cfg: Config) -> None:
    arm = canary.arms_table()["mineru"]
    pages, _ = canary.load_pages(cfg)
    ids = [canary.page_ref("mineru", pages[0]["doc_id"])]
    plan = canary.build_plan(
        arm, cfg, pages, ids, {"endpoint": canary.pod_endpoint(arm, "aaaaaa111")}
    )
    with dry_run.fake_world(_raises(TimeoutError())):
        res = adapters.RunnerProvider("mineru", plan).run(ids[0])
    assert res.usd_actual == 0.0  # the pod's hours are booked on the pod reservation


def test_n1_the_journal_carries_the_reason(cfg: Config) -> None:
    pages, _ = canary.load_pages(cfg)
    arm = canary.arms_table()["gemini_4_hydrogen"]
    ids = [canary.page_ref(arm.rid, pages[0]["doc_id"])]
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    canary.os.environ[runner.ENV_NAME] = canary.ENVELOPE_ID
    with dry_run.fake_world(_raises(TimeoutError())):
        runner.execute(canary.build_plan(arm, cfg, pages, ids, None), cfg.envelope, cfg.ledger)
    events = [json.loads(x) for x in cfg.ledger.read_text().splitlines()]
    settle = next(e for e in events if e["event"] == "settle")
    assert settle["usd_micro"] == round(arm.upper_usd * 1e6)
    assert "may have been billed" in settle["note"]


# -- N2: signals stop every arm between pages and leave a marker ---------------------------------


def test_n2_sigint_stops_all_arms_and_writes_the_marker(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_pods(cfg, datetime.now(UTC))
    monkeypatch.setattr(canary, "FIRST_N", 2)
    monkeypatch.setattr(canary, "PIN_PROBE", 1, raising=False)
    inner = dry_run._fake_wire
    calls = {"n": 0}

    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            signal.raise_signal(signal.SIGINT)  # what Ctrl+C does
        if calls["n"] >= 3:
            time.sleep(1.3)  # the main thread wakes every second and runs the handler
        return inner(config, body, headers, **kw)

    before = signal.getsignal(signal.SIGINT)
    with dry_run.fake_world(wire):
        code = canary.execute(cfg, ENV_OK)
    assert code == canary.EXIT_STOPPED
    assert signal.getsignal(signal.SIGINT) is before  # handlers restored
    assert (cfg.run_dir / "STOPPED_BY_SIGNAL").is_file()
    states = {a: json.loads((cfg.run_dir / f"collection.{a}.json").read_text()) for a in cfg.arms}
    assert any(r["status"] == "STOPPED_SIGNAL" for r in states.values())
    assert all(
        r["pages_done"] < r["page_runs_planned"]
        for r in states.values()
        if r["status"] != "COMPLETED"
    )
    open_refs = Ledger(cfg.ledger, canary.ENVELOPE_ID, 20).open_refs()
    assert all(r.startswith("pod:") for r in open_refs)  # nothing in flight was left open


def test_n2_the_handler_sets_the_event_for_sigterm_too(cfg: Config) -> None:
    canary.STOP.clear()
    canary._on_signal(signal.SIGTERM, None)
    assert canary.STOP.is_set()
    canary.STOP.clear()


def test_n2_a_stop_marker_blocks_a_new_launch(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    (cfg.run_dir / "STOPPED_BY_SIGNAL").write_text("x")
    assert any(
        "STOPPED_BY_SIGNAL" in p for p in canary.preflight(cfg, ENV_OK, datetime.now(UTC))[0]
    )


def test_n2_a_stop_file_between_pages_ends_the_arms(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_pods(cfg, datetime.now(UTC))
    inner = dry_run._fake_wire

    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        if config.provider == "mistral_ocr_4":
            (cfg.run_dir / canary.STOP_FILE).write_text("now")  # the founder touches STOP
        return inner(config, body, headers, **kw)

    with dry_run.fake_world(wire):
        code = canary.execute(cfg, ENV_OK)
    assert code == canary.EXIT_STOPPED
    rec = json.loads((cfg.run_dir / "collection.mistral_ocr_4.json").read_text())
    assert rec["status"] == "STOPPED_SIGNAL" and rec["pages_done"] == 1


def test_n2_a_stop_file_present_at_launch_is_refused(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    (cfg.run_dir / canary.STOP_FILE).write_text("now")
    assert canary.execute(cfg, ENV_OK) == canary.EXIT_REFUSED


# -- N3: a stopped arm reports what was really done and paid ------------------------------------


def test_n3_mid_chunk_failure_reports_the_pages_already_paid(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_pods(cfg, datetime.now(UTC))
    monkeypatch.setattr(canary, "FIRST_N", 3)
    monkeypatch.setattr(canary, "PIN_PROBE", 3, raising=False)
    inner = dry_run._fake_wire
    seen = {"n": 0}

    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        if config.provider == "mistral_ocr_4":
            seen["n"] += 1
            if seen["n"] == 2:
                raise ValueError("boom")  # not an outage: the run cannot go on
        return inner(config, body, headers, **kw)

    with dry_run.fake_world(wire):
        canary.execute(cfg, ENV_OK)
    rec = json.loads((cfg.run_dir / "collection.mistral_ocr_4.json").read_text())
    assert rec["status"].startswith("STOPPED_")
    assert rec["pages_done"] == 1 and rec["usd_ledger"] == pytest.approx(0.004)
    assert rec["open_reserved_usd"] == pytest.approx(0.005)  # the aborted call stays counted
    assert rec["measured"]["rows"] == 1


# -- N4: pins are checked before the first paid page --------------------------------------------


def test_n4_a_pin_the_runner_refuses_is_a_preflight_blocker(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_pods(cfg)
    table = canary.arms_table()
    bad = dataclasses.replace(table["mistral_ocr_4"], model_id="mistral-ocr-9-9", revision="x1")
    monkeypatch.setattr(canary, "arms_table", lambda: {**table, "mistral_ocr_4": bad})
    probs = canary.preflight(cfg, ENV_OK, datetime(2026, 12, 7, 12, tzinfo=UTC))[0]
    assert any("mistral_ocr_4" in p and "pin" in p for p in probs)


def test_n4_a_wrong_served_model_stops_after_the_first_probe_page(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_pods(cfg, datetime.now(UTC))
    monkeypatch.setattr(canary, "FIRST_N", 3)
    monkeypatch.setattr(canary, "PIN_PROBE", 1, raising=False)
    inner = dry_run._fake_wire

    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        status, ctype, raw = inner(config, body, headers, **kw)
        if config.provider == "gemini_api":
            raw = raw.replace(b"gemini-4-hydrogen", b"gemini-4-other")
        return status, ctype, raw

    with dry_run.fake_world(wire):
        canary.execute(cfg, ENV_OK)
    rec = json.loads((cfg.run_dir / "collection.gemini_4_hydrogen.json").read_text())
    assert rec["status"] == "STOPPED_TEST" and rec["pages_done"] == 1


# -- N5: pods ------------------------------------------------------------------------------------


def _pod_wire(fail_first: int, latency_ms: int | None = None) -> Any:
    inner = dry_run._fake_wire
    state = {"n": 0}

    def wire(config: Any, body: bytes, headers: dict[str, str], **kw: Any) -> Any:
        if config.provider == "mineru":
            state["n"] += 1
            if state["n"] <= fail_first:
                return 502, "text/plain", b"bad gateway"
            status, ctype, raw = inner(config, body, headers, **kw)
            if latency_ms is not None:
                doc = json.loads(raw)
                doc["metrics"]["latency_ms"] = latency_ms
                raw = json.dumps(doc).encode()
            return status, ctype, raw
        return inner(config, body, headers, **kw)

    return wire


def test_n5_one_non_200_is_retried_once_and_the_arm_goes_on(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world(_pod_wire(fail_first=1)):
        canary.execute(cfg, ENV_OK)
    rec = json.loads((cfg.run_dir / "collection.mineru.json").read_text())
    assert rec["status"] == "COMPLETED" and rec["pages_done"] == 4
    assert rec["retries"] == 1


def test_n5_two_non_200_in_a_row_stop_the_arm_with_its_own_reason(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world(_pod_wire(fail_first=2)):
        canary.execute(cfg, ENV_OK)
    rec = json.loads((cfg.run_dir / "collection.mineru.json").read_text())
    assert rec["status"] == "STOPPED_POD_NON200" and "non-200" in rec["why"]
    assert rec["pages_done"] == 0


def test_n5_a_slow_page_has_its_own_stop_reason_not_budget(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world(_pod_wire(fail_first=0, latency_ms=120_000)):
        canary.execute(cfg, ENV_OK)
    rec = json.loads((cfg.run_dir / "collection.mineru.json").read_text())
    assert rec["status"] == "STOPPED_PAGE_OVER_RESERVATION"
    assert "reservation" in rec["why"]


def test_n5_the_cap_itself_is_still_stopped_budget(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*a: Any, **k: Any) -> Any:
        raise BudgetExceeded("reserve would take committed past cap")

    monkeypatch.setattr(runner, "execute", refuse)
    pages, _ = canary.load_pages(cfg)
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    rec = canary.run_arm(canary.arms_table()["mistral_ocr_4"], cfg, pages, None)
    assert rec["status"] == "STOPPED_BUDGET" and "cap" in rec["why"]


# -- smaller review points ----------------------------------------------------------------------


def test_n9_a_pod_endpoint_that_is_not_the_recomputed_one_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    rows = canary.read_pods(cfg.pods)
    rows[0] = {**rows[0], "endpoint": "https://evil.example.com/parse"}
    cfg.pods.write_text("".join(json.dumps(r) + "\n" for r in rows))
    probs = canary.preflight(cfg, ENV_OK, datetime(2026, 12, 7, 12, tzinfo=UTC))[0]
    assert any("endpoint" in p for p in probs)


def test_n5r_a_non_empty_outputs_dir_or_an_open_page_reservation_is_refused(cfg: Config) -> None:
    _with_pods(cfg)
    (cfg.outputs / "mistral_ocr_4").mkdir(parents=True)
    (cfg.outputs / "mistral_ocr_4" / "x.json").write_text("{}")
    now = datetime(2026, 12, 7, 12, tzinfo=UTC)
    assert any("outputs" in p for p in canary.preflight(cfg, ENV_OK, now)[0])
    (cfg.outputs / "mistral_ocr_4" / "x.json").unlink()
    Ledger(cfg.ledger, canary.ENVELOPE_ID, 20).reserve("gemini_4_hydrogen.page", 0.05)
    assert any("open reservation" in p for p in canary.preflight(cfg, ENV_OK, now)[0])


# -- review r2 of PR #187 ------------------------------------------------------------------------
# Every test below failed on head b325512 (the lead kept the red run) and passes on the fix.


@pytest.mark.parametrize("status", [500, 502, 503, 504, 499, 408, 400])
@pytest.mark.parametrize("rid", ["gemini_4_hydrogen", "mistral_ocr_4"])
def test_r2n2_a_non_200_non_429_answer_books_the_upper_bound(
    cfg: Config, rid: str, status: int
) -> None:
    provider, page = _provider(cfg, rid)
    with dry_run.fake_world(lambda *a, **k: (status, "application/json", b"{}")):
        res = provider.run(page)
    assert res.failure == "operational" and res.usd_actual == provider.upper > 0
    assert f"HTTP {status}" in (res.note or "") and "upper bound" in (res.note or "")


def test_r2n2_a_429_answer_stays_unbilled_for_gemini_too(cfg: Config) -> None:
    provider, page = _provider(cfg, "gemini_4_hydrogen")
    with dry_run.fake_world(lambda *a, **k: (429, "application/json", b"{}")):
        res = provider.run(page)
    assert res.usd_actual == 0.0


def test_r2n2_pod_non_200_rows_are_not_booked_per_page(cfg: Config) -> None:
    arm = canary.arms_table()["mineru"]
    pages, _ = canary.load_pages(cfg)
    ids = [canary.page_ref("mineru", pages[0]["doc_id"])]
    plan = canary.build_plan(
        arm, cfg, pages, ids, {"endpoint": canary.pod_endpoint(arm, "aaaaaa111")}
    )
    row = {"failure": {"reason": "http_500"}, "receipt": {"http_status": 500}}
    assert adapters.usd_for(arm, row, cost_plan_snapshot(), 0.59, 0.0071) == 0.0
    assert plan  # the plan itself is valid


def cost_plan_snapshot() -> dict[str, Any]:
    from same_condition import cost_plan

    return cost_plan.load()[0]


def test_r2n4_a_second_run_reports_only_itself_and_keeps_the_first_files(cfg: Config) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world():
        assert canary.execute(cfg, ENV_OK) == canary.EXIT_OK
    first = json.loads((cfg.run_dir / "collection.mistral_ocr_4.json").read_text())
    cfg2 = dataclasses.replace(cfg, run_dir=cfg.run_dir.parent / "run2")
    with dry_run.fake_world():
        assert canary.execute(cfg2, ENV_OK) == canary.EXIT_OK
    second = json.loads((cfg2.run_dir / "collection.mistral_ocr_4.json").read_text())
    assert first["pages_done"] == second["pages_done"] == 4
    assert second["usd_ledger"] == pytest.approx(first["usd_ledger"])
    assert json.loads((cfg.run_dir / "collection.mistral_ocr_4.json").read_text()) == first


def test_r2n4_old_collection_files_in_the_run_dir_are_refused(cfg: Config) -> None:
    _with_pods(cfg)
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 7, 12, tzinfo=UTC)
    for name in (
        "collection.mistral_ocr_4.json",
        "RUN_SUMMARY.json",
        "status.gemini_4_hydrogen.json",
    ):
        (cfg.run_dir / name).write_text("{}")
        assert any(name in p for p in canary.preflight(cfg, ENV_OK, now)[0])
        (cfg.run_dir / name).unlink()


def test_r2n1_the_stop_file_command_is_the_first_line_of_the_run_output(
    cfg: Config, capsys: Any
) -> None:
    _with_pods(cfg, datetime.now(UTC))
    with dry_run.fake_world():
        canary.execute(cfg, ENV_OK)
    first = capsys.readouterr().out.splitlines()[0]
    assert "STOP" in first and str(cfg.run_dir / canary.STOP_FILE).replace(
        "\\", "/"
    ) in first.replace("\\", "/")
