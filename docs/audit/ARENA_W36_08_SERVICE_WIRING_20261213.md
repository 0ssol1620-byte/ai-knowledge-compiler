# W36-08 service wiring: shadow / canary / rollback (2026-12-13)

This records the service-side wiring for the jev-omni page gate and the
Mistral OCR 4 reader decided in
`docs/audit/ARENA_W36_08_ROUTER_DECISION_20261208.md`. The policy module
(`packages/router/src/akc_router/page_gate.py`) was implemented and inert:
nothing in `services/` called it. This change wires it into the compile path
behind flags, with every default closed. It does **not** move any production
traffic by itself. The gate pin and thresholds were calibrated and frozen
by RTR-13 on 2026-12-13 (below) and the HTTP client has landed (below);
operator settings plus the shadow flag row are the remaining S1 steps, so
the gate still decides nothing in production until an operator enters S1.

## Where it is wired

- `services/api/src/akc_api/page_gate_runtime.py` (new) is the only service
  module that may ask the gate anything. It resolves the mode, checks
  admission through the router's own `admit_gate`, bounds spend through the
  cap ledger, records shadow telemetry, and returns the effective route.
- `services/api/src/akc_api/services.py` calls it at the first-route decision
  point of the compile loop (`_run_compile_job_impl`), next to
  `select_first_route`. The mode is resolved once per job; a page with a
  persisted attempt is never re-gated. The legacy local adapter
  (`analyze_document`, external API disallowed, native-only ready routes) is
  deliberately not wired.
- Gate reason codes (`W36_*`, `ADMISSION_*`, `GATE_*`) are filtered out of
  customer DTOs and events by `_public_route_reasons`, like cross-check
  readiness already was. Shadow must not change anything a customer can see.

## Modes, flags, canary, rollback

| mode | flag row | effect |
|---|---|---|
| OFF (default) | both absent | champion decides; no admission check, no call, no telemetry write |
| SHADOW (S1) | `w36_page_gate_shadow` | gate evaluated, one `GateShadowLog` entry per page, effective route is always the champion |
| CANARY (S2) | `w36_page_gate_canary` | gate decision applied, only inside the flag cohort and only after every guard below |

Both flags use the existing feature-flag table and deterministic cohort
function, so each flag's rollout percent is its canary/shadow cohort
(0 = nobody, the first rung). A tenant-scoped row overrides the global row.

**Rollback is one flag**: disable the canary row (or set its percent to 0)
and the next job resolves to shadow/off with no deploy. Disabling the shadow
row as well returns to OFF. A flip never applies mid-job.

A canary page moves only when all of these hold: admission passed, a gate
client is configured, the page image loaded and matched its digest, the cap
ledger and shadow log are configured, the reservation fit inside the cap,
the response was pinned and in contract, telemetry was recorded, and — for a
Mistral page — the reader is ready. Every other outcome returns the
deterministic champion with the reason named (`W36_GATE_CLIENT_UNCONFIGURED`,
`W36_CAP_EXHAUSTED`, `W36_MISTRAL_NOT_READY`, `GATE_FINGERPRINT_UNPINNED`,
…). In particular a canary page whose gate wants Mistral while Mistral is
not ready stays on the champion instead of falling to `UNRESOLVED`.

## Admission: customer documents and private egress stay refused

Admission is not re-decided in the service layer; `admit_gate` refuses, with
every reason stated, for private processing / `ProcessingMode.PRIVATE`,
external API not allowed, a tenant that is not a public-record corpus, a
high-risk page, suspected prompt injection, an unknown provider region, and
a missing or oversized image. The compile path additionally constrains the
runtime per page when persisted detection finds a secret (external transfer
off, Mistral route removed), and a sensitive-secret page routed to Mistral
is still quarantined after the gate.

The only way a tenant becomes `PUBLIC_RECORD` is the operator-set
`AKC_W36_PUBLIC_RECORD_TENANT_IDS` allowlist (comma-separated UUIDs, empty
by default). No tenant- or user-writable field can widen it; in particular
`projects.output_profile` is user-writable and is **not** consulted. Until
the disclosure lane lands and a tenant is deliberately allowlisted, customer
documents are refused admission and read by the champion.

