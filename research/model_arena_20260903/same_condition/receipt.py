"""Arena receipt validator (WO-ARENA-1). Offline, deterministic, stdlib + jsonschema.

A receipt without exact pins is rejected: the capability does not exist.
``validate`` returns a sorted list of errors; empty means valid.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

SCHEMA_PATH = (
    Path(__file__).resolve().parents[3] / "docs" / "contracts" / "arena-receipt.v1.schema.json"
)
HEX_REVISION = re.compile(r"^[0-9a-f]{40,64}$")
# Aliases name a moving target; a receipt pinned to one pins nothing.
ALIAS = re.compile(
    r"(^|[-_.:@/])(latest|stable|main|master|head|default|current)($|[-_.:@/])", re.I
)


def load_schema() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema


def canonical(doc: dict[str, Any]) -> bytes:
    body = {k: v for k, v in doc.items() if k != "receipt_digest"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def digest(doc: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical(doc)).hexdigest()


def seal(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with receipt_digest set. Does not validate."""
    out = dict(doc)
    out["receipt_digest"] = digest(out)
    return out


def same_condition_key(arms: list[dict[str, Any]]) -> str:
    parts = []
    for a in arms:
        c = a["conditions"]
        parts.append(
            [
                a["corpus"]["manifest_sha256"],
                c["schema"]["sha256"],
                c["normaliser"]["sha256"],
                c["evaluator"]["sha256"],
                (c.get("render") or {}).get("spec_sha256"),
            ]
        )
    if any(a.get("run_status") == "REPLAY_OF_FROZEN" for a in arms):
        raise ValueError("a REPLAY_OF_FROZEN arm is never part of a same-condition comparison")
    uniq = {json.dumps(p) for p in parts}
    if len(uniq) != 1:
        raise ValueError("arms do not share one condition tuple")
    return "sha256:" + hashlib.sha256(uniq.pop().encode()).hexdigest()


# A REPLAY_OF_FROZEN receipt describes a run that did not capture every pin. It may name those
# pins in ``legacy_unpinned`` and write this sentinel where the schema wants a digest; nothing
# else may carry it, and such a receipt is never activation-eligible.
UNRECORDED_SHA = "sha256:" + "0" * 64
LEGACY_PINS = frozenset(
    {
        "model_revision",
        "image_digest",
        "render",
        "prompt",
        "schema",
        "normaliser",
        "evaluator",
        "input_mode",
        "price_snapshot",
        "licences",
        "failure_classification",
    }
)


def pin_errors(
    cand: dict[str, Any], cond: dict[str, Any], legacy: frozenset[str] = frozenset()
) -> list[str]:
    """Pins a run must carry before it may execute or be receipted. ``legacy`` (REPLAY only)
    names the pins the original run did not capture; those, and only those, are not demanded."""
    e: list[str] = []
    kind, rev, rt = cand["provider_kind"], cand["revision"], cand["runtime"]
    if ALIAS.search(rev) or ALIAS.search(cand["model_id"]):
        e.append("model id or revision is an alias, not a pin")
    if kind == "self_hosted":
        if not HEX_REVISION.fullmatch(rev) and "model_revision" not in legacy:
            e.append("self_hosted revision must be 40-64 hex")
        if rt["image_digest"] is None and "image_digest" not in legacy:
            e.append("self_hosted requires runtime.image_digest")
    if kind == "hosted_api" and not cand.get("api_version"):
        e.append("hosted_api requires api_version")
    if (
        cond["input_mode"] == "page_image_png"
        and not (cond.get("render") or {}).get("spec_sha256")
        and "render" not in legacy
    ):
        e.append("page-image input requires conditions.render.spec_sha256")
    basis = cond["price_snapshot"]["basis"]
    if kind == "subscription" and basis != "unpriced_subscription":
        e.append("subscription arm must declare price basis unpriced_subscription")
    return e


