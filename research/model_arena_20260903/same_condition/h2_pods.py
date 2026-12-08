"""RTR-12 (H2) pod ledger: farm table, shard pods, all-in price, per-shard lifetime caps.

RTR-10's ``canary.pod_add`` is left exactly as it ran: one pod per arm, a 2.0 h lifetime cap, the
GPU-only price. H2 needs the opposite of each -- C3 reads 450 page-runs on three pods of 150, the
caps are 2.125 / 3.25 / 3.375 h set from the measured p95, and the billed rate is GPU + disk
(0.5987) -- so the generalized rules live here. ``canary.py`` keeps its bytes (an RTR-10 collection
records ``canary_py_sha256``); only its read/append helpers are reused.

Fail closed, always. An unknown arm, a farm table whose sha256 is not the pinned one, a cap that
the caller supplies instead of the table, a price that is not the pinned all-in one, a shard index
outside its farm, a legacy (RTR-10) pod row, or a row written from a different farm table is a
``runner.Refused``; nothing falls back to a default and the cap never comes from an argument.

    python -m same_condition.h2_pods pod-add --config h2_config.json --shard mineru_vlm-p1 \
        --pod-id <runpod id> --hourly-usd 0.5987
    python -m same_condition.h2_pods status --config h2_config.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from . import canary, h2_plan
from .canary import _ID, _append_pod, _iso, _utc, arms_table, pod_endpoint, read_pods
from .ledger import BudgetExceeded, Ledger, micro_to_usd
from .runner import Refused

RTR12_ENVELOPE_ID = "ARENA-SC1-P2-RTR12"
RTR12_BENCHMARK_ID = "SC-1-P2-H2"
PAGE_RUNS = 450
RTR12_PHASE = "H2"
ABSOLUTE_CAP_H = h2_plan.CAP_MAX_H  # 4.0: no farm cap may exceed it
POD_START_MAX_AGE_H = 0.9  # C3_POD_LIFETIME.md section 4; a newer pod reaches its first page
ALL_IN_HOURLY = 0.5987  # GPU 0.59 + disk 0.0087 (h2_plan.DISK_HOURLY), 4 decimals
RTR12_CAP_USD = 20.0
FARM_FORMAT = "h2-pod-farm/v1"
STOP_MARKERS = h2_plan.STOP_MARKERS
SUMMARY_FILE = h2_plan.SUMMARY_FILE
_SHARD = re.compile(r"([a-z][a-z0-9_]*)-p([0-9])")


@dataclass(frozen=True)
class PodFarm:
    """One row per pod arm, loaded from the hash-pinned farm table (never caller-supplied)."""

    arm_id: str
    pods: int
    pages_per_pod: int
    lifetime_cap_h: float


@dataclass(frozen=True)
class H2Config:
    envelope: Path
    ledger: Path
    pods: Path
    run_dir: Path
    farm: Path
    farm_sha256: str
    disk_hourly_usd: float
    cap_usd: float = RTR12_CAP_USD

    @property
    def cap_micro(self) -> int:
        return int(round(self.cap_usd * 1_000_000))


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def load_config(path: Path) -> H2Config:
    """Read the RTR-12 run config; a missing field, a wrong envelope or a cap other than USD 20
    is refused (the cap is the founder-confirmed one, not a parameter)."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"h2 config: unreadable ({type(exc).__name__})") from exc
    need = ("envelope", "ledger", "pods", "run_dir", "farm", "farm_sha256", "disk_hourly_usd")
    miss = [k for k in need if k not in doc]
    if miss:
        raise Refused(f"h2 config: missing {miss}")
    if doc.get("envelope_id") != RTR12_ENVELOPE_ID:
        raise Refused("h2 config: envelope_id is not the RTR-12 envelope")
    cap = doc.get("cap_usd", RTR12_CAP_USD)
    if cap != RTR12_CAP_USD:
        raise Refused(f"h2 config: cap_usd {cap!r} is not the confirmed USD {RTR12_CAP_USD:g}")
    return H2Config(
        envelope=Path(doc["envelope"]),
        ledger=Path(doc["ledger"]),
        pods=Path(doc["pods"]),
        run_dir=Path(doc["run_dir"]),
        farm=Path(doc["farm"]),
        farm_sha256=str(doc["farm_sha256"]),
        disk_hourly_usd=float(doc["disk_hourly_usd"]),
        cap_usd=float(cap),
    )