## Operator settings (all defaults closed)

| setting | default | meaning |
|---|---|---|
| `AKC_W36_GATE_MODEL_REVISION` | empty | pinned jev-omni revision; empty = unpinned = decides nothing |
| `AKC_W36_GATE_PROMPT_SHA256` | empty | pinned instruction hash (64 hex) |
| `AKC_W36_GATE_RENDER_SPEC` | `page_png_144dpi_v1` | page render identity in the fingerprint |
| `AKC_W36_PUBLIC_RECORD_TENANT_IDS` | empty | public-record tenant allowlist |
| `AKC_W36_GATE_REGION_KNOWN` | `false` | provider region confirmed for restricted tenants |
| `AKC_W36_GATE_CAP_LEDGER_PATH` | unset | cap journal path; unset = no call |
| `AKC_W36_GATE_SHADOW_LOG_PATH` | unset | shadow JSONL path; unset = no call |
| `AKC_W36_GATE_CAP_USD_MICRO` | `250000` | hard cap per envelope ($0.25, the pinned artifact value) |
| `AKC_W36_GATE_ENVELOPE_ID` | `w36-page-gate` | ledger envelope identity |
| `AKC_W36_GATE_TIMEOUT_SECONDS` | `30` | gate call timeout; a timeout books the reservation |
| `AKC_OPENGATEWAY_API_KEY` | empty | jev-omni client credential; empty = no client constructed |
| `AKC_OPENGATEWAY_BASE_URL` | `https://apis.opengateway.ai` | decisions endpoint base; non-https = no client |

## Cap ledger and the multi-writer problem

`GateCapLedger` is single-writer by design (no lock, no tail anchor). The
wiring therefore holds an exclusive lock file (`<ledger>.lock`, created with
`O_EXCL`, carrying pid and a token) for the whole reserve → call → settle
sequence. A second writer — another process or another page — is refused as
`W36_CAP_LEDGER_LOCKED` and its page stays on the champion, so concurrent
writers fail closed instead of racing the hash chain. A lock left by a
crashed writer keeps the gate off (champion) until an operator removes it;
that is the safe direction, and it is a named operational state, not a
silent one.

This does **not** make the journal multi-writer. Before S2 runs with several
gate writers, the ledger must move to the arena journal
(`research/model_arena_20260903/same_condition/ledger.py`) or a
database-backed ledger with the same reserve/settle rules. The same applies
to the shadow log, which is appended under the same lock only when a call is
made; admission-refused and unconfigured entries are appended without it and
a lost or reordered telemetry line must be treated as a review finding, not
as spend evidence.

Spend rules are the artifact's: reserve 413 µ$ (worst case) before sending,
settle at measured input tokens × the pinned prompt price, book the full
reservation when a sent call times out, errors, or is cancelled, and refuse
the call when the reservation would pass the cap. A settlement above the
reservation is recorded as an overrun and the page stays on the champion —
the price snapshot is wrong, which is a rollback trigger.

## Mistral adapter readiness

There is no Mistral HTTP adapter in `services/api`, and this change does not
invent one. A page routed to `mistral_fallback` executes through the
existing visual-page path: `_enqueue_visual_page` resolves the pinned
registry binding and enqueues a GPU provider invocation with the binding's
endpoint, model revision, runtime image digest, and adapter version. So
"Mistral ready" in the wiring means all of: the `mistral_ocr_4` arm is still
admitted by the W36 registry, a validated `ModelRegistry` binding exists
(endpoint, 40–64 hex revision, `sha256:` image digest, adapter version,
benchmark report — `validate_registry_binding`), the route is ready for the
tenant (registry canary cohort included), the `external_mistral_fallback`
flag is on, external API use is allowed for the page, and the page is not
private. `mistral_readiness()` names every missing piece.

