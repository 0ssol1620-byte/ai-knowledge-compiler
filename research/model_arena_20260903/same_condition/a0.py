"""A0, the incumbent reader, on CPU (WO-RTR-8). No network, no credential, no cost.

The production rule, restated here, not imported (the Foundation worker is a read-only
reference: ``workers/foundation-ocr-gpu/app.py`` ``extract_text`` and ``raster_regions``):

* read each page's embedded text layer; if ANY page of the document has text, the document is
  read from the text layer alone, and a page without text contributes nothing;
* only a document with no text on any page is rasterised and read by RapidOCR.

A0 is therefore document-level, and a scanned page inside a born-digital document is a hole
the incumbent really has: it is reported as a semantic ``empty_page_text`` failure for that
page, not papered over. The OCR engine is injected (``engine(png) -> [(text, confidence)]``);
``load_engine`` builds the real one lazily and refuses when RapidOCR is not installed. Which
RapidOCR release and model files ran is the caller's pin to record (register row
``tool_rapidocr_3_9_2``); this module does not infer it.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from benchmark.runners.base import RunnerUnavailable, build_provider_payload

from .outputs import OutputStore
from .runner import PageResult, Refused

Engine = Callable[[bytes], Sequence[tuple[str, float]]]
RENDER_SCALE = 2.0  # the Foundation worker's RENDER_SCALE for the same rule (144 dpi)


class Pages(Protocol):
    count: int

    def native_text(self, index: int) -> str: ...
    def render_png(self, index: int) -> bytes: ...


@dataclass(frozen=True)
class PageRead:
    index: int
    path: str  # "native" | "raster"
    text: str
    lines: int


def read_document(pages: Pages, engine: Callable[[], Engine]) -> list[PageRead]:
    native = [pages.native_text(i).strip() for i in range(pages.count)]
    if any(native):
        return [PageRead(i, "native", t, len(t.splitlines())) for i, t in enumerate(native)]
    ocr = engine()
    out = []
    for i in range(pages.count):
        lines = [t.strip() for t, _conf in ocr(pages.render_png(i)) if t.strip()]
        out.append(PageRead(i, "raster", "\n".join(lines), len(lines)))
    return out


def pdfium_pages(data: bytes) -> Pages:
    """pypdfium2 reader (the repo's renderer); imported late so a missing wheel is a clear error."""
    try:
        import io

        import pypdfium2 as pdfium  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - environment
        raise RunnerUnavailable("pypdfium2 is not installed") from exc

    class _Pdf:
        def __init__(self) -> None:
            self.doc = pdfium.PdfDocument(data)
            self.count = len(self.doc)

        def native_text(self, index: int) -> str:
            text = self.doc[index].get_textpage().get_text_bounded()
            return str(text)

        def render_png(self, index: int) -> bytes:
            buf = io.BytesIO()
            self.doc[index].render(scale=RENDER_SCALE).to_pil().save(buf, format="PNG")
            return buf.getvalue()

    return _Pdf()


def load_engine(**params: Any) -> Engine:
    """The real RapidOCR on CPU. ``params`` are the engine's own (model paths, language), taken
    from the caller's pinned release; nothing is defaulted silently."""
    if not params:
        raise RunnerUnavailable("A0 needs the pinned RapidOCR params (models, language)")
    # RapidOCR 3.x fetches a missing model by itself: only explicit local files are accepted, so
    # a run can never download. The one-time model fetch is a separate, recorded step.
    for part in ("Det", "Rec"):
        path = params.get(f"{part}.model_path")
        if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
            raise RunnerUnavailable(f"A0 needs an existing absolute local {part}.model_path")
    try:
        from rapidocr import RapidOCR  # type: ignore[import-not-found,unused-ignore]
    except ImportError as exc:
        raise RunnerUnavailable("rapidocr is not installed; A0 cannot run") from exc
    engine = RapidOCR(params=params)

    def read(png: bytes) -> list[tuple[str, float]]:
        out = engine(png)
        texts, scores = getattr(out, "txts", None), getattr(out, "scores", None)
        if texts is None:
            return []
        return [
            (str(t), float(s)) for t, s in zip(texts, scores or [0.0] * len(texts), strict=False)
        ]

    return read


class A0Provider:
    """``runner.Provider`` for A0: free, local, and a hole is a failure, never a skip."""

    def __init__(
        self,
        plan: dict[str, Any],
        *,
        engine: Callable[[], Engine] | None = None,
        pages_of: Callable[[bytes], Pages] = pdfium_pages,
    ) -> None:
        for key in ("corpus_root", "cases"):
            if key not in plan:
                raise Refused(f"plan.{key} missing")
        self.plan, self.pages_of = plan, pages_of
        self.engine = engine or (lambda: load_engine(**plan.get("rapidocr_params", {})))
        self.store = OutputStore(plan.get("outputs_dir"), "a0_incumbent")
        self.reads: dict[str, list[PageRead]] = {}

    def _document(self, payload: dict[str, Any]) -> list[PageRead]:
        import base64

        data = base64.b64decode(payload["source"]["bytes_base64"])
        key = hashlib.sha256(data).hexdigest()
        if key not in self.reads:
            self.reads[key] = read_document(self.pages_of(data), self.engine)
        return self.reads[key]

    def run(self, page_id: str) -> PageResult:
        case = self.plan["cases"].get(page_id)
        if not isinstance(case, dict) or not isinstance(case.get("page_index"), int):
            raise Refused(f"plan.cases has no pdf page for {page_id}")
        payload = build_provider_payload(
            {**case, "benchmark_case_id": page_id}, corpus_root=Path(self.plan["corpus_root"])
        )
        read = self._document(payload)[case["page_index"]]
        self.store.put(
            page_id,
            {"arm": "a0_incumbent", "page_id": page_id, "path": read.path, "text": read.text},
        )
        if not read.text.strip():
            return PageResult(0.0, "semantic", "empty_page_text")
        return PageResult(0.0)
