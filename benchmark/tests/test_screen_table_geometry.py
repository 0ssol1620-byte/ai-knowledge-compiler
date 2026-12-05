"""WO-E-TBL-P1: the geometry reader as a pinned offline screen arm, on synthetic PDFs only.

The generator (``table_geometry_synth``) is the P0 probe's, copied byte-for-byte in output
(``test_generator_output_is_the_probes``). No real page, no corpus file. Numbers asserted here are
the ADR's synthetic numbers, not a measurement of real pages.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]
import pytest

from benchmark.runners.base import RunnerUnavailable
from benchmark.runners.registry import EXTERNAL_RUNNERS, OFFLINE_SCREEN_ARMS
from benchmark.runners.vlm import PageRefused
from benchmark.screen import run_screen as rs
from benchmark.screen import table_geometry as tg
from benchmark.tests import table_geometry_synth as synth
from benchmark.v6.contracts import ContractError

CASES = {c["id"]: c for c in synth.cases()}


def _norm(text: str) -> str:
    return "".join(text.split())


def _key(cell: dict[str, Any]) -> tuple[int, int, int, str]:
    return (cell["row"], cell["col"], cell["span"], _norm(cell["text"]))


def _score(case: dict[str, Any]) -> dict[str, Any]:
    """Probe scoring: reader cells against the generator's truth as multisets."""
    read = tg.read_pdf(synth.build_pdf(case["pages"]))
    correct = false_accept = placed_cells = 0
    refusals: list[str] = []
    placed = 0
    for page, got_page in zip(case["pages"], read, strict=True):
        truths = [Counter(_key(c) for c in t["cells"]) for t in page.tables]
        used: set[int] = set()
        if got_page["state"] != "read":
            refusals.append(got_page["reason"])
        for table in got_page["tables"]:
            if table["state"] != "placed":
                refusals.append(table["reason"])
                continue
            placed += 1
            got = Counter(_key(c) for c in table["cells"])
            best: Counter[tuple[int, int, int, str]] = Counter()
            best_i = None
            for i, t in enumerate(truths):
                if i not in used and sum((got & t).values()) > sum(best.values()):
                    best, best_i = got & t, i
            if best_i is not None:
                used.add(best_i)
            correct += sum(best.values())
            false_accept += sum((got - best).values())
            placed_cells += sum(got.values())
    truth_cells = sum(len(t["cells"]) for p in case["pages"] for t in p.tables)
    return {
        "placed": placed,
        "correct": correct,
        "false_accept": false_accept,
        "placed_cells": placed_cells,
        "withheld": truth_cells - correct,
        "refusals": refusals,
    }


# --- the synthetic set through the real reader ------------------------------------------------


def test_generator_output_is_the_probes() -> None:
    """The copied generator writes the same 24 PDFs the P0 probe measured (digest of the 24)."""
    digests = [hashlib.sha256(synth.build_pdf(c["pages"])).hexdigest() for c in synth.cases()]
    assert len(digests) == 24
    assert hashlib.sha256("".join(digests).encode()).hexdigest() == (
        "cec1ee928a295f717d0d56bf770db990f3c46365821dc0d61a25fd691e52492a"
    )


def test_adr_synthetic_totals() -> None:
    """ADR-2026-11-23 section 3.4: 247 correct, 8 false-accepted of 255 placed, 60 withheld."""
    scores = {cid: _score(c) for cid, c in CASES.items()}
    assert sum(s["correct"] for s in scores.values()) == 247
    assert sum(s["false_accept"] for s in scores.values()) == 8
    assert sum(s["placed_cells"] for s in scores.values()) == 255
    assert sum(s["withheld"] for s in scores.values()) == 60
    # the two shapes geometry cannot see are pinned as the known false accepts, nowhere else
    assert {cid for cid, s in scores.items() if s["false_accept"]} == {
        "c20_tight_caption",
        "c21_stacked_tables",
    }
    assert scores["c20_tight_caption"]["false_accept"] == 1
    assert scores["c21_stacked_tables"]["false_accept"] == 7


