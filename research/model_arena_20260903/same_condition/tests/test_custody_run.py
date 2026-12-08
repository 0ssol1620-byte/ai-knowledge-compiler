"""custody_run: one open, aggregates only, and nothing of the gold on the way out (18 tests).

Every fixture is synthetic. The bundle under test is a copy of the real modules plus the reader and
normaliser they pin, so the scorer pin names bytes that exist and the run executes exactly what the
pin names.

The fixtures use the corpus builder's real shapes (``page_id`` + ``truth.critical_fields``, arm
outputs with ``text``), because the shapes are what a scored holdout actually hands the harness: a
test that passes on a shape the gold never has proves nothing about the run that opens it once.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from same_condition import custody_run, custodian
from same_condition.custodian import AccessLog

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
HERE = Path(__file__).resolve().parents[1]  # research/model_arena_20260903/same_condition
REPO = HERE.parents[2]
SCREEN = REPO / "benchmark" / "screen"
SECRET = "GOLDSECRET-ALPHA-77"


def _f(fid: str, anchor: str, value: str, kind: str = "number") -> dict[str, Any]:
    return {"field_id": fid, "kind": kind, "anchor": anchor, "value": value}


GOLD_ROWS = [
    {"page_id": "sec-1.pdf#0", "truth": {"critical_fields": [
        _f("s1:rev", "Revenue", "1,234"), _f("s1:net", "Net income", "56")]}},
    {"page_id": "sec-2.pdf#0", "truth": {"critical_fields": [_f("s2:rev", "Revenue", "9")]}},
    {"page_id": "sec-3.pdf#0", "truth": {"critical_fields": [_f("s3:rev", "Revenue", "77")]}},
    {"page_id": "sec-4.pdf#0", "truth": {"critical_fields": [_f("s4:rev", "Revenue", "5")]}},
]
MISTRAL = {
    "sec-1.pdf": {"text": "Revenue 1,234\nNet income 56"},
    "sec-2.pdf": {"text": "Revenue 9"},
    "sec-3-scan_poor.pdf": {"text": "Revenue 77"},
    "sec-4-scan_poor.pdf": {"error": "timeout"},
}
OVIS = {
    "sec-1.pdf": {"text": "Revenue 1,234"},
    "sec-2.pdf": {"text": "Revenue 8"},
    "sec-3-scan_poor.pdf": {"text": "Nothing here"},
    # sec-4-scan_poor.pdf is never produced: an operational failure, not a smaller denominator
}
MINERU_VLM = {
    "sec-1.pdf": {"text": "Revenue 1,234\nNet income 56"},
    "sec-2.pdf": {"text": "Revenue 9"},
    "sec-3-scan_poor.pdf": {"text": "Revenue 7"},
    "sec-4-scan_poor.pdf": {"text": "Revenue 5"},
}
ARMS = {"mistral_ocr_4": MISTRAL, "ovisocr3": OVIS, "mineru_vlm": MINERU_VLM}
PAGES = ["sec-1.pdf", "sec-2.pdf", "sec-3-scan_poor.pdf", "sec-4-scan_poor.pdf"]


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _bundle(tmp: Path, *, scorer: bytes | None = None, policies: bool = True,
            skip: tuple[str, ...] = ()) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    b = tmp / "bundle"
    b.mkdir()
    for name in ("custody_run.py", "custodian.py", "critical_fields.py",
                 "normalise_v1.py", "normalise_v2.py"):
        (b / name).write_bytes((HERE / name).read_bytes() if (HERE / name).is_file()
                               else (SCREEN / name).read_bytes())
    (b / "h2_score.py").write_bytes(scorer or (HERE / "h2_score.py").read_bytes())
    if policies:
        (b / "policies.py").write_bytes((HERE / "policies.py").read_bytes())
    for name in skip:
        (b / name).unlink()
    return b


def _setup(tmp: Path, *, scorer: bytes | None = None, policies: bool = True,
           skip: tuple[str, ...] = (), arms: dict[str, dict[str, dict[str, Any]]] | None = None,
           page_ids: list[str] | None = None,
           gold_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    bundle = _bundle(tmp, scorer=scorer, policies=policies, skip=skip)
    inbox = tmp / "inbox"
    arms_dir = inbox / "arms"
    gold_path = tmp / "synthetic_gold.jsonl"
    gold_path.write_bytes(
        "".join(json.dumps(row) + "\n" for row in (gold_rows or GOLD_ROWS)).encode()
    )
    for arm, rows in (arms or ARMS).items():
        d = arms_dir / arm
        d.mkdir(parents=True)
        for doc_id, row in rows.items():
            (d / f"{doc_id}.json").write_text(json.dumps(row), "utf-8")
        (d / "manifest.json").write_text(
            json.dumps({"arm": arm, "pages": len(rows), "created_at": "2026-12-08T09:30:00Z"}),
            "utf-8",
        )
    if (arms_dir / "ovisocr3").is_dir() and "ovisocr3" in (arms or ARMS):
        assert not (arms_dir / "ovisocr3" / "sec-4-scan_poor.pdf.json").exists()
    request: dict[str, Any] = {
        "prereg_sha256": "sha256:" + "1" * 64,
        "prereg_frozen_at": "2026-12-08T08:00:00Z",
        "independent_review_receipt_sha256": "sha256:" + "2" * 64,
        "policies_sha256": "sha256:" + "3" * 64,
        "runner_code_sha256": "sha256:" + "4" * 64,
        "a0_raw_manifest_sha256": "sha256:" + "5" * 64,
        "scorer_code_sha256": custodian.scorer_digest(sorted(bundle.iterdir())),
        "h2_manifest_sha256": custodian.H2_MANIFEST_SHA256,
        "page_ids": page_ids if page_ids is not None else PAGES,
        "arm_raw_manifests": {
            arm: {
                "sha256": _sha((arms_dir / arm / "manifest.json").read_bytes()),
                "created_at": "2026-12-08T09:30:00Z",
            }
            for arm in (arms or ARMS)
        },
    }
    (inbox / "request.json").write_text(json.dumps(request), "utf-8")
    log = AccessLog(tmp / "vault" / "h2_access.jsonl")
    custodian.seal(
        log,
        gold_sha256=_sha(gold_path.read_bytes()),
        manifest_sha256=custodian.H2_MANIFEST_SHA256,
        custodian="custodian-person",
        now=NOW,
    )
    grant = custodian.request_open(log, request, requester="lead", now=NOW)
    return {
        "bundle": bundle,
        "arms": arms_dir,
        "gold": gold_path,
        "request": request,
        "inbox": inbox,
        "log": log.path,
        "grant": grant,
        "out": tmp / "outbox",
    }


def _run(s: dict[str, Any], **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "grant": s["grant"],
        "log_path": s["log"],
        "gold_path": s["gold"],
        "arms_dir": s["arms"],
        "out": s["out"],
        "bundle": s["bundle"],
        "now": NOW,
    }
    args.update(kw)
    return custody_run.run(**args)


def _agg(s: dict[str, Any]) -> dict[str, Any]:
    return json.loads((s["out"] / "aggregates.json").read_text("utf-8"))


# 1 ---------------------------------------------------------------------------------------------


def test_a_clean_run_writes_counts_that_match_a_hand_tally(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    result = _run(s)
    doc = _agg(s)
    assert doc["schema"] == custody_run.SCHEMA and doc["grant_id"] == s["grant"]
    assert doc["page_runs_per_arm"] == 4
    m = doc["arms"]["mistral_ocr_4"]["strata"]
    assert m["R"] == {**custody_run._empty_stratum(),
                      "page_runs": 2, "gold_critical_fields": 3, "exact_fields": 3,
                      "trusted_pages": 2}
    assert m["H"]["page_runs"] == 2 and m["H"]["exact_fields"] == 1
    assert m["H"]["operational_failures"] == {"timeout": 1}
    # the scan_poor page carries its source page's fields and lands in H
    assert m["H"]["gold_critical_fields"] == 2 and m["H"]["trusted_pages"] == 1
    o = doc["arms"]["ovisocr3"]["strata"]
    assert o["R"] == {**custody_run._empty_stratum(),
                      "page_runs": 2, "gold_critical_fields": 3, "exact_fields": 1,
                      "trusted_pages": 0}
    assert o["H"]["operational_failures"] == {"no_output": 1}  # page set is the same for every arm
    v = doc["arms"]["mineru_vlm"]["strata"]
    assert v["H"]["exact_fields"] == 1 and v["H"]["trusted_pages"] == 1
    assert result["gold_string_scan"] == "clean" and result["credential_scan"] == "clean"
    assert result["scorer_output_sha256"].startswith("sha256:")
    assert doc["per_page_counts_sha256"] == _sha((s["out"] / "per_page_counts.jsonl").read_bytes())
    assert len((s["out"] / "per_page_counts.jsonl").read_text("utf-8").splitlines()) == 12


# 2 ---------------------------------------------------------------------------------------------


def test_the_five_policies_are_replayed_with_every_arm_at_once(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    _run(s)
    pol = _agg(s)["policies"]
    assert pol["status"] == "RUN"
    p = pol["policies"]
    for name in ("single:mistral_ocr_4", "single:ovisocr3", "single:mineru_vlm",
                 "s4_recipe", "per_class", "expected_verified_cost"):
        assert name in p, name
    assert "api_peer" not in p  # gemini is not in this arm set: the policy is not invented
    # single reader: its own fields, taken as they come
    assert p["single:mistral_ocr_4"]["R"] == {
        "accepted_fields": 3, "accepted_not_exact": 0, "held_fields": 0, "trusted_pages": 2}
    assert p["single:ovisocr3"]["R"] == {
        "accepted_fields": 2, "accepted_not_exact": 1, "held_fields": 1, "trusted_pages": 0}
    # s4 recipe (C3 primary, C7 peer): only an agreeing field is accepted
    assert p["s4_recipe"]["R"] == {
        "accepted_fields": 1, "accepted_not_exact": 0, "held_fields": 2, "trusted_pages": 0}
    assert p["s4_recipe"]["H"] == {
        "accepted_fields": 0, "accepted_not_exact": 0, "held_fields": 2, "trusted_pages": 0}
    # per-class routing takes the dev2 leader's value for the field's kind (number -> Mistral)
    assert p["per_class"]["R"] == {
        "accepted_fields": 3, "accepted_not_exact": 0, "held_fields": 0, "trusted_pages": 2}
    # expected verified cost routes R to the frozen pair (Mistral + C7) and accepts on agreement
    assert p["expected_verified_cost"]["R"] == {
        "accepted_fields": 1, "accepted_not_exact": 0, "held_fields": 2, "trusted_pages": 0}


# 3 ---------------------------------------------------------------------------------------------


def test_no_gold_string_reaches_the_output_or_the_terminal(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"page_id": "sec-1.pdf#0", "truth": {"critical_fields": [
        _f("s1:rev", "Revenue", "1,234"),
        _f("s1:note", "Note", SECRET, kind="identifier")]}}]
    bundle = _bundle(tmp_path)
    inbox = tmp_path / "inbox"
    arms_dir = inbox / "arms"
    for arm, text in (("mistral_ocr_4", "Revenue 1,234"), ("ovisocr3", "")):
        d = arms_dir / arm
        d.mkdir(parents=True)
        (d / "sec-1.pdf.json").write_text(json.dumps({"text": text}), "utf-8")
        (d / "manifest.json").write_text(json.dumps({"arm": arm}), "utf-8")
    gold = tmp_path / "gold.jsonl"
    gold.write_bytes("".join(json.dumps(r) + "\n" for r in rows).encode())
    request = {
        "prereg_sha256": "sha256:" + "1" * 64, "prereg_frozen_at": "2026-12-08T08:00:00Z",
        "independent_review_receipt_sha256": "sha256:" + "2" * 64,
        "policies_sha256": "sha256:" + "3" * 64, "runner_code_sha256": "sha256:" + "4" * 64,
        "a0_raw_manifest_sha256": "sha256:" + "5" * 64,
        "scorer_code_sha256": custodian.scorer_digest(sorted(bundle.iterdir())),
        "h2_manifest_sha256": custodian.H2_MANIFEST_SHA256,
        "page_ids": ["sec-1.pdf"],
        "arm_raw_manifests": {
            arm: {"sha256": _sha((arms_dir / arm / "manifest.json").read_bytes()),
                  "created_at": "2026-12-08T09:30:00Z"}
            for arm in ("mistral_ocr_4", "ovisocr3")
        },
    }  # fmt: skip
    (inbox / "request.json").write_text(json.dumps(request), "utf-8")
    log = AccessLog(tmp_path / "vault" / "h2_access.jsonl")
    custodian.seal(log, gold_sha256=_sha(gold.read_bytes()),
                   manifest_sha256=custodian.H2_MANIFEST_SHA256, custodian="c", now=NOW)
    grant = custodian.request_open(log, request, requester="lead", now=NOW)
    monkeypatch.setattr(custody_run, "BUNDLE_DIR", bundle)
    out = tmp_path / "outbox"
    code = custody_run.main(["--grant", grant, "--log", str(log.path), "--gold", str(gold),
                             "--arms", str(inbox / "arms"), "--out", str(out),
                             "--request", str(inbox / "request.json")])  # fmt: skip
    assert code == custody_run.EXIT_OK
    printed = capsys.readouterr()
    written = "".join(p.read_text("utf-8") for p in out.iterdir())
    assert SECRET not in printed.out + printed.err and SECRET not in written
    assert "Revenue" not in written  # not even an anchor
    json.loads(printed.out)  # one JSON line: hashes and scan results only


# 4 ---------------------------------------------------------------------------------------------


def test_a_changed_scorer_is_refused_before_the_open(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    (s["bundle"] / "h2_score.py").write_bytes((HERE / "h2_score.py").read_bytes() + b"# edited\n")
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "SCORER_HASH_MISMATCH"
    assert not AccessLog(s["log"]).of("open") and not s["out"].exists()


def test_a_bundle_without_the_pinned_reader_is_refused_before_the_open(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    (s["bundle"] / "critical_fields.py").unlink()
    s["request"]["scorer_code_sha256"] = custodian.scorer_digest(sorted(s["bundle"].iterdir()))
    (s["inbox"] / "request.json").write_text(json.dumps(s["request"]), "utf-8")
    log = AccessLog(s["log"])
    log.append("grant", NOW, grant_id="c" * 24, requester="lead",
               preconditions_sha256="sha256:" + custodian._h(s["request"]),
               scorer_code_sha256=s["request"]["scorer_code_sha256"])
    s["grant"] = "c" * 24
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "BUNDLE_INCOMPLETE"
    assert not AccessLog(s["log"]).of("open")


# 5 ---------------------------------------------------------------------------------------------


def test_a_bundle_that_is_not_flat_is_refused(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    (s["bundle"] / "__pycache__").mkdir()
    (s["bundle"] / "__pycache__" / "x.pyc").write_bytes(b"0")
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "BUNDLE_NOT_FLAT"
    assert not AccessLog(s["log"]).of("open")


# 6 ---------------------------------------------------------------------------------------------


def test_a_second_run_is_refused_and_no_bytecode_appears(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    first = _run(s)
    assert not (s["bundle"] / "__pycache__").exists()  # sys.dont_write_bytecode
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s, out=tmp_path / "outbox2")
    assert e.value.code == "ALREADY_OPENED"
    assert len(AccessLog(s["log"]).of("open")) == 1
    assert first["log_last_sha"] == AccessLog(s["log"]).events[2]["sha"]


# 7 ---------------------------------------------------------------------------------------------


def test_a_crash_after_the_open_consumes_the_holdout(tmp_path: Path) -> None:
    broken = (HERE / "h2_score.py").read_bytes().replace(
        b"def score(", b"def _unused_score("
    ) + b"\n\ndef score(arm_row, gold_row):\n    raise RuntimeError('scorer exploded')\n"
    s = _setup(tmp_path, scorer=broken)
    with pytest.raises(custody_run.RunFailed, match="scorer exploded"):
        _run(s)
    assert AccessLog(s["log"]).of("open")  # the open happened; it is never retried
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s, out=tmp_path / "outbox2")
    assert e.value.code == "ALREADY_OPENED"


# 8 ---------------------------------------------------------------------------------------------


def test_arm_manifests_must_be_the_pinned_ones_and_after_the_freeze(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    (s["arms"] / "mistral_ocr_4" / "manifest.json").write_text("{}", "utf-8")
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "ARM_MANIFEST_CHANGED"
    assert not AccessLog(s["log"]).of("open")

    late = _setup(tmp_path / "late")
    late["request"]["arm_raw_manifests"]["mistral_ocr_4"]["created_at"] = late["request"][
        "prereg_frozen_at"
    ]
    (late["inbox"] / "request.json").write_text(json.dumps(late["request"]), "utf-8")
    log = AccessLog(late["log"])  # a grant written directly: the run's own check must refuse
    log.append(
        "grant",
        NOW,
        grant_id="b" * 24,
        requester="lead",
        preconditions_sha256="sha256:" + custodian._h(late["request"]),
        scorer_code_sha256=late["request"]["scorer_code_sha256"],
    )
    late["grant"] = "b" * 24
    with pytest.raises(custody_run.RunRefused) as e:
        _run(late)
    assert e.value.code == "FREEZE_NOT_BEFORE_RUN"
    assert not AccessLog(late["log"]).of("open")


# 9 ---------------------------------------------------------------------------------------------


def test_a_non_empty_output_directory_is_refused(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    s["out"].mkdir()
    (s["out"] / "old.json").write_text("{}", "utf-8")
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "OUTPUT_NOT_EMPTY"
    assert not AccessLog(s["log"]).of("open")


# 10 --------------------------------------------------------------------------------------------


def test_a_held_lock_and_a_stale_view_are_refused_by_name(tmp_path: Path) -> None:
    locked = _setup(tmp_path / "locked")
    lock = Path(str(locked["log"]) + ".lock")
    lock.write_text("pid=1", "utf-8")
    with pytest.raises(custody_run.RunRefused) as e:
        _run(locked)
    assert e.value.code == "LOG_LOCKED" and lock.exists()  # never removed here
    lock.unlink()
    assert _run(locked)["gold_string_scan"] == "clean"

    stale = _setup(tmp_path / "stale")
    real = custody_run.check_preconditions

    def append_behind_the_runs_back(log_: AccessLog, *a: Any, **k: Any) -> Any:
        out = real(log_, *a, **k)
        AccessLog(stale["log"]).append("refused", NOW, code="TEST", requester="?")
        return out

    custody_run.check_preconditions = append_behind_the_runs_back  # type: ignore[assignment]
    try:
        with pytest.raises(custody_run.RunRefused) as e:
            _run(stale)
    finally:
        custody_run.check_preconditions = real  # type: ignore[assignment]
    assert e.value.code == "LOG_STALE" and not AccessLog(stale["log"]).of("open")


# 11 --------------------------------------------------------------------------------------------


def test_the_output_carries_counts_only_with_both_strata(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    _run(s)
    doc = _agg(s)
    for arm in doc["arms"].values():
        assert set(arm["strata"]) == {"R", "H"}
        for stratum in arm["strata"].values():
            for key in ("page_runs", "gold_critical_fields", "exact_fields", "trusted_pages"):
                assert isinstance(stratum[key], int) and stratum[key] >= 0
            for bucket in ("operational_failures", "semantic_failures"):
                assert all(isinstance(v, int) for v in stratum[bucket].values())
    for line in (s["out"] / "per_page_counts.jsonl").read_text("utf-8").splitlines():
        row = json.loads(line)
        assert set(row) == {"arm", "stratum", "page_ref", "failure_class", "gold_fields",
                            "exact_fields"}
        assert row["stratum"] in ("R", "H")
        assert isinstance(row["gold_fields"], int) and isinstance(row["exact_fields"], int)


# 12 --------------------------------------------------------------------------------------------


def test_a_rehearsal_runs_the_same_path_with_dry_run(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    result = _run(s, dry_run=True)
    assert result["gold_string_scan"] == "clean"
    assert _agg(s)["arms"]["mistral_ocr_4"]["strata"]["R"]["trusted_pages"] == 2


# 13 --------------------------------------------------------------------------------------------


def test_a_dry_run_never_opens_the_real_h2_file(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    real = tmp_path / "build" / "eg04" / "gold.sealed.jsonl"
    real.parent.mkdir(parents=True)
    real.write_bytes(s["gold"].read_bytes())
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s, gold_path=real, dry_run=True)
    assert e.value.code == "DRYRUN_TOUCHES_H2"
    assert not AccessLog(s["log"]).of("open")


# 14 --------------------------------------------------------------------------------------------


def test_the_gold_reader_refuses_the_shape_it_used_to_expect() -> None:
    """``doc_id`` + a ``fields`` mapping is not the builder's shape; it must be refused by name."""
    wrong = b'{"doc_id": "sec-1.pdf", "fields": {"revenue": "1,234"}}\n'
    with pytest.raises(custody_run.RunFailed, match="page_id"):
        custody_run._gold_rows(wrong)


