# PR #72 decision memo: merge as-is, rebase and split, or close

- Work order: WO-ROUTER-CORE-1 (2026-11-30). Decision owner: the lead under the founder's
  delegation (`CLAUDE.md`); this memo recommends and carries evidence, it does not close or merge.
- PR #72 `agent/router-phase6-20260918`, head `0b163d8616f573e92727b63ea1be74052b1c1ecf`, base `main`, state OPEN since 2026-09-18, `mergeable:
  CONFLICTING`, 233 files, +172,357 / -145, no review decision. Its recorded checks at creation
  (`python-core (3.12)`, `registry`) FAILED within seconds of starting (2026-09-18, 7 s), which matches the Actions billing block of that
  period (lifted about 2026-10-02) rather than a test result; run steps were not opened here, so
  they are treated as not evidence about the code either way.
- Compared against `origin/main` 0b3e73d (the base of this branch), read-only with
  `git merge-tree` and `git diff --stat`.

## Recommendation: close PR #72 as a code vehicle; carry its evidence (done); re-propose any code as small PRs on the ladder

**Not merge as-is. Not a mechanical rebase.** Reasons, each checked:

1. **It is not mergeable mechanically.** `git merge-tree origin/main 0b163d86` conflicts in
   `docs/adr/README.md`, `packages/router/src/akc_router/__init__.py`,
   `packages/router/src/akc_router/engine.py`, `tests/unit/test_source_adapters.py`. The two router
   files are the ones the scalar-gate seam (this branch) also rewrites, so a rebase is a design
   merge, not a textual one.
2. **Migration collision.** The PR adds `migrations/versions/0041_arena_persistence.py` with
   `down_revision = 0040_source_cursor_tenancy`. `origin/main` already has
   `0041_revoke_source_cursor_scheduler_grant.py`. A rebase needs a new revision number and a
   re-verification of single head (`tests/unit/test_migration_graph.py`), and it
   creates the `ProductionRouteOutcome` table.
3. **It carries authority code ahead of its ladder.** `RoutingAuthorityRouter` (deterministic /
   shadow / canary), `CalibratedPolicyArtifact`, Ed25519 canary receipts and a planner with
   `ROUTER_V2_SHADOW` hook are active-router machinery. The v5 order is Arena (Phases 4-5), then a
   shadow router (Phase 6) whose exit is not met (ADR-012 section 2); its own report says
   "R1 SHADOW (software complete) / R2 CALIBRATED SHADOW (inputs built, gates open)" and that
   `CalibratedPolicyArtifact` "cannot be created" without a corpus the campaign lacks. Merging it would
   put an unexercised authority path in `main` with no benchmark behind it.
4. **Its shadow hook repeats the sentinel defect.** `engine._emit_router_v2_shadow` calls
   `classify_page(page)` without `unknown_metrics`, the exact WO-D07-5 defect (a 0.5 handwriting
   sentinel read as `HANDWRITTEN`). It also has no production sink: "no production host installs a
   sink because the live product (Core v2 on Vercel) has no model choice to shadow" (report row 8).
   This branch's shadow (`TAVONEL_ROUTER_CORE_SHADOW`, `categorical_shadow.py`) covers the gates
   that matter now and is wired to the worker.
5. **Its main result is negative, and the evidence is what is worth keeping.** ROD-v1 (1,557
   OmniDocBench pages, family-level split 920/320/317): "Even with a perfect page classifier, choosing
   a model per page class does not beat the best single model on this corpus." Production-bound set:
   BOOTSTRAP_MCTO vs best single +0.0011 quality, 95% CI -0.0069 to +0.0093, at 1.43x GPU cost; all
   nine paths: -0.0022, CI -0.0093 to +0.0023 against always-`ovisocr2`; oracle headroom 0.013.
   Page-class features there are ground truth, so these are upper bounds. The router's measured value
   on this evidence is failure classification, recovery and cost, not per-page model selection
   (the report's own reading, and what the categorical shadow is built around).
6. **Size.** 172k added lines in 233 files, 154 of them under `research/`
   (`router_mixed_source_holdout_20260910` 49, `router_region_recovery_20260910` 40,
   `router_replay_20260908` 18, `model_arena_v1` 16, ...). Reviewing that as one PR cannot meet the
   independent-reviewer rule in `CLAUDE.md`.

## What was done instead (this branch, `codex/core-router-20261130`)

| item | action | evidence |
|---|---|---|
| ROD-v1 + Phase 6 report | carried byte-identical in commit 3c95ded (additive paths, no conflicts) | REPORT.md sha256 `6aec20acdc35f96843711a12bb57a7f39178044e70ae3ae300e14f9571559d02`, RESULTS.json `260371082fdbcb8b922253c62659d9be1586c2e7431f889e46ab3acf13e301ff`, report `bf22208d5c5db6bd095c6af65bc6391cd8f1330d46c37768a601a7ab2912491e`; equal to the values ADR-012 cites for PR head 0b163d86 |
| scalar gates, unknown-page class, cost caller | re-built small on `main` (see the compatibility contract) | `packages/router/tests/test_categorical_shadow.py` |
| everything else in the PR | **not carried** | below |

## Not carried, with the condition for each to come back

| part | comes back as | needs first |
|---|---|---|
| planner, portfolio, DAG scheduler, RiskVector preflight, ten lanes (`packages/router`, `packages/parallel-runtime`, `services/scheduler`) | one PR per layer, shadow only | a consumer in the page path and a benchmark target; the risk-vector `UNKNOWN`-never-zero idea overlaps this branch's unknown handling and should be reconciled there, not duplicated |
| `RoutingAuthorityRouter`, `CalibratedPolicyArtifact`, canary receipts, `ProductionRouteOutcome` + migration | a new ADR (authority) plus a fresh migration number | ADR-012 conditions 1-3 and 7 (traced compiles, same-condition Arena receipt, calibration corpus, a page-router activation gate) |
| research result directories other than ROD-v1 (`router_replay`, `router_oracle`, `router_native_arm`, `router_selector_dev`, `router_mixed_source_holdout`, `router_region_recovery`, `model_arena_v1`) | evidence-only PRs, one per receipt, hashes verified | the founder's evidence rules: no claim without a receipt, large result files reviewed for size and licence; the mixed-source holdout is **unopened** and must stay so |
| second ADR-007 (`ADR-007-router-execution-authority.md`) | renumbered at the time its decision is taken | ADR-012 section 6 notes this base already has two ADR-007 files; not resolved here |

## If the lead chooses differently

- **Merge as-is**: refuse. Four conflicts, a migration number collision, authority code before its
  gates, and an unreviewable size.
- **Rebase and split**: viable but not mechanical; budget a design merge for `engine.py` and
  `__init__.py` and a new migration revision, and do it as the layer-by-layer PRs in the table, not
  as one branch. This memo does not do it because the conflicts are not mechanical.
- **Close**: recommended. Leave the branch `agent/router-phase6-20260918` and head 0b163d86 in place
  (history is evidence); closing the PR deletes nothing. Closing is a lead action and is not done
  here.
