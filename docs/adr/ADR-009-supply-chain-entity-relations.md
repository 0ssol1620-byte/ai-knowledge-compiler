# ADR-009: Entity-to-entity supply-chain relations (`supplies`, `purchases_from`)

- Status: **Implemented, not proven** (rules are deterministic and tested; no threshold or recall
  figure is calibrated on a corpus)
- Date: 2026-12-10
- Scope: `akc_product_core.supply_chain` (new), `semantics.compile_semantics`,
  `compiler` (relation provenance, review reasons), `corpus_reduce` (placement of the new edges)
- Changes digests: **yes** for an input with a sentence newly admitted as a claim or read as an edge; **no** for the
  pinned golden fixtures (`test_product_core_output_budget.py` digests are unchanged)
- Needs a consumer change: **yes, before this ships** — see "Consumer contract"

## Context

A live compile (2026-12-10: NVIDIA 10-K FY2026, TSMC 20-F FY2025, Micron 10-K FY2026, 234 pages)
produced 2,440 claims and 4,367 edges, none of them between two entities: `supported_by` 2,440,
`mentions` 1,926, `contradicts` 1. The NVIDIA foundry/supplier paragraph was in the source and in
no claim: 0 claims named Samsung, SK Hynix, Hon Hai, Wistron or Fabrinet, and the 64 claims naming
TSMC were TSMC's own.

Reproduced on `semantics.py` at 849af7a (see
`docs/evidence/supply-chain-relation-budget-2026-12-10.md` §4): two independent causes.

1. `_ENGLISH_PREDICATE` is a closed verb list with no `utilize`, `rely`, `purchase`, `supply`, ...,
   so `_is_semantic_claim_candidate` dropped the sentence before any entity or edge existed.
2. `_sentences` split at `Co., Ltd. (Foxconn), Wistron ...`, leaving a verb-less fragment and
   losing every name after the first legal-form abbreviation.

And even a kept claim could only ever become `claim --mentions--> entity`: `SemanticRelation`
had one predicate, and single-word names (Samsung, Micron, Fabrinet) were not entity candidates.

## Decision

Add two predicates and the narrowest rule family that can honestly produce them.

| predicate | direction (subject → object) | rule | example sentence |
|---|---|---|---|
| `purchases_from` | **buyer → supplier**; subject is the document publisher | publisher speaks in the first person and names the counterparty after a buying verb (`utilize`, `rely on`, `depend on`, `purchase`, `source`, `procure`, `obtain`, `outsource`, `buy`, `contract with`) behind `from` / `on` / `with`, or behind a supplier role noun + `such as` (`buyer_voice_first_person`) | "We utilize foundries, such as TSMC and Samsung, to produce our wafers." → NVIDIA `purchases_from` TSMC, Samsung |
| `supplies` | **supplier → customer**; subject is the document publisher | publisher names the counterparty after a selling verb + `to`, or a customer role noun + `such as` (`supplier_voice_first_person`), or "Our customers include X" (`customer_list_first_person`) | "Our customers include Apple Inc. and Advanced Micro Devices, Inc." → TSMC `supplies` Apple, AMD |

Rules that bind every edge:

- **Publisher-relative direction only.** The subject is the organization the document speaks as,
  resolved from the document itself: a first-person definition
  (`NVIDIA Corporation ("NVIDIA", "we", "us", "our")`) or the cover-page registrant name.
  Candidates that cannot be the same organization make the publisher ambiguous. No publisher → no
  edge; the sentence stays a claim and the source is counted under
  `semantics/profile.json` → `supplyChain.publisherUnresolved` (`sourceId`, `sentences`).
