"""H2 policy replay (``h2-policies/v1``): the five policies of the preregistration, replayed.

A policy is replayed on the stored per-page matrix and never executed: every arm read every page,
and a policy only decides which arm's field values are accepted and which are held. ``replay`` gets
one gold row and *all* the arm rows of that page (normalised by ``h2_score.prepare``) and returns
integer counts per policy.

The five (``PREREGISTRATION_DRAFT_A.md`` §4, original JSON ``policy_set_frozen_on_dev2``):

  1. ``single:<arm>``        each single reader alone -- its own fields, taken as they come
  2. ``s4_recipe``           C3 mineru_vlm primary, C7 ovisocr3 peer, accept only on agreement
  3. ``api_peer``            Mistral + Gemini (D2: the two API readers), accept only on agreement
  4. ``per_class``           route each field by its kind to the dev2 leader for that kind
  5. ``expected_verified_cost`` route each page to the verifier pair with the lowest dev2 cost per
                             *verified* field, accept only on agreement

"Verification" is peer agreement: a field is accepted only when both readers produced the same
canonical value. A field the peer did not produce is held, not accepted -- that is what makes the
output "verified", and it is the conservative direction (a hold costs recall, never a false accept).

Dev2 numbers behind ``PER_CLASS`` and ``EVC_PAIR`` are in ``DEV2`` below: they were fitted on the
RTR-10 dev2 run (120 page-runs x 6 arms, in-sample by construction) and are the values frozen with
the preregistration. They are *not* H2 numbers, and the frozen document says so.
"""

from __future__ import annotations

from typing import Any

try:  # imported as part of the package (repo, tests)
    from .h2_score import gold_fields, read_fields
    from .h2_score import stratum_of as _stratum_of_gold
    _FLAT = False
except ImportError:  # run from the flat custody bundle
    from h2_score import gold_fields, read_fields  # type: ignore[no-redef]
    from h2_score import stratum_of as _stratum_of_gold  # type: ignore[no-redef]
    _FLAT = True

POLICIES_PROTOCOL = "h2-policies/v1"

S4_PRIMARY, S4_PEER = "mineru_vlm", "ovisocr3"
API_PEER = ("mistral_ocr_4", "gemini_4_hydrogen")
STRATA = ("R", "H")

# Frozen on dev2 (work/rtr12_run/dev2_matrix.json, reader v1 + normaliser v2). Fit in sample.
DEV2 = {
    "matrix_sha256": "sha256:4524fbdd1093e736a66b842dab31448453d32b3956fe7c2ee4905c5a7a348846",
    "frozen_by_fit": "research/model_arena_20260903/fit_policies.py -> work/rtr12_run/dev2_policies.json",
    "page_runs": 120,
    "in_sample": True,
    # kind -> arm, per stratum; dev2 gold holds number fields only (682 of 682), so every stratum
    # has exactly one class leader. An unseen kind falls back to the stratum's number leader.
    "per_class": {
        "R": {"number": "mistral_ocr_4", "date": "mistral_ocr_4", "identifier": "mistral_ocr_4"},
        "H": {"number": "mistral_ocr_4", "date": "mistral_ocr_4", "identifier": "mistral_ocr_4"},
    },
    # (primary, peer) per stratum: the pair with the lowest dev2 USD per accepted-exact field
    # (R 0.000461, H 0.00054; runner-up mineru_vlm+ovisocr3 at 0.000652 / 0.000789)
    "evc_pair": {"R": ("mistral_ocr_4", "ovisocr3"), "H": ("mistral_ocr_4", "ovisocr3")},
}


def _counts() -> dict[str, int]:
    return {"accepted_fields": 0, "accepted_not_exact": 0, "held_fields": 0, "trusted_pages": 0}


