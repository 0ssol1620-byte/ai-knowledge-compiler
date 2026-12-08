"""The frozen RTR-12 preregistration is frozen: byte-for-byte, and its pins are the code's pins.

These tests fail when the frozen document and the shipped bytes disagree -- the one failure mode a
freeze exists to prevent (code edited after the freeze while the frozen document still claims the
old pin). A changed byte therefore needs a NEW preregistration id, not an edited file.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]  # core-rtr11
DOC = REPO / "docs/audit/ARENA_PREREG_H1H5_RTR12_FROZEN2_20261208.json"
SC = REPO / "research/model_arena_20260903/same_condition"


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _digest(paths: list[Path]) -> str:
    lines = sorted(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in paths)
    return "sha256:" + hashlib.sha256("".join(lines).encode()).hexdigest()


@pytest.fixture(scope="module")
def doc() -> dict:
    return json.loads(DOC.read_text("utf-8"))


def test_the_prereg_is_hashed_byte_for_byte_on_every_platform() -> None:
    lines = (REPO / ".gitattributes").read_text("utf-8").splitlines()
    assert "docs/audit/ARENA_PREREG_H1H5_RTR12_FROZEN2_20261208.json -text" in lines


def test_it_is_frozen_and_labelled(doc: dict) -> None:
    assert doc["status"] == "FROZEN"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", doc["frozen_at"])
    assert doc["frozen_by"].strip()
    assert doc["calibrated"] is False
    assert doc["hypotheses"][0]["margin_status"] == "UNCALIBRATED_PROPOSAL"


def test_the_runner_pin_is_the_runner(doc: dict) -> None:
    files = [SC / n for n in doc["code_pins"]["runner_files"]]
    assert _digest(files) == doc["code_pins"]["runner_code_sha256"]


def test_the_policy_and_custody_pins_are_the_files(doc: dict) -> None:
    assert _sha(SC / "policies.py") == doc["code_pins"]["policies_sha256"]
    assert _sha(SC / "custody_run.py") == doc["code_pins"]["custody_run_sha256"]


def test_the_review_receipt_pin_is_the_document(doc: dict) -> None:
    review = REPO / doc["independent_review"]["file"]
    assert _sha(review) == doc["independent_review"]["sha256"]


def test_the_scorer_bundle_pin_names_seven_flat_files(doc: dict) -> None:
    pytest.importorskip("sys")
    import sys

    from same_condition import custodian

    bundle = REPO.parent / doc["scoring"]["scorer_bundle"]["dir"]
    if not bundle.is_dir():
        pytest.skip("the custody bundle is not in this checkout (it lives beside the lanes)")
    files = sorted(p for p in bundle.iterdir() if p.is_file())
    assert [p.name for p in files] == doc["scoring"]["scorer_bundle"]["files"]
    assert custodian.scorer_digest(files) == doc["scoring"]["scorer_bundle"]["scorer_code_sha256"]
    assert all(not p.is_dir() for p in bundle.iterdir())
    assert sys.version_info >= (3, 13)


def test_the_frozen_scorer_and_normaliser_are_the_pinned_ones(doc: dict) -> None:
    from same_condition import h2_score

    assert h2_score.READER_V1_SHA256 == doc["scoring"]["reader"]["sha256"]
    assert h2_score.normaliser_pin() == doc["scoring"]["normaliser"]["sha256"]


def test_the_manifest_and_gold_hashes_are_the_files(doc: dict) -> None:
    root = REPO.parent
    m450 = root / "corpus-rtr9/degraded-h2/manifest.h2_450.json"
    if not m450.is_file():
        pytest.skip("the corpus is not beside this checkout")
    assert _sha(m450) == doc["seeds_and_corpus"]["manifest_450"]["file_sha256"]
    assert json.loads(m450.read_text("utf-8"))["manifest_sha256"] == (
        doc["seeds_and_corpus"]["manifest_450"]["manifest_sha256"]
    )
    gold = root / "corpus-rtr9/build/eg04/gold.sealed.jsonl"
    assert _sha(gold) == doc["run_artifacts"]["h2_gold_file_sha256"]  # hashed, never parsed


def test_the_budget_arithmetic_is_the_plan(doc: dict) -> None:
    b = doc["budget"]
    assert round(1.945775 + 3 * 2.020612 + 1.272238, 6) == b["pod_reservations_usd"]
    assert round(1.8 + 4.788 + 1.710037 + 4.457172 + 0.957920, 6) == b["expected_usd"]
    assert b["expected_usd"] < b["ledger_cap_usd"]
