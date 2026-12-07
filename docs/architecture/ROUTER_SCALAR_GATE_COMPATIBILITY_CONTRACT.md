# Router scalar-gate compatibility contract

- Work order: WO-ROUTER-CORE-1 (2026-11-30). ADR: `docs/adr/ADR-012-router-phase6-shadow-step.md`.
- Ladder rung this document opens: **compatibility contract**. The code that follows it is the
  **shadow** rung and is off by default. Benchmark, canary, rollout and deprecation have not begun.
- Status vocabulary: `docs/audit/V4_MIGRATION_MATRIX.md` (row 8). Everything here is
  `IMPLEMENTED_NOT_PROVEN`. No threshold is calibrated; `CalibrationTable.calibrated` stays `False`.

## 1. Why

`CLAUDE.md`: "Never route on a scalar blind quality score." The campaign published that hypothesis
as not supported (`docs/evidence/artifacts/folynta-blind-quality-detection-2026-08-08.json`,
`outcome.statement`; receipt `sha256:3549c359625e7b28a23e2cb09f934118d4aee3874fc196dd441ff0dc26e5ce13`).
`WO-ROUTER-AUDIT-1` found two scalar reads in the Core page router. This contract replaces them,
as a shadow, without changing what the router decides.

## 2. What is frozen (legacy stays authoritative)

`akc_router.select_first_route`, `decide_escalation` and `estimate_route_credits` keep their
signatures and their results for every input. They run on `engine.LEGACY_GATES`. Callers that
decide a route today (`services/api/src/akc_api/services.py`, `workers/cpu-document`,
`benchmark/evaluators/system_algorithms.py`) are unchanged in what they decide. The pre-existing
suites (`packages/router/tests`, `tests/unit/test_router_preflight.py`, `test_router_extended.py`)
pass unchanged. Protected Core (`akc_cir.*`) is not touched.

## 3. The seam

`engine.RoutingGates` holds the three scalar reads as predicates. Only `LEGACY_GATES` is ever
used by an authoritative path. `categorical_shadow.CATEGORICAL_GATES` is passed explicitly, only
from `compare_page_decision` and the `*_categorical` functions.

| gate | legacy (authoritative) | categorical (shadow) | features it names |
|---|---|---|---|
| HPD fast-path eligibility | `preflight_difficulty < 65` and `handwriting_probability < 0.2` | `classify_page` is `SCAN_TEXT` or `MIXED` | `PageTechnicalClass`; an unmeasured handwriting/rotation/skew classifies `UNKNOWN`, so it is **not** eligible (fail closed) |
| credit tier (+0.5) | `preflight_difficulty >= 50` | class in {`SCAN_COMPLEX`, `TABLE_HEAVY`, `FORMULA_HEAVY`, `CHART_HEAVY`, `PHOTO_DOCUMENT`, `ROTATED_OR_WARPED`, `HANDWRITTEN`, `NATIVE_COMPLEX`, `UNKNOWN`} | `PageTechnicalClass`; an unknown page is priced as complex, not easy |
| accept | `passed` and `score >= 0.82`, no output failure; reason tier at `score >= 0.90` | `passed`, `source_evidence_complete`, no output failure; **no score read**; tier `quality_gate_passed` only with corroboration (`agreement_numeric == 1.0`, `independent_signal_agreement`, or `authority_match`), else `..._with_warnings` | `QualitySignal` flags and agreement fields |

Known, intended differences (the harness reports each as a disagreement, none is a regression
claim): (a) a table/formula/chart-heavy scan with low difficulty goes to HPD in legacy, not in the
shadow; (b) a pass with incomplete source evidence is accepted by legacy, not by the shadow;
(c) the accept reason tier follows evidence, not score; (d) a page with unmeasured visual metrics
is priced as complex and not HPD-eligible.

Within the domain of valid `QualitySignal`s the legacy accept action and the shadow accept action
differ only through (b), because `QualitySignal` already requires `passed` to imply `score >= 0.82`.

## 4. Failure classes (operational vs semantic)

`categorical_shadow.classify_failure(signal, context=, current_route=)` returns one `FailureClass`
in the precedence `decide_escalation` applies; `failure_domain` maps it.

| domain | classes |
|---|---|
| source | `security_quarantine`, `source_integrity`, `unreadable_source`, `unsupported_content` |
| semantic | `critical_numeric_mismatch`, `critical_table_error`, `high_risk_numeric_agreement`, `empty_output`, `repetition`, `quality_gate_not_passed` |
| operational | `route_unavailable`, `provider_failure`, `engine_failure` |
| none | `none` |

If an operational and a semantic flag are both set the operational class wins (a reader that
crashed also produced no output). The shadow keeps the **legacy recovery action** for every class:
the measured recovery policy is not re-decided here. What changes is the label: an exhausted
operational failure is reported `primary_route_operational_failure` /
`operational_recovery_exhausted`, not `primary_route_quality_failed` / `quality_gate_failed`, and
every non-accept shadow decision carries `failure_domain:<d>` and `failure_class:<c>`.

## 5. Unknown is a value

`classify_page(metrics, unknown_metrics=...)`, `preflight_difficulty(..., unknown_metrics=...)`:

- a rule whose input metric is named in `unknown_metrics` is skipped, never read as its sentinel;
- if handwriting, rotation or skew is unmeasured, the visual classes (`PHOTO_DOCUMENT`, `MIXED`,
  `SCAN_TEXT`, `SCAN_COMPLEX`) are not asserted: the result is `PageTechnicalClass.UNKNOWN`;
  native and structure classes that rest on measured inputs keep their class;
