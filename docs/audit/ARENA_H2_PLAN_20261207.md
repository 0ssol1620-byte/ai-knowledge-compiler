# Arena RTR-12 (H2) plan: pods, caps, reserves, cost, teardown (PROPOSAL)

*WO-RTR-11b, 2026-12-07. Planning only: no paid call, no pod, no secret, no gold. Every number is arithmetic on RTR-10 recorded costs and timings (inputs `measured_inputs.json`, sha256 in the lane receipt) and on the SC-1 price snapshot. Allowances (cold start, slack, contingency) are proposals. Nothing is calibrated. Code: `same_condition/h2_plan.py`, `h2_dry_run.py`. Reproduce: `py -3.13 -m same_condition.h2_plan --measured measured_inputs.json`.*

## 1. Size

H2 = 225 source pages (168 10-Q, 57 10-K; RTR-9 manifest `48202887…5a3b`) x {R, H} = **450 page-runs per arm**. The RTR-9 H2 holds SOURCE pages only: stratum H needs `scan_poor` copies built first with a seed declared before the build (as dev2 did). Gold field counts for H2 are not known (sealed): UNVERIFIED, expect roughly 2,330 to 2,560 critical fields per stratum.

## 2. What RTR-10 measured and what changes

| RTR-10 fact (recorded) | Rule for RTR-12 |
|---|---|
| Pods billed 2h00m53s each, 1.2058 / 1.2051 / 1.2044 USD; the reservation (2 h x 0.59 = 1.18) priced GPU only; three overrun events | Reserve **GPU + disk** per hour: all-in 0.5987 USD/h (0.59 + 0.0087; the billed figures imply 0.59862 to 0.59863). `canary.pod_add` accepts only 0.59 and a 2 h cap, so the RTR-12 runner must generalise it; not edited here. |
| Billed cost per page-run was a multiple of the plan price because cold start, waiting for the launcher and idle time are billed | Cost per pod is built from billed hours, not request time |
| C3 used 1.99 h of its 2 h cap for 120 page-runs | Cap from measured p95 page time, split across pods; 450 page-runs do not fit one pod |
| Pods were deleted on a notification, 53 s past the cap | Teardown is triggered by files (section 5), with created + cap as the backstop |
| `list-pod-billing` lags real time by about one hour | Final billed amounts are taken about one hour after deletion and checked against `get-balance` |

## 3. Pod plan (largest pod's cap must stay within 4 h; the plan's absolute 6 h is never planned)

`cap = 0.75 h start allowance + pages x p95 page time + 0.25 h slack`; `reserve = cap x 0.5987`; `expected = (0.75 + pages x mean page time / 3600 + 0.10 teardown) x 0.5987`. Page times are the RTR-10 arm windows over 120 page-runs (mean) and the 95th percentile of settle gaps (1 s resolution).

| Arm | Pods | Page-runs per pod | p95 / mean s per page-run | Cap per pod (h) | Reserve per pod (USD) | Expected per pod (h, USD) |
|---|---:|---:|---:|---:|---:|---|
| C0 `mineru` | 1 | 450 | 18 / 16.05 | 3.250 | 1.945775 | 2.856, 1.710037 |
| C3 `mineru_vlm` | 3 | 150 | 57 / 39.16 | 3.375 | 2.020612 | 2.482, 1.485724 |
| C7 `ovisocr3` | 1 | 450 | 9 / 6.0 | 2.125 | 1.272238 | 1.600, 0.957920 |

C3 on two pods would need a 4.56 h cap, above the 4 h limit, so three pods. Shards are stable, deal R and H round-robin separately, and use salt `arena-h2-v1` (`h2_plan.shard`). Pod reservations total **9.279849 USD**. All pods run in parallel; expected wall time is about 3 h. The 0.75 h cold-start allowance is the canary's own pod-age limit and an upper bound taken from a 0.68 h created-to-first-page gap that included waiting for the launcher: a true cold start was not measured (UNVERIFIED).

## 4. Cost, re-derived from RTR-10 measured costs (USD, 450 page-runs per arm)

