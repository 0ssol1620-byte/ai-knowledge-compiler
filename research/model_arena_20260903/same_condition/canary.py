"""RTR-10 canary orchestrator: the first paid Arena run, hard cap USD 20 (WO-RTR-10-PREP).

One ledger, one envelope, every arm of P2 (dev2: 60 source pages R + their 60 ``scan_poor`` copies H
= 120 page-runs per arm). It drives the reviewed ``runner.execute`` once per chunk of pages and
adds only what a multi-arm paid run needs around it:

* fail-closed PREFLIGHT (cap, envelope, manifest pins, page set, env NAMES, pods vs the pod ledger);
* money in integer micro-dollars in one hash-chained ledger, pods reserved at their lifetime cap
  when they are registered (``pod-add``), settled from the provider's billing (``pod-settle``);
* per-arm stop tests on the first 30 page-runs (> 25 % operational failures, an unrecordable pin,
  measured cost per page > 3x plan) and a pod lifetime check between chunks. A stopped arm is
  reported; nothing is retried, substituted or resumed by itself;
* a ``collection.<arm>.json`` record per arm (pins, counts, USD, measured tokens, hashes). NO
  scoring happens here and no gold is read: arm receipts are built offline, afterwards, for free.

    py -3.13 run_canary.py plan   --config C              # DRY RUN: no network, no spend (default)
    py -3.13 run_canary.py pod-add --config C --arm mineru --pod-id ID --hourly-usd 0.59
    py -3.13 run_canary.py pod-inventory --config C --ids ID1,ID2   # ids from list-pods ('none')
    py -3.13 run_canary.py run    --config C --execute     # spends; refuses without --execute
    py -3.13 run_canary.py pod-settle --config C --pod-id ID --usd BILLED
    py -3.13 run_canary.py status --config C

Credential VALUES are never read here: the adapters read them through ``benchmark.runners.base``
and this module checks only that a name is present. No value is printed, logged or stored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from benchmark.runners import claude_cli_headless, gemini_api, mistral_ocr, ovis_ocr3, vlm
from benchmark.runners.base import RunnerUnavailable

from . import adapters, cost_plan, credscan, runner
from .ledger import BudgetExceeded, Ledger, SettlementExceeded, micro_to_usd, usd_to_micro

CANARY_ID = "RTR-10"
ENVELOPE_ID = "ARENA-SC1-P2-RTR10"
BENCHMARK_ID = "SC-1-P2-DEV2"
PHASE = "P2"
CAP_MICRO = 20_000_000  # USD 20, the founder-confirmed hard cap of the first canary
MANIFEST_FILE_SHA256 = "bcdfbc87f5c3bba71fe7f79ad051c480560cc37ca89e1a42671234854b92c324"
MANIFEST_DIGEST = "sha256:c7c109cd0c33e65db9b4940322af72404b1b88eb4ee1f481fd3dfc6a60d9502b"
N_SOURCE = 60
READER_V1_SHA256 = "sha256:ad0426213092ae4ce1e00796c07204524442db2f1310995ea4c01ed52d98d8e3"
FIRST_N, CHUNK = 30, 15  # stop-test window; later chunks only exist to check pod lifetimes
PIN_PROBE = 2  # the first chunk: a wrong served model id is seen after 2 paid pages, not 30
NON200 = "provider returned a non-200 HTTP status"  # base.external_exchange
SIGNAL_MARKER = "STOPPED_BY_SIGNAL"  # a re-run refuses until the founder removes it
STOP_FILE = "STOP"  # touch it in the run dir to end every arm between pages
STOP = threading.Event()
MAX_OPERATIONAL_RATE, COST_MULTIPLE = 0.25, 3.0
POD_LIFETIME_H = 2.0  # canary lifetime cap (plan: canary 2 h, run 4 h, 6 h absolute)
POD_START_MAX_AGE_H = 0.75  # a pod older than this at start cannot finish 120 pages inside its cap
INVENTORY_MAX_AGE = timedelta(minutes=15)
A40_PRICE_KEY = "runpod-pod-a40-secure"
SNAPSHOT_ID = "ARENA-PRICE-SNAPSHOT-20261130"
GEMINI_THINKING = {"thinkingLevel": "LOW"}  # as hosted-arm-v1.yaml pinned it
GEMINI_MEDIA = "MEDIA_RESOLUTION_HIGH"
FALLBACK_SCHEMA = {
    "gemini_4_hydrogen": "gemini_generate_content_v1beta",
    "ovisocr3": "openai_chat_completions",
}
_ID = re.compile(r"[a-z0-9]{6,40}")
EXIT_OK, EXIT_REFUSED, EXIT_BUDGET, EXIT_STOPPED, EXIT_SCAN = 0, 2, 3, 4, 5


@dataclass(frozen=True)
class Arm:
    rid: str  # registry id (adapters.ARMS key)
    kind: str  # hosted_api | subscription | self_hosted
    model_id: str
    revision: str
    api_version: str | None
    runtime_version: str
    env: tuple[str, ...]  # credential NAMES this arm needs (never values)
    plan_usd: float  # planned USD per page (the stop-test base); 0 for the subscription arm
    upper_usd: float  # worst-case USD per page reserved before every call
    register_id: str
    endpoint: str | None = None  # hosted arms; pods build theirs from the pod id
    image_digest: str | None = None
    port: int = 0
    path: str = ""


def _sync_gemini(snap: dict[str, Any], tokens_in: int, tokens_out: int) -> float:
    r = cost_plan.row(snap, "gemini-4-hydrogen")
    return float(tokens_in * r["input_usd"] + tokens_out * r["output_usd"]) / 1e6


def arms_table() -> dict[str, Arm]:
    snap, _ = cost_plan.load()
    a = snap["planning_assumptions"]
    gem_plan = _sync_gemini(
        snap,
        a["token_arm_input_tokens_per_page_run"],
        a["token_arm_output_tokens_per_page_run"],
    )
    gem_upper = (
        math.ceil(_sync_gemini(snap, 2500, 8192) * 1e6) / 1e6
    )  # max_output 8192 incl. thinking
    mistral = cost_plan.row(snap, "mistral-ocr-4-1")["usd"] / 1000
    t = (
        Arm(
            "mistral_ocr_4", "hosted_api", "mistral-ocr-4-1", "mistral-ocr-4-1", "v1",
            "hosted", ("MISTRAL_API_KEY",), mistral, 0.005, "hosted_mistral_ocr",
            endpoint="https://api.mistral.ai/v1/ocr",
        ),
        Arm(
            "gemini_4_hydrogen", "hosted_api", "gemini-4-hydrogen", "gemini-4-hydrogen", "v1beta",
            "hosted", ("GEMINI_API_KEY",), round(gem_plan, 6), gem_upper, "hosted_google_gemini",
            endpoint=f"{gemini_api.API_BASE}/models/gemini-4-hydrogen:generateContent",
        ),
        Arm(
            "claude_cli_subscription", "subscription", "claude-sonnet-5-5", "claude-sonnet-5-5",
            None, "claude-code-cli", (), 0.0, 0.0, "hosted_anthropic_claude",
        ),
        Arm(
            "mineru", "self_hosted", "opendatalab/PDF-Extract-Kit-1.0",
            "ed6b654c018d742e65a17671e379c5e6ecc87ec9", None, "per-image",
            ("AKC_BENCHMARK_PROVIDER_TOKEN",), 0.00235, 0.0071, "model_mineru_pipeline",
            image_digest="sha256:e89143bcc86d7dc0b2c9e105cf01c0fed85b7801299d2eecb7adc3414f2f615b",
            port=8080, path="/parse",
        ),
        Arm(
            "mineru_vlm", "self_hosted", "opendatalab/MinerU2.5-Pro-2605-1.2B",
            "bff20d4ae2bf202df9f45284b4d43681555a97ed", None, "per-image",
            ("AKC_BENCHMARK_PROVIDER_TOKEN",), 0.00541, 0.0163, "model_mineru_vlm",
            image_digest="sha256:00a88750fca76b492ac84cea4e95ae30afb96fe4af041ae7219af6a317debdba",
            port=8080, path="/parse",
        ),
        Arm(
            "ovisocr3", "self_hosted", "ATH-MaaS/OvisOCR3",
            "5b252386ba615bd464a5a26597560eaba87dae5c", None, "per-image",
            ("AKC_BENCHMARK_PROVIDER_TOKEN",), 0.00078, 0.0024, "model_ovisocr3",
            image_digest="sha256:e1668bce9790a4b86682f8fcc99678153a13e12dc70e05348d8e239ffa474b05",
            port=8000, path="/v1/chat/completions",
        ),
    )  # fmt: skip
    return {x.rid: x for x in t}


ARM_ORDER = tuple(arms_table())
HOSTED_HOSTS = ("api.mistral.ai", "generativelanguage.googleapis.com", "api.anthropic.com")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Config:
    path: Path
    envelope: Path
    ledger: Path
    pods: Path
    profile_dir: Path
    manifest: Path
    run_dir: Path
    arms: tuple[str, ...]

    @property
    def outputs(self) -> Path:
        return self.run_dir / "outputs"


def load_config(path: Path) -> Config:
    doc = json.loads(path.read_text(encoding="utf-8"))
    need = ("envelope", "ledger", "pods", "profile_dir", "manifest", "run_dir", "arms")
    miss = [k for k in need if k not in doc]
    if miss or doc.get("canary_id") != CANARY_ID or doc.get("envelope_id") != ENVELOPE_ID:
        raise runner.Refused(f"config: missing {miss or ''} or wrong canary/envelope id")
    if usd_to_micro(doc.get("cap_usd"), what="config.cap_usd") != CAP_MICRO:
        raise runner.Refused("config.cap_usd is not 20: this canary is hard-capped at USD 20")
    unknown = [a for a in doc["arms"] if a not in ARM_ORDER]
    if unknown or not doc["arms"] or len(set(doc["arms"])) != len(doc["arms"]):
        raise runner.Refused(f"config.arms: unknown or duplicate arm {unknown}")
    p = {k: Path(doc[k]) for k in need if k != "arms"}
    return Config(path, arms=tuple(doc["arms"]), **p)


# -- pages --------------------------------------------------------------------------------------


def load_pages(cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """The 120 page-runs (60 R source pages + their 60 H copies), checked against the pinned
    manifest. Returns (pages, problems); a problem makes the run refuse."""
    probs: list[str] = []
    raw = cfg.manifest.read_bytes() if cfg.manifest.is_file() else b""
    if hashlib.sha256(raw).hexdigest() != MANIFEST_FILE_SHA256:
        return [], ["manifest file sha256 differs from the pinned digest (or the file is missing)"]
    man = json.loads(raw)
    if man.get("manifest_sha256") != MANIFEST_DIGEST or len(man.get("documents", [])) != N_SOURCE:
        return [], ["manifest content digest or document count differs from the pin"]
    rec_path = cfg.profile_dir / "records.jsonl"
    if not rec_path.is_file():
        return [], ["degraded profile records.jsonl is missing (run benchmark.screen.degrade)"]
    recs = [json.loads(x) for x in rec_path.read_text("utf-8").splitlines() if x.strip()]
    want = {d["doc_id"]: d["source_sha256"] for d in man["documents"]}
    src = {r["doc_id"]: r for r in recs if "derived_from" not in r}
    if {k: v["source_sha256"] for k, v in src.items()} != want:
        probs.append("profile source pages differ from the manifest's documents")
    der = [r for r in recs if "derived_from" in r]
    by_sha = {r["source_sha256"]: r["doc_id"] for r in src.values()}
    if len(der) != N_SOURCE or {r["derived_from"] for r in der} != set(by_sha):
        probs.append("profile must hold exactly one scan_poor copy of each source page")
    if any(r.get("degradation", {}).get("level") != "scan_poor" for r in der):
        probs.append("a derived page is not scan_poor")
    if probs:
        return [], probs
    pages: list[dict[str, Any]] = []
    for r in sorted(recs, key=lambda x: x["doc_id"]):  # source and copy of one page stay adjacent
        data = (cfg.profile_dir / "corpus" / r["doc_id"]).read_bytes()
        if _sha(data) != r["source_sha256"]:
            return [], [f"{r['doc_id']}: bytes differ from the record"]
        pages.append(
            {
                "doc_id": r["doc_id"],
                "stratum": "H" if "derived_from" in r else "R",
                "sha256": r["source_sha256"].removeprefix("sha256:"),
            }
        )
    return pages, []


def page_ref(arm: str, doc_id: str) -> str:
    """Ledger refs are the plan's page ids: arm-prefixed, so concurrent arms never collide."""
    return f"{arm}.{doc_id}"


