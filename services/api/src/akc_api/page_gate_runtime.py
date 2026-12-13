"""Service wiring for the W36-08 jev-omni page gate (shadow / canary / rollback).

The policy itself lives in ``akc_router.page_gate``; this module is the only
place a service may ask it anything, and it is built so that every missing
piece lands the page on the deterministic champion (``select_first_route``)
with the reason named, never on a paid reader:

* **Default off.** Both feature flags are absent by default, so the mode is
  ``OFF`` and this module returns the champion without an admission check, a
  gate call, or a telemetry write. Route behaviour is exactly the pre-gate
  behaviour, which is what "shadow" has to mean until S1 is deliberately
  entered (decision doc section 7).
* **Shadow (S1).** ``w36_page_gate_shadow`` evaluates the gate and appends a
  ``GateShadowLog`` entry per page; the effective route is always the
  champion. The flag's rollout percent is the shadow cohort.
* **Canary (S2).** ``w36_page_gate_canary`` applies the gate's decision, but
  only inside the flag's cohort, only for a page that passed admission, and
  only when the Mistral reader is actually ready (registry binding, route
  readiness, external-fallback flag, external API allowed, not private).
  A canary page the gate cannot help stays on the champion; it is never
  pushed to ``UNRESOLVED`` just because Mistral is not ready.
* **Rollback is one flag.** Disabling the canary flag row (or setting its
  rollout percent to 0) returns the next job to shadow/off with no deploy.
  Disabling the shadow flag as well returns to ``OFF``. The mode is resolved
  once per compile job, so a flip takes effect on the next job, not mid-job.

Admission is the router's own ``admit_gate`` and is not re-decided here:
private processing, external API not allowed, a tenant that is not a
public-record corpus, a high-risk page, suspected prompt injection, an
unknown provider region, or a missing/oversized image all refuse egress and
the page is read by the champion. Customer documents are refused because the
only way a tenant becomes ``PUBLIC_RECORD`` here is the operator-set
``AKC_W36_PUBLIC_RECORD_TENANT_IDS`` allowlist, which is empty by default.
No tenant- or user-writable field (``output_profile`` included) can widen it.

Spend is bounded before it happens: a gate call is refused unless a cap
ledger and a shadow log are both configured, the call reserves its worst
case from the pinned policy artifact before it is sent, and it settles at the
measured token cost afterwards. ``GateCapLedger`` is single-writer by
design, so this module holds an exclusive lock file next to the journal for
the whole reserve -> call -> settle sequence; a second writer (another
process, another page) is refused by name and its page stays on the
champion instead of corrupting the journal. That makes concurrent writers
fail closed, it does not make the journal multi-writer: before S2 runs with
several gate writers the ledger must move to the arena journal or a
database-backed ledger, and a stale lock file left by a crashed writer keeps
the gate off (champion) until an operator removes it. Both limits are
deliberate and fail in the safe direction.

The jev-omni HTTP client itself lives in ``akc_api.jev_gate_client`` (the
RTR-13 calibrated call shape, payload-allowlist locked). It is constructed
only when the operator has configured an OpenGateway key; without one
``default_gate_client`` returns ``None`` and an admitted page records
``W36_GATE_CLIENT_UNCONFIGURED`` on the champion. Configuring the key alone
enables nothing: the flags, the public-record allowlist, the cap ledger,
and the shadow log are separate operator decisions, each closed by default.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from akc_router import (
    GateCapLedger,
    GateResponse,
    GateResult,
    GateShadowLog,
    GateState,
    PageMetrics,
    ProcessingMode,
    Route,
    RouteDecision,
    RouterContext,
    TenantClass,
    W36Reader,
    admit_gate,
    build_shadow_entry,
    decide_page_route,
    judge_gate_response,
    load_policy_artifact,
    select_first_route,
)
from akc_router.page_gate import (
    MAX_IMAGE_BYTES,
    GateFingerprint,
    ReaderNotAdmitted,
    W36RouteDecision,
    inadmissible_result,
    require_admitted_reader,
)
from akc_router.page_gate_telemetry import (
    BudgetExceeded,
    GateShadowEntry,
    SettlementExceeded,
)
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from akc_api.feature_flags import (
    PAGE_GATE_CANARY_FLAG,
    PAGE_GATE_SHADOW_FLAG,
    feature_enabled,
)
from akc_api.jev_gate_client import JevGateClient
from akc_api.routing_runtime import RoutingRuntime

logger = logging.getLogger(__name__)

#: The one admitted paid reader arm (decision doc section 1).
MISTRAL_ARM_ID = "mistral_ocr_4"


class PageGateMode(StrEnum):
    """How much authority the gate has for one compile job."""

    OFF = "off"
    SHADOW = "shadow"
    CANARY = "canary"


class GateClient(Protocol):
    """One jev-omni classification call, as the policy contract expects it.

    The client must return the fingerprint of the call it actually made
    (served model, instruction hash and render spec; a revision only when
    the provider returns one); an unpinned response is refused by
    ``judge_gate_response`` and the page stays on the champion.
    """

    async def classify(
        self,
        *,
        image: bytes,
        image_sha256: str,
        fingerprint: GateFingerprint,
    ) -> GateResponse: ...


@dataclass(frozen=True, slots=True)
class PageGateConfig:
    """Operator configuration for the gate. Every default is closed."""

    model_revision: str = ""
    prompt_sha256: str = ""
    render_spec: str = "page_png_144dpi_v1"
    public_record_tenant_ids: frozenset[uuid.UUID] = frozenset()
    gate_region_known: bool = False
    cap_ledger_path: Path | None = None
    shadow_log_path: Path | None = None
    cap_usd_micro: int = 250_000
    envelope_id: str = "w36-page-gate"
    timeout_seconds: float = 30.0
    opengateway_api_key: SecretStr | None = None
    opengateway_base_url: str = "https://apis.opengateway.ai"

    @property
    def fingerprint(self) -> GateFingerprint:
        return GateFingerprint(
            model_revision=self.model_revision or None,
            prompt_sha256=self.prompt_sha256 or None,
            render_spec=self.render_spec,
        )

    def tenant_class(self, tenant_id: uuid.UUID) -> TenantClass:
        """Only the operator allowlist makes a tenant a public-record corpus."""
        if tenant_id in self.public_record_tenant_ids:
            return TenantClass.PUBLIC_RECORD
        return TenantClass.CUSTOMER

    @classmethod
    def from_settings(cls, settings: object) -> PageGateConfig:
        """Read ``w36_*`` settings defensively; anything absent stays closed.

        The compile path receives a structural settings protocol, so this
        reads with ``getattr`` and treats a missing or malformed value as
        "not configured" rather than guessing an enabling default. Invalid
        tenant ids are dropped, which can only narrow the allowlist.
        """

        def text(name: str, default: str = "") -> str:
            value = getattr(settings, name, default)
            return value.strip() if isinstance(value, str) else default

        def path(name: str) -> Path | None:
            value = getattr(settings, name, None)
            if isinstance(value, Path):
                # An empty env value parses as Path("."); that is "unset",
                # never a journal in the working directory.
                return value if str(value) not in ("", ".") else None
            if isinstance(value, str) and value.strip():
                return Path(value.strip())
            return None

        tenant_ids: set[uuid.UUID] = set()
        raw_ids = getattr(settings, "w36_public_record_tenant_ids", "")
        if isinstance(raw_ids, str):
            for item in raw_ids.split(","):
                item = item.strip()
                if not item:
                    continue
                try:
                    tenant_ids.add(uuid.UUID(item))
                except ValueError:
                    logger.warning("w36 public-record tenant id ignored: not a UUID")
        cap = getattr(settings, "w36_gate_cap_usd_micro", 250_000)
        timeout = getattr(settings, "w36_gate_timeout_seconds", 30.0)
        raw_key = getattr(settings, "opengateway_api_key", None)
        if isinstance(raw_key, SecretStr):
            api_key = raw_key if raw_key.get_secret_value().strip() else None
        elif isinstance(raw_key, str) and raw_key.strip():
            api_key = SecretStr(raw_key.strip())
        else:
            api_key = None
        return cls(
            model_revision=text("w36_gate_model_revision"),
            prompt_sha256=text("w36_gate_prompt_sha256"),
            render_spec=text("w36_gate_render_spec", "page_png_144dpi_v1")
            or "page_png_144dpi_v1",
            public_record_tenant_ids=frozenset(tenant_ids),
            gate_region_known=getattr(settings, "w36_gate_region_known", False) is True,
            cap_ledger_path=path("w36_gate_cap_ledger_path"),
            shadow_log_path=path("w36_gate_shadow_log_path"),
            cap_usd_micro=cap if isinstance(cap, int) and not isinstance(cap, bool) else 0,
            envelope_id=text("w36_gate_envelope_id", "w36-page-gate") or "w36-page-gate",
            timeout_seconds=(
                float(timeout)
                if isinstance(timeout, int | float) and not isinstance(timeout, bool)
                else 30.0
            ),
            opengateway_api_key=api_key,
            opengateway_base_url=text(
                "opengateway_base_url", "https://apis.opengateway.ai"
            )
            or "https://apis.opengateway.ai",
        )


@dataclass(frozen=True, slots=True)
class PageGateOutcome:
    """What the gate did with one page, and which route is effective."""

    mode: PageGateMode
    champion: RouteDecision
    effective: RouteDecision
    decision: W36RouteDecision | None = None
    admission_codes: tuple[str, ...] = ()
    codes: tuple[str, ...] = ()
    shadow_entry: GateShadowEntry | None = None
    gate_called: bool = False
    cost_usd_micro: int = 0


async def resolve_page_gate_mode(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
) -> PageGateMode:
    """Resolve OFF / SHADOW / CANARY from the two flags, canary first.

    Both flags are absent by default, so the default mode is ``OFF``.
    Rollback is flipping the canary flag off; the next job resolves to
    shadow or off. Each flag's rollout percent is its cohort, evaluated by
    the existing deterministic cohort function.
    """
    if await feature_enabled(session, tenant_id=tenant_id, key=PAGE_GATE_CANARY_FLAG):
        return PageGateMode.CANARY
    if await feature_enabled(session, tenant_id=tenant_id, key=PAGE_GATE_SHADOW_FLAG):
        return PageGateMode.SHADOW
    return PageGateMode.OFF


def default_gate_client(config: PageGateConfig) -> GateClient | None:
    """The production jev-omni client, or ``None`` when unconfigured.

    No key (the default) means no client: an admitted page records
    ``W36_GATE_CLIENT_UNCONFIGURED`` and stays on the champion. A non-https
    base URL is likewise refused here rather than at call time, so a
    misconfigured operator setting can never send a page image or the key
    over plaintext. Constructing the client enables nothing by itself;
    admission, flags, cap, and telemetry still gate every call.
    """
    if config.opengateway_api_key is None:
        return None
    if not config.opengateway_api_key.get_secret_value().strip():
        return None
    if not config.opengateway_base_url.startswith("https://"):
        logger.warning("w36 gate client refused: opengateway base url is not https")
        return None
    return JevGateClient(
        api_key=config.opengateway_api_key,
        base_url=config.opengateway_base_url,
        timeout_seconds=config.timeout_seconds,
    )


def mistral_readiness(runtime: RoutingRuntime) -> tuple[bool, tuple[str, ...]]:
    """Whether the Mistral reader may actually receive a canary page.

    Readiness is more than a route name: the arm must still be admitted by
    the W36 registry, a validated registry binding must exist (endpoint,
    revision, image digest, adapter version, benchmark report), the route
    must be ready for this tenant, the external-fallback flag must be on,
    external API use must be allowed for this page, and the page must not
    be private. Every missing piece is named.
    """
    codes: list[str] = []
    try:
        require_admitted_reader(MISTRAL_ARM_ID)
    except ReaderNotAdmitted:
        codes.append("W36_MISTRAL_ARM_NOT_ADMITTED")
    if runtime.provider_for(Route.MISTRAL_FALLBACK) is None:
        codes.append("W36_MISTRAL_BINDING_MISSING")
    context = runtime.context
    if Route.MISTRAL_FALLBACK not in context.ready_routes:
        codes.append("W36_MISTRAL_ROUTE_NOT_READY")
    if not context.feature_flags.external_fallback_enabled:
        codes.append("W36_EXTERNAL_FALLBACK_FLAG_OFF")
    if not context.data_policy.external_api_allowed:
        codes.append("W36_EXTERNAL_API_NOT_ALLOWED")
    if context.mode is ProcessingMode.PRIVATE or context.data_policy.private_processing:
        codes.append("W36_PRIVATE_PROCESSING")
    return (not codes, tuple(codes))


def _page_key(tenant_id: uuid.UUID, document_id: uuid.UUID, page_id: uuid.UUID) -> str:
    return hashlib.sha256(f"{tenant_id}:{document_id}:{page_id}".encode()).hexdigest()


def _doc_key(tenant_id: uuid.UUID, document_id: uuid.UUID) -> str:
    return hashlib.sha256(f"{tenant_id}:{document_id}".encode()).hexdigest()


@dataclass(slots=True)
class _FileLock:
    """Exclusive lock file guarding the single-writer cap journal."""

    path: Path
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    acquired: bool = False

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        except OSError:
            return False
        try:
            os.write(fd, f"pid={os.getpid()} token={self.token}\n".encode())
        finally:
            os.close(fd)
        self.acquired = True
        return True

    def release(self) -> None:
        if not self.acquired:
            return
        self.acquired = False
        try:
            # Only remove our own lock; a replaced file belongs to its owner.
            if self.token in self.path.read_text(encoding="utf-8"):
                self.path.unlink()
        except OSError:
            logger.warning("w36 cap ledger lock release failed: %s", self.path)


def _append_shadow_entry(
    config: PageGateConfig,
    *,
    run_id: str,
    page_key: str,
    doc_key: str,
    metrics: PageMetrics,
    decision: W36RouteDecision,
    admission_codes: tuple[str, ...],
    champion_route: Route,
    cost_usd_micro: int = 0,
    image_sha256: str | None = None,
    input_tokens: int = 0,
    latency_ms: int = 0,
    request_id: str | None = None,
) -> tuple[GateShadowEntry | None, str | None]:
    """Append one shadow entry; a telemetry failure is named, never fatal."""
    if config.shadow_log_path is None:
        return None, "W36_SHADOW_LOG_UNCONFIGURED"
    try:
        log = GateShadowLog(config.shadow_log_path)
        entry = build_shadow_entry(
            run_id=run_id,
            seq=len(log),
            page_key=page_key,
            doc_key=doc_key,
            page=metrics,
            decision=decision,
            admission=admission_codes,
            champion_route=champion_route,
            cost_usd_micro=cost_usd_micro,
            image_sha256=image_sha256,
            input_tokens=input_tokens,
            latency_ms=latency_ms,
            request_id=request_id,
        )
        log.append(entry)
        return entry, None
    except Exception:  # telemetry must never move a route
        logger.exception("w36 shadow log append failed")
        return None, "W36_SHADOW_LOG_WRITE_FAILED"


async def evaluate_page_gate(
    *,
    mode: PageGateMode,
    config: PageGateConfig,
    context: RouterContext,
    metrics: PageMetrics,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    page_id: uuid.UUID,
    run_id: str,
    image_size_bytes: int,
    image_sha256: str | None,
    image_loader: Callable[[], Awaitable[bytes]] | None,
    client: GateClient | None,
    mistral_ready: bool,
) -> PageGateOutcome:
    """Evaluate the gate for one page; the champion is the floor, always.

    ``OFF`` returns the champion untouched. ``SHADOW`` records what the gate
    would have done and returns the champion. ``CANARY`` returns the gate's
    decision only when admission passed, the call was pinned and in
    contract, telemetry was recorded, and (for a Mistral page) the reader
    is ready; every other outcome returns the champion with named codes.
    """
    champion = select_first_route(context, metrics)
    if mode is PageGateMode.OFF:
        return PageGateOutcome(
            mode=mode,
            champion=champion,
            effective=champion,
            codes=("W36_GATE_OFF",),
        )

    page_key = _page_key(tenant_id, document_id, page_id)
    doc_key = _doc_key(tenant_id, document_id)
    admission = admit_gate(
        context=context,
        image_bytes=image_size_bytes,
        tenant=config.tenant_class(tenant_id),
        page=metrics,
        gate_region_known=config.gate_region_known,
    )
    admission_codes = admission.reason_codes

    def finish(
        decision: W36RouteDecision,
        *,
        codes: tuple[str, ...],
        gate_called: bool = False,
        cost_usd_micro: int = 0,
        entry_image_sha256: str | None = None,
        input_tokens: int = 0,
        latency_ms: int = 0,
        request_id: str | None = None,
    ) -> PageGateOutcome:
        entry, log_code = _append_shadow_entry(
            config,
            run_id=run_id,
            page_key=page_key,
            doc_key=doc_key,
            metrics=metrics,
            decision=decision,
            admission_codes=admission_codes,
            champion_route=champion.route,
            cost_usd_micro=cost_usd_micro,
            image_sha256=entry_image_sha256,
            input_tokens=input_tokens,
            latency_ms=latency_ms,
            request_id=request_id,
        )
        all_codes = (*codes, *((log_code,) if log_code else ()))
        effective = champion
        if mode is PageGateMode.CANARY and log_code is None:
            if decision.reader is W36Reader.MISTRAL_OCR_4 and not mistral_ready:
                # as_route_decision would answer UNRESOLVED here; a canary
                # page must never end up worse than the champion.
                all_codes = (*all_codes, "W36_MISTRAL_NOT_READY")
            elif decision.reader is not W36Reader.DEFAULT:
                effective = decision.as_route_decision(context=context, page=metrics)
        elif mode is PageGateMode.SHADOW:
            all_codes = (*all_codes, "W36_SHADOW_ROUTE_UNCHANGED")
        return PageGateOutcome(
            mode=mode,
            champion=champion,
            effective=effective,
            decision=decision,
            admission_codes=admission_codes,
            codes=all_codes,
            shadow_entry=entry,
            gate_called=gate_called,
            cost_usd_micro=cost_usd_micro,
        )

    def refused(code: str, *, state: GateState = GateState.OFF_UNREACHABLE) -> PageGateOutcome:
        decision = decide_page_route(
            gate=GateResult(state=state, reason_codes=(code,)),
            page=metrics,
            context=context,
        )
        return finish(decision, codes=(code,))

    if not admission.admitted:
        decision = decide_page_route(
            gate=inadmissible_result(admission),
            page=metrics,
            context=context,
        )
        return finish(decision, codes=("W36_EGRESS_REFUSED",))

    # Admitted: every remaining refusal is about our own readiness, and each
    # one is checked before any image bytes are loaded or money reserved.
    if client is None:
        return refused("W36_GATE_CLIENT_UNCONFIGURED")
    if image_loader is None or image_sha256 is None:
        return refused("W36_IMAGE_UNAVAILABLE")
    cap_ledger_path = config.cap_ledger_path
    if cap_ledger_path is None or config.cap_usd_micro <= 0:
        return refused("W36_CAP_LEDGER_UNCONFIGURED")
    if config.shadow_log_path is None:
        return refused("W36_SHADOW_LOG_UNCONFIGURED")

    try:
        image = await image_loader()
    except Exception:  # a load failure is a named refusal
        logger.exception("w36 page image load failed")
        return refused("W36_IMAGE_LOAD_FAILED")
    if len(image) > MAX_IMAGE_BYTES:
        return refused("W36_IMAGE_TOO_LARGE")
    if hashlib.sha256(image).hexdigest() != image_sha256:
        return refused("W36_IMAGE_DIGEST_MISMATCH", state=GateState.ERROR_CONTRACT)

    artifact = load_policy_artifact()
    reserve_micro = artifact.gate.reserve_usd_micro_per_call
    lock = _FileLock(cap_ledger_path.with_suffix(".lock"))
    if not lock.acquire():
        # Another writer holds the single-writer journal. Fail closed on the
        # champion rather than racing the hash chain.
        return refused("W36_CAP_LEDGER_LOCKED")
    try:
        try:
            ledger = GateCapLedger(
                cap_ledger_path,
                cap_usd_micro=config.cap_usd_micro,
                envelope_id=config.envelope_id,
            )
        except Exception:  # a corrupt journal refuses spend, never crashes a job
            logger.exception("w36 cap ledger unreadable")
            return refused("W36_CAP_LEDGER_UNREADABLE")
        ref = f"{run_id}:{page_key[:16]}"
        try:
            ledger.reserve(ref, usd_micro=reserve_micro)
        except BudgetExceeded:
            return refused("W36_CAP_EXHAUSTED")

        response: GateResponse | None = None
        failure_state: GateState | None = None
        failure_code = ""
        try:
            response = await asyncio.wait_for(
                client.classify(
                    image=image,
                    image_sha256=image_sha256,
                    fingerprint=config.fingerprint,
                ),
                timeout=config.timeout_seconds,
            )
        except TimeoutError:
            failure_state, failure_code = GateState.OFF_TIMEOUT, "W36_GATE_TIMEOUT"
        except asyncio.CancelledError:
            # The provider may have billed the call; book the reservation.
            ledger.book_upper_bound(ref, reason="gate call cancelled after send")
            raise
        except Exception:  # any client failure fails up, named
            logger.exception("w36 gate client call failed")
            failure_state, failure_code = GateState.OFF_UNREACHABLE, "W36_GATE_UNREACHABLE"

        if response is None:
            failure_state = failure_state or GateState.OFF_UNREACHABLE
            ledger.book_upper_bound(ref, reason=failure_code)
            decision = decide_page_route(
                gate=GateResult(state=failure_state, reason_codes=(failure_code,)),
                page=metrics,
                context=context,
            )
            return finish(
                decision,
                codes=(failure_code,),
                gate_called=True,
                cost_usd_micro=reserve_micro,
                entry_image_sha256=image_sha256,
            )

        price = Decimal(str(artifact.gate.prompt_usd_per_token))
        cost_micro = math.ceil(Decimal(response.input_tokens) * price * Decimal(1_000_000))
        overrun = False
        try:
            ledger.settle(ref, usd_micro=cost_micro, note="jev-omni gate call")
        except SettlementExceeded:
            # Spend is recorded as an overrun by the ledger; the price
            # snapshot is wrong, which is a rollback trigger, so the page
            # stays on the champion.
            overrun = True

        if response.image_sha256 is not None and response.image_sha256 != image_sha256:
            gate = GateResult(
                state=GateState.ERROR_CONTRACT,
                reason_codes=("W36_IMAGE_DIGEST_MISMATCH",),
            )
        elif overrun:
            gate = GateResult(
                state=GateState.ERROR_CONTRACT,
                reason_codes=("W36_SETTLEMENT_OVERRUN",),
            )
        else:
            gate = judge_gate_response(response)
        decision = decide_page_route(gate=gate, page=metrics, context=context)
        return finish(
            decision,
            codes=gate.reason_codes,
            gate_called=True,
            cost_usd_micro=cost_micro,
            entry_image_sha256=image_sha256,
            input_tokens=response.input_tokens,
            latency_ms=response.latency_ms,
            request_id=response.request_id,
        )
    finally:
        lock.release()


__all__ = [
    "MISTRAL_ARM_ID",
    "GateClient",
    "PageGateConfig",
    "PageGateMode",
    "PageGateOutcome",
    "default_gate_client",
    "evaluate_page_gate",
    "mistral_readiness",
    "resolve_page_gate_mode",
]
