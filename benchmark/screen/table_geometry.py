"""WO-E-TBL-P1: the text-layer geometry reader as a pinned, offline screen arm.

ADR-2026-11-23 (pdf-text-layer-tables) section 5. Two arms read the same dev-split pages through
``run_screen`` and are scored by reader v1 (``critical_fields``):

* ``table_geometry_lines``  - the page's text-layer text in PDFium character-stream order, which
  is what the CDR service emits as lines today.
* ``table_geometry_tables`` - the same page with every visual line of a page that holds a placed
  table rebuilt from glyph geometry and each placed table row written ``label | value | value``.
  A page with no placed table is arm A's text byte for byte.

No model, no render, no OCR, no network. Input is per-glyph data from PDFium only. Nothing here is
calibrated: every constant below was derived from the synthetic generator and from nothing else.

Reader, in ten lines (the P0 probe reader, moved here):
 1. Page gate: rotation != 0 or any glyph angle != 0 -> page not placed. A non-finite box,
    U+FFFD or NUL -> page not placed.
 2. Lines: non-space glyphs grouped by baseline (BASELINE_TOL_EM x font size).
 3. Phrases: a line splits where the gap between glyph boxes exceeds PHRASE_GAP_EM x font size;
    a lone currency sign joins the numeric phrase to its right; 3+ rule characters are a rule.
 4. Numeric phrase: one regular expression (currency, sign or parentheses, grouped digits, %).
 5. Body row: >= 2 phrases and a numeric one after the first, or >= 2 numeric phrases.
 6. Runs: consecutive lines at one font size with gaps <= BLOCK_GAP_EM x size; a run with
    >= MIN_BODY_ROWS body rows holds a table from its first to its last body row.
 7. Columns: x-intervals of the body rows' non-label phrases, merged where they overlap; a
    text-only band right of a numeric band splits the block into side-by-side tables.
 8. Header: extend upward from the first body row over lines whose phrases all place.
 9. Placement: a phrase left of band 0 is the label (col 0); any other phrase must overlap
    exactly one band; a non-numeric header phrase may overlap a contiguous run of bands (span).
10. Refusal (table not placed): a phrase straddling the label edge, a value in 0 or >= 2 bands,
    two phrases of one line in one band, or two adjacent bands never both filled in a body row.

Known false accepts (synthetic, ADR section 3.4): a caption at table size and row pitch directly
above a table (c20) and two tables stacked at row pitch (c21) are placed wrongly; geometry has no
signal for them. Labels are per visual line (a wrapped label keeps its last line only).

Run (operator step on the dev split, after review; this lane never ran it on a real page)::

    PYTHONUTF8=1 py -3.13 -m benchmark.screen.table_geometry \\
      --manifest MANIFEST.json --corpus-root CORPUS --gold gold.dev.jsonl \\
      --access-log ACCESS.jsonl --out NEW_EMPTY_DIR --custodian-dir NEW_EMPTY_DIR_ELSEWHERE

``--out`` receives ``aggregates.json`` only (counts and fixed tokens, no page id, no text).
``aggregates.json`` (schema ``tavonel.table_geometry_run.v1``): ``schema``, ``split`` (always
``dev``), ``pypdfium2`` (the pin), ``arms`` (revision and config digest per arm), ``pages``
(``total``, ``compared``, ``excluded`` by reason token), ``criticalFields`` (``denominator`` =
gold fields on compared pages, ``linesExact``, ``tablesExact``), ``falseAcceptFields`` (right in
arm A, wrong in arm B), ``falseAcceptPages``, ``rescuedFields`` (the reverse),
``pagesWithPlacedTable``, ``tablesPlaced``, ``refusalsBySignal`` (fixed tokens from this module)
and ``calibrated`` (always false).

``--custodian-dir`` receives raw outputs, run records and the false-accept page ids; it holds
document text and stays with the custodian. The split is ``dev`` and the purpose ``tune``: the
holdout is never opened.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from itertools import pairwise
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

from benchmark.runners.base import RunnerUnavailable
from benchmark.runners.native import _source_path
from benchmark.runners.registry import OFFLINE_SCREEN_ARMS
from benchmark.runners.vlm import PageRefused
from benchmark.screen.critical_fields import score_critical_fields
from benchmark.screen.manifest import HoldoutGuard
from benchmark.screen.run_screen import Candidate, run_screen
from benchmark.screen.s0 import Driver, Exit
from benchmark.screen.select_5h import failure_class
from benchmark.v6.contracts import ContractError, canonical_sha256

PYPDFIUM2_PIN = "5.13.0"  # the CDR image's pin (quarantine-sidecar/cdr-cloudrun/requirements.txt)
LINES_ARM = "table_geometry_lines"
TABLES_ARM = "table_geometry_tables"
SCHEMA = "tavonel.table_geometry_run.v1"

# Constants: none calibrated; each derived from the synthetic generator (ADR section 3.3).
BASELINE_TOL_EM = 0.2
PHRASE_GAP_EM = 1.0
WORD_SPACE_EM = 0.15  # only joins text with a space; never decides a cell
BLOCK_GAP_EM = 2.0
MIN_BODY_ROWS = 2
ANGLE_TOL = 1e-3
MAX_PAGE_CHARS = 200_000  # the CDR service's own ceiling (text_layer.MAX_PAGE_CHARS)
MAX_SOURCE_BYTES = 64 * 1024 * 1024
CONSTANTS: dict[str, float] = {
    "BASELINE_TOL_EM": BASELINE_TOL_EM,
    "PHRASE_GAP_EM": PHRASE_GAP_EM,
    "WORD_SPACE_EM": WORD_SPACE_EM,
    "BLOCK_GAP_EM": BLOCK_GAP_EM,
    "MIN_BODY_ROWS": MIN_BODY_ROWS,
    "ANGLE_TOL": ANGLE_TOL,
    "MAX_PAGE_CHARS": MAX_PAGE_CHARS,
}

CURRENCY = {"$", "€", "£", "¥", "₩"}
_MINUS, _EN, _EM = chr(0x2212), chr(0x2013), chr(0x2014)  # minus sign, en dash, em dash
_CUR = "$" + chr(0x20AC) + chr(0xA3) + chr(0xA5) + chr(0x20A9)
VALUE = re.compile(
    rf"^[{_CUR}]?\(?[-{_MINUS}]?[{_CUR}]?(\d{{1,3}}(,\d{{3}})+|\d+)(\.\d+)?%?\)?$"
    rf"|^[-{_EN}{_EM}]$|^%$"
)
RULE = re.compile(rf"^[_=\-{_EN}{_EM}]{{3,}}$")


class NotPlaced(Exception):
    """The page or the table cannot be placed; ``reason`` is a fixed token, never page text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Glyph:
    ch: str
    left: float
    bottom: float
    right: float
    top: float
    oy: float
    size: float