# -- plans --------------------------------------------------------------------------------------


def shared_pins() -> dict[str, Any]:
    """Pins that are really common to every arm: how the answer is normalised and read."""
    from benchmark.screen import critical_fields  # the frozen reader, as the S4 recipe pins it

    reader = _sha(Path(critical_fields.__file__).read_bytes())
    if reader != READER_V1_SHA256:
        raise runner.Refused(
            "critical_fields.py is not reader v1: the evaluator pin would be false"
        )
    return {
        "normaliser": {"id": "normalise_v2+arms", "sha256": adapters.normaliser_pin()},
        "evaluator": {"id": "reader-v1", "revision": "critical_fields.py", "sha256": reader},
    }


def runner_config(arm: Arm) -> dict[str, Any]:
    """The pinned config the arm's OWN runner records and sends (raises when the runner refuses
    the pin: an alias, an id not on its reviewed list, a missing gemini bound)."""
    if arm.rid == "mistral_ocr_4":
        return mistral_ocr.config(model=arm.model_id)
    if arm.rid == "gemini_4_hydrogen":
        return gemini_api.config(
            model=arm.model_id,
            thinking_config=GEMINI_THINKING,
            media_resolution=GEMINI_MEDIA,
            endpoint=arm.endpoint,
        )
    if arm.rid == "claude_cli_subscription":
        return claude_cli_headless.config(model=arm.model_id)
    if arm.rid == "ovisocr3":
        return ovis_ocr3.config(revision=arm.revision)
    # C0 / C3: the AKC external page-server protocol. The PC sends the PDF bytes and the case id;
    # the pod's own pipeline parses it: no PC-side render, no prompt, no sampling or token bound.
    # (A test compares this declaration with the request the adapter really builds.)
    return {
        "provider": arm.rid,
        "protocol": "akc_external_runner_1.0",
        "input_mode": "native_pdf",
        "prompt": None,
        "generation": None,
    }


