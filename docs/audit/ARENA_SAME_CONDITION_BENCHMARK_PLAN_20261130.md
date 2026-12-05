# Arena same-condition benchmark plan (SC-1) — protocol, candidates, cost table

*WO-ARENA-1, 2026-11-30. Planning and offline harness only: no paid call, no RunPod resource, no secret read, no
production contact. Nothing here is a measured result; every figure is a receipt-backed quote, a planning
assumption (labelled), or arithmetic on those. Base: Core `origin/main` `0b3e73d`.*

Constitution points that bind this plan: the Arena is an experiment to **discover** the architecture, not prove it;
if API-only beats the hybrid on trusted output, cost and operational simplicity the architecture changes through an
ADR; pin exact model id, revision, input mode, prompt, schema and price snapshot in a receipt or the capability
does not exist; never compare another benchmark's vendor score as a same-condition result; code, weights, dataset
and hosted-API terms are four separate licences; an OSS licence is not patent freedom to operate; no threshold
here is calibrated.

## 0. Where the evidence stands (so the plan buys only what is missing)

| Fact | Source | Consequence |
|---|---|---|
| ROD-v1: per-page-class model choice does not beat the best single model (production-bound set +0.0011 quality, 95% CI -0.0069..+0.0093 at 1.43x cost; oracle headroom 0.013). Upper bounds (ground-truth classes). **On the unmerged PR #72**, not on `origin/main` | ADR-012 s3 row N (`codex/v34-rtr-0` `6963fde3`) | The router question is not "which model per class" first: it is "is any second reader worth its cost on the strata production actually rasterises". |
| S4 holdout (225 SEC source pages + 225 synthetically degraded copies, 2,330 critical fields per stratum) was scored **once**; the holdout is **spent**. Recipe C3 `mineru_vlm` + peer C7 `ovisocr3`: H false-accept 79/2,037 = 0.0388 (0.0312-0.0481), yield 0.8403; R false-accept 0/2,249; derived 0.0110 / 0.0078 USD per accepted page (lower bound); billed 4.7668 USD for six pods | LEDGER row "S4 (d10-screen-v1) holdout scored"; `receipts/d10-screen-v1/S4/s4.json/s4.json` sha256 `5a84a13a…7d3f`, `publishable: false` | The same pages cannot judge a changed policy (v5 PART 8.4: a policy revised after seeing holdout labels needs a new policy version **and a new holdout**). SC-1 needs a fresh holdout. |
| Hosted arm on the 99 dev pages (not same-condition; hosted outputs were not normalised like S0's): Mistral OCR H 587/632 = 92.9%, R 300/316 = 94.9%, 0 failed pages, 0.388 USD for 97 pages; Gemini `gemini-4-hydrogen` declined 21 of 99 page-runs (`finish_reason RECITATION`, the same 7 of 33 source pages at all three levels), 0.477 USD for 97 pages | LEDGER rows "Hosted arm: full stage done", "Hosted arm `score`" | The ledger itself says the API-only-vs-hybrid question "stays open until a same-condition run ... an ADR". SC-1 is that run. |
| The incumbent production reader is not C0: production takes native text where a page has it and otherwise RapidOCR (`OCR_ENGINE_RELEASE rapidocr-3.9.2-ko-pass-nocls-v3-selftest`, Foundation `workers/foundation-ocr-gpu/app.py:70, 585-608`). **No RapidOCR baseline has been run on any screen corpus.** | ADR-012 s1c; ADR-011 / S4 limits | An arm A0 (incumbent) is mandatory; without it nothing here is a statement about production. |
| 2026-09 Arena: 12 candidates x 5,132 public-benchmark pages, frozen outputs exist (main working tree, untracked), billed **591.02 USD** over 61,839 attempted pages, 283 pods, 66% idle (`cost/campaign-cost.json`: 0.010855 USD per successful page). Container digest is `None` for at least `deepseek_ocr2` in `model_registry.json`; Opus 5 ran on a subscription surface (no price) | `research/model_arena_20260903/model_registry.json`, `HANDOVER.md` | Old outputs can become **REPLAY_OF_FROZEN** receipts that list their missing pins (`legacy_unpinned`) and are never activation-eligible. They are not re-run. |
| Shadow in production measures class mix only: all 12 rows so far are `raster_text`; page class is post-read information | WO-ROUTER-STATUS-1 s1; WO-ROUTER-AUDIT-1 | WO-RTR-4 (>= 100 traced compiles) is an input to whether P3 is worth its GPU line. Held by the lead before WO-E-ARN-2 (`router-mcp-20261123.md:81`). |

## 1. Protocol

### 1.1 Corpus (fresh holdout, same family as the screen)

- **Source and gold.** SEC EDGAR primary documents (10-K, 10-Q, 10-K/A, 20-F, 10-KT; 23,482 filings 2017-2026; register `data_sec_edgar_filings`, `rights_class: public_record`, `EVALUATION_ONLY`) with gold values from the SEC Financial Statement Data Sets (`data_sec_fsds`, `EVALUATION_ONLY`), bound to critical fields by the d10 builder. Gold is XBRL-derived: no human adjudication cost, no model-annotated gold.
- **Strata (as in S4).** R = source pages rendered as images; H = the same pages synthetically degraded (`scan_poor`: 100 dpi, JPEG 35, blur, noise, skew <= 2.5 deg). H is **not** real scans.
- **Partitions, disjoint by filer** from each other and from the d10 dev set (33 source pages / 99 page-runs) and the spent S4 holdout (225 source pages): **dev2 = 60 source pages** (prompts, normaliser and margins freeze here); **H2 = 225 source pages**, sealed, opened once. Sizes follow S4 (about 10.4 critical fields per page-run: 2,330 / 225), so dev2 is about 1,240 fields over both strata and H2 about 4,660. Selection by manifest hash; one access-log line.
- **Page-run** = one page read once by one arm. dev2 = 120, H2 = 450.
- **Not covered, stated up front:** real scans, Korean/DART, charts, handwriting, non-SEC layouts, and born-digital pages with native text (production never rasterises them). Anything the plan concludes holds only for SEC raster pages. Whether enough unused filers exist for a fresh dev2 + H2 is **unverified** (P1 checks it; if not, SC-1 stops and says so).
- **P0 replay corpus.** The 2026-09 frozen outputs on public benchmarks (OmniDocBench 1,651, olmOCR-Bench 1,403, ParseBench 2,078). Descriptive only.

### 1.2 Arms and licence status

Candidate = registry id. A registry row on `origin/main` (`infra/model-registry/models.yaml`) is **not** a licence and **not** a pin: every row is `candidate_unverified`, null or partial revision, zero traffic. Licence state is read from `docs/ip/TECHNOLOGY_INTAKE_REGISTER.yaml` on the Core V34 lineage (`codex/v34-rtr-0` `6963fde3`, `arena_intake` rows; **that lineage is not on `origin/main`**). Four axes are separate; "cleared_evaluation_only" never means production, and none of this is legal review or freedom to operate.

| Arm | Registry id / exact id | Kind | Register row, status | Axes (code / weights / dataset / hosted) | What is not cleared (quoted from the row) |
|---|---|---|---|---|---|
| A0 incumbent | native text + RapidOCR `rapidocr-3.9.2-ko-pass-nocls-v3-selftest` (Foundation worker) | native | **no row** | unread | Needs a register row (code licence of RapidOCR and its model files). Runs on local CPU: 0 cash. |
| C0 | `mineru` (`opendatalab/PDF-Extract-Kit-1.0` @ `ed6b654c…`) | self_hosted | `model_mineru_pipeline` ORANGE **EVALUATION_ONLY** | cleared_eval / cleared_eval / review_required / n.a. | Production use ("the AGPL statement in the weights card body needs counsel"); redistribution |
| C3 | `mineru_vlm` (`opendatalab/MinerU2.5-Pro-2605-1.2B` @ `bff20d4a…`) | self_hosted | `model_mineru_vlm` ORANGE **EVALUATION_ONLY** | same | Production use ("weights licence is metadata only"); redistribution of weights and image |
| C7 | `ovisocr3` | self_hosted | `model_ovisocr3` GREEN **EVALUATION_ONLY** | same | Production use; Korean unverified. **No `ovisocr3` row in `origin/main` `models.yaml`** (only `ovisocr2`); the registry row is a founder item (LEDGER) |
| H1 | `mistral_ocr_4` = `mistral-ocr-4-1` (never an alias) | hosted_api | `hosted_mistral_ocr` ORANGE **EVALUATION_ONLY** | n.a. / n.a. / n.a. / cleared_eval | **"Publishing any Mistral performance number before §6.1(b) is resolved; sending holdout, owned or customer pages"** |
| H2 | `gemini-4-hydrogen` | hosted_api | `hosted_google_gemini` ORANGE **EVALUATION_ONLY** | same | Free tier; outputs as gold/training; Google APIs Terms (captured, not read). No `registry_provider_key` yet |
| H3 | `claude-sonnet-5-5` (API model id not read from the pricing page) | hosted_api | **no row** | unread | Blocked until a hosted-axis snapshot + row exist. Founder-typed key needed; no presence check made here |
| H4 / H5 (optional) | Haiku 5.5 / Opus 5.5 ceiling | hosted_api | **no row** | unread | same; H5 is a ceiling reference, not a candidate |
| not in plan | OpenAI `gpt-6.2-sol` / `gpt-6-luna` | — | no row | — | The pricing page lists no modality, so image input is **not established**; capability must come from a pinned smoke, never the name. Same cost arithmetic as H3/H4 if added. |
| excluded | Opus 5 via subscription (2026-09 arm) | subscription | n.a. | — | No price: a cost-per-trusted-page comparison cannot include it (`unpriced_subscription`). Its frozen outputs may appear only as a REPLAY receipt. |

The earlier Arena's other open models are not rerun: the d10 screen kept C0 and chose C3 then C7 by its preregistered rule (LEDGER rows 1407, 1458, as quoted in ADR-012 §2); the 12-model public-benchmark outputs enter via P0 replay only.

### 1.3 Conditions pinned per arm (the receipt refuses a missing pin)

Model id and exact revision (self-hosted: 40-64 hex + image digest `sha256:…` + runtime version; hosted: the response-reported model version + `api_version`; aliases such as `latest`, `mistral-ocr-latest`, `main` are rejected), **input mode** (`page_image_png`, one renderer, spec sha256 shared by every arm), **prompt** id + sha256 (frozen on dev2 before H2 exists), **schema** id + sha256, **normaliser** id + sha256 (the *same* contract for hosted and self-hosted outputs; the earlier hosted `score` was not same-condition precisely because it was not normalised), **evaluator** revision + sha256, decoding (temperature 0, max output tokens, Gemini thinking bound), and **price snapshot** id + sha256 + captured_at + basis. Raw provider output is preserved; the normaliser converts representation only and never fills a gap.

Price snapshot of this plan: `docs/audit/ARENA_SC1_PRICE_SNAPSHOT_20261130.json`, sha256 `f1d49172…b781` (`f1d491725383dac12a64b987465787569308a85fc7a470bd86d3a69bdbcfb781`). It was captured by WebFetch, which returns a **summarised reading of the page, not the raw bytes**; so no raw-page hash exists. Before any paid run the operator saves raw bytes of each source URL beside the ledger and the arm receipts carry those hashes. Rows read: Mistral (`docs.mistral.ai/models/ocr-4-1`: USD 4 per 1,000 pages, 5 annotated; no batch discount stated), Gemini (`aistudio.google.com/docs/pricing`, the `ai.google.dev` URL 301-redirects; `gemini-4-hydrogen` 1.50 / 7.50 per 1M tokens, batch 0.75 / 3.75; page text 118,365 chars, first 100,000 read), Anthropic (`platform.claude.com/docs/en/about-claude/pricing`: Sonnet 5.5 2 / 10, Haiku 5.5 0.10 / 0.50, Opus 5.5 4 / 20, batch half; image-token pricing **not read**), OpenAI (`developers.openai.com/api/docs/pricing`: modalities unlabeled), RunPod (`runpod.io/pricing`: RTX 4090 secure pod 0.89 USD/h, A40 0.59/h; serverless per-second rates **not listed on the page text**, per-hour 1.22 for A40/A6000 48 GB). The API model ids for Haiku/Opus 5.5 and Sonnet's were not read from the page: `api_model_id_verified: false`.

### 1.4 Execution rule (also the FTO design-around)

Every arm reads **every** page unconditionally, in parallel; nothing is conditional on another arm's output. Escalation, hold-on-disagreement and any routing policy (the S4 recipe, an API-peer recipe, per-class routing, expected-verified-cost routing) are then **replayed offline on the stored outputs matrix**. Two consequences: (a) the whole policy space is evaluated for the price of the arms, and a policy can never be tuned on the data it is judged on (policies freeze on dev2, run once on H2); (b) the benchmark never executes the "first model -> QoS comparison -> conditional second model" shape that `tech_ibm_sequential_inference` marks DESIGN_AROUND. Serving a conditional second reader in production remains behind the FTO-1A engineering conformance check (ADR-012 §4); this plan does not touch it.

### 1.5 Metrics (every rate carries its denominator; failure classes never merged)

1. **Trusted output** (per stratum R and H, never pooled): yield = `accepted_exact / fields_total`; false-accept = `(accepted_total - accepted_exact) / accepted_total`, Wilson 95%; `pages_trusted` = pages whose every critical field is accepted and exact; held fields counted, never accepted.
2. **Operational failure** (pod lost, HTTP 5xx, timeout, transport) and **semantic failure** (empty output, malformed, provider refusal such as `RECITATION`, wrong value) are separate buckets in every receipt, each with its denominator `pages_attempted`. A refusal is a semantic failure and is not retried (as in the hosted arm: `provider_retry_count 0`).
3. **Cost per trusted page** = total cost of the policy over **all** pages including failed pages and every read the policy needs / `pages_trusted`; mapped onto the Core router's `RouteCostCandidate`: `inference_cost` = billed per page, `critical_failure_probability` = the Wilson upper bound of false-accept, `recovery_probability/cost` from held fields. Billed where available, else derived lower bound, else list price (stated per row; never mixed into one number). $1.23/1,000 pages style raw GPU figures never sit beside a retail price.
4. **Latency** p50 / p95 per page, batch and interactive reported separately (batch is not interchangeable until equivalence is measured, H5 below).
5. **Operational simplicity** (the third leg of the architecture question): services and credentials to run, cold-start seconds, pods created and torn down, operational-failure rate, number of pins that can drift. A table, not a score.
6. **Paired statistics**: by document, McNemar at page level and paired bootstrap on field level; 95% intervals; the incumbent A0 is always in the pair set.

### 1.6 Hypotheses and preregistered decision rules

Margins below are **proposals, uncalibrated**; they are frozen by the lead and an independent reviewer after P2 (once the pilot's paired discordance shows what H2's n can resolve) and **before H2 is opened**. A comparison H2 cannot resolve is declared underpowered before opening, not after.

| id | hypothesis | decided by |
|---|---|---|
| H1 | **API-only beats or matches the hybrid** on trusted output, cost per trusted page and operational simplicity: the best API-only policy (single reader, or two API readers holding on disagreement - evaluated offline) is non-inferior to the best hybrid policy on yield and false-accept in both strata **and** costs no more per trusted page. | If supported: an ADR proposes the architecture change; no code. If the API arms win cost but not false-accept, the answer is "inconclusive", not "supported". |
| H2 | The hybrid beats API-only on the degraded stratum H (the recipe's measured strength), at a cost per trusted page below the cheapest API policy that matches its false-accept. | Both directions reported. |
| H3 | **Routing does not beat the best single arm**: the best policy over the matrix (S4 recipe, per-class, expected-verified-cost) gains less than the preregistered margin over the best single arm, in cost per trusted page at equal false-accept. Corroborates or contradicts ROD-v1 on a different corpus and with real costs. | If supported: the router's first activation is "incumbent stays"; the Arena result is the finding. |
| H4 | The incumbent A0 (native + RapidOCR) is already within margin of the best arm on stratum R, so no rasterised-page reader earns its cost on R. | Decides whether a router for raster pages has any use on SEC-like pages. |
| H5 | Batch and interactive outputs are equivalent for the hosted arms (30 pages run both ways in P2, same prompt). | If not equivalent, batch prices are not used for the cost table. |

### 1.7 Stop rules

- **Per arm, first 30 page-runs of P2**: stop that arm if operational failures exceed 25% of attempts, if any pin cannot be recorded, or if measured cost per page exceeds 3x its planning price. Gemini-style refusals are semantic failures and do **not** stop an arm (they are a result).
- **Budget**: the envelope is a hard cap enforced by the ledger (reserve worst case before each call, refuse at 100%, alerts at 50% and 80%); no auto-resume after a usage-limit stop (founder rule).
- **Gate P2 -> P3**: every arm receipt valid; measured cost per page within 1.5x the table; token assumptions replaced by measured tokens; margins frozen; H2 manifest sealed. **Gate P3 -> P4**: P3 receipts valid, no catastrophic arm.
- **Stop the line** (constitution): cross-tenant leak, secret in any log or receipt (credential scan on every receipt directory), source/evidence hash mismatch, runaway GPU or API spend, historical evidence overwritten, unlicensed component in production.
- **GPU**: pods use the Arena's existing lifetime caps (2 h canary, 6 h run) and are deleted on exit; `get-pod`/`list-pods` are not used on Arena pods (they print the worker token env).
- **Holdout**: H2 is opened once. A policy changed after seeing H2 labels is a new policy version and needs a new holdout.

### 1.8 Receipts

One **arm receipt** per arm per phase and one **benchmark receipt** per phase, both in `docs/contracts/arena-receipt.v1.schema.json` (sha256 `fe7911f591ccb35a31656c1da4e1a0d912e244794f00ee0d7de97f5f3aa1e002` at this commit) and validated by `research/model_arena_20260903/same_condition/receipt.py`. A receipt without exact pins, with a merged failure bucket, with a cost-per-page that does not equal derived cost over trusted pages, or whose digest does not match is rejected. Receipts are private; nothing goes under `docs/evidence/` or into a claims pack, because the Mistral §6.1(b) question is unresolved and a number needs a receipt first. Contract for the Foundation consumer: `docs/audit/ARENA_RECEIPT_CONTRACT_WO-E-ARN-2_20261130.md`.

## 2. Cost table

Reproduce: `py -3.13 -m same_condition.cost_plan` from `research/model_arena_20260903/` (output kept at `D:/CodexProjects/v34-lanes/receipts/WO-ARENA-1/cost_table.out.json`, snapshot sha256 `f1d49172…`). Prices are planning prices from the snapshot above; "MEASURED" rows come from the ledger, "ASSUMPTION" rows are labelled and are replaced by P2's measured tokens before P3 is released.

### 2.1 Per page-run price of each arm

| Arm | USD per page-run | Basis and arithmetic |
|---|---:|---|
| A0 incumbent (CPU) | 0.000000 | no marginal cash on local CPU; **production COGS is not measured** |
| HY hybrid, three readers read every page (C0 + C3 + C7) | 0.010593 | MEASURED: S4 billed 4.7668 / 450 page-runs (six pods, includes cold start and teardown; derived 2.8452, billed/derived 1.675) |
| H1 `mistral-ocr-4-1` | 0.004000 | LIST: USD 4 / 1,000 pages; measured 0.388 / 97 = 0.0040 |
| H2 `gemini-4-hydrogen` (batch) | 0.004922 | MEASURED: 0.477437 / 97 submitted pages; 21 of 99 page-runs were declined, so the price per *answered* page is higher |
| H3 `claude-sonnet-5-5` standard | 0.024000 | ASSUMPTION: 2,000 in x 2 / 1M + 2,000 out x 10 / 1M = 0.004 + 0.020 |
| H4 `claude-haiku-5-5` standard (optional) | 0.001200 | ASSUMPTION: 2,000 x 0.10 / 1M + 2,000 x 0.50 / 1M = 0.0002 + 0.0010 |
| H5 `claude-opus-5-5` standard, ceiling, P3 only (optional) | 0.048000 | ASSUMPTION: 2,000 x 4 / 1M + 2,000 x 20 / 1M = 0.008 + 0.040 |

Token basis: Gemini measured 1,121-1,150 prompt tokens and at most 1,279 output (+ 1,807 thought) per page; x 1.3 for the Claude 4.7+ tokenizer ("approximately 30% more tokens", pricing page), rounded **up** to 2,000/2,000. Whether an image page costs about that many Claude/OpenAI input tokens is **not verified** (image-token pricing was not read). Standard prices are used for Claude (an upper bound); batch would halve them but needs H5 first.

### 2.2 Per phase (page-runs x per-arm price; "required" = A0, HY, H1, H2, H3)

| Phase | What | Page-runs | Required arms USD | + 30% reserve | Cumulative (required, +30%) | Optional arms USD (H4; H5 in P3) | Cumulative incl. optional (+30%) |
|---|---|---:|---:|---:|---:|---:|---:|
| P0 | Replay frozen 2026-09 outputs and S4 aggregates into REPLAY receipts | 0 new | 0 | 0 | 0 | 0 | 0 |
| P1 | Fresh holdout build, gold binding, incumbent A0 baseline on CPU, normaliser v2 over hosted outputs, preregistration | 0 | 0 | 0 | 0 | 0 | 0 |
| P2 | Pilot on dev2: 60 source pages x {R,H} | 120 | 5.2218 | 6.79 | 6.79 | 0.144 | 6.98 |
| P3 | Final: H2, 225 source pages x {R,H}, opened once | 450 | 19.5817 | 25.46 | 32.24 | 22.140 | 61.21 |
| P4 | Repeat x2 on a 100 page-run stratified subset (PART 34: three runs, non-determinism) | 200 | 8.7030 | 11.31 | 43.56 | 0.240 | 72.84 |
| P5 | Extension strata (real scans, Korean, Failure Zoo): **not in the ask**; corpus not assembled; human adjudication unpriced | 400 | 17.4060 | 22.63 | (separate) | 0.480 | — |

Arithmetic (required, per page-run): 0 + 0.010593 + 0.004000 + 0.004922 + 0.024000 = 0.043515. P2: 120 x 0.043515 = 5.2218; x 1.3 = 6.79. P3: 450 x 0.043515 = 19.5817; x 1.3 = 25.46. P4: 200 x 0.043515 = 8.7030; x 1.3 = 11.31. Cumulative: 6.79 + 25.46 + 11.31 = 43.56. Optional: H4 770 x 0.0012 = 0.924, H5 450 x 0.048 = 21.60; with the reserve (0.924 + 21.60) x 1.3 = 29.28; 43.56 + 29.28 = 72.84.

### 2.3 Sensitivity and the USD 100 per month cap

| Scenario (required arms, +30%) | Total | With optional H4 + H5 |
|---|---:|---:|
| Base (table above) | **43.56** | 72.84 |
| GPU line x 1.203 (RTX 4090 today 0.89 vs 0.74/h in the 2026-08 campaign; S4's GPU is not verified, so an upper sensitivity) | 45.71 | ~75.0 |
| GPU line at the 2026-09 campaign's pessimistic rate: 3 x 0.010855 = 0.032565 per page-run (pods 66% idle, `campaign-cost.json`) | 65.55 | 94.83 |

The one-off plan stays below USD 100 in every scenario; the pessimistic-GPU line with both optional arms reaches **94.83 of 100**. The monthly GPU ceiling the lead recorded (USD 100 a month, scale-to-zero, LEDGER row 1584) was set for serving the two-reader shadow; this benchmark is counted against the same number to be conservative. **Month-to-date spend is not verified here** (no RunPod or billing call was permitted): known November items are S4 billed 4.7668, the hosted arm's actual draw 0.4947 of its USD 13.47 credit (settled-in-ledger figure 15.366 of 25 is the worst-case reservation view) and earlier d10 stage pods, whose total is not in one row. The lead reads billing before approval.

**Cheapest answer-first order.** (1) P0 + P1 at USD 0 give the incumbent baseline and the class-mix question (with WO-RTR-4) and decide whether any rasterised-page reader is worth testing at all (H4). (2) P2 at **6.79** (3.04 without H3, which also removes the Anthropic credential and register-row dependency: required total becomes 19.5) confirms every price, token and refusal assumption on pages that burn no holdout. (3) Only then P3 (+25.46) and P4 (+11.31). Dropping H3 entirely: required total = 43.56 - 770 x 0.024 x 1.3 = **19.5**; the API-vs-hybrid question is then answered with Mistral and Gemini only (Gemini declined 21% of page-runs on the dev set, so H1 would rest on Mistral).

### 2.4 What the plan asks the founder to approve

**USD 50** envelope (`ARENA-SC1-ENV-1`): phases P2-P4, required arms, covers base 43.56 and GPU-rate drift 45.71, hard-capped by the ledger; the pessimistic-GPU scenario (65.55) would stop at the cap and return to the founder rather than spend past it. **Optional, separate yes/no: +USD 25** (envelope 75) for H4 Haiku and the H5 Opus 5.5 ceiling. P5 (22.63 + unpriced adjudication) is **not asked** and needs its own plan. Total asked now: **USD 50** (USD 75 with the optional arms). Neither figure is a new recurring spend. One-off spend below USD 100 does not by itself need a chat confirmation under CLAUDE.md; the lead's directive is to put it to the founder anyway.

## 3. Decisions for the founder (short)

| # | Decision | Recommendation |
|---|---|---|
| D1 | Spend envelope USD 50 (P2-P4, required arms); optional +25 for H4/H5. P0/P1 cost nothing and can start now | Approve 50; decide the optional 25 after the P2 pilot, when the token assumption is measured |
| D2 | **Licence reading:** the register says hosted arms may not be sent "holdout, owned or customer pages". H2 is a *fresh* holdout of public EDGAR pages. May H2 go to Mistral and Gemini (paid tier, no training: Mistral CTS §4.2, Gemini paid tier "Used to improve our products: No")? | Yes for public-record SEC pages, recorded as a founder licence reading (not legal review, not FTO). If no: hosted arms stay on dev2 only and H1 is inconclusive by design |
| D3 | Anthropic arm: a hosted-axis register row (commercial terms snapshot, benchmark-publication clause) and a founder-typed API key. No presence check was made here | Provide, or drop H3/H4/H5 (required total 19.5) |
| D4 | Registry rows: `ovisocr3` (C7; absent from `origin/main` `models.yaml`), `gemini-4-hydrogen` provider key, RapidOCR (A0) | Add before P2; hybrid without C7 would be a different arm than S4's recipe |
| D5 | Publication: Mistral §6.1(b) is unresolved, so every Mistral number stays internal | Keep all SC-1 receipts private; no public Arena claim from SC-1 |
| D6 | Keys for GEMINI/MISTRAL exist as user-environment names per the ledger; runs that use them start from the founder's prepared `!` launcher line, never from an agent | Unchanged practice |

## 4. What is unverified or missing

Month-to-date spend; whether enough unused SEC filers exist for dev2 + H2; RapidOCR licence and an A0 harness (CPU, code in the Foundation worker); Anthropic and OpenAI image-token costs and API model ids; raw-byte hashes of the price pages; the d10 builder, normaliser v2 and evaluator live in the V34 lanes' worktrees, not on `origin/main`, so P1 needs them merged or copied under a reviewed change; no provider adapter exists in the harness (the runner's registry is empty on purpose); a REPLAY receipt generator for the 12-model outputs is not written; the second reader of ADR-012 (C3/C7) still needs weight commercial licences before any serving, which SC-1 does not decide.
