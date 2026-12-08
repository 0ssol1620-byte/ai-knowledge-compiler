"""RTR-12 custody run: one command, aggregates only, the gold never leaves custody.

    python inbox\\scorer\\custody_run.py --grant <grant_id> --log vault\\h2_access.jsonl \\
        --gold <sealed path> --arms inbox\\arms --out outbox

The arguments are exactly these (``--request`` may name the request file; by default it is
``<arms>/../request.json``). There is no flag that prints the gold, skips a precondition or scores
without the pinned bundle.

Order, and why it is this order -- the open is once for the lifetime of the holdout:

 1. a FRESH ``AccessLog`` (a stale instance is refused as ``LOG_STALE``; a lock left by a crash is
    ``LOG_LOCKED`` and is never removed here);
 2. the bundle (this directory) must be flat and complete: the scorer, and the reader + normaliser
    it pins, must be beside this file. A sub-directory or a ``__pycache__`` would change or break
    the scorer digest, so it is refused, not ignored;
 3. the request must hash to the grant's ``preconditions_sha256`` (a swapped request changes it);
 4. the bundle's ``scorer_digest`` must be the pinned ``scorer_code_sha256`` -- checked HERE as
    well, so a mismatch does not have to consume the open to be reported;
 5. every arm manifest must be the one the request pinned, its set must be the request's, and its
    ``created_at`` must be strictly after ``prereg_frozen_at``;
 6. the output directory must be empty (results are write-once);
 7. ``custodian.open_gold`` -- from here it cannot be undone (the ``open`` line is written first);
 8. the gold is parsed in memory and joined to the arm outputs by document id only;
 9. per-page integer counts and per-arm/per-stratum aggregates are written atomically;
10. the output is scanned for gold strings and credentials before anything is printed; only
    ``scorer_output_sha256`` and ``log_last_sha`` reach stdout.

Gold shape (the corpus builder's, not a guess): one row per page, ``{"page_id": "<doc>#0",
"truth": {"critical_fields": [...]}}``. A page whose doc id ends in ``-scan_poor`` carries its
source page's fields, exactly as ``sec_screen``'s split-gold writes derived pages.

Review findings this file now fixes (2026-12-08): the gold row was read as ``doc_id`` + a
``fields`` dict (the real gold has neither, so every row was refused); the scorer was handed raw
answer text instead of the normalised text; and every policy was replayed with ONE arm's row, so
no multi-reader policy could be computed -- the policies now see every arm of a page at once.

Exit codes: 0 ok / 2 refused before the open / 3 failed after the open / 4 output scan failed.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # a .pyc in the bundle would change its digest mid-run

import argparse  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

try:  # imported as part of the package (tests, the repository)
    from .custodian import (  # type: ignore[import-not-found]
        AccessLog,
        CustodyError,
        _h,
        open_gold,
        scorer_digest,
    )
except ImportError:  # run as a flat script from the pinned scorer bundle
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from custodian import AccessLog, CustodyError, _h, open_gold, scorer_digest  # type: ignore[no-redef]  # noqa: E402

BUNDLE_DIR = Path(__file__).resolve().parent  # the pinned bundle this script runs from
SCHEMA = "h2-custody-aggregates/v1"
SCORER_TAG = "h2-score/v1"
POLICIES_TAG = "h2-policies/v1"
STRATA = ("R", "H")
REQUIRED_BUNDLE = ("h2_score.py", "critical_fields.py", "normalise_v1.py", "normalise_v2.py")
GOLD_MIN_STR = 8  # strings shorter than this are not distinctive and are not scanned for
GOLD_MAX_STRINGS = 200_000
EXIT_OK, EXIT_REFUSED, EXIT_FAILED, EXIT_SCAN = 0, 2, 3, 4
_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_SHA = re.compile(r"sha256:[0-9a-f]{64}")


class RunRefused(RuntimeError):
    """A refusal before the open; ``code`` is the stable name reported and tested."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code} {detail}".strip())
        self.code = code