- **Explicit only** (`authority: source_explicit`). The inverse edge is not derived. A negated,
  hedged (`may`), reported or normative sentence yields nothing. Third-party subjects ("Samsung
  supplies TSMC") are not read.
- **Named counterparties only.** A common noun ("suppliers", "customers", "our largest customer")
  is never an edge. A bare `such as` list counts only behind a role noun, so "technologies such as
  CoWoS" is not a supplier; industry acronyms (OEM, ODM, HBM ...) and places are refused.
- **Evidence.** Each edge carries `evidenceId` (the sentence's evidence), `claimId`, the `rule`,
  and `publisherEvidenceId` (the text that established who "we" is); its `sourceRefs` cover both
  readings. No evidence, no edge.
- **Bounded.** At most 8 edges per page and 64 per document; past that the later edges are
  withheld and `supplyChain.capExceeded` (`scope` page|source, `id`, `kept`, `dropped`) says where
  and how many.
- **Coverage is not a review reason.** Both notes above are informational. A person cannot resolve
  them, and the consumer treats any review reason outside the contradiction family as a permanent
  block on activation; making them review reasons would re-create "a World that can never be
  activated". They live in the profile, which `corpus_reduce` unions per document. The block is
  present only when there is something to report, so a World without notes is byte-identical to
  before. Limit: a fact that lost its edge does not appear in a review queue by itself.
- **Deterministic.** No network, model, clock or randomness on the compile path.

### Entity normalization

Spellings of one organization fold into one entity, but only among names that already take part in
an edge (counterparties and publishers), so "New York" is never merged into an unrelated "New York
Stock Exchange":

- a declared alias (`X, or TSMC,` / `X (Foxconn)` / `X, also known as Foxconn` / `("NVIDIA", "we")`);
- equal after dropping legal-form words (Inc., Corp., Co., Ltd., Limited, Company ...);
- a whole-word prefix that fits exactly one organization (`Taiwan Semiconductor`);
- an acronym that is the initials of exactly one organization (`TSMC`).

An ambiguous short form stays separate. The canonical name is the longest spelling, so
`Taiwan Semiconductor Manufacturing Company Limited`, `Taiwan Semiconductor` and `TSMC` are one
entity (the ID is the casefolded canonical name, as before).

### Sentence splitting and claim candidacy

`_sentences` no longer cuts after `Inc.`/`Ltd.`/`Co.`/`Corp.`/`LLC` when the next piece starts
lowercase or with `(`. `_ENGLISH_PREDICATE` gains the supply and customer verbs that are rarely
nouns; `source`, `supply`, `license`, `ship`, `partner`, `buy` count only after a first-person
subject (otherwise the noun "source" turned headings into claims: +13.1% claims on the proxy
corpus against +2.9% as shipped).

## Ontology pack: declared here, not yet in the pack (on purpose)

The pack ontologies (`blueprints/*/ontology/ontology.yaml`) are hashed into every World:
`module_sha256` feeds the architecture plan, which feeds `artifactHashes`, `manifestDigest` and
`worldStateId`. Adding two relation lines to `generic-mixed-corpus` was tried and moved the pinned
golden digests of `test_product_core_output_budget.py` for an input with no supply sentence at all
(`ws_05c90e19…` became `ws_04675205…`). That is a digest change for every compile on the pack, which
the compatibility ladder (shadow, benchmark, canary) governs and which also wants a pack version
bump (1.0.0 → 1.1.0) and a migration-manifest entry. It is not folded into this change; the pack
edit is a separate, deliberate step. Until then the closed predicate set and its directions live in
`supply_chain.SUPPLY_PREDICATES`, in this table, and in each relation's `rule` and `authority`
fields. The lines to add, per pack, when that step is taken:

    # generic-mixed-corpus
    - {type: supplies, source: Entity, target: Entity, authority: source_explicit}
    - {type: purchases_from, source: Entity, target: Entity, authority: source_explicit}
    # corporate-filings
    - {type: supplies, source: Company, target: Company, authority: source_explicit}
    - {type: purchases_from, source: Company, target: Company, authority: source_explicit}

## Consumer contract (must land before this reaches production)

`tavonel-saas-foundation` `nextjs/lib/core-runtime-v2.ts` accepts a relation only if its predicate is
in `CORE_RELATION_PREDICATES` (origin/main `:419`, used at `:558`). The check sits inside a
`return null`: **one unknown predicate refuses the whole projection**, not just that edge. The set
must become `new Set(["mentions", "supplies", "purchases_from"])` before a Core carrying this
change serves a compile. The related literal assertion in `nextjs/lib/product-claims-sync.test.ts`
(`:280`) and the prose at `nextjs/lib/docs-content.ts:578` move with it. That repository is
changed by a person, in its own PR.

## Alternatives not taken

- **Infer the inverse** (`supplies` for every `purchases_from`): rejected. One side asserting
  something is not the other side asserting it; the edge says who wrote it.
- **Third-party subject-verb-object parsing**: needs a parser and a precision measurement that do
  not exist; it would widen inference, which this ADR's rules forbid.
- **An LLM or NER pass**: forbidden on the compile path (determinism, no network).
- **Merging all prefix/acronym spellings corpus-wide**: false merges (New York / New York Times)
  are worse than a missed merge; reduce rule 2 already prefers a review candidate to a merge.

## Known limits (not solved here)

- Interpretation is by English surface pattern; Korean, Japanese and Chinese filings get claims
  but no edges.
- A sentence that OCR or page layout splits across two regions is read as two fragments.
- A publisher defined only on a page the compile did not receive yields no edges (and the review
  reason).
- `corpus_reduce` places and unions the edges but merges entities only on the exact key: an alias
  declared in part A does not fold a spelling in part B (the pair is a review candidate).
- Names after `such as` that are products rather than companies ("Microsoft Azure") are accepted
  when the role noun is a provider.
- No recall or precision figure exists; the fixtures are a paraphrase of one 10-K paragraph and
  synthetic sentences.
