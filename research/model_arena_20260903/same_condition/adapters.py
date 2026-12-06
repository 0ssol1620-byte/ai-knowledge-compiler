"""SC-1 provider adapters (WO-RTR-8): benchmark runners behind ``runner.Provider``.

One adapter class wraps one runner entry point. It does three things and nothing else:

1. builds the page case from the plan (``plan["cases"][page_id]`` under ``plan["corpus_root"]``,
   through ``base.build_provider_payload``: path containment, size bound, sha256 check);
2. calls the runner; the runner owns the door (credential read, endpoint shape), the network
   gates (``allow_network``, host allow-list) and the exit seal, so no secret passes through
   this module and nothing here prints or serialises one;
3. turns the row into a ``PageResult``: operational vs semantic by the reason alone, and the
   actual USD from the call's recorded usage times the pinned price snapshot.

``runner.execute`` has already reserved the worst case on the prepaid ``Ledger`` before it calls
``run``, refuses at the cap, and builds an adapter only after every gate passed. A plan that
does not say ``allow_network: true`` can never reach the network, whatever else holds.

Registry ids: ``mistral_ocr_4`` (H1), ``gemini_4_hydrogen`` (H2), ``claude_sonnet_5_5`` (H3),
``mineru`` / ``mineru_vlm`` / ``ovisocr3`` (the hybrid pods C0 / C3 / C7), ``a0_incumbent``
(local CPU, no credential). Every hosted id is refused unless it is an exact pinned id.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmark.runners import anthropic_messages, base, claude_cli_headless
from benchmark.runners.base import RunnerUnavailable, build_provider_payload
from benchmark.runners.registry import EXTERNAL_RUNNERS
from benchmark.screen import normalise_v2

from .a0 import A0Provider
from .cost_plan import load as load_snapshot
from .cost_plan import row as price_row
from .outputs import OutputStore
from .runner import PROVIDERS, SUBSCRIPTION_ARMS, PageResult, Refused

# The failure reasons that say what happened to the request, not what the model wrote.
# Parity with benchmark.screen.hosted.operational is pinned by a test.
OPERATIONAL_REASONS = frozenset({"provider_unavailable_exhausted", base.CREDENTIAL_IN_RESULT})

# Normaliser v2 has profiles for the hybrid readers only. The hosted readers and A0 return
# Markdown whose tables are HTML or pipe cells: they take the ``html`` profile, through a
# provider name v2 already maps to it. The mapping is part of the receipt's normaliser pin.
ARM_NORMALISER_PROVIDER = {
    "mistral_ocr_4": "mineru",
    "gemini_4_hydrogen": "mineru",
    "claude_sonnet_5_5": "mineru",
    "claude_cli_subscription": "mineru",
    "a0_incumbent": "mineru",
    "mineru": "mineru",
    "mineru_vlm": "mineru_vlm",
    "ovisocr3": "ovis_ocr3",
}


def normaliser_pin() -> str:
    """sha256 over v2's own digest and the arm mapping: one pin for 'normaliser v2, all arms'."""
    body = json.dumps(
        {"v2": normalise_v2.MODULE_SHA256, "arms": ARM_NORMALISER_PROVIDER}, sort_keys=True
    )
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def normalise_arm(registry_id: str, text: str) -> tuple[str, int]:
    """(normalised text, residual) by normaliser v2, the same function for every arm."""
    return normalise_v2.normalise(ARM_NORMALISER_PROVIDER[registry_id], text)


def is_operational(reason: str) -> bool:
    return reason in OPERATIONAL_REASONS or reason.startswith("http_")


