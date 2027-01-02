"""Two units that share one evidence_id compile into one evidence object, losing no citation.

`evidence_id` is content-addressed (document version, page, bbox quantized to 2 units, normalized
text), so two regions that differ only in their native anchor produce the same id. The knowledge
model rejects duplicate object ids on purpose; the compiler must therefore emit one evidence
object per evidence_id, carrying the union of every anchor that maps to it.

Union order is first-appearance over `units`, which follow `region.order` (a unique key), so it is
deterministic and independent of the order the regions tuple arrives in.

`PREFIX_DIGESTS` were computed on the unfixed base 0a85dd9 and committed before compiler.py
changed: every scenario here has unique evidence ids, so its output must not move by a byte.
Since then only `entity_incremental.response` was re-pinned: it recompiles unchanged documents and
had recorded the `equivalence=failed` rejection.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from akc_cir.base import canonical_json, sha256_digest
from akc_cir.knowledge_model import CanonicalKnowledgeModel
from akc_cir.models import BBox1000, BlockType
from akc_product_core import ProductCoreCompiler
from akc_product_core.contracts import (
    PreviousWorldSnapshot,
    ProductCoreDocument,
    ProductCoreRegion,
)

from .test_product_core_bridge import RELEASE, _document, _request, _sha
from .test_product_core_native_text import ANCHORS, LINES, TEXT, _files, _text_payload

BASELINE = Path(__file__).with_name("product_core_prefix_digests.json")
NVIDIA = (
    "NVIDIA CORPORATION (Exact name of registrant as specified in its charter)",
    "NVIDIA Corporation (“NVIDIA”, “we”, “us”, “our”) designs accelerated computing platforms.",
    "We utilize foundries, such as Taiwan Semiconductor Manufacturing Company Limited, or TSMC, "
    "and Samsung Electronics Co., Ltd., or Samsung, to produce our semiconductor wafers.",
    "We purchase memory from SK Hynix Inc., Micron Technology, Inc., and Samsung Electronics "
    "Co., Ltd.",
)


def _compile(documents, request_id="dedupe", previous=None):
    return ProductCoreCompiler(core_release_digest=RELEASE).compile(
        _request(documents, request_id=request_id, previous=previous),
        input_sha256=_sha(request_id),
    )


def _regions_document(native_id: str, sentences: tuple[str, ...]) -> ProductCoreDocument:
    base = _document(native_id, "\n".join(sentences))
    regions = tuple(
        ProductCoreRegion(
            region_id=f"region-{native_id}-{index}",
            page_index0=0,
            page_number1=1,
            order=index,
            block_type=BlockType.PARAGRAPH,
            text=text,
            bbox1000=BBox1000((100, 100 + index * 20, 900, 118 + index * 20)),
            confidence=0.99,
            authority="regulatory_filing",
        )
        for index, text in enumerate(sentences)
    )
    return base.model_copy(update={"regions": regions})


def _scenarios() -> dict[str, object]:
    approved = _document("native", "TAVONEL approved the policy.")
    entity_docs = (approved, _document("two", "TAVONEL published the policy."))
    first = _compile(entity_docs, "entity-lineage")
    previous = PreviousWorldSnapshot(
        world_state_id=first.candidate.world_state_id,
        manifest_digest=first.candidate.manifest_digest,
        units=first.candidate.units,
        artifact_hashes=first.candidate.artifact_hashes,
    )
    return {
        "two_documents": _compile(
            (
                _document("filing-a", "Revenue is 100 million won."),
                _document("policy-b", "The board approved the policy."),
            ),
            "initial",
        ),
        "fragmented": _compile(
            (
                _regions_document(
                    "fragmented",
                    tuple(
                        f"Section {index}: TAVONEL reported verified revenue evidence."
                        for index in range(30)
                    ),
                ),
            ),
            "fragments",
        ),
        "entity_with_two_claims": first,
        "entity_incremental": _compile(entity_docs, "entity-revision", previous),
        "supply_chain_relations": _compile((_regions_document("nvda", NVIDIA),), "supply"),
        "contradiction": _compile(
            (
                _document("rev-a", "Revenue is 100 million won."),
                _document("rev-b", "Revenue is 200 million won."),
            ),
            "contradiction",
        ),
    }


def _digests(scenarios: dict[str, object]) -> dict[str, dict[str, str]]:
    out = {}
    for name, response in scenarios.items():
        wire = response.model_dump(mode="json", by_alias=True)  # type: ignore[attr-defined]
        out[name] = {
            "response": sha256_digest(canonical_json(wire)),
            "knowledgeModel": sha256_digest(
                canonical_json(response.candidate.canonical_knowledge_model)  # type: ignore[attr-defined]
            ),
            "manifest": response.candidate.manifest_digest,  # type: ignore[attr-defined]
        }
    return out


def test_unique_evidence_documents_are_byte_identical_to_the_unfixed_base() -> None:
    expected = json.loads(BASELINE.read_text(encoding="utf-8"))
    actual = _digests(_scenarios())
    assert actual == expected
    # A scenario that never exercised the paths under test would pass vacuously.
    kinds = {
        obj["kind"]
        for name in ("supply_chain_relations", "contradiction", "entity_with_two_claims")
        for obj in _scenarios()[name].candidate.canonical_knowledge_model["objects"]  # type: ignore[attr-defined]
    }
    assert {"evidence", "claim", "entity", "relation", "validation_record"} <= kinds


def _duplicate_anchor_document(*, second_bbox: tuple[int, int, int, int]) -> ProductCoreDocument:
    document = _document("native", "TAVONEL approved the policy.")
    second = document.regions[0].model_copy(
        update={"region_id": "second-anchor", "order": 1, "bbox1000": BBox1000(second_bbox)}
    )
    return document.model_copy(update={"regions": (*document.regions, second)})


def _objects(result):
    return CanonicalKnowledgeModel.model_validate(
        result.candidate.canonical_knowledge_model
    ).objects


def test_same_page_bbox_and_text_twice_compiles_with_unique_ids() -> None:
    result = _compile((_duplicate_anchor_document(second_bbox=(100, 120, 900, 240)),))
    objects = _objects(result)
    by_id = {obj.stable_id: obj for obj in objects}
    assert len(by_id) == len(objects)
    evidence = [obj for obj in objects if obj.kind.value == "evidence"]
    assert len(evidence) == 1
    assert {ref.native_object_id for ref in evidence[0].source_refs} == {
        "region-native",
        "second-anchor",
    }
    claims = [obj for obj in objects if obj.kind.value == "claim"]
    assert len(claims) == 2
    assert {obj.source_refs[0].native_object_id for obj in claims} == {
        "region-native",
        "second-anchor",
    }
    for obj in objects:  # the validator's unknown-link rule held, and it was not relaxed
        assert set(obj.links) <= set(by_id)
        if obj.kind.value == "claim":
            assert evidence[0].stable_id in obj.links


def test_two_anchors_with_different_citations_keep_both_citations() -> None:
    # 240 and 241 quantize to the same evidence_id but are different bboxes: two citations.
    result = _compile((_duplicate_anchor_document(second_bbox=(100, 120, 900, 241)),))
    assert len({unit.evidence_id for unit in result.candidate.units}) == 1  # precondition
    evidence = next(obj for obj in _objects(result) if obj.kind.value == "evidence")
    assert [(ref.native_object_id, ref.bbox1000.as_tuple()) for ref in evidence.source_refs] == [
        ("region-native", (100, 120, 900, 240)),
        ("second-anchor", (100, 120, 900, 241)),
    ]


def test_union_order_is_deterministic_and_independent_of_input_order() -> None:
    document = _duplicate_anchor_document(second_bbox=(100, 120, 900, 241))
    flipped = document.model_copy(update={"regions": tuple(reversed(document.regions))})
    first = _compile((document,)).candidate.canonical_knowledge_model
    assert _compile((document,)).candidate.canonical_knowledge_model == first
    assert _compile((flipped,)).candidate.canonical_knowledge_model == first


def test_the_validator_still_rejects_duplicate_object_ids() -> None:
    result = _compile((_document("native", "TAVONEL approved the policy."),))
    payload = dict(result.candidate.canonical_knowledge_model)
    payload["objects"] = [*payload["objects"], payload["objects"][-1]]
    with pytest.raises(ValueError, match="object IDs must be unique"):
        CanonicalKnowledgeModel.model_validate(payload)


def _native_duplicate_document(
    anchor: dict[str, object],
    *,
    second_anchor: dict[str, object] | None = None,
    text: str = TEXT,
) -> ProductCoreDocument:
    """Two native regions with the same text; by default they also share the source anchor."""
    payload = _text_payload(anchor=anchor, text=text)
    first = payload["regions"][0]
    second = {**first, "regionId": "region-2", "order": 1, "anchor": second_anchor or anchor}
    return ProductCoreDocument.model_validate({**payload, "regions": [first, second]})


@pytest.mark.parametrize("anchor", ANCHORS)
def test_native_text_duplicate_evidence_compiles_once_and_keeps_both_citations(
    anchor: dict[str, object],
) -> None:
    result = _compile((_native_duplicate_document(anchor),))

    assert result.status == "completed", result.candidate.review_reasons
    units = result.candidate.units
    assert len({unit.logical_id for unit in units}) == 2
    assert len({unit.evidence_id for unit in units}) == 1  # precondition

    objects = _objects(result)
    assert len({obj.stable_id for obj in objects}) == len(objects)
    [evidence] = [obj for obj in objects if obj.kind.value == "evidence"]
    assert evidence.origin.value == "native_extracted"
    assert [ref.native_object_id for ref in evidence.source_refs] == ["region-1", "region-2"]
    assert all(ref.source_anchor and ref.page_number1 is None for ref in evidence.source_refs)
    claims = [obj for obj in objects if obj.kind.value == "claim"]
    assert sorted(ref.native_object_id for obj in claims for ref in obj.source_refs) == [
        "region-1",
        "region-2",
    ]
    assert all(evidence.stable_id in obj.links for obj in claims)

    # The exported ontology cites the anchor, never a page.
    nodes = json.loads(_files(result)["ontology/knowledge.jsonld"])["@graph"]
    cited = [ref for node in nodes for ref in node["evidence"]]
    assert cited and all(ref["sourceAnchor"] == anchor for ref in cited)


def test_native_text_same_text_on_different_lines_stays_two_evidence_objects() -> None:
    other_line = {**LINES, "lineStart": 8, "lineEnd": 8}
    result = _compile((_native_duplicate_document(LINES, second_anchor=other_line),))

    evidence = [obj for obj in _objects(result) if obj.kind.value == "evidence"]
    assert len(evidence) == 2
    assert all(len(obj.source_refs) == 1 for obj in evidence)


def test_native_text_duplicate_evidence_survives_an_incremental_revision() -> None:
    document = _native_duplicate_document(LINES)
    first = _compile((document,), "native-first")
    previous = PreviousWorldSnapshot(
        world_state_id=first.candidate.world_state_id,
        manifest_digest=first.candidate.manifest_digest,
        units=first.candidate.units,
        artifact_hashes=first.candidate.artifact_hashes,
    )

    edited = _native_duplicate_document(LINES, text=TEXT.replace("120", "130"))
    second = _compile((edited,), "native-next", previous)

    assert second.receipt.equivalence == "passed"
    [evidence] = [obj for obj in _objects(second) if obj.kind.value == "evidence"]
    assert [ref.native_object_id for ref in evidence.source_refs] == ["region-1", "region-2"]