| Line | Basis | Without arm H3 | With arm H3 |
|---|---|---:|---:|
| Mistral `mistral-ocr-4-1` | 0.004 per page-run (list, measured usage) | 1.800000 | 1.800000 |
| Gemini `gemini-4-hydrogen`, synchronous | 0.01064 per page-run (measured tokens; refused pages billed their prompt) | 4.788000 | 4.788000 |
| C0, C3 (3 pods), C7 | expected billed hours x 0.5987 | 1.710037 + 4.457172 + 0.957920 | same |
| Claude subscription arm | unpriced, never in a cost per trusted page | 0 | 0 |
| A0 incumbent, local CPU | production COGS not measured | 0 | 0 |
| Arm H3 (Anthropic API), capped at 360 of 450 page-runs | **BLOCKED: no key, no register row.** Priced at the HIGHER of the token estimate (0.0145; subscription tokens x list price 2 / 10 USD per 1M, API image-token counts UNVERIFIED) and the SC-1 plan price 0.024: 360 x 0.024 | none | 8.640 |
| **Expected total** | | **13.713129** | **22.353129** |
| + 30 percent contingency (as the SC-1 plan) | | 17.83 | 29.06 |

**H3 cap and the breach (review r1 note 4).** With all 450 page-runs at the plan price 0.024 the expected total is 24.513129 and 31.87 with contingency, which is ABOVE the proposed USD 30 cap (at the low estimate it would be 20.24, which is why the earlier table looked comfortable). This plan therefore limits arm H3 to 360 page-runs (`h2_plan.H3_MAX_PAGE_RUNS`; 29.06 with contingency, under 30). That is a scope reduction: H3 is then evaluated on a subset, and the subset (which 360 page-runs, drawn by a seed declared before the run) must be named in the preregistration before it is frozen. The alternative, all 450 page-runs, **breaches the USD 30 cap by 1.87 and needs the lead's explicit cost decision** (raise the cap to 32, or accept running without contingency cover). `cost_table(..., with_h3=True)["h3_all_page_runs_at_plan_price"]` prints that scenario and `breaches_cap`.

The SC-1 plan's P3 line was 19.58 (25.46 with reserve), of which 10.80 was arm H3 at 0.024. The re-derived hybrid line is higher than the plan's (7.13 against 4.77) because it is built from billed pod hours; Gemini is higher because it ran synchronously (the plan row is batch). The dry run reproduces the plan's 19.5817 / 25.46 from the snapshot through the real ledger and, separately, the re-derived figures above to the micro-dollar (`H2_DRY_RUN.json` in the lane receipt).

**Proposed ledger caps (the lead decides):** USD 20 without arm H3 (17.83 with contingency), USD 30 with it (29.06 with contingency, H3 capped at 360 page-runs). Envelope arithmetic: ARENA-SC1-ENV-1 is 50; RTR-10 committed 6.471115; 43.528885 remain, so either cap leaves room for RTR-13 (plan 11.31). A one-off spend above USD 100 or any new recurring spend needs a chat confirmation (not triggered here). The paid run itself needs the founder to paste one launcher line.

**Booking rule (review r1 notes 5 and 8).** RTR-10's "committed 6.471115" counts the pod arms twice: 720 per-page settles at request time x GPU rate (1.0990) plus the three pod overrun events (3.615315); billed spend is about 5.372. The envelope arithmetic is therefore conservative, but the RTR-12 runner must book pods at POD level only, as the dry run does, or the double count returns and trips the cap early. The run directory must be created fresh for each run and the watcher must check `run_id` inside `RUN_SUMMARY.json`, or a stale summary from a reused directory would delete every pod at the first poll.

## 5. Teardown (a step of RTR-12, not optional)

- **Per pod:** delete the pod as soon as `collection.<arm>-p<i>.json` exists in the run directory (the runner must write one per shard; RTR-10 wrote one per arm).
- **Whole run:** `RUN_SUMMARY.json` or a stop marker (`STOP`, `STOPPED_BY_SIGNAL`) ends every pod. A hard kill leaves no collection files, so the marker is the signal.
- **Backstop:** `created_at + lifetime_cap_h`; a pod past it is reported as overdue (stop the line) and deleted.
- The lead's watcher polls `h2_plan.teardown_due(run_dir, shards, now)`; it never relies on a notification. After deletion: `list-pods` empty, `list-pod-billing` per pod about one hour later, `pod-settle` at the billed amount, `get-balance` reconciled within 10 percent.

## 6. UNVERIFIED and not done

Cold-start time of a pod; the RunPod line items behind the 0.0087 USD/h non-GPU rate (CLEANED_UP.json quotes 0.0104 and 0.0087); H2 field counts; arm H3 token counts on the API; that the RTR-12 runner writes per-shard collection files; A0 on dev2; the H2 degraded copies; raw bytes of the price pages. No pod was created, no paid call was made, no secret was read.
