# Arena H2 custodian protocol (DRAFT for the lead and an independent reviewer)

*WO-RTR-11b, 2026-12-07. Protocol and code (`same_condition/custodian.py`, dry run in `h2_dry_run.py`). Nothing here opens, reads, counts or summarises the real H2 gold; the sealed file is `corpus-rtr9/build/eg04/gold.sealed.jsonl`, sha256 `34cb15b4…7cae` (RTR-9 build receipt). Nothing is calibrated.*

## 1. Roles

| Role | Who | May | May not |
|---|---|---|---|
| Custodian | a person, or a separate agent with no implementation context | hold the sealed file, seal the log, open the gold ONCE, run the scorer, hand back aggregate numbers | write or change any runner, policy, prompt or normaliser |
| Requester | the lead | request the open with every precondition | be the custodian (`SELF_CUSTODY`) |
| Implementer | any lane that wrote the runner or the scorer | read the dev2 gold (a different file) | read, copy, hash-by-reading, count or describe H2 gold; open the sealed file in a test |
| Independent reviewer | a separate agent | review the freeze and the preconditions | be the implementer |

## 2. Where things live

The sealed H2 gold stays where RTR-9 wrote it, or is moved by the custodian (never copied into a lane directory, a receipt directory, a scratch directory or git). The access log (`h2_access.jsonl`) lives with the custodian, outside git, hash-chained, one line per touch. The dev2 gold is a different file and is not governed by this protocol.

## 3. Sequence

1. **Seal** (custodian, once). `seal(log, gold_sha256, manifest_sha256, custodian, now)`: records the digest of the sealed file (taken from the RTR-9 build receipt, not by reading it) and the H2 manifest digest (`48202887…5a3b`, 225 documents). A second seal is refused.
2. **Freeze** (lead + independent reviewer). The preregistration, policy set, prompts, normaliser, runner code and A0 are hashed and dated BEFORE any H2 output exists. The prerequisites in the preregistration (A0 on dev2, degraded H2 copies, field-level dev2 matrix, raw price pages, reviewed runner) are met first.
3. **Run** (RTR-12). Every arm reads every H2 page unconditionally; raw outputs are write-once; each arm's raw-output manifest digest and creation time are recorded. Nothing in the run reads gold.
4. **Request** (lead). `request_open(log, preconditions, requester, now)` refuses, with a named code and a log line, unless: the log is sealed; H2 was never opened; the requester is not the custodian; the preregistration digest, independent review receipt digest, policy digest, runner code digest and A0 manifest digest are present and well formed; the manifest digest equals the sealed one; at least two arm raw-output manifests are present, well formed and each created strictly AFTER `prereg_frozen_at`. On success it logs a one-time grant.
5. **Open** (custodian, once). `open_gold(log, grant, path, now)` appends the `open` line BEFORE reading (write-ahead), then reads. A file whose digest differs from the sealed one is refused (`GOLD_SHA_MISMATCH`) and the open stays on record: the attempt counts, H2 is not opened a second time to retry.
6. **Score** (custodian). The scorer runs inside the custodian's process. Output leaving custody: per-arm per-stratum counts, per-page count rows, the scorer-output hash. No gold text, no field value, no document-level gold, ever. Credential and gold-string scans run on every directory that leaves custody.
7. **Close.** The custodian records the scorer-output hash and the access-log hash in the benchmark receipt. A policy changed after this point is a new policy version and a new holdout; the log refuses a second open.

## 4. Refusal codes (tests prove each, including the failure path)

`NOT_SEALED`, `ALREADY_SEALED`, `BAD_SEAL`, `ALREADY_OPENED`, `SELF_CUSTODY`, `PRECONDITION_MISSING:<name>`, `PRECONDITION_BAD:<name>`, `FREEZE_NOT_BEFORE_RUN`, `GRANT_UNKNOWN`, `GOLD_SHA_MISMATCH`, `LOG_CHAIN_BROKEN`, `DRYRUN_TOUCHES_H2`. A refusal is a touch and is logged.

## 5. Dry run (fake transport)

`py -3.13 -m same_condition.h2_dry_run --measured <measured_inputs.json> --out <dry_run.json>` drives the real ledger, the real planner and the real custodian code with synthetic documents and a transport that only returns the planned price. It proves: the SC-1 P3 cost table is reproduced from the price snapshot through the ledger; the measured-cost plan balances with and without arm H3 and leaves no open reservation; teardown is triggered by the shard collection files; the custody sequence runs end to end on a synthetic gold file, and a second open is refused. `dry_run=True` refuses the real H2 path and digest by name, and the test suite patches `socket` to prove no connection is opened.

## 6. What this does not do

It does not stop a person with file access from reading the sealed file outside the code path; the protection is the custodian's separation from the implementer plus the log. The log is tamper-evident, not tamper-proof (a copy kept off the custodian's machine is the lead's call). It does not decide who the custodian is.
