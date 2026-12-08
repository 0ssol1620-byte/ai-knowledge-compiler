# RTR-12 result — the 450-page Arena, one open, six arms, 2026-12-08

**What this is.** The scorecard of the RTR-12 Arena run: six readers, 450 pages each
(225 digital `R` + 225 degraded `H`), one gold open. The numbers below are the
custodian's. This document transcribes them and adds nothing: it is the receipt the
router policy (`ARENA_W36_08_ROUTER_DECISION_20261208.md`) and the RTR-13 plan cite.

**What this is not.** A statement that any reader is good on a customer's documents.
The corpus is SEC public filings, the degraded stratum is a declared synthetic
degradation of the same pages, and no threshold in this document is calibrated
against a TAVONEL corpus.

Provenance: custodian `pickle-custodian`, run by
`cd custody\h2 && py -3.13 -B run_open.py --who "pickle-custodian"`.

| artifact | value |
|---|---|
| `custody\h2\outbox\aggregates.json` | 8,264 B (local copy `work/rtr12_out/aggregates.json`) |
| `custody\h2\outbox\per_page_counts.jsonl` | 404,844 B, 2,700 rows = 6 arms × 450 pages, sha256 `52a1a5a0…cc3d8` |
| `custody\h2\vault\h2_access.jsonl` | 3 lines (seal, grant, open), hash chain, last sha `3e597d43…5e87` |
| scorer output | `scorer_output_sha256 d5db9fd0…b229c`; gold-string scan 2,182 checked, clean; credential scan clean |
| gold | sha256 `34cb15b4…7cae`, sealed at 2026-12-08T08:51:01Z, opened once |
| manifest | sha256 `48202887…5a3b` |
| strata | R 225 / H 225 pages; gold critical fields 2,623 per stratum, identical across arms |

## 1. Scorecard

`yield` = exact critical fields / 2,623. `trusted` = pages whose every gold field was
matched, out of 225. `false-accept` = `accepted_not_exact / accepted_fields` under the
`single:<arm>` policy, computed by the same scorer for the fields the vault keeps null.

| arm | R yield | R trusted | H yield | H trusted | all yield | all trusted | false-accept R / H | $/page | 450 pages |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `a0_incumbent` | 0.6973 (1,829) | 33 (14.7%) | 0.1113 (292) | 0 (0%) | 0.4043 | 33 | 0.54% / 76.5% | $0 | **$0** |
| `mineru` (C0) | 0.7815 (2,050) | 59 (26.2%) | 0.1525 (400) | 0 (0%) | 0.4670 | 59 | 10.9% / 66.2% | 0.003800 | **$1.710** |
| `mineru_vlm` (C3) | **0.9257 (2,428)** | **139 (61.8%)** | 0.8555 (2,244) | 103 (45.8%) | 0.8906 | 242 | 0.04% / 5.36% | 0.009905 | **$4.457** |
| `ovisocr3` (C7) | 0.9024 (2,367) | 124 (55.1%) | 0.8387 (2,200) | 94 (41.8%) | 0.8706 | 218 | 0.13% / 5.58% | 0.002129 | **$0.958** |
| `mistral_ocr_4` | 0.9211 (2,416) | 138 (61.3%) | **0.8997 (2,360)** | **118 (52.4%)** | **0.9104** | **256** | 0.04% / 0.84% | 0.004000 | **$1.800** |
| `gemini_4_hydrogen` | 0.5848 (1,534) | 76 (33.8%) | 0.5963 (1,564) | 63 (28.0%) | 0.5905 | 139 | 0% / 0.32% | 0.010640 | **$4.788** |

Planned cost **$13.713**; with the 30% reserve $17.83; cap $20. Committed for the whole
run (pods and hosted, including the two pod batches that served nothing) **$10.621986**
— see `ARENA_RTR12_RUN_RECEIPT_20261208.md`.

Failure stubs, visible before the open and scored as `semantic:unreadable_output`:
`gemini_4_hydrogen` R 56 / H 57 = **113 pages** (`finish_reason_not_stop` 109,
`http_503` 4); `mineru` R 2 / H 6 = **8 pages** (`empty_output`); the other four arms 0.

### Cost per trusted page (plan unit prices)

