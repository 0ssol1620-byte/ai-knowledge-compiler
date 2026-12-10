"""Entity-to-entity supply-chain relations: what is read, what is refused, what is bounded.

The NVIDIA text below is a paraphrase of the Item 1 "Manufacturing" paragraph of the FY2026
10-K, not a verbatim quotation: the fixture pins the *shape* the live compile missed (a first-person
supplier list with legal-form abbreviations, declared aliases and a parenthetical), not a source
document. The live 3-filing compile of 2026-12-10 is the evidence that the original text had this
shape; this file is the regression that keeps it from being dropped again.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from akc_product_core.compiler import ProductCoreCompiler
from akc_product_core.contracts import ProductCoreDocument
from akc_product_core.corpus_reduce import canonical_form_of_corpus_world, corpus_reduce
from akc_product_core.semantics import (
    SemanticCompilation,
    SemanticSource,
    _sentences,
    compile_semantics,
)
from akc_product_core.supply_chain import (
    MAX_SUPPLY_RELATIONS_PER_PAGE,
    MAX_SUPPLY_RELATIONS_PER_SOURCE,
    extract_supply_hits,
)

from benchmark.product_core_corpus_reduce import (
    RELEASE,
    T0,
    _document,
    compare_forms,
    compile_parts,
    compile_wire,
    whole_form_of,
)

from .test_product_core_bridge import _document as _bridge_document
from .test_product_core_bridge import _request, _sha

REGISTRANT = "NVIDIA CORPORATION (Exact name of registrant as specified in its charter)"
DEFINITION = (
    "NVIDIA Corporation (“NVIDIA”, “we”, “us”, “our”) designs accelerated computing platforms."
)
FOUNDRIES = (
    "We utilize foundries, such as Taiwan Semiconductor Manufacturing Company Limited, or TSMC, "
    "and Samsung Electronics Co., Ltd., or Samsung, to produce our semiconductor wafers."
)
SUBCONTRACTORS = (
    "We then utilize independent subcontractors, such as Hon Hai Precision Industry Co., Ltd. "
    "(Foxconn), Wistron Corporation, and Fabrinet, to perform assembly, testing and packaging "
    "of our final products."
)
MEMORY = (
    "We purchase memory from SK Hynix Inc., Micron Technology, Inc., and Samsung Electronics "
    "Co., Ltd."
)
NVIDIA_MANUFACTURING = f"{FOUNDRIES} {SUBCONTRACTORS} {MEMORY}"
TSMC_DEFINITION = (
    "Taiwan Semiconductor Manufacturing Company Limited (“TSMC”, “we”, "
    "“our”) is a dedicated semiconductor foundry."
)
TSMC_CUSTOMER = (
    "Our largest customer accounted for approximately 25%, 22% and 19% of our net revenue "
    "in 2023, 2024 and 2025, respectively."
)

NVIDIA_SUPPLIERS = {
    "Taiwan Semiconductor Manufacturing Company Limited",
    "Samsung Electronics Co., Ltd.",
    "Hon Hai Precision Industry Co., Ltd.",
    "Wistron Corporation",
    "Fabrinet",
    "SK Hynix Inc.",
    "Micron Technology, Inc.",
}


def _source(
    index: int, text: str, *, source: str = "nvda-10k", page: int = 1, tag: str = ""
) -> SemanticSource:
    return SemanticSource(
        logical_id=f"{source}-{tag}{index}",
        source_id=source,
        source_version_id=f"version-{source}",
        evidence_id=f"evidence-{source}-{tag}{index}",
        text=text,
        authority="regulatory_filing",
        page_number1=page,
    )


def _nvidia() -> tuple[SemanticSource, ...]:
    return (
        _source(0, REGISTRANT),
        _source(1, DEFINITION),
        _source(2, NVIDIA_MANUFACTURING, page=7),
    )


def _edges(result: SemanticCompilation) -> set[tuple[str, str, str]]:
    names = {entity.entity_id: entity.canonical_name for entity in result.entities}
    return {
        (names[relation.subject_id], relation.predicate, names[relation.object_id])
        for relation in result.relations
        if relation.predicate != "mentions"
    }


def test_nvidia_manufacturing_paragraph_yields_one_purchases_from_edge_per_named_supplier() -> None:
    result = compile_semantics(_nvidia())

    edges = _edges(result)
    assert edges == {("NVIDIA Corporation", "purchases_from", name) for name in NVIDIA_SUPPLIERS}
    # Samsung is named twice (foundry and memory sentences): two claims, one entity, one edge
    # per claim -- the edge is bound to the sentence it was read in, never merged away.
    samsung = [
        relation
        for relation in result.relations
        if relation.predicate == "purchases_from"
        and relation.object_id
        == next(e.entity_id for e in result.entities if e.canonical_name.startswith("Samsung"))
    ]
    assert len(samsung) == 2
    assert len({relation.claim_id for relation in samsung}) == 2


def test_every_edge_is_source_explicit_and_bound_to_its_claim_and_evidence() -> None:
    result = compile_semantics(_nvidia())
    claims = {claim.claim_id: claim for claim in result.claims}
    entity_ids = {entity.entity_id for entity in result.entities}

    supply = [r for r in result.relations if r.predicate != "mentions"]
    assert len(supply) == 8
    for relation in supply:
        record = relation.as_record()
        assert record["authority"] == "source_explicit"
        assert record["rule"] == "buyer_voice_first_person"
        claim = claims[record["claimId"]]
        assert relation.evidence_id == claim.evidence_id
        assert relation.publisher_evidence_id == "evidence-nvda-10k-0"  # the cover page
        assert {relation.subject_id, relation.object_id} <= set(claim.entity_ids)
        assert {relation.subject_id, relation.object_id} <= entity_ids


def test_spellings_of_one_organization_become_one_entity() -> None:
    result = compile_semantics(
        (
            *_nvidia(),
            _source(3, "Taiwan Semiconductor reported its quarterly results."),
            _source(4, "TSMC reported its quarterly results."),
            _source(5, "NVIDIA reported its quarterly results."),
        )
    )

    tsmc = {
        entity.canonical_name
        for entity in result.entities
        if "taiwan semiconductor" in entity.canonical_name.casefold()
        or entity.canonical_name == "TSMC"
    }
    assert tsmc == {"Taiwan Semiconductor Manufacturing Company Limited"}
    entity = next(e for e in result.entities if e.canonical_name in tsmc)
    assert len(entity.claim_ids) == 3  # the foundry sentence plus two reports
    assert [e.canonical_name for e in result.entities if e.canonical_name.startswith("NVIDIA")] == [
        "NVIDIA Corporation"
    ]


def test_an_unnamed_largest_customer_stays_a_number_and_never_becomes_an_edge() -> None:
    tsmc = (
        _source(0, TSMC_DEFINITION, source="tsmc-20f"),
        _source(1, TSMC_CUSTOMER, source="tsmc-20f"),
    )
    result = compile_semantics((*_nvidia(), *tsmc))

    customer = next(claim for claim in result.claims if claim.text == TSMC_CUSTOMER)
    assert customer.numeric_values[:3] == ("25%", "22%", "19%")
    assert customer.entity_ids == ()
    edges = _edges(result)
    # NVIDIA names TSMC; TSMC names no customer. The product scenario in one assertion.
    assert (
        "NVIDIA Corporation",
        "purchases_from",
        "Taiwan Semiconductor Manufacturing Company Limited",
    ) in edges
    assert not [edge for edge in edges if edge[0].startswith("Taiwan Semiconductor")]
    assert not [edge for edge in edges if edge[2] == "NVIDIA Corporation"]


def test_a_named_customer_is_a_supplies_edge_from_the_publisher() -> None:
    result = compile_semantics(
        (
            _source(0, TSMC_DEFINITION, source="tsmc-20f"),
            _source(
                1,
                "Our customers include Apple Inc. and Advanced Micro Devices, Inc.",
                source="tsmc-20f",
            ),
        )
    )

    assert _edges(result) == {
        ("Taiwan Semiconductor Manufacturing Company Limited", "supplies", "Apple Inc."),
        (
            "Taiwan Semiconductor Manufacturing Company Limited",
            "supplies",
            "Advanced Micro Devices, Inc.",
        ),
    }


def test_common_nouns_negation_hedging_and_technologies_make_no_edge() -> None:
    sentences = (
        "We rely on suppliers and customers for components.",
        "We depend on third parties for wafers and packaging.",
        "We do not rely on Samsung Electronics Co., Ltd. for memory.",
        "We may purchase memory from SK Hynix Inc. in the future.",
        "We utilize technologies such as CoWoS and HBM in our products.",
        "We rely on suppliers in Taiwan and Korea.",
        "Our customers include OEMs and ODMs.",
    )
    result = compile_semantics(
        (
            _source(0, REGISTRANT),
            _source(1, DEFINITION),
            *(_source(index + 2, text) for index, text in enumerate(sentences)),
        )
    )

    assert {claim.text for claim in result.claims} >= {sentences[0], sentences[1], sentences[4]}
    assert _edges(result) == set()
    assert result.supply_coverage == {}


def test_data_regulators_and_legal_references_are_not_suppliers() -> None:
    sentences = (
        "We obtain regulatory approvals from the FDA before launch.",
        "We obtain approvals from Health Canada.",
        "We use market data from Bloomberg L.P. in our reports.",
        "We rely on Section 232 for tariff relief.",
        "We rely on GAAP in preparing our financial statements.",
    )
    result = compile_semantics(
        (
            _source(0, REGISTRANT),
            _source(1, DEFINITION),
            *(_source(index + 2, text) for index, text in enumerate(sentences)),
        )
    )

    assert _edges(result) == set()


def test_a_single_word_supplier_is_read_when_the_sentence_says_what_it_supplies() -> None:
    result = compile_semantics(
        (
            _source(0, REGISTRANT),
            _source(1, DEFINITION),
            _source(2, "We depend on Samsung for memory."),
        )
    )

    assert _edges(result) == {("NVIDIA Corporation", "purchases_from", "Samsung")}


@pytest.mark.parametrize(
    "segment",
    ["Gaming", "Data Center", "Automotive", "Cloud", "Mobile", "Graphics"],
)
def test_a_business_segment_is_not_a_supplier(segment: str) -> None:
    sentence = f"We depend on {segment} for a significant portion of our revenue."

    assert extract_supply_hits(sentence) == ()


def test_business_segments_make_no_edge_in_a_full_compile() -> None:
    sentences = (
        "We depend on Gaming for a significant portion of our revenue.",
        "We rely on Data Center for growth.",
        "We rely on Cloud for our platform.",
    )
    result = compile_semantics(
        (
            _source(0, REGISTRANT),
            _source(1, DEFINITION),
            *(_source(index + 2, text) for index, text in enumerate(sentences)),
        )
    )

    assert _edges(result) == set()


def test_a_segment_after_for_is_not_a_supplier_and_real_suppliers_still_are() -> None:
    assert extract_supply_hits("We purchase components from our foundry partners for Gaming.") == ()

    hits = extract_supply_hits("We purchase wafers from TSMC, Samsung, and SK hynix for Gaming.")
    assert [item.form for hit in hits for item in hit.items] == ["TSMC", "Samsung", "SK"]

    hits = extract_supply_hits("We rely on TSMC for our wafers.")
    assert [(hit.predicate, [item.form for item in hit.items]) for hit in hits] == [
        ("purchases_from", ["TSMC"])
    ]


def test_a_name_that_contains_a_segment_word_is_still_a_name() -> None:
    hits = extract_supply_hits("We rely on Google Cloud for our platform.")

    assert [(hit.predicate, [item.form for item in hit.items]) for hit in hits] == [
        ("purchases_from", ["Google Cloud"])
    ]


def test_the_publisher_may_be_defined_as_a_company_and_its_subsidiaries() -> None:
    result = compile_semantics(
        (
            _source(
                0,
                "Acme Industrial Corporation and its subsidiaries "
                "(\u201cAcme\u201d, \u201cwe\u201d) operate worldwide.",
            ),
            _source(1, "We purchase resin from Dow Chemical Company."),
        )
    )

    assert _edges(result) == {
        ("Acme Industrial Corporation", "purchases_from", "Dow Chemical Company")
    }


def test_a_document_that_does_not_say_who_we_are_gets_no_edge_and_says_so() -> None:
    result = compile_semantics((_source(0, MEMORY, source="unknown-doc"),))

    assert [claim.text for claim in result.claims] == [MEMORY]  # still a claim
    assert _edges(result) == set()
    assert result.supply_coverage == {
        "publisherUnresolved": [{"sourceId": "unknown-doc", "sentences": 1}]
    }
    assert result.profile_record()["supplyChain"] == result.supply_coverage


def test_two_different_publishers_in_one_document_are_ambiguous_and_make_no_edge() -> None:
    result = compile_semantics(
        (
            _source(0, DEFINITION),
            _source(1, "Acme Industrial Holdings (“Acme”, “we”) is a vendor."),
            _source(2, MEMORY),
        )
    )

    assert _edges(result) == set()
    assert result.supply_coverage == {
        "publisherUnresolved": [{"sourceId": "nvda-10k", "sentences": 1}]
    }


def test_legal_form_abbreviations_do_not_split_a_sentence_but_a_real_sentence_end_does() -> None:
    assert _sentences(MEMORY) == (MEMORY,)
    assert _sentences(SUBCONTRACTORS) == (SUBCONTRACTORS,)
    assert _sentences("Revenue rose at Acme Inc. The next quarter was weaker.") == (
        "Revenue rose at Acme Inc.",
        "The next quarter was weaker.",
    )


def test_the_same_input_gives_the_same_relations() -> None:
    first = compile_semantics(_nvidia())
    second = compile_semantics(tuple(_nvidia()))

    assert [r.as_record() for r in first.relations] == [r.as_record() for r in second.relations]
    assert first.supply_coverage == second.supply_coverage
    assert [e.as_record() for e in first.entities] == [e.as_record() for e in second.entities]


def test_a_page_with_more_edges_than_the_bound_keeps_the_first_and_names_the_rest() -> None:
    vendors = ", ".join(f"Vendor{chr(65 + n)} Inc." for n in range(12))
    result = compile_semantics(
        (
            _source(0, DEFINITION),
            _source(1, REGISTRANT),
            _source(2, f"We purchase memory from {vendors}.", page=3),
        )
    )

    assert len(_edges(result)) == MAX_SUPPLY_RELATIONS_PER_PAGE == 8
    assert result.supply_coverage == {
        "capExceeded": [{"scope": "page", "id": "nvda-10k#3", "kept": 8, "dropped": 4}]
    }
    # The claim and the entities it names stay; only the surplus edges are withheld.
    assert len(result.claims) == 1
    assert len(result.claims[0].entity_ids) == 13


def test_a_document_with_more_edges_than_the_bound_is_capped_across_pages() -> None:
    pages = [
        _source(
            index + 2,
            "We purchase memory from "
            + ", ".join(f"Vendor{chr(65 + page)}{chr(65 + n)} Inc." for n in range(8))
            + ".",
            page=page + 1,
        )
        for index, page in enumerate(range(9))
    ]
    result = compile_semantics((_source(0, DEFINITION), _source(1, REGISTRANT), *pages))

    assert len(_edges(result)) == MAX_SUPPLY_RELATIONS_PER_SOURCE == 64
    assert result.supply_coverage == {
        "capExceeded": [{"scope": "source", "id": "nvda-10k", "kept": 64, "dropped": 8}]
    }


COMPILER = ProductCoreCompiler(core_release_digest=RELEASE)
NVIDIA_REGIONS = (REGISTRANT, DEFINITION, FOUNDRIES, SUBCONTRACTORS, MEMORY)
TSMC_REGIONS = (TSMC_DEFINITION, TSMC_CUSTOMER)


def _wire(*documents: ProductCoreDocument) -> dict[str, Any]:
    return compile_wire(COMPILER, documents, request_id="supply", requested_at=T0)[2]


def test_compile_emits_entity_edges_with_evidence_and_a_package_that_still_validates() -> None:
    document = _bridge_document("nvda-10k", "\n".join(NVIDIA_REGIONS))
    response = COMPILER.compile(_request((document,), request_id="supply"), input_sha256=_sha("s"))

    candidate = response.candidate
    objects = candidate.canonical_knowledge_model["objects"]
    kind = {item["stableId"]: item["payload"] for item in objects}  # type: ignore[index]
    supply = [
        item
        for item in objects  # type: ignore[attr-defined]
        if item["kind"] == "relation" and item["payload"]["predicate"] == "purchases_from"
    ]
    assert len(supply) == 8
    evidence = {item["payload"]["evidenceId"] for item in objects if item["kind"] == "evidence"}  # type: ignore[attr-defined]
    for item in supply:
        subject, target = item["links"]
        assert kind[subject]["canonicalName"] == "NVIDIA Corporation"
        assert kind[target]["canonicalName"] in NVIDIA_SUPPLIERS
        assert item["payload"]["evidenceId"] in evidence
        assert item["sourceRefs"]
    # The integrity checks read the package back; the new edges must not have weakened any.
    assert candidate.validation["deterministicMaterialization"] is True
    assert candidate.validation["evidenceCoverage"] is True
    assert candidate.validation["sourceCoverage"] is True
    relationships = next(
        file.content for file in candidate.package.files if file.path == "graph/relationships.csv"
    )
    assert "purchases_from" not in relationships  # edges are has_subject / has_object rows
    assert relationships.count("has_object") == sum(
        1
        for item in objects
        if item["kind"] == "relation"  # type: ignore[attr-defined]
    )


def test_the_edge_set_is_part_of_the_world_digest() -> None:
    rng = random.Random(3)
    document = _document(rng, 1, 0, sentences=NVIDIA_REGIONS)
    without = _document(
        rng,
        1,
        0,
        sentences=(REGISTRANT, DEFINITION, MEMORY.replace("We purchase", "We may purchase")),
    )

    with_edges = _wire(document)["receipt"]["outputSha256"]
    assert _wire(document)["receipt"]["outputSha256"] == with_edges  # deterministic
    assert _wire(without)["receipt"]["outputSha256"] != with_edges


def test_reduce_of_parts_equals_one_compile_of_the_corpus_including_supply_edges() -> None:
    rng = random.Random(5)
    documents = [
        _document(rng, 2, 0, sentences=NVIDIA_REGIONS),
        _document(rng, 2, 1, sentences=TSMC_REGIONS),
    ]
    whole = whole_form_of(COMPILER, "supply", documents)
    parts = compile_parts(COMPILER, documents, [[0], [1]], corpus_id="supply-corpus")
    world, _ = corpus_reduce(parts)

    assert compare_forms(whole, canonical_form_of_corpus_world(world))["equal"] is True
    relations = [
        item for item in world["canonicalKnowledgeModel"]["objects"] if item["kind"] == "relation"
    ]
    assert sum(item["payload"]["predicate"] == "purchases_from" for item in relations) == 8


def _reasons(*documents: ProductCoreDocument) -> list[str]:
    return list(_wire(*documents)["candidate"]["reviewReasons"])


def _profile(wire: dict[str, Any]) -> dict[str, Any]:
    files = {item["path"]: item["content"] for item in wire["candidate"]["package"]["files"]}
    profile: dict[str, Any] = json.loads(files["semantics/profile.json"])
    return profile


def test_coverage_notes_never_make_a_candidate_review_required() -> None:
    # The consumer blocks activation on any review reason a person cannot resolve, so a
    # coverage note must not be one; it is recorded in the profile instead. The fixture compile
    # has reasons of its own; each control is the same document hedged ("may") so it reads no edge,
    # so the notes must add nothing to its reasons, lifecycle or status.
    def doc(*sentences: str) -> ProductCoreDocument:
        return _document(random.Random(7), 3, 0, sentences=sentences)

    vendors = ", ".join(f"Vendor{chr(65 + n)} Inc." for n in range(12))
    cases = (
        ("publisherUnresolved", (MEMORY,), (MEMORY.replace("We purchase", "We may purchase"),)),
        (
            "capExceeded",
            (REGISTRANT, DEFINITION, f"We purchase memory from {vendors}."),
            (REGISTRANT, DEFINITION, f"We may purchase memory from {vendors}."),
        ),
    )
    for note, sentences, control in cases:
        wire, baseline = _wire(doc(*sentences)), _wire(doc(*control))
        assert note in _profile(wire)["supplyChain"]
        assert "supplyChain" not in _profile(baseline)
        assert not any(r.startswith("SUPPLY_") for r in wire["candidate"]["reviewReasons"])
        assert wire["candidate"]["reviewReasons"] == baseline["candidate"]["reviewReasons"]
        assert wire["candidate"]["lifecycle"] == baseline["candidate"]["lifecycle"]
        assert wire["status"] == baseline["status"]
    # The cap still limits the edges: 8 kept, 4 withheld.
    capped = _wire(doc(*cases[1][1]))
    edges = [
        item
        for item in capped["candidate"]["canonicalKnowledgeModel"]["objects"]
        if item["kind"] == "relation" and item["payload"]["predicate"] == "purchases_from"
    ]
    assert len(edges) == MAX_SUPPLY_RELATIONS_PER_PAGE
    assert _profile(capped)["supplyChain"]["capExceeded"][0]["dropped"] == 4


def test_a_corpus_without_supply_notes_has_no_supply_block_in_its_profile() -> None:
    rng = random.Random(8)
    wire = _wire(_document(rng, 4, 0, sentences=NVIDIA_REGIONS))
    assert "supplyChain" not in _profile(wire)


def test_other_review_reasons_still_gate_alongside_supply_notes() -> None:
    rng = random.Random(9)
    document = _document(
        rng,
        5,
        0,
        sentences=(MEMORY, "Revenue was 10 million in 2024.", "Revenue was 12 million in 2024."),
    )
    wire = _wire(document)
    reasons = wire["candidate"]["reviewReasons"]
    assert any(reason.startswith("CONTRADICTION_CANDIDATE:") for reason in reasons)
    assert not any(reason.startswith("SUPPLY_") for reason in reasons)
    assert wire["candidate"]["lifecycle"] == "review_required"
    assert wire["status"] == "review_required"
    assert "publisherUnresolved" in _profile(wire)["supplyChain"]


def test_reduce_unions_supply_coverage_and_matches_one_compile() -> None:
    rng = random.Random(10)
    vendors = ", ".join(f"Vendor{chr(65 + n)} Inc." for n in range(12))
    documents = [
        _document(rng, 6, 0, sentences=(MEMORY,)),
        _document(
            rng, 6, 1, sentences=(REGISTRANT, DEFINITION, f"We purchase memory from {vendors}.")
        ),
    ]
    whole = whole_form_of(COMPILER, "supply-cov", documents)
    parts = compile_parts(COMPILER, documents, [[0], [1]], corpus_id="supply-cov-corpus")
    world, _ = corpus_reduce(parts)

    assert compare_forms(whole, canonical_form_of_corpus_world(world))["equal"] is True
    assert not any(reason.startswith("SUPPLY_") for reason in world["reviewReasons"])
    coverage = world["semanticProfile"]["supplyChain"]
    assert [row["sentences"] for row in coverage["publisherUnresolved"]] == [1]
    assert [row["dropped"] for row in coverage["capExceeded"]] == [4]
