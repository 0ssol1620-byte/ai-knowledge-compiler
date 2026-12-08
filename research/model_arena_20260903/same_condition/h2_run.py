"""RTR-12 (H2) runner: 450 page-runs per arm, sharded pods, pod-level accounting.

    py -3.13 -m same_condition.h2_run preflight --config h2_config.json
    py -3.13 -m same_condition.h2_run status    --config h2_config.json
    py -3.13 -m same_condition.h2_run run       --config h2_config.json [--execute]

What it does, per arm:

  * **hosted arms** (Mistral, Gemini) go through ``runner.execute`` as in RTR-10: every page is
    reserved at its worst case before the call, settled at the measured amount, refused at the cap.
  * **pod arms** (C0, C3 x3, C7) call the arm's own adapter directly and book NOTHING per page: the
    pod is reserved once, at its farm lifetime cap, when ``h2_pods pod-add`` registers it, and is
    settled once, from the bill, after teardown. RTR-10 booked both and paid for it twice (720
    per-page GPU settles on top of the pod rows); that booking rule is the reason this file exists.
  * A0 (local CPU, USD 0) is not run here: it needs the pinned RapidOCR venv, so it is a separate
    one-interpreter step (``h2_run.py a0`` is refused by design; see PREREGISTRATION_DRAFT_A §9).

Each shard writes its own ``collection.<shard>.json`` -- the teardown trigger -- and every arm's
raw outputs land write-once in ``<run>/outputs/<arm>/<arm>.<doc>.json``. At the end the runner
writes ``RUN_SUMMARY.json`` (with ``run_id``, which a watcher must match before deleting anything)
and a custody-ready ``arms/<arm>/`` copy with ``<doc>.json`` names and a per-arm ``manifest.json``.

Fail closed, always: an unreadable manifest, a document whose bytes do not match the manifest, an
output directory that already holds rows, a stale pod, an unknown price, or a missing pod registration
stops the run before any call.

    deleted, never kept for analysis: teardown is triggered by the collection files (see
    ``h2_pods.teardown_due``), with created + cap as the backstop.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import adapters, canary, h2_pods, h2_plan
from .canary import _iso, _now, _utc, read_pods
from .ledger import BudgetExceeded, Ledger, SettlementExceeded, micro_to_usd
from .runner import Refused, Stopped, execute as execute_plan

RTR12_ENVELOPE_ID = h2_pods.RTR12_ENVELOPE_ID
RTR12_BENCHMARK_ID = h2_pods.RTR12_BENCHMARK_ID
PHASE = "H2"
PAGE_RUNS = h2_pods.PAGE_RUNS
CHUNK = 15  # 15 pages per ledger chunk (RTR-10's chunk)
STOP_FILE = "STOP"
SIGNAL_MARKER = "STOPPED_BY_SIGNAL"
SUMMARY_FILE = h2_plan.SUMMARY_FILE
COLLECTION = "collection.{shard}.json"
STATUS = "status.{name}.json"
STOP_MARKERS = h2_plan.STOP_MARKERS
PROJECTION_MARGIN_H = 0.15  # C3_POD_LIFETIME.md section 4: stop the line this close to the cap
EXIT_OK, EXIT_REFUSED, EXIT_BUDGET, EXIT_STOPPED = 0, 2, 3, 4


class RunRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class H2Run:
    """The RTR-12 run: h2_pods' config plus what a runner also needs."""

    pods_cfg: h2_pods.H2Config
    manifest: Path
    corpus: Path
    arms: tuple[str, ...]
    run_id: str

    @property
    def run_dir(self) -> Path:
        return self.pods_cfg.run_dir

    @property
    def outputs(self) -> Path:
        return self.run_dir / "outputs"


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def load_run(path: Path) -> H2Run:
    """h2_config.json plus manifest/corpus/arms; a missing field or a wrong envelope is refused."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"h2 run config: unreadable ({type(exc).__name__})") from exc
    for key in ("manifest", "corpus", "arms"):
        if key not in doc:
            raise Refused(f"h2 run config: missing {key}")
    arms = tuple(doc["arms"])
    known = set(canary.arms_table())
    unknown = [a for a in arms if a not in known]
    if unknown or len(set(arms)) != len(arms):
        raise Refused(f"h2 run config: unknown or duplicate arm {unknown}")
    pods_cfg = h2_pods.load_config(Path(path))
    return H2Run(
        pods_cfg=pods_cfg,
        manifest=Path(doc["manifest"]),
        corpus=Path(doc["corpus"]),
        arms=arms,
        run_id=str(doc.get("run_id") or f"rtr12-{pods_cfg.run_dir.name}"),
    )


# -- pages ----------------------------------------------------------------------------------------


def load_pages(run: H2Run) -> tuple[list[dict[str, Any]], list[str]]:
    """The 450 page-runs: document id, stratum, bytes digest. Every byte is checked against the
    manifest before anything is called; a missing or changed page stops the run."""
    probs: list[str] = []
    try:
        man = json.loads(run.manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"the 450-document manifest is unreadable ({type(exc).__name__})"]
    env = json.loads(run.pods_cfg.envelope.read_text(encoding="utf-8"))
    if man.get("manifest_sha256") != env.get("manifest_sha256"):
        probs.append("the manifest is not the one the envelope pins")
    docs = man.get("documents")
    if not isinstance(docs, list) or len(docs) != PAGE_RUNS:
        return [], [f"the manifest does not hold {PAGE_RUNS} documents"]
    pages: list[dict[str, Any]] = []
    for d in docs:
        doc_id = str(d.get("doc_id"))
        sha = str(d.get("source_sha256") or "")
        if not sha.startswith("sha256:") or len(sha) != 71:
            probs.append(f"{doc_id}: no source_sha256 in the manifest")
            continue
        path = run.corpus / doc_id
        if not path.is_file():
            probs.append(f"{doc_id}: the page is not in the corpus")
            continue
        if _sha(path) != sha:
            probs.append(f"{doc_id}: the bytes differ from the manifest")
            continue
        stratum = str(d.get("stratum") or "")
        if stratum not in ("R", "H"):
            stratum = "H" if doc_id.endswith("-scan_poor.pdf") else "R"
        pages.append({"doc_id": doc_id, "stratum": stratum, "sha256": sha.removeprefix("sha256:")})
    if not probs and len({p["doc_id"] for p in pages}) != PAGE_RUNS:
        probs.append("the manifest repeats a document id")
    return pages, probs


def shard_pages(
    farm: dict[str, h2_pods.PodFarm], pages: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """shard id -> its pages, from the farm table and the plan's own split (never a second rule)."""
    by_id = {p["doc_id"]: p for p in pages}
    ids = sorted(by_id)
    out: dict[str, list[dict[str, Any]]] = {}
    for arm, f in sorted(farm.items()):
        parts = h2_plan.shard(ids, f.pods, h2_plan.SHARD_SALT)
        for i, part in enumerate(parts):
            if len(part) != f.pages_per_pod:
                raise Refused(
                    f"shard {arm}-p{i} holds {len(part)} pages, the farm says {f.pages_per_pod}"
                )
            out[f"{arm}-p{i}"] = [by_id[d] for d in part]
    return out


