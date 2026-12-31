"""Strict wire contracts for the Product-owned compile control plane."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from akc_cir.base import ContractModel, Sha256
from akc_cir.models import (
    BBox1000,
    BlockType,
    JsonPointerAnchor,
    NativeTextAnchor,
    PdfRegionAnchor,
    SourceAnchor,
    TableRowsAnchor,
    TextLinesAnchor,
    is_absent,
)
from pydantic import Field, StringConstraints, field_validator, model_validator

PRODUCT_CORE_REQUEST_SCHEMA = "tavonel.product_core.compile_request.v2"
PRODUCT_CORE_RESPONSE_SCHEMA = "tavonel.product_core.compile_response.v2"

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")]
BlueprintId = Literal[
    "corporate-filings",
    "course-materials",
    "generic-mixed-corpus",
    "legal-contracts",
    "personal-knowledge",
    "research-library",
    "technical-documentation",
]


class ProductCoreRegion(ContractModel):
    region_id: Identifier
    page_index0: Annotated[int, Field(ge=0)] | None = Field(default=None, exclude_if=is_absent)
    page_number1: Annotated[int, Field(ge=1)] | None = Field(default=None, exclude_if=is_absent)
    order: Annotated[int, Field(ge=0)]
    block_type: BlockType = BlockType.PARAGRAPH
    text: Annotated[str, Field(min_length=1, max_length=200_000)]
    bbox1000: BBox1000 | None = None
    anchor: SourceAnchor | None = Field(default=None, exclude_if=is_absent)
    native_object_id: Identifier | None = None
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    authority: Annotated[str, Field(min_length=1, max_length=80)] = "informal"

    @model_validator(mode="after")
    def bind_location(self) -> ProductCoreRegion:
        """Either a PDF page (optionally restated as `pdf_region`) or a native anchor."""
        if self.native_anchor is not None:
            if (self.page_index0, self.page_number1, self.bbox1000) != (None, None, None):
                raise ValueError("a native text region carries no page and no bbox1000")
            return self
        if self.page_index0 is None or self.page_number1 is None:
            raise ValueError("a region needs pageIndex0 and pageNumber1, or a native text anchor")
        if self.page_number1 != self.page_index0 + 1:
            raise ValueError("pageNumber1 must equal pageIndex0 + 1")
        if isinstance(self.anchor, PdfRegionAnchor) and (
            (self.anchor.page_index0, self.anchor.page_number1, self.anchor.bbox1000)
            != (self.page_index0, self.page_number1, self.bbox1000)
        ):
            raise ValueError("pdf_region anchor disagrees with the region page fields")
        return self

    @property
    def native_anchor(self) -> NativeTextAnchor | None:
        """The anchor that replaces the page. A `pdf_region` only restates the page: None."""
        return None if isinstance(self.anchor, PdfRegionAnchor) else self.anchor


class ProductCoreDocument(ContractModel):
    native_id: Identifier
    connector_type: Identifier
    source_id: Identifier | None = None
    source_version_id: Identifier | None = None
    immutable_object_key: Annotated[str, Field(min_length=1, max_length=1_024)]
    # Exactly one route: `ocr_object_key` with `page_count` (PDF), or
    # `text_manifest_object_key` (native text, which has no pages).
    ocr_object_key: Annotated[str, Field(min_length=1, max_length=1_024)] | None = Field(
        default=None, exclude_if=is_absent
    )
    text_manifest_object_key: Annotated[str, Field(min_length=1, max_length=1_024)] | None = Field(
        default=None, exclude_if=is_absent
    )
    content_sha256: Sha256
    title: Annotated[str, Field(min_length=1, max_length=500)]
    source_filename: Annotated[str, Field(min_length=1, max_length=500)]
    page_count: Annotated[int, Field(ge=1, le=100_000)] | None = Field(
        default=None, exclude_if=is_absent
    )
    # Counts from `text-manifest.json`, native route only. Caller-asserted: Core reads no storage.
    # `lineCount` is required there; `recordCount` (CSV records, header included) is required by a
    # `table_rows` anchor and is null in the manifest of formats that have no records.
    line_count: Annotated[int, Field(strict=True, ge=1)] | None = Field(
        default=None, exclude_if=is_absent
    )
    record_count: Annotated[int, Field(strict=True, ge=0)] | None = Field(
        default=None, exclude_if=is_absent
    )
    regions: Annotated[tuple[ProductCoreRegion, ...], Field(min_length=1, max_length=100_000)]

    @field_validator("immutable_object_key", "ocr_object_key", "text_manifest_object_key")
    @classmethod
    def safe_object_key(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if "\\" in value or any(part in {"", ".", ".."} for part in value.split("/")):
            raise ValueError("object key must be a safe relative path")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("object key contains control characters")
        return value

    @model_validator(mode="after")
    def validate_regions(self) -> ProductCoreDocument:
        if len({region.region_id for region in self.regions}) != len(self.regions):
            raise ValueError("region IDs must be unique within a document")
        if len({region.order for region in self.regions}) != len(self.regions):
            raise ValueError("region order values must be unique within a document")
        if (self.ocr_object_key is None) == (self.text_manifest_object_key is None):
            raise ValueError("exactly one of ocrObjectKey or textManifestObjectKey is required")
        pages = [region.page_number1 for region in self.regions if region.page_number1 is not None]
        if self.text_manifest_object_key is not None:
            if self.page_count is not None:
                raise ValueError("a native text document has no pageCount")
            if pages:
                raise ValueError("every native text region needs a native text anchor")
            self._check_anchor_ranges()
            return self
        if (self.line_count, self.record_count) != (None, None):
            raise ValueError("lineCount and recordCount belong to textManifestObjectKey")
        if self.page_count is None:
            raise ValueError("pageCount is required with ocrObjectKey")
        if len(pages) != len(self.regions):
            raise ValueError("native text anchors require textManifestObjectKey")
        if max(pages) > self.page_count:
            raise ValueError("region page exceeds pageCount")
        return self

    def _check_anchor_ranges(self) -> None:
        """Fail closed: an anchor may not point past the end of the artifact it cites."""
        if self.line_count is None:
            raise ValueError("lineCount is required with textManifestObjectKey")
        for region in self.regions:
            anchor = region.native_anchor
            if isinstance(anchor, TableRowsAnchor):
                if self.record_count is None:
                    raise ValueError("recordCount is required with a table_rows anchor")
                if anchor.row_end > self.record_count:
                    raise ValueError("rowEnd exceeds recordCount")
            elif (
                isinstance(anchor, TextLinesAnchor | JsonPointerAnchor)
                and anchor.line_end is not None
                and anchor.line_end > self.line_count
            ):
                raise ValueError("lineEnd exceeds lineCount")


class PreviousUnit(ContractModel):
    logical_id: Identifier
    source_id: Identifier
    source_version_id: Identifier
    source_content_sha256: Sha256
    text: Annotated[str, Field(min_length=1, max_length=200_000)]
    document_path: tuple[str, ...]
    anchor: str
    neighbour_anchors: tuple[str, ...] = ()
    evidence_id: Identifier
    page_number1: Annotated[int, Field(ge=1)] | None = Field(default=None, exclude_if=is_absent)
    # `anchor` above is the identity anchor string; this is where native text evidence sits.
    source_anchor: NativeTextAnchor | None = Field(default=None, exclude_if=is_absent)
    authority: str | None = None
    identity_state: Literal["matched", "new", "unresolved"]

    @model_validator(mode="after")
    def bind_location(self) -> PreviousUnit:
        if (self.page_number1 is None) == (self.source_anchor is None):
            raise ValueError("a unit needs exactly one of pageNumber1 or sourceAnchor")
        return self


class PreviousWorldSnapshot(ContractModel):
    world_state_id: Identifier
    manifest_digest: Sha256
    units: Annotated[tuple[PreviousUnit, ...], Field(max_length=100_000)] = ()
    artifact_hashes: dict[str, Sha256] = Field(default_factory=dict)


class ProductCoreRoute(ContractModel):
    operation_class: Literal["initial_compile", "incremental_recompile", "verification_oracle"]
    quality_requirement: Literal["standard", "high_assurance"]
    max_cost_credits: Annotated[int, Field(ge=0, le=10_000)]
    max_latency_ms: Annotated[int, Field(ge=1_000, le=900_000)]
    privacy_policy: Literal["foundation_synthetic_only", "approved_customer_data"]


class CorpusPart(ContractModel):
    """Which part of a corpus this compile is. Optional; the compile itself never reads it.

    Foundation compiles a corpus larger than one compile in parts. Naming the part lets Core
    run `corpus_reduce` in shadow when `TAVONEL_CORPUS_REDUCE_MODE=shadow` (ADR-008).
    """

    corpus_id: Identifier
    part_index: Annotated[int, Field(ge=0)]
    part_count: Annotated[int, Field(ge=1, le=128)]

    @model_validator(mode="after")
    def index_within_count(self) -> CorpusPart:
        if self.part_index >= self.part_count:
            raise ValueError("partIndex must be below partCount")
        return self


class ProductCoreCompileRequest(ContractModel):
    schema_version: Literal["tavonel.product_core.compile_request.v2"] = (
        "tavonel.product_core.compile_request.v2"
    )
    request_id: Identifier
    idempotency_key: Identifier
    tenant_id: Identifier
    workspace_id: Identifier
    collection_id: Identifier
    requested_at: datetime
    requested_blueprint: BlueprintId | None = None
    route: ProductCoreRoute
    documents: Annotated[tuple[ProductCoreDocument, ...], Field(min_length=1, max_length=500)]
    previous_active_world: PreviousWorldSnapshot | None = None
    corpus_part: CorpusPart | None = None

    @field_validator("requested_at")
    @classmethod
    def timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("requestedAt must be timezone-aware")
        return value

    @model_validator(mode="after")
    def validate_scope_and_operation(self) -> ProductCoreCompileRequest:
        native_keys = {(document.connector_type, document.native_id) for document in self.documents}
        if len(native_keys) != len(self.documents):
            raise ValueError("connector/native IDs must be unique within a compile request")
        supplied_source_ids = [
            document.source_id for document in self.documents if document.source_id is not None
        ]
        if len(set(supplied_source_ids)) != len(supplied_source_ids):
            raise ValueError("supplied source IDs must be unique within a compile request")
        if self.route.operation_class == "initial_compile" and self.previous_active_world:
            raise ValueError("initial compile cannot carry a previous active world")
        if self.route.operation_class != "initial_compile" and not self.previous_active_world:
            raise ValueError("incremental and oracle compiles require a previous active world")
        return self


class CandidateArtifact(ContractModel):
    artifact_id: Identifier
    kind: Literal[
        "canonical_ir",
        "knowledge_model",
        "dependency_graph",
        "retrieval_index",
        "candidate_world",
    ]
    content_sha256: Sha256
    byte_length: Annotated[int, Field(ge=0)]


class CandidatePackageFile(ContractModel):
    path: Annotated[str, Field(min_length=1, max_length=240)]
    media_type: Annotated[str, Field(min_length=1, max_length=120)]
    size_bytes: Annotated[int, Field(ge=0)]
    sha256: Sha256
    content: Annotated[str, StringConstraints(strip_whitespace=False)]


class CandidatePackage(ContractModel):
    roots: tuple[str, ...]
    files: tuple[CandidatePackageFile, ...]
    signature_status: Literal["external_signer_required"] = "external_signer_required"


class ProductCoreReceipt(ContractModel):
    request_id: Identifier
    input_sha256: Sha256
    output_sha256: Sha256
    core_release_digest: Sha256
    matching_policy: Literal["legacy"] = "legacy"
    candidate_promotion: Literal[False] = False
    equivalence: Literal["passed", "failed", "not_run"]
    total_artifacts: Annotated[int, Field(ge=0)]
    rebuilt_artifacts: Annotated[int, Field(ge=0)]
    work_avoided_artifacts: Annotated[int, Field(ge=0)]


class CandidateWorld(ContractModel):
    world_state_id: Identifier
    parent_world_state_id: Identifier | None = None
    manifest_digest: Sha256
    lifecycle: Literal["candidate", "review_required", "rejected"]
    canonical_documents: tuple[dict[str, object], ...]
    canonical_knowledge_model: dict[str, object]
    units: tuple[PreviousUnit, ...]
    artifact_hashes: dict[str, Sha256]
    directory_plan: tuple[dict[str, object], ...]
    package: CandidatePackage
    validation: dict[str, object]
    diff: dict[str, object]
    impact: dict[str, object]
    recompilation: dict[str, object]
    review_reasons: tuple[str, ...] = ()


class ProductCoreCompileResponse(ContractModel):
    schema_version: Literal["tavonel.product_core.compile_response.v2"] = (
        "tavonel.product_core.compile_response.v2"
    )
    status: Literal["completed", "review_required", "rejected"]
    runtime: Literal["tavonel-python-core-v2"] = "tavonel-python-core-v2"
    candidate: CandidateWorld
    artifacts: tuple[CandidateArtifact, ...]
    receipt: ProductCoreReceipt
