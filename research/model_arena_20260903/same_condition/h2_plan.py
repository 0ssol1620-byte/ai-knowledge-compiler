"""RTR-12 (H2) plan: pod split, lifetime caps, reserves, cost table, teardown trigger. Offline.

    py -3.13 -m same_condition.h2_plan --measured measured_inputs.json [--out plan.json]

No spend, no network, no pod, no secret. The only measured input is a JSON assembled from RTR-10 /
RTR-11 receipts (``measured_inputs.json``); every number here is arithmetic on it. Nothing is
calibrated: caps, allowances and the contingency are PROPOSALS for the lead.

What the RTR-10 canary taught, now rules:
  * a pod's lifetime cap comes from the measured p95 page time, not from the 2 h default (C3 used
    1.99 h of 2 h for 120 page-runs; 450 page-runs do not fit one pod);
  * the reservation is GPU + disk per hour (RTR-10 reserved GPU only and booked 3 overruns);
  * a pod is deleted when ITS shard's collection file (or the run summary, or a stop marker) exists,
    never on a notification, and always at created + cap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

GPU_HOURLY = 0.59
DISK_HOURLY = 0.0087  # RTR-10 billed: 0.598619..0.598629 per hour all in, minus 0.59, rounded up
ALL_IN_HOURLY = round(GPU_HOURLY + DISK_HOURLY, 4)
# cold start allowance (the canary's own pod-age limit); the observed 0.68 h included the wait
# for the launcher, so it is an upper bound on cold start, not a measurement of it
READY_ALLOW_H = 0.75
SLACK_H = 0.25
TEARDOWN_H = 0.10  # expected delay between the last page and delete-pod when a watcher polls
CAP_MAX_H = 4.0  # plan: "run 4 h per S4 rule"; 6 h absolute is never planned
MAX_PODS_PER_ARM = 6
CONTINGENCY = 0.30  # as the SC-1 plan (cost_plan.contingency); a proposal
# Proposed ledger caps; expected x (1 + CONTINGENCY) must fit under them. The lead decides.
CAP_USD = {False: 20.0, True: 30.0}
# Arm H3 is priced at the HIGHER of the token estimate and the SC-1 plan price (0.024), and is
# limited to this many page-runs so that, at the plan price, expected + 30 percent fits USD 30.
# All 450 at 0.024 would breach it (31.87): that needs the lead's explicit cost decision, and the
# H3 subset (which 360 page-runs) must be named in the preregistration before it is frozen.
H3_MAX_PAGE_RUNS = 360
POD_ARMS = ("mineru", "mineru_vlm", "ovisocr3")
HOSTED_ARMS = ("mistral_ocr_4", "gemini_4_hydrogen")
SHARD_SALT = "arena-h2-v1"
SUMMARY_FILE = "RUN_SUMMARY.json"
STOP_MARKERS = ("STOP", "STOPPED_BY_SIGNAL")


class PlanError(ValueError):
    """Named refusal; the first word is the code."""


def pod_cap_h(pages: int, p95_s: float) -> float:
    """Lifetime cap of one pod reading ``pages`` page-runs: start + pages at p95 + slack."""
    if pages < 1 or p95_s <= 0:
        raise PlanError("BAD_INPUT pages and p95 must be positive")
    return READY_ALLOW_H + pages * p95_s / 3600 + SLACK_H


def pod_split(pages: int, p95_s: float) -> tuple[int, float]:
    """Smallest pod count whose largest pod keeps its cap within CAP_MAX_H, and that cap."""
    for k in range(1, MAX_PODS_PER_ARM + 1):
        cap = pod_cap_h(math.ceil(pages / k), p95_s)
        if cap <= CAP_MAX_H:
            return k, cap
    raise PlanError(
        f"POD_SPLIT_IMPOSSIBLE {pages} page-runs at p95 {p95_s}s"
        f" need more than {MAX_PODS_PER_ARM} pods"
    )


def reserve_usd(cap_h: float) -> float:
    """What the ledger reserves for one pod when it is registered: the whole cap, GPU and disk."""
    return round(cap_h * ALL_IN_HOURLY, 6)


def expected_pod_h(pages: int, mean_s: float) -> float:
    return READY_ALLOW_H + pages * mean_s / 3600 + TEARDOWN_H


def shard(doc_ids: list[str], k: int, salt: str = SHARD_SALT) -> list[list[str]]:
    """Stable, stratum-balanced split: R and H are dealt round-robin separately, so a lost pod never
    takes a whole stratum with it. Same ids and k give the same shards on any machine."""
    if k < 1 or len(set(doc_ids)) != len(doc_ids):
        raise PlanError("BAD_INPUT shard needs k >= 1 and unique document ids")
    out: list[list[str]] = [[] for _ in range(k)]
    for stratum in (False, True):
        ids = sorted(
            (d for d in doc_ids if d.endswith("-scan_poor.pdf") is stratum),
            key=lambda d: hashlib.sha256((salt + d).encode()).hexdigest(),
        )
        for i, d in enumerate(ids):
            out[i % k].append(d)
    return [sorted(s) for s in out]


def pod_plan(measured: dict[str, Any], page_runs: int) -> dict[str, Any]:
    arms: dict[str, Any] = {}
    for arm in POD_ARMS:
        t = measured["pod_timing_s_per_page_run"][arm]
        k, cap = pod_split(page_runs, t["p95"])
        sizes = [page_runs // k + (1 if i < page_runs % k else 0) for i in range(k)]
        per_pod: list[dict[str, Any]] = [
            {
                "shard": f"{arm}-p{i}",
                "page_runs": n,
                "lifetime_cap_h": round(pod_cap_h(n, t["p95"]), 4),
                "reserve_usd": reserve_usd(pod_cap_h(n, t["p95"])),
                "expected_h": round(expected_pod_h(n, t["mean"]), 4),
                "expected_usd": round(expected_pod_h(n, t["mean"]) * ALL_IN_HOURLY, 6),
            }
            for i, n in enumerate(sizes)
        ]
        arms[arm] = {
            "pods": k,
            "largest_pod_cap_h": round(cap, 4),
            "per_pod": per_pod,
            "reserve_usd": round(sum(p["reserve_usd"] for p in per_pod), 6),
            "expected_usd": round(sum(p["expected_usd"] for p in per_pod), 6),
            "basis": f"p95 {t['p95']}s, mean {t['mean']}s per page-run (RTR-10 window / 120)",
        }
    return arms


def cost_table(measured: dict[str, Any], *, with_h3: bool) -> dict[str, Any]:
    n = int(measured["page_runs_h2"])
    h = measured["hosted_usd_per_page_run"]
    pods = pod_plan(measured, n)
    lines = [
        {
            "arm": "mistral_ocr_4",
            "usd": round(h["mistral_ocr_4"] * n, 6),
            "basis": f"{h['mistral_ocr_4']} x {n} (list price, measured usage)",
        },
        {
            "arm": "gemini_4_hydrogen",
            "usd": round(h["gemini_4_hydrogen_sync"] * n, 6),
            "basis": f"{h['gemini_4_hydrogen_sync']} x {n} (sync, measured tokens)",
        },
        *(
            {
                "arm": a,
                "usd": pods[a]["expected_usd"],
                "basis": f"{pods[a]['pods']} pod(s), billed all-in {ALL_IN_HOURLY}/h",
            }
            for a in POD_ARMS
        ),
        {
            "arm": "claude_cli_subscription",
            "usd": 0.0,
            "basis": "unpriced subscription: descriptive only, never in a cost per trusted page",
        },
        {"arm": "a0_incumbent_cpu", "usd": 0.0, "basis": "local CPU; production COGS not measured"},
    ]
    h3 = measured["h3_anthropic_api"]
    h3_price = max(h3["usd_per_page_run_high"], h3["plan_usd_per_page_run"])
    n3 = min(n, H3_MAX_PAGE_RUNS)
    if with_h3:
        lines.append(
            {
                "arm": "h3_claude_sonnet_5_5_api",
                "usd": round(h3_price * n3, 6),
                "page_runs": n3,
                "usd_per_page_run": h3_price,
                "usd_low_estimate": round(h3["usd_per_page_run_low"] * n3, 6),
                "basis": f"{n3} of {n} page-runs at the higher of the token estimate "
                f"({h3['usd_per_page_run_high']}) and the plan price "
                f"({h3['plan_usd_per_page_run']}); UNVERIFIED; BLOCKED until a key and row exist",
            }
        )
    expected = round(sum(x["usd"] for x in lines), 6)
    reserve = round(sum(pods[a]["reserve_usd"] for a in POD_ARMS), 6)
    plus = round(expected * (1 + CONTINGENCY), 2)
    out: dict[str, Any] = {
        "with_h3": with_h3,
        "page_runs": n,
        "lines": lines,
        "expected_usd": expected,
        "expected_plus_contingency_usd": plus,
        "proposed_cap_usd": CAP_USD[with_h3],
        "fits_cap_with_contingency": plus <= CAP_USD[with_h3],
        "pod_reservations_usd": reserve,
        "pods": pods,
    }
    if with_h3:
        full = round(expected - lines[-1]["usd"] + h3_price * n, 6)
        full_plus = round(full * (1 + CONTINGENCY), 2)
        out["h3_all_page_runs_at_plan_price"] = {
            "page_runs": n,
            "expected_usd": full,
            "expected_plus_contingency_usd": full_plus,
            "breaches_cap": full_plus > CAP_USD[True],
            "needs": "the lead's explicit cost decision (raise the cap, or keep the subset)",
        }
    return out


def teardown_due(run_dir: Path, shards: dict[str, dict[str, Any]], now: datetime) -> dict[str, str]:
    """Pods to delete NOW and why. ``shards`` maps shard id to {pod_id, created_at, lifetime_cap_h}.

    Order of reasons: a stop marker or the run summary ends everything; a shard's own collection
    file ends that pod; created + cap is the backstop (reported as overdue: stop the line)."""
    run_dir = Path(run_dir)
    out: dict[str, str] = {}
    marker = next((m for m in STOP_MARKERS if (run_dir / m).exists()), None)
    summary = (run_dir / SUMMARY_FILE).exists()
    for sid, s in shards.items():
        created = datetime.strptime(s["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if marker:
            out[s["pod_id"]] = f"STOP_MARKER_PRESENT:{marker}"
        elif summary:
            out[s["pod_id"]] = "RUN_SUMMARY_PRESENT"
        elif (run_dir / f"collection.{sid}.json").exists():
            out[s["pod_id"]] = "SHARD_COLLECTION_PRESENT"
        elif now >= created + timedelta(hours=float(s["lifetime_cap_h"])):
            out[s["pod_id"]] = "LIFETIME_CAP_PASSED_OVERDUE"
    return out


def build(measured: dict[str, Any]) -> dict[str, Any]:
    return {
        "what": "RTR-12 (H2, 450 page-runs per arm) plan from RTR-10 measured costs; PROPOSAL",
        "inputs_sha256": "sha256:"
        + hashlib.sha256(json.dumps(measured, sort_keys=True).encode()).hexdigest(),
        "constants": {
            "gpu_hourly": GPU_HOURLY,
            "disk_hourly": DISK_HOURLY,
            "all_in_hourly": ALL_IN_HOURLY,
            "ready_allow_h": READY_ALLOW_H,
            "slack_h": SLACK_H,
            "teardown_h": TEARDOWN_H,
            "cap_max_h": CAP_MAX_H,
            "contingency": CONTINGENCY,
        },
        "without_h3": cost_table(measured, with_h3=False),
        "with_h3": cost_table(measured, with_h3=True),
        "teardown": {
            "per_shard_trigger": "collection.<shard>.json present in the run dir",
            "run_trigger": f"{SUMMARY_FILE} present, or a stop marker {list(STOP_MARKERS)}",
            "backstop": "created_at + lifetime_cap_h, reported as overdue (stop the line)",
        },
        "labels": [
            "PROPOSAL",
            "UNCALIBRATED",
            "pod cold start is an allowance, not a measurement (UNVERIFIED)",
            "billed disk rate inferred from billed totals (UNVERIFIED line items)",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--measured", required=True, type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    plan = build(json.loads(a.measured.read_text(encoding="utf-8")))
    text = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    if a.out:
        a.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