| arm | trusted | $/trusted |
|---|---:|---:|
| `a0_incumbent` | 33 | $0 |
| `mistral_ocr_4` | 256 | **$0.00703** |
| `ovisocr3` | 218 | $0.00439 plan / $0.0207 at the dev billed unit |
| `mineru_vlm` | 242 | $0.01842 / $0.01867 billed |
| `mineru` | 59 | $0.02898 / $0.0766 billed |
| `gemini_4_hydrogen` | 139 | $0.03445 |

RTR-10 dev billed per page: C0 $0.010049, C3 $0.010043, C7 $0.010036 — 4.28×, 1.86×
and 12.87× the plan, the L8 FAIL already recorded. Hosted figures are list prices, not
bills; the actual hosted bill is in the run receipt.

## 2. Policies (fields accepted / gold 2,623; held; trusted / 225)

| policy | R yield | R trusted | R false-accept | H yield | H trusted | H false-accept |
|---|---:|---:|---:|---:|---:|---:|
| `single:mistral_ocr_4` | 0.9215 (2,417) | 138 | 0.04% | 0.9074 (2,380) | 118 | 0.84% |
| `per_class` (mistral per kind) | 0.9215 (2,417) | 138 | 0.04% | **0.9074 (2,380)** | 118 | 0.84% |
| `expected_verified_cost` (mistral+ovisocr3) | 0.8948 (2,347) | 121 | 0.04% | 0.8273 (2,170) | 92 | 0.23% |
| `s4_recipe` (mineru_vlm+ovisocr3) | 0.9005 (2,362) | 122 | 0.04% | 0.8063 (2,115) | 83 | 1.18% |
| `api_peer` (mistral+gemini) | 0.5825 (1,528) | 73 | 0% | 0.5875 (1,541) | 58 | 0% |
| (ref) `single:mineru_vlm` | 0.9260 (2,429) | 139 | 0.04% | 0.9039 (2,371) | 103 | 5.36% |
| (ref) `single:ovisocr3` | 0.9032 (2,370) | 124 | 0.13% | 0.8883 (2,330) | 94 | 5.58% |
| (ref) `single:mineru` | 0.8768 (2,300) | 59 | 10.87% | 0.4518 (1,185) | 0 | 66.24% |
| (ref) `single:a0` | 0.7011 (1,839) | 33 | 0.54% | 0.4735 (1,242) | 0 | 76.49% |
| (ref) `single:gemini` | 0.5848 (1,534) | 76 | 0% | 0.5982 (1,569) | 63 | 0.32% |

Policy cost over 450 pages and per accepted field / per trusted page:
`per_class` **$1.800** (4,797 accepted → $0.000375; 256 trusted → $0.00703),
`expected_verified_cost` **$2.758** (4,517 → $0.000611; 213 → $0.01295),
`s4_recipe` **$5.415** (4,477 → $0.001210; 205 → $0.02642),
`api_peer` **$6.588** (3,069 → $0.002147; 131 → $0.05029).

## 3. Hypotheses H1–H5

| hypothesis | pre-registered bar | measured | verdict |
|---|---|---|---|
| **H1** API-only ≥ hybrid on yield, false-accept and cost per trusted page | yield margin 0.03, false-accept 0.03, cost ratio ≤ 1.20; API-only = Mistral + Gemini | R: Mistral 0.9211 vs C3 0.9257 → **−0.0046 (inside the margin)**; H: Mistral 0.8997 vs C3 0.8555 → **+0.0442 (API ahead)**, and +0.061 against C7. Cost per trusted page $0.00703 vs C3 $0.01842 = **0.38 (API ahead)**. Gemini 0.5848 / 0.5963 trails badly (113 pages lost to the RECITATION filter) | **partially supported** — supported on H and on cost, not detected on R |
| **H2** on the degraded stratum the hybrid beats API-only and costs less | superiority lower bound > 0 | C3 0.8555, C7 0.8387, C0 0.1525 < Mistral 0.8997 (**−0.044 / −0.061 / −0.747**); cost also 2.5× (C3 $0.0099 vs $0.004) | **rejected (opposite direction)** |
| **H3** routing does not beat the best single arm | at this resolution no gain detected = supported (not an equivalence claim) | best single arm = Mistral (R 0.9211 / H 0.8997, trusted 138 / 118). `per_class` R 0.9215 (tied), H 0.9074 (**+0.0077**), trusted 138 / 118 identical; EVC 0.8948 / 0.8273, S4 0.9005 / 0.8063, api_peer 0.58 all behind | **supported** (no gain detected) |
| **H4** A0 ≥ best arm − 0.03 on R | 0.03 | A0 R 0.6973 vs best 0.9257 = **−0.2284**; A0 H 0.1113, trusted 0 | **rejected** |
| **H5** hosted batch = interactive (30 pages) | no data | batch not run | **not run** |

