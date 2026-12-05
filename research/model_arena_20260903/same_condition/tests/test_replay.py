"""P0 REPLAY receipts for frozen outputs: descriptive only, unpinned, never eligible."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from same_condition import receipt as R
from same_condition import replay

SHA = "c" * 40
REAL = Path("D:/CodexProjects/ai-knowledge-compiler/research/model_arena_20260903/frozen_outputs")
REGISTRY = Path(__file__).resolve().parents[2] / "model_registry.json"


def make_dir(root: Path, name: str, *, failed: int = 1, **frozen: Any) -> Path:
    d = root / name
    d.mkdir(parents=True)
    rows = [
        {
            "benchmark": "olmocr" if i % 2 else "omnidoc",
            "case_key": f"k{i}",
            "status": "FAILED" if i < failed else "SUCCESS",
            "schema": "tavonel.arena.frozen_manifest_entry.v1",
        }
        for i in range(6)
    ]
    data = ("\n".join(json.dumps(r) for r in rows) + "\n").encode()
    (d / "manifest.jsonl").write_bytes(data)
    doc = {
        "campaign_id": "C-TEST",
        "complete": True,
        "frozen_at": "2026-09-04T00:00:00Z",
        "manifest_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        "model_revision": None,
        "image_digest": None,
        "sample_count": 6,
        "success_count": 6 - failed,
        **frozen,
    }
    (d / "FROZEN.json").write_text(json.dumps(doc), encoding="utf-8")
    return d


@pytest.fixture
def frozen(tmp_path: Path) -> Path:
    root = tmp_path / "frozen"
    make_dir(root, "mineru_vlm")
    make_dir(root, "opus5_subscription", model_revision="claude-opus-5")
    make_dir(root, "glm_ocr", model_revision="a" * 40)
    make_dir(root, "mineru_vlm.BACKUP_before_x")
    (root / "stray").mkdir()
    return root


def build(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return replay.build_all(root, {"models": {}}, git_sha=SHA, created_at="2026-12-06T00:00:00Z")


def test_one_valid_replay_receipt_per_frozen_directory_and_the_rest_is_listed(
    frozen: Path,
) -> None:
    docs, index = build(frozen)
    assert [d["candidate"]["registry_id"] for d in docs] == [
        "glm_ocr",
        "mineru_vlm",
        "opus5_subscription",
    ]
    assert all(R.validate(d) == [] and d["run_status"] == "REPLAY_OF_FROZEN" for d in docs)
    assert {s["dir"] for s in index["skipped"]} == {"mineru_vlm.BACKUP_before_x", "stray"}
    assert index["descriptive_only"] is True


def test_every_unrecorded_pin_is_named_and_a_recorded_one_is_not(frozen: Path) -> None:
    by_id = {d["candidate"]["registry_id"]: d for d in build(frozen)[0]}
    assert "model_revision" in by_id["mineru_vlm"]["legacy_unpinned"]
    assert "model_revision" not in by_id["glm_ocr"]["legacy_unpinned"]  # a 40-hex one was frozen
    assert by_id["glm_ocr"]["candidate"]["revision"] == "a" * 40
    assert {"prompt", "evaluator", "normaliser", "price_snapshot"} <= set(
        by_id["mineru_vlm"]["legacy_unpinned"]
    )
    assert by_id["mineru_vlm"]["conditions"]["prompt"]["sha256"] == R.UNRECORDED_SHA
    assert by_id["opus5_subscription"]["candidate"]["provider_kind"] == "subscription"
    assert by_id["opus5_subscription"]["candidate"]["model_id"] == "claude-opus-5"


def test_a_replay_is_descriptive_not_scored_and_never_activation_eligible(frozen: Path) -> None:
    doc = build(frozen)[0][0]
    blockers = R.activation_blockers(doc)
    assert any("REPLAY_OF_FROZEN" in b for b in blockers)
    assert any("legacy_unpinned" in b for b in blockers)
    res = doc["results"]
    assert all(v == 0 for v in res["trusted"].values()) and doc["corpus"]["n_fields"] == 0
    assert res["cost"]["usd_per_trusted_page"] is None and res["cost"]["basis"] == "unpriced"
    assert res["pages_attempted"] == 6 and res["pages_with_output"] == 5
    assert res["failures"]["operational"]["count"] == 0  # classification not recorded: not guessed
    assert res["failures"]["semantic"]["reasons"] == {"legacy_unclassified_failure": 1}
    assert doc["budget"]["usd_spent"] == 0 and doc["budget"]["ledger_sha256"] is None


def test_the_same_inputs_give_the_same_digest(frozen: Path) -> None:
    assert [d["receipt_digest"] for d in build(frozen)[0]] == [
        d["receipt_digest"] for d in build(frozen)[0]
    ]


def test_a_manifest_that_is_not_the_frozen_one_is_refused(frozen: Path) -> None:
    (frozen / "mineru_vlm" / "manifest.jsonl").write_bytes(
        b'{"status":"SUCCESS","benchmark":"x"}\n'
    )
    with pytest.raises(ValueError, match=r"does not match FROZEN.json"):
        build(frozen)


def test_counts_that_disagree_with_the_manifest_are_refused(tmp_path: Path) -> None:
    make_dir(tmp_path, "m", success_count=99)
    with pytest.raises(ValueError, match="counts"):
        build(tmp_path)


def test_an_unknown_status_is_refused(tmp_path: Path) -> None:
    d = make_dir(tmp_path, "m")
    rows = [{"benchmark": "x", "status": "PENDING"}] * 6
    data = ("\n".join(json.dumps(r) for r in rows) + "\n").encode()
    (d / "manifest.jsonl").write_bytes(data)
    f = json.loads((d / "FROZEN.json").read_text("utf-8"))
    f["manifest_sha256"] = "sha256:" + hashlib.sha256(data).hexdigest()
    (d / "FROZEN.json").write_text(json.dumps(f), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown manifest status"):
        build(tmp_path)


def test_a_bad_git_sha_is_refused(frozen: Path) -> None:
    with pytest.raises(ValueError, match="git_sha"):
        replay.build_all(frozen, {}, git_sha="main", created_at="2026-12-06T00:00:00Z")


# ---- the validator's legacy rules ---------------------------------------------------------


def replayed(frozen: Path) -> dict[str, Any]:
    return next(d for d in build(frozen)[0] if d["candidate"]["registry_id"] == "mineru_vlm")


def resealed(doc: dict[str, Any], mutate: Any) -> dict[str, Any]:
    d = copy.deepcopy(doc)
    mutate(d)
    return R.seal(d)


def test_a_missing_pin_that_is_not_listed_is_still_an_error(frozen: Path) -> None:
    doc = resealed(
        replayed(frozen),
        lambda d: d.update(
            legacy_unpinned=[x for x in d["legacy_unpinned"] if x != "model_revision"]
        ),
    )
    assert any("40-64 hex" in e for e in R.validate(doc))
    doc = resealed(
        replayed(frozen),
        lambda d: d.update(
            legacy_unpinned=[x for x in d["legacy_unpinned"] if x != "image_digest"]
        ),
    )
    assert any("image_digest" in e for e in R.validate(doc))


def test_the_legacy_relaxation_exists_only_on_replay_receipts(frozen: Path) -> None:
    doc = resealed(replayed(frozen), lambda d: d.update(run_status="DRY_RUN"))
    errors = R.validate(doc)
    assert any("40-64 hex" in e for e in errors)
    assert any("sentinel" in e for e in errors)


def test_an_unknown_legacy_pin_name_is_refused(frozen: Path) -> None:
    doc = resealed(replayed(frozen), lambda d: d["legacy_unpinned"].append("anything"))
    assert any("unknown pin" in e for e in R.validate(doc))


def test_an_alias_is_still_an_alias_on_a_replay(frozen: Path) -> None:
    doc = resealed(replayed(frozen), lambda d: d["candidate"].update(revision="latest"))
    assert any("alias" in e for e in R.validate(doc))


@pytest.mark.skipif(
    not (REAL.is_dir() and REGISTRY.is_file()), reason="frozen outputs not on this PC"
)
def test_the_real_2026_09_frozen_outputs_replay_cleanly() -> None:
    docs, index = replay.build_all(
        REAL,
        json.loads(REGISTRY.read_text("utf-8")),
        git_sha=SHA,
        created_at="2026-12-06T00:00:00Z",
    )
    assert len(docs) == 14 and all(R.validate(d) == [] for d in docs)
    assert len(index["skipped"]) == 6


def test_a_replay_arm_never_yields_a_same_condition_key(frozen: Path) -> None:
    a = replayed(frozen)
    with pytest.raises(ValueError, match="REPLAY_OF_FROZEN"):
        R.same_condition_key([a, a])
    b = resealed(a, lambda d: d.update(receipt_id="arena-arm-bbbbbbbbbbbbbbbb"))
    errs = _bench_errors([a, b])
    assert any("REPLAY_OF_FROZEN" in e for e in errs), errs


def _bench_errors(arms: list[dict[str, Any]]) -> list[str]:
    H = "sha256:" + "a" * 64
    bench = R.seal(
        {
            "schema_version": "arena-receipt.v1",
            "kind": "benchmark_receipt",
            "receipt_id": "arena-bench-0123456789abcdef",
            "created_at": "2026-12-02T00:00:00Z",
            "benchmark_id": "SC-1",
            "preregistration": {
                "id": "prereg-sc1",
                "sha256": H,
                "frozen_at": "2026-11-30T00:00:00Z",
            },
            "same_condition_key": "sha256:" + "1" * 64,
            "arms": [
                {"receipt_id": x["receipt_id"], "receipt_digest": x["receipt_digest"]} for x in arms
            ],
            "hypotheses": [{"id": "H1", "outcome": "inconclusive"}],
            "decision": {"activation_eligible": False, "reasons": [], "adr_required": False},
        }
    )
    return R.validate_benchmark(bench, arms)
