"""A0 incumbent harness: the production rule, a fake engine, no network, no RapidOCR needed."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from same_condition import a0, runner
from same_condition.a0 import A0Provider, read_document

from benchmark.runners.base import RunnerUnavailable


class FakePages:
    def __init__(self, native: list[str]) -> None:
        self.native, self.count = native, len(native)

    def native_text(self, index: int) -> str:
        return self.native[index]

    def render_png(self, index: int) -> bytes:
        return f"png-{index}".encode()


class Engine:
    def __init__(self) -> None:
        self.calls: list[bytes] = []

    def __call__(self, png: bytes) -> list[tuple[str, float]]:
        self.calls.append(png)
        return [(f"ocr {png.decode()}", 0.9), ("  ", 0.1), ("line two", 0.8)]


def test_a_document_with_any_native_text_is_read_from_the_text_layer_alone() -> None:
    engine = Engine()
    reads = read_document(FakePages(["Revenue 12", "", "Total 99"]), lambda: engine.__call__)
    assert [r.path for r in reads] == ["native"] * 3
    assert [r.text for r in reads] == ["Revenue 12", "", "Total 99"]
    assert engine.calls == []  # the middle page is a hole the incumbent really has


def test_a_document_with_no_text_layer_is_rasterised_page_by_page() -> None:
    engine = Engine()
    reads = read_document(FakePages(["", " "]), lambda: engine.__call__)
    assert engine.calls == [b"png-0", b"png-1"]
    assert reads[0].path == "raster" and reads[0].text == "ocr png-0\nline two"
    assert reads[1].lines == 2


def test_the_engine_is_built_only_when_a_raster_pass_is_needed() -> None:
    def never() -> Any:
        raise AssertionError("engine built for a born-digital document")

    assert read_document(FakePages(["text"]), never)[0].text == "text"


def test_real_engine_refuses_without_rapidocr_or_without_pinned_params() -> None:
    with pytest.raises(RunnerUnavailable):
        a0.load_engine()


def plan(tmp_path: Path, pdf: bytes, pages: int) -> dict[str, Any]:
    (tmp_path / "d.pdf").write_bytes(pdf)
    case = {
        "source": {
            "path": "d.pdf",
            "sha256": hashlib.sha256(pdf).hexdigest(),
            "content_type": "application/pdf",
            "filename": "d.pdf",
        }
    }
    return {
        "corpus_root": str(tmp_path),
        "cases": {f"d-p{i}": {**case, "page_index": i} for i in range(pages)},
        "outputs_dir": str(tmp_path / "out"),
    }


def test_provider_scores_a_hole_as_a_semantic_failure_and_stores_every_page(
    tmp_path: Path,
) -> None:
    p = A0Provider(
        plan(tmp_path, b"%PDF fake", 3),
        engine=lambda: Engine().__call__,
        pages_of=lambda _data: FakePages(["Revenue 12", "", "Total 99"]),
    )
    results = [p.run(f"d-p{i}") for i in range(3)]
    assert [r.failure for r in results] == [None, "semantic", None]
    assert results[1].reason == "empty_page_text"
    assert all(r.usd_actual == 0.0 for r in results)
    assert len(list((tmp_path / "out" / "a0_incumbent").glob("*.json"))) == 3
    assert p.store.manifest_sha256()


def test_the_document_is_opened_once_for_all_its_pages(tmp_path: Path) -> None:
    opened: list[int] = []

    def pages_of(_data: bytes) -> FakePages:
        opened.append(1)
        return FakePages(["a", "b"])

    p = A0Provider(plan(tmp_path, b"%PDF x", 2), pages_of=pages_of)
    p.run("d-p0")
    p.run("d-p1")
    assert opened == [1]


def test_a_page_the_plan_does_not_list_is_refused(tmp_path: Path) -> None:
    p = A0Provider(plan(tmp_path, b"%PDF x", 1), pages_of=lambda _d: FakePages(["a"]))
    with pytest.raises(runner.Refused, match="no pdf page"):
        p.run("unknown")


def test_a_tampered_source_is_refused_by_the_sha_check(tmp_path: Path) -> None:
    pl = plan(tmp_path, b"%PDF x", 1)
    (tmp_path / "d.pdf").write_bytes(b"%PDF tampered")
    with pytest.raises(RunnerUnavailable, match="SHA-256"):
        A0Provider(pl, pages_of=lambda _d: FakePages(["a"])).run("d-p0")


def _tiny_pdf(text: str | None) -> bytes:
    stream = f"BT /F1 24 Tf 20 100 Td ({text}) Tj ET" if text else ""
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def test_pdfium_reads_a_real_text_layer_and_renders_a_png() -> None:
    pytest.importorskip("pypdfium2")
    pages = a0.pdfium_pages(_tiny_pdf("Total 4242"))
    assert pages.count == 1 and "Total 4242" in pages.native_text(0)
    assert pages.render_png(0).startswith(b"\x89PNG")
    blank = a0.pdfium_pages(_tiny_pdf(None))
    assert blank.native_text(0).strip() == ""


def test_the_real_engine_never_downloads_it_needs_local_absolute_model_files(
    tmp_path: Path,
) -> None:
    det, rec = tmp_path / "det.onnx", tmp_path / "rec.onnx"
    det.write_bytes(b"x")
    rec.write_bytes(b"x")
    good = {"Det.model_path": str(det), "Rec.model_path": str(rec)}
    for bad in (
        {"Det.model_path": str(det)},  # no Rec
        {**good, "Rec.model_path": "rec.onnx"},  # relative
        {**good, "Rec.model_path": str(tmp_path / "missing.onnx")},  # absent: would be fetched
        {**good, "Det.model_path": None},
        {"lang": "korean"},  # a name, not a file
    ):
        with pytest.raises(RunnerUnavailable, match="model_path"):
            a0.load_engine(**bad)
    # with good paths the next refusal is the missing package, not a path
    with pytest.raises(RunnerUnavailable, match="rapidocr"):
        a0.load_engine(**good)