# -- the farm table -------------------------------------------------------------------------------


def load_farm_table(path: Path, expect_sha256: str) -> dict[str, PodFarm]:
    """Load and validate the pod farm; the file's sha256 must be the pinned one.

    Refuses (Refused) a changed table, an arm that is not a self-hosted arm of the registry, a
    cap that is not positive or above the 4 h absolute limit, a farm whose pages do not add up to
    the 450 page-runs, a missing pod arm, and a price line other than the pinned all-in rate.
    """
    path = Path(path)
    if not path.is_file():
        raise Refused("farm table: the file is missing")
    got = _sha(path)
    if got != str(expect_sha256):
        raise Refused(f"farm table: sha256 {got} is not the pinned {expect_sha256}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Refused("farm table: not JSON") from exc
    if doc.get("format") != FARM_FORMAT:
        raise Refused(f"farm table: format is not {FARM_FORMAT}")
    if doc.get("all_in_hourly") != ALL_IN_HOURLY:
        raise Refused("farm table: the all-in hourly price is not the pinned 0.5987")
    if doc.get("page_runs") != PAGE_RUNS:
        raise Refused(f"farm table: page_runs is not {PAGE_RUNS}")
    rows = doc.get("arms")
    if not isinstance(rows, list) or not rows:
        raise Refused("farm table: no arms")
    table = arms_table()
    farm: dict[str, PodFarm] = {}
    for row in rows:
        try:
            arm_id, pods, pages, cap = (
                row["arm"],
                row["pods"],
                row["pages_per_pod"],
                float(row["lifetime_cap_h"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise Refused("farm table: a row is incomplete") from exc
        if arm_id in farm:
            raise Refused(f"farm table: {arm_id} appears twice")
        arm = table.get(arm_id)
        if arm is None or arm.kind != "self_hosted":
            raise Refused(f"farm table: {arm_id} is not a self-hosted arm")
        if not (isinstance(pods, int) and not isinstance(pods, bool) and 1 <= pods <= 6):
            raise Refused(f"farm table: {arm_id} has {pods!r} pods")
        if not (isinstance(pages, int) and not isinstance(pages, bool) and pages >= 1):
            raise Refused(f"farm table: {arm_id} has {pages!r} pages per pod")
        if pods * pages != PAGE_RUNS:
            raise Refused(f"farm table: {arm_id} pods x pages is not {PAGE_RUNS}")
        if not (0 < cap <= ABSOLUTE_CAP_H):
            raise Refused(
                f"farm table: {arm_id} cap {cap} h is not within (0, {ABSOLUTE_CAP_H}]"
            )
        farm[arm_id] = PodFarm(arm_id, pods, pages, cap)
    missing = [a for a in h2_plan.POD_ARMS if a not in farm]
    if missing:
        raise Refused(f"farm table: pod arm(s) {missing} are missing")
    extra = sorted(set(farm) - set(h2_plan.POD_ARMS))
    if extra:
        raise Refused(f"farm table: {extra} are not H2 pod arms")
    return farm


def farm_shards(farm: dict[str, PodFarm]) -> list[str]:
    return [f"{arm}-p{i}" for arm, f in sorted(farm.items()) for i in range(f.pods)]


def parse_shard_id(shard_id: str) -> tuple[str, int]:
    """``<arm>-p<i>`` -> (arm, i); anything else is refused, never guessed."""
    m = _SHARD.fullmatch(str(shard_id))
    if m is None:
        raise Refused(f"shard id {shard_id!r} is not <arm>-p<i>")
    return m.group(1), int(m.group(2))


def cap_for_shard(farm: dict[str, PodFarm], shard_id: str) -> float:
    arm, i = parse_shard_id(shard_id)
    f = farm.get(arm)
    if f is None or not (0 <= i < f.pods):
        raise Refused(f"shard {shard_id} is not in the farm")
    return f.lifetime_cap_h


def pages_for_shard(farm: dict[str, PodFarm], shard_id: str) -> int:
    arm, i = parse_shard_id(shard_id)
    f = farm.get(arm)
    if f is None or not (0 <= i < f.pods):
        raise Refused(f"shard {shard_id} is not in the farm")
    return f.pages_per_pod


# -- money ----------------------------------------------------------------------------------------


def all_in_hourly(disk_hourly_usd: float) -> float:
    """GPU from the price snapshot + the DECLARED disk rate; an undeclared or unknown rate is
    refused. 0.59 + 0.0087 = 0.5987, the only price H2 may use."""
    if disk_hourly_usd != h2_plan.DISK_HOURLY:
        raise Refused(
            f"pod price: disk rate {disk_hourly_usd!r} is not the declared {h2_plan.DISK_HOURLY}"
        )
    total = round(canary.a40_hourly() + disk_hourly_usd, 4)
    if total != ALL_IN_HOURLY:
        raise Refused(f"pod price: the snapshot gives {total}, the plan pinned {ALL_IN_HOURLY}")
    return total


def pod_reserve_usd(hourly: float, cap_h: float) -> float:
    """USD reserved for one pod: hourly x its farm cap, to the micro-dollar.

    Exact decimal arithmetic, half to even. ``0.5987 x 3.375 = 2.0206125`` is such a tie and books
    2.020612 -- the value in H2_PLAN.json -- not 2.020613. ``0.5987 x 2.125 = 1.2722375`` books
    1.272238 (also the plan's value). A cap outside (0, 4] h is refused before any money moves.
    """
    if not (0 < cap_h <= ABSOLUTE_CAP_H):
        raise Refused(f"pod reserve: cap {cap_h} h is not within (0, {ABSOLUTE_CAP_H}]")
    if not (hourly > 0 and hourly < 1000):
        raise Refused(f"pod reserve: hourly {hourly!r} is not a believable price")
    exact = Decimal(repr(hourly)) * Decimal(repr(cap_h)) * Decimal(1_000_000)
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)) / 1_000_000


# -- the pod ledger -------------------------------------------------------------------------------


def pod_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("kind") == "pod"]


def live_shard_pods(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """shard id -> its unsettled pod row."""
    settled = {r["pod_id"] for r in rows if r.get("kind") == "settled"}
    return {
        r["shard"]: r
        for r in pod_rows(rows)
        if "shard" in r and r["pod_id"] not in settled
    }


def pod_add_shard(
    cfg: H2Config,
    farm: dict[str, PodFarm],
    shard_id: str,
    pod_id: str,
    hourly: float,
    now: datetime,
) -> dict[str, Any]:
    """Register one pod for one shard: reserve its farm cap, append its row. Refuses everything
    the farm, the pinned price, the ledger's history or the pod id does not establish."""
    arm, i = parse_shard_id(shard_id)
    f = farm.get(arm)
    if f is None or arms_table().get(arm) is None:
        raise Refused("pod-add: not a farm arm")
    if not (0 <= i < f.pods):
        raise Refused(f"pod-add: shard index {i} is outside {arm}'s {f.pods} pod(s)")
    if not _ID.fullmatch(str(pod_id)):
        raise Refused("pod-add: pod id is not a plain RunPod id")
    if hourly != all_in_hourly(cfg.disk_hourly_usd):
        raise Refused("pod-add: hourly differs from the pinned all-in price; restate it")
    rows = read_pods(cfg.pods)
    if any(r.get("kind") == "pod" and "shard" not in r for r in rows):
        raise Refused("pod-add: legacy (RTR-10) pod rows in this ledger; use a new run directory")
    if any(r.get("kind") == "pod" and r.get("farm_table_sha256") != cfg.farm_sha256 for r in rows):
        raise Refused("pod-add: a pod row came from another farm table; use a new run directory")
    if any(
        r.get("kind") == "pod" and (r.get("pod_id") == pod_id or r.get("shard") == shard_id)
        for r in rows
    ):
        raise Refused("pod-add: this pod or this shard already has a ledger row")
    reserve = pod_reserve_usd(hourly, f.lifetime_cap_h)
    Ledger(cfg.ledger, RTR12_ENVELOPE_ID, cfg.cap_usd).reserve(f"pod:{pod_id}", reserve)
    row = {
        "kind": "pod",
        "pod_id": pod_id,
        "arm": arm,
        "shard": shard_id,
        "pages": f.pages_per_pod,
        "hourly_usd": hourly,
        "lifetime_cap_h": f.lifetime_cap_h,
        "created_at": _iso(now),
        "endpoint": pod_endpoint(arms_table()[arm], pod_id),
        "reserved_usd": reserve,
        "farm_table_sha256": cfg.farm_sha256,
        "envelope_id": RTR12_ENVELOPE_ID,
    }
    _append_pod(cfg.pods, row)
    return row


def pod_settle_shard(cfg: H2Config, pod_id: str, usd: float, now: datetime) -> dict[str, Any]:
    rows = read_pods(cfg.pods)
    if pod_id not in {r["pod_id"] for r in live_shard_pods(rows).values()}:
        raise Refused("pod-settle: no unsettled shard pod with this id")
    Ledger(cfg.ledger, RTR12_ENVELOPE_ID, cfg.cap_usd).settle(f"pod:{pod_id}", usd)
    row = {"kind": "settled", "pod_id": pod_id, "billed_usd": usd, "at": _iso(now)}
    _append_pod(cfg.pods, row)
    return row


def envelope_problems(cfg: H2Config, now: datetime) -> list[str]:
    """The RTR-12 envelope as it must be before and during every chunk: right ids, the confirmed
    cap, the phase, a future expiry, the 450 page-runs, and this run's manifest and farm pins."""
    probs: list[str] = []
    try:
        env = json.loads(cfg.envelope.read_text(encoding="utf-8"))
        if env.get("envelope_id") != RTR12_ENVELOPE_ID:
            probs.append("envelope id is not the RTR-12 one")
        if env.get("benchmark_id") != RTR12_BENCHMARK_ID:
            probs.append("envelope benchmark id is not SC-1-P2-H2")
        if RTR12_PHASE not in (env.get("phases") or []):
            probs.append("envelope does not cover phase H2")
        if env.get("cap_usd") != RTR12_CAP_USD:
            probs.append("envelope cap_usd is not 20")
        if env.get("page_runs") != PAGE_RUNS:
            probs.append(f"envelope page_runs is not {PAGE_RUNS}")
        if env.get("pod_farm_sha256") != cfg.farm_sha256:
            probs.append("envelope pins a different farm table")
        manifest = str(env.get("manifest_sha256", ""))
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest):
            probs.append("envelope has no 450-document manifest digest")
        if _utc(str(env.get("expires_at", ""))) <= now:
            probs.append("envelope expired")
    except (OSError, KeyError, ValueError, TypeError) as exc:
        probs.append(f"envelope unreadable or incomplete ({type(exc).__name__})")
    return probs


def pod_preflight(cfg: H2Config, farm: dict[str, PodFarm], now: datetime) -> list[str]:
    """Every reason the run may not start, as a list of strings (never just the first)."""
    probs: list[str] = envelope_problems(cfg, now)
    rows = read_pods(cfg.pods)
    pods = pod_rows(rows)
    if any("shard" not in r for r in pods):
        probs.append("legacy (RTR-10) pod rows are in this ledger: a new run directory is needed")
    if any(r.get("farm_table_sha256") != cfg.farm_sha256 for r in pods):
        probs.append("a pod row was written from a different farm table")
    live = live_shard_pods(rows)
    table = arms_table()
    expected = set(farm_shards(farm))
    for shard_id in sorted(expected):
        r = live.get(shard_id)
        if r is None:
            probs.append(f"shard {shard_id}: no pod registered (pod-add writes its ledger row)")
            continue
        arm, i = parse_shard_id(shard_id)
        age = (now - _utc(r["created_at"])).total_seconds() / 3600
        if age > POD_START_MAX_AGE_H:
            probs.append(f"pod {r['pod_id']} is {age:.2f} h old: past the {POD_START_MAX_AGE_H} h start limit")
        if r.get("hourly_usd") != all_in_hourly(cfg.disk_hourly_usd):
            probs.append(f"pod {r['pod_id']} hourly price is not the pinned all-in one")
        if r.get("endpoint") != pod_endpoint(table[arm], r["pod_id"]):
            probs.append(f"pod {r['pod_id']} endpoint is not the recomputed RunPod proxy URL")
        if float(r.get("lifetime_cap_h", -1)) != farm[arm].lifetime_cap_h:
            probs.append(f"pod {r['pod_id']} lifetime cap differs from the farm table")
        if r.get("pages") != farm[arm].pages_per_pod:
            probs.append(f"pod {r['pod_id']} page count differs from the farm table")
    for shard_id in sorted(set(live) - expected):
        probs.append(f"pod {live[shard_id]['pod_id']} is registered for unknown shard {shard_id}")
    return probs


def teardown_due(
    run_dir: Path,
    farm: dict[str, PodFarm],
    rows: list[dict[str, Any]],
    now: datetime,
    run_id: str,
) -> dict[str, str]:
    """Pods to delete now and why: a stop marker, this run's summary, a shard's own collection
    file, or created + its farm cap (reported overdue: stop the line).

    A summary whose ``run_id`` is not this run's is ignored: an old summary may not delete a new
    run's pods. The cap is read from the farm, and a row whose cap disagrees is reported, never
    trusted (a tampered row cannot buy extra hours).
    """
    run_dir = Path(run_dir)
    out: dict[str, str] = {}
    live = live_shard_pods(rows)
    expected = set(farm_shards(farm))
    fresh_summary = False
    summary_path = run_dir / SUMMARY_FILE
    if summary_path.exists():
        try:
            fresh_summary = json.loads(summary_path.read_text(encoding="utf-8")).get("run_id") == run_id
        except (OSError, ValueError, AttributeError):
            fresh_summary = False
    marker = next((m for m in STOP_MARKERS if (run_dir / m).exists()), None)
    for shard_id in sorted(set(live) & expected):
        r = live[shard_id]
        arm, _ = parse_shard_id(shard_id)
        created = _utc(r["created_at"])
        cap = float(r.get("lifetime_cap_h", -1))
        tampered = cap != farm[arm].lifetime_cap_h
        if marker:
            out[r["pod_id"]] = f"STOP_MARKER_PRESENT:{marker}"
        elif fresh_summary:
            out[r["pod_id"]] = "RUN_SUMMARY_PRESENT"
        elif (run_dir / f"collection.{shard_id}.json").exists():
            out[r["pod_id"]] = "SHARD_COLLECTION_PRESENT"
        elif tampered:
            out[r["pod_id"]] = "POD_ROW_CAP_TAMPERED"
        elif now >= created + timedelta(hours=farm[arm].lifetime_cap_h):
            out[r["pod_id"]] = "LIFETIME_CAP_PASSED_OVERDUE"
        elif now >= created + timedelta(hours=cap):
            out[r["pod_id"]] = "POD_ROW_CAP_REACHED"
    return out


# -- command line ---------------------------------------------------------------------------------


def _load(cfg_path: Path) -> tuple[H2Config, dict[str, PodFarm]]:
    cfg = load_config(cfg_path)
    return cfg, load_farm_table(cfg.farm, cfg.farm_sha256)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=["pod-add", "pod-preflight", "pod-settle", "status"])
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--shard")
    ap.add_argument("--pod-id")
    ap.add_argument("--hourly-usd", type=float)
    ap.add_argument("--usd", type=float)
    a = ap.parse_args(argv)
    now = datetime.now(UTC)
    try:
        cfg, farm = _load(a.config)
        if a.cmd == "pod-add":
            print(
                json.dumps(
                    pod_add_shard(
                        cfg, farm, a.shard or "", a.pod_id or "", a.hourly_usd or 0.0, now
                    ),
                    indent=1,
                )
            )
        elif a.cmd == "pod-preflight":
            probs = pod_preflight(cfg, farm, now)
            print(json.dumps({"problems": probs, "ok": not probs}, indent=1))
            return 0 if not probs else 2
        elif a.cmd == "pod-settle":
            print(json.dumps(pod_settle_shard(cfg, a.pod_id or "", a.usd or -1.0, now), indent=1))
        else:
            rows = read_pods(cfg.pods)
            ledger = Ledger(cfg.ledger, RTR12_ENVELOPE_ID, cfg.cap_usd)
            print(
                json.dumps(
                    {
                        "shards": {s: r["pod_id"] for s, r in live_shard_pods(rows).items()},
                        "committed_usd": ledger.committed(),
                        "cap_usd": ledger.cap,
                        "open_reservations": len(ledger.open_refs()),
                    },
                    indent=1,
                )
            )
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except BudgetExceeded as exc:
        print(f"BUDGET: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