def _int_if_whole(value: Any) -> Any:
    return int(value) if isinstance(value, float) and value.is_integer() else value


def arm_conditions(arm: Arm) -> dict[str, Any]:
    """The conditions this arm really runs under, taken from its runner's own config: input
    mode, prompt hash or ``none``, schema, decoding and token cap. Never one block for all."""
    conf = runner_config(arm)
    native = conf.get("input_mode") == "native_pdf"
    gen = conf.get("generation") or {}
    text = conf.get("prompt")
    protocol = conf.get("protocol") or conf.get("transport") or FALLBACK_SCHEMA[arm.rid]
    cond: dict[str, Any] = {
        "input_mode": "native_pdf" if native else "page_image_png",
        "prompt": (
            {"id": "none", "sha256": _sha(b"none")}
            if text is None
            else {"id": f"{arm.rid}.prompt", "sha256": _sha(text.encode())}
        ),
        "schema": {"id": protocol, "sha256": _sha(protocol.encode())},
        "decoding": {
            "temperature": _int_if_whole(gen.get("temperature")),
            "max_output_tokens": gen.get("maxOutputTokens", gen.get("max_tokens")),
            "seed": None,
        },
    }
    if not native:
        settings = vlm.render_settings()
        cond["render"] = {
            "dpi": round(72 * settings["render_scale"]),
            "format": "png",
            "spec_sha256": _sha(json.dumps(settings, sort_keys=True).encode()),
        }
    return cond


def pin_record(arm: Arm) -> dict[str, Any]:
    """Everything one arm's receipt must pin, as that arm ran it."""
    conf = runner_config(arm)
    rec: dict[str, Any] = {
        "model_id": arm.model_id,
        "revision": arm.revision,
        "image_digest": arm.image_digest,
        **arm_conditions(arm),
        **shared_pins(),
        "price_snapshot": {"id": SNAPSHOT_ID, "sha256": cost_plan.load()[1]},
        "runner_config": conf,
        "runner_config_sha256": vlm.config_sha256(conf),
    }
    if conf.get("system_prompt"):
        rec["system_prompt_sha256"] = _sha(conf["system_prompt"].encode())
    return rec