What is still missing for a real Mistral read, outside this wiring: a
registry row for the Mistral OCR 4 endpoint with its revision/digest/adapter
version and benchmark report, a worker endpoint that actually implements
that model id and returns the canonical visual artifact, and the
OpenGateway/Mistral terms + disclosure review. Until the binding exists,
`W36_MISTRAL_BINDING_MISSING` keeps canary pages on the champion.

## jev-omni client readiness

The HTTP client landed 2026-12-13 as `akc_api.jev_gate_client.JevGateClient`,
the transplant of the RTR-13 runner's exact call shape:
`POST {base}/v1/decisions` with the pinned model id, a fixed state
sentence, the calibrated `page_category` instruction/criteria (hash
recomputed in tests against `GATE_PROMPT_SHA256`), the single rendered
page PNG, and `extra.debug=["routing"]`. No filename, tenant, document,
page, or account identifier is accepted by the client API, metadata-bearing
PNG chunks are refused before sending, and the only headers set are
`Authorization` (the key, never logged), `Content-Type`, and
`Accept: application/json`; captured-transport
tests lock the payload allowlist. `default_gate_client()` constructs it only
when `AKC_OPENGATEWAY_API_KEY` is configured and the base URL is https;
otherwise it returns `None` and an admitted page records
`W36_GATE_CLIENT_UNCONFIGURED` on the champion. An unpinned fingerprint is
refused before egress (no spend), a timeout/transport/HTTP failure raises so
the reservation books its upper bound, and a 200 response is passed unjudged
to `judge_gate_response`, which names any contract breach while the measured
tokens settle the real cost. Configuring the key alone enables nothing:
flags, allowlist, cap ledger, and shadow log remain separate closed defaults.

## Rollout ladder status

- **S0 replay**: not done here. Entry still needs the frozen policy review
  and the pinned fingerprint.
- **S1 shadow**: the wiring and client are ready; entry needs the operator
  settings (key, prompt hash, cap ledger and shadow log paths, public-record
  tenant allowlist) plus the shadow flag row, then >=100 public-record
  observations. Routes do not change in shadow.
- **S2 canary**: entry needs S0/S1 evidence per the decision doc, Mistral
  readiness above, the multi-writer ledger replacement if more than one
  gate writer will run, and the disclosure/terms lane closed for any tenant
  beyond public-record corpora.
- **Rollback**: one flag, above. Triggers are the decision doc's: false-accept
  margin breached, cost per trusted page worse, OFF/ERROR rate over limit,
  one privacy violation, cap exhausted, gate version changed.

## Tests

`services/api/tests/test_page_gate_runtime.py` pins the fail-closed
properties: OFF calls nothing, shadow records divergence without moving the
route, canary applies only when Mistral is ready, customer and private pages
are never sent out, an unpinned gate decides nothing, unconfigured
client/cap/telemetry means no call, a timeout books the reservation, a
second ledger writer is refused, and settings default closed.
`services/api/tests/test_jev_gate_client.py` pins the captured payload
allowlist, the prompt-hash recomputation, pre-egress refusals sending
nothing, timeout/HTTP failures raising without leaking the key, and
`default_gate_client` staying `None` without a key or with a plaintext
base URL. No paid call is made by either suite.


## Calibration pin (RTR-13, 2026-12-13)

- Served model `sionic-ai/jev-omni` matched on 570/570 calls (dev2 120 +
  H2 450); spend about USD 0.0036 of the USD 12 cap; SEC public corpus only.
- Pin = model id + prompt sha256
  `d58aa7b56d79be9a4e3833771d7ed1db89341f7b3ef15e07d73a2693f5d23417` +
  vocabulary sha256 + render `page_png_144dpi_v1`, enforced by
  `GateFingerprint.pinned`. The API exposes no model revision, so none is
  fabricated; `model_revision` is recorded only when actually returned.
- Frozen thresholds: top1 >= 0.60, margin >= 0.20, `V_CLEAN` p >= 0.75,
  image token floor 300 (measured 448-462 tokens/page), calibration config
  sha256 `37504d426f0eee91a999a57d6a32b1d80d9626c9dcdd2e140d50f95990c7d231`,
  enforced by `PageGatePolicy`.