@pytest.mark.parametrize(
    ("case_id", "signal"),
    [
        ("c11_rotated_page", "page_rotated"),
        ("c12_rotated_text", "glyph_rotated"),
        ("c17_wide_value_overlap", "value_in_two_columns"),
        ("c18_staggered_column", "column_split_ambiguous"),
        ("c19_label_overrun", "label_straddles_value_column"),
    ],
)
def test_refusal_shapes_place_nothing_and_name_their_signal(case_id: str, signal: str) -> None:
    s = _score(CASES[case_id])
    assert s["placed"] == 0
    assert s["refusals"] == [signal]


@pytest.mark.parametrize("case_id", ["c22_prose_only", "c23_two_text_columns"])
def test_prose_with_numbers_is_not_a_table(case_id: str) -> None:
    s = _score(CASES[case_id])
    assert s["placed"] == 0
    assert s["refusals"] == []


def test_placed_cells_are_per_visual_line_and_carry_no_invented_geometry() -> None:
    """A placed table is cells (row, col, span, text) plus the row baselines the text arm needs."""
    page = tg.read_pdf(synth.build_pdf(CASES["c01_two_columns"]["pages"]))[0]
    (table,) = page["tables"]
    assert set(table) == {"state", "columns", "cells", "left", "rowBaselines"}
    assert all(set(c) == {"row", "col", "span", "text"} for c in table["cells"])


# --- the arm through the real path: a PDF file, a case, the call hook -------------------------