@dataclass
class Phrase:
    text: str
    left: float
    right: float
    numeric: bool = False
    rule: bool = False


@dataclass
class Line:
    baseline: float
    size: float
    phrases: list[Phrase] = field(default_factory=list)

    def body(self) -> bool:
        ph = [p for p in self.phrases if not p.rule]
        if len(ph) < 2:
            return False
        return any(p.numeric for p in ph[1:]) or sum(p.numeric for p in ph) >= 2


@dataclass
class PageRead:
    """What the reader saw on one page. ``state`` is ``read`` or ``page_not_placed``."""

    state: str
    reason: str | None
    lines: list[Line]
    tables: list[dict[str, Any]]


# --- pins -------------------------------------------------------------------------------------


def check_pin() -> str:
    """Return the installed pypdfium2 version; refuse (ContractError) unless it is the pin."""
    try:
        installed = version("pypdfium2")
    except PackageNotFoundError as exc:
        raise ContractError("pypdfium2 is not installed") from exc
    if installed != PYPDFIUM2_PIN:
        raise ContractError(
            f"pypdfium2 {installed} is installed; this arm is pinned to {PYPDFIUM2_PIN}"
        )
    return installed


def module_revision() -> str:
    """The arm's revision: the sha256 (64 hex) of this module's own bytes."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def config_document(arm: str) -> dict[str, Any]:
    if arm not in OFFLINE_SCREEN_ARMS:
        raise ContractError(f"{arm!r} is not a registered offline screen arm")
    return {
        "arm": arm,
        "reader": "table_geometry_v1",
        "pypdfium2": PYPDFIUM2_PIN,
        "constants": CONSTANTS,
        "text": "charstream" if arm == LINES_ARM else "geometry_lines_pipe_rows",
    }


def candidate_for(arm: str) -> Candidate:
    return Candidate(
        candidate_id=arm,
        provider=arm,
        revision=module_revision(),
        image_digest="sha256:" + "0" * 64,  # no image: code only; the revision is the module hash
        config_sha256=canonical_sha256(config_document(arm)),
    )


def _check_candidate(candidate: Candidate) -> None:
    """The one place a candidate is held to this module's pins (revision and config digest)."""
    candidate.validate()
    want = candidate_for(candidate.provider)
    if (candidate.revision, candidate.config_sha256) != (want.revision, want.config_sha256):
        raise ContractError("candidate is not this module's revision and config")