Power (pre-registration §7): Mistral vs C3 is RESOLVABLE on both strata; **Mistral vs C7
on H is UNDERPOWERED (0.0303)**; every Gemini pair is UNDERPOWERED; the policy-level
power cannot be computed (technical comparison). These verdicts carry that limit.

## 4. How to read it

1. **On the degraded stratum the API reader wins.** Mistral H 0.8997 vs C3 0.8555 —
   the opposite of the dev2 point estimate, which is why the 450-page run existed.
2. **The hybrid's weakness on H is misreading, not recognition.** C3 and C7 false-accept
   at 5.36% and 5.58%, more than six times Mistral's 0.84%; the trusted-page loss
   (103 / 94 vs 118) comes from there.
3. **C0 is useless on the degraded stratum** — H yield 0.1525, no all-exact page,
   false-accept 66%.
4. **The S4 pairing loses on H** — 0.8063 against the single C3 0.8555; the agreement
   filter held 508 fields.
5. **Gemini refused 25% of its pages** (RECITATION) and is last on cost per trusted page.
6. **R is close**: C3, Mistral and C7 sit at 0.90–0.93, inside the margin.
7. False-accept here means "the reader produced a value that is not the gold value"; a
   trusted page means "every field on that page was exact". Decisions outside the vault
   (cost, trusted) were computed separately (§1–§2) and are the custodian's.

## 5. Deviations (carry these into any citation)

1. **The seal is late.** Arm outputs existed before the seal at 2026-12-08T08:51:01Z; the
   claim "sealed before the run" does not hold for this run.
2. **The review is self-review.** The modifier and the reviewer are the same; there is no
   second reader.
3. **The run was split across three directories** — `rtr12_run` (A0), `rtr12_run2`
   (hosted ×2), `rtr12_run3` (pods ×3). The hosted arms were not re-run.
4. **Coverage** — all six arms read all 450 pages, zero missing; the request did not pin
   page ids, so 450 is the union.
5. **Custodian procedure deviations in this run** — (a) the first command refused to seal
   on a manifest byte pin (zero opens); (b) the lead repaired `run_open.py` (outside the
   pin) and three `__pycache__` files, then re-ran; (c) every pin (gold, manifest, scorer
   digest, six arm manifests, request) was re-checked before scoring; (d) `--requester`
   defaulted to `track-B run (rtr12-h2-20261208b/c)`, separate from the custodian.
6. **Scorer format deviation** — the arm failure stubs are `{"failure": …}` while
   `h2_score.prepare` only understands `{"error": …}`, so Gemini's 113 and MinerU's 8
   pages were counted `semantic:unreadable_output` rather than `operational`. The totals
   are identical; only the label differs.
7. **The runner has no operational-failure-rate stop.** The 401 shard walked all 450
   pages and recorded failures instead of stopping. No data harm (that shard is excluded
   by arm `created_at` and directory), but RTR-10's stop rule must return before RTR-13.

## 6. Reproduction

* audit log `D:\CodexProjects\v34-lanes\custody\h2\vault\h2_access.jsonl` (3 lines)
* `custody\h2\outbox\aggregates.json`, `custody\h2\outbox\per_page_counts.jsonl`
  (write-once, never edited)
* local copies `work/rtr12_out/`; stderr of the open empty; run log
  `C:\Users\yspow\rtr12_open_out.log`
* pre-registration `docs/audit/ARENA_PREREG_H1H5_RTR12_FROZEN2_20261208.json`
  (frozen_at 2026-12-08T05:59:13Z, supersedes v1's future timestamp)
* run receipt `docs/audit/ARENA_RTR12_RUN_RECEIPT_20261208.md`; pod incident
  `docs/audit/ARENA_RTR12_INCIDENT_PODS_20261208.md`