def pod_endpoint(arm: Arm, pod_id: str) -> str:
    return f"https://{pod_id}-{arm.port}.proxy.runpod.net{arm.path}"


def build_plan(
    arm: Arm,
    cfg: Config,
    pages: list[dict[str, Any]],
    ids: list[str],
    pod: dict[str, Any] | None,
) -> dict[str, Any]:
    _, snap_sha = cost_plan.load()
    free = arm.kind == "subscription"
    axis = {"verdict": "review_required", "register_entry_id": arm.register_id}
    by_ref = {page_ref(arm.rid, p["doc_id"]): p for p in pages}
    own = arm_conditions(arm)
    plan: dict[str, Any] = {
        "envelope_id": ENVELOPE_ID,
        "benchmark_id": BENCHMARK_ID,
        "phase": PHASE,
        "candidate": {
            "registry_id": arm.rid,
            "provider_kind": arm.kind,
            "model_id": arm.model_id,
            "revision": arm.revision,
            "api_version": arm.api_version,
            "runtime": {"version": arm.runtime_version, "image_digest": arm.image_digest},
            "licences": {k: axis for k in ("code", "weights", "dataset", "hosted")},
        },
        "conditions": {
            **own,
            **shared_pins(),
            "price_snapshot": {
                "id": SNAPSHOT_ID,
                "sha256": snap_sha,
                "captured_at": "2026-11-30T00:00:00Z",
                "basis": "unpriced_subscription" if free else "priced",
            },
        },
        "corpus": {
            "manifest_sha256": MANIFEST_DIGEST,
            "split": "dev",
            "holdout_state": "not_applicable",
        },
        "page_ids": ids,
        "per_page_usd_upper": arm.upper_usd,
        "corpus_root": str(cfg.profile_dir / "corpus"),
        "cases": {
            i: {
                "page_index": 0,
                "source": {
                    "path": by_ref[i]["doc_id"],
                    "sha256": by_ref[i]["sha256"],
                    "content_type": "application/pdf",
                    "filename": by_ref[i]["doc_id"],
                },
            }
            for i in ids
        },
        "allow_network": True,
        "outputs_dir": str(cfg.outputs),
    }
    if not free:
        plan["endpoint"] = arm.endpoint if pod is None else pod["endpoint"]
    if arm.kind == "self_hosted":
        plan["pod_price_key"] = A40_PRICE_KEY
    if arm.rid == "gemini_4_hydrogen":  # as hosted-arm-v1.yaml pinned it
        plan.update(thinking_config=GEMINI_THINKING, media_resolution=GEMINI_MEDIA)
    return plan


# -- pod ledger ---------------------------------------------------------------------------------


def read_pods(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text("utf-8").splitlines() if x.strip()]


def _append_pod(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def live_pods(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    settled = {r["pod_id"] for r in rows if r["kind"] == "settled"}
    return {r["pod_id"]: r for r in rows if r["kind"] == "pod" and r["pod_id"] not in settled}


def pod_reserve_usd(hourly: float) -> float:
    return round(hourly * POD_LIFETIME_H * 1e6) / 1e6  # prices have at most 4 decimals


def a40_hourly() -> float:
    return float(cost_plan.row(cost_plan.load()[0], A40_PRICE_KEY)["usd"])


def pod_add(cfg: Config, arm_id: str, pod_id: str, hourly: float, now: datetime) -> dict[str, Any]:
    arm = arms_table().get(arm_id)
    if arm is None or arm.kind != "self_hosted":
        raise runner.Refused("pod-add: not a pod arm")
    if not _ID.fullmatch(pod_id):
        raise runner.Refused("pod-add: pod id is not a plain RunPod id")
    if hourly != a40_hourly():
        raise runner.Refused("pod-add: hourly price differs from the snapshot; restate the price")
    rows = read_pods(cfg.pods)
    if any(r["kind"] == "pod" and (r["pod_id"] == pod_id or r["arm"] == arm_id) for r in rows):
        raise runner.Refused("pod-add: this pod or this arm already has a ledger row")
    ledger = Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO))
    ledger.reserve(f"pod:{pod_id}", pod_reserve_usd(hourly))  # BudgetExceeded refuses at the cap
    row = {
        "kind": "pod", "pod_id": pod_id, "arm": arm_id, "hourly_usd": hourly,
        "lifetime_cap_h": POD_LIFETIME_H, "created_at": _iso(now),
        "endpoint": pod_endpoint(arm, pod_id), "reserved_usd": pod_reserve_usd(hourly),
    }  # fmt: skip
    _append_pod(cfg.pods, row)
    return row


def pod_inventory(cfg: Config, ids: list[str], now: datetime) -> dict[str, Any]:
    known = {r["pod_id"] for r in read_pods(cfg.pods) if r["kind"] == "pod"}
    stray = [i for i in ids if i not in known]
    if stray:
        raise runner.Refused(f"pod-inventory: pods without a ledger row exist: {stray}")
    row = {"kind": "inventory", "ids": sorted(ids), "at": _iso(now)}
    _append_pod(cfg.pods, row)
    return row


def pod_settle(cfg: Config, pod_id: str, usd: float, now: datetime) -> dict[str, Any]:
    if pod_id not in live_pods(read_pods(cfg.pods)):
        raise runner.Refused("pod-settle: no unsettled pod with this id")
    Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO)).settle(f"pod:{pod_id}", usd)
    row = {"kind": "settled", "pod_id": pod_id, "billed_usd": usd, "at": _iso(now)}
    _append_pod(cfg.pods, row)
    return row