# -- plans ----------------------------------------------------------------------------------------


def build_plan(
    arm_id: str,
    run: H2Run,
    pages: list[dict[str, Any]],
    ids: list[str],
    pod: dict[str, Any] | None,
) -> dict[str, Any]:
    """One arm's plan for one chunk/page set, built by the pinned RTR-10 builder and re-stamped
    with the RTR-12 envelope, benchmark, phase and 450-document manifest."""
    table = canary.arms_table()
    arm = table[arm_id]
    fake_cfg = canary.Config(
        path=Path("."),
        envelope=run.pods_cfg.envelope,
        ledger=run.pods_cfg.ledger,
        pods=run.pods_cfg.pods,
        profile_dir=run.corpus.parent,
        manifest=run.manifest,
        run_dir=run.run_dir,
        arms=(arm_id,),
    )
    plan = canary.build_plan(arm, fake_cfg, pages, ids, pod)
    plan["envelope_id"] = RTR12_ENVELOPE_ID
    plan["benchmark_id"] = RTR12_BENCHMARK_ID
    plan["phase"] = PHASE
    plan["corpus"]["manifest_sha256"] = json.loads(run.manifest.read_text("utf-8"))[
        "manifest_sha256"
    ]
    plan["corpus"]["split"] = "holdout"
    plan["corpus"]["holdout_state"] = "not_applicable"
    plan["corpus_root"] = str(run.corpus)
    plan["outputs_dir"] = str(run.outputs)
    return plan


def _page_id(arm: str, doc_id: str) -> str:
    return f"{arm}.{doc_id}"


# -- stop rules -----------------------------------------------------------------------------------


def stop_requested(run: H2Run) -> str | None:
    for marker in STOP_MARKERS:
        if (run.run_dir / marker).exists():
            return marker
    return None