def test_the_gold_reader_takes_the_real_shape_and_reads_it_off_its_source_page() -> None:
    rows = custody_run._gold_rows("".join(json.dumps(r) + "\n" for r in GOLD_ROWS).encode())
    assert set(rows) == {"sec-1.pdf", "sec-2.pdf", "sec-3.pdf", "sec-4.pdf"}
    assert custody_run.gold_for(rows, "sec-3-scan_poor.pdf") is rows["sec-3.pdf"]
    assert custody_run.gold_for(rows, "sec-3.pdf") is rows["sec-3.pdf"]
    assert custody_run.gold_for(rows, "nope-scan_poor.pdf") is None


# 15 --------------------------------------------------------------------------------------------


def test_a_page_the_request_names_counts_even_when_no_arm_produced_it(tmp_path: Path) -> None:
    rows = GOLD_ROWS + [{"page_id": "sec-9.pdf#0",
                         "truth": {"critical_fields": [_f("s9:rev", "Revenue", "3")]}}]
    s = _setup(tmp_path, gold_rows=rows, page_ids=PAGES + ["sec-9.pdf"])
    _run(s)
    doc = _agg(s)
    assert doc["page_runs_per_arm"] == 5
    for arm in doc["arms"].values():
        assert arm["strata"]["R"]["operational_failures"].get("no_output") == 1
        assert arm["strata"]["R"]["page_runs"] == 3


