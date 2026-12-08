# RTR-13 plan — what to run before the gate may move a page (2026-12-08)

**Status: plan, not started. No spend, no execution.** RTR-12 closed the question "which
reader, on this corpus at this resolution". RTR-13 is the smaller set of questions that
still stand between the RTR-12 result and a router that may change a route.

Each item below names the evidence it would produce and the gate it unblocks. Anything
that needs money needs the operator's cap approval first, as RTR-12 did.

## 1. Why RTR-13 exists

RTR-12 was a single read per page per arm. A single read cannot separate a reader's error
from a page's difficulty, and it cannot say whether a repeated run on the same page gives
the same answer. The pre-registration made H5 depend on a batch run that never happened.
And the runner had no operational-failure stop, which cost $0.79 on a batch that served
nothing. RTR-13 is the variance and operations pass, not a new model search.

## 2. Items

| # | item | design | unblocks |
|---|---|---|---|
| 1 | **Repeat runs** — the arms that matter, 3× | `mistral_ocr_4` and `mineru_vlm` on the same 450 pages, 3 repeats each, same pins, same degrade seeds. Report per-page agreement (identical critical fields), per-stratum yield spread and a paired interval on the difference. Cost at plan prices: Mistral 3 × $1.800 = $5.400; C3 is a pod arm and its billed figure is the one that counts (3 × $4.457 planned, $4.52 billed at dev rates) | whether a 0.0077 policy lead is inside run-to-run noise; the H3 "no gain" verdict's stability |
| 2 | **H5 — hosted batch vs interactive** | 30 pages through the batch endpoint and the same 30 interactively, per page same pins. Report per-page agreement, latency and billed cost separately; batch is not assumed cheaper | H5 (`NOT_RUN` in RTR-12) |
| 3 | **Operational-failure stop** | restore RTR-10's rule in the RTR-12 runner: N consecutive provider failures, or an operational-failure rate above a declared bound, stops the shard and closes the ledger. Test with a stubbed 100% failure shard | safe re-run of anything; the 401 batch cannot repeat |
| 4 | **Model pins** | record the exact revision for every arm that will be used again, including `jev-omni` and `mistral_ocr_4`, with prompt hash, input mode, schema and price snapshot, in `docs/audit/` as a receipt. `ARENA_ADR_SCHEMA_PIN_20261207.md` already says what a pin is | the gate may act at all (`GATE_FINGERPRINT_UNPINNED`); the model-registry rows W36-08 asks for |
| 5 | **Gate calibration (dev2 only)** | set the two thresholds and the image-token floor on the dev2 split, freeze them by hash, then run the ablation table (no gate / rule-based / length-only / random / argmax / argmax+margin / gate+rules) on the H2 holdout **once**. Gate calls ≈ $0.010 for dev2 + H2; the W36-08 cost model reserves $0.235 | W36-15; whether the dense-table row of the routing table survives |
| 6 | **Rights and terms review** | confirm that sending a public-record page image to OpenGateway/jev is permitted on the same reading that let Mistral and Gemini receive it in RTR-10, and record the answer. A person does this, not an agent | any egress at all (`ADMISSION_*` today refuses customer tenants and unconfirmed regions) |

Items 1–3 are the RTR-13 core. Items 4–6 are the router's own preconditions and can run
in parallel because none of them touches a paid page read except item 5's holdout call.

## 3. What RTR-13 must not do

* **No new arms.** The Arena answers "who is best on this corpus"; a new challenger is a
  new campaign with a new pre-registration, not a line item here.
* **No threshold change after seeing holdout labels.** A policy changed after seeing H2
  labels is a new policy version and needs a new holdout.
* **No stratum pooling.** R and H are reported separately with their denominators, as in
  RTR-12.
* **No scalar summary of a gate.** Counts per decision × outcome, with Wilson/Clopper
  intervals and the optimistic-because-clustered note, are the second-order metric; the
  first-order metrics stay cost per trusted page, false-accept and held fields.

## 4. Cost envelope (plan, for approval)

| item | planned | cap request |
|---|---:|---:|
| repeat runs, hosted (Mistral ×3) | $5.400 | |
| repeat runs, pods (C3 ×3, at billed rates) | $4.520 | |
| H5 batch, 30 pages both ways | $0.130 | |
| gate calls, dev2 + H2 | $0.010 | |
| **total** | **≈ $10.06** | **$12.00** |

The $12 cap leaves the 30% reserve the RTR-12 pre-registration used. Nothing is spent
until this plan is approved and the operator sets the cap.

## 5. What the router can say before RTR-13 finishes

Exactly what the decision record says: on the RTR-12 corpus, under one condition and one
read, Mistral OCR 4 is the best available reader on the degraded stratum and the best cost
per trusted page, and the policy now routes OCR to it. No claim about any customer
document, no claim that the gate classifies pages well, and no activation.
