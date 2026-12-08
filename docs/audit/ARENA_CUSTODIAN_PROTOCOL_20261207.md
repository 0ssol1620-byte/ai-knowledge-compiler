# Arena H2 custodian protocol (DRAFT for the lead and an independent reviewer; review r1 fixes applied)

*WO-RTR-11b, 2026-12-07. Protocol and code (`same_condition/custodian.py`, dry run in `h2_dry_run.py`). Nothing here opens, reads, counts or summarises the real H2 gold; the sealed file is `corpus-rtr9/build/eg04/gold.sealed.jsonl`, sha256 `34cb15b4…7cae` (RTR-9 build receipt). Nothing is calibrated.*

## 1. Roles

| Role | Who | May | May not |
|---|---|---|---|
| Custodian | a SEPARATE custodian agent with no implementation context (founder direction, ledger 2026-12-07: the H2 gold is the publisher's ground truth for the public benchmark documents); or a person | hold the sealed file, seal the log, open the gold ONCE, run the scorer, hand back aggregate numbers | write or change any runner, policy, prompt or normaliser |
| Requester | the lead | request the open with every precondition | be the custodian (`SELF_CUSTODY`) |
| Implementer | any lane that wrote the runner or the scorer | read the dev2 gold (a different file) | read, copy, hash-by-reading, count or describe H2 gold; open the sealed file in a test |
| Independent reviewer | a separate agent | review the freeze and the preconditions | be the implementer |

## 2. Where things live

The sealed H2 gold stays where RTR-9 wrote it, or is moved by the custodian (never copied into a lane directory, a receipt directory, a scratch directory or git). The access log (`h2_access.jsonl`) lives with the custodian, outside git, hash-chained, one line per touch. The dev2 gold is a different file and is not governed by this protocol.

## 3. Sequence

1. **Seal** (custodian, once). `seal(log, gold_sha256, manifest_sha256, custodian, now)`: records the digest of the sealed file (taken from the RTR-9 build receipt, not by reading it) and the H2 manifest digest (`48202887…5a3b`, 225 documents). A second seal is refused.
2. **Freeze** (lead + independent reviewer). The preregistration (hashed as git blob bytes; `.gitattributes` marks it `-text`, so a Windows checkout hashes the same), policy set, prompts, normaliser, runner code, the scorer bundle (the scorer and the frozen reader it imports; `custodian.scorer_digest` = sha256 over sorted `<file sha256>  <file name>` lines) and A0 are hashed and dated BEFORE any H2 output exists. The prerequisites in the preregistration (A0 on dev2, degraded H2 copies, field-level dev2 matrix, raw price pages, reviewed runner) are met first.
3. **Run** (RTR-12). Every arm reads every H2 page unconditionally; raw outputs are write-once; each arm's raw-output manifest digest and creation time are recorded. Nothing in the run reads gold.
4. **Request** (lead). `request_open(log, preconditions, requester, now)` refuses, with a named code and a log line, unless: the log is sealed; H2 was never opened; the requester is not the custodian; the preregistration digest, independent review receipt digest, policy digest, runner code digest, scorer code digest and A0 manifest digest are present and well formed; the manifest digest equals the sealed one; at least two arm raw-output manifests are present, well formed and each created strictly AFTER `prereg_frozen_at`. On success it logs a one-time grant.
5. **Open** (custodian, once). `open_gold(log, grant, path, scorer_paths=..., now=...)` first hashes the scorer bundle and refuses (`SCORER_HASH_MISMATCH`, logged, nothing opened) unless it equals the `scorer_code_sha256` the grant recorded; then appends the `open` line BEFORE reading (write-ahead; the append takes an exclusive lock file, re-reads the whole log under it and is fsync'd), then reads. A second `AccessLog` instance that loaded the log before this open is STALE: its append refuses (`LOG_STALE`) before any read, so two processes cannot both open. A lock file left by a crash is never broken by code (`LOG_LOCKED`): the custodian removes it by hand and records why. A file whose digest differs from the sealed one is refused (`GOLD_SHA_MISMATCH`) and the open stays on record: the attempt counts, H2 is not opened a second time to retry.
6. **Score** (custodian). The scorer runs inside the custodian's process. Output leaving custody: per-arm per-stratum counts, per-page count rows, the scorer-output hash. No gold text, no field value, no document-level gold, ever. Credential and gold-string scans run on every directory that leaves custody.
7. **Close.** The custodian records the scorer-output hash and the access-log hash in the benchmark receipt. A policy changed after this point is a new policy version and a new holdout; the log refuses a second open.

## 4. Refusal codes (tests prove each, including the failure path)

`NOT_SEALED`, `ALREADY_SEALED`, `BAD_SEAL`, `ALREADY_OPENED`, `SELF_CUSTODY`, `PRECONDITION_MISSING:<name>`, `PRECONDITION_BAD:<name>`, `FREEZE_NOT_BEFORE_RUN`, `GRANT_UNKNOWN`, `SCORER_HASH_MISMATCH`, `GOLD_SHA_MISMATCH`, `LOG_CHAIN_BROKEN`, `LOG_STALE`, `LOG_LOCKED`, `DRYRUN_TOUCHES_H2`. A refusal is a touch and is logged.

## 5. Dry run (fake transport)

`py -3.13 -m same_condition.h2_dry_run --measured <measured_inputs.json> --out <dry_run.json>` drives the real ledger, the real planner and the real custodian code with synthetic documents and a transport that only returns the planned price. It proves: the SC-1 P3 cost table is reproduced from the price snapshot through the ledger; the measured-cost plan balances with and without arm H3 and leaves no open reservation; teardown is triggered by the shard collection files; the custody sequence runs end to end on a synthetic gold file, and a second open is refused. `dry_run=True` refuses the real H2 path and digest by name, and the test suite patches `socket` to prove no connection is opened.

## 6. What this does not do

It does not stop a person with file access from reading the sealed file outside the code path; the protection is the custodian's separation from the implementer plus the log. The log is tamper-evident, not tamper-proof: truncating its tail leaves a valid chain, so the lead records the log's last `sha` after every custody step (section 7) and compares it before the next one; a copy kept off the custodian's machine is the lead's call. It does not decide who the custodian is.

## 7. How the custodian run works (so RTR-12 needs no founder step except the secret-bearing launcher line)

**Layout** (all outside git, outside every lane and receipt directory): `D:/CodexProjects/v34-lanes/custody/h2/` with `inbox/` (written by the lead and the RTR-12 runner, read-only for the custodian: `request.json`, `arms/<arm>/` read-only copies of each arm's raw outputs and their manifests, `scorer/` the pinned scorer bundle), `vault/` (custodian only: `h2_access.jsonl`, and the sealed gold if moved) and `outbox/` (aggregates only). The sealed gold stays at `corpus-rtr9/build/eg04/gold.sealed.jsonl` unless the custodian moves it into `vault/`.

**What the runner receives.** Only `manifest.h2.json` (digest `48202887…5a3b`: document ids and source-page hashes, no gold; the lead checks that before the freeze) and the degraded-copy ids. It writes raw outputs write-once and per-arm raw-output manifests (digest and creation time), and nothing else; it never gets a gold path, a gold field, a gold count or the scorer output. Gold is joined to outputs by document id only inside custody.

**Who does what, in order.**
1. *Custodian agent, seal.* The lead starts a fresh Agent (not a fork; model sonnet; no repo context) with the brief in 7.1 and a custodian id `custodian-agent-<run id>`. The agent runs `seal(log, gold_sha256=H2_GOLD_SEALED_SHA256, manifest_sha256=H2_MANIFEST_SHA256, custodian=<id>, now)` on `vault/h2_access.jsonl`; the file is not read.
2. *Lead, after freeze and after the arms ran.* Writes `inbox/request.json` (every precondition, including `scorer_code_sha256 = scorer_digest(inbox/scorer/*)`) and runs `request_open(log, pre, requester="lead", now)` in its own process. On success the grant id goes to `inbox/grant.txt`; any refusal stops the line. The lead records the log's last `sha`.
3. *Custodian agent, open and score.* Runs ONE command from the scorer bundle (`python inbox/scorer/custody_run.py --grant <id> --log vault/h2_access.jsonl --gold <path> --arms inbox/arms --out outbox`; written and pinned by RTR-12 before the freeze). That script calls `open_gold(..., scorer_paths=<the bundle>)`, scores inside its own process and writes only aggregates (per-arm per-stratum counts, per-page count rows, the scorer-output hash) to `outbox/`. The agent never reads, copies, prints or counts the gold file with any other tool.
4. *Custodian agent, hand back.* Runs the credential and gold-string scan on `outbox/`, returns the aggregates, the scorer-output hash and the log's last `sha`. The lead compares that `sha` with the one it recorded, copies `outbox/` into the benchmark receipt and records the access-log hash.
5. *Lead, after the run.* Lists the custodian's tool calls from its transcript. Any tool call that names the gold path other than the one command in step 3 is a protocol breach: H2 is declared burnt and a new holdout is needed.

**What a failed or interrupted run does.** A crash after step 3 started leaves the `open` line: H2 is not opened again; the same grant cannot score twice. Re-running the scorer on bytes the custodian already holds is allowed only inside the same custodian session and only with the pinned scorer.

**Limit, stated.** The separation is an instruction plus a log, not an access control: an agent with file tools could read the file. The protection is that the brief names no other command, the transcript is audited (step 5), and a breach burns H2 on the record.

### 7.1 Custodian brief (the whole prompt; the lead adds only the run id and the paths)

> You are the custodian of a sealed file. You have no other task and no repository context. Do not read, open, cat, copy, hash, count or describe the sealed gold file with any tool; only the single command below may touch it. Do not read or edit any code. Steps: (1) run the seal command; (2) wait for `inbox/grant.txt`; (3) run exactly the custody_run command; (4) scan `outbox/` for credentials and for any string from the gold (the scorer prints its own canary list); (5) return `outbox/` aggregates, the scorer-output hash and the access-log last sha. Stop on any error and return the error text only. If a lock file exists, do not delete it: report it.