def _write(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("wb") as fh:
        fh.write((json.dumps(doc, indent=1, sort_keys=True) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# -- the arms -------------------------------------------------------------------------------------


def run_hosted_arm(run: H2Run, arm_id: str, pages: list[dict[str, Any]]) -> dict[str, Any]:
    """A hosted arm: chunked plans, per-page reservation, the cap enforced by the ledger."""
    ids = [_page_id(arm_id, p["doc_id"]) for p in pages]
    tot: dict[str, Any] = {"pages": 0, "usd": 0.0, "operational": {}, "semantic": {}}
    status, why, started = "COMPLETED", None, _now()
    env_probs = h2_pods.envelope_problems(run.pods_cfg, _now())
    if env_probs:
        status, why = "STOPPED_ENVELOPE", "; ".join(env_probs)
    for start in range(0, len(ids), CHUNK):
        marker = stop_requested(run)
        if marker:
            status, why = "STOPPED_SIGNAL", f"{marker} is in the run directory"
            break
        probs = h2_pods.envelope_problems(run.pods_cfg, _now())
        if probs:
            status, why = "STOPPED_ENVELOPE", "; ".join(probs)
            break
        chunk = ids[start : start + CHUNK]
        plan = build_plan(arm_id, run, pages, chunk, None)
        try:
            res = execute_plan(
                plan,
                run.pods_cfg.envelope,
                run.pods_cfg.ledger,
                providers=None,
                stop=lambda: stop_requested(run) is not None,
            )
        except Stopped:
            status, why = "STOPPED_SIGNAL", "stop requested between pages"
            break
        except SettlementExceeded as exc:
            status, why = "STOPPED_PAGE_OVER_RESERVATION", str(exc)[:300]
            break
        except BudgetExceeded as exc:
            status, why = "STOPPED_BUDGET", f"{type(exc).__name__}: {exc}"[:300]
            break
        except Exception as exc:  # noqa: BLE001 - an arm that cannot continue is reported
            status, why = f"STOPPED_{type(exc).__name__.upper()}", str(exc)[:200]
            break
        tot["pages"] += res["pages"]
        tot["usd"] = round(tot["usd"] + res["usd"], 9)
        for k in ("operational", "semantic"):
            for reason, n in res[k].items():
                tot[k][reason] = tot[k].get(reason, 0) + n
        _write(run.run_dir / STATUS.format(name=arm_id), {"arm": arm_id, "status": "RUNNING", **tot})
    rec = {
        "kind": "arm",
        "arm": arm_id,
        "status": status,
        "why": why,
        "page_runs_planned": len(ids),
        "pod": None,
        "started_at": _iso(started),
        "ended_at": _iso(_now()),
        **tot,
    }
    _write(run.run_dir / f"collection.{arm_id}.json", rec)
    return rec


def run_shard(
    run: H2Run, shard: str, farm: dict[str, h2_pods.PodFarm], pages: list[dict[str, Any]]
) -> dict[str, Any]:
    """One pod's page set: no per-page booking, the pod's own reservation is the whole account."""
    arm_id, _i = h2_pods.parse_shard_id(shard)
    ids = [_page_id(arm_id, p["doc_id"]) for p in pages]
    rows = h2_pods.live_shard_pods(read_pods(run.pods_cfg.pods))
    pod = rows.get(shard)
    tot: dict[str, Any] = {"pages": 0, "usd": 0.0, "operational": {}, "semantic": {}}
    status, why, started = "COMPLETED", None, _now()
    if pod is None:
        rec = {"kind": "shard", "shard": shard, "arm": arm_id, "status": "STOPPED_NO_POD",
               "why": "no live pod row for this shard", "page_runs_planned": len(ids),
               "started_at": _iso(started), "ended_at": _iso(_now()), **tot}  # fmt: skip
        _write(run.run_dir / COLLECTION.format(shard=shard), rec)
        return rec
    cap_h = float(pod["lifetime_cap_h"])
    created = _utc(pod["created_at"])
    plan = build_plan(arm_id, run, pages, ids, pod)
    provider = adapters.FACTORIES[arm_id](plan)
    for n, page_id in enumerate(ids, 1):
        marker = stop_requested(run)
        if marker:
            status, why = "STOPPED_SIGNAL", f"{marker} is in the run directory"
            break
        now = _now()
        if now > created + timedelta(hours=cap_h):
            status, why = "STOPPED_POD_LIFETIME", "the pod reached its farm lifetime cap"
            break
        if now >= created + timedelta(hours=cap_h - PROJECTION_MARGIN_H):
            status, why = "STOPPED_PROJECTED_OVER_CAP", "inside the cap minus the projection margin"
            break
        try:
            res = provider.run(page_id)
        except Exception as exc:  # noqa: BLE001 - one page failing is not a reason to guess
            status, why = f"STOPPED_{type(exc).__name__.upper()}", str(exc)[:200]
            break
        tot["pages"] += 1
        if res.failure:
            bucket = tot["operational" if res.failure == "operational" else "semantic"]
            reason = res.reason or "unspecified"
            bucket[reason] = bucket.get(reason, 0) + 1
        if n % CHUNK == 0:
            _write(run.run_dir / STATUS.format(name=shard), {"shard": shard, "status": "RUNNING", **tot})
    rec = {
        "kind": "shard",
        "shard": shard,
        "arm": arm_id,
        "status": status,
        "why": why,
        "pod_id": pod["pod_id"],
        "pod_created_at": pod["created_at"],
        "lifetime_cap_h": cap_h,
        "page_runs_planned": len(ids),
        "started_at": _iso(started),
        "ended_at": _iso(_now()),
        **tot,
    }
    _write(run.run_dir / COLLECTION.format(shard=shard), rec)
    return rec


# -- custody-ready copies --------------------------------------------------------------------------


def arms_copy(run: H2Run) -> dict[str, Any]:
    """Copy every arm's stored rows into ``arms/<arm>/<doc>.json`` and write its manifest.

    The custody harness joins one arm output to one gold row by document id, so the names must be
    the document ids; the stored names carry the arm prefix (the ledger's page ids).
    """
    made: dict[str, Any] = {}
    for arm_dir in sorted(p for p in run.outputs.iterdir() if p.is_dir()):
        arm = arm_dir.name
        dest = run.run_dir / "arms" / arm
        dest.mkdir(parents=True, exist_ok=True)
        n = 0
        for path in sorted(arm_dir.glob(f"{arm}.*.json")):
            doc = path.name[len(arm) + 1 :]
            (dest / doc).write_bytes(path.read_bytes())
            n += 1
        manifest = dest / "manifest.json"
        _write(manifest, {"arm": arm, "pages": n, "created_at": _iso(_now())})
        made[arm] = {"pages": n, "manifest_sha256": _sha(manifest)}
    return made


# -- preflight ------------------------------------------------------------------------------------


def preflight(run: H2Run, farm: dict[str, h2_pods.PodFarm], now: datetime) -> list[str]:
    probs = h2_pods.pod_preflight(run.pods_cfg, farm, now)
    pages, page_probs = load_pages(run)
    probs += page_probs
    if not probs:
        shards = shard_pages(farm, pages)
        registered = set(h2_pods.live_shard_pods(read_pods(run.pods_cfg.pods)))
        for shard in sorted(shards):
            if shard not in registered:
                probs.append(f"shard {shard}: no pod registered")
    for marker in STOP_MARKERS:
        if (run.run_dir / marker).exists():
            probs.append(f"{marker} is in the run directory: a person removes it before a new run")
    for arm in run.arms:  # A0 is a separate step and may already have written its own rows
        arm_dir = run.outputs / arm
        if arm_dir.exists() and any(arm_dir.glob("*.json")):
            probs.append(f"outputs/{arm} already holds rows: a new run needs a new run directory")
    if (run.run_dir / SUMMARY_FILE).exists():
        probs.append(f"{SUMMARY_FILE} already exists: a new run needs a new run directory")
    return probs


def execute(run: H2Run, farm: dict[str, h2_pods.PodFarm], environ: dict[str, str]) -> int:
    now = _now()
    probs = preflight(run, farm, now)
    if probs:
        for p in probs:
            print(f"REFUSED: {p}", file=sys.stderr)
        return EXIT_REFUSED
    pages, _ = load_pages(run)
    shards = shard_pages(farm, pages)
    pods = h2_pods.live_shard_pods(read_pods(run.pods_cfg.pods))
    hosts = {
        *canary.HOSTED_HOSTS,
        *(canary.pod_endpoint(canary.arms_table()[h2_pods.parse_shard_id(s)[0]], p["pod_id"])
          .split("/")[2] for s, p in pods.items()),
    }
    os.environ["AKC_BENCHMARK_ENDPOINT_ALLOWLIST"] = ",".join(sorted(hosts))
    os.environ[canary.runner.ENV_NAME] = RTR12_ENVELOPE_ID
    run.run_dir.mkdir(parents=True, exist_ok=True)
    started = _now()
    _write(run.run_dir / "run.json", {"run_id": run.run_id, "started_at": _iso(started),
                                      "arms": list(run.arms), "shards": sorted(shards),
                                      "pages": len(pages)})  # fmt: skip
    print(
        f"RTR-12 run {run.run_id}: {len(run.arms)} arms, {len(shards)} pods, {len(pages)} page-runs."
        f" Graceful stop: create {run.run_dir / STOP_FILE}",
        flush=True,
    )
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}

    def call(name: str, fn: Callable[[], dict[str, Any]]) -> None:
        try:
            results[name] = fn()
        except BaseException as exc:  # noqa: BLE001 - one arm failing never kills the others
            errors[name] = f"{type(exc).__name__}: {exc}"[:300]

    with ThreadPoolExecutor(max_workers=len(run.arms) + 4) as pool:
        futures = []
        for arm in run.arms:
            if arm in h2_plan.POD_ARMS:
                for shard in sorted(s for s in shards if s.startswith(arm + "-p")):
                    futures.append(
                        pool.submit(call, shard, lambda s=shard: run_shard(run, s, farm, shards[s]))
                    )
            else:
                futures.append(
                    pool.submit(
                        call,
                        arm,
                        lambda a=arm: run_hosted_arm(run, a, pages),
                    )
                )
        while not all(f.done() for f in futures):
            wait(futures, timeout=1)
    copies = arms_copy(run)
    ledger = Ledger(run.pods_cfg.ledger, RTR12_ENVELOPE_ID, run.pods_cfg.cap_usd)
    summary = {
        "run_id": run.run_id,
        "started_at": _iso(started),
        "ended_at": _iso(_now()),
        "page_runs_per_arm": len(pages),
        "arms": {k: v.get("status") for k, v in results.items()},
        "errors": errors,
        "committed_usd": ledger.committed(),
        "open_reservations": ledger.open_refs(),
        "custody_arms": copies,
        "manifest_sha256": json.loads(run.manifest.read_text("utf-8"))["manifest_sha256"],
    }
    completed = all(v == "COMPLETED" for v in summary["arms"].values())
    if not completed:
        summary["note"] = "at least one arm or shard did not complete; see its collection file"
    _write(run.run_dir / SUMMARY_FILE, summary)
    print(json.dumps({k: summary[k] for k in ("run_id", "arms", "committed_usd", "errors")},
                     indent=1))  # fmt: skip
    return EXIT_OK if not errors and completed else EXIT_STOPPED


def status(run: H2Run) -> int:
    rows = read_pods(run.pods_cfg.pods)
    live = h2_pods.live_shard_pods(rows)
    ledger = Ledger(run.pods_cfg.ledger, RTR12_ENVELOPE_ID, run.pods_cfg.cap_usd)
    out = {
        "run_id": run.run_id,
        "shards": {s: r["pod_id"] for s, r in sorted(live.items())},
        "collections": sorted(p.name for p in run.run_dir.glob("collection.*.json")),
        "statuses": sorted(p.name for p in run.run_dir.glob("status.*.json")),
        "summary": (run.run_dir / SUMMARY_FILE).exists(),
        "committed_usd": ledger.committed(),
        "open_reservations": ledger.open_refs(),
        "stop": stop_requested(run),
    }
    print(json.dumps(out, indent=1))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=["preflight", "run", "status", "teardown"])
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--execute", action="store_true", help="spend money (hosted arms); pods bill anyway")
    a = ap.parse_args(argv)
    try:
        run = load_run(a.config)
        farm = h2_pods.load_farm_table(run.pods_cfg.farm, run.pods_cfg.farm_sha256)
        if a.cmd == "preflight":
            probs = preflight(run, farm, _now())
            pages, _ = load_pages(run)
            print(json.dumps({"ok": not probs, "problems": probs, "pages": len(pages)}, indent=1))
            return EXIT_OK if not probs else EXIT_REFUSED
        if a.cmd == "status":
            return status(run)
        if a.cmd == "teardown":
            due = h2_pods.teardown_due(run.run_dir, farm, read_pods(run.pods_cfg.pods), _now(),
                                       run.run_id)  # fmt: skip
            print(json.dumps({"due": due}, indent=1))
            return EXIT_OK
        if not a.execute:
            print(
                json.dumps(
                    {
                        "mode": "PLAN_ONLY",
                        "note": "pass --execute to call providers; pods bill from creation either way",
                        "arms": list(run.arms),
                        "problems": preflight(run, farm, _now()),
                    },
                    indent=1,
                )
            )
            return EXIT_OK if not preflight(run, farm, _now()) else EXIT_REFUSED
        return execute(run, farm, dict(os.environ))
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except BudgetExceeded as exc:
        print(f"BUDGET: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_BUDGET


if __name__ == "__main__":
    raise SystemExit(main())
