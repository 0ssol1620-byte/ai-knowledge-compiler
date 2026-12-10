# Supply-chain relations: output budget and claim-growth measurement (2026-12-10)

Status: **IMPLEMENTED_NOT_PROVEN.** Synthetic and proxy inputs only; nothing here is a measurement
of a customer corpus, and no bound below is calibrated. Companion to
`docs/adr/ADR-009-supply-chain-entity-relations.md`.

## 1. Cost of one entity-to-entity edge

Fixture: the five-region NVIDIA manufacturing document of
`tests/unit/test_product_core_supply_chain.py` (cover registrant, first-person definition, the
three supplier sentences), compiled through `ProductCoreCompiler` with the bridge helpers.
The baseline is the same compile with `extract_supply_hits` patched to return nothing, so the
claims are identical and only the entity-to-entity edges (and the entities and claim mentions
they pull in) differ.

| | package file bytes | serialised response bytes | relation objects |
|---|---|---|---|
| with edges (8 `purchases_from`) | 163,898 | 250,193 | 19 |
| edges withheld | 114,699 | 182,989 | 9 |
| delta | 49,199 | 67,204 | 10 |
| **per supply edge (÷ 8)** | **6.1 KB** | **8.4 KB** | |

The per-edge figure is an upper bound: the delta also contains the new entities and the claim
mentions of the publisher and the counterparties. For comparison ADR-007 measured 5.6 KB per
contradiction pair.

Bounds (`supply_chain.MAX_SUPPLY_RELATIONS_PER_PAGE = 8`, `MAX_SUPPLY_RELATIONS_PER_SOURCE = 64`):
one document adds at most 64 × 8.4 KB = 538 KB. `OUTPUT_BUDGET_BYTES` is 192 MiB
(201,326,592 B), so the bound is reached for the whole budget only by 374 documents that each
hit it. Such an output is refused by name by `CoreOutputTooLargeError`; it is never truncated.
Past a bound the later edges are withheld and `supplyChain.capExceeded` (`scope`, `id`, `kept`,
`dropped`) in `semantics/profile.json` records it. It is not a review reason (a person cannot
resolve it and the consumer blocks activation on any unknown reason); it is per-document, so
`corpus_reduce` unions it. A source with a supply sentence but no resolvable publisher is counted
under `supplyChain.publisherUnresolved` (`sourceId`, `sentences`).

## 2. Claim growth from the wider English predicate list

`_is_semantic_claim_candidate` rejects a sentence with no verb from a closed list, which is why
"We utilize foundries ..." was never a claim. Adding verbs makes more sentences claims, so the
growth was measured before the list was fixed. Proxy corpus: every English-prose markdown file
in this repository (151 files, 19,916 sentences). It is documentation prose, not a 10-K.

| predicate list | claims | growth |
|---|---|---|
| original (849af7a) | 3,804 | |
| first attempt: also `source`, `supply`, `account`, `partner`, `license`, `ship` everywhere (this change's first draft; 2c17fe0 itself added only the supply verbs) | 4,304 | **+13.1%** |
| shipped: noun-ambiguous verbs only after a first-person subject | 3,914 | **+2.9%** |

The first attempt was rejected: most of its growth was the noun "source" in headings and tables.
The 3,914 figure is still a proxy; the real effect on a filing corpus is not measured here.
More claims also mean more contradiction topic groups, which `MAX_CONTRADICTION_PAIRS_*` already
bounds.

## 3. Time

1,181 KB of the same prose as 394 units, plus three copies of the foundry sentence per unit:
original `compile_semantics` 0.59 s, new 1.13 s (4,501 vs 3,387 claims). Linear in text; no network
and no model call is added to the compile path.

## 4. The defect reproduced on the original code

`semantics.py` at 849af7a, NVIDIA paragraph as in the test fixture:

    "We do not manufacture the semiconductor wafers ..."                       claim candidate: True
    "We utilize foundries, such as Taiwan Semiconductor ... or Samsung, to ..." claim candidate: False
    "We then utilize independent subcontractors, such as Hon Hai ... Co., Ltd." claim candidate: False
    "(Foxconn), Wistron Corporation, and Fabrinet, to perform ..."              claim candidate: False
    "We purchase memory from SK Hynix Inc., Micron Technology, Inc., and ..."   claim candidate: False
    -> claims 1, entities 0, relations 0

Two independent causes: the closed `_ENGLISH_PREDICATE` list (no `utilize`, `purchase`), and
`_sentences` cutting the supplier list at `Ltd. (Foxconn)`, which left a verb-less fragment. The
earlier commit 2c17fe0 fixed only the first; with it alone the second sentence survives but is
truncated after "Hon Hai Precision Industry Co., Ltd.", so Wistron and Fabrinet are still lost.
