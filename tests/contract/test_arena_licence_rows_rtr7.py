"""WO-RTR-7: Arena SC-1 licence rows keep four axes apart and clear nothing for production."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_AXES = ("code", "weights", "dataset", "hosted")
_VERDICTS = {"cleared_evaluation_only", "review_required", "not_applicable", "blocked"}
_DECIDING = {"model": "weights", "hosted": "hosted", "tool": "code"}
_ROWS = ("model_ovisocr3", "hosted_google_gemini", "hosted_anthropic_claude", "tool_rapidocr_3_9_2")
_SECRET = re.compile(r"sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|hf_[A-Za-z0-9]{20,}")


def _load(relative: str) -> dict[str, Any]:
    text = (_ROOT / relative).read_text(encoding="utf-8")
    assert not _SECRET.search(text), f"{relative} looks like it holds a secret value"
    value = yaml.safe_load(text)
    assert isinstance(value, dict)
    return value


def _rows() -> dict[str, dict[str, Any]]:
    rows = {r["id"]: r for r in _load("docs/ip/TECHNOLOGY_INTAKE_REGISTER.yaml")["arena_intake"]}
    assert set(_ROWS) <= set(rows)
    return {rid: rows[rid] for rid in _ROWS}


def test_every_row_states_four_axes_separately_and_clears_no_production() -> None:
    for rid, row in _rows().items():
        assert set(row["axes"]) == set(_AXES), rid
        for axis in _AXES:
            assert row["axes"][axis]["verdict"] in _VERDICTS, f"{rid}.{axis}"
            assert row["axes"][axis]["basis"].strip(), f"{rid}.{axis}"
        assert row["deciding_axis"] == _DECIDING[row["kind"]], rid
        assert row["status"] in {"EVALUATION_ONLY", "HELD"}, rid
        assert row["classification"] != "RED", rid
        assert row["not_cleared"].strip(), rid
        assert "production" in row["not_cleared"].lower(), rid
        if row["status"] == "HELD":
            assert row["held_reason"].strip(), rid
        else:
            assert row["axes"][row["deciding_axis"]]["verdict"] == "cleared_evaluation_only", rid
        # A cleared axis rests on captured bytes of that axis.
        axes_with_bytes = {row["deciding_axis"]} | {s["axis"] for s in row["other_snapshots"]}
        for axis in _AXES:
            if row["axes"][axis]["verdict"] == "cleared_evaluation_only":
                assert axis in axes_with_bytes, f"{rid}.{axis} cleared without a snapshot"
        for snap in [row, *row["other_snapshots"]]:
            digest = snap.get("snapshot_sha256", snap.get("sha256"))
            assert re.fullmatch(r"[0-9a-f]{64}", digest), rid


def test_rows_bind_registry_rows_with_matching_snapshot_and_zero_traffic() -> None:
    releases = {r["provider_key"]: r for r in _load("infra/model-registry/models.yaml")["releases"]}
    for rid, row in _rows().items():
        key = row["registry_provider_key"]
        if key is None:
            assert rid == "tool_rapidocr_3_9_2"  # not a routable model: no registry row by design
            continue
        release = releases[key]
        assert release["licenses"]["license_snapshot_sha256"] == "sha256:" + row["snapshot_sha256"]
        assert release["rollout"]["traffic_percent"] == 0, key
        assert release["internal_validation"]["status"] not in {
            "champion",
            "canary",
            "fallback",
            "shadow",
        }
        if row["kind"] == "hosted":
            model_id = release["provider_model_id"]
            assert model_id == row["provider_model_id"], key
            assert "latest" not in model_id, f"{key} pins an alias"
            assert release["upstream_revision"] is None, key
        else:
            assert release["upstream_revision"] == row["upstream_revision"], key


def test_d2_is_recorded_as_a_reading_not_a_clearance() -> None:
    (d2,) = [
        r
        for r in _load("docs/ip/TECHNOLOGY_INTAKE_REGISTER.yaml")["founder_licence_readings"]
        if r["id"] == "D2"
    ]
    assert "public-record" in d2["reading"].lower()
    assert "paid, no-training" in d2["reading"]
    assert "not legal review" in d2["nature"].lower()
    assert "not freedom to operate" in d2["nature"].lower()
    assert d2["conditions"] and d2["does_not_say"] and d2["human_reading_points"] and d2["rollback"]


def test_credentials_appear_by_name_only() -> None:
    releases = {r["provider_key"]: r for r in _load("infra/model-registry/models.yaml")["releases"]}
    assert releases["gemini_4_hydrogen"]["credential_env_name"] == "GEMINI_API_KEY"
    assert releases["claude_sonnet_5_5"]["credential_env_name"] == "ANTHROPIC_API_KEY"