def _receipt(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """The row's receipt; the external (pod) protocol rows carry none."""
    found = row.get("receipt") if "failure" in row else row.get("metrics", {}).get("receipt")
    return found if isinstance(found, dict) else {}


def _raw_usage(row: Mapping[str, Any]) -> dict[str, Any]:
    """Usage the provider reported, also on a failure row that followed an HTTP 200 (a refusal
    or a cutoff is still billed): read from the stored raw bytes, never from anything else."""
    receipt = _receipt(row)
    usage = receipt.get("usage")
    if isinstance(usage, dict):
        return usage
    if receipt.get("http_status") != 200 or "raw_response_b64" not in receipt:
        return {}
    try:
        doc = json.loads(base64.b64decode(receipt["raw_response_b64"]))
    except ValueError:
        return {}
    found = None
    if isinstance(doc, dict):
        found = doc.get("usage") or doc.get("usageMetadata") or doc.get("usage_info")
    return found if isinstance(found, dict) else {}


def _count(usage: Mapping[str, Any], *names: str) -> int:
    return sum(v for n in names if type(v := usage.get(n)) is int and v >= 0)


@dataclass(frozen=True)
class Arm:
    runner: str  # a key of EXTERNAL_RUNNERS, or "anthropic_messages"
    price: str | None  # key of a snapshot row; pods price by hour from plan["pod_price_key"]
    kind: str  # "pages" | "tokens" | "pod" | "subscription" (never billed: list-price equivalent)


ARMS: dict[str, Arm] = {
    "mistral_ocr_4": Arm("mistral_ocr_4", "mistral-ocr-4-1", "pages"),
    "gemini_4_hydrogen": Arm("gemini_api", "gemini-4-hydrogen", "tokens"),
    "claude_sonnet_5_5": Arm("anthropic_messages", "claude-sonnet-5-5", "tokens"),
    # A SEPARATE arm from claude_sonnet_5_5 (the API): never merged, never one condition
    "claude_cli_subscription": Arm("claude_cli_headless", "claude-sonnet-5-5", "subscription"),
    "mineru": Arm("mineru", None, "pod"),
    "mineru_vlm": Arm("mineru_vlm", None, "pod"),
    "ovisocr3": Arm("ovis_ocr3", None, "pod"),
}


def _run_of(arm: Arm) -> Callable[..., dict[str, Any]]:
    if arm.runner == "anthropic_messages":
        return anthropic_messages.run
    if arm.runner == "claude_cli_headless":
        return claude_cli_headless.run
    return EXTERNAL_RUNNERS[arm.runner]


def _maybe_billed(status: object) -> bool:
    """An HTTP answer that is neither 200 nor 429. Only a 429 (rejected before any work) and a
    refused connection are provably unbilled; any other status is booked at the upper bound."""
    return type(status) is int and status not in (200, 429)


def usd_for(
    arm: Arm,
    row: Mapping[str, Any],
    snap: Mapping[str, Any],
    pod_usd_per_hour: float,
    upper_usd: float = 0.0,
) -> float:
    """Actual USD of one call. A call that never reached the provider costs nothing; an answer
    that was a refusal or a cutoff is still billed. Pods bill by wall time, and the pod's own
    hourly ledger stays authoritative (this is the per-page share)."""
    receipt = _receipt(row)
    answered = receipt.get("http_status") == 200
    if arm.kind == "pod":
        ms = row.get("metrics", {}).get("latency_ms")
        return (
            round(float(ms) / 3.6e6 * pod_usd_per_hour, 9) if isinstance(ms, (int, float)) else 0.0
        )
    status = receipt.get("http_status")
    if arm.kind in ("pages", "tokens") and upper_usd > 0 and _maybe_billed(status):
        return upper_usd  # a 5xx/504/499/4xx answer after the request left may still be billed
    if arm.kind == "subscription" or not answered or arm.price is None:
        return 0.0  # a subscription call is never billed; see equivalent_usd
    price = price_row(dict(snap), arm.price)
    if arm.kind == "pages":
        return round(float(price["usd"]) / 1000, 9)
    usage = _raw_usage(row)
    if arm.runner == "anthropic_messages":
        n_in, n_out = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    else:  # gemini: thinking tokens are billed as output
        n_in = _count(usage, "promptTokenCount")
        n_out = _count(usage, "candidatesTokenCount", "thoughtsTokenCount")
    if n_in == 0 and n_out == 0 and upper_usd > 0:
        return (
            upper_usd  # an answered call whose usage cannot be read (partial body): may be billed
        )
    return round(float(n_in * price["input_usd"] + n_out * price["output_usd"]) / 1e6, 9)


def equivalent_usd(row: Mapping[str, Any], snap: Mapping[str, Any]) -> dict[str, Any]:
    """What the tokens of one subscription call would cost at list price
    (``subscription_cli_equivalent``). Input and output only: cache tokens are counted, not priced
    (the snapshot has no cache rows). NEVER a billed cost, never a ledger amount."""
    price = price_row(dict(snap), "claude-sonnet-5-5")
    usage = _receipt(row).get("usage")
    usage = usage if isinstance(usage, dict) else {}
    n_in, n_out = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    return {
        "basis": claude_cli_headless.PRICE_BASIS,
        "usd": round(float(n_in * price["input_usd"] + n_out * price["output_usd"]) / 1e6, 9),
        "input_tokens": n_in,
        "output_tokens": n_out,
        "cache_tokens_unpriced": _count(
            usage, "cache_creation_input_tokens", "cache_read_input_tokens"
        ),
        "cli_harness_overhead_tokens": claude_cli_headless.CLI_HARNESS_OVERHEAD_TOKENS,
        "billed": False,
    }


STOP_MARKER = "STOPPED_USAGE_LIMIT"


class RunnerProvider:
    """``runner.Provider`` over one benchmark runner. Built after every execute() gate passed."""

    def __init__(self, registry_id: str, plan: dict[str, Any]) -> None:
        if registry_id not in ARMS:
            raise Refused(f"no adapter for {registry_id}")
        self.arm, self.registry_id, self.plan = ARMS[registry_id], registry_id, plan
        snap, sha = load_snapshot()
        if plan["conditions"]["price_snapshot"]["sha256"] != sha:
            raise Refused("plan price snapshot is not the one this adapter prices from")
        self.snap = snap
        self.pod_usd = 0.0
        if self.arm.kind == "pod":
            key = plan.get("pod_price_key")
            if not isinstance(key, str):
                raise Refused("pod arm needs plan.pod_price_key (a snapshot row, e.g. A40)")
            self.pod_usd = float(price_row(snap, key)["usd"])
        cand = plan["candidate"]
        if (cand["provider_kind"] == "subscription") != (self.arm.kind == "subscription") or (
            cand["registry_id"] != registry_id
        ):
            raise Refused("plan candidate kind or registry id does not match the adapter's arm")
        if (self.arm.kind == "subscription") != (registry_id in SUBSCRIPTION_ARMS):
            raise Refused("subscription arm table and runner.SUBSCRIPTION_ARMS disagree")
        if self.arm.kind == "subscription" and not plan.get("outputs_dir"):
            raise Refused("a subscription arm needs plan.outputs_dir (its usage-limit stop marker)")
        needed = ("corpus_root", "cases") + (
            () if self.arm.kind == "subscription" else ("endpoint",)
        )
        for key in needed:
            if key not in plan:
                raise Refused(f"plan.{key} missing")
        self.upper = float(plan["per_page_usd_upper"])
        self.kwargs = self._kwargs(plan)
        self.store = OutputStore(plan.get("outputs_dir"), registry_id)
        self.marker = (
            Path(plan["outputs_dir"]) / registry_id / STOP_MARKER
            if plan.get("outputs_dir")
            else None
        )
        if self.marker is not None and self.marker.exists():
            raise Refused("a usage limit stopped this arm earlier; the founder removes the marker")

    def _unavailable(self, exc: RunnerUnavailable) -> PageResult:
        """A call that did not come back. On a PAID hosted arm it may still have been billed
        (timeout, reset, partial read), so it books the reserved UPPER bound, like
        ``Ledger.release``. Only two cases are provably unbilled: the connection was refused
        (nothing was sent) and the provider answered 429 (no ``__cause__``: a status, not an
        exception). Both are journalled as such."""
        if self.arm.kind not in ("pages", "tokens"):
            return PageResult(0.0, "operational", "provider_unavailable")
        cause = exc.__cause__
        if cause is None:
            return PageResult(
                0.0, "operational", "provider_unavailable", "provider answered 429: not billed"
            )
        if isinstance(cause, ConnectionRefusedError):
            return PageResult(
                0.0, "operational", "provider_unavailable", "provably unsent: connection refused"
            )
        return PageResult(
            self.upper,
            "operational",
            "provider_unavailable_maybe_billed",
            f"may have been billed: {type(cause).__name__}; booked at the upper bound",
        )

    def _kwargs(self, plan: dict[str, Any]) -> dict[str, Any]:
        cand = plan["candidate"]
        kw: dict[str, Any] = {"allow_network": plan.get("allow_network") is True}
        if self.arm.kind != "subscription":
            kw["endpoint"] = plan["endpoint"]
        if self.arm.kind == "pod":
            kw["revision"] = cand["revision"]
        else:
            kw["model"] = cand["model_id"]
            if self.arm.runner == "gemini_api":
                kw.update(
                    thinking_config=plan.get("thinking_config"),
                    media_resolution=plan.get("media_resolution"),
                )
        return kw

    def case(self, page_id: str) -> dict[str, Any]:
        case = self.plan["cases"].get(page_id)
        if not isinstance(case, dict):
            raise Refused(f"plan.cases has no entry for {page_id}")
        return build_provider_payload(
            {**case, "benchmark_case_id": page_id}, corpus_root=Path(self.plan["corpus_root"])
        )

    def run(self, page_id: str) -> PageResult:
        try:
            row = _run_of(self.arm)(self.case(page_id), **self.kwargs)
        except claude_cli_headless.UsageLimitReached:
            if self.marker is not None:  # a re-run refuses until the founder clears this
                self.marker.parent.mkdir(parents=True, exist_ok=True)
                self.marker.write_text(
                    "usage limit reached; do not auto-resume\n", encoding="utf-8"
                )
            raise
        except RunnerUnavailable as exc:
            if str(exc) != anthropic_messages.UNAVAILABLE:
                raise  # a refusal of the request itself (gates, shape): stop, do not record
            return self._unavailable(exc)
        usd = usd_for(self.arm, row, self.snap, self.pod_usd, self.upper)
        stored = dict(row)
        if self.arm.kind == "subscription":
            stored["subscription_cli_equivalent"] = equivalent_usd(row, self.snap)
        self.store.put(page_id, stored)  # raw output first, before anything is scored
        if "failure" not in row:
            return PageResult(usd)
        reason = str(row["failure"].get("reason", "unspecified"))
        status = _receipt(row).get("http_status")
        note = None
        if self.arm.kind in ("pages", "tokens") and _maybe_billed(status):
            note = f"may have been billed: HTTP {status}; booked at the upper bound"
        return PageResult(
            usd, "operational" if is_operational(reason) else "semantic", reason, note
        )


def _factory(registry_id: str) -> Callable[[dict[str, Any]], RunnerProvider]:
    return lambda plan: RunnerProvider(registry_id, plan)


FACTORIES: dict[str, Callable[[dict[str, Any]], Any]] = {rid: _factory(rid) for rid in ARMS}
FACTORIES["a0_incumbent"] = lambda plan: A0Provider(plan)  # no credential, no network, no cost
# Reviewed registration: this is the one place an adapter becomes executable.
PROVIDERS.update(FACTORIES)