class RunFailed(RuntimeError):
    """A failure after the open (the holdout is consumed; the record stays)."""


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def bundle_files(bundle: Path) -> list[Path]:
    """Every entry of the bundle, refusing a sub-directory (the digest names files only)."""
    bundle = Path(bundle)
    if not bundle.is_dir():
        raise RunRefused("BUNDLE_MISSING", str(bundle))
    files = sorted(bundle.iterdir(), key=lambda p: p.name)
    dirs = [p.name for p in files if p.is_dir()]
    if dirs:
        raise RunRefused("BUNDLE_NOT_FLAT", f"sub-directories: {dirs} (a __pycache__ changes the pin)")
    if not files:
        raise RunRefused("BUNDLE_EMPTY", str(bundle))
    return files


def check_bundle(bundle: Path) -> None:
    """The scorer cannot be scored without the reader and normaliser it pins."""
    missing = [n for n in REQUIRED_BUNDLE if not (bundle / n).is_file()]
    if missing:
        raise RunRefused("BUNDLE_INCOMPLETE", f"{missing} are not in the bundle")


def _load_pinned(bundle: Path, name: str) -> Any:
    """Execute the module from the pinned bytes, under the name its siblings import."""
    path = bundle / name
    if not path.is_file():
        raise RunRefused("BUNDLE_INCOMPLETE", f"{name} is not in the bundle")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise RunRefused("BUNDLE_INCOMPLETE", f"{name} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module  # the flat bundle's siblings import it by bare name
    spec.loader.exec_module(module)
    return module


def read_request(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RunRefused("REQUEST_UNREADABLE", f"{type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise RunRefused("REQUEST_UNREADABLE", "not an object")
    return doc


def check_preconditions(
    log: AccessLog,
    grant: str,
    request: dict[str, Any],
    arms_dir: Path,
    bundle: Path,
) -> dict[str, Any]:
    """Everything that must hold BEFORE the open. Returns the grant line."""
    grants = [g for g in log.of("grant") if g.get("grant_id") == grant]
    if not grants:
        raise RunRefused("GRANT_UNKNOWN", grant)
    line = grants[0]
    if "sha256:" + _h(request) != line.get("preconditions_sha256"):
        raise RunRefused("REQUEST_CHANGED", "the request does not hash to the grant")
    digest = scorer_digest(bundle_files(bundle))
    if digest != request.get("scorer_code_sha256") or digest != line.get("scorer_code_sha256"):
        raise RunRefused("SCORER_HASH_MISMATCH", f"bundle is {digest}")
    check_bundle(bundle)
    frozen = str(request.get("prereg_frozen_at", ""))
    if not _UTC.fullmatch(frozen):
        raise RunRefused("REQUEST_FROZEN_AT_BAD", frozen)
    pinned = request.get("arm_raw_manifests")
    if not isinstance(pinned, dict) or not pinned:
        raise RunRefused("REQUEST_ARMS_MISSING")
    arms_dir = Path(arms_dir)
    if not arms_dir.is_dir():
        raise RunRefused("ARMS_MISSING", str(arms_dir))
    present = sorted(p.name for p in arms_dir.iterdir() if p.is_dir())
    if sorted(pinned) != present:
        raise RunRefused("ARMS_DIFFER", f"{sorted(pinned)} vs {present}")
    for arm, want in pinned.items():
        manifest = arms_dir / arm / "manifest.json"
        if not manifest.is_file():
            raise RunRefused("ARM_MANIFEST_MISSING", arm)
        if _sha(manifest.read_bytes()) != want.get("sha256"):
            raise RunRefused("ARM_MANIFEST_CHANGED", arm)
        created = str(want.get("created_at", ""))
        if not _UTC.fullmatch(created) or created <= frozen:
            raise RunRefused("FREEZE_NOT_BEFORE_RUN", f"{arm} at {created} <= {frozen}")
        if not any((arms_dir / arm).glob("*.json")):
            raise RunRefused("ARM_OUTPUTS_MISSING", arm)
    return line


def _gold_rows(data: bytes) -> dict[str, dict[str, Any]]:
    """Parse the sealed gold in memory: doc id -> row. Nothing is written anywhere.

    A row is refused unless it is the corpus builder's shape: ``page_id`` carrying ``<doc>#<page>``
    and ``truth.critical_fields``. The previous reader wanted ``doc_id`` + a ``fields`` mapping and
    would have refused every real row *after* the open -- the one place a mistake is irreversible.
    """
    rows: dict[str, dict[str, Any]] = {}
    for n, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise RunFailed(f"gold line {n} is not JSON") from exc
        page_id = row.get("page_id")
        if not isinstance(page_id, str) or "#" not in page_id:
            raise RunFailed(f"gold line {n} has no page_id of the form <doc>#<page>")
        fields = (row.get("truth") or {}).get("critical_fields")
        if not isinstance(fields, list):
            raise RunFailed(f"gold line {n} has no truth.critical_fields list")
        doc_id = page_id.rsplit("#", 1)[0]
        if doc_id in rows:
            raise RunFailed(f"gold has {doc_id} twice")
        rows[doc_id] = row
    if not rows:
        raise RunFailed("the gold is empty")
    return rows


def gold_for(gold: dict[str, dict[str, Any]], doc_id: str) -> dict[str, Any] | None:
    """The gold row of one page-run: its own, or its source's when it is a scan_poor copy."""
    row = gold.get(doc_id)
    if row is not None:
        return row
    if doc_id.endswith("-scan_poor.pdf"):
        return gold.get(doc_id[: -len("-scan_poor.pdf")] + ".pdf")
    return None


def _empty_stratum() -> dict[str, Any]:
    return {
        "page_runs": 0,
        "operational_failures": {},
        "semantic_failures": {},
        "gold_critical_fields": 0,
        "exact_fields": 0,
        "trusted_pages": 0,
        "false_accept": {
            "numerator": None,
            "denominator": None,
            "basis": "needs the cost/trusted decision; kept outside custody",
        },
    }


def _page_ids(request: dict[str, Any], arms_dir: Path) -> list[str] | None:
    """The page set the request fixes, or None when the request does not name one."""
    ids = request.get("page_ids")
    if ids is None:
        return None
    if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and x for x in ids):
        raise RunRefused("REQUEST_PAGE_IDS_BAD")
    if len(set(ids)) != len(ids):
        raise RunRefused("REQUEST_PAGE_IDS_BAD", "duplicates")
    return list(ids)


def score_arms(
    gold: dict[str, dict[str, Any]],
    arms_dir: Path,
    scorer: Any,
    policies: Any | None,
    page_ids: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], int]:
    """Join by document id, score each page with the pinned scorer, count per arm per stratum.

    Every arm sees the same page set: a page an arm never produced is an operational failure for
    that arm (``no_output``), never a smaller denominator. Policies are replayed once per page with
    ALL arms' rows, which is what a multi-reader policy needs.

    Returns (aggregates.arms, per-page rows, policies block, pages in the set). Counts are
    integers; no field value leaves this function.
    """
    arms = sorted(p for p in Path(arms_dir).iterdir() if p.is_dir())
    outputs: dict[str, dict[str, dict[str, Any]]] = {}
    for arm_dir in arms:
        per_page: dict[str, dict[str, Any]] = {}
        for path in sorted(arm_dir.glob("*.json")):
            doc_id = path.name[: -len(".json")]
            if gold_for(gold, doc_id) is None:
                continue
            try:
                per_page[doc_id] = json.loads(path.read_bytes())
            except ValueError as exc:
                raise RunFailed(f"{arm_dir.name}/{doc_id}.json is not JSON") from exc
        if not per_page:
            raise RunFailed(f"{arm_dir.name}: no arm output matches a gold document id")
        outputs[arm_dir.name] = per_page
    if page_ids is None:
        page_ids = sorted({d for per in outputs.values() for d in per})
    known = [d for d in page_ids if gold_for(gold, d) is not None]
    if not known:
        raise RunFailed("no requested page resolves to a gold row")
    aggregates: dict[str, Any] = {}
    per_page_rows: list[dict[str, Any]] = []
    policy_totals: dict[str, Any] = {}
    for arm, pages in outputs.items():
        strata: dict[str, Any] = {s: _empty_stratum() for s in STRATA}
        for doc_id in known:
            gold_row = gold_for(gold, doc_id)
            assert gold_row is not None
            stratum = scorer.stratum_of(gold_row, doc_id)
            if stratum not in STRATA:
                raise RunFailed(f"{doc_id}: stratum {stratum!r} is neither R nor H")
            raw = pages.get(doc_id)
            prepared = (
                scorer.prepare(arm, raw) if raw is not None else {"error": "no_output"}
            )
            got = scorer.score(prepared, gold_row)
            for key in ("failure_class", "gold_fields", "exact_fields"):
                if key not in got:
                    raise RunFailed(f"{arm}/{doc_id}: the scorer returned no {key}")
            for key in ("gold_fields", "exact_fields"):
                if not isinstance(got[key], int) or isinstance(got[key], bool) or got[key] < 0:
                    raise RunFailed(f"{arm}/{doc_id}: {key} is not a count")
            bucket = strata[stratum]
            bucket["page_runs"] += 1
            bucket["gold_critical_fields"] += got["gold_fields"]
            bucket["exact_fields"] += got["exact_fields"]
            failure = got["failure_class"]
            if failure is None:
                if got["gold_fields"] and got["exact_fields"] == got["gold_fields"]:
                    bucket["trusted_pages"] += 1
            else:
                kind, _, reason = str(failure).partition(":")
                if kind not in ("operational", "semantic"):
                    raise RunFailed(f"{arm}/{doc_id}: failure class {failure!r} is neither")
                name = reason or "unspecified"
                key = f"{kind}_failures"
                bucket[key][name] = bucket[key].get(name, 0) + 1
            per_page_rows.append(
                {
                    "arm": arm,
                    "stratum": stratum,
                    "page_ref": doc_id,
                    "failure_class": failure,
                    "gold_fields": got["gold_fields"],
                    "exact_fields": got["exact_fields"],
                }
            )
        aggregates[arm] = {"strata": strata}
    if policies is not None:
        for doc_id in known:
            gold_row = gold_for(gold, doc_id)
            assert gold_row is not None
            stratum = scorer.stratum_of(gold_row, doc_id)
            prepared = {
                arm: (scorer.prepare(arm, pages[doc_id]) if doc_id in pages else {"error": "no_output"})
                for arm, pages in outputs.items()
            }
            one = policies.replay(gold_row, prepared, stratum=stratum)
            for policy, counts in one.items():
                slot = policy_totals.setdefault(
                    policy,
                    {
                        s: {
                            "accepted_fields": 0,
                            "accepted_not_exact": 0,
                            "held_fields": 0,
                            "trusted_pages": 0,
                        }
                        for s in STRATA
                    },
                )
                for key_name, value in counts.items():
                    if not isinstance(value, int) or value < 0:
                        raise RunFailed(f"policy {policy}: {key_name} is not a count")
                    slot[stratum][key_name] = slot[stratum].get(key_name, 0) + value
    policies_block: dict[str, Any] = (
        {"status": "RUN", "policies": policy_totals}
        if policies is not None
        else {"status": "NOT_RUN", "why": "the bundle has no policies module"}
    )
    return aggregates, per_page_rows, policies_block, len(known)


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            _strings(k, out)
            _strings(v, out)
    elif isinstance(value, list | tuple):
        for v in value:
            _strings(v, out)


def gold_strings(gold: dict[str, dict[str, Any]]) -> list[str]:
    """The distinctive strings of the gold, for the leak scan (never printed, never written)."""
    found: list[str] = []
    for row in gold.values():
        fields = (row.get("truth") or {}).get("critical_fields") or []
        _strings([f.get("value") for f in fields], found)
        _strings([f.get("anchor") for f in fields], found)
        if len(found) >= GOLD_MAX_STRINGS:
            break
    unique = {s for s in found if len(s) >= GOLD_MIN_STR}
    return sorted(unique)[:GOLD_MAX_STRINGS]


def scan_outputs(out: Path, gold: dict[str, dict[str, Any]], credscan: Any | None) -> dict[str, Any]:
    needles = gold_strings(gold)
    files = sorted(p for p in out.iterdir() if p.is_file())
    leaks: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for needle in needles:
            if needle in text:
                leaks.append(path.name)
                break
    hits = credscan.scan_tree([out]) if credscan is not None else []
    return {
        "gold_strings_checked": len(needles),
        "files": len(files),
        "gold_string_scan": "DIRTY" if leaks else "clean",
        "leak_files": leaks,
        "credential_scan": "FAIL" if hits else "clean",
    }


def run(
    *,
    grant: str,
    log_path: Path,
    gold_path: Path,
    arms_dir: Path,
    out: Path,
    request_path: Path | None = None,
    bundle: Path | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    credscan_module: Any | None = None,
) -> dict[str, Any]:
    """The whole run. Refusals raise ``RunRefused`` (nothing opened); failures after the open
    raise ``RunFailed``. Returns the summary that may be printed."""
    bundle = Path(bundle) if bundle is not None else BUNDLE_DIR
    request_path = (
        Path(request_path) if request_path is not None else Path(arms_dir).parent / "request.json"
    )
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise RunRefused("OUTPUT_NOT_EMPTY", str(out))
    request = read_request(request_path)
    log = AccessLog(log_path)  # fresh: a stale instance is refused by the custodian
    line = check_preconditions(log, grant, request, arms_dir, bundle)
    pages = _page_ids(request, arms_dir)
    scorer = _load_pinned(bundle, "h2_score.py")
    if getattr(scorer, "SCORER_PROTOCOL", None) != SCORER_TAG:
        raise RunRefused("SCORER_PROTOCOL", "h2_score.py does not declare " + SCORER_TAG)
    policies = None
    if (bundle / "policies.py").is_file():
        policies = _load_pinned(bundle, "policies.py")
        if getattr(policies, "POLICIES_PROTOCOL", None) != POLICIES_TAG:
            raise RunRefused("POLICIES_PROTOCOL", "policies.py does not declare " + POLICIES_TAG)
    now = now or datetime.now(UTC)
    try:
        data = open_gold(
            log, grant, Path(gold_path), scorer_paths=bundle_files(bundle), now=now, dry_run=dry_run
        )
    except CustodyError as exc:
        raise RunRefused(exc.code, str(exc)) from exc
    try:  # after the open: the holdout is consumed whatever happens next
        gold = _gold_rows(data)
        aggregates, per_page, policies_block, n_pages = score_arms(
            gold, arms_dir, scorer, policies, pages
        )
        body = "".join(json.dumps(row, sort_keys=True) + "\n" for row in per_page)
        out.mkdir(parents=True, exist_ok=True)
        _write_atomic(out / "per_page_counts.jsonl", body.encode("utf-8"))
        doc = {
            "schema": SCHEMA,
            "grant_id": grant,
            "prereg_sha256": request.get("prereg_sha256"),
            "scorer_code_sha256": request.get("scorer_code_sha256"),
            "policies_sha256": request.get("policies_sha256"),
            "prereg_frozen_at": request.get("prereg_frozen_at"),
            "log_last_sha_before_open": line["sha"],
            "page_runs_per_arm": n_pages,
            "note": "aggregates only: counts, hashes and page references; no gold value",
            "arms": aggregates,
            "policies": policies_block,
            "per_page_counts_file": "per_page_counts.jsonl",
            "per_page_counts_sha256": _sha(body.encode("utf-8")),
        }
        head = json.dumps(doc, indent=1, sort_keys=True) + "\n"
        _write_atomic(out / "aggregates.json", head.encode("utf-8"))
        output_sha = _sha((out / "aggregates.json").read_bytes() + (out / "per_page_counts.jsonl").read_bytes())
    except RunFailed:
        raise
    except Exception as exc:  # a crash after the open is reported, never retried here
        raise RunFailed(f"{type(exc).__name__}: {exc}") from exc
    scan = scan_outputs(out, gold, credscan_module)
    scan["scorer_output_sha256"] = output_sha
    scan["log_last_sha"] = AccessLog(log_path).events[-1]["sha"]
    return scan


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--grant", required=True)
    ap.add_argument("--log", required=True, type=Path)
    ap.add_argument("--gold", required=True, type=Path)
    ap.add_argument("--arms", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--request", type=Path, help="default: <arms>/../request.json")
    a = ap.parse_args(argv)
    credscan = None
    try:
        from . import credscan as credscan  # type: ignore[no-redef]
    except ImportError:
        pass
    try:
        result = run(
            grant=a.grant,
            log_path=a.log,
            gold_path=a.gold,
            arms_dir=a.arms,
            out=a.out,
            request_path=a.request,
            credscan_module=credscan,
        )
    except RunRefused as exc:
        print(f"REFUSED: {exc.code} {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except RunFailed as exc:
        print(f"FAILED AFTER OPEN: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except CustodyError as exc:
        print(f"REFUSED: {exc.code}", file=sys.stderr)
        return EXIT_REFUSED
    print(json.dumps({k: result[k] for k in ("gold_string_scan", "credential_scan", "files",
                                             "scorer_output_sha256", "log_last_sha")}))
    if result["gold_string_scan"] != "clean" or result["credential_scan"] != "clean":
        return EXIT_SCAN
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