def _write(corpus: Path, name: str, data: bytes) -> dict[str, Any]:
    (corpus / name).write_bytes(data)
    return {
        "benchmark_case_id": "page-" + hashlib.sha256(name.encode()).hexdigest()[:24],
        "page_index": 0,
        "source": {
            "path": name,
            "filename": name,
            "content_type": "application/pdf",
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    }


def _call(arm: str, case: dict[str, Any], corpus: Path) -> dict[str, Any]:
    return tg.make_call(arm)(tg.candidate_for(arm), case, corpus)


def test_tables_arm_writes_rows_and_lines_arm_keeps_stream_order(tmp_path: Path) -> None:
    case = _write(tmp_path, "c01.pdf", synth.build_pdf(CASES["c01_two_columns"]["pages"]))
    a, b = _call(tg.LINES_ARM, case, tmp_path), _call(tg.TABLES_ARM, case, tmp_path)
    assert "Revenue | 12,345 | 11,002" in b["text"]
    assert "|" not in a["text"]
    assert a["warnings"] == []
    assert b["warnings"] == ["table_placed"]
    assert a["provider"] == tg.LINES_ARM
    assert a["model_revision"] == tg.module_revision()
    # every character of arm A's text is still in arm B's: a row is never written from less
    strip = str.maketrans("", "", " \r\n|")
    assert Counter(a["text"].translate(strip)) == Counter(b["text"].translate(strip))


def test_a_page_without_a_placed_table_is_arm_a_byte_for_byte(tmp_path: Path) -> None:
    for cid in ("c22_prose_only", "c11_rotated_page", "c19_label_overrun"):
        case = _write(tmp_path, cid + ".pdf", synth.build_pdf(CASES[cid]["pages"]))
        a, b = _call(tg.LINES_ARM, case, tmp_path), _call(tg.TABLES_ARM, case, tmp_path)
        assert a["text"] == b["text"], cid
    case = _write(tmp_path, "r.pdf", synth.build_pdf(CASES["c11_rotated_page"]["pages"]))
    assert _call(tg.TABLES_ARM, case, tmp_path)["warnings"] == ["page_not_placed:page_rotated"]
    case = _write(tmp_path, "l.pdf", synth.build_pdf(CASES["c19_label_overrun"]["pages"]))
    assert _call(tg.TABLES_ARM, case, tmp_path)["warnings"] == [
        "table_not_placed:label_straddles_value_column"
    ]


def test_hostile_or_wrong_input_is_refused_not_defaulted(tmp_path: Path) -> None:
    good = synth.build_pdf(CASES["c01_two_columns"]["pages"])
    case = _write(tmp_path, "ok.pdf", good)
    for bad_index in (-1, 5, True, None, "0", 1.0):
        with pytest.raises(RunnerUnavailable):
            _call(tg.TABLES_ARM, {**case, "page_index": bad_index}, tmp_path)
    bad_hash = {**case, "source": {**case["source"], "sha256": "0" * 64}}
    with pytest.raises(ContractError):
        _call(tg.TABLES_ARM, bad_hash, tmp_path)
    notpdf = _write(tmp_path, "t.txt", b"12,345 11,002")
    with pytest.raises(PageRefused) as exc:
        _call(tg.TABLES_ARM, notpdf, tmp_path)
    assert exc.value.reason == "page_not_a_pdf"
    empty = _write(tmp_path, "empty.pdf", synth.build_pdf([synth.Page()]))
    with pytest.raises(PageRefused) as exc2:
        _call(tg.TABLES_ARM, empty, tmp_path)
    assert exc2.value.reason == "page_no_text_layer"
    escape = {**case, "source": {**case["source"], "path": "../ok.pdf"}}
    with pytest.raises(RunnerUnavailable):
        _call(tg.TABLES_ARM, escape, tmp_path)
    garbage = _write(tmp_path, "g.pdf", b"%PDF-1.7 not a pdf")
    with pytest.raises(Exception, match=r"."):  # PDFium refuses; run_screen records provider_error
        _call(tg.TABLES_ARM, garbage, tmp_path)


def test_non_finite_or_oversized_layer_is_a_signal_not_a_table(monkeypatch: Any) -> None:
    class FakeTextPage:
        raw = None

        def __init__(self, count: int) -> None:
            self._count = count

        def count_chars(self) -> int:
            return self._count

    with pytest.raises(tg.NotPlaced) as exc:
        tg._glyphs(FakeTextPage(tg.MAX_PAGE_CHARS + 1))
    assert exc.value.reason == "layer_char_count"
    with pytest.raises(tg.NotPlaced):
        tg._glyphs(FakeTextPage(-1))
    monkeypatch.setattr(pdfium_c, "FPDFText_GetUnicode", lambda *_: 0x110000)
    with pytest.raises(tg.NotPlaced) as exc2:
        tg._glyphs(FakeTextPage(1))
    assert exc2.value.reason == "layer_undecodable"
    monkeypatch.setattr(pdfium_c, "FPDFText_GetUnicode", lambda *_: 0xFFFD)
    with pytest.raises(tg.NotPlaced):
        tg._glyphs(FakeTextPage(1))


# --- pins and registration --------------------------------------------------------------------


def test_arms_are_registered_offline_and_have_no_runner() -> None:
    assert {tg.LINES_ARM, tg.TABLES_ARM} == OFFLINE_SCREEN_ARMS
    assert not OFFLINE_SCREEN_ARMS & set(EXTERNAL_RUNNERS)
    for arm in OFFLINE_SCREEN_ARMS:
        cand = tg.candidate_for(arm)
        cand.validate()  # a registered provider with an exact revision and config digest
        assert cand.endpoint is None
        assert not cand.allow_network
        assert len(cand.revision) == 64
    with pytest.raises(ContractError):
        tg.config_document("table_geometry_other")
    with pytest.raises(ContractError):
        rs.Candidate(**{**tg.candidate_for(tg.LINES_ARM).__dict__, "provider": "nope"}).validate()


def test_run_screen_has_no_default_call_for_an_offline_arm(tmp_path: Path) -> None:
    case = _write(tmp_path, "c01.pdf", synth.build_pdf(CASES["c01_two_columns"]["pages"]))
    with pytest.raises(ContractError, match="needs its own call hook"):
        rs._call(tg.candidate_for(tg.LINES_ARM), case, tmp_path)


def test_a_candidate_off_this_modules_pins_is_refused(tmp_path: Path) -> None:
    case = _write(tmp_path, "c01.pdf", synth.build_pdf(CASES["c01_two_columns"]["pages"]))
    base = tg.candidate_for(tg.TABLES_ARM).__dict__
    wrong_rev = rs.Candidate(**{**base, "revision": "b" * 64})
    wrong_cfg = rs.Candidate(**{**base, "config_sha256": "sha256:" + "3" * 64})
    other_arm = tg.candidate_for(tg.LINES_ARM)
    for cand in (wrong_rev, wrong_cfg, other_arm):
        with pytest.raises(ContractError):
            tg.make_call(tg.TABLES_ARM)(cand, case, tmp_path)


def test_config_digest_changes_with_a_constant(monkeypatch: Any) -> None:
    before = tg.candidate_for(tg.TABLES_ARM).config_sha256
    monkeypatch.setitem(tg.CONSTANTS, "PHRASE_GAP_EM", 2.0)
    assert tg.candidate_for(tg.TABLES_ARM).config_sha256 != before


def test_pypdfium2_pin_is_checked_and_fails_closed(monkeypatch: Any) -> None:
    monkeypatch.setattr(tg, "version", lambda _name: tg.PYPDFIUM2_PIN)
    assert tg.check_pin() == "5.13.0"
    monkeypatch.setattr(tg, "version", lambda _name: "4.30.0")
    with pytest.raises(ContractError, match=r"pinned to 5.13.0"):
        tg.check_pin()


# --- aggregates, end to end through run_screen ------------------------------------------------


def _manifest_and_gold(
    corpus: Path, pages: dict[str, bytes], fields: dict[str, list[dict[str, Any]]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    docs: list[dict[str, Any]] = []
    gold_rows: list[dict[str, Any]] = []
    for name, data in pages.items():
        (corpus / name).write_bytes(data)
        docs.append(
            {
                "doc_id": name,
                "source_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                "page_count": 1,
                "stratum": "s0",
                "language": "en",
                "document_class": "statement",
                "split": "dev",
            }
        )
        gold_rows.append(
            {
                "page_id": f"{name}#0",
                "truth": {"text": "", "blocks": [], "critical_fields": fields.get(name, [])},
            }
        )
    docs.append(
        {
            "doc_id": "holdout.pdf",  # never opened: the run is dev/tune only
            "source_sha256": "sha256:" + "9" * 64,
            "page_count": 1,
            "stratum": "s0",
            "language": "en",
            "document_class": "statement",
            "split": "holdout",
        }
    )
    return {"documents": docs, "manifest_sha256": "sha256:" + "0" * 64}, gold_rows


def _field(fid: str, value: str, anchor: str) -> dict[str, str]:
    return {"field_id": fid, "kind": "number", "value": value, "anchor": anchor}


def _scrambled_statement() -> bytes:
    """c01's table with its content stream reversed: PDFium's character stream puts each row's
    values before its label, so a reader of the stream finds the wrong number after a label."""
    page = synth.Page()
    synth.table(
        page,
        left=72,
        col_rights=[430, 520],
        top=700,
        rows=[
            {"values": ["2026", "2025"]},
            {"label": "Revenue", "values": ["12,345", "11,002"]},
            {"label": "Cost of revenue", "values": ["7,210", "6,998"]},
            {"label": "Gross profit", "values": ["5,135", "4,004"]},
        ],
    )
    page.ops.reverse()
    return synth.build_pdf([page])


@pytest.fixture
def run_dirs(tmp_path: Path, monkeypatch: Any) -> dict[str, Path]:
    # The installed pypdfium2 is not the 5.13.0 pin on this machine; the pin check has its own
    # test above. The run itself is exercised with the check satisfied.
    monkeypatch.setattr(tg, "check_pin", lambda: tg.PYPDFIUM2_PIN)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    return {
        "corpus": corpus,
        "out": tmp_path / "out",
        "cust": tmp_path / "custodian",
        "root": tmp_path,
    }


def _run(dirs: dict[str, Path], pages: dict[str, bytes], fields: dict[str, Any]) -> dict[str, Any]:
    manifest, gold_rows = _manifest_and_gold(dirs["corpus"], pages, fields)
    (dirs["root"] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (dirs["root"] / "gold.jsonl").write_text(
        "\n".join(json.dumps(r) for r in gold_rows) + "\n", encoding="utf-8"
    )
    return tg.run(
        manifest=dirs["root"] / "manifest.json",
        corpus_root=dirs["corpus"],
        gold_path=dirs["root"] / "gold.jsonl",
        access_log=dirs["root"] / "access.jsonl",
        out=dirs["out"],
        custodian_dir=dirs["cust"],
    )


def test_end_to_end_run_counts_with_denominators_and_keeps_text_out_of_out(
    run_dirs: dict[str, Path],
) -> None:
    pages = {
        "scrambled.pdf": _scrambled_statement(),
        "plain.pdf": synth.build_pdf(CASES["c01_two_columns"]["pages"]),
        "prose.pdf": synth.build_pdf(CASES["c22_prose_only"]["pages"]),
        "rotated.pdf": synth.build_pdf(CASES["c11_rotated_page"]["pages"]),
        "blank.pdf": synth.build_pdf([synth.Page()]),
    }
    fields = {
        "scrambled.pdf": [_field("r", "12345", "Revenue"), _field("c", "7210", "Cost of revenue")],
        "plain.pdf": [_field("r", "12345", "Revenue")],
        "prose.pdf": [_field("h", "1204", "headcount was")],
    }
    agg = _run(run_dirs, pages, fields)
    assert set(agg) == {
        "schema",
        "split",
        "pypdfium2",
        "arms",
        "pages",
        "criticalFields",
        "falseAcceptFields",
        "falseAcceptPages",
        "rescuedFields",
        "pagesWithPlacedTable",
        "tablesPlaced",
        "refusalsBySignal",
        "scorerFlagsByArm",
        "calibrated",
    }
    assert agg["split"] == "dev"
    assert agg["pages"] == {
        "total": 5,
        "compared": 4,
        "excluded": {"page_no_text_layer": 1},
    }
    # denominator: gold fields on compared pages only (the blank page has no text layer)
    assert agg["criticalFields"]["denominator"] == 4
    assert agg["criticalFields"]["linesExact"] < agg["criticalFields"]["tablesExact"]
    assert agg["rescuedFields"] >= 1
    assert agg["falseAcceptFields"] == 0
    assert agg["pagesWithPlacedTable"] == 2
    assert agg["refusalsBySignal"] == {"page_not_placed:page_rotated": 1}
    assert agg["calibrated"] is False
    # what --out holds: counts and fixed tokens, no page id, no document text
    written = (run_dirs["out"] / "aggregates.json").read_text(encoding="utf-8")
    assert json.loads(written) == agg
    for leak in ("scrambled", "plain.pdf", "Revenue", "12,345", "#0", "headcount"):
        assert leak not in written
    assert [p.name for p in run_dirs["out"].iterdir()] == ["aggregates.json"]
    assert (run_dirs["cust"] / "table_geometry_lines" / "raw").is_dir()
    assert json.loads((run_dirs["cust"] / "false_accept_pages.json").read_text()) == []


def test_run_refuses_existing_dirs_and_nested_dirs(run_dirs: dict[str, Path]) -> None:
    manifest, _ = _manifest_and_gold(run_dirs["corpus"], {}, {})
    root = run_dirs["root"]
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "gold.jsonl").write_text("", encoding="utf-8")
    common = {
        "manifest": root / "manifest.json",
        "corpus_root": run_dirs["corpus"],
        "gold_path": root / "gold.jsonl",
        "access_log": root / "access.jsonl",
    }
    with pytest.raises(ContractError, match="separate"):
        tg.run(**common, out=root / "o", custodian_dir=root / "o" / "c")
    with pytest.raises(ContractError, match="separate"):
        tg.run(**common, out=root / "o", custodian_dir=root / "o")
    (root / "taken").mkdir()
    with pytest.raises(ContractError, match="exists"):
        tg.run(**common, out=root / "taken", custodian_dir=root / "c")
    assert not (root / "c").exists()  # nothing was created before the refusal


def test_cli_refuses_with_exit_one_when_the_pin_is_off(
    tmp_path: Path, capsys: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(tg, "version", lambda _name: "4.30.0")
    argv = ["--manifest", "m", "--corpus-root", "c", "--gold", "g", "--access-log", "a"]
    rc = tg.main([*argv, "--out", str(tmp_path / "o"), "--custodian-dir", str(tmp_path / "c")])
    assert rc == 1
    assert "REFUSED: ContractError" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()


def _record(page_id: str, arm: str, raw_dir: Path, text: str, key: str) -> dict[str, Any]:
    data = (json.dumps({"text": text, "warnings": []}) + "\n").encode()
    (raw_dir / (key + ".json")).write_bytes(data)
    return {
        "page_id": page_id,
        "raw_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        "record_key": "sha256:" + key,
        "hard_failures": [],
        "critical": {"n": 1, "exact": 0, "accepted_errors": 0},
        "revision": "r" * 64,
        "config_sha256": "sha256:" + "c" * 64,
        "candidate_id": arm,
    }


def test_aggregate_counts_a_false_accept_and_names_its_page_only_in_the_custodian_list(
    tmp_path: Path,
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    gold = {
        "p#0": {"critical_fields": [_field("f", "5", "Total")]},
        "q#0": {"critical_fields": [_field("f", "5", "Total")]},
    }
    # p: right in A, wrong in B (a false accept); q: wrong in A, right in B (a rescue)
    a = [
        _record("p#0", "a", tmp_path / "a", "Total 5", "11"),
        _record("q#0", "a", tmp_path / "a", "Total 9", "12"),
    ]
    b = [
        _record("p#0", "b", tmp_path / "b", "Total 9", "21"),
        _record("q#0", "b", tmp_path / "b", "Total 5", "22"),
    ]
    agg, false_pages = tg.aggregate(
        gold=gold, lines=(a, tmp_path / "a"), tables=(b, tmp_path / "b")
    )
    assert false_pages == ["p#0"]
    assert agg["falseAcceptFields"] == 1
    assert agg["falseAcceptPages"] == 1
    assert agg["rescuedFields"] == 1
    assert agg["criticalFields"] == {"denominator": 2, "linesExact": 1, "tablesExact": 1}
    assert "p#0" not in json.dumps(agg)


def test_scorer_flags_do_not_exclude_a_page_and_are_counted_per_arm(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    gold = {"p#0": {"critical_fields": [_field("f", "5", "Total")]}}
    a = _record("p#0", "a", tmp_path / "a", "Total 5", "11")
    b = _record("p#0", "b", tmp_path / "b", "Total 9", "21")
    b["hard_failures"] = ["high_risk_numeric_below_threshold"]
    agg, false_pages = tg.aggregate(
        gold=gold, lines=([a], tmp_path / "a"), tables=([b], tmp_path / "b")
    )
    assert false_pages == ["p#0"]
    assert agg["pages"]["compared"] == 1 and agg["pages"]["excluded"] == {}
    assert agg["falseAcceptFields"] == 1
    assert agg["scorerFlagsByArm"] == {f"{tg.TABLES_ARM}:high_risk_numeric_below_threshold": 1}
    # rescue on a flagged page in arm A is counted too
    a2 = _record("p#0", "a", tmp_path / "a", "Total 9", "12")
    a2["hard_failures"] = ["severe_table_error"]
    b2 = _record("p#0", "b", tmp_path / "b", "Total 5", "22")
    agg, _ = tg.aggregate(gold=gold, lines=([a2], tmp_path / "a"), tables=([b2], tmp_path / "b"))
    assert agg["rescuedFields"] == 1 and agg["pages"]["compared"] == 1


def test_a_call_failure_or_unknown_token_still_excludes_or_refuses(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    gold = {"p#0": {"critical_fields": [_field("f", "5", "Total")]}}
    a = _record("p#0", "a", tmp_path / "a", "Total 5", "11")
    b = _record("p#0", "b", tmp_path / "b", "Total 9", "21")
    b["hard_failures"] = ["contract_failed"]
    agg, _ = tg.aggregate(gold=gold, lines=([a], tmp_path / "a"), tables=([b], tmp_path / "b"))
    assert agg["pages"]["compared"] == 0 and agg["pages"]["excluded"] == {"contract_failed": 1}
    b["hard_failures"] = ["not_a_known_token"]
    with pytest.raises(ContractError):
        tg.aggregate(gold=gold, lines=([a], tmp_path / "a"), tables=([b], tmp_path / "b"))


def test_duplicate_gold_field_ids_on_a_page_are_refused_not_miscounted(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    gold = {"p#0": {"critical_fields": [_field("f", "5", "Total"), _field("f", "7", "Tax")]}}
    a = _record("p#0", "a", tmp_path / "a", "Total 1 Tax 2", "11")
    b = _record("p#0", "b", tmp_path / "b", "Total 1 Tax 2", "21")
    with pytest.raises(ContractError, match="duplicate field_id"):
        tg.aggregate(gold=gold, lines=([a], tmp_path / "a"), tables=([b], tmp_path / "b"))


def test_aggregate_refuses_unpaired_pages_and_a_raw_that_changed(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    ra = _record("p#0", "a", tmp_path / "a", "Total 5", "11")
    rb = _record("q#0", "b", tmp_path / "b", "Total 5", "21")
    with pytest.raises(ContractError, match="same pages"):
        tg.aggregate(gold={}, lines=([ra], tmp_path / "a"), tables=([rb], tmp_path / "b"))
    rb = _record("p#0", "b", tmp_path / "b", "Total 5", "21")
    (tmp_path / "b" / "21.json").write_bytes(b'{"text": "tampered", "warnings": []}\n')
    gold = {"p#0": {"critical_fields": [_field("f", "5", "Total")]}}
    with pytest.raises(ContractError, match="differs from its record"):
        tg.aggregate(gold=gold, lines=([ra], tmp_path / "a"), tables=([rb], tmp_path / "b"))


def test_a_table_row_that_does_not_account_for_its_line_is_written_plain() -> None:
    """Text is never dropped to make a row: cells missing a phrase of the line fall back."""
    line = tg.Line(
        700.0,
        9.0,
        [tg.Phrase("Revenue", 0, 1), tg.Phrase("12,345", 5, 6, True), tg.Phrase("stray", 8, 9)],
    )
    table: dict[str, Any] = {
        "state": "placed",
        "left": 5.0,
        "rowBaselines": {0: 700.0},
        "cells": [
            {"row": 0, "col": 0, "span": 1, "text": "Revenue"},
            {"row": 0, "col": 1, "span": 1, "text": "12,345"},
        ],
    }
    assert tg.geometry_text(tg.PageRead("read", None, [line], [table])) == "Revenue 12,345 stray"
    table["cells"].append({"row": 0, "col": 2, "span": 1, "text": "stray"})
    assert (
        tg.geometry_text(tg.PageRead("read", None, [line], [table])) == "Revenue | 12,345 | stray"
    )