# -- preflight ----------------------------------------------------------------------------------


def upper_bound_micro(cfg: Config, pods_registered: set[str]) -> tuple[int, dict[str, Any]]:
    """Worst case of the whole run in micro-dollars: every arm's page reservations, plus the
    lifetime-cap reservation of each pod arm not yet registered (registered ones are already in
    the ledger). Returns (total, per-arm breakdown)."""
    table, per = arms_table(), {}
    total = 0
    for rid in cfg.arms:
        arm = table[rid]
        pages = 2 * N_SOURCE
        page_micro = pages * usd_to_micro(arm.upper_usd, what="upper") if arm.upper_usd else 0
        pod_micro = 0
        if arm.kind == "self_hosted" and rid not in pods_registered:
            pod_micro = usd_to_micro(pod_reserve_usd(a40_hourly()), what="pod")
        per[rid] = {
            "page_runs": pages,
            "plan_usd_per_page": arm.plan_usd,
            "reserve_usd_per_page": arm.upper_usd,
            "pages_upper_usd": micro_to_usd(page_micro),
            "pod_lifetime_reserve_usd": micro_to_usd(pod_micro),
        }
        total += page_micro + pod_micro
    return total, per


def envelope_problems(cfg: Config, now: datetime) -> list[str]:
    """The envelope is read again before every chunk: editing it mid-run cannot raise the cap."""
    probs: list[str] = []
    try:
        env = json.loads(cfg.envelope.read_text("utf-8"))
        if usd_to_micro(env["cap_usd"], what="envelope.cap_usd") != CAP_MICRO:
            probs.append("envelope cap_usd is not 20")
        if env["envelope_id"] != ENVELOPE_ID or env["benchmark_id"] != BENCHMARK_ID:
            probs.append("envelope id or benchmark id differs from the canary's")
        if PHASE not in env["phases"]:
            probs.append("envelope does not cover phase P2")
        if _utc(env["expires_at"]) <= now:
            probs.append("envelope expired")
    except (OSError, KeyError, ValueError, BudgetExceeded) as exc:
        probs.append(f"envelope unreadable or incomplete ({type(exc).__name__})")
    return probs


def preflight(
    cfg: Config, environ: dict[str, str] | os._Environ[str], now: datetime
) -> tuple[list[str], dict[str, Any]]:
    """Every blocker at once (never the first only), and the facts for the plan printout."""
    probs: list[str] = []
    table = arms_table()
    # 1. cap / envelope / ledger
    probs += envelope_problems(cfg, now)
    committed = 0
    try:
        committed = Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO)).committed_micro()
    except (BudgetExceeded, ValueError, OSError) as exc:
        probs.append(f"ledger refuses to load ({type(exc).__name__}): {exc}")
    # 2. pages
    pages, page_probs = load_pages(cfg)
    probs += page_probs
    # pins and plans: each arm's runner must accept its own pin, and the plan must validate,
    # BEFORE the first paid call (a pin mismatch must not need 30 paid pages to be noticed)
    for rid in cfg.arms:
        try:
            arm_conditions(table[rid])
            pin_record(table[rid])
            if pages:
                ids = [page_ref(rid, pages[0]["doc_id"])]
                probs += [
                    f"{rid}: {e}"
                    for e in runner.plan_errors(build_plan(table[rid], cfg, pages, ids, None))
                ]
        except (RunnerUnavailable, ValueError, KeyError, runner.Refused) as exc:
            probs.append(f"{rid}: pin refused by its runner ({type(exc).__name__}: {exc})")
    # leftovers of an earlier attempt: outputs are write-once, reservations are never reused
    for marker in (SIGNAL_MARKER, STOP_FILE):
        if (cfg.run_dir / marker).exists():
            probs.append(f"{marker} exists in the run dir: the founder removes it first")
    for old in (*cfg.run_dir.glob("collection.*.json"), *cfg.run_dir.glob("status.*.json")):
        probs.append(
            f"{old.name} exists in the run dir: it would be overwritten, use a new run dir"
        )
    if (cfg.run_dir / "RUN_SUMMARY.json").exists():
        probs.append(
            "RUN_SUMMARY.json exists in the run dir: it would be overwritten, use a new run dir"
        )
    for rid in cfg.arms:
        if any((cfg.outputs / rid).glob("*.json")):
            probs.append(
                f"outputs/{rid} is not empty: raw outputs are write-once, use a new run dir"
            )
    try:
        stale = [
            r for r in Ledger(cfg.ledger, ENVELOPE_ID, 20).open_refs() if not r.startswith("pod:")
        ]
    except (BudgetExceeded, ValueError, OSError):
        stale = []
    probs += [f"open reservation for {r}: release it by hand before a new run" for r in stale]
    # 3. env names (never values)
    names = {n for a in cfg.arms for n in table[a].env}
    probs += [
        f"env name {n} is not set in this process"
        for n in sorted(names)
        if not environ.get(n, "").strip()
    ]
    if "claude_cli_subscription" in cfg.arms:
        if environ.get("ANTHROPIC_API_KEY") or environ.get("ANTHROPIC_AUTH_TOKEN"):
            probs.append(
                "ANTHROPIC_API_KEY/AUTH_TOKEN is set: the subscription arm must not see it"
            )
        if claude_cli_headless.find_executable() is None:
            probs.append("claude CLI not found on PATH")
    # 4. pods
    rows = read_pods(cfg.pods)
    live = live_pods(rows)
    by_arm = {r["arm"]: r for r in live.values()}
    registered = {a for a in cfg.arms if a in by_arm}
    for rid in cfg.arms:
        if table[rid].kind != "self_hosted":
            continue
        r = by_arm.get(rid)
        if r is None:
            probs.append(f"pod arm {rid}: no pod registered (pod-add writes its ledger row)")
            continue
        age = (now - _utc(r["created_at"])).total_seconds() / 3600
        if age > POD_START_MAX_AGE_H:
            probs.append(f"pod {r['pod_id']} is {age:.2f} h old: too old to finish inside its cap")
        if r["hourly_usd"] != a40_hourly():
            probs.append(f"pod {r['pod_id']} hourly price differs from the snapshot")
        if r["endpoint"] != pod_endpoint(table[rid], r["pod_id"]):
            probs.append(f"pod {r['pod_id']} endpoint is not the recomputed RunPod proxy URL")
    inv = [r for r in rows if r["kind"] == "inventory"]
    if any(table[a].kind == "self_hosted" for a in cfg.arms):
        if not inv or now - _utc(inv[-1]["at"]) > INVENTORY_MAX_AGE:
            probs.append("no list-pods inventory recorded in the last 15 minutes (pod-inventory)")
        else:
            stray = [i for i in inv[-1]["ids"] if i not in live]
            if stray:
                probs.append(f"pods exist without a live ledger row: {stray}")
    # 5. money
    total, per = upper_bound_micro(cfg, registered)
    if committed + total > CAP_MICRO:
        probs.append("committed + worst case of this run exceeds the USD 20 cap")
    facts = {
        "pages": len(pages),
        "arms": per,
        "committed_usd": micro_to_usd(committed),
        "total_worst_case_usd": micro_to_usd(total),
        "cap_usd": micro_to_usd(CAP_MICRO),
        "headroom_usd": micro_to_usd(CAP_MICRO - committed - total),
    }
    return probs, facts


