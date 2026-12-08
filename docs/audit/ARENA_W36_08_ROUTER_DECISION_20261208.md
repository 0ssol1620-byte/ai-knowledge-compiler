# W36-08 router decision — jev-omni gate, Mistral OCR 4, nothing else (2026-12-08)

**Decision.** The router's first pass is a page-image category from `jev-omni`; a page
that needs OCR is read by `Mistral OCR 4` and by no other paid reader. `A0` (RapidOCR),
`C0` (MinerU), `C3` (MinerU VLM), `C7` (OvisOCR 3) and `Gemini 4 Hydrogen` are excluded
from the OCR path. A page whose own text layer already passes the deterministic preflight
is read natively for free; the gate never overrides that with a paid call unless the page
is a dense table.

The operator confirmed this policy on 2026-12-08 after reading the RTR-12 scorecard. It
is implemented in `packages/router/src/akc_router/page_gate.py` (+
`page_gate_telemetry.py`, `w36_policy.json`) with the tests in
`packages/router/tests/test_page_gate.py`. W36-08's four words — *qualified route
registry, privacy admission, native/region/peer paths, cap ledger; shadow telemetry* —
map to the sections below.

**Status: implemented, shadow-only, inert until the gate is pinned.** Nothing in this
change touches production traffic or a deployment. The gate's own accuracy on document
pages is **0 measurements**; the thresholds are uncalibrated; the jev-omni revision and
instruction hash are not pinned, so a gate response is refused as `ERROR_CONTRACT` and
the page stays on the deterministic champion. That is deliberate: `CLAUDE.md` says a
capability without a receipt does not exist, and this policy obeys it rather than
pretending the pin is done.

## 1. Why each reader is where it is

The bars below are the pre-registered ones from
`ARENA_PREREG_H1H5_RTR12_FROZEN2_20261208.json`; every number is from
`ARENA_RTR12_RESULT_20261208.md` §1–§3.

| arm | measured | why admitted or excluded |
|---|---|---|
| `mistral_ocr_4` | R 0.9211 / H 0.8997, 256 trusted of 450, $0.004/page plan and billed, **$0.00703 per trusted page** | **admitted**: best degraded stratum, best cost per trusted page, lowest false-accept on H (0.84%) of the arms that read the stratum at all |
| `a0_incumbent` | R 0.6973 / H 0.1113, 33 trusted, H trusted 0 | **excluded as an OCR reader** by **H4** (rejected: R −0.2284 against the best arm). It keeps the native text path, which is free and is where it is genuinely useful |
| `mineru` (C0) | R 0.7815 / **H 0.1525**, H trusted 0, false-accept 66.2% | **excluded**: on the stratum a customer scanner produces it is not a reader |
| `mineru_vlm` (C3) | R 0.9257 / H 0.8555, 242 trusted, false-accept 5.36% on H, $0.009905/page | **excluded**: H3 — no routing gain over the best single arm, and it loses H to Mistral by 0.0442 at 2.5× the page cost |
| `ovisocr3` (C7) | R 0.9024 / H 0.8387, 218 trusted, false-accept 5.58% on H | **excluded**: same H3 result; the 12.87× plan-to-billed gap (L8 FAIL) also removes its price advantage |
| `gemini_4_hydrogen` | R 0.5848 / H 0.5963, 139 trusted, 113 of 900 pages refused | **excluded**: a reader that refuses a quarter of its pages is not a fallback, and it is last on cost per trusted page |

`READER_REGISTRY` in `page_gate.py` carries the same table as typed records, each with its
evidence pointer and its exclusion code. `require_admitted_reader()` refuses anything else
by name, so a future arm cannot arrive by being typed into a call site.

## 2. The gate contract

* **Vocabulary** — `V_CLEAN`, `V_TABLE_DENSE`, `V_DEGRADED`, `V_NON_TEXT`, `V_UNREADABLE`.
  The vocabulary hashes to `3f68ec9b…cf82`; a response carrying another vocabulary is
  `GATE_VOCABULARY_DRIFT`, not a new category.
