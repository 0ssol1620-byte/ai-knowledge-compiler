# WO-E-ARN-2 contract: what the Foundation router consumes from an Arena receipt

*WO-ARENA-1, 2026-11-30. A contract, not an activation. Nothing here enables routing; the incumbent stays authoritative
until the ladder (contract -> shadow -> benchmark -> canary -> rollout -> deprecate) is climbed.*

## 1. The one file

`docs/contracts/arena-receipt.v1.schema.json` (JSON Schema 2020-12), sha256
`fe7911f591ccb35a31656c1da4e1a0d912e244794f00ee0d7de97f5f3aa1e002`. Core and Foundation hold **byte-identical copies**;
Foundation pins that sha256 in a test and refuses to start the gate if its copy differs. The file is marked `-text`
in `.gitattributes` so line-ending conversion cannot change the digest. Reference validator and tests (Core):
`research/model_arena_20260903/same_condition/receipt.py` and `tests/test_same_condition.py`.

## 2. Versioning

- `schema_version` is the literal `arena-receipt.v1`. The schema is **closed** (`additionalProperties: false`
  everywhere): a consumer that sees an unknown field or a different `schema_version` rejects the receipt.
- Any change, including an added optional field, is a **new file** (`arena-receipt.v2.schema.json`) and a new
  `schema_version`. A consumer lists the versions it pins; a v1-only gate never reads a v2 receipt. Receipts are
  immutable: a correction is a new receipt that supersedes by id in the benchmark receipt, never an edit.
- The digest is `sha256` of the canonical JSON of the receipt without `receipt_digest`: keys sorted, separators
  `,` and `:`, UTF-8, no ASCII escaping. Producers must write integers as integers and no number in exponent form
  (Python and JavaScript print `1.0` / `5e-07` differently); the reference validator rejects such floats.

## 3. Two kinds, one benchmark id

- **`arm_receipt`**: one candidate, one phase, one run under pinned conditions. `run_status` is `EXECUTED`,
  `REPLAY_OF_FROZEN` (an old frozen output re-described; lists every pin the original run did not capture in
  `legacy_unpinned`) or `DRY_RUN` (zero cost).
- **`benchmark_receipt`**: names >= 2 arm receipts by id and digest, the `preregistration` (id, sha256, `frozen_at`),
  a `same_condition_key`
  (sha256 over the shared corpus manifest, schema, normaliser, evaluator and render-spec hashes - every arm must
  agree; a vendor-published score never enters it), the preregistered hypotheses with outcomes, and
  `decision {activation_eligible, reasons, adr_required}`.

## 4. Fields the router reads

| Gate input | Receipt path | Used for |
|---|---|---|
| Benchmark id the activation gate cites | `benchmark_receipt.receipt_id` + `receipt_digest` | The gate stores both; it fetches the receipts by id and re-hashes. A receipt id without its digest is not a reference. |
| Same-condition proof | `same_condition_key`, `arms[].receipt_id/receipt_digest` | Refuses to compare arms from different benchmarks. |
| Identity of the chosen route | `candidate.registry_id`, `model_id`, `revision`, `runtime.image_digest`, `provider_kind` | The route in a decision must equal an arm of the cited benchmark; a route with no arm has no evidence. |
| Licence state | `candidate.licences.{code,weights,dataset,hosted}.verdict` + `register_entry_id` | `cleared_evaluation_only` never authorises production; a route whose deciding axis is not cleared for production stays unrouted (separately recorded by the registry, not by this receipt). |
| Measured stratum | `corpus.strata`, `corpus.split`, `corpus.holdout_state`, `corpus.manifest_sha256`, `n_pages`, `n_fields` | The route applies only to page classes inside `strata`. Every other class: "no same-condition evidence, the incumbent stays". No extrapolation to a class, language or corpus not measured. |
| Trusted output | `results.trusted.{fields_total, accepted_total, accepted_exact, false_accept, held, pages_trusted}` | Rates are recomputed by the consumer from the counts with their denominators; stored rates do not exist on purpose. `held` is never accepted. Strata are never pooled. |
| Failure classes | `results.failures.operational`, `.semantic` | Kept apart. An operational failure is not evidence against a model; a semantic failure (including provider refusal) is. |
| Cost | `results.cost.{usd_billed, usd_derived, usd_per_trusted_page, basis}`, `conditions.price_snapshot` | Maps to `akc_router.expected_verified_cost.RouteCostCandidate`: `inference_cost` = billed (or derived lower bound) per page; `critical_failure_probability` = upper Wilson bound of `false_accept / accepted_total`; recovery fields from `held`. `basis` says which kind the number is; the router never mixes bases. |
| Latency | `results.latency` | Reported, never an input to accept/hold. |

Not consumed, by design: any scalar blind quality score (none exists in the schema), prompts, raw outputs, per-page
rows. A router DTO may carry a receipt id; **no receipt field, route feature, threshold, cost matrix or arm result
appears in a public DTO or client bundle** (CLAUDE.md runtime invariants).

## 5. Gate rules for the Foundation consumer (ROUTER-FND activation gate)

The gate takes `arenaBenchmarkReceiptId` and `arenaBenchmarkReceiptDigest` beside its existing shadow/canary receipts
and passes the Arena part only if **all** hold. It recomputes eligibility itself and treats
`decision.activation_eligible` as a claim to check, never as an input:

1. The benchmark and every arm receipt validate against the pinned schema; each digest recomputes; each arm's digest
   equals the benchmark's reference; the arms share the benchmark's `same_condition_key`.
2. Every arm: `run_status == EXECUTED` (REPLAY_OF_FROZEN and DRY_RUN never qualify); `legacy_unpinned` empty;
   `corpus.split == holdout`; `holdout_state != spent`; price basis not `unpriced_subscription`.
3. The route under decision is an arm of the benchmark; its page class is inside `corpus.strata`; its
   `false_accept` upper bound is within the critical-failure bound the gate is configured with (a constant owned by
   the gate, not a calibrated threshold, and recorded with the decision).
4. `preregistration.frozen_at` precedes every arm receipt's `created_at` (policies, prompts, normaliser and margins
   were frozen before the run), and the routed policy's version equals the preregistered one. A policy revised
   after seeing the holdout needs a new holdout, hence a new benchmark receipt.
5. Any failure leaves the incumbent authoritative and records which rule failed. No partial pass.

The reference implementation of rules 1 and 2 is `validate_benchmark` and `activation_blockers` in `receipt.py`;
the Foundation TypeScript port must pass the same fixtures (copy `tests/test_same_condition.py` fixtures as JSON).

## 6. Producer rules (Core Arena)

- A receipt is written only after the raw-output manifest and the cost ledger exist; `EXECUTED` requires both hashes.
- Spend only through the runner (`same_condition/runner.py`): dry-run by default; `--execute` additionally needs the
  env var `ARENA_BUDGET_ENVELOPE_ID` equal to the plan's and the founder-written envelope's id, an unexpired envelope
  covering the phase, a fully pinned plan and a registered provider adapter (none ships yet), and reserves each
  page's worst case in the hash-chained ledger before the call.
- Receipts are private; publication is a founder decision under the evidence rules (no claims-pack entry without a receipt).