# -- running ------------------------------------------------------------------------------------


def _measured(arm_dir: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"rows": 0, "input_tokens": 0, "output_tokens": 0, "equivalent_usd": 0.0}
    if not arm_dir.is_dir():
        return out
    for f in sorted(arm_dir.glob("*.json")):
        row = json.loads(f.read_bytes())
        u = adapters._raw_usage(row)
        out["rows"] += 1
        out["input_tokens"] += adapters._count(u, "input_tokens", "promptTokenCount")
        out["output_tokens"] += adapters._count(
            u, "output_tokens", "candidatesTokenCount", "thoughtsTokenCount"
        )
        out["equivalent_usd"] += float(row.get("subscription_cli_equivalent", {}).get("usd", 0.0))
    out["equivalent_usd"] = round(out["equivalent_usd"], 9)
    return out


def _manifest(arm_dir: Path) -> str | None:
    files = sorted(arm_dir.glob("*.json")) if arm_dir.is_dir() else []
    if not files:
        return None
    body = "".join(f"{f.stem} {hashlib.sha256(f.read_bytes()).hexdigest()}\n" for f in files)
    return _sha(body.encode())


def _code_sha() -> str:
    """sha256 of this file; the run's git head is recorded by the lead beside the receipts."""
    return _sha(Path(__file__).read_bytes())


def stop_reason(arm: Arm, tot: dict[str, Any], *, pin_only: bool = False) -> str | None:
    """Why this arm must stop, or None. A pin that cannot be recorded stops it at once (after
    the probe chunk); the 25 percent and 3x tests need the plan's first 30 page-runs."""
    n = tot["pages"]
    if n == 0:
        return None
    if "served_model_differs" in tot["semantic"] or "served_model_differs" in tot["operational"]:
        return "a pin cannot be recorded: the served model id differs from the pinned one"
    if pin_only:
        return None
    ops = sum(tot["operational"].values())
    if ops / n > MAX_OPERATIONAL_RATE:
        return f"operational failures {ops}/{n} exceed {MAX_OPERATIONAL_RATE:.0%}"
    if arm.plan_usd > 0 and tot["usd"] / n > COST_MULTIPLE * arm.plan_usd:
        return (
            f"measured USD {tot['usd'] / n:.6f}/page exceeds {COST_MULTIPLE:g}x plan {arm.plan_usd}"
        )
    return None


class PodNon200(RuntimeError):
    """A pod answered non-200 twice for one page: the arm stops with this reason."""


class _RetryOnce:
    """Pod arms only: one non-200 is retried once (inside the page's own reservation); a second
    one stops the arm. Everything else, including a slow page, is left to the runner."""

    def __init__(self, inner: Any, counter: dict[str, int]) -> None:
        self.inner, self.counter = inner, counter

    def run(self, page_id: str) -> runner.PageResult:
        try:
            return self.inner.run(page_id)  # type: ignore[no-any-return]
        except RunnerUnavailable as exc:
            if str(exc) != NON200:
                raise
        self.counter["retries"] += 1
        try:
            return self.inner.run(page_id)  # type: ignore[no-any-return]
        except RunnerUnavailable as exc:
            if str(exc) != NON200:
                raise
            raise PodNon200("a pod answered non-200 twice for one page") from exc


def _stop_requested(cfg: Config) -> bool:
    return STOP.is_set() or (cfg.run_dir / STOP_FILE).exists()


def chunks_of(ids: list[str]) -> list[list[str]]:
    """Probe chunk (pins), then up to the plan's first 30, then pod-lifetime-sized chunks."""
    cuts = [c for c in sorted({PIN_PROBE, FIRST_N}) if 0 < c < len(ids)]
    c = FIRST_N
    while (c := c + CHUNK) < len(ids):
        cuts.append(c)
    bounds = [0, *cuts, len(ids)]
    return [ids[i:j] for i, j in pairwise(bounds) if j > i]


