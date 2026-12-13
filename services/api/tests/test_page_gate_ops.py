"""S1 shadow preflight: every closed default is named, no secret is shown.

The checker is the operator's proof that the environment half of shadow
entry is coherent before the flag row is flipped. These tests pin the
fail-closed reading of each setting (absent means closed, exactly as
``akc_api.settings`` defaults behave), the warning/informational checks that
must never block, and the non-disclosure contract: neither the API key nor
a tenant id may appear in any rendered output.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from akc_api.page_gate_ops import (
    CheckStatus,
    ShadowReadinessReport,
    evaluate_shadow_readiness,
    main,
)
from akc_router.page_gate import GATE_PROMPT_SHA256, GATE_RENDER_SPEC

FAKE_KEY = "unit-test-key-material-not-a-credential"
TENANT_ID = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))


def ready_env(tmp_path: Path) -> dict[str, str]:
    """A complete, coherent S1 environment rooted in ``tmp_path``."""
    return {
        "AKC_OPENGATEWAY_API_KEY": FAKE_KEY,
        "AKC_OPENGATEWAY_BASE_URL": "https://apis.opengateway.ai",
        "AKC_W36_GATE_PROMPT_SHA256": GATE_PROMPT_SHA256,
        "AKC_W36_GATE_RENDER_SPEC": GATE_RENDER_SPEC,
        "AKC_W36_PUBLIC_RECORD_TENANT_IDS": TENANT_ID,
        "AKC_W36_GATE_CAP_LEDGER_PATH": str(tmp_path / "cap-ledger.jsonl"),
        "AKC_W36_GATE_SHADOW_LOG_PATH": str(tmp_path / "shadow-log.jsonl"),
        "AKC_W36_GATE_CAP_USD_MICRO": "250000",
        "AKC_W36_GATE_REGION_KNOWN": "false",
        "AKC_W36_GATE_MODEL_REVISION": "",
    }


def check(report: ShadowReadinessReport, name: str) -> CheckStatus:
    for item in report.checks:
        if item.name == name:
            return item.status
    raise AssertionError(f"no check named {name}")


def test_all_ready(tmp_path: Path) -> None:
    report = evaluate_shadow_readiness(ready_env(tmp_path))
    assert report.ready
    assert report.blockers == ()
    # Region/revision are informational and must not block S1 entry.
    assert check(report, "gate_region_known") is CheckStatus.INFO
    assert check(report, "gate_model_revision") is CheckStatus.INFO
    # The DB flag row is a manual check, outside the verdict.
    assert any("w36_page_gate_shadow" in item for item in report.manual_checks)
    assert "ENVIRONMENT READY" in report.render()


def test_defaults_alone_are_not_ready(tmp_path: Path) -> None:
    # Every settings default is closed: an empty environment blocks on the
    # key, pin, allowlist, and both journal paths, while the defaulted
    # base URL, render spec, and cap pass.
    report = evaluate_shadow_readiness({})
    assert not report.ready
    assert {item.name for item in report.blockers} == {
        "opengateway_api_key",
        "gate_prompt_sha256",
        "public_record_tenant_ids",
        "gate_cap_ledger_path",
        "gate_shadow_log_path",
    }
    assert check(report, "opengateway_base_url") is CheckStatus.PASS
    assert check(report, "gate_render_spec") is CheckStatus.PASS
    assert check(report, "gate_cap_usd_micro") is CheckStatus.PASS


def test_missing_key_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    del env["AKC_OPENGATEWAY_API_KEY"]
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "opengateway_api_key") is CheckStatus.FAIL


def test_non_https_base_url_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_OPENGATEWAY_BASE_URL"] = "http://apis.opengateway.ai"
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "opengateway_base_url") is CheckStatus.FAIL


def test_prompt_hash_missing_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_PROMPT_SHA256"] = ""
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_prompt_sha256") is CheckStatus.FAIL


def test_prompt_hash_mismatch_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_PROMPT_SHA256"] = "0" * 64
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_prompt_sha256") is CheckStatus.FAIL


def test_render_spec_mismatch_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_RENDER_SPEC"] = "page_png_72dpi_v1"
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_render_spec") is CheckStatus.FAIL


def test_empty_allowlist_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_PUBLIC_RECORD_TENANT_IDS"] = " , "
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "public_record_tenant_ids") is CheckStatus.FAIL


def test_invalid_tenant_uuid_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_PUBLIC_RECORD_TENANT_IDS"] = f"{TENANT_ID},not-a-uuid"
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "public_record_tenant_ids") is CheckStatus.FAIL
    assert "not-a-uuid" not in report.render()


def test_missing_paths_block(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    del env["AKC_W36_GATE_CAP_LEDGER_PATH"]
    del env["AKC_W36_GATE_SHADOW_LOG_PATH"]
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_cap_ledger_path") is CheckStatus.FAIL
    assert check(report, "gate_shadow_log_path") is CheckStatus.FAIL


def test_missing_parent_directory_blocks_and_creates_nothing(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_CAP_LEDGER_PATH"] = str(tmp_path / "absent" / "cap-ledger.jsonl")
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_cap_ledger_path") is CheckStatus.FAIL
    assert not (tmp_path / "absent").exists()


def test_same_path_for_both_journals_blocks(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_SHADOW_LOG_PATH"] = env["AKC_W36_GATE_CAP_LEDGER_PATH"]
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "ledger_shadow_paths_distinct") is CheckStatus.FAIL


@pytest.mark.parametrize("cap", ["0", "-1", "10000001", "not-a-number", "2.5"])
def test_cap_out_of_range_blocks(tmp_path: Path, cap: str) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_CAP_USD_MICRO"] = cap
    report = evaluate_shadow_readiness(env)
    assert not report.ready
    assert check(report, "gate_cap_usd_micro") is CheckStatus.FAIL


def test_cap_above_s1_default_warns_but_does_not_block(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_CAP_USD_MICRO"] = "1000000"
    report = evaluate_shadow_readiness(env)
    assert report.ready
    assert check(report, "gate_cap_usd_micro") is CheckStatus.WARN


def test_model_revision_set_warns_but_does_not_block(tmp_path: Path) -> None:
    env = ready_env(tmp_path)
    env["AKC_W36_GATE_MODEL_REVISION"] = "invented-revision"
    report = evaluate_shadow_readiness(env)
    assert report.ready
    assert check(report, "gate_model_revision") is CheckStatus.WARN


def test_secret_and_tenant_id_never_rendered(tmp_path: Path) -> None:
    report = evaluate_shadow_readiness(ready_env(tmp_path))
    rendered = report.render()
    assert FAKE_KEY not in rendered
    assert TENANT_ID not in rendered
    # Count-only allowlist reporting.
    assert "1 tenant id(s)" in rendered


def test_main_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in ready_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    assert main() == 0
    out = capsys.readouterr().out
    assert "ENVIRONMENT READY" in out
    assert FAKE_KEY not in out
    assert TENANT_ID not in out

    monkeypatch.delenv("AKC_OPENGATEWAY_API_KEY")
    assert main() == 2
    assert "NOT READY" in capsys.readouterr().out
