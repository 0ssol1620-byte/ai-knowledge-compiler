"""Dry run of the whole RTR-12 flow with a FAKE transport: money, shards, teardown, custody.

Offline: no socket, no pod, no secret, no real gold. It drives the real ``Ledger`` and the real
``custodian`` / ``h2_plan`` code with synthetic documents and a transport that only returns the
planned price. It proves the arithmetic and the guards, not any model's behaviour.

    py -3.13 -m same_condition.h2_dry_run --measured measured_inputs.json --out dry_run.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import cost_plan, custodian, h2_plan
from .ledger import Ledger, micro_to_usd

CHUNK = (
    15  # as the canary: the ledger is written per chunk of pages here, per page in the real runner
)
P3_RUNS = 450


def _bound(usd: float) -> float:
    """A reservation is exact to 6 decimals: round the 3x stop-test bound UP to a micro-dollar."""
    return math.ceil(round(usd * 1e6, 3)) / 1e6


class FakeTransport:
    """Returns the planned price for a chunk and remembers it. Has no network."""

    def __init__(self, usd_per_page_run: dict[str, float]) -> None:
        self.price, self.calls = usd_per_page_run, 0

    def read(self, arm: str, pages: int) -> float:
        self.calls += 1
        return self.price[arm] * pages


def plan_priced_table() -> dict[str, Any]:
    """The SC-1 cost table's P3 line, taken from ``cost_plan`` itself (the thing to reproduce)."""
    snap, _ = cost_plan.load()
    t = cost_plan.table(snap)
    p3 = next(p for p in t["phases"] if p["phase"] == "P3")
    prices = {
        r["arm"]: r["usd"]
        for r in cost_plan.arms(snap)
        if r["tier"] == "required" and "P3" in r["phases"].split(",")
    }
    return {
        "prices": prices,
        "required_usd": p3["required_usd"],
        "required_plus_30pct": p3["required_plus_30pct"],
    }


def _ledger_run(prices: dict[str, float], tmp: Path, cap: float, name: str) -> tuple[float, int]:
    ledger = Ledger(tmp / name, "ARENA-SC1-P3-DRYRUN", cap)
    tr = FakeTransport(prices)
    for arm in prices:
        done = 0
        while done < P3_RUNS:
            n = min(CHUNK, P3_RUNS - done)
            ref = f"{arm}.chunk{done // CHUNK:03d}"
            ledger.reserve(ref, _bound(prices[arm] * n * 3))  # the 3x stop-test bound
            ledger.settle(ref, tr.read(arm, n))
            done += n
    return ledger.committed(), len(ledger.events)


def reproduce_plan_table(tmp: Path) -> dict[str, Any]:
    t = plan_priced_table()
    spent, events = _ledger_run(
        {a: p for a, p in t["prices"].items() if p > 0}, tmp, cap=60.0, name="ledger.plan.jsonl"
    )
    return {
        "plan_required_usd": t["required_usd"],
        "ledger_usd": round(spent, 4),
        "plan_required_plus_30pct": t["required_plus_30pct"],
        "ledger_plus_30pct": round(spent * 1.3, 2),
        "events": events,
        "reproduced": abs(spent - t["required_usd"]) < 1e-3
        and round(spent * 1.3, 2) == t["required_plus_30pct"],
    }