- names outside `UNMEASURABLE_VISUAL_METRICS` raise `ValueError`;
- the default (`frozenset()`) is the pre-existing behaviour, kept for compatibility, in which the
  worker's 0.5 sentinel reads as `HANDWRITTEN`. **Every in-repo caller that holds sentinels now passes
  its list**: `workers/cpu-document` (`classify_page`, and it persists `unmeasured_visual_metrics` in
  the page routing evidence). `benchmark/evaluators/system_algorithms.py` passes fully measured
  fixtures. The persisted `router_metrics` values themselves are unchanged.

## 6. Package API (`akc_router`, stable for the shadow)

| name | role |
|---|---|
| `shadow_enabled(environ=None)` | true only when `TAVONEL_ROUTER_CORE_SHADOW == "1"` |
| `compare_page_decision(context=, page=, unknown_metrics=, signal=, current_route=, attempt_number=, max_attempts=, cost_candidates=, cost_evidence_ref=, maximum_critical_failure_probability=, enabled=)` | `ShadowComparison` or `None` when off; raises on invalid input |
| `shadow_evidence_payload(**same)` | JSON-safe dict for persistence; `None` when off; `{"status":"error","error":<type>}` on failure, with no page content; never raises |
| `select_first_route_categorical`, `decide_escalation_categorical`, `classify_failure`, `failure_domain` | pure functions |
| `shadow_verified_cost(candidates, maximum_critical_failure_probability=, evidence_ref=)` | `CostShadowDecision`: the first caller of `select_expected_verified_cost`; `authority="zero"`, `calibrated=False`, `evidence_ref` mandatory, empty ref raises |
| `RouteCostCandidate` | now rejects NaN, infinity, negatives and probabilities outside [0, 1] |
| `replay_records`, `replay_file`, `python -m akc_router.shadow_replay` | the diff harness (section 8) |
| `LEGACY_GATES`, `CATEGORICAL_GATES`, `RoutingGates` | the seam |

Real callers behind the flag: `workers/cpu-document` calls `shadow_evidence_payload` after the
authoritative escalation and adds `router_core_shadow` to the page routing evidence **only when the
flag is on**; with the flag off the persisted evidence has no new key besides
`unmeasured_visual_metrics`.

**Foundation boundary.** Foundation's shadow (`router-shadow-trace.ts`, table
`foundation_router_shadow_traces`) is TypeScript and cannot import a Python package. The interface
it can consume is the record schema `router-core-shadow/1` (`ShadowComparison`, camelCase on the wire,
snake_case in `shadow_evidence_payload`) produced by Core, or the replay input format below. No such
wiring exists yet and none is claimed. The record is internal: route features, scores, thresholds
and the cost matrix never go into a public DTO or client bundle (`CLAUDE.md`).

## 7. Flag semantics

`TAVONEL_ROUTER_CORE_SHADOW=1` turns the shadow on in a process; anything else, including unset,
`true` or `0`, is off. Off means no comparison is computed and no key is written. The shadow
computes after the authoritative decision, never feeds back into it, and a failure inside it is
recorded as an error status, not raised. Rollback is unsetting the variable.

## 8. Replay harness

Input: JSON lines of `{id, context, page, unknownMetrics?, signal?, currentRoute?, attemptNumber?,
maxAttempts?}` (`context` = `RouterContext`, `page` = `PageMetrics`, `signal` = `QualitySignal`).
Output (`router-core-shadow-replay/1`): records, replayed, **unreplayable** (id and exception type,
never skipped), decisions agree/disagree, annotation-only count, per-kind counts, failure-class and
technical-class counts, up to 20 samples, and the input file's sha256. Exit code 2 only if a record
is unreplayable or the file is unreadable; disagreement is information.

No per-page routing record exists in `docs/evidence/artifacts/` (those are aggregates: blind-quality
detection, counterfactual recovery, GPU cost, leaderboard context). The harness was therefore run on
a deterministic synthetic grid (3 contexts x 4 pages x 8 signals = 96 records, built in
`packages/router/tests/test_categorical_shadow.py`): 96 replayed, 0 unreplayable, 81 decisions agree,
15 differ (8 first-route, 8 escalation-action, 8 escalation-route), 73 differ only in annotation.
**These figures describe the fixture grid, not production pages, and are not a result about routing
quality.** The real input is the worker's persisted page routing evidence once the flag has run.

## 9. Scalars that remain (not removed by this contract)

- `QualitySignal.passed` comes from `akc_quality.evaluate_quality` status, which is derived from an
  overall score; `QualitySignal` also requires `passed` to imply `score >= 0.82` (ADR-005 gate).
  The shadow stops the *router* from reading the score; it does not replace the quality
  evaluation. Removing the invariant is a model change, a separate ladder step.
- `packages/parallel-runtime/.../routing.py` `AdaptiveRouter._objective` is a weighted scalar; not
  in the live bundle (ADR-012 §1b); untouched.
- `preflight_difficulty` is still computed and persisted as `difficulty_score` for estimates.
- The worker still persists the 0.5 sentinels in `router_metrics`; they are labelled, not removed.
- `HPD_FAST` is unreachable today (`hpd_enabled` defaults false).

## 10. To climb the next rung (shadow to benchmark)

A same-condition benchmark receipt on the product path (pinned model IDs, same pages for legacy and
shadow gates, three repeats, denominators stated), a named calibration corpus before any threshold
is marked calibrated, and at least 100 traced compiles with candidate path and outcome recorded
(ADR-012 "Acceptance record"). Until then the shadow's disagreements are a work list, not evidence
that either gate is better.