# --- reader -----------------------------------------------------------------------------------


def _glyphs(textpage: Any) -> list[Glyph]:
    count = textpage.count_chars()
    if count < 0 or count > MAX_PAGE_CHARS:
        raise NotPlaced("layer_char_count")
    out: list[Glyph] = []
    x, y = ctypes.c_double(), ctypes.c_double()
    for i in range(count):
        unit = pdfium_c.FPDFText_GetUnicode(textpage.raw, i)
        if unit in (0, 0xFFFD) or unit > 0x10FFFF:
            raise NotPlaced("layer_undecodable")
        ch = chr(unit)
        if ch.isspace() or unit < 32:
            continue
        angle = float(pdfium_c.FPDFText_GetCharAngle(textpage.raw, i))
        if angle < 0 or not math.isfinite(angle):
            raise NotPlaced("layer_angle_unavailable")
        if min(angle, 2 * math.pi - angle) > ANGLE_TOL:
            raise NotPlaced("glyph_rotated")
        if not pdfium_c.FPDFText_GetCharOrigin(textpage.raw, i, ctypes.byref(x), ctypes.byref(y)):
            raise NotPlaced("layer_origin_unavailable")
        left, bottom, right, top = textpage.get_charbox(i, loose=True)
        size = float(pdfium_c.FPDFText_GetFontSize(textpage.raw, i))
        values = (left, bottom, right, top, x.value, y.value, size)
        if not all(math.isfinite(v) for v in values) or size <= 0:
            raise NotPlaced("layer_geometry_not_finite")
        out.append(Glyph(ch, left, bottom, right, top, y.value, size))
    return out


def _phrase(gs: list[Glyph]) -> Phrase:
    parts = [gs[0].ch]
    for a, b in pairwise(gs):
        parts.append((" " if b.left - a.right > WORD_SPACE_EM * b.size else "") + b.ch)
    text = "".join(parts)
    return Phrase(text, gs[0].left, gs[-1].right, bool(VALUE.match(text)), bool(RULE.match(text)))


