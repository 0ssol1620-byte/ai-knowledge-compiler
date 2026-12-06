"""SC-1 adapters, dry run and gates. Offline: fake wire, fake keys, no socket, no spend."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from same_condition import adapters, cost_plan, dry_run, runner
from same_condition.ledger import BudgetExceeded
from same_condition.outputs import OutputStore

from benchmark.runners.base import RunnerUnavailable
from benchmark.screen import hosted, normalise_v2

LF_TABLE_SHA256 = "2f2d689f03c64e1c4214a332bda37ac9051d37db1c6ff137f4f334cd4066e934"
STORED = Path("D:/CodexProjects/v34-lanes/receipts/WO-ARENA-1/cost_table.out.json")
ROOT_ENV = {
    "MISTRAL_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AKC_BENCHMARK_PROVIDER_TOKEN",
}
HOSTED = ["mistral_ocr_4", "gemini_4_hydrogen", "claude_sonnet_5_5"]


def test_dry_run_reproduces_the_cost_table_bytes() -> None:
    table = dry_run.cost_table_bytes()
    assert hashlib.sha256(table).hexdigest() == LF_TABLE_SHA256
    if STORED.is_file():  # WO-ARENA-1's file was written through a CRLF console
        assert STORED.read_bytes().replace(b"\r\n", b"\n") == table


def test_dry_run_drives_every_adapter_through_execute_with_no_failures(tmp_path: Path) -> None:
    out = dry_run.run_dry(tmp_path)
    assert (tmp_path / "cost_table.out.json").read_bytes() == dry_run.cost_table_bytes()
    assert set(out["arms"]) == set(dry_run.SPECS)
    planned = out["planned_usd_per_page_run"]
    assert (
        out["arms"]["claude_sonnet_5_5"]["usd_per_page"]
        == planned["H3 claude-sonnet-5-5 (standard price)"]
    )
    assert out["arms"]["mistral_ocr_4"]["usd_per_page"] == planned["H1 mistral-ocr-4-1"]
    # synchronous Gemini is the non-batch price, 3.6x the table's measured batch row
    assert out["arms"]["gemini_4_hydrogen"]["usd_per_page"] == 0.018
    for arm in out["arms"].values():
        assert arm["failures"] == {"operational": {}, "semantic": {}}
        assert arm["usd"] == arm["ledger_committed_usd"] <= 0.05 * arm["pages"]


def test_the_dry_run_leaves_no_credential_behind(tmp_path: Path) -> None:
    import os

    dry_run.run_dry(tmp_path)
    assert not ROOT_ENV & set(os.environ)
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert not any(v in f.read_text(encoding="utf-8") for v in dry_run.FAKE_KEYS.values())


# ---- gates -------------------------------------------------------------------------------


def make_plan(tmp_path: Path, rid: str, **over: Any) -> dict[str, Any]:
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    plan = dry_run._plan(rid, tmp_path, ["p0"], 0.05)
    plan.update(over)
    return plan


@pytest.fixture
def no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("a socket was touched")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(socket, "create_connection", boom)


@pytest.mark.parametrize("rid", HOSTED)
def test_a_plan_without_allow_network_never_reaches_the_network(
    rid: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_socket: None
) -> None:
    for name, value in dry_run.FAKE_KEYS.items():
        monkeypatch.setenv(name, value)
    plan = make_plan(tmp_path, rid, allow_network=False)
    with pytest.raises(RunnerUnavailable, match="allow-network"):
        adapters.FACTORIES[rid](plan).run("p0")


@pytest.mark.parametrize("rid", HOSTED)
def test_a_host_off_the_allowlist_is_refused_before_any_lookup(
    rid: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_socket: None
) -> None:
    for name, value in dry_run.FAKE_KEYS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AKC_BENCHMARK_ENDPOINT_ALLOWLIST", raising=False)
    with pytest.raises(RunnerUnavailable, match="allowlisted"):
        adapters.FACTORIES[rid](make_plan(tmp_path, rid)).run("p0")


@pytest.mark.parametrize("rid", HOSTED)
def test_no_credential_no_call(rid: str, tmp_path: Path, no_socket: None) -> None:
    with pytest.raises(RunnerUnavailable, match="not set"):
        adapters.FACTORIES[rid](make_plan(tmp_path, rid)).run("p0")


@pytest.mark.parametrize(
    "rid,model",
    [
        ("mistral_ocr_4", "mistral-ocr-latest"),
        ("mistral_ocr_4", "mistral-ocr-4"),
        ("gemini_4_hydrogen", "gemini-2.5-flash-latest"),
        ("claude_sonnet_5_5", "claude-sonnet-latest"),
        ("claude_sonnet_5_5", "claude-sonnet-5-5-20261201"),
    ],
)
def test_adapters_refuse_alias_and_unpinned_ids_before_any_request(
    rid: str, model: str, tmp_path: Path
) -> None:
    calls: list[int] = []
    with dry_run.fake_world(lambda *a, **k: calls.append(1) or (200, "", b"")):
        plan = make_plan(tmp_path, rid)
        plan["candidate"]["model_id"] = model
        with pytest.raises(RunnerUnavailable):
            adapters.FACTORIES[rid](plan).run("p0")
    assert calls == []


def test_an_unknown_price_snapshot_is_refused(tmp_path: Path) -> None:
    plan = make_plan(tmp_path, "claude_sonnet_5_5")
    plan["conditions"]["price_snapshot"]["sha256"] = "sha256:" + "0" * 64
    with pytest.raises(runner.Refused, match="price snapshot"):
        adapters.FACTORIES["claude_sonnet_5_5"](plan)


def test_a_pod_arm_needs_its_price_row(tmp_path: Path) -> None:
    plan = make_plan(tmp_path, "mineru")
    del plan["pod_price_key"]
    with pytest.raises(runner.Refused, match="pod_price_key"):
        adapters.FACTORIES["mineru"](plan)


def run_execute(tmp_path: Path, rid: str, cap: float = 10.0, **over: Any) -> dict[str, Any]:
    plan = make_plan(tmp_path, rid, **over)
    env = {
        "envelope_id": dry_run.ENVELOPE_ID,
        "cap_usd": cap,
        "expires_at": "2099-01-01T00:00:00Z",
        "phases": ["P2"],
        "benchmark_id": "SC-1-DRYRUN",
    }
    (tmp_path / "env.json").write_text(json.dumps(env), encoding="utf-8")
    return runner.execute(
        plan,
        tmp_path / "env.json",
        tmp_path / "ledger.jsonl",
        environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )


def test_the_prepaid_ledger_reserves_before_the_call_and_refuses_at_the_cap(
    tmp_path: Path,
) -> None:
    calls: list[int] = []
    wire = lambda *a, **k: calls.append(1) or (200, "", b"")  # noqa: E731
    with dry_run.fake_world(wire), pytest.raises(BudgetExceeded):
        run_execute(tmp_path, "claude_sonnet_5_5", cap=0.01)
    assert calls == []
    assert not (tmp_path / "ledger.jsonl").exists()


def wire_of(status: int, body: dict[str, Any]) -> tuple[Any, list[int]]:
    calls: list[int] = []

    def wire(config: Any, request: bytes, headers: dict[str, str], **_: Any):  # type: ignore[no-untyped-def]
        calls.append(1)
        return status, "application/json", json.dumps(body).encode()

    return wire, calls


def test_a_claude_refusal_is_semantic_billed_and_never_retried(tmp_path: Path) -> None:
    wire, calls = wire_of(
        200,
        {
            "type": "message",
            "model": "claude-sonnet-5-5",
            "stop_reason": "refusal",
            "content": [],
            "usage": {"input_tokens": 1500, "output_tokens": 10},
        },
    )
    with dry_run.fake_world(wire):
        out = run_execute(tmp_path, "claude_sonnet_5_5")
    assert out["semantic"] == {"model_refusal": 1} and out["operational"] == {}
    assert len(calls) == 1
    assert out["usd"] == round((1500 * 2.0 + 10 * 10.0) / 1e6, 9)  # an answer is billed


def test_persistent_overload_is_operational_and_costs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmark.runners import anthropic_messages as am

    monkeypatch.setattr(am, "RETRY_DELAYS", (0.0, 0.0))
    wire, calls = wire_of(529, {"type": "error"})
    with dry_run.fake_world(wire):
        out = run_execute(tmp_path, "claude_sonnet_5_5")
    assert out["operational"] == {"provider_unavailable_exhausted": 1} and out["semantic"] == {}
    assert len(calls) == 3 and out["usd"] == 0.0


def test_a_gemini_decline_is_a_semantic_failure_not_an_outage(tmp_path: Path) -> None:
    wire, _ = wire_of(
        200,
        {
            "modelVersion": "gemini-4-hydrogen",
            "candidates": [{"finishReason": "RECITATION"}],
            "usageMetadata": {"promptTokenCount": 1100, "candidatesTokenCount": 0},
        },
    )
    with dry_run.fake_world(wire):
        out = run_execute(tmp_path, "gemini_4_hydrogen")
    assert out["semantic"] == {"finish_reason_not_stop": 1} and out["operational"] == {}


def test_the_operational_rule_agrees_with_the_hosted_stage_rule() -> None:
    for reason in [
        "http_429",
        "http_503",
        "provider_unavailable_exhausted",
        "credential_in_result",
        "model_refusal",
        "served_model_differs",
        "empty_completion",
        "output_token_cutoff",
        "finish_reason_not_stop",
        "malformed_response",
    ]:
        assert adapters.is_operational(reason) == hosted.operational(reason), reason


# ---- outputs and normaliser ----------------------------------------------------------------


def test_raw_output_is_stored_once_and_the_manifest_digest_is_stable(tmp_path: Path) -> None:
    s = OutputStore(tmp_path, "arm-a")
    assert s.manifest_sha256() is None
    s.put("p1", {"text": "x"})
    s.put("p2", {"text": "y"})
    digest = s.manifest_sha256()
    with pytest.raises(ValueError, match="already stored"):
        s.put("p1", {"text": "z"})
    with pytest.raises(ValueError, match="plain label"):
        s.put("../escape", {})
    assert s.manifest_sha256() == digest
    assert json.loads((tmp_path / "arm-a" / "p1.json").read_text("utf-8")) == {"text": "x"}


def test_an_adapter_stores_the_raw_row_first_and_no_key_reaches_the_file(
    tmp_path: Path,
) -> None:
    with dry_run.fake_world():
        out = run_execute(tmp_path, "claude_sonnet_5_5", outputs_dir=str(tmp_path / "raw"))
    stored = list((tmp_path / "raw" / "claude_sonnet_5_5").glob("*.json"))
    assert out["pages"] == 1 and len(stored) == 1
    assert not any(v in stored[0].read_text("utf-8") for v in dry_run.FAKE_KEYS.values())


def test_every_arm_has_a_normaliser_v2_profile_and_one_pin() -> None:
    assert set(adapters.ARM_NORMALISER_PROVIDER) >= set(dry_run.SPECS) | {"a0_incumbent"}
    for rid in adapters.ARM_NORMALISER_PROVIDER:
        text, residual = adapters.normalise_arm(rid, "<table><tr><td>1</td><td>2</td></tr></table>")
        assert "<td>" not in text and residual == 0
    pin = adapters.normaliser_pin()
    assert pin.startswith("sha256:") and pin == adapters.normaliser_pin()
    assert pin != normalise_v2.MODULE_SHA256


def test_the_cost_row_prices_come_from_the_snapshot_only() -> None:
    snap, _ = cost_plan.load()
    arm = adapters.ARMS["claude_sonnet_5_5"]
    row = {
        "metrics": {
            "receipt": {
                "http_status": 200,
                "usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000},
            }
        }
    }
    assert adapters.usd_for(arm, row, snap, 0.0) == 12.0
    mutated = copy.deepcopy(snap)
    next(r for r in mutated["rows"] if r["key"] == "claude-sonnet-5-5")["input_usd"] = 3.0
    assert adapters.usd_for(arm, row, mutated, 0.0) == 13.0


def test_usage_of_a_refusal_is_read_from_the_stored_raw_bytes() -> None:
    raw = json.dumps({"usage": {"input_tokens": 10, "output_tokens": 1}}).encode()
    row = {
        "failure": {"reason": "model_refusal"},
        "receipt": {"http_status": 200, "raw_response_b64": base64.b64encode(raw).decode()},
    }
    assert adapters._raw_usage(row) == {"input_tokens": 10, "output_tokens": 1}
    row["receipt"]["http_status"] = 529
    assert adapters._raw_usage(row) == {}


def test_the_exhaustion_reason_is_the_hosted_stage_one() -> None:
    from benchmark.runners import anthropic_messages as am

    assert am.EXHAUSTED == hosted.EXHAUSTED


# ---- the subscription arm: separate, unbilled, stops at a usage limit ------------------------


def test_the_subscription_arm_reserves_zero_logs_every_call_and_records_the_equivalent(
    tmp_path: Path,
) -> None:
    with dry_run.fake_world():
        plan = make_plan(tmp_path, "claude_cli_subscription", outputs_dir=str(tmp_path / "raw"))
        plan["per_page_usd_upper"] = 0.0
        env = {
            "envelope_id": dry_run.ENVELOPE_ID,
            "cap_usd": 0.01,
            "expires_at": "2099-01-01T00:00:00Z",
            "phases": ["P2"],
            "benchmark_id": "SC-1-DRYRUN",
        }
        (tmp_path / "env.json").write_text(json.dumps(env), encoding="utf-8")
        out = runner.execute(
            plan,
            tmp_path / "env.json",
            tmp_path / "ledger.jsonl",
            environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
            now=datetime(2026, 12, 6, tzinfo=UTC),
        )
    assert out["usd"] == 0.0 and out["pages"] == 1
    events = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text("utf-8").splitlines()]
    assert [e["event"] for e in events] == ["reserve", "settle"] and {
        e["usd_micro"] for e in events
    } == {0.0}
    stored = json.loads(
        next((tmp_path / "raw" / "claude_cli_subscription").glob("*.json")).read_text("utf-8")
    )
    eq = stored["subscription_cli_equivalent"]
    assert eq["basis"] == "subscription_cli_equivalent" and eq["billed"] is False
    assert eq["usd"] == 0.024 and eq["cache_tokens_unpriced"] == 700
    assert eq["cli_harness_overhead_tokens"] == 670


def test_a_zero_reservation_is_for_a_subscription_only(tmp_path: Path) -> None:
    plan = make_plan(tmp_path, "claude_sonnet_5_5")
    plan["per_page_usd_upper"] = 0.0
    assert any("positive" in e for e in runner.plan_errors(plan))
    sub = make_plan(tmp_path, "claude_cli_subscription")
    sub["per_page_usd_upper"] = 0.0
    assert runner.plan_errors(sub) == []


def test_a_usage_limit_stops_the_run_and_leaves_a_marker_that_blocks_a_rerun(
    tmp_path: Path,
) -> None:
    from benchmark.runners import claude_cli_headless as cli

    limit = (
        json.dumps({"type": "result", "is_error": True, "result": "usage limit reached"}) + "\n"
    ).encode()
    spawn = lambda *a, **k: (1, limit, b"")  # noqa: E731
    with dry_run.fake_world(spawn=spawn):
        plan = make_plan(tmp_path, "claude_cli_subscription", outputs_dir=str(tmp_path / "raw"))
        provider = adapters.FACTORIES["claude_cli_subscription"](plan)
        with pytest.raises(cli.UsageLimitReached):
            provider.run("p0")
        marker = tmp_path / "raw" / "claude_cli_subscription" / adapters.STOP_MARKER
        assert marker.is_file()
        with pytest.raises(runner.Refused, match="usage limit"):
            adapters.FACTORIES["claude_cli_subscription"](plan)


# ---- a paid arm cannot be made free by its label ---------------------------------------------


def _mislabel(tmp_path: Path, rid: str, kind: str, upper: float) -> dict[str, Any]:
    plan = make_plan(tmp_path, rid, outputs_dir=str(tmp_path / "raw"))
    plan["candidate"]["provider_kind"] = kind
    plan["per_page_usd_upper"] = upper
    return plan


@pytest.mark.parametrize("rid", ["claude_sonnet_5_5", "mistral_ocr_4", "gemini_4_hydrogen"])
def test_a_paid_arm_labelled_subscription_with_a_zero_bound_is_refused_everywhere(
    rid: str, tmp_path: Path
) -> None:
    plan = _mislabel(tmp_path, rid, "subscription", 0.0)
    assert any("subscription" in e for e in runner.plan_errors(plan))
    with pytest.raises(runner.Refused):
        adapters.FACTORIES[rid](plan)
    with dry_run.fake_world():
        (tmp_path / "env.json").write_text(
            json.dumps(
                {
                    "envelope_id": dry_run.ENVELOPE_ID,
                    "cap_usd": 1.0,
                    "expires_at": "2099-01-01T00:00:00Z",
                    "phases": ["P2"],
                    "benchmark_id": "SC-1-DRYRUN",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(runner.Refused):
            runner.execute(
                plan,
                tmp_path / "env.json",
                tmp_path / "ledger.jsonl",
                environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
                now=datetime(2026, 12, 6, tzinfo=UTC),
            )
    assert not (tmp_path / "ledger.jsonl").exists()  # refused before anything was reserved


def test_the_subscription_arm_labelled_as_a_paid_kind_is_refused(tmp_path: Path) -> None:
    plan = _mislabel(tmp_path, "claude_cli_subscription", "hosted_api", 0.05)
    assert any("subscription" in e for e in runner.plan_errors(plan))
    with pytest.raises(runner.Refused):
        adapters.FACTORIES["claude_cli_subscription"](plan)


def test_a_zero_bound_on_a_paid_arm_with_the_right_label_is_refused(tmp_path: Path) -> None:
    plan = _mislabel(tmp_path, "claude_sonnet_5_5", "hosted_api", 0.0)
    assert any("positive" in e for e in runner.plan_errors(plan))


def test_a_candidate_registry_id_must_be_the_adapters(tmp_path: Path) -> None:
    plan = make_plan(tmp_path, "mistral_ocr_4")
    plan["candidate"]["registry_id"] = "claude_sonnet_5_5"
    with pytest.raises(runner.Refused, match="registry id"):
        adapters.FACTORIES["mistral_ocr_4"](plan)


def test_an_actual_above_the_reservation_stops_the_run_and_keeps_the_spend(
    tmp_path: Path,
) -> None:
    plan = make_plan(tmp_path, "claude_sonnet_5_5")
    plan["per_page_usd_upper"] = 0.001  # below the 0.024 the page really costs
    with dry_run.fake_world():
        (tmp_path / "env.json").write_text(
            json.dumps(
                {
                    "envelope_id": dry_run.ENVELOPE_ID,
                    "cap_usd": 1.0,
                    "expires_at": "2099-01-01T00:00:00Z",
                    "phases": ["P2"],
                    "benchmark_id": "SC-1-DRYRUN",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(BudgetExceeded, match="above the reserved"):
            runner.execute(
                plan,
                tmp_path / "env.json",
                tmp_path / "ledger.jsonl",
                environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
                now=datetime(2026, 12, 6, tzinfo=UTC),
            )
    events = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text("utf-8").splitlines()]
    assert [e["event"] for e in events][:2] == ["reserve", "overrun"] and events[1][
        "usd_micro"
    ] == 24000


def test_a_subscription_plan_without_outputs_dir_is_refused(tmp_path: Path) -> None:
    plan = make_plan(tmp_path, "claude_cli_subscription")
    plan.pop("outputs_dir", None)
    with pytest.raises(runner.Refused, match="outputs_dir"):
        adapters.FACTORIES["claude_cli_subscription"](plan)