# 16 --------------------------------------------------------------------------------------------


def test_the_scorer_matches_reader_v1_field_for_field(tmp_path: Path) -> None:
    """The scorer may wrap reader v1; it may not read a page differently."""
    from same_condition import h2_score
    from benchmark.screen import critical_fields as cf

    gold = GOLD_ROWS[0]["truth"]["critical_fields"]
    for text in ("Revenue 1,234\nNet income 56", "Revenue 1,234", "Net income 57",
                 "revenue: 1,234", "nothing at all", "Revenue (1,234)"):
        want = cf.score_critical_fields(gold, text)
        got = h2_score.read_fields(gold, text)
        assert (got["fields"], got["exact"]) == (want.n, want.exact), text
    assert h2_score.score({"text": ""}, GOLD_ROWS[0])["failure_class"] == "semantic:empty_output"
    assert h2_score.score({"error": "timeout"}, GOLD_ROWS[0]) == {
        "failure_class": "operational:timeout", "gold_fields": 2, "exact_fields": 0}


# 17 --------------------------------------------------------------------------------------------


def test_prepare_normalises_markup_the_way_the_run_pinned_it() -> None:
    from same_condition import h2_score

    html = "<table><tr><td>Revenue</td><td>1,234</td></tr></table>"
    row = h2_score.prepare("mineru_vlm", {"text": html})
    assert h2_score.score(row, GOLD_ROWS[0])["exact_fields"] == 1  # reader v1 needs the markup gone
    assert h2_score.score({"text": html}, GOLD_ROWS[0])["exact_fields"] == 0  # raw HTML reads 0
    with pytest.raises(ValueError, match="normaliser profile"):
        h2_score.prepare("arm_not_in_the_map", {"text": "x"})


# 18 --------------------------------------------------------------------------------------------


def test_a_wrong_request_page_list_is_refused_before_the_open(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    s["request"]["page_ids"] = ["sec-1.pdf", "sec-1.pdf"]
    (s["inbox"] / "request.json").write_text(json.dumps(s["request"]), "utf-8")
    log = AccessLog(s["log"])
    log.append("grant", NOW, grant_id="d" * 24, requester="lead",
               preconditions_sha256="sha256:" + custodian._h(s["request"]),
               scorer_code_sha256=s["request"]["scorer_code_sha256"])
    s["grant"] = "d" * 24
    with pytest.raises(custody_run.RunRefused) as e:
        _run(s)
    assert e.value.code == "REQUEST_PAGE_IDS_BAD"