def ledger_view(cfg: Config, arm_id: str, since_seq: int = 0) -> dict[str, Any]:
    """What the journal says this arm did and paid: the authority for the arm's record, also
    when the arm stopped in the middle of a chunk."""
    events = Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO)).events
    mine = [
        e
        for e in events
        if e["envelope_id"] == ENVELOPE_ID
        and e["ref"].startswith(f"{arm_id}.")
        and e["seq"] >= since_seq  # this run only: an earlier attempt is never summed in
    ]
    closed = [e for e in mine if e["event"] in ("settle", "overrun", "release")]
    done = {e["res_id"] for e in closed}
    open_micro = sum(
        e["usd_micro"] for e in mine if e["event"] == "reserve" and e["seq"] not in done
    )
    buckets: dict[str, dict[str, int]] = {"operational": {}, "semantic": {}}
    for e in closed:
        kind, _, rest = str(e.get("note", "")).partition(":")
        if e["event"] == "settle" and kind in buckets:
            reason = rest.split(";")[0] or "unspecified"
            buckets[kind][reason] = buckets[kind].get(reason, 0) + 1
    return {
        "pages_done": sum(1 for e in closed if e["event"] in ("settle", "overrun")),
        "usd_ledger": micro_to_usd(sum(e["usd_micro"] for e in closed)),
        "open_reserved_usd": micro_to_usd(open_micro),
        **buckets,
    }


def run_arm(
    arm: Arm,
    cfg: Config,
    pages: list[dict[str, Any]],
    pod: dict[str, Any] | None,
    since_seq: int = 0,
) -> dict[str, Any]:
    ids = [page_ref(arm.rid, p["doc_id"]) for p in pages]
    tot: dict[str, Any] = {"pages": 0, "usd": 0.0, "operational": {}, "semantic": {}}
    counter = {"retries": 0}
    providers = None
    if arm.kind == "self_hosted":
        providers = {arm.rid: lambda plan: _RetryOnce(adapters.FACTORIES[arm.rid](plan), counter)}
    status, why = "COMPLETED", None
    started = _now()
    for chunk in chunks_of(ids):
        if _stop_requested(cfg):
            status, why = "STOPPED_SIGNAL", "stop requested (signal or STOP file)"
            break
        if pod is not None and _now() > _utc(pod["created_at"]) + timedelta(hours=POD_LIFETIME_H):
            status, why = "STOPPED_POD_LIFETIME", "pod reached its lifetime cap; delete it"
            break
        env_probs = envelope_problems(cfg, _now())
        if env_probs:
            status, why = "STOPPED_ENVELOPE", "; ".join(env_probs)
            break
        plan = build_plan(arm, cfg, pages, chunk, pod)
        try:
            res = runner.execute(
                plan,
                cfg.envelope,
                cfg.ledger,
                providers=providers,
                stop=lambda: _stop_requested(cfg),
            )
        except runner.Stopped:
            status, why = "STOPPED_SIGNAL", "stop requested (signal or STOP file)"
            break
        except PodNon200:
            status = "STOPPED_POD_NON200"
            why = (
                "a pod answered non-200 twice for one page (token mismatch, proxy error or pod "
                "down); check its logs, then delete it"
            )
            break
        except SettlementExceeded as exc:
            status = "STOPPED_PAGE_OVER_RESERVATION"
            why = (
                "a page cost more than its per-page reservation (a slow page); the true spend "
                f"is booked, pod hours are on the pod reservation ({exc})"
            )[:300]
            break
        except BudgetExceeded as exc:
            status, why = "STOPPED_BUDGET", f"{type(exc).__name__}: the USD 20 cap refused a call"
            break
        except Exception as exc:  # an arm that cannot continue is reported, never retried
            status, why = f"STOPPED_{type(exc).__name__.upper()}", str(exc)[:200]
            break
        tot["pages"] += res["pages"]
        tot["usd"] = round(tot["usd"] + res["usd"], 9)
        for k in ("operational", "semantic"):
            for reason, n in res[k].items():
                tot[k][reason] = tot[k].get(reason, 0) + n
        reason = stop_reason(arm, tot, pin_only=tot["pages"] < min(FIRST_N, len(ids)))
        if reason:
            status, why = "STOPPED_TEST", reason
            break
        (cfg.run_dir / f"status.{arm.rid}.json").write_text(
            json.dumps({"arm": arm.rid, "status": "RUNNING", **tot}, indent=1) + "\n", "utf-8"
        )
    arm_dir = cfg.outputs / arm.rid
    rec = {
        "canary": CANARY_ID, "arm": arm.rid, "status": status, "why": why,
        "page_runs_planned": len(ids), "retries": counter["retries"],
        **ledger_view(cfg, arm.rid, since_seq),
        "plan_usd_per_page": arm.plan_usd, "measured": _measured(arm_dir),
        "raw_outputs_manifest_sha256": _manifest(arm_dir),
        "pins": pin_record(arm),
        "pod": None if pod is None else {k: pod[k] for k in ("pod_id", "created_at", "hourly_usd")},
        "manifest_digest": MANIFEST_DIGEST, "canary_py_sha256": _code_sha(),
        "started_at": _iso(started), "ended_at": _iso(_now()),
    }  # fmt: skip
    (cfg.run_dir / f"collection.{arm.rid}.json").write_text(
        json.dumps(rec, indent=1, sort_keys=True) + "\n", "utf-8"
    )
    return rec


_MARKER_DIR: list[Path] = []  # the run dir the signal handler writes its marker into


