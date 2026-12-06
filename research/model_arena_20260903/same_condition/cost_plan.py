"""Reproduces the SC-1 cost table from the price snapshot. Offline, no spend.

    py -3.13 -m same_condition.cost_plan [--json]

Every figure is arithmetic on rows of docs/audit/ARENA_SC1_PRICE_SNAPSHOT_20261130.json.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

SNAP = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "audit"
    / "ARENA_SC1_PRICE_SNAPSHOT_20261130.json"
)

# page-runs per phase (one page-run = one page read once by one arm; R and H strata both count)
PHASES: list[tuple[str, str, int, bool]] = [
    # id, label, page_runs, in_approval_ask
    ("P0", "Replay frozen outputs into receipts (no new reads)", 0, True),
    ("P1", "Fresh holdout build, gold binding, incumbent baseline on CPU", 0, True),
    ("P2", "Pilot on a fresh dev partition: 60 source pages x {R,H}", 120, True),
    ("P3", "Final fresh holdout H2: 225 source pages x {R,H}", 450, True),
    ("P4", "Repeat x2 on a 100 page-run stratified subset (PART 34: three runs)", 200, True),
    ("P5", "Extension strata (real scans, Korean, Failure Zoo): 400 page-runs", 400, False),
]


def load() -> tuple[dict[str, Any], str]:
    raw = SNAP.read_bytes()
    return json.loads(raw), "sha256:" + hashlib.sha256(raw).hexdigest()


def row(snap: dict[str, Any], key: str) -> dict[str, Any]:
    found: dict[str, Any] = next(r for r in snap["rows"] if r["key"] == key)
    return found


def arms(snap: dict[str, Any]) -> list[dict[str, Any]]:
    a = snap["planning_assumptions"]
    tin, tout = a["token_arm_input_tokens_per_page_run"], a["token_arm_output_tokens_per_page_run"]

    def tok(key: str) -> float:
        r = row(snap, key)
        return float(tin * r["input_usd"] / 1e6 + tout * r["output_usd"] / 1e6)

    m = {r["key"]: r for r in snap["measured_rows"]}
    return [
        {
            "arm": "A0 incumbent (native text + RapidOCR, CPU)",
            "usd": 0.0,
            "basis": "no marginal cash (local CPU); production COGS NOT measured",
            "tier": "required",
            "phases": "P2,P3,P4,P5",
            "gpu": False,
        },
        {
            "arm": "HY hybrid: C0 mineru + C3 mineru_vlm + C7 ovisocr3, all read every page",
            "usd": m["s4_billed_three_readers"]["usd_per_page_run_all_three_readers"],
            "basis": "MEASURED: S4 billed 4.7668 / 450 page-runs",
            "tier": "required",
            "phases": "P2,P3,P4,P5",
            "gpu": True,
        },
        {
            "arm": "H1 mistral-ocr-4-1",
            "usd": row(snap, "mistral-ocr-4-1")["usd"] / 1000,
            "basis": "LIST: USD 4 per 1,000 pages (measured 0.388/97 = 0.0040)",
            "tier": "required",
            "phases": "P2,P3,P4,P5",
            "gpu": False,
        },
        {
            "arm": "H2 gemini-4-hydrogen (batch)",
            "usd": m["hosted_gemini_full_stage"]["usd_per_page"],
            "basis": "MEASURED: 0.477437 / 97 submitted pages; 21% of page-runs declined",
            "tier": "required",
            "phases": "P2,P3,P4,P5",
            "gpu": False,
        },
        {
            "arm": "H3 claude-sonnet-5-5 (standard price)",
            "usd": tok("claude-sonnet-5-5"),
            "basis": "ASSUMPTION: 2,000 in / 2,000 out tokens x $2 / $10 per 1M",
            "tier": "required",
            "phases": "P2,P3,P4,P5",
            "gpu": False,
        },
        {
            "arm": "H4 claude-haiku-5-5 (standard price)",
            "usd": tok("claude-haiku-5-5"),
            "basis": "ASSUMPTION: 2,000 in / 2,000 out x $0.10 / $0.50 per 1M",
            "tier": "optional",
            "phases": "P2,P3,P4,P5",
            "gpu": False,
        },
        {
            "arm": "H5 claude-opus-5-5 ceiling (standard price)",
            "usd": tok("claude-opus-5-5"),
            "basis": "ASSUMPTION: 2,000 in / 2,000 out x $4 / $20 per 1M",
            "tier": "optional",
            "phases": "P3",
            "gpu": False,
        },
    ]


def line(
    rows: list[dict[str, Any]], pid: str, runs: int, tier: str, drift: float, drift_on: bool
) -> float:
    return float(
        sum(
            r["usd"] * (drift if (drift_on and r["gpu"]) else 1.0) * runs
            for r in rows
            if r["tier"] == tier and pid in r["phases"].split(",")
        )
    )


def table(snap: dict[str, Any]) -> dict[str, Any]:
    a = snap["planning_assumptions"]
    drift, cont = a["gpu_price_drift_factor"], a["contingency"]
    arm_rows = arms(snap)
    out_phases = []
    cum_req = cum_all = cum_req_drift = 0.0
    for pid, label, runs, ask in PHASES:
        req, opt = (
            line(arm_rows, pid, runs, "required", drift, False),
            line(arm_rows, pid, runs, "optional", drift, False),
        )
        req_drift = line(arm_rows, pid, runs, "required", drift, True)
        if ask:
            cum_req += req
            cum_all += req + opt
            cum_req_drift += req_drift
        out_phases.append(
            {
                "phase": pid,
                "label": label,
                "page_runs": runs,
                "in_ask": ask,
                "required_usd": round(req, 4),
                "optional_usd": round(opt, 4),
                "required_usd_gpu_drift": round(req_drift, 4),
                "required_plus_30pct": round(req * (1 + cont), 2),
                "cumulative_required_plus_30pct": round(cum_req * (1 + cont), 2) if ask else None,
                "cumulative_all_plus_30pct": round(cum_all * (1 + cont), 2) if ask else None,
                "p5_standalone_required_plus_30pct": None if ask else round(req * (1 + cont), 2),
            }
        )
    # Worst-case GPU sensitivity: the 2026-09 campaign's measured cost per successful page (pods
    # 66% idle) applied to each of the three hybrid readers instead of S4's tight three-reader run.
    camp = {m["key"]: m for m in snap["measured_rows"]}["arena_2026_09_campaign"][
        "usd_per_successful_page"
    ]
    worst_rows = [{**r, "usd": 3 * camp} if r["gpu"] else r for r in arm_rows]
    w_req = w_all = 0.0
    for pid, _label, runs, ask in PHASES:
        if ask:
            r_ = line(worst_rows, pid, runs, "required", drift, False)
            w_req += r_
            w_all += r_ + line(worst_rows, pid, runs, "optional", drift, False)
    return {
        "snapshot_id": snap["snapshot_id"],
        "arms": arm_rows,
        "phases": out_phases,
        "totals": {
            "required_plus_30pct": round(cum_req * (1 + cont), 2),
            "required_drift_plus_30pct": round(cum_req_drift * (1 + cont), 2),
            "required_and_optional_plus_30pct": round(cum_all * (1 + cont), 2),
            "worst_gpu_campaign_rate_required_plus_30pct": round(w_req * (1 + cont), 2),
            "worst_gpu_campaign_rate_all_plus_30pct": round(w_all * (1 + cont), 2),
            "monthly_cap_usd": 100,
        },
    }


def table_json() -> str:
    """The table as the JSON ``--json`` prints (and WO-ARENA-1's cost_table.out.json holds)."""
    snap, sha = load()
    return json.dumps({"snapshot_sha256": sha, **table(snap)}, indent=2)


def main() -> int:
    snap, sha = load()
    t = table(snap)
    if "--json" in sys.argv:
        print(table_json())
        return 0
    print(f"price snapshot {t['snapshot_id']} {sha}\n")
    for r in t["arms"]:
        print(f"{r['arm']:<76} {r['usd']:.6f} USD/page-run  [{r['tier']}] {r['basis']}")
    print()
    for p in t["phases"]:
        print(p)
    print("\n", t["totals"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