* **A category, never a score.** The probability vector answers one question — is the
  category far enough ahead to act on (`SURE` = top1 ≥ 0.60 and top1 − top2 ≥ 0.20)? No
  scalar quality score or difficulty number selects a reader, which is the line
  `CLAUDE.md` draws and the campaign published as *not supported*. Both thresholds are
  **UNCALIBRATED**; `PageGatePolicy.calibrated` is `Literal[False]`.
* **Image attachment is proved, not assumed.** jev answers a confident 0.7881 with no
  image attached, so a response below the prompt-token floor (900 here; observed image
  calls are 1,366–1,391 tokens, text-only 60–160) is `GATE_IMAGE_NOT_ATTACHED`. The floor
  for a 144 dpi page PNG is still unmeasured.
* **Fingerprint or nothing.** A response without a model revision or an instruction hash
  is `GATE_FINGERPRINT_UNPINNED` → `ERROR_CONTRACT` → the champion decides. This is why
  the policy is inert today.
* **Fail-up, always named.** `OFF_UNREACHABLE`, `OFF_TIMEOUT`, `ERROR_CONTRACT` and
  `UNSURE` all leave the page on `select_first_route`, the deterministic champion, with
  the reason code recorded. The worst outcome of a broken gate is today's behaviour.

| text layer (deterministic) | category (gate, SURE) | reader |
|---|---|---|
| yes | `V_CLEAN` | native (free) |
| yes | `V_DEGRADED` | native (free), recorded as `W36_DEGRADED_IMAGE_TEXT_LAYER_INTACT` |
| yes | `V_TABLE_DENSE` | `Mistral OCR 4` |
| no | `V_CLEAN`, `V_DEGRADED`, `V_TABLE_DENSE` | `Mistral OCR 4` |
| either | `V_NON_TEXT` | hold (`UNRESOLVED`) — page kind outside the measured corpus |
| either | `V_UNREADABLE` | hold (`QUARANTINE`) — no money spent on a page nobody can read |

The dense-table row is a **policy choice, not a measurement**: a passing text layer still
lacks row and column order, and reading-order work in this tree is the evidence that this
matters. W36-15's rule-based ablation is what must justify it; if it does not, the row
changes and the policy version changes with it.

## 3. Privacy admission (the image leaves the system, or it does not)

The gate sends a **page image** to an external provider. That is a different act from the
deterministic `PageMetrics`, which never leaves. `admit_gate()` refuses, with every reason
stated, when any of these hold:

| condition | code |
|---|---|
| `private_processing` or `ProcessingMode.PRIVATE` | `ADMISSION_PRIVATE_PROCESSING` |
| `external_api_allowed` is false (the default) | `ADMISSION_EXTERNAL_API_NOT_ALLOWED` |
| tenant is not a public-record corpus | `ADMISSION_TENANT_NOT_PUBLIC_RECORD` |
| high-risk page | `ADMISSION_HIGH_RISK_PAGE` |
| suspected prompt injection | `ADMISSION_SUSPECTED_PROMPT_INJECTION` |
| regional restriction and no confirmed provider region | `ADMISSION_REGION_UNKNOWN` |
| no image, or above the 20 MiB provider limit | `ADMISSION_IMAGE_MISSING` / `ADMISSION_IMAGE_TOO_LARGE` |

A refusal is `HOLD_INADMISSIBLE`: nothing is sent, and the page is still read by the
champion. **Customer documents are out of scope** until the founder decides on the
disclosure; the measured corpus is SEC public filings only, and the rights note in the
W36-08 gate design (`rights: redistribution: false`, SEC website policy) still has to be
checked against OpenGateway's own terms before any image goes out at all.

## 4. Cap ledger

