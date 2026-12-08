"""H2 scorer (``h2-score/v1``): normaliser v2 then reader v1, and nothing else.

The custody harness never sees a field value: it hands one arm output row and one gold row to
``score`` and accepts three things back -- a failure class and two integer counts.

This module is a *contract*, not a second reader. It refuses to load unless the two frozen modules
it delegates to are the ones every RTR-10/RTR-12 receipt pins:

  * reader    ``critical_fields.py``  ``sha256:ad0426213092ae4ce1e00796c07204524442db2f1310995ea4c01ed52d98d8e3``
  * normaliser ``normalise_v2.py`` + ``normalise_v1.py`` with the arm -> profile map below;
    ``normaliser_pin()`` must be ``sha256:2df04a61af3f0f66305c4290d1a4015e1b40e250f98470fd48d8ccb74d833651``

so a bundle cannot quietly score with different bytes than the run pinned. Both modules are expected
beside this file (the custody bundle is flat); a repository checkout works too.

Why the normaliser is part of the scorer (review finding, 2026-12-08): the hybrid readers answer in
HTML tables (``<td>Net earnings</td><td>$ 332.8</td>``). Read raw, reader v1 refuses every value
after an anchor and every hybrid arm scores 0.000; RTR-10 pinned ``normalise_v2+arms`` for exactly
this reason. Scoring without it would have reported a false 0 for C0/C3/C7 on H2.

Row shapes (the real ones, not a guess -- both are fixed by the corpus builder and the runner):

    arm row   {"text": "<answer>", "arm": "<arm>"}      prepared: {"text": "<normalised>"}
              {"error": "<kind>"}                      the arm produced no page
    gold row  {"page_id": "<doc>#0", "truth": {"critical_fields": [{field_id, kind, anchor, value}]}}

Failure classes are page-level only (operational / empty output). A page whose fields are partly
wrong has NO failure class: its ``exact_fields`` carries the partial count, because the yield metric
divides exact fields by all gold fields. Classifying a wrong value as a page failure would zero
every field of that page and turn a per-field metric into a per-page one.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

SCORER_PROTOCOL = "h2-score/v1"

READER_V1_SHA256 = "sha256:ad0426213092ae4ce1e00796c07204524442db2f1310995ea4c01ed52d98d8e3"
NORMALISER_PIN = "sha256:2df04a61af3f0f66305c4290d1a4015e1b40e250f98470fd48d8ccb74d833651"
# same_condition/adapters.ARM_NORMALISER_PROVIDER, byte for byte (it is inside the normaliser pin)
ARM_PROVIDER = {
    "mistral_ocr_4": "mineru",
    "gemini_4_hydrogen": "mineru",
    "claude_sonnet_5_5": "mineru",
    "claude_cli_subscription": "mineru",
    "a0_incumbent": "mineru",
    "mineru": "mineru",
    "mineru_vlm": "mineru_vlm",
    "ovisocr3": "ovis_ocr3",
}
BUNDLE_DIR = Path(__file__).resolve().parent


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _checkout_copy(name: str) -> Path | None:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "benchmark" / "screen" / name
        if candidate.is_file():
            return candidate
    return None


def _load(name: str, package: str | None = None) -> Any:
    """Load a pinned module from beside this file (bundle) or from the checkout."""
    import importlib.util

    path = BUNDLE_DIR / name
    if not path.is_file():
        found = _checkout_copy(name)
        if found is None:
            raise ImportError(f"{name} is not beside the scorer and not in the checkout")
        path = found
    spec = importlib.util.spec_from_file_location(package or f"_pinned_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{name} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[package or f"_pinned_{path.stem}"] = module  # dataclasses needs its module
    if package:
        sys.modules[package] = module
    spec.loader.exec_module(module)
    return module


def _import_frozen() -> tuple[Any, Any]:
    """(critical_fields, normalise_v2) or ImportError when either is not the pinned byte image."""
    reader = _load("critical_fields.py")
    if _sha(Path(reader.__file__)) != READER_V1_SHA256:
        raise ImportError("critical_fields.py is not reader v1: the evaluator pin would be false")
    # normalise_v2 imports ``benchmark.screen.normalise_v1``; in a flat bundle we provide that name
    # ourselves so v2's own V1_SHA256 check runs against the bytes beside this file.
    try:
        import benchmark.screen.normalise_v1 as _probe  # noqa: F401
    except Exception:  # noqa: BLE001 - any failure means "import it from here instead"
        import types

        for name in ("benchmark", "benchmark.screen"):
            if name not in sys.modules:
                mod = types.ModuleType(name)
                mod.__path__ = []  # type: ignore[attr-defined]
                sys.modules[name] = mod
        v1 = _load("normalise_v1.py", package="benchmark.screen.normalise_v1")
        sys.modules["benchmark"].screen = sys.modules["benchmark.screen"]  # type: ignore[attr-defined]
        sys.modules["benchmark.screen"].normalise_v1 = v1  # type: ignore[attr-defined]
    normaliser = _load("normalise_v2.py")
    return reader, normaliser


READER, NORMALISER = _import_frozen()


def normaliser_pin() -> str:
    body = json.dumps({"v2": NORMALISER.MODULE_SHA256, "arms": ARM_PROVIDER}, sort_keys=True)
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


if normaliser_pin() != NORMALISER_PIN:
    raise ImportError(
        "normalise_v2.py or the arm map is not the normaliser RTR-10/RTR-12 pinned: "
        f"{normaliser_pin()} != {NORMALISER_PIN}"
    )


STRATA = ("R", "H")


def stratum_of(gold_row: dict[str, Any], page_hint: str = "") -> str:
    """R (source) or H (synthetic degradation) of one page; never pooled, never guessed silently.

    The gold builder writes ``page_id = f"{doc_id}#0"`` and the split-gold rewrite keeps the
    ``-scan_poor`` doc id, so the suffix is the stratum; an explicit ``truth.stratum`` wins.
    """
    truth = gold_row.get("truth") or {}
    value = str(truth.get("stratum") or gold_row.get("stratum") or "")
    if value in STRATA:
        return value
    hint = str(page_hint or gold_row.get("page_id") or "")
    if not hint:
        raise ValueError("a gold row with no page_id has no stratum")
    return "H" if "-scan_poor" in hint else "R"


def gold_fields(gold_row: dict[str, Any]) -> list[dict[str, Any]]:
    """The critical fields of one gold row; a shape this scorer does not know is a hard error."""
    truth = gold_row.get("truth")
    if not isinstance(truth, dict):
        raise ValueError("gold row has no truth object")
    fields = truth.get("critical_fields")
    if not isinstance(fields, list):
        raise ValueError("gold row has no truth.critical_fields list")
    return fields


def prepare(arm: str, arm_row: dict[str, Any]) -> dict[str, Any]:
    """Turn one raw arm output into the row the scorer and the policies read.

    A page the arm never produced keeps its error. Everything else is normalised with the profile
    the normaliser pin names for this arm; an unknown arm is refused rather than scored.
    """
    if "error" in arm_row:
        kind = str(arm_row.get("error"))[:60] or "unspecified"
        return {"error": kind}
    if arm not in ARM_PROVIDER:
        raise ValueError(f"no normaliser profile for arm {arm!r}")
    text = arm_row.get("text")
    if not isinstance(text, str):
        return {"text": "", "unreadable": True}
    normalised, _residual = NORMALISER.normalise(ARM_PROVIDER[arm], text)
    return {"text": normalised}


def read_fields(gold: list[dict[str, Any]], text: str) -> dict[str, Any]:
    """Read every gold field of one page out of ``text`` with reader v1.

    Returns {"fields": n, "exact": k, "present": m, "values": {field_id: canonical|None},
    "exact_ids": set}. ``read_fields`` is the single place that touches field values, and they never
    leave the custody process.
    """
    values: dict[str, Any] = {}
    exact_ids: set[str] = set()
    present = 0
    for field in gold:
        gold_value = READER.gold_value(field)  # unparseable gold: fail closed, never guess
        got = READER.value_after_anchor(field, text)
        values[str(field["field_id"])] = got
        if got is not None:
            present += 1
            if got == gold_value:
                exact_ids.add(str(field["field_id"]))
    return {
        "fields": len(gold),
        "exact": len(exact_ids),
        "present": present,
        "values": values,
        "exact_ids": exact_ids,
    }


def score(arm_row: dict[str, Any], gold_row: dict[str, Any]) -> dict[str, Any]:
    """(failure class, gold field count, exact field count) of one page for one arm."""
    gold = gold_fields(gold_row)
    total = len(gold)
    if "error" in arm_row:
        return {
            "failure_class": f"operational:{str(arm_row['error'])[:60] or 'unspecified'}",
            "gold_fields": total,
            "exact_fields": 0,
        }
    if arm_row.get("unreadable"):
        return {"failure_class": "semantic:unreadable_output", "gold_fields": total, "exact_fields": 0}
    text = arm_row.get("text")
    if not isinstance(text, str):
        return {"failure_class": "semantic:unreadable_output", "gold_fields": total, "exact_fields": 0}
    if not text.strip():
        return {"failure_class": "semantic:empty_output", "gold_fields": total, "exact_fields": 0}
    if total == 0:
        return {"failure_class": "semantic:no_gold_fields", "gold_fields": 0, "exact_fields": 0}
    got = read_fields(gold, text)
    return {"failure_class": None, "gold_fields": total, "exact_fields": got["exact"]}
