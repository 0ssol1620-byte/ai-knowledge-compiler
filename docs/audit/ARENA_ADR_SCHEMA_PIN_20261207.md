# ADR (DRAFT, PROPOSED): what `conditions.schema` pins in an Arena receipt

*WO-RTR-11b, 2026-12-07. Status: **DRAFT, not accepted**. Decision owner: the lead under the founder's 2026-11-09 delegation, after an independent review. This file changes no code, no receipt and no recorded pin. No performance number appears here.*

## 1. Context

The Arena receipt (`docs/contracts/arena-receipt.v1.schema.json`, sha256 `fe7911f5…1e002`, closed schema, byte-identical copy pinned by the Foundation gate) compares arms only inside one benchmark receipt. `same_condition_key` (`same_condition/receipt.py`) is the sha256 of one tuple per arm:

    [corpus.manifest_sha256, conditions.schema.sha256, conditions.normaliser.sha256,
     conditions.evaluator.sha256, conditions.render.spec_sha256 (or null)]

and the benchmark validator refuses unless every arm yields the SAME tuple ("arms do not share one condition tuple").

In RTR-10 each arm's canary pinned, as its `schema`, the identity of its **transport protocol**: `mistral_ocr_v1`, `gemini_generate_content_v1beta`, `openai_chat_completions`, `akc_external_runner_1.0`, `claude_code_cli_headless` (the value is the sha256 of that protocol string, not of a file). RTR-11 therefore found that a benchmark receipt over all paid arms is refused, in both strata, and that only the two arms that share a transport (C0 `mineru`, C3 `mineru_vlm`) form a valid benchmark receipt. The recorded pins were not rewritten to force a pass, and must not be.

Two separate facts hide behind that one refusal:

1. **`schema` is doing a job it was not meant for.** The plan (SC-1 plan 1.3) names the schema as the normalised parser-output contract that makes outputs comparable. The thing every arm's normalised output is validated against is `benchmark/schemas/parser-output.schema.json` (sha256 `e7acb8a0…0e51`, used by `run_screen` through `parser_output_validator`). The transport protocol is a property of how a candidate is reached, and is already partly pinned elsewhere in the receipt (`candidate.api_version` for hosted arms, `candidate.runtime.image_digest` for pods, `conditions.decoding`).
2. **Input bytes differ by arm, and the key sees it.** C0 and C3 read the native PDF (`input_mode: native_pdf`, no render spec); the other arms read a 144 dpi page PNG with a render spec hash. Even with one common schema the key would still refuse a mix of the two input modes, correctly: the arms do not see the same bytes. The SC-1 plan 1.3 assumed one input mode for every arm; RTR-10 did not run that way.

## 2. Options

| | Option | Effect on a benchmark receipt | Cost | Risk |
|---|---|---|---|---|
| A | Keep the transport as `schema` (status quo) | Arms compare only if they share a transport. Today: one valid receipt (C0 + C3 per stratum). Every cross-vendor comparison is "descriptive only". | none | The Arena cannot produce the one receipt the Foundation gate was built to consume (API-only vs hybrid). |
| B | Pin the normalised parser-output schema as `conditions.schema` for every arm **inside v1**; transport stays recorded in `candidate.api_version`, `runtime.image_digest`, `decoding` and the raw-output manifest | Page-image arms (Mistral, Gemini, C7, and a future API arm) can share one key per stratum; native-PDF arms (C0, C3) share another. | New receipts only; RTR-10's receipts keep their recorded transport pin and stay valid and descriptive. No schema change, no Foundation re-pin. | Transport identity is no longer a `conditions` field; a reader who wants it reads the candidate and the raw-output manifest. |
| C | Add a `conditions.transport` field and move the key to the normalised schema | As B, and the transport is explicit. | **New schema file `arena-receipt.v2.schema.json`**, new `schema_version`, Foundation gate re-pins and learns v2 (RTR-17 work), v1 stays valid forever. | A second version to maintain before any benchmark receipt exists. |
| D | Make every arm read the same input (page PNG for C0 and C3 too) so one key covers everything | One benchmark receipt per stratum over all paid arms. | Changes what C0 and C3 are: their pod protocol takes a PDF today; whether it accepts a page image is **UNVERIFIED** and would need a paid pod smoke. | The arm measured is no longer the arm S4 measured; the hybrid recipe is a different candidate. |

## 3. Recommendation (for the lead to accept, change or reject)

**Option B now, Option C only if a consumer needs the transport as a first-class field.**

- RTR-12 receipts pin `conditions.schema = {id: "parser-output.schema.json", sha256: <sha256 of that file at the frozen commit>}` for every arm. The transport protocol string stays in the runner config and its sha256 in the collection record, as RTR-10 already stores it.
- Keep each arm's input mode as it really is. Build **two benchmark receipts per stratum**: one over the page-image arms, one over the native-PDF arms. The H1 and H2 comparisons that cross the two are made on the stored matrix and are labelled "input bytes differ" in every table; they are never presented as a same-condition key.
- Do not rewrite RTR-10's recorded pins. The existing C0 + C3 benchmark receipts stay as the only valid benchmark receipts from RTR-10.
- Option D is not recommended before a pod smoke shows C0 and C3 accept page images, and even then it creates a new candidate that needs its own dev2 freeze.

## 4. Consequences

- The Foundation gate (RTR-17) keeps one pinned v1 schema. It will see more than one benchmark receipt per stratum and must not infer a cross-input comparison from two receipts' arms; it recomputes from counts and refuses cross-benchmark arms as already specified.
- `activation_eligible` stays a claim recomputed by the consumer. Nothing here makes any arm eligible; all licence axes remain `review_required` or evaluation-only.
- A reader of an RTR-12 receipt can no longer read the transport from `conditions.schema`. The mitigation is the runner-config sha256 in the collection record and `candidate.api_version` / `runtime.image_digest`.

## 5. Rollback

Receipts are immutable and a correction is a new receipt that supersedes by id. Reverting B means writing new receipts with the old transport pins; no code or schema change is involved. Moving to C later adds v2 beside v1.

## 6. Not verified here

- That `parser-output.schema.json` bytes are identical on every checkout (line endings): it is read from the git blob at the frozen commit; the lead states that commit.
- Whether C0 and C3 accept a page image (needed only for Option D).
- That the Foundation gate tolerates two benchmark receipts for one stratum (RTR-17 tests must say so).
- Nothing in this file is calibrated; it is a design choice, not a threshold.