def _lines(glyphs: list[Glyph]) -> list[Line]:
    grouped: list[list[Glyph]] = []
    for g in sorted(glyphs, key=lambda g: (-g.oy, g.left)):
        if grouped and abs(grouped[-1][0].oy - g.oy) <= BASELINE_TOL_EM * g.size:
            grouped[-1].append(g)
        else:
            grouped.append([g])
    out = []
    for gs in grouped:
        gs.sort(key=lambda g: g.left)
        sizes = [round(g.size, 2) for g in gs]
        size = Counter(sizes).most_common(1)[0][0]
        phrases: list[Phrase] = []
        cur: list[Glyph] = []
        for g in gs:
            if cur and g.left - cur[-1].right > PHRASE_GAP_EM * max(g.size, cur[-1].size):
                phrases.append(_phrase(cur))
                cur = []
            cur.append(g)
        phrases.append(_phrase(cur))
        merged: list[Phrase] = []
        for ph in phrases:  # a lone currency sign joins the numeric phrase to its right
            if merged and merged[-1].text in CURRENCY and ph.numeric:
                prev = merged.pop()
                ph = Phrase(prev.text + ph.text, prev.left, ph.right, True)
            merged.append(ph)
        out.append(Line(gs[0].oy, size, merged))
    return out


def _overlaps(p: Phrase, band: tuple[float, float]) -> bool:
    return p.left <= band[1] and band[0] <= p.right


def _bands(phrases: list[Phrase]) -> list[list[Any]]:
    bands: list[list[Any]] = []  # [left, right, all_non_numeric]
    for p in sorted(phrases, key=lambda p: p.left):
        if bands and p.left <= bands[-1][1]:
            bands[-1][1] = max(bands[-1][1], p.right)
            bands[-1][2] = bands[-1][2] and not p.numeric
        else:
            bands.append([p.left, p.right, not p.numeric])
    return bands


def _value_phrases(body: list[Line]) -> list[Phrase]:
    out: list[Phrase] = []
    for ln in body:
        ph = [p for p in ln.phrases if not p.rule]
        out.extend(ph[1:] if not ph[0].numeric else ph)
    return out


def _label_and_values(line: Line, edge: float) -> tuple[list[Phrase], list[Phrase]]:
    labels, values = [], []
    for p in line.phrases:
        if p.rule:
            continue
        if p.right < edge:
            labels.append(p)
        elif p.left < edge:
            raise NotPlaced("label_straddles_value_column")
        else:
            values.append(p)
    return labels, values


def _place_line(line: Line, bands: list[list[Any]], header: bool) -> list[tuple[int, int, str]]:
    labels, values = _label_and_values(line, bands[0][0])
    cells: list[tuple[int, int, str]] = []
    if labels:
        cells.append((0, 1, " ".join(p.text for p in labels)))
    used: set[int] = set()
    for p in values:
        hit = [i for i, b in enumerate(bands) if _overlaps(p, (b[0], b[1]))]
        if not hit:
            raise NotPlaced("value_outside_columns")
        if len(hit) > 1 and (p.numeric or not header):
            raise NotPlaced("value_in_two_columns")
        if used & set(hit):
            raise NotPlaced("two_values_one_column")
        used.update(hit)
        cells.append((hit[0] + 1, len(hit), p.text))
    return cells


def _table(lines: list[Line], first_body: int, last_body: int) -> dict[str, Any]:
    """One table from lines[first_body..last_body] plus header lines above; raises NotPlaced."""
    body = [ln for ln in lines[first_body : last_body + 1] if ln.body()]
    bands = _bands(_value_phrases(body))
    for a, b in pairwise(bands):
        if not any(
            any(_overlaps(p, (a[0], a[1])) for p in ln.phrases)
            and any(_overlaps(p, (b[0], b[1])) for p in ln.phrases)
            for ln in body
        ):
            raise NotPlaced("column_split_ambiguous")
    rows: dict[int, list[tuple[int, int, str]]] = {}
    for k in range(first_body, last_body + 1):
        rows[k - first_body] = _place_line(lines[k], bands, header=False)
    k = first_body - 1
    while (
        k >= 0
        and lines[k + 1].baseline - lines[k].baseline <= BLOCK_GAP_EM * lines[k].size
        and lines[k].size == lines[first_body].size
    ):
        try:
            rows[k - first_body] = _place_line(lines[k], bands, header=True)
        except NotPlaced:
            break
        k -= 1
    cells = [
        {"row": r, "col": c, "span": s, "text": t}
        for r, cs in sorted(rows.items())
        for c, s, t in cs
    ]
    row_baselines = {r: lines[first_body + r].baseline for r, cs in rows.items() if cs}
    return {
        "state": "placed",
        "columns": len(bands),
        "cells": cells,
        "left": bands[0][0],
        "rowBaselines": row_baselines,
    }


