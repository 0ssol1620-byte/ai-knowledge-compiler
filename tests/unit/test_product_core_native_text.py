"""Native text sources: a source anchor replaces the page (ADR-native-text-source-anchors)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from akc_cir.identity import document_version_id, source_id
from akc_cir.models import CanonicalDocument, SourceRef
from akc_exporters.chunks import _dedupe_refs
from akc_exporters.markdown import _page_range
from akc_product_core import ProductCoreCompiler
from akc_product_core.compiler import wire_payload
from akc_product_core.contracts import (
    PreviousUnit,
    PreviousWorldSnapshot,
    ProductCoreCompileRequest,
    ProductCoreCompileResponse,
    ProductCoreDocument,
    ProductCoreRegion,
)
from akc_product_core.semantics import SemanticSource, compile_semantics
from akc_product_core.supply_chain import MAX_SUPPLY_RELATIONS_PER_PAGE
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from .test_product_core_bridge import (
    RELEASE,
    TENANT,
    WORKSPACE,
    _document,
    _fragmented_document,
    _request,
    _sha,
)
from .test_product_core_supply_chain import (
    DEFINITION,
    NVIDIA_MANUFACTURING,
    REGISTRANT,
    _source,
)

TEXT = "Revenue for fiscal 2025 was 120 million dollars according to the annual report."
LINES = {"kind": "text_lines", "lineStart": 3, "lineEnd": 3}
ANCHORS: list[dict[str, Any]] = [
    LINES,
    {
        "kind": "text_lines",
        "lineStart": 1,
        "lineEnd": 2,
        "charStart": 5,
        "charEnd": 0,
        "headingPath": ["Setup", "Install"],
    },
    {
        "kind": "table_rows",
        "sheetOrFile": "ledger.csv",
        "rowStart": 4,
        "rowEnd": 9,
        "headers": ["item", "", " price "],
    },
    {"kind": "json_pointer", "pointer": ""},
    {"kind": "json_pointer", "pointer": "/items/3/a~1b", "lineStart": 12, "lineEnd": 12},
]


def _region(**fields: Any) -> dict[str, Any]:
    return {"regionId": "region-1", "order": 0, "text": TEXT, **fields}


def _text_payload(
    native_id: str = "notes", *, anchor: Any = LINES, text: str = TEXT
) -> dict[str, Any]:
    source = source_id(tenant_id=TENANT, connector_type="foundation-r2", native_id=native_id)
    digest = _sha(text)
    base = f"immutable/{TENANT}/{WORKSPACE}/{native_id}/{digest[7:]}"
    return {
        "nativeId": native_id,
        "connectorType": "foundation-r2",
        "sourceId": source,
        "sourceVersionId": document_version_id(source=source, content_sha256=digest),
        "immutableObjectKey": f"{base}/source.md",
        "textManifestObjectKey": f"{base}/text-manifest.json",
        "lineCount": 12,
        "recordCount": 9,
        "contentSha256": digest,
        "title": "Notes",
        "sourceFilename": "notes.md",
        "regions": [{**_region(anchor=anchor, authority="regulatory_filing"), "text": text}],
    }


def _text_document(native_id: str = "notes", *, anchor: Any = LINES) -> ProductCoreDocument:
    return ProductCoreDocument.model_validate(_text_payload(native_id, anchor=anchor))


def _compile(
    *documents: ProductCoreDocument, previous: PreviousWorldSnapshot | None = None
) -> ProductCoreCompileResponse:
    request = _request(tuple(documents), request_id="native-text", previous=previous)
    return ProductCoreCompiler(core_release_digest=RELEASE).compile(
        request, input_sha256="sha256:" + "b" * 64
    )


def _files(response: ProductCoreCompileResponse) -> dict[str, str]:
    return {file.path: file.content for file in response.candidate.package.files}


def _snapshot(response: ProductCoreCompileResponse) -> PreviousWorldSnapshot:
    """The previous world as the Product sends it back: from the wire, nulls omitted."""
    wire = wire_payload(response.candidate)
    return PreviousWorldSnapshot.model_validate(
        {
            "worldStateId": wire["worldStateId"],
            "manifestDigest": wire["manifestDigest"],
            "units": wire["units"],
            "artifactHashes": wire["artifactHashes"],
        }
    )


@pytest.mark.parametrize("anchor", ANCHORS)
def test_native_text_compiles_with_its_anchor_and_no_page(anchor: dict[str, Any]) -> None:
    response = _compile(_text_document(anchor=anchor))

    assert response.status == "completed", response.candidate.review_reasons
    wire = wire_payload(response.candidate)
    assert wire["units"][0]["sourceAnchor"] == anchor
    dumped = json.dumps(wire)
    for absent in ("pageNumber1", "pageIndex0", "pageCount", "ocrObjectKey", "page-"):
        assert absent not in dumped

    document = wire["canonicalDocuments"][0]
    assert document["blocks"][0]["origin"] == "native_extracted"
    assert document["blocks"][0]["sourceRefs"][0]["sourceAnchor"] == anchor
    assert document["metadata"]["textManifestObjectKey"].endswith("/text-manifest.json")
    CanonicalDocument.model_validate(response.candidate.canonical_documents[0])

    files = _files(response)
    chunk = json.loads(files["rag/chunks.jsonl"].splitlines()[0])
    assert "pageNumber1" not in chunk and "bbox1000" not in chunk
    assert chunk["evidenceRefs"][0]["sourceAnchor"] == anchor
    nodes = json.loads(files["ontology/knowledge.jsonld"])["@graph"]
    evidence = [ref for node in nodes for ref in node["evidence"]]
    assert evidence and all(ref["sourceAnchor"] == anchor for ref in evidence)


def test_pdf_and_native_text_compile_together_and_keep_their_own_location() -> None:
    response = _compile(_document("filing-a", "The board approved the policy."), _text_document())

    assert response.status == "completed", response.candidate.review_reasons
    units = {unit.source_anchor is None: unit for unit in response.candidate.units}
    assert units[True].page_number1 == 1
    assert units[False].page_number1 is None


def test_anchor_is_part_of_evidence_identity_but_not_of_logical_identity() -> None:
    first = _compile(_text_document())
    moved = _compile(_text_document(anchor={**LINES, "lineStart": 8, "lineEnd": 8}))

    assert first.candidate.units[0].logical_id == moved.candidate.units[0].logical_id
    assert first.candidate.units[0].evidence_id != moved.candidate.units[0].evidence_id


def test_native_text_incremental_recompile_round_trips_the_previous_world() -> None:
    first = _compile(_text_document())
    edited = _text_payload(text=TEXT.replace("120", "130"))
    second = _compile(ProductCoreDocument.model_validate(edited), previous=_snapshot(first))

    assert second.receipt.equivalence == "passed"
    assert second.candidate.units[0].identity_state == "matched"
    assert second.candidate.units[0].logical_id == first.candidate.units[0].logical_id


def test_whitespace_in_anchor_strings_is_preserved() -> None:
    region = ProductCoreRegion.model_validate(
        _region(anchor={**ANCHORS[2], "sheetOrFile": " a.csv "})
    )
    assert wire_payload(region)["anchor"]["sheetOrFile"] == " a.csv "


def test_agreeing_pdf_region_anchor_changes_no_output() -> None:
    plain = _document("filing-a", TEXT)
    region = plain.regions[0]
    anchored = ProductCoreRegion.model_validate(
        {
            **region.model_dump(mode="json", by_alias=True),
            "anchor": {
                "kind": "pdf_region",
                "pageIndex0": 0,
                "pageNumber1": 1,
                "bbox1000": [100, 120, 900, 240],
            },
        }
    )
    restated = plain.model_copy(update={"regions": (anchored,)})

    assert _compile(plain).receipt.output_sha256 == _compile(restated).receipt.output_sha256


# Captured on `main` at 5982afef, before the union parser existed (ADR PR3 gate).
def test_pdf_only_golden_recompile_is_unchanged() -> None:
    compiler = ProductCoreCompiler(core_release_digest=RELEASE)
    documents = (
        _document("filing-a", "Revenue is 100 million won."),
        _document("policy-b", "The board approved the policy.", page=3),
        _fragmented_document("frag-c"),
    )
    first = compiler.compile(
        _request(documents, request_id="golden-initial"), input_sha256="sha256:" + "b" * 64
    )
    second = compiler.compile(
        _request(
            (_document("filing-a", "Revenue is 130 million won."), *documents[1:]),
            request_id="golden-next",
            previous=_snapshot(first),
        ),
        input_sha256="sha256:" + "b" * 64,
    )

    assert first.receipt.output_sha256 == (
        "sha256:15cde64a9d8c21c3996545831f79f6a070fdc29c1b34af2631feba0bf39f04a2"
    )
    assert second.receipt.output_sha256 == (
        "sha256:b7028ab250d0d4097112089cb129916ab2c8757e28c6b8afd40f03a88d0013e0"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {},  # neither a page nor an anchor
        {"pageIndex0": 0},
        {"pageNumber1": 1},
        {"pageIndex0": 0, "pageNumber1": 2},
        {"anchor": LINES, "pageIndex0": 0, "pageNumber1": 1},  # fake page
        {"anchor": LINES, "bbox1000": [0, 0, 1000, 1000]},  # fake box
        {"anchor": {"kind": "pdf_region", "pageIndex0": 0, "pageNumber1": 1}},
        {
            "pageIndex0": 0,
            "pageNumber1": 1,
            "anchor": {"kind": "pdf_region", "pageIndex0": 1, "pageNumber1": 2},
        },
        {
            "pageIndex0": 0,
            "pageNumber1": 1,
            "bbox1000": [1, 1, 9, 9],
            "anchor": {"kind": "pdf_region", "pageIndex0": 0, "pageNumber1": 1},
        },
    ],
)
def test_region_location_is_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ProductCoreRegion.model_validate(_region(**fields))


@pytest.mark.parametrize(
    "anchor",
    [
        {"lineStart": 1, "lineEnd": 1},
        {"kind": "page", "lineStart": 1, "lineEnd": 1},
        {**LINES, "extra": 1},
        {**LINES, "lineStart": 0},
        {**LINES, "lineStart": "3"},
        {**LINES, "lineEnd": 2},
        {**LINES, "lineEnd": 2**53},
        {**LINES, "charStart": 1},
        {**LINES, "charStart": 4, "charEnd": 4},
        {**LINES, "headingPath": ["a\nb"]},
        {**LINES, "headingPath": ["h"] * 17},
        {"kind": "table_rows", "sheetOrFile": "", "rowStart": 1, "rowEnd": 1},
        {"kind": "table_rows", "sheetOrFile": "a.csv", "rowStart": 2, "rowEnd": 1},
        {
            "kind": "table_rows",
            "sheetOrFile": "a.csv",
            "rowStart": 1,
            "rowEnd": 1,
            "headers": ["x" * 1_025],
        },
        {"kind": "json_pointer", "pointer": "items/0"},
        {"kind": "json_pointer", "pointer": "/a~2b"},
        {"kind": "json_pointer", "pointer": "/a", "lineStart": 1},
        {"kind": "json_pointer", "pointer": "/a", "lineStart": 2, "lineEnd": 1},
    ],
)
def test_malformed_anchor_is_refused(anchor: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ProductCoreRegion.model_validate(_region(anchor=anchor))


PAGED = {"regionId": "region-2", "order": 1, "text": "x", "pageIndex0": 0, "pageNumber1": 1}


@pytest.mark.parametrize(
    "change",
    [
        {"textManifestObjectKey": None},  # no route at all
        {"ocrObjectKey": "a/ocr.json", "pageCount": 1},  # both routes
        {"pageCount": 1},  # fake page count
        {"textManifestObjectKey": "a/../text-manifest.json"},
        {"textManifestObjectKey": "a\\text-manifest.json"},
        {"regions": [PAGED]},
        {"regions": [_region(anchor=LINES), PAGED]},
        {"lineCount": None},
        {"lineCount": 0},
        {"lineCount": "12"},
        {"recordCount": -1},
    ],
)
def test_native_text_document_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ProductCoreDocument.model_validate({**_text_payload(), **change})


ROWS = ANCHORS[2]  # rows 4-9
POINTER = ANCHORS[4]  # line 12


@pytest.mark.parametrize(
    ("anchor", "counts"),
    [
        (LINES, {"lineCount": 3, "recordCount": None}),
        (ROWS, {"lineCount": 1, "recordCount": 9}),  # a CSV record is not a physical line
        (POINTER, {"lineCount": 12, "recordCount": None}),
        ({"kind": "json_pointer", "pointer": ""}, {"lineCount": 1, "recordCount": None}),
    ],
)
def test_anchor_ending_on_the_last_line_or_record_is_accepted(
    anchor: dict[str, Any], counts: dict[str, Any]
) -> None:
    ProductCoreDocument.model_validate({**_text_payload(anchor=anchor), **counts})


@pytest.mark.parametrize(
    ("anchor", "counts", "message"),
    [
        (LINES, {"lineCount": 2}, "lineEnd exceeds lineCount"),
        (POINTER, {"lineCount": 11}, "lineEnd exceeds lineCount"),
        (ROWS, {"recordCount": 8}, "rowEnd exceeds recordCount"),
        (ROWS, {"recordCount": None}, "recordCount is required"),
    ],
)
def test_anchor_past_the_end_of_the_artifact_is_refused(
    anchor: dict[str, Any], counts: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ProductCoreDocument.model_validate({**_text_payload(anchor=anchor), **counts})


@pytest.mark.parametrize(
    "change",
    [
        {"pageCount": None},
        {"ocrObjectKey": None},
        {"regions": [_region(anchor=LINES)]},  # anchors on the PDF route
        {"lineCount": 1},
        {"recordCount": 1},
    ],
)
def test_pdf_document_is_refused(change: dict[str, Any]) -> None:
    payload = _document("filing-a", TEXT).model_dump(mode="json", by_alias=True)
    with pytest.raises(ValidationError):
        ProductCoreDocument.model_validate({**payload, **change})


@pytest.mark.parametrize("change", [{"sourceAnchor": None}, {"pageNumber1": 1}])
def test_previous_unit_needs_exactly_one_location(change: dict[str, Any]) -> None:
    unit = wire_payload(_compile(_text_document()).candidate)["units"][0]
    with pytest.raises(ValidationError):
        PreviousUnit.model_validate({**unit, **change})


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"pageIndex0": 0},
        {"sourceAnchor": LINES, "pageIndex0": 0, "pageNumber1": 1},
        {"sourceAnchor": LINES, "bbox1000": [1, 1, 9, 9]},
        {"sourceAnchor": {"kind": "pdf_region", "pageIndex0": 0, "pageNumber1": 1}},
    ],
)
def test_source_ref_model_and_schema_refuse_the_same_locations(fields: dict[str, Any]) -> None:
    payload = {"documentId": "doc_0001", "documentVersionId": "dv_0001", **fields}
    with pytest.raises(ValidationError):
        SourceRef.model_validate(payload)
    assert list(_source_ref_schema().iter_errors(payload))


def _source_ref_schema() -> Draft202012Validator:
    path = Path(__file__).parents[2] / "packages/contracts/schemas/canonical-document.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    return Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/sourceRef"})


@pytest.mark.parametrize("anchor", ANCHORS)
def test_canonical_schema_accepts_emitted_native_source_refs(anchor: dict[str, Any]) -> None:
    wire = wire_payload(_compile(_text_document(anchor=anchor)).candidate)
    ref = wire["canonicalDocuments"][0]["blocks"][0]["sourceRefs"][0]
    assert not list(_source_ref_schema().iter_errors(ref))


def test_request_body_with_native_text_parses_from_json() -> None:
    body = _request((_text_document(),), request_id="wire").model_dump_json(
        by_alias=True, exclude_none=True
    )
    parsed = ProductCoreCompileRequest.model_validate_json(body)
    assert parsed.documents[0].page_count is None
    assert parsed.documents[0].regions[0].native_anchor is not None


def test_supply_relation_page_cap_does_not_treat_a_text_file_as_one_page() -> None:
    repeated = tuple(_source(index, NVIDIA_MANUFACTURING, page=7) for index in (2, 3))
    paged = (_source(0, REGISTRANT), _source(1, DEFINITION), *repeated)
    native = tuple(replace(source, page_number1=None) for source in paged)

    assert len(_edges_of(paged)) == MAX_SUPPLY_RELATIONS_PER_PAGE
    assert len(_edges_of(native)) == 2 * MAX_SUPPLY_RELATIONS_PER_PAGE


def _edges_of(sources: tuple[SemanticSource, ...]) -> list[str]:
    relations = compile_semantics(sources).relations
    return [relation.relation_id for relation in relations if relation.predicate != "mentions"]


def test_exporters_keep_distinct_anchors_and_name_no_page() -> None:
    response = _compile(_text_document())
    block = CanonicalDocument.model_validate(response.candidate.canonical_documents[0]).blocks[0]
    ref = block.source_refs[0]
    assert ref.source_anchor is not None
    other = ref.model_copy(
        update={"source_anchor": ref.source_anchor.model_copy(update={"line_end": 9})}
    )
    moved = block.model_copy(update={"source_refs": (other,)})
    document = CanonicalDocument.model_validate(
        response.candidate.canonical_documents[0]
    ).model_copy(update={"blocks": (block, moved)})

    assert _dedupe_refs(document.blocks) == (ref, other)
    assert _page_range(document) == "unknown"