def _values(gold: list[dict[str, Any]], rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """arm -> {"values": {field_id: canonical|None}, "exact_ids": set, "readable": bool}."""
    out: dict[str, dict[str, Any]] = {}
    for arm, row in rows.items():
        if "error" in row or not isinstance(row.get("text"), str):
            out[arm] = {"values": {}, "exact_ids": set(), "readable": False}
            continue
        got = read_fields(gold, row["text"])
        out[arm] = {"values": got["values"], "exact_ids": got["exact_ids"], "readable": True}
    return out


def _accept_own(gold: list[dict[str, Any]], v: dict[str, Any]) -> dict[str, int]:
    c = _counts()
    n = len(gold)
    for field in gold:
        fid = str(field["field_id"])
        if fid in v["values"] and v["values"][fid] is not None:
            c["accepted_fields"] += 1
            if fid not in v["exact_ids"]:
                c["accepted_not_exact"] += 1
    c["held_fields"] = n - c["accepted_fields"]
    c["trusted_pages"] = 1 if n and c["accepted_fields"] == n and c["accepted_not_exact"] == 0 else 0
    return c


def _accept_agree(
    gold: list[dict[str, Any]], a: dict[str, Any], b: dict[str, Any], *, ordered: bool = False
) -> dict[str, int]:
    """Accept a field only when both readers produced it and their canonical values are equal."""
    c = _counts()
    n = len(gold)
    for field in gold:
        fid = str(field["field_id"])
        va = a["values"].get(fid)
        vb = b["values"].get(fid)
        if va is None or vb is None or va != vb:
            continue
        c["accepted_fields"] += 1
        if fid not in a["exact_ids"] or fid not in b["exact_ids"]:
            c["accepted_not_exact"] += 1
    c["held_fields"] = n - c["accepted_fields"]
    c["trusted_pages"] = 1 if n and c["accepted_fields"] == n and c["accepted_not_exact"] == 0 else 0
    return c


def _accept_routed(
    gold: list[dict[str, Any]], values: dict[str, dict[str, Any]], choice: dict[str, str]
) -> dict[str, int]:
    """Accept each field's value from the arm the frozen table routes that kind to."""
    c = _counts()
    n = len(gold)
    for field in gold:
        fid, kind = str(field["field_id"]), str(field.get("kind"))
        arm = choice.get(kind) or choice.get("number")
        v = values.get(arm or "")
        if v is None:
            continue
        got = v["values"].get(fid)
        if got is None:
            continue
        c["accepted_fields"] += 1
        if fid not in v["exact_ids"]:
            c["accepted_not_exact"] += 1
    c["held_fields"] = n - c["accepted_fields"]
    c["trusted_pages"] = 1 if n and c["accepted_fields"] == n and c["accepted_not_exact"] == 0 else 0
    return c


def stratum_of(gold_row: dict[str, Any], page_hint: str = "") -> str:
    return _stratum_of_gold(gold_row, page_hint)


def replay(
    gold_row: dict[str, Any],
    arm_rows: dict[str, dict[str, Any]],
    *,
    stratum: str | None = None,
) -> dict[str, dict[str, int]]:
    """Per-policy integer counts for one page. No field value leaves this function."""
    gold = gold_fields(gold_row)
    values = _values(gold, arm_rows)
    s = stratum or stratum_of(gold_row)
    out: dict[str, dict[str, int]] = {}
    for arm, v in values.items():
        out[f"single:{arm}"] = _accept_own(gold, v)
    if S4_PRIMARY in values and S4_PEER in values:
        out["s4_recipe"] = _accept_agree(gold, values[S4_PRIMARY], values[S4_PEER])
    if API_PEER[0] in values and API_PEER[1] in values:
        out["api_peer"] = _accept_agree(gold, values[API_PEER[0]], values[API_PEER[1]])
    out["per_class"] = _accept_routed(gold, values, DEV2["per_class"].get(s, {}))
    primary, peer = DEV2["evc_pair"].get(s, DEV2["evc_pair"]["R"])
    if primary in values and peer in values:
        out["expected_verified_cost"] = _accept_agree(gold, values[primary], values[peer])
    return out
