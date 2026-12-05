"""Validator, ledger and runner refusal paths. Offline: no provider, no network, no secret."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from same_condition import receipt as R
from same_condition import runner
from same_condition.ledger import BudgetExceeded, Ledger

H = "sha256:" + "a" * 64
H2 = "sha256:" + "b" * 64
ENV_ID = "ARENA-ENV-TEST-1"


def axis(v: str = "cleared_evaluation_only") -> dict[str, Any]:
    return {"verdict": v, "register_entry_id": "model_x", "snapshot_sha256": H}


def candidate(kind: str = "self_hosted") -> dict[str, Any]:
    hosted = kind == "hosted_api"
    return {
        "registry_id": "mistral_ocr_4" if hosted else "mineru_vlm",
        "provider_kind": kind,
        "model_id": "mistral-ocr-4-1" if hosted else "opendatalab/MinerU2.5-Pro-2605-1.2B",
        "revision": "mistral-ocr-4-1-2026-07-16"
        if hosted
        else "bff20d4ae2bf202df9f45284b4d43681555a97ed",
        "api_version": "v1" if hosted else None,
        "runtime": {"version": "mineru 3.4.4", "image_digest": None if hosted else H},
        "licences": {
            k: axis("not_applicable" if k == "code" else "cleared_evaluation_only")
            for k in ("code", "weights", "dataset", "hosted")
        },
    }


def conditions(basis: str = "priced") -> dict[str, Any]:
    return {
        "input_mode": "page_image_png",
        "render": {"dpi": 200, "format": "png", "spec_sha256": H},
        "prompt": {"id": "p1", "sha256": H},
        "schema": {"id": "s1", "sha256": H},
        "normaliser": {"id": "n2", "sha256": H},
        "evaluator": {"id": "ev", "revision": "r1", "sha256": H},
        "decoding": {"temperature": 0, "max_output_tokens": 4096, "seed": None},
        "price_snapshot": {
            "id": "ARENA-PRICE-SNAPSHOT-20261130",
            "sha256": H2,
            "captured_at": "2026-11-30T00:00:00Z",
            "basis": basis,
        },
    }


def arm(kind: str = "self_hosted", **over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": "arena-receipt.v1",
        "kind": "arm_receipt",
        "receipt_id": "arena-arm-0123456789abcdef",
        "created_at": "2026-12-01T00:00:00Z",
        "benchmark_id": "SC-1",
        "phase": "P3",
        "run_status": "EXECUTED",
        "candidate": candidate(kind),
        "conditions": conditions(),
        "corpus": {
            "manifest_id": "sc1-h2",
            "manifest_sha256": H,
            "split": "holdout",
            "holdout_state": "opened_once",
            "strata": ["R", "H"],
            "n_pages": 10,
            "n_fields": 100,
        },
        "results": {
            "pages_attempted": 10,
            "pages_with_output": 9,
            "trusted": {
                "fields_total": 100,
                "accepted_total": 80,
                "accepted_exact": 78,
                "false_accept": 2,
                "held": 20,
                "pages_trusted": 6,
            },
            "failures": {
                "operational": {"count": 1, "reasons": {"http_520": 1}},
                "semantic": {"count": 0, "reasons": {}},
            },
            "cost": {
                "usd_billed": 0.5,
                "usd_derived": 0.3,
                "usd_per_trusted_page": 0.05,
                "denominator": "pages_trusted",
                "basis": "billed",
            },
            "latency": {"p50_s": 3.5, "p95_s": 9.5},
        },
        "budget": {"envelope_id": ENV_ID, "ledger_sha256": H, "usd_spent": 0.5},
        "provenance": {
            "git_sha": "c" * 40,
            "runner_version": "same_condition/0.1",
            "raw_outputs_manifest_sha256": H,
        },
    }
    doc.update(over)
    return R.seal(doc)


def resealed(doc: dict[str, Any], mutate) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    d = copy.deepcopy(doc)
    mutate(d)
    return R.seal(d)


def test_schema_is_valid_draft_2020_12() -> None:
    Draft202012Validator.check_schema(R.load_schema())


@pytest.mark.parametrize("kind", ["self_hosted", "hosted_api"])
def test_valid_receipts_pass(kind: str) -> None:
    assert R.validate(arm(kind)) == []


@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda d: d["candidate"].update(revision=None), "revision"),
        (lambda d: d["candidate"].update(revision="main"), "alias"),
        (lambda d: d["candidate"].update(revision="abc123"), "40-64 hex"),
        (lambda d: d["candidate"].update(model_id="mistral-ocr-latest"), "alias"),
        (lambda d: d["candidate"]["runtime"].update(image_digest=None), "image_digest"),
        (lambda d: d["conditions"].pop("prompt"), "prompt"),
        (lambda d: d["conditions"]["prompt"].update(sha256="deadbeef"), "sha256"),
        (lambda d: d["conditions"].pop("schema"), "schema"),
        (lambda d: d["conditions"].pop("price_snapshot"), "price_snapshot"),
        (lambda d: d["conditions"].pop("evaluator"), "evaluator"),
        (lambda d: d["conditions"]["render"].pop("spec_sha256"), "render"),
        (lambda d: d["candidate"]["licences"].pop("hosted"), "hosted"),
        (lambda d: d["results"]["failures"].pop("semantic"), "semantic"),
    ],
)
def test_missing_or_floating_pin_is_rejected(mutate, fragment: str) -> None:  # type: ignore[no-untyped-def]
    errs = R.validate(resealed(arm(), mutate))
    assert errs and any(fragment in e for e in errs), errs


def test_hosted_requires_api_version() -> None:
    errs = R.validate(
        resealed(arm("hosted_api"), lambda d: d["candidate"].update(api_version=None))
    )
    assert errs


def test_tampered_receipt_fails_digest() -> None:
    d = arm()
    d["results"]["latency"]["p50_s"] = 1.0
    assert any("receipt_digest" in e for e in R.validate(d))


def test_floats_that_serialise_differently_across_languages_are_rejected() -> None:
    for bad in (3.0, 5e-07):
        d = resealed(arm(), lambda x, v=bad: x["results"]["latency"].update(p50_s=v))
        assert any("canonicalises differently" in e for e in R.validate(d)), bad


def test_failure_buckets_are_separate_and_must_sum() -> None:
    d = resealed(arm(), lambda x: x["results"]["failures"]["operational"].update(count=3))
    assert any("reasons must sum" in e for e in R.validate(d))


def test_arithmetic_checks() -> None:
    bad = resealed(arm(), lambda x: x["results"]["trusted"].update(false_accept=5))
    assert any("false_accept" in e for e in R.validate(bad))
    bad = resealed(arm(), lambda x: x["results"]["cost"].update(usd_per_trusted_page=9.0))
    assert any("usd_per_trusted_page" in e for e in R.validate(bad))
    bad = resealed(arm(), lambda x: x["corpus"].update(n_fields=99))
    assert any("denominator" in e for e in R.validate(bad))


def test_executed_needs_ledger_and_raw_manifest_and_dry_run_is_free() -> None:
    assert R.validate(resealed(arm(), lambda d: d["budget"].update(ledger_sha256=None)))
    assert R.validate(
        resealed(arm(), lambda d: d["provenance"].update(raw_outputs_manifest_sha256=None))
    )
    assert R.validate(
        resealed(arm(run_status="DRY_RUN"), lambda d: None)
    )  # nonzero cost on a dry run


def test_subscription_arm_cannot_claim_a_price() -> None:
    d = arm("hosted_api")
    d = resealed(
        d,
        lambda x: (
            x["candidate"].update(provider_kind="subscription"),
            x["conditions"]["price_snapshot"].update(basis="unpriced_subscription"),
        ),
    )
    assert any("cannot report a cost" in e for e in R.validate(d))


def test_replay_must_declare_legacy_unpinned_and_is_never_activation_eligible() -> None:
    d = arm(run_status="REPLAY_OF_FROZEN")
    assert any("legacy_unpinned" in e for e in R.validate(d))
    d = R.seal(
        {
            **{k: v for k, v in d.items() if k != "receipt_digest"},
            "legacy_unpinned": ["image_digest"],
        }
    )
    assert R.validate(d) == []
    blockers = R.activation_blockers(d)
    assert any("REPLAY_OF_FROZEN" in b for b in blockers) and any(
        "legacy_unpinned" in b for b in blockers
    )


def test_spent_holdout_blocks_activation() -> None:
    d = resealed(arm(), lambda x: x["corpus"].update(holdout_state="spent"))
    assert R.validate(d) == []
    assert any("spent" in b for b in R.activation_blockers(d))
    assert R.activation_blockers(arm()) == []


def bench(
    arms: list[dict[str, Any]],
    eligible: bool = True,
    key: str | None = None,
    prereg: str = "2026-11-30T00:00:00Z",
) -> dict[str, Any]:
    return R.seal(
        {
            "schema_version": "arena-receipt.v1",
            "kind": "benchmark_receipt",
            "receipt_id": "arena-bench-0123456789abcdef",
            "created_at": "2026-12-02T00:00:00Z",
            "benchmark_id": "SC-1",
            "preregistration": {"id": "prereg-sc1", "sha256": H, "frozen_at": prereg},
            "same_condition_key": key or R.same_condition_key(arms),
            "arms": [
                {"receipt_id": a["receipt_id"], "receipt_digest": a["receipt_digest"]} for a in arms
            ],
            "hypotheses": [{"id": "H1", "outcome": "inconclusive"}],
            "decision": {"activation_eligible": eligible, "reasons": [], "adr_required": False},
        }
    )


def test_benchmark_binds_arms_and_same_condition_key() -> None:
    a = arm()
    b = resealed(arm("hosted_api"), lambda d: d.update(receipt_id="arena-arm-fedcba9876543210"))
    assert R.validate_benchmark(bench([a, b]), [a, b]) == []
    other = resealed(b, lambda d: d["conditions"]["evaluator"].update(sha256=H2))
    with pytest.raises(ValueError):
        R.same_condition_key([a, other])
    assert any(
        "same_condition_key" in e for e in R.validate_benchmark(bench([a, b], key=H2), [a, b])
    )
    assert any("not supplied" in e for e in R.validate_benchmark(bench([a, b]), [a]))


def test_policy_must_be_frozen_before_the_arms_ran() -> None:
    a = arm()
    b = resealed(arm("hosted_api"), lambda d: d.update(receipt_id="arena-arm-fedcba9876543210"))
    late = bench([a, b], prereg="2026-12-01T00:00:01Z")
    assert any("frozen_at" in e for e in R.validate_benchmark(late, [a, b]))


def test_a_benchmark_never_mixes_a_subscription_arm_with_another_kind() -> None:
    api = arm("hosted_api", receipt_id="arena-arm-aaaaaaaaaaaaaaaa")
    sub = resealed(
        arm("hosted_api", receipt_id="arena-arm-bbbbbbbbbbbbbbbb"),
        lambda d: (
            d["candidate"].update(
                provider_kind="subscription", registry_id="claude_cli_subscription"
            ),
            d["conditions"]["price_snapshot"].update(basis="unpriced_subscription"),
            d["results"]["cost"].update(
                usd_per_trusted_page=None, usd_billed=None, basis="unpriced"
            ),
        ),
    )
    assert R.validate(sub) == []
    errors = R.validate_benchmark(bench([api, sub], eligible=False), [api, sub])
    assert any("different conditions" in e and "subscription" in e for e in errors)
    # two subscription arms are one kind: fine
    sub2 = resealed(sub, lambda d: d.update(receipt_id="arena-arm-cccccccccccccccc"))
    assert not any(
        "different conditions" in e
        for e in R.validate_benchmark(bench([sub, sub2], eligible=False), [sub, sub2])
    )


def test_benchmark_cannot_claim_activation_over_a_spent_holdout() -> None:
    a = resealed(arm(), lambda d: d["corpus"].update(holdout_state="spent"))
    b = resealed(
        arm("hosted_api"),
        lambda d: (
            d.update(receipt_id="arena-arm-fedcba9876543210"),
            d["corpus"].update(holdout_state="spent"),
        ),
    )
    errs = R.validate_benchmark(bench([a, b], eligible=True), [a, b])
    assert any("activation_eligible=true" in e for e in errs)
    assert R.validate_benchmark(bench([a, b], eligible=False), [a, b]) == []


# ---- ledger -----------------------------------------------------------------------------------


def test_ledger_refuses_over_cap_and_detects_tamper(tmp_path: Path) -> None:
    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV_ID, 1.0)
    lg.reserve("a", 0.6)
    lg.settle("a", 0.2)
    assert lg.committed() == pytest.approx(0.2)
    lg.reserve("b", 0.7)
    with pytest.raises(BudgetExceeded):
        lg.reserve("c", 0.2)
    assert any(e["event"] == "alert" for e in lg.events)
    text = p.read_text(encoding="utf-8").replace('"usd": 0.2', '"usd": 0.0', 1)
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="chain"):
        Ledger(p, ENV_ID, 1.0)


# ---- runner refusals ----------------------------------------------------------------------------


class Counting:
    calls = 0

    def __init__(self, plan: dict[str, Any]) -> None:
        pass

    def run(self, page_id: str) -> runner.PageResult:
        Counting.calls += 1
        return runner.PageResult(usd_actual=0.001)


def plan(**over: Any) -> dict[str, Any]:
    p = {
        "envelope_id": ENV_ID,
        "benchmark_id": "SC-1",
        "phase": "P2",
        "candidate": candidate("hosted_api"),
        "conditions": conditions(),
        "corpus": {"manifest_sha256": H, "split": "dev", "holdout_state": "not_applicable"},
        "page_ids": ["p1", "p2", "p3"],
        "per_page_usd_upper": 0.01,
    }
    p.update(over)
    return p


def envelope(tmp: Path, **over: Any) -> Path:
    e = {
        "envelope_id": ENV_ID,
        "cap_usd": 1.0,
        "benchmark_id": "SC-1",
        "phases": ["P2"],
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    e.update(over)
    f = tmp / "env.json"
    f.write_text(json.dumps(e), encoding="utf-8")
    return f


def run_exec(
    tmp: Path, p: dict[str, Any], env: dict[str, str] | None = None, **kw: Any
) -> dict[str, Any]:
    Counting.calls = 0
    return runner.execute(
        p,
        kw.pop("envelope_path", None) or envelope(tmp),
        tmp / "l.jsonl",
        environ={runner.ENV_NAME: ENV_ID} if env is None else env,
        providers=kw.pop("providers", {"hosted_api": Counting}),
        **kw,
    )


def test_dry_run_never_touches_a_provider(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(plan()), encoding="utf-8")
    Counting.calls = 0
    assert runner.main(["--plan", str(f)]) == 0
    assert '"mode": "DRY_RUN"' in capsys.readouterr().out
    assert Counting.calls == 0 and not (tmp_path / "l.jsonl").exists()


def test_cli_execute_without_env_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(plan()), encoding="utf-8")
    monkeypatch.delenv(runner.ENV_NAME, raising=False)
    assert (
        runner.main(
            [
                "--plan",
                str(f),
                "--execute",
                "--envelope",
                str(envelope(tmp_path)),
                "--ledger",
                str(tmp_path / "l.jsonl"),
            ]
        )
        == runner.EXIT_REFUSED
    )
    assert not (tmp_path / "l.jsonl").exists()


def test_an_empty_registry_means_no_adapter_can_spend(tmp_path: Path) -> None:
    with pytest.raises(runner.Refused, match="no provider adapter"):
        run_exec(tmp_path, plan(), providers={})


def test_the_default_registry_holds_exactly_the_reviewed_adapters() -> None:
    from same_condition import adapters  # registers on import

    assert set(runner.PROVIDERS) == set(adapters.FACTORIES)
    assert {"mistral_ocr_4", "gemini_4_hydrogen", "claude_sonnet_5_5"} <= set(runner.PROVIDERS)


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda p: p["candidate"].update(revision="latest"), "not pinned"),
        (lambda p: p["conditions"].pop("price_snapshot"), "not pinned"),
        (lambda p: p["corpus"].update(holdout_state="spent"), "spent"),
        (lambda p: p.update(page_ids=[]), "page_ids"),
        (lambda p: p.update(per_page_usd_upper=0), "per_page_usd_upper"),
    ],
)
def test_unpinned_or_spent_plan_never_calls_provider(tmp_path: Path, mutate, match: str) -> None:  # type: ignore[no-untyped-def]
    p = plan()
    mutate(p)
    with pytest.raises(runner.Refused, match=match):
        run_exec(tmp_path, p)
    assert Counting.calls == 0


def test_env_var_must_name_the_envelope(tmp_path: Path) -> None:
    for env in ({}, {runner.ENV_NAME: "OTHER"}):
        with pytest.raises(runner.Refused, match=runner.ENV_NAME):
            run_exec(tmp_path, plan(), env=env)
    assert Counting.calls == 0


def test_envelope_must_exist_cover_phase_and_be_unexpired(tmp_path: Path) -> None:
    with pytest.raises(runner.Refused, match="no budget envelope"):
        run_exec(tmp_path, plan(), envelope_path=tmp_path / "missing.json")
    with pytest.raises(runner.Refused, match="expired"):
        run_exec(
            tmp_path, plan(), envelope_path=envelope(tmp_path, expires_at="2020-01-01T00:00:00Z")
        )
    with pytest.raises(runner.Refused, match="cover"):
        run_exec(tmp_path, plan(), envelope_path=envelope(tmp_path, phases=["P3"]))
    with pytest.raises(runner.Refused, match="differs"):
        run_exec(tmp_path, plan(), envelope_path=envelope(tmp_path, envelope_id="X"))
    assert Counting.calls == 0


def test_worst_case_over_cap_refused_before_first_call(tmp_path: Path) -> None:
    with pytest.raises(BudgetExceeded):
        run_exec(
            tmp_path, plan(per_page_usd_upper=0.5), envelope_path=envelope(tmp_path, cap_usd=1.0)
        )
    assert Counting.calls == 0


def test_happy_path_with_a_fake_adapter_settles_actuals(tmp_path: Path) -> None:
    out = run_exec(tmp_path, plan())
    assert Counting.calls == 3 and out["pages"] == 3
    assert out["usd"] == pytest.approx(0.003)
    assert Ledger(tmp_path / "l.jsonl", ENV_ID, 1.0).committed() == pytest.approx(0.003)


def test_a_settlement_above_the_reservation_is_recorded_and_stops_the_run(tmp_path: Path) -> None:
    from same_condition.ledger import SettlementExceeded

    lg = Ledger(tmp_path / "l.jsonl", ENV_ID, 1.0)
    lg.reserve("a", 0.05)
    with pytest.raises(SettlementExceeded):
        lg.settle("a", 0.06)
    assert lg.committed() == pytest.approx(0.06)  # the spend is recorded truthfully
    assert [e["event"] for e in lg.events] == ["reserve", "overrun"]
    lg.reserve("b", 0.05)
    lg.settle("b", 0.05)  # exactly the reservation is fine
    with pytest.raises(SettlementExceeded, match="nothing was reserved"):
        lg.settle("never-reserved", 0.0)


def test_a_zero_or_negative_reservation_is_refused_unless_explicitly_free(tmp_path: Path) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV_ID, 1.0)
    for bad in (0.0, -0.1):
        with pytest.raises(BudgetExceeded, match="positive"):
            lg.reserve("a", bad)
    lg.reserve("free", 0.0, allow_zero=True)
    with pytest.raises(BudgetExceeded):
        lg.reserve("neg", -1.0, allow_zero=True)