def _split_points(lines: list[Line], first_body: int, last_body: int) -> list[float]:
    """Left edges of text-only bands right of a numeric band: side-by-side table starts."""
    body = [ln for ln in lines[first_body : last_body + 1] if ln.body()]
    cuts: list[float] = []
    seen_numeric = False
    for b in _bands(_value_phrases(body)):
        if b[2] and seen_numeric:
            cuts.append(b[0])
            seen_numeric = False
        elif not b[2]:
            seen_numeric = True
    return cuts


def _partition(lines: list[Line], lo: float, hi: float) -> list[Line]:
    out = []
    for ln in lines:
        ph = []
        for p in ln.phrases:
            if p.left >= lo and p.right < hi:
                ph.append(p)
            elif p.right >= lo and p.left < hi:
                raise NotPlaced("phrase_crosses_table_split")
        out.append(Line(ln.baseline, ln.size, ph))
    return out


def _runs(lines: list[Line]) -> list[tuple[int, int]]:
    runs, start = [], 0
    for i in range(1, len(lines) + 1):
        if (
            i == len(lines)
            or lines[i].size != lines[i - 1].size
            or lines[i - 1].baseline - lines[i].baseline > BLOCK_GAP_EM * lines[i].size
        ):
            runs.append((start, i - 1))
            start = i
    return runs


def _sub_tables(part: list[Line], lo: int, hi: int) -> list[dict[str, Any]]:
    keep = [ln for ln in part[lo : hi + 1] if ln.phrases]
    idx = [i for i, ln in enumerate(keep) if ln.body()]
    if len(idx) < MIN_BODY_ROWS:
        return [{"state": "not_placed", "reason": "side_part_without_body_rows"}]
    return [_table(keep, idx[0], idx[-1])]


