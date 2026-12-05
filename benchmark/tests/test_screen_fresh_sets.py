"""dev2 / H2 selection and the filer-disjointness checker, on synthetic filers only."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from benchmark.screen import fresh_sets as fs
from benchmark.screen.manifest import SEC_LICENCE, freeze
from benchmark.v6.contracts import ContractError


def page(cik: int | str, tag: str = "") -> dict[str, Any]:
    data = f"synthetic-{cik}-{tag}".encode()
    return {
        "doc_id": f"sec-{cik}{tag}.pdf",
        "source_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        "byte_size": len(data),
        "page_count": 1,
        "stratum": "en_native",
        "language": "en",
        "document_class": "sec_10q_statement_print",
        "page_origin": "born_digital_html_print",
        "notes": "synthetic fixture",
        "rights": {
            "source_url": "https://example.invalid/synthetic",
            "licence_id": SEC_LICENCE,
            "licence_snapshot_sha256": "sha256:" + "a" * 64,
            "rights_class": "public_record",
            "redistribution": False,
            "recorded_by": "test",
            "recorded_at": "2026-12-06",
        },
        "provenance": {"adsh": f"0000{int(cik):06d}-26-000001", "cik": cik, "form": "10-Q"},
    }


def filers(start: int, n: int) -> list[dict[str, Any]]:
    return [page(c) for c in range(start, start + n)]


def prior() -> dict[str, Any]:
    return {"dev99": filers(1, 33), "holdout450_spent": filers(100, 150)}


def test_selection_is_fresh_disjoint_deterministic_and_sized() -> None:
    cands = filers(1, 33) + filers(100, 150) + filers(1000, 400)
    a = fs.select_fresh(cands, prior=prior(), salt="s")
    b = fs.select_fresh(list(reversed(cands)), prior=prior(), salt="s")
    assert len(a["dev2"]) == 60 and len(a["h2"]) == 225
    assert [d["doc_id"] for d in a["dev2"]] == [d["doc_id"] for d in b["dev2"]]
    assert [d["doc_id"] for d in a["h2"]] == [d["doc_id"] for d in b["h2"]]
    assert a["overlap_report"]["disjoint"] is True
    used = {int(d["provenance"]["cik"]) for d in a["dev2"] + a["h2"]}
    assert used.isdisjoint(set(range(1, 34)) | set(range(100, 250)))  # spent holdout never reused
    assert a["accounting"]["excluded_filer_used_before"] == 183
    assert a["accounting"]["unused_filers"] == 400


def test_a_different_salt_picks_a_different_draw() -> None:
    cands = filers(1000, 400)
    a = fs.select_fresh(cands, prior={}, salt="s1")
    b = fs.select_fresh(cands, prior={}, salt="s2")
    assert {d["doc_id"] for d in a["dev2"]} != {d["doc_id"] for d in b["dev2"]}


def test_insufficient_filers_stops_with_the_count_and_never_reuses_the_spent_holdout() -> None:
    cands = filers(1, 33) + filers(100, 150) + filers(1000, 200)  # 200 unused < 285
    with pytest.raises(fs.InsufficientFilers) as err:
        fs.select_fresh(cands, prior=prior(), salt="s")
    assert (err.value.available, err.value.needed) == (200, 285)
    assert err.value.accounting["excluded_filer_used_before"] == 183
    assert "never reused" in str(err.value)


def test_one_page_per_filer_even_when_a_filer_has_many_candidates() -> None:
    cands = [page(c, t) for c in range(1000, 1300) for t in ("a", "b", "c")]
    sel = fs.select_fresh(cands, prior={}, salt="s")
    ciks = [d["provenance"]["cik"] for d in sel["dev2"] + sel["h2"]]
    assert len(ciks) == len(set(ciks)) == 285


def test_leading_zeros_do_not_make_a_new_filer() -> None:
    cands = [page("0000001005"), page(1005, "x"), *filers(2000, 300)]
    sel = fs.select_fresh(cands, prior={"old": [page(1005, "old")]}, salt="s")
    assert all(int(d["provenance"]["cik"]) != 1005 for d in sel["dev2"] + sel["h2"])


def test_a_source_hash_used_before_is_excluded_even_under_a_new_filer() -> None:
    old = page(1, "z")
    twin = page(5000)
    twin["source_sha256"] = old["source_sha256"]
    sel = fs.select_fresh([twin, *filers(2000, 300)], prior={"old": [old]}, salt="s")
    assert sel["accounting"]["excluded_source_used_before"] == 1


def test_derived_pages_are_not_candidates() -> None:
    derived = {**page(1000, "d"), "derived_from": "sha256:" + "c" * 64}
    with pytest.raises(fs.InsufficientFilers) as err:
        fs.select_fresh([derived], prior={}, salt="s", n_dev2=1, n_h2=1)
    assert err.value.accounting["candidate_source_pages"] == 0


# ---- the checker, on its own ---------------------------------------------------------------


def test_overlap_is_found_by_filer_and_by_source_and_between_any_pair() -> None:
    a, b, c = filers(1, 5), filers(4, 5), filers(20, 5)
    report = fs.overlap_report({"a": a, "b": b, "c": c})
    assert report["disjoint"] is False and list(report["overlaps"]) == ["a|b"]
    assert report["overlaps"]["a|b"]["filers"] == ["4", "5"]
    with pytest.raises(ContractError, match=r"a\|b: 2 filer"):
        fs.require_disjoint({"a": a, "b": b, "c": c})


def test_same_source_bytes_under_two_filers_is_an_overlap() -> None:
    x, y = page(1), page(2)
    y["source_sha256"] = x["source_sha256"]
    report = fs.overlap_report({"x": [x], "y": [y]})
    assert report["overlaps"]["x|y"] == {"filers": [], "sources": [x["source_sha256"]]}


def test_a_derived_page_counts_against_its_source() -> None:
    src = page(1)
    derived = {**page(1, "d"), "derived_from": src["source_sha256"]}
    assert fs.overlap_report({"a": [src], "b": [derived]})["disjoint"] is False


def test_a_sec_document_without_a_filer_is_refused_not_skipped() -> None:
    bad = page(7)
    del bad["provenance"]["cik"]
    with pytest.raises(ContractError, match="cik"):
        fs.overlap_report({"a": [bad]})
    with pytest.raises(ContractError, match="non-empty"):
        fs.overlap_report({"a": []})


def test_manifests_and_lists_are_both_accepted() -> None:
    m = freeze(filers(1, 3), "s", "lpc_sec", split="dev")
    assert fs.overlap_report({"m": m, "l": filers(50, 3)})["disjoint"] is True


def test_freeze_fresh_binds_dev2_and_h2_through_the_existing_manifest_checks() -> None:
    dev99 = freeze(filers(1, 33), "s", "lpc_sec", split="dev")
    sel = fs.select_fresh(filers(1000, 400), prior={"dev99": dev99}, salt="s")
    frozen = fs.freeze_fresh(sel, "s", dev99)
    assert frozen["dev2"]["counts"]["dev_pages"] == 60
    assert frozen["h2"]["counts"]["holdout_pages"] == 225
    assert frozen["h2"]["disjoint_from_sha256"] == frozen["dev2"]["manifest_sha256"]


def test_freeze_fresh_refuses_a_dev2_that_overlaps_the_earlier_dev() -> None:
    dev99 = freeze(filers(1, 33), "s", "lpc_sec", split="dev")
    sel = {"dev2": filers(30, 60), "h2": filers(1000, 225)}  # filers 30..33 overlap
    with pytest.raises(ContractError, match="shares"):
        fs.freeze_fresh(sel, "s", dev99)


def test_exclusion_document_is_the_union_and_sorted(tmp_path: Path) -> None:
    doc = fs.exclusion_document({"a": filers(1, 3), "b": filers(2, 3)})
    assert len(doc["documents"]) == 4
    assert doc == fs.exclusion_document({"b": filers(2, 3), "a": filers(1, 3)})


def test_cli_check_exits_2_on_overlap_and_0_when_disjoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = {}
    for name, docs in {"a": filers(1, 3), "b": filers(3, 3), "c": filers(50, 3)}.items():
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps({"documents": copy.deepcopy(docs)}), encoding="utf-8")
    spec = lambda *ns: [x for n in ns for x in ("--set", f"{n}={paths[n]}")]  # noqa: E731
    assert fs.main(["check", *spec("a", "c")]) == 0
    assert fs.main(["check", *spec("a", "b")]) == 2
    assert "a|b" in capsys.readouterr().out
    out = tmp_path / "ex.json"
    assert fs.main(["exclusion", *spec("a", "c"), "--out", str(out)]) == 0
    assert len(json.loads(out.read_text("utf-8"))["documents"]) == 6