def float_errors(node: Any, path: str = "") -> list[str]:
    """Python and JS serialise 1.0 / 5e-07 differently, which would break a cross-repo digest."""
    if isinstance(node, float):
        text = repr(node)
        if node.is_integer() or "e" in text or "E" in text:
            return [
                f"{path or '<root>'}: float {text} canonicalises differently in Python and JS "
                "(write integers as integers; no exponent form)"
            ]
    elif isinstance(node, dict):
        return [e for k, v in node.items() for e in float_errors(v, f"{path}/{k}")]
    elif isinstance(node, list):
        return [e for i, v in enumerate(node) for e in float_errors(v, f"{path}/{i}")]
    return []


def _arm_semantics(doc: dict[str, Any]) -> list[str]:
    cand, cond, corp, res = doc["candidate"], doc["conditions"], doc["corpus"], doc["results"]
    replay = doc["run_status"] == "REPLAY_OF_FROZEN"
    legacy = frozenset(doc.get("legacy_unpinned", [])) if replay else frozenset()
    e = pin_errors(cand, cond, legacy)
    if replay and not legacy <= LEGACY_PINS:
        e.append("legacy_unpinned names an unknown pin: " + ",".join(sorted(legacy - LEGACY_PINS)))
    if UNRECORDED_SHA in json.dumps(cond) and not replay:
        e.append("the unrecorded-pin sentinel is only allowed on a REPLAY_OF_FROZEN receipt")
    basis = cond["price_snapshot"]["basis"]
    if basis == "unpriced_subscription" and res["cost"]["usd_per_trusted_page"] is not None:
        e.append("an unpriced arm cannot report a cost per trusted page")
    if doc["run_status"] == "EXECUTED" and (doc["budget"]["ledger_sha256"] is None):
        e.append("EXECUTED receipt requires budget.ledger_sha256")
    if doc["run_status"] == "EXECUTED" and doc["provenance"]["raw_outputs_manifest_sha256"] is None:
        e.append("EXECUTED receipt requires raw_outputs_manifest_sha256 (raw output is preserved)")
    if doc["run_status"] == "DRY_RUN" and (
        res["cost"]["usd_derived"] != 0 or doc["budget"]["usd_spent"] != 0
    ):
        e.append("DRY_RUN must record zero cost")
    if doc["run_status"] == "REPLAY_OF_FROZEN" and "legacy_unpinned" not in doc:
        e.append("REPLAY_OF_FROZEN must list legacy_unpinned (possibly empty)")
    t, f = res["trusted"], res["failures"]
    if t["accepted_exact"] > t["accepted_total"] or t["accepted_total"] > t["fields_total"]:
        e.append("trusted counts violate exact <= accepted <= fields_total")
    if t["false_accept"] != t["accepted_total"] - t["accepted_exact"]:
        e.append("false_accept must equal accepted_total - accepted_exact")
    if t["accepted_total"] + t["held"] > t["fields_total"]:
        e.append("accepted + held exceeds fields_total")
    if t["fields_total"] != corp["n_fields"] and doc["run_status"] != "DRY_RUN":
        e.append(
            "results.trusted.fields_total must equal corpus.n_fields (denominator is the corpus)"
        )
    if (
        res["pages_with_output"] > res["pages_attempted"]
        or res["pages_attempted"] > corp["n_pages"]
    ):
        e.append("page counts inconsistent")
    for name in ("operational", "semantic"):
        b = f[name]
        if sum(b["reasons"].values()) != b["count"]:
            e.append(f"failures.{name}: reasons must sum to count")
    c = res["cost"]
    if c["usd_per_trusted_page"] is not None:
        if t["pages_trusted"] == 0:
            e.append("cost per trusted page reported with zero trusted pages")
        elif abs(c["usd_per_trusted_page"] - c["usd_derived"] / t["pages_trusted"]) > 1e-6:
            e.append("usd_per_trusted_page != usd_derived / pages_trusted")
    if c["basis"] == "billed" and c["usd_billed"] is None:
        e.append("cost basis billed requires usd_billed")
    if corp["split"] == "holdout" and corp["holdout_state"] == "not_applicable":
        e.append("holdout split must declare holdout_state")
    return e