def _tables_in(lines: list[Line]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lo, hi in _runs(lines):
        idx = [i for i in range(lo, hi + 1) if lines[i].body()]
        if len(idx) < MIN_BODY_ROWS:
            continue
        try:
            cuts = _split_points(lines, idx[0], idx[-1])
            if not cuts:
                out.append(_table(lines, idx[0], idx[-1]))
                continue
            edges = [-math.inf, *cuts, math.inf]
            for a, b in pairwise(edges):
                out.extend(_sub_tables(_partition(lines, a, b), lo, hi))
        except NotPlaced as exc:
            out.append({"state": "not_placed", "reason": exc.reason})
    return out


def read_textpage(page: Any, textpage: Any) -> PageRead:
    """Read one page's tables. Never raises NotPlaced: a page it cannot place says why."""
    try:
        if page.get_rotation() != 0:
            raise NotPlaced("page_rotated")
        lines = _lines(_glyphs(textpage))
    except NotPlaced as exc:
        return PageRead("page_not_placed", exc.reason, [], [])
    return PageRead("read", None, lines, _tables_in(lines))


def read_pdf(data: bytes) -> list[dict[str, Any]]:
    """Per page ``{"pageNumber1", "state", "reason", "tables"}`` (the probe's shape)."""
    doc = pdfium.PdfDocument(data)
    try:
        out = []
        for i in range(len(doc)):
            page = doc[i]
            textpage = page.get_textpage()
            try:
                r = read_textpage(page, textpage)
            finally:
                textpage.close()
                page.close()
            out.append(
                {"pageNumber1": i + 1, "state": r.state, "reason": r.reason, "tables": r.tables}
            )
        return out
    finally:
        doc.close()


# --- the two arms' text -----------------------------------------------------------------------


def _fingerprint(texts: list[str]) -> Counter[str]:
    return Counter("".join(texts).replace(" ", ""))


def geometry_text(read: PageRead) -> str:
    """Arm B text for a page that holds at least one placed table (see the module docstring).

    A line whose baseline is a placed table row is written from that row's cells, ``|``
    separated; any other line is its phrases joined by a space. If a table row's cells do not
    account for exactly the line's non-rule characters, the line is written plain: text is never
    dropped to make a row.
    """
    placed = sorted((t for t in read.tables if t["state"] == "placed"), key=lambda t: t["left"])
    out = []
    for ln in read.lines:
        phrases = [p.text for p in ln.phrases if not p.rule]
        cells: list[str] = []
        for t in placed:
            if ln.baseline in t["rowBaselines"].values():
                r = next(r for r, b in t["rowBaselines"].items() if b == ln.baseline)
                cells += [c["text"] for c in t["cells"] if c["row"] == r]
        if cells and _fingerprint(cells) == _fingerprint(phrases):
            out.append(" | ".join(cells))
        else:
            out.append(" ".join(phrases))
    return "\n".join(out)


def _open_page(case: Mapping[str, Any], corpus_root: Path) -> tuple[Any, str]:
    path, source = _source_path(dict(case), corpus_root)
    if path.suffix.lower() != ".pdf":
        raise PageRefused("page_not_a_pdf")
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise PageRefused("page_source_over_byte_cap")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise ContractError("source bytes differ from the case's sha256")
    index = case.get("page_index")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise RunnerUnavailable("table geometry case needs a non-negative page_index")
    doc = pdfium.PdfDocument(data)
    if index >= len(doc):
        doc.close()
        raise RunnerUnavailable("table geometry page index is outside the source")
    return doc, source["sha256"]


def make_call(arm: str) -> Callable[[Candidate, dict[str, Any], Path], dict[str, Any]]:
    """The ``call`` hook for ``run_screen``. Held to this module's pins on every page."""
    if arm not in OFFLINE_SCREEN_ARMS:
        raise ContractError(f"{arm!r} is not a registered offline screen arm")

    def call(candidate: Candidate, case: dict[str, Any], corpus_root: Path) -> dict[str, Any]:
        if candidate.provider != arm:
            raise ContractError("candidate is not this arm")
        _check_candidate(candidate)
        doc, digest = _open_page(case, corpus_root)
        try:
            page = doc[case["page_index"]]
            textpage = page.get_textpage()
            try:
                count = textpage.count_chars()
                if count < 0 or count > MAX_PAGE_CHARS:
                    raise PageRefused("page_layer_char_count")
                text = textpage.get_text_range(0, count) if count else ""
                if not any(c.isalnum() for c in text):
                    raise PageRefused("page_no_text_layer")
                warnings: list[str] = []
                if arm == TABLES_ARM:
                    read = read_textpage(page, textpage)
                    if read.state != "read":
                        warnings.append(f"page_not_placed:{read.reason}")
                    for t in read.tables:
                        warnings.append(
                            "table_placed"
                            if t["state"] == "placed"
                            else f"table_not_placed:{t['reason']}"
                        )
                    if any(t["state"] == "placed" for t in read.tables):
                        text = geometry_text(read)
            finally:
                textpage.close()
                page.close()
        finally:
            doc.close()
        block_id = f"{arm}-page-{case['page_index'] + 1}-block-1"
        return {
            "schema_version": "1.0",
            "benchmark_case_id": str(case["benchmark_case_id"]),
            "provider": arm,
            "model_revision": candidate.revision,
            "text": text,
            "reading_order": [block_id],
            "blocks": [
                {
                    "block_id": block_id,
                    "type": "paragraph",
                    "text": text,
                    "origin": "native_extracted",
                    "source_refs": [
                        {"page_index": case["page_index"], "bbox1000": [0, 0, 1000, 1000]}
                    ],
                }
            ],
            "generated_claims": [],
            "metrics": {"latency_ms": 0.0, "gpu_seconds": 0.0, "estimated_cost_usd": 0.0},
            "warnings": warnings,
            "source_sha256": digest,
        }

    return call


# --- run and aggregates -----------------------------------------------------------------------


def _raw(raw_dir: Path, rec: Mapping[str, Any]) -> dict[str, Any] | None:
    if rec["raw_sha256"] is None:
        return None
    data = (raw_dir / (str(rec["record_key"]).removeprefix("sha256:") + ".json")).read_bytes()
    if "sha256:" + hashlib.sha256(data).hexdigest() != rec["raw_sha256"]:
        raise ContractError(f"{rec['page_id']}: raw output differs from its record")
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ContractError(f"{rec['page_id']}: raw output is not an object")
    return parsed


def aggregate(
    *,
    gold: Mapping[str, Mapping[str, Any]],
    lines: tuple[list[dict[str, Any]], Path],
    tables: tuple[list[dict[str, Any]], Path],
) -> tuple[dict[str, Any], list[str]]:
    """Aggregates (counts and fixed tokens only) and the page ids of false accepts.

    A page is compared when both arms produced an output with no call or contract failure;
    every other page is counted under its failure token, so the denominator is stated.
    Scorer flags (select_5h.SCORER_FLAGS) never exclude a page; they are counted per arm. A
    false accept is a gold field right in arm A and wrong in arm B; a rescue is the reverse.
    """
    recs_a = {r["page_id"]: r for r in lines[0]}
    recs_b = {r["page_id"]: r for r in tables[0]}
    if set(recs_a) != set(recs_b):
        raise ContractError("the two arms did not read the same pages")
    excluded: Counter[str] = Counter()
    exact = {LINES_ARM: 0, TABLES_ARM: 0}
    total = fields_wrong_b = rescued = compared = placed_pages = placed_tables = 0
    refusals: Counter[str] = Counter()
    scorer_flags: Counter[str] = Counter()
    false_accept_pages: list[str] = []
    for page_id in sorted(recs_a):
        ra, rb = recs_a[page_id], recs_b[page_id]
        raw_a, raw_b = _raw(lines[1], ra), _raw(tables[1], rb)
        # A call or contract failure excludes the page; a scorer flag never does (5H-10).
        # failure_class refuses a token it does not know.
        bad = [
            t for t in (*ra["hard_failures"], *rb["hard_failures"]) if failure_class(t) is not None
        ]
        if raw_a is None or raw_b is None or bad or ra["critical"] is None:
            excluded[bad[0] if bad else "no_output"] += 1
            continue
        compared += 1
        for arm, rec in ((LINES_ARM, ra), (TABLES_ARM, rb)):
            for flag in rec["hard_failures"]:
                scorer_flags[f"{arm}:{flag}"] += 1
        fields = gold[page_id].get("critical_fields") or []
        ids = [str(f["field_id"]) for f in fields]
        if len(set(ids)) != len(ids):
            raise ContractError(f"{page_id}: gold has a duplicate field_id on one page")
        score_a = score_critical_fields(fields, str(raw_a["text"]))
        score_b = score_critical_fields(fields, str(raw_b["text"]))
        wrong_a, wrong_b = set(score_a.mismatched), set(score_b.mismatched)
        total += len(fields)
        exact[LINES_ARM] += score_a.exact
        exact[TABLES_ARM] += score_b.exact
        fa, rescue = wrong_b - wrong_a, wrong_a - wrong_b
        fields_wrong_b += len(fa)
        rescued += len(rescue)
        if fa:
            false_accept_pages.append(page_id)
        n_placed = 0
        for w in raw_b["warnings"]:
            if w == "table_placed":
                n_placed += 1
            else:
                refusals[w] += 1
        placed_tables += n_placed
        placed_pages += n_placed > 0
    out = {
        "schema": SCHEMA,
        "split": "dev",
        "pypdfium2": PYPDFIUM2_PIN,
        "arms": {
            arm: {"revision": rs[0][0]["revision"], "config_sha256": rs[0][0]["config_sha256"]}
            for arm, rs in ((LINES_ARM, lines), (TABLES_ARM, tables))
            if rs[0]
        },
        "pages": {
            "total": len(recs_a),
            "compared": compared,
            "excluded": dict(sorted(excluded.items())),
        },
        "criticalFields": {
            "denominator": total,
            "linesExact": exact[LINES_ARM],
            "tablesExact": exact[TABLES_ARM],
        },
        "falseAcceptFields": fields_wrong_b,
        "falseAcceptPages": len(false_accept_pages),
        "rescuedFields": rescued,
        "pagesWithPlacedTable": placed_pages,
        "tablesPlaced": placed_tables,
        "refusalsBySignal": dict(sorted(refusals.items())),
        "scorerFlagsByArm": dict(sorted(scorer_flags.items())),
        "calibrated": False,
    }
    return out, false_accept_pages


def _new_dir(path: Path, label: str) -> None:
    if path.exists():
        raise ContractError(f"{label} {path} exists; it must be new")
    path.mkdir(parents=True)


def run(
    *,
    manifest: Path,
    corpus_root: Path,
    gold_path: Path,
    access_log: Path,
    out: Path,
    custodian_dir: Path,
) -> dict[str, Any]:
    check_pin()
    resolved_out, resolved_cust = out.resolve(), custodian_dir.resolve()
    if (
        resolved_out == resolved_cust
        or resolved_out in resolved_cust.parents
        or (resolved_cust in resolved_out.parents)
    ):
        raise ContractError("--out and --custodian-dir must be separate directories")
    document = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ContractError("manifest is not a JSON object")
    try:
        gold = Driver._gold(gold_path)
    except Exit as exc:
        raise ContractError(f"gold refused: {exc}") from exc
    _new_dir(out, "--out")
    _new_dir(custodian_dir, "--custodian-dir")
    guard = HoldoutGuard(document, access_log)
    results: dict[str, tuple[list[dict[str, Any]], Path]] = {}
    for arm in (LINES_ARM, TABLES_ARM):
        raw_dir = custodian_dir / arm / "raw"
        records = run_screen(
            guard=guard,
            split="dev",
            purpose="tune",
            candidate=candidate_for(arm),
            corpus_root=corpus_root,
            gold=gold,
            raw_dir=raw_dir,
            records_path=custodian_dir / arm / "records.jsonl",
            call=make_call(arm),
        )
        results[arm] = (records, raw_dir)
    aggregates, false_pages = aggregate(
        gold=gold, lines=results[LINES_ARM], tables=results[TABLES_ARM]
    )
    with (custodian_dir / "false_accept_pages.json").open("x", encoding="utf-8") as fh:
        fh.write(json.dumps(false_pages, indent=1) + "\n")
    with (out / "aggregates.json").open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(aggregates, indent=1, sort_keys=True) + "\n")
    return aggregates


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m benchmark.screen.table_geometry")
    for name in ("manifest", "corpus-root", "gold", "access-log", "out", "custodian-dir"):
        ap.add_argument("--" + name, type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        aggregates = run(
            manifest=a.manifest,
            corpus_root=a.corpus_root,
            gold_path=a.gold,
            access_log=a.access_log,
            out=a.out,
            custodian_dir=a.custodian_dir,
        )
    except (
        ValueError,
        KeyError,
        OSError,
        RunnerUnavailable,
    ) as exc:  # ContractError is a ValueError
        print(f"REFUSED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(aggregates, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