def run_measured(
    measured: dict[str, Any], tmp: Path, *, with_h3: bool, cap: float
) -> dict[str, Any]:
    """Pods registered at their reserve, hosted arms by chunk, pods settled, teardown."""
    table = h2_plan.cost_table(measured, with_h3=with_h3)
    ledger = Ledger(tmp / "ledger.measured.jsonl", "ARENA-SC1-P3-DRYRUN-MEASURED", cap)
    t0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
    shards: dict[str, dict[str, Any]] = {}
    for p in table["pods"].values():
        for pod in p["per_pod"]:
            ledger.reserve(f"pod:{pod['shard']}", pod["reserve_usd"])
            shards[pod["shard"]] = {
                "pod_id": f"fakepod{len(shards):02d}",
                "created_at": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "lifetime_cap_h": pod["lifetime_cap_h"],
            }
    lines = {
        line["arm"]: line
        for line in table["lines"]
        if line["arm"] in h2_plan.HOSTED_ARMS or line["arm"].startswith("h3_")
    }
    prices = {a: ln["usd"] / ln.get("page_runs", table["page_runs"]) for a, ln in lines.items()}
    tr = FakeTransport(prices)
    for arm in prices:
        total, done = lines[arm].get("page_runs", table["page_runs"]), 0
        while done < total:
            n = min(CHUNK, total - done)
            ref = f"{arm}.chunk{done // CHUNK:03d}"
            ledger.reserve(ref, _bound(prices[arm] * n * 3))
            ledger.settle(ref, tr.read(arm, n))
            done += n
    run_dir = tmp / "run"
    run_dir.mkdir()
    before = h2_plan.teardown_due(
        run_dir, shards, t0 + timedelta(hours=1)
    )  # nothing finished, inside every cap
    ready = {}
    for sid in shards:  # one by one, as arms finish
        (run_dir / f"collection.{sid}.json").write_text("{}", encoding="utf-8")
        ready[sid] = h2_plan.teardown_due(run_dir, shards, t0 + timedelta(hours=1))
    for p in table["pods"].values():
        for pod in p["per_pod"]:
            ledger.settle(f"pod:{pod['shard']}", pod["expected_usd"])
    spent = ledger.committed_micro()
    return {
        "with_h3": with_h3,
        "ledger_usd": micro_to_usd(spent),
        "plan_expected_usd": table["expected_usd"],
        "within_chunk_rounding": abs(micro_to_usd(spent) - table["expected_usd"]) < 1e-3,
        "ledger_events": len(ledger.events),
        "open_reservations": len(ledger.open_refs()),
        "teardown_before_any_collection": before,
        "teardown_after_last_collection": len(ready[list(shards)[-1]]),
        "pods": len(shards),
        "cap_usd": cap,
        "plan_plus_contingency_usd": table["expected_plus_contingency_usd"],
        "fits_cap_with_contingency": table["fits_cap_with_contingency"],
    }


def custody_dry_run(tmp: Path) -> dict[str, Any]:
    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    fake = tmp / "fake_gold.synthetic.jsonl"
    fake.write_bytes(b'{"doc_id":"fake-0001.pdf","fields":[]}\n')
    scorer = tmp / "scorer.synthetic.py"
    scorer.write_bytes(b"# synthetic scorer\n")
    log = custodian.AccessLog(tmp / "h2_access.jsonl")
    sha = "sha256:" + hashlib.sha256(fake.read_bytes()).hexdigest()
    custodian.seal(
        log,
        gold_sha256=sha,
        manifest_sha256=custodian.H2_MANIFEST_SHA256,
        custodian="custodian-person",
        now=now,
    )
    pre = {
        "prereg_sha256": "sha256:" + "1" * 64,
        "prereg_frozen_at": "2026-12-08T08:00:00Z",
        "independent_review_receipt_sha256": "sha256:" + "2" * 64,
        "policies_sha256": "sha256:" + "3" * 64,
        "runner_code_sha256": "sha256:" + "4" * 64,
        "a0_raw_manifest_sha256": "sha256:" + "5" * 64,
        "scorer_code_sha256": custodian.scorer_digest([scorer]),
        "h2_manifest_sha256": custodian.H2_MANIFEST_SHA256,
        "arm_raw_manifests": {
            "mistral_ocr_4": {"sha256": "sha256:" + "6" * 64, "created_at": "2026-12-08T09:30:00Z"},
            "mineru_vlm": {"sha256": "sha256:" + "7" * 64, "created_at": "2026-12-08T10:30:00Z"},
        },
    }
    grant = custodian.request_open(log, pre, requester="lead", now=now)
    data = custodian.open_gold(log, grant, fake, scorer_paths=[scorer], now=now, dry_run=True)
    second = None
    try:
        custodian.request_open(log, pre, requester="lead", now=now)
    except custodian.CustodyError as exc:
        second = exc.code
    return {
        "opened_bytes": len(data),
        "second_open": second,
        "log_events": [e["event"] for e in custodian.AccessLog(log.path).events],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--measured", required=True, type=Path)
    ap.add_argument("--with-h3", action="store_true")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    measured = json.loads(a.measured.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "a").mkdir()
        (tmp / "b").mkdir()
        (tmp / "c").mkdir()
        out = {
            "plan_table_reproduction": reproduce_plan_table(tmp / "a"),
            "measured_without_h3": run_measured(
                measured, tmp / "b", with_h3=False, cap=h2_plan.CAP_USD[False]
            ),
            "measured_with_h3": run_measured(
                measured, tmp / "c", with_h3=True, cap=h2_plan.CAP_USD[True]
            ),
            "custody": custody_dry_run(tmp),
        }
    text = json.dumps(out, indent=2, sort_keys=True) + "\n"
    if a.out:
        a.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