def _on_signal(signum: int, frame: Any) -> None:
    """Ctrl+C / SIGTERM / SIGBREAK: finish the calls in flight, start no new page, write the
    marker. A second signal ends the process at once; every open paid reservation then stays
    booked at its upper bound (the journal is fsynced before each call)."""
    if STOP.is_set():
        os._exit(130)
    STOP.set()
    for run_dir in _MARKER_DIR:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / SIGNAL_MARKER).write_text(
            f"{signal.Signals(signum).name} at {_iso(_now())}; no arm starts a new page; "
            "remove this file to launch again\n",
            "utf-8",
        )


def _signals() -> list[int]:
    return [s for s in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)) if s]


def execute(cfg: Config, environ: dict[str, str] | os._Environ[str]) -> int:
    now = _now()
    probs, _ = preflight(cfg, environ, now)
    if probs:
        for p in probs:
            print(f"REFUSED: {p}", file=sys.stderr)
        return EXIT_REFUSED
    pages, _ = load_pages(cfg)
    table = arms_table()
    pods = {r["arm"]: r for r in live_pods(read_pods(cfg.pods)).values()}
    hosts = {*HOSTED_HOSTS, *(urlparse(p["endpoint"]).hostname or "" for p in pods.values())}
    os.environ["AKC_BENCHMARK_ENDPOINT_ALLOWLIST"] = ",".join(sorted(hosts))  # exactly these hosts
    os.environ[runner.ENV_NAME] = ENVELOPE_ID
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    since_seq = len(Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO)).events)
    stop_path = (cfg.run_dir / STOP_FILE).as_posix()
    # Ctrl+C through _with_user_env.py kills the child at once; this is the graceful stop
    print(
        f"GRACEFUL STOP (no new page, collection files written): "
        f"py -3.13 -c \"open('{stop_path}', 'w').close()\"  | hard stop: Ctrl+C",
        flush=True,
    )
    STOP.clear()
    _MARKER_DIR[:] = [cfg.run_dir]
    saved: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in _signals():
            saved[sig] = signal.signal(sig, _on_signal)
    try:
        with ThreadPoolExecutor(max_workers=len(cfg.arms)) as pool:
            futures = {
                a: pool.submit(run_arm, table[a], cfg, pages, pods.get(a), since_seq)
                for a in cfg.arms
            }
            while not all(f.done() for f in futures.values()):
                wait(list(futures.values()), timeout=1)  # wakes the main thread for signals
            recs = {a: f.result() for a, f in futures.items()}
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)
        _MARKER_DIR.clear()
    hits = credscan.scan_tree([cfg.run_dir])
    summary = {
        "canary": CANARY_ID,
        "arms": {
            a: {k: r[k] for k in ("status", "why", "pages_done", "usd_ledger", "open_reserved_usd")}
            for a, r in recs.items()
        },
        "committed_usd": Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO)).committed(),
        "credential_scan": "FAIL" if hits else "clean",
        "next": "delete every pod, list-pods empty, pod-settle each pod from list-pod-billing",
    }
    (cfg.run_dir / "RUN_SUMMARY.json").write_text(json.dumps(summary, indent=1) + "\n", "utf-8")
    print(json.dumps(summary, indent=1))
    if hits:
        return EXIT_SCAN
    return EXIT_OK if all(r["status"] == "COMPLETED" for r in recs.values()) else EXIT_STOPPED


def plan_cmd(cfg: Config, environ: dict[str, str] | os._Environ[str]) -> int:
    probs, facts = preflight(cfg, environ, _now())
    print(json.dumps({"mode": "DRY_RUN", "network": "none", "spend": 0, **facts,
                      "blockers_for_execute": probs}, indent=2))  # fmt: skip
    return EXIT_OK


def status_cmd(cfg: Config) -> int:
    rows = read_pods(cfg.pods)
    ledger = Ledger(cfg.ledger, ENVELOPE_ID, micro_to_usd(CAP_MICRO))
    print(json.dumps({
        "committed_usd": ledger.committed(), "cap_usd": ledger.cap,
        "open_reservations": len(ledger.open_refs()),
        "unsettled_pods": sorted(live_pods(rows)),
    }, indent=2))  # fmt: skip
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "cmd", choices=["plan", "run", "pod-add", "pod-inventory", "pod-settle", "status"]
    )
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--execute", action="store_true", help="required for any spend (cmd run)")
    ap.add_argument("--arm")
    ap.add_argument("--pod-id")
    ap.add_argument("--hourly-usd", type=float)
    ap.add_argument("--ids", help="comma-separated pod ids from list-pods, or 'none'")
    ap.add_argument("--usd", type=float)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.cmd == "plan" or (a.cmd == "run" and not a.execute):
            return plan_cmd(cfg, os.environ)
        if a.cmd == "run":
            return execute(cfg, os.environ)
        if a.cmd == "pod-add":
            print(
                json.dumps(
                    pod_add(cfg, a.arm or "", a.pod_id or "", a.hourly_usd or 0.0, _now()), indent=1
                )
            )
        elif a.cmd == "pod-inventory":
            ids = [] if (a.ids or "") in ("", "none") else a.ids.split(",")
            print(json.dumps(pod_inventory(cfg, ids, _now()), indent=1))
        elif a.cmd == "pod-settle":
            print(
                json.dumps(
                    pod_settle(cfg, a.pod_id or "", a.usd if a.usd is not None else -1.0, _now()),
                    indent=1,
                )
            )
        else:
            return status_cmd(cfg)
    except runner.Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except BudgetExceeded as exc:
        print(f"BUDGET: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_BUDGET
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
