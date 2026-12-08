# RTR-12 incident — the five paid pods never served a page (2026-12-08)

**Status: the paid arena did not run. Five pods were rented for 27 minutes and produced no page.
They were terminated; USD 0.2692 was spent. The ledger is closed (committed 0.2692, no open
reservation, no live pod).**

## What was done

| step | result |
|---|---|
| `podFindAndDeployOnDemand` via `api.runpod.io/graphql`, bodies from `receipts/d10-screen-v1/S4/v6-d10-screen-v1-s4-c{0,3,7}-p1.create.json` | 5 pods created: `yjjkign3gm9b62` (C7), `089tdv4p8pzbat` (C0), `gtdahl38f9r972` / `ovtjz9pid0sd3p` / `4x27stygfqfwlg` (C3 p0/p1/p2) |
| `h2_pods pod-add` for each shard | rows written, USD 9.279849 reserved (the plan's total), endpoints recomputed |
| readiness poll `/health` on each proxy host | 404 for all five, from creation to termination |
| `myself { pods { runtime { uptimeInSeconds } } }` | `null` for ~25 min, then `0`, `-1`, `-7`, `0`, `0` — the containers start and die, repeatedly |
| `podTerminate` ×5 | all gone; `clientBalance` 44.7290032913 → 44.459757958 |

## Why

The S4 bodies do not just name an image; they set the container's **entrypoint** to
`["/bin/bash", "-c"]` and pass the start script as the command. `vllm/vllm-openai` and the two
`arena-mineru-*` images have their own entrypoints, so the script never runs.

The API reachable from the PC cannot set an entrypoint:

* `PodFindAndDeployOnDemandInput` has no `dockerEntrypoint` / `dockerStartCmd` — a validation error
  names them as undefined on the type.
* `SaveTemplateInput` has no such fields either (its required fields are `name`, `containerDiskInGb`,
  `dockerArgs`, `env`, `volumeInGb`).
* `rest.runpod.io` (the v1 API, which does take `dockerEntrypoint` and `dockerStartCmd`) does not
  resolve — not on the PC, not through 1.1.1.1 or 8.8.8.8, and not from the assistant's network.
* GraphQL introspection is disabled, so the input type could only be learned from validation errors.

RTR-10 created its pods through the RunPod MCP `create-pod`, which speaks that v1 API. That path is
not reachable from this machine today.

## What is needed to start the arena

Pods created by a tool that can set the entrypoint **and** the command: the RunPod MCP in the
user's Claude Code on the PC (the RTR-10 path), or any client of the v1/REST API. The bodies are
the S4 files unchanged; only the `name` changes (`rtr12-mineru-p0`, `rtr12-mineru-vlm-p0..2`,
`rtr12-ovisocr3-p0`). A40 SECURE x1, 60 GB disk, port 8080 (C0/C3) or 8000 (C7), the same env and
registry id.

A console attempt should be tried on ONE pod first: the console's single "Container Start Command"
field may or may not exec through a shell, and the cost of finding out is a pod-minute, not five.

## What is already in place for the re-run

* the frozen preregistration (`60f41c1`, frozen_at 05:59:13Z, file sha256 `d6d5a2c9…47c2`);
* the runner (`h2_run.py`) and its 8 offline tests, the ledger, the farm table, the envelope;
* A0's 450 raw reads (free, local) repeated after the freeze;
* the dev2 field-level matrix and the frozen policy parameters.

Nothing else needs paying for: with the pods up, `h2_run preflight` must print `problems: []` and the
run takes about 2.5 to 3 hours inside the USD 20 cap.