def activation_blockers(doc: dict[str, Any]) -> list[str]:
    """Why an arm receipt may not support router activation. Empty = eligible."""
    b: list[str] = []
    if doc["run_status"] != "EXECUTED":
        b.append(f"run_status {doc['run_status']} is not EXECUTED")
    if doc.get("legacy_unpinned"):
        b.append("legacy_unpinned pins: " + ",".join(doc["legacy_unpinned"]))
    corp = doc["corpus"]
    if corp["split"] != "holdout":
        b.append("not measured on a holdout")
    if corp["holdout_state"] == "spent":
        b.append("holdout already spent: a policy revised after seeing it needs a new holdout")
    ax = doc["candidate"]["licences"]
    if doc["candidate"]["provider_kind"] != "native" and not any(
        ax[k]["verdict"] == "cleared_evaluation_only" for k in ("weights", "hosted", "code")
    ):
        b.append("no licence axis cleared")
    if doc["conditions"]["price_snapshot"]["basis"] == "unpriced_subscription":
        b.append("unpriced arm: cost not comparable")
    return b


def validate(doc: dict[str, Any]) -> list[str]:
    full = load_schema()
    kind = doc.get("kind") if isinstance(doc, dict) else None
    if kind not in ("arm_receipt", "benchmark_receipt"):
        return ["kind must be arm_receipt or benchmark_receipt"]
    # Dispatch on kind: a oneOf would answer "not valid under any schema" and hide the pin.
    sub = {"$schema": full["$schema"], "$defs": full["$defs"], "$ref": f"#/$defs/{kind}"}
    errors = [
        f"{'/'.join(map(str, x.absolute_path)) or '<root>'}: {x.message[:200]}"
        for x in Draft202012Validator(sub).iter_errors(doc)
    ]
    if errors:
        return sorted(errors)  # structural failure: semantic checks assume the shape
    if doc.get("receipt_digest") != digest(doc):
        errors.append("receipt_digest does not match canonical content")
    errors += float_errors(doc)
    if doc["kind"] == "arm_receipt":
        errors += _arm_semantics(doc)
    return sorted(errors)


def validate_benchmark(bench: dict[str, Any], arms: list[dict[str, Any]]) -> list[str]:
    """Benchmark receipt + the arm receipts it names. Arms are validated too."""
    errors = validate(bench)
    if errors:
        return errors
    by_id = {a.get("receipt_id"): a for a in arms}
    for ref in bench["arms"]:
        arm = by_id.get(ref["receipt_id"])
        if arm is None:
            errors.append(f"arm {ref['receipt_id']} not supplied")
            continue
        if arm.get("receipt_digest") != ref["receipt_digest"]:
            errors.append(f"arm {ref['receipt_id']} digest differs from the benchmark's reference")
        errors += [f"arm {ref['receipt_id']}: {x}" for x in validate(arm)]
    present = [by_id[r["receipt_id"]] for r in bench["arms"] if r["receipt_id"] in by_id]
    frozen = bench["preregistration"]["frozen_at"]
    if any(a["created_at"] <= frozen for a in present):
        errors.append(
            "preregistration.frozen_at must precede every arm receipt (frozen before the run)"
        )
    if any(a.get("run_status") == "REPLAY_OF_FROZEN" for a in present):
        errors.append("a REPLAY_OF_FROZEN arm cannot be in a benchmark receipt (not comparable)")
        return errors
    kinds = {a["candidate"]["provider_kind"] == "subscription" for a in present}
    if len(kinds) > 1:
        errors.append(
            "a subscription arm and a non-subscription arm are different conditions "
            "(transport, system prompt, no sampling control, unbilled cost): "
            "separate benchmark receipts"
        )
    if present and not errors:
        try:
            if same_condition_key(present) != bench["same_condition_key"]:
                errors.append("same_condition_key does not match the arms")
        except ValueError as exc:
            errors.append(str(exc))
        if bench["decision"]["activation_eligible"]:
            blockers = [x for a in present for x in activation_blockers(a)]
            if blockers:
                errors.append(
                    "activation_eligible=true but arms are blocked: "
                    + "; ".join(sorted(set(blockers)))
                )
    return sorted(errors)
