# RTR-12 independent review — r1 (2026-12-08)

Scope: the six uncommitted files of `WO-RTR-12-PREP` in `core-rtr11` (`h2_pods.py`, `custody_run.py`,
`h2_score.py`, `policies.py`, `tests/test_pod_farm.py`, `tests/test_custody_run.py`), the decisions
D1–D14, and the freeze material (`PREREGISTRATION_DRAFT_A.md`, `PREFLIGHT_GO_NOGO.md`,
`PREFLIGHT_RECHECK_20261208.md`).

**Verdict: APPROVE-WITH-NOTES.** Three defects were blocking (each would have spent money and then
produced a wrong or unusable result); they are fixed in commit `df2532d` and covered by tests. The
notes below are what a second reader should still check, and what this review could not settle.

## Disclosure: who reviewed

This review was written by the same agent that applied the fixes, because no other reviewer was in
the loop at the time. It is therefore **self-review, not the independent review the custodian
protocol asks for**, and it must not be reported as such. What partly compensates:

* every claim below is a command or a test that a second reader can re-run;
* the two byte-image dependencies (reader v1, normaliser v2 + arm map) are **self-checking at
  import**: a bundle whose bytes differ refuses to load (`h2_score.py` raises ImportError before any
  page is read), so a silent substitution is not possible without editing the pin;
* the money path is the RTR-10 ledger, unchanged, with the same cap, anchor and overrun rules.

A post-hoc review of `df2532d` by an agent with no implementation context is still recommended
before the same code is used for a second holdout.

## Findings

### F1 (blocking) — the gold row shape was wrong

`custody_run._gold_rows` required `{"doc_id": ..., "fields": {...}}`. The corpus builder writes
`{"page_id": "<doc>#0", "truth": {"critical_fields": [...]}}` (`benchmark/local_public/sec_screen.py`
line 687; verified against the dev2 gold file's first row). A `-scan_poor` page carries its source
page's fields (`_derived_gold`, same file). The old reader would have refused **every row of the
real H2 gold after the one irreversible open** (exit code 3). Fixed: the builder's shape only,
refused by name before the open, derived pages resolved to their source row.

### F2 (blocking) — the scorer would have reported zero for every hybrid arm

The reference scorer compared a `{path: text}` sugar dict. The real WO-RTR-11 scorer is reader v1
(`critical_fields.score_critical_fields`: the canonical value of the first token of the field's kind
after its anchor, exact arithmetic), and the pipeline normalises the answer with `normalise_v2`
first. Measured on dev2 with the real outputs: C3 `mineru_vlm` R yield **0.000 raw vs 0.937**
through the pinned normaliser (its tables are HTML); C7 0.000 vs 0.924; C0 0.007 vs 0.817. The old
scorer would have declared the three paid pod arms worthless. Fixed: `h2_score.py` normalises with
the arm's pinned profile and reads with reader v1; it refuses to import unless both modules are the
pinned bytes (`READER_V1_SHA256`, `NORMALISER_PIN` = the pin every RTR-10 collection carries).

Failure-class note: a partly wrong page gets **no** failure class. The yield metric divides exact
fields by all gold fields; classifying "a value is wrong" as a page failure would zero the page and
turn a per-field metric into a per-page one. Only operational (no page) and semantic (empty /
unreadable) failures zero a page.

### F3 (blocking) — one policy, and no policy could see more than one arm

`policies.py` held a single "best single reader" placeholder, and `custody_run` called it once per
arm with `{arm: row}`, so the four multi-reader policies of the preregistration (S4 recipe, API
peer, per-class, expected-verified-cost) could not be computed at all. Fixed: the five policies are
replayed, and each page's replay gets every arm's row at once. Verification is peer agreement
(accept a field only when both readers produced the same canonical value; an absent peer means
hold), which is the conservative direction: a hold costs recall, never a false accept.

### N1 (note) — reservation arithmetic

`h2_pods.pod_reserve_usd` uses exact Decimal, half-to-even: 1.945775 / 2.020612 x3 / 1.272238 =
**9.279849**, which is the H2_PLAN value and the plan's own arithmetic. Verified independently.
A `settle` above the reservation books an `overrun` at the true amount and raises
(`SettlementExceeded`); the CLI reports it as a budget stop and leaves the pod row unwritten, which
is RTR-10's operator rule. Correct, but the operator must then close the entry by hand.

### N2 (note) — the pod price pin's provenance

`ALL_IN_HOURLY = 0.5987` comes from `h2_plan.DISK_HOURLY` (a constant), not from a billing line.
The band in the RTR-10 bill is 0.598619..0.598629, so the pin is 0.0001/h high — conservative, and
the worst case over all 15.5 pod-cap hours is $0.0264 against $2.1729 of headroom. Not blocking.

### N3 (note) — what the heap of "GO" items did not cover

The recheck's "the only problem is 5 shards with no pod registered" was true of `pod-preflight` and
false of the run: **no H2 runner existed** (only the ledger, the plan and a fake-transport dry run).
`h2_run.py` is new in r1 (commit after `df2532d`) and is the first code that actually drives 450
pages per arm; it is covered by 8 offline tests, and it books pod arms at **pod level only** (the
double-count that cost RTR-10 an extra ~$1.1 in booked spend).

### N4 (note) — freeze material

The preregistration draft's "dev2 field-level matrix missing" prerequisite is now satisfied
(`dev2_matrix.json`, `dev2_policies.json`, both reproduced by `fit_policies.py`). The two remaining
honest gaps carried into the frozen document: H4's A0 dev2 **scoring** (A0 raw exists; scoring A0
on H2 is a separate run) and H5 (NOT_RUN, no batch line in the budget).

## Tests run (2026-12-08, PC `DESKTOP-M0277B9`, python 3.13)

| Suite | Result |
|---|---|
| `research/model_arena_20260903` (all) | **349 passed** |
| `test_custody_run.py` | 20 passed |
| `test_pod_farm.py` | 13 passed |
| `test_h2_run.py` | 8 passed |
| seal check (`WO-RTR-10/11`, 1,567 files) | 0 changed, 0 missing, 0 extra |

Cross-checks: `h2_score.read_fields` vs `critical_fields.score_critical_fields` on six texts
(test 16); `pod_reserve_usd` sums to 9.279849 (test 3); dev2 yields reproduce the RTR-10 REPORT
(Mistral 0.938/0.881, C3 0.937/0.827, C7 0.924/0.811, C0 0.817/0.150).

## What this review did not settle

* A0's production definition (D14: one RapidOCR pair vs the 2-pass label) — the freeze records
  H4 as descriptive for that reason.
* Mistral / Gemini account credits (no API exposes them) and the disk line item.
* Whether the Foundation gate accepts 4 receipts for two strata (RTR-17).
