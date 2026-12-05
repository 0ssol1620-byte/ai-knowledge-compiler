"""P0 REPLAY receipts for the 2026-09 frozen Arena outputs (WO-RTR-8). Offline, no spend.

    py -3.13 -m same_condition.replay --frozen FROZEN_DIR --registry model_registry.json \\
        --git-sha <40 hex> --created-at 2026-12-06T00:00:00Z --out OUT_DIR

One ``REPLAY_OF_FROZEN`` arm receipt per frozen directory (backups and archived invalidations
skipped, and listed). The receipt is DESCRIPTIVE ONLY: it binds the frozen manifest by sha256,
counts pages and outcomes, and states in ``legacy_unpinned`` every pin the 2026-09 run did not
capture (revision, image digest, prompt, schema, normaliser, evaluator, render, price, licence
reading, failure classification). Those fields carry the fixed sentinel ``UNRECORDED_SHA`` or
the label ``legacy_unpinned``: nothing is inferred, and the registry's resolved revision (a
2026-09 snapshot of what the upstream branch pointed to, not proof of what ran) is shown in the
index only. Nothing is scored here (``trusted`` is zero over a zero-field corpus); the public
benchmark scorers stay the scorers. Such a receipt can never be activation eligible.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from . import receipt as R

SKIP_MARKERS = (".BACKUP", "_INVALIDATED")
LEGACY = "legacy_unpinned"
AXIS = {"verdict": "review_required", "register_entry_id": "legacy_replay_unreviewed"}


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def frozen_dirs(root: Path) -> tuple[list[Path], list[dict[str, str]]]:
    keep, skipped = [], []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        if any(m in d.name for m in SKIP_MARKERS):
            skipped.append({"dir": d.name, "reason": "archived backup or invalidation"})
        elif not (d / "FROZEN.json").is_file() or not (d / "manifest.jsonl").is_file():
            skipped.append({"dir": d.name, "reason": "no FROZEN.json and manifest.jsonl"})
        else:
            keep.append(d)
    return keep, skipped


def build_one(
    d: Path, registry: dict[str, Any], *, git_sha: str, created_at: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest = (d / "manifest.jsonl").read_bytes()
    frozen = json.loads((d / "FROZEN.json").read_text(encoding="utf-8"))
    rows = [json.loads(x) for x in manifest.splitlines() if x.strip()]
    status = Counter(r["status"] for r in rows)
    if set(status) - {"SUCCESS", "FAILED"}:
        raise ValueError(f"{d.name}: unknown manifest status {sorted(set(status))}")
    manifest_sha = _sha(manifest)
    if frozen.get("manifest_sha256") != manifest_sha:
        raise ValueError(f"{d.name}: manifest.jsonl does not match FROZEN.json manifest_sha256")
    if frozen.get("success_count") != status["SUCCESS"] or len(rows) != frozen.get("sample_count"):
        raise ValueError(f"{d.name}: FROZEN.json counts do not match the manifest")
    subscription = "opus" in d.name
    reg = registry.get("models", {}).get(d.name, {})
    failed = status["FAILED"]
    rev, digest = frozen.get("model_revision"), frozen.get("runtime_image_digest")
    hex_rev = isinstance(rev, str) and R.HEX_REVISION.fullmatch(rev) is not None
    sha_digest = isinstance(digest, str) and digest.startswith("sha256:") and len(digest) == 71
    legacy = sorted(
        R.LEGACY_PINS
        - ({"model_revision"} if hex_rev else set())
        - ({"image_digest"} if sha_digest else set())
    )
    doc: dict[str, Any] = {
        "schema_version": "arena-receipt.v1",
        "kind": "arm_receipt",
        "receipt_id": "arena-arm-"
        + hashlib.sha256(f"{d.name}|{manifest_sha}".encode()).hexdigest()[:16],
        "created_at": created_at,
        "benchmark_id": "SC-1-P0-REPLAY",
        "phase": "P0",
        "run_status": "REPLAY_OF_FROZEN",
        "candidate": {
            "registry_id": d.name,
            "provider_kind": "subscription" if subscription else "self_hosted",
            "model_id": str((rev if subscription and rev else None) or reg.get("repo") or d.name),
            "revision": rev if hex_rev else LEGACY,
            "api_version": None,
            "runtime": {"version": LEGACY, "image_digest": digest if sha_digest else None},
            "licences": {k: dict(AXIS) for k in ("code", "weights", "dataset", "hosted")},
        },
        "conditions": {
            "input_mode": "page_image_png",
            "render": {"spec_sha256": R.UNRECORDED_SHA},
            "prompt": {"id": LEGACY, "sha256": R.UNRECORDED_SHA},
            "schema": {"id": LEGACY, "sha256": R.UNRECORDED_SHA},
            "normaliser": {"id": LEGACY, "sha256": R.UNRECORDED_SHA},
            "evaluator": {"id": LEGACY, "revision": LEGACY, "sha256": R.UNRECORDED_SHA},
            "decoding": {"temperature": None, "max_output_tokens": None, "seed": None},
            "price_snapshot": {
                "id": LEGACY,
                "sha256": R.UNRECORDED_SHA,
                "captured_at": "2026-09-03T00:00:00Z",
                "basis": "unpriced_subscription" if subscription else "priced",
            },
        },
        "corpus": {
            "manifest_id": f"{frozen['campaign_id']}:{d.name}",
            "manifest_sha256": manifest_sha,
            "split": "replay",
            "holdout_state": "not_applicable",
            "strata": sorted({r["benchmark"] for r in rows}),
            "n_pages": len(rows),
            "n_fields": 0,
        },
        "results": {
            "pages_attempted": len(rows),
            "pages_with_output": status["SUCCESS"],
            "trusted": dict.fromkeys(
                (
                    "fields_total",
                    "accepted_total",
                    "accepted_exact",
                    "false_accept",
                    "held",
                    "pages_trusted",
                ),
                0,
            ),
            "failures": {
                "operational": {"count": 0, "reasons": {}},
                "semantic": {
                    "count": failed,
                    "reasons": {"legacy_unclassified_failure": failed} if failed else {},
                },
            },
            "cost": {
                "usd_billed": None,
                "usd_derived": 0,
                "usd_per_trusted_page": None,
                "denominator": "pages_trusted",
                "basis": "unpriced",
            },
            "latency": {"p50_s": None, "p95_s": None},
        },
        "budget": {"envelope_id": "REPLAY-NO-SPEND", "ledger_sha256": None, "usd_spent": 0},
        "provenance": {
            "git_sha": git_sha,
            "runner_version": "same_condition.replay/0.1",
            "raw_outputs_manifest_sha256": manifest_sha,
        },
        "legacy_unpinned": legacy,
    }
    doc = R.seal(doc)
    errors = R.validate(doc)
    if errors:
        raise ValueError(f"{d.name}: receipt invalid: {errors}")
    index = {
        "dir": d.name,
        "receipt_id": doc["receipt_id"],
        "receipt_digest": doc["receipt_digest"],
        "frozen_complete": frozen.get("complete"),
        "success": status["SUCCESS"],
        "failed": failed,
        "frozen_at": frozen.get("frozen_at"),
        "frozen_model_revision": frozen.get("model_revision"),
        "registry_resolved_revision_unverified": reg.get("revision"),
        "invalidated_marker": (d / "INVALIDATED.json").is_file(),
        "note": frozen.get("notes"),
    }
    return doc, index


def build_all(
    root: Path, registry: dict[str, Any], *, git_sha: str, created_at: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not R.HEX_REVISION.fullmatch(git_sha):
        raise ValueError("git_sha must be 40-64 hex")
    dirs, skipped = frozen_dirs(root)
    docs, entries = [], []
    for d in dirs:
        doc, entry = build_one(d, registry, git_sha=git_sha, created_at=created_at)
        docs.append(doc)
        entries.append(entry)
    index = {
        "kind": "replay_index",
        "descriptive_only": True,
        "statement": "REPLAY of 2026-09 frozen outputs: unpinned (legacy_unpinned), not scored, "
        "never activation eligible, no new read, no spend.",
        "receipts": entries,
        "skipped": skipped,
    }
    return docs, index


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--frozen", type=Path, required=True)
    ap.add_argument("--registry", type=Path, required=True)
    ap.add_argument("--git-sha", required=True)
    ap.add_argument("--created-at", required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    registry = json.loads(a.registry.read_text(encoding="utf-8"))
    docs, index = build_all(a.frozen, registry, git_sha=a.git_sha, created_at=a.created_at)
    a.out.mkdir(parents=True, exist_ok=True)
    for doc in docs:
        data = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        (a.out / f"{doc['candidate']['registry_id']}.arm-receipt.json").write_text(
            data, encoding="utf-8", newline="\n"
        )
    (a.out / "replay_index.json").write_text(
        json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    print(json.dumps({"receipts": len(docs), "skipped": len(index["skipped"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
