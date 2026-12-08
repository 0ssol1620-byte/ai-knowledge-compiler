# RTR-12 run receipt — six arms, 450 page-runs each, 2026-12-08

**Result: the arena ran. Every arm produced 450 page-runs and no page ended in an operational
failure. The scorecard itself is not in this document: scoring opens the sealed gold and belongs to
the custodian (`custody/h2/inbox/HANDOFF.md`), not to the agent that built the runner.**

## What ran, and where the bytes are

| arm | where | pages | window (UTC) | wall | per page | op. failures |
|---|---|---|---|---|---|---|
| `a0_incumbent` (RapidOCR 3.9.2, local CPU) | `work\rtr12_run\run` | 450 | 06:05:56→06:08:41 | 9.3 min | 1.24 s | 0 |
| `mistral_ocr_4` | `work\rtr12_run2\run` | 450 | 06:25:12→07:25:44 | 60.5 min | 8.1 s | 0 |
| `gemini_4_hydrogen` | `work\rtr12_run2\run` | 450 | 06:25:12→07:25:43 | 60.5 min | 8.1 s | 0 |
| `mineru` (C0, pod `a3ty0h6znuo4oh`) | `work\rtr12_run3\run` | 450 | 06:41:29→08:34:51 | 113.4 min | 15.1 s | 0 |
| `mineru_vlm` (C3 ×3, pods `oweyjhw79lusgj` / `fnzkp69rjm4ltw` / `xnwtf886diehzb`) | `work\rtr12_run3\run` | 450 | 06:41:29→08:14:01 | 92.5 min | 35 s/pod-page | 0 |
| `ovisocr3` (C7, pod `i39ofdfy2h98hj`) | `work\rtr12_run3\run` | 450 | 06:41:29→07:19:45 | 38.3 min | 5.1 s | 0 |

The three run directories are one arena, split by the two pod failures recorded in
`ARENA_RTR12_INCIDENT_PODS_20261208.md`. The hosted arms were not repeated after the split, and the
pod arms were not repeated either; each arm has exactly one set of 450 rows.

Custody copies: `custody\h2\inbox\arms\<arm>\` (450 outputs + `manifest.json` each),
`custody\h2\inbox\request.json` (pins, sha256 `bcadf7e7…e532`),
`custody\h2\inbox\BUNDLE.json` (seven files, `e377f5df…268f`, unchanged from the freeze).

## Cost

| item | USD | source |
|---|---|---|
| pods, the real run (5 pods) | 3.230446 | `list-pod-billing`, GPU + disk, settled into `work\rtr12_run3\ledger.jsonl` |
| pods, the 401 batch (5 pods, 16 min each, no page served) | 0.793066 | same, settled into `work\rtr12_run2\ledger.jsonl` |
| pods, the GraphQL batch (5 pods, terminated after 18 min) | 0.269200 | balance delta at the time, settled in `work\rtr12_run\ledger.jsonl` |
| hosted: `mistral_ocr_4` | 1.800000 | run2 ledger, 450 × $0.004 |
| hosted: `gemini_4_hydrogen` | 4.529274 | run2 ledger, per-page tokens |
| **total committed** | **10.621986** | three ledgers, no open reservation |
| plan | 13.713129 | frozen preregistration |
| cap | 20.00 | frozen preregistration |

RunPod account balance went 44.7290032913 → 38.8427174884 (−5.886286); the difference over the
pods' 4.292712 is non-pod billing (volumes/storage) that this run did not create.

## What the run says about the plan's prices

The per-page times matched the plan's stay-awake model (C0 15.1 s vs 16 s planned, C3 35 s vs 39 s,
C7 5.1 s vs 6 s). The hosted arms cost exactly the plan's $0.004 for Mistral; Gemini came in at
$4.53 against $4.788 planned. Nothing needed the 1.5× alarm threshold.

## Deviations (carry these into any report of the numbers)

1. **The freeze was corrected once.** v1 (`5a18f91`) carried `frozen_at 06:41:00Z`, a time in the
   future when it was written; v2 (`60f41c1`, `05:59:13Z`) supersedes it, and A0 was re-run after
   it. Every arm manifest is dated after `05:59:13Z`.
2. **The review is self-review** — the reviewer wrote the fixes it reviewed.
3. **The seal will be late** relative to the first outputs; see the handoff.
4. **Two pod batches were paid for and produced nothing** (GraphQL has no entrypoint field; then an
   out-of-sync bearer token). Both are in the incident note.
5. **The runner has no operational-failure-rate stop.** The 401 shard walked all 450 pages and
   recorded failures instead of stopping; no data harm (that shard is excluded by arm
   `created_at`/directory), but the stop rule RTR-10 had is missing and should be added before
   RTR-13.