`GateCapLedger` books integer micro-dollars over an append-only, hash-chained journal. A
call reserves its worst case (413 µ$ = the unverified 32,768-token context upper bound),
settles at the measured cost (18 µ$ at the observed 1,381 tokens), and a call that failed
after being sent is booked at its reservation because the provider may have billed it. Duplicate reservations, a
settlement above the reservation and a spend past the cap are all refusals, not warnings.

| quantity | value | basis |
|---|---:|---|
| per call, settled | 18 µ$ | 1,366–1,391 input tokens at $0.0000000126/token, completion $0 |
| per call, reserved | 413 µ$ | 32,768-token context upper bound — the context figure is from the hand-off transcription and is **unverified** |
| cap per run | 250,000 µ$ ($0.25) | $0.235 covers dev2 + H2 once, with room; the arena envelope balance is $43.53 |

The ledger is deliberately **not** the arena journal: no lock, no tail anchor, one writer.
`page_gate_telemetry.py` says so in its header, and a multi-writer deployment must use
`research/model_arena_20260903/same_condition/ledger.py` instead.

## 5. Shadow telemetry

`GateShadowLog` writes one JSONL line per page: page digest, document digest, split, gate
version, admission codes, the deterministic class, the gate state and category, the margin,
the reader the gate would have picked, the champion's route, whether they differ, the
reason codes, cost, image digest, tokens and latency. It stores **no page image and no
model text**, and no field of it is exposed in a public DTO. `shadow_record_from_entries()`
aggregates the log into the existing `LearnedRouterShadowRecord`
(`authority="zero"`, `promotion_eligible=False`, `production_route_source="deterministic_fallback"`),
so the review contract is unchanged; the existing 100-observation floor stays the bar for
promotion review.

## 6. What this change does not claim

1. **The gate's accuracy on document pages is unmeasured.** Its only validation was four
   PC-screen and end-card JPGs. Category accuracy, false-easy (a hard page sent down a
   cheap path) and false-hard rates are all unknown; the numbers to watch are in the
   W36-08 gate design §7c.
2. **Nothing is calibrated.** The two thresholds and the token floor are provisional and
   marked as such; setting them on dev2 is the first step of W36-15, and it freezes them
   by hash before any holdout read.
3. **The gate is inert.** No jev-omni revision, instruction hash, render spec or provider
   terms review exists in this tree, so `judge_gate_response` refuses every response and
   the champion decides. Wiring the gate without those pins would be the failure this
   design exists to prevent.
4. **No traffic moves.** The module is not called from any service; enabling it is a
   separate change with its own flag, canary and rollback.

## 7. Rollout ladder (unchanged from the design; none of it is done)

| step | what | entry condition |
|---|---|---|
| S0 | offline replay of the gate decision over the stored RTR-12 matrix, ablation table | frozen policy, review, pinned fingerprint |
| S1 | shadow on allowed public traffic, routes unchanged | `LearnedRouterShadowRecord.calibration_status >= eligible_for_review` |
| S2 | canary on public-record tenants with a concurrent control | S0 policy beats the bars; divergence and OFF rates stable |
| rollback | one flag back to the champion; the gate could only ever move a page down, so the effect is immediate | any of: false-accept non-inferiority margin breached, cost/trusted worse, OFF/ERROR rate over limit, **one privacy violation**, cap exhausted, gate version changed |

## 8. Reproduction

* `packages/router/src/akc_router/page_gate.py`, `page_gate_telemetry.py`, `w36_policy.json`
* `packages/router/tests/test_page_gate.py` — the fail-closed paths, the routing table, the
  registry, the ledger and the shadow log
* evidence `docs/audit/ARENA_RTR12_RESULT_20261208.md`; design and cost model
  `D:\CodexProjects\v34-lanes\receipts\WO-RTR-12-PREP\W36-08_ROUTER_GATE.md`
* next step `docs/audit/ARENA_RTR13_PLAN_20261208.md`
