# W36-08 S1 shadow ops runbook: entering jev-omni shadow mode (2026-12-13)

This is the operator sequence for S1: the jev-omni page gate observes
public-record pages and records what it *would* have done, while the
deterministic champion keeps deciding every route. It builds on the wiring
in `docs/audit/ARENA_W36_08_SERVICE_WIRING_20261213.md` (flags, admission,
cap ledger, shadow log, HTTP client — all landed, all default-closed).

**Status: preparation only.** Nothing in this runbook has been executed
against production. Setting the production environment and inserting the
flag row are deliberate operator steps that remain **not done** until an
operator performs them in the order below. Merging the code that ships this
runbook changes no production behaviour: with no env and no flag row, the
gate is OFF.

## What S1 is and is not

- **Shadow only.** `w36_page_gate_shadow` evaluates the gate and appends one
  `GateShadowLog` entry per admitted page; the effective route is always the
  champion. Nothing a customer can see changes.
- **Public-record only.** Admission (`admit_gate`) accepts a page only when
  its tenant is on the operator allowlist
  `AKC_W36_PUBLIC_RECORD_TENANT_IDS`. Customer documents are refused and
  stay on the champion; no tenant- or user-writable field can widen the
  allowlist.
- **Canary absent.** `w36_page_gate_canary` is S2. In S1 there must be no
  enabled canary row. Creating one is out of scope for this runbook.
- **Spend is capped before it happens.** Each call reserves its worst case
  from the cap ledger before egress and settles at measured cost. The S1
  cap is $0.25 (`250000` micro-USD) for the whole envelope, not per call.
- **No identifiers leave.** The client sends the fixed calibrated
  instruction/criteria and the single rendered page PNG (metadata chunks
  refused pre-egress). No filename, tenant, document, page, or account
  identifier is accepted by the client, and the key is never logged.

## Step 0 — prerequisites

- The service build includes the gate wiring and HTTP client (compiler
  #202/#203 or later) and this preflight checker.
- A durable directory for the two journals, writable by the service, on a
  volume that survives restarts/deploys, and written by **exactly one**
  service process (see "Single-writer journals" below).
- The public-record tenant UUID(s), confirmed to hold only public-record
  corpus material.
- The OpenGateway API key in the secret store (never in a repo, ticket, or
  shell history).
- Database write access for the flag row in step 3.

## Step 1 — set the environment

Set these on the service (secret-store / platform env, not a committed
file). Placeholders in `<...>` are operator-supplied; everything else is
exact.

```dotenv
# OpenGateway credential: inject from the secret store. The key alone
# enables nothing; flags, allowlist, ledger, and log are separate gates.
AKC_OPENGATEWAY_API_KEY=<from-secret-store>
AKC_OPENGATEWAY_BASE_URL=https://apis.opengateway.ai

# RTR-13 calibrated pin. The prompt hash must match GATE_PROMPT_SHA256 in
# akc_router.page_gate exactly; the render spec is the calibrated render.
# Model revision stays empty: the provider API exposes none, and a revision
# must never be fabricated.
AKC_W36_GATE_MODEL_REVISION=
AKC_W36_GATE_PROMPT_SHA256=d58aa7b56d79be9a4e3833771d7ed1db89341f7b3ef15e07d73a2693f5d23417
AKC_W36_GATE_RENDER_SPEC=page_png_144dpi_v1

# Public-record corpus tenants only, comma-separated UUIDs. This allowlist
# is the only way a tenant becomes PUBLIC_RECORD; customer tenants must
# never be listed.
AKC_W36_PUBLIC_RECORD_TENANT_IDS=<public-record-tenant-uuid>

# false is acceptable for S1 public-record observation: a page under
# regional restriction is refused (ADMISSION_REGION_UNKNOWN) and stays on
# the champion. Set true only with provider region evidence.
AKC_W36_GATE_REGION_KNOWN=false

# Two separate hash-chained journals on a durable, single-writer volume.
# Parent directories must already exist.
AKC_W36_GATE_CAP_LEDGER_PATH=<durable-single-writer-dir>/w36-cap-ledger.jsonl
AKC_W36_GATE_SHADOW_LOG_PATH=<durable-single-writer-dir>/w36-shadow-log.jsonl

# $0.25 hard cap for the envelope (micro-USD), reserved before each call.
AKC_W36_GATE_CAP_USD_MICRO=250000
AKC_W36_GATE_ENVELOPE_ID=w36-page-gate
AKC_W36_GATE_TIMEOUT_SECONDS=30
```

Notes:

- If either journal path is unset, a gate call is refused before egress
  (`W36_CAP_LEDGER_UNCONFIGURED` / `W36_SHADOW_LOG_UNCONFIGURED`). Unset
  paths are a safe state, not a partial one.
- Do not raise the cap for S1. Observation volume is bounded by the
  public-record corpus, and $0.25 is the approved S1 envelope. The
  preflight checker warns above `250000` and blocks outside
  `1..10000000`.

## Step 2 — run the preflight checker

Run it in the same environment the service will see (same env injection),
before touching the database:

```bash
python -m akc_api.page_gate_ops
```

From a repo checkout (the workspace packages are on `PYTHONPATH`, as in
the pytest configuration; in the service image they are installed and the
plain command above is the one to use):

```bash
PYTHONPATH=services/api/src:packages/router/src:packages/cir-python/src \
  uv run --locked --extra dev python -m akc_api.page_gate_ops
```

The checker is read-only: it creates nothing, makes no network call, and
never prints the key or a tenant id (presence and counts only). Exit codes:

- `0` — environment ready. This says nothing about the database; shadow is
  still off until step 3.
- `2` — blockers listed by name. Fix the environment and re-run; do not
  proceed to the flag row with blockers outstanding.

Warnings (cap above the S1 default, a set model revision) and
informational lines (region unknown, empty revision) do not block, but
read them: each names a deliberate operator choice.

## Step 3 — insert the shadow flag row (tenant-scoped)

One row per allowlisted tenant. Tenant-scoped, **not global**: a global
(`tenant_id IS NULL`) row would put every tenant in the shadow cohort, and
while admission still refuses customer pages, the flag's authority should
name exactly the public-record tenants it was approved for. A tenant row
also outranks any global row, so the scoped row is the one that decides —
and the one rollback disables. Rollout `100` means the whole tenant is in
the shadow cohort (the cohort is the tenant's own public-record pages;
admission and the cap still bound every call). `0` would mean nobody.

Idempotent insert (safe to re-run; it converges the row to the S1 state):

```sql
INSERT INTO feature_flags (id, tenant_id, key, enabled, rollout_percent, conditions, updated_at)
VALUES (
    gen_random_uuid(),
    '<public-record-tenant-uuid>'::uuid,
    'w36_page_gate_shadow',
    true,
    100,
    '{}'::json,
    now()
)
ON CONFLICT (tenant_id, key) DO UPDATE
SET enabled = true,
    rollout_percent = 100,
    conditions = '{}'::json,
    updated_at = now();
```

Verify before and after (expect exactly one row per allowlisted tenant,
and no enabled canary row anywhere):

```sql
SELECT tenant_id, key, enabled, rollout_percent, conditions, updated_at
FROM feature_flags
WHERE key IN ('w36_page_gate_shadow', 'w36_page_gate_canary')
ORDER BY key, tenant_id;
```

The mode is resolved once per compile job, so the row takes effect on the
next job, never mid-job. No deploy or restart is needed for the flag; the
environment from step 1 must already be live on the service.

## Step 4 — verify shadow observations are landing

Compile a public-record document in an allowlisted tenant, then check:

1. The shadow log gained entries: one JSON line per evaluated page, hash
   chained (`prev`/`sha`), with `split` = `prod_shadow`, a `gate_state`,
   `would_route` vs `champion_route`, `divergence`, `reason_codes`, and
   `cost_usd_micro`. Entries carry hashed page/doc keys only — no image, no
   model text, no tenant or filename.
2. The cap ledger shows a `reserve` then a `settle` per paid call, and
   committed spend stays within the $0.25 envelope.
3. Customer-visible behaviour is unchanged: routes are the champion's, and
   gate reason codes never appear in customer DTOs/events.

If the shadow log stays empty, read the reason codes before changing
anything: `W36_GATE_CLIENT_UNCONFIGURED` (key/base), `W36_CAP_LEDGER_*` /
`W36_SHADOW_LOG_*` (paths, lock, unreadable journal), `ADMISSION_*`
(allowlist, region, private mode, image), `GATE_*` (pin/contract). Each
refusal leaves the page on the champion by design; silence with a named
reason is the system working, not a reason to widen a gate.

## Step 5 — accumulate to review eligibility

S1's exit criterion is evidence volume, not elapsed time: **>= 100 shadow
observations** make the record `eligible_for_review` (below that it is
`insufficient`; zero is `awaiting_outcomes`). Count scored observations in
the shadow log (entries whose `gate_state` is `SCORED` are the gate's
actual judgements; refusals and contract errors are operational signal,
not calibration evidence).

`eligible_for_review` grants nothing by itself: the shadow record carries
`authority="zero"` and `promotion_eligible=false`, and any promotion
(canary, S2) is a separate reviewed act with its own prerequisites
(Mistral reader readiness, a database-backed or arena-journal cap ledger
for multiple writers, region evidence). Do not create a canary row as
part of S1 close-out.

## Rollback — one flag, no deploy

Disable the shadow row; the next job resolves to OFF:

```sql
UPDATE feature_flags
SET enabled = false, updated_at = now()
WHERE tenant_id = '<public-record-tenant-uuid>'::uuid
  AND key = 'w36_page_gate_shadow';
```

Setting `rollout_percent = 0` has the same effect (0 = nobody). Rollback
does not require removing the environment: with the flag off, no admission
check, call, or telemetry write happens, and the key alone enables
nothing. Leave the journals in place; they are the S1 evidence. If the
environment must also be cleared, unset the journal paths or the prompt
hash — either closes the gate — rather than deleting journal files.

## Safety notes

- **Public-record only, by construction.** The allowlist is operator-set
  env; customer documents are refused at admission. Re-confirm a tenant's
  corpus class before adding it, and remove it from the allowlist (plus
  disable its flag row) if its corpus ever stops being public-record.
- **$0.25 is a hard cap, not a budget alert.** Reservations are booked
  before egress; a call that may have been billed (timeout/5xx) is booked
  at its reserved upper bound. When the envelope is exhausted the gate
  refuses (`W36_CAP_EXHAUSTED`) and pages stay on the champion.
- **Single-writer journals.** The cap ledger is single-writer by design;
  the runtime holds an exclusive lock file next to it for the whole
  reserve -> call -> settle sequence. A second writer is refused by name
  (`W36_CAP_LEDGER_LOCKED`) and its page stays on the champion. Run S1 with
  one gate-writing process; do not point two replicas at the same journal
  paths and expect sharing — the second replica simply never observes.
- **Stale lock.** A crashed writer can leave the lock file behind; the
  gate then stays off (champion) until an operator confirms no writer is
  running and removes the stale lock. Never delete the lock while a writer
  might be alive, and never delete or truncate the journals themselves —
  both are hash-chained and a partial last line refuses further appends.
- **Region meaning.** `AKC_W36_GATE_REGION_KNOWN=false` does not mean
  "region ignored": it means the provider region is unproven, so any page
  whose data policy carries a regional restriction is refused egress.
  Public-record pages without such a restriction may be observed in S1.
  Flip it only with actual provider region evidence, recorded where the
  next operator can find it.
- **Pin discipline.** Prompt hash, render spec, model id
  (`sionic-ai/jev-omni`), and thresholds are the RTR-13 calibration. If
  any of them changes, S1 evidence stops being comparable and the gate
  must be recalibrated, not re-pinned by editing env.
- **Secrets.** The key lives in the secret store and the service env only.
  The preflight checker, shadow log, and cap ledger never contain it.

## Explicitly not done by this preparation

- Production environment variables: **not set** (step 1 is an operator act).
- `feature_flags` shadow row: **not inserted** (step 3 SQL is a template
  with a placeholder tenant; it has not been run against any database).
- No paid gate call has been made from production; S1 observation count
  is zero until steps 1-4 are performed.
- Canary (S2), Mistral reader activation, and any cap increase remain
  separate decisions.
