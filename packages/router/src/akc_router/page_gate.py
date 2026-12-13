"""W36-08 page gate: the first-pass reader rule the Arena settled on 2026-12-08.

The 450-page Arena run (`docs/audit/ARENA_RTR12_RESULT_20261208.md`) measured six
readers under one condition. The router now takes its first rule from that run
instead of from a vendor name:

    jev-omni looks at the page image once and names one visual category;
    a page that needs OCR is read by Mistral OCR 4, and by nothing else.

What the gate may and may not decide is the whole of this module.

* **A category, never a score.** The gate returns one of five categories
  (:class:`PageGateVerdict`). No scalar quality score and no difficulty number
  picks a reader. A probability is used for exactly one question: is the
  category stable enough to act on (:class:`GateMargin`)? That keeps the rule
  outside the blind-quality-score ban in ``CLAUDE.md``: the campaign published
  that hypothesis as *not supported*, and a category is a structure, not a
  score summarised from one.
* **Fail-up.** A gate that is unreachable, times out, is unsure, or answers
  outside its contract leaves the page on the deterministic champion
  (:meth:`W36RouteDecision.as_route_decision` with ``DEFAULT``). The state is
  recorded by name, never silently absorbed.
* **One paid reader.** :data:`READER_REGISTRY` admits ``mistral_ocr_4`` and
  records why each other measured arm is refused: ``a0_incumbent`` (H4
  rejected), ``mineru`` C0 (H yield 0.1525, 0 all-exact pages), ``gemini_4_
  hydrogen`` (25% of pages refused by RECITATION), ``mineru_vlm`` C3 and
  ``ovisocr3`` C7 (H3: no routing gain over the best single arm, and both lose
  the degraded stratum to Mistral).
* **Admission before egress.** The page image leaves the system only when the
  data policy allows external API use, the tenant is a public-record corpus, the
  page is not high-risk or injection-suspected, and the image is present and
  inside the provider limit. Anything else is ``HOLD_INADMISSIBLE``: nothing is
  sent, and the page is still processed by the champion.
* **No authority.** A gate result moves a reader only through a caller that
  asked for this policy. The shadow log
  (:mod:`akc_router.page_gate_telemetry`) records what the gate would have done
  and changes nothing; the aggregate it can produce is the existing
  ``LearnedRouterShadowRecord`` with ``authority="zero"``.

Two honest limits, both enforced in code rather than promised in prose:

1. **An unpinned gate decides nothing.** The pin is the served model ID,
   prompt hash, vocabulary hash and render spec, frozen by the RTR-13
   calibration run (2026-12-13). The provider API does not expose a model
   revision, so no revision is fabricated: ``model_revision`` is recorded
   only when a response actually carries one, and it is not part of the pin.
   A response whose fingerprint does not match the pin is
   ``ERROR_CONTRACT`` and the page falls to the champion.
2. **The thresholds are calibrated and frozen.** RTR-13 measured dev2 (120
   pages) and H2 (450 pages) against ``sionic-ai/jev-omni`` and froze
   ``sure_top1`` 0.60, ``sure_margin`` 0.20 and the ``V_CLEAN`` guard
   ``v_clean_min_p`` 0.75 under calibration config hash
   ``37504d42...`` (see :data:`CALIBRATED_CONFIG_SHA256`). The image token
   floor is 300, below the measured 448-462 tokens per page and above a
   text-only call.

The five categories are the routing vocabulary and nothing else is: an answer
outside it is a contract error, not a novel path.
"""

from __future__ import annotations

import hashlib
import json
import math
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

from akc_cir import ContractModel
from pydantic import Field, model_validator

from .engine import estimate_route_credits, select_first_route
from .models import MODE_PROFILE, ProcessingMode, Route, RouteDecision, RouterContext
from .preflight import PageMetrics, RiskTier, native_candidate

#: Policy identity. A change to the vocabulary, the routing table or the reader
#: registry is a new version, a new holdout and a new canary, never an edit.
W36_POLICY_VERSION = "w36-08-router-1.0.0"

#: Where the pinned terms live. The artifact is validated against these constants
#: by ``packages/router/tests/test_page_gate.py`` so the two cannot drift.
POLICY_ARTIFACT_NAME = "w36_policy.json"

#: jev-omni's input limit for images (OpenGateway jev documentation, 2026-12-08).
MAX_IMAGE_BYTES = 20 * 1024 * 1024

#: RTR-13 calibration pin (2026-12-13). The served model matched on 570/570
#: calls; the API exposes no revision, so the pin is model + prompt +
#: vocabulary + render, never a fabricated revision string.
GATE_MODEL_ID = "sionic-ai/jev-omni"
GATE_PROMPT_SHA256 = "d58aa7b56d79be9a4e3833771d7ed1db89341f7b3ef15e07d73a2693f5d23417"
GATE_RENDER_SPEC = "page_png_144dpi_v1"
#: Frozen threshold config: top1>=0.60, margin>=0.20, V_CLEAN p>=0.75,
#: image_token_floor=300.
CALIBRATED_CONFIG_SHA256 = (
    "37504d426f0eee91a999a57d6a32b1d80d9626c9dcdd2e140d50f95990c7d231"
)


class PageGateVerdict(StrEnum):
    """The gate's vocabulary: the only routing feature it may produce."""

    V_CLEAN = "V_CLEAN"
    V_TABLE_DENSE = "V_TABLE_DENSE"
    V_DEGRADED = "V_DEGRADED"
    V_NON_TEXT = "V_NON_TEXT"
    V_UNREADABLE = "V_UNREADABLE"


GATE_VOCABULARY: tuple[PageGateVerdict, ...] = (
    PageGateVerdict.V_CLEAN,
    PageGateVerdict.V_TABLE_DENSE,
    PageGateVerdict.V_DEGRADED,
    PageGateVerdict.V_NON_TEXT,
    PageGateVerdict.V_UNREADABLE,
)


def vocabulary_sha256(vocabulary: tuple[PageGateVerdict, ...] = GATE_VOCABULARY) -> str:
    """Hash of a sorted vocabulary, so a changed vocabulary is detectable."""
    payload = json.dumps(sorted(verdict.value for verdict in vocabulary), separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


GATE_VOCABULARY_SHA256 = vocabulary_sha256()


class GateState(StrEnum):
    """How a gate call ended. Every non-scoring state is named, never implied."""

    SCORED = "SCORED"
    OFF_UNREACHABLE = "OFF_UNREACHABLE"
    OFF_TIMEOUT = "OFF_TIMEOUT"
    HOLD_INADMISSIBLE = "HOLD_INADMISSIBLE"
    HOLD_MISSING_IMAGE = "HOLD_MISSING_IMAGE"
    ERROR_CONTRACT = "ERROR_CONTRACT"


class GateMargin(StrEnum):
    """Whether the winning category is far enough ahead to route on."""

    SURE = "SURE"
    UNSURE = "UNSURE"


class TenantClass(StrEnum):
    """Who owns the page. The default is closed: a customer page is not sent out."""

    PUBLIC_RECORD = "public_record"
    CUSTOMER = "customer"


class GateFingerprint(ContractModel):
    """What the call actually was: model, instruction and render spec.

    ``model_revision`` is recorded only when the provider actually returns
    one; the RTR-13 pin does not require it because the API does not expose
    it, and inventing one would name a capability nobody measured.
    """

    model_id: str = GATE_MODEL_ID
    model_revision: str | None = None
    prompt_sha256: str | None = None
    vocabulary_sha256: str = GATE_VOCABULARY_SHA256
    render_spec: str = GATE_RENDER_SPEC

    @property
    def pinned(self) -> bool:
        """Pinned means the call matches the calibrated model/prompt/render."""
        return (
            self.model_id == GATE_MODEL_ID
            and self.prompt_sha256 == GATE_PROMPT_SHA256
            and self.vocabulary_sha256 == GATE_VOCABULARY_SHA256
            and self.render_spec == GATE_RENDER_SPEC
        )


class GateResponse(ContractModel):
    """One gate call as the client observed it, before the policy judges it."""

    state: GateState = GateState.SCORED
    verdict: str | None = None
    choice_probabilities: dict[str, float] = Field(default_factory=dict)
    input_tokens: Annotated[int, Field(ge=0)] = 0
    latency_ms: Annotated[int, Field(ge=0)] = 0
    image_sha256: str | None = None
    request_id: str | None = None
    fingerprint: GateFingerprint = Field(default_factory=GateFingerprint)


class GateResult(ContractModel):
    """A judged gate call: a state, at most one category, and why."""

    state: GateState
    verdict: PageGateVerdict | None = None
    margin: GateMargin = GateMargin.UNSURE
    # Internal only: the caller logs it, no public DTO carries it (CLAUDE.md).
    top1_probability: Annotated[float, Field(ge=0.0, le=1.0)] | None = Field(
        default=None, exclude=True
    )
    reason_codes: tuple[str, ...]

    @model_validator(mode="after")
    def state_and_verdict_agree(self) -> GateResult:
        if (self.state is GateState.SCORED) != (self.verdict is not None):
            raise ValueError("only a SCORED gate names a verdict, and a SCORED gate must")
        if self.state is not GateState.SCORED and self.margin is not GateMargin.UNSURE:
            raise ValueError("a gate that did not score has no margin")
        return self


class PageGatePolicy(ContractModel):
    """The gate's contract, with RTR-13 calibrated thresholds frozen."""

    policy_version: str = W36_POLICY_VERSION
    #: Below this many prompt tokens the image was not attached. jev answers a
    #: plausible 0.7881 without an image (OpenGateway validation note, §4), so the
    #: token count is the only evidence that it saw the page. RTR-13 measured
    #: 448-462 input tokens per 144 dpi page PNG; the floor sits below that
    #: and above a text-only call.
    image_token_floor: Annotated[int, Field(ge=1)] = 300
    sure_top1: Annotated[float, Field(gt=0.0, le=1.0)] = 0.60
    sure_margin: Annotated[float, Field(ge=0.0, le=1.0)] = 0.20
    #: Extra guard for V_CLEAN only: a false-clean page skips OCR entirely, so
    #: its cost asymmetry demands more than the generic sure bar (RTR-13:
    #: distorted pages argmaxed V_CLEAN 16 times on H2, only 7 pass 0.75).
    v_clean_min_p: Annotated[float, Field(gt=0.0, le=1.0)] = 0.75
    probability_sum_tolerance: Annotated[float, Field(gt=0.0, le=0.1)] = 0.01
    #: Calibrated on dev2+H2 and frozen; the config hash names the exact set.
    calibrated: bool = True
    calibration_config_sha256: str = CALIBRATED_CONFIG_SHA256

    @model_validator(mode="after")
    def calibrated_means_the_frozen_config(self) -> PageGatePolicy:
        if self.calibrated and (
            self.calibration_config_sha256 != CALIBRATED_CONFIG_SHA256
            or self.image_token_floor != 300
            or self.sure_top1 != 0.60
            or self.sure_margin != 0.20
            or self.v_clean_min_p != 0.75
        ):
            raise ValueError(
                "a calibrated policy must carry the frozen RTR-13 config"
            )
        return self


DEFAULT_POLICY = PageGatePolicy()


def _contract_error(*codes: str) -> GateResult:
    return GateResult(state=GateState.ERROR_CONTRACT, reason_codes=codes)


def judge_gate_response(
    response: GateResponse, policy: PageGatePolicy = DEFAULT_POLICY
) -> GateResult:
    """Judge one call. Anything outside the contract becomes a named error."""
    if response.state is not GateState.SCORED:
        return GateResult(state=response.state, reason_codes=(response.state.value,))

    fingerprint = response.fingerprint
    if fingerprint.vocabulary_sha256 != GATE_VOCABULARY_SHA256:
        return _contract_error("GATE_VOCABULARY_DRIFT")
    if not fingerprint.pinned:
        codes = ["GATE_FINGERPRINT_UNPINNED"]
        if fingerprint.model_id != GATE_MODEL_ID:
            codes.append("GATE_MODEL_ID_MISMATCH")
        if not fingerprint.prompt_sha256:
            codes.append("GATE_PROMPT_SHA256_MISSING")
        elif fingerprint.prompt_sha256 != GATE_PROMPT_SHA256:
            codes.append("GATE_PROMPT_SHA256_MISMATCH")
        if fingerprint.render_spec != GATE_RENDER_SPEC:
            codes.append("GATE_RENDER_SPEC_MISMATCH")
        return _contract_error(*codes)
    if response.input_tokens < policy.image_token_floor:
        return _contract_error("GATE_IMAGE_NOT_ATTACHED")
    if response.image_sha256 is None:
        return _contract_error("GATE_IMAGE_DIGEST_MISSING")
    if response.verdict is None:
        return _contract_error("GATE_VERDICT_MISSING")
    try:
        verdict = PageGateVerdict(response.verdict)
    except ValueError:
        return _contract_error("GATE_VERDICT_OUT_OF_VOCABULARY")

    probabilities = response.choice_probabilities
    if not probabilities:
        return _contract_error("GATE_PROBABILITIES_MISSING")
    vocabulary = {member.value for member in GATE_VOCABULARY}
    if any(key not in vocabulary for key in probabilities):
        return _contract_error("GATE_PROBABILITIES_OUT_OF_VOCABULARY")
    if any(
        not math.isfinite(value) or value < 0.0 or value > 1.0
        for value in probabilities.values()
    ):
        return _contract_error("GATE_PROBABILITIES_MALFORMED")
    total = sum(probabilities.values())
    if abs(total - 1.0) > policy.probability_sum_tolerance:
        return _contract_error("GATE_PROBABILITIES_NOT_NORMALISED")
    top1 = probabilities.get(verdict.value)
    if top1 is None:
        return _contract_error("GATE_VERDICT_NOT_IN_PROBABILITIES")
    runner_up = max(
        (value for key, value in probabilities.items() if key != verdict.value),
        default=0.0,
    )
    sure = top1 >= policy.sure_top1 and top1 - runner_up >= policy.sure_margin
    if verdict is PageGateVerdict.V_CLEAN and top1 < policy.v_clean_min_p:
        sure = False
    return GateResult(
        state=GateState.SCORED,
        verdict=verdict,
        margin=GateMargin.SURE if sure else GateMargin.UNSURE,
        top1_probability=top1,
        reason_codes=("GATE_SCORED", "GATE_SURE" if sure else "GATE_UNSURE"),
    )


class AdmissionDecision(ContractModel):
    """Whether the page image may leave the system for this gate call."""

    admitted: bool
    reason_codes: tuple[str, ...]

    @model_validator(mode="after")
    def reason_matches_verdict(self) -> AdmissionDecision:
        names_allowance = "ADMISSION_ALLOWED" in self.reason_codes
        if self.admitted != names_allowance:
            raise ValueError("an admission decision states its ground")
        return self


def admit_gate(
    *,
    context: RouterContext,
    image_bytes: int,
    tenant: TenantClass = TenantClass.CUSTOMER,
    page: PageMetrics | None = None,
    gate_region_known: bool = False,
) -> AdmissionDecision:
    """Decide whether to send the page image out at all.

    Every refusal is additive: the caller gets every reason, not the first one,
    so one contract change cannot hide a second violation behind it.
    """
    codes: list[str] = []
    if context.data_policy.private_processing or context.mode is ProcessingMode.PRIVATE:
        codes.append("ADMISSION_PRIVATE_PROCESSING")
    if not context.data_policy.external_api_allowed:
        codes.append("ADMISSION_EXTERNAL_API_NOT_ALLOWED")
    if tenant is not TenantClass.PUBLIC_RECORD:
        codes.append("ADMISSION_TENANT_NOT_PUBLIC_RECORD")
    if context.risk_tier is RiskTier.HIGH:
        codes.append("ADMISSION_HIGH_RISK_PAGE")
    if page is not None and page.suspected_prompt_injection:
        codes.append("ADMISSION_SUSPECTED_PROMPT_INJECTION")
    if context.data_policy.regional_restriction and not gate_region_known:
        codes.append("ADMISSION_REGION_UNKNOWN")
    if image_bytes <= 0:
        codes.append("ADMISSION_IMAGE_MISSING")
    elif image_bytes > MAX_IMAGE_BYTES:
        codes.append("ADMISSION_IMAGE_TOO_LARGE")
    if not codes:
        return AdmissionDecision(admitted=True, reason_codes=("ADMISSION_ALLOWED",))
    return AdmissionDecision(admitted=False, reason_codes=tuple(codes))


def inadmissible_result(admission: AdmissionDecision) -> GateResult:
    """Turn a refused admission into the gate state the decision table expects."""
    if admission.admitted:
        raise ValueError("an admitted page still needs a gate call")
    return GateResult(state=GateState.HOLD_INADMISSIBLE, reason_codes=admission.reason_codes)


class W36Reader(StrEnum):
    """What reads the page under this policy."""

    NATIVE_TEXT = "native_text"
    MISTRAL_OCR_4 = "mistral_ocr_4"
    HOLD = "hold"
    DEFAULT = "deterministic_default"


class W36RouteDecision(ContractModel):
    """The gate's routing answer. It names a reader; it does not run one."""

    reader: W36Reader
    ocr_required: bool
    gate: GateResult
    reason_codes: tuple[str, ...]
    policy_version: str = W36_POLICY_VERSION

    @model_validator(mode="after")
    def ocr_flag_matches_reader(self) -> W36RouteDecision:
        if self.ocr_required != (self.reader is W36Reader.MISTRAL_OCR_4):
            raise ValueError("only the OCR reader requires OCR")
        return self

    def as_route_decision(self, *, context: RouterContext, page: PageMetrics) -> RouteDecision:
        """Express the answer as the router's own decision, failing closed.

        ``DEFAULT`` is the deterministic champion exactly as it stands today, so
        a gate that is off cannot make a page worse than it was before the gate
        existed. ``NATIVE_TEXT`` reuses the champion's native branch instead of
        re-deriving it, so the cross-check naming stays one implementation.
        """
        if self.reader is W36Reader.DEFAULT:
            return select_first_route(context, page)
        if self.reader is W36Reader.NATIVE_TEXT:
            champion = select_first_route(context, page)
            if champion.route is not Route.NATIVE:
                return champion
            return champion.model_copy(
                update={"reason_codes": (*champion.reason_codes, *self.reason_codes)}
            )
        if self.reader is W36Reader.MISTRAL_OCR_4:
            if Route.MISTRAL_FALLBACK not in context.ready_routes:
                return RouteDecision(
                    route=Route.UNRESOLVED,
                    route_profile=MODE_PROFILE[context.mode],
                    reason_codes=(
                        *self.reason_codes,
                        "route_unavailable:mistral_fallback",
                        "fail_closed_unresolved",
                    ),
                    expected_credits=0.0,
                    requires_visual_parse=False,
                    require_cross_check=False,
                    max_attempts=1,
                    policy_version=self.policy_version,
                )
            return RouteDecision(
                route=Route.MISTRAL_FALLBACK,
                route_profile=MODE_PROFILE[context.mode],
                reason_codes=self.reason_codes,
                expected_credits=estimate_route_credits(
                    Route.MISTRAL_FALLBACK, context=context, page=page
                ),
                requires_visual_parse=True,
                # One reader by policy: a second read is a recovery step taken by
                # `decide_escalation` when the quality signal fails, not a peer
                # chosen per page.
                require_cross_check=False,
                max_attempts=2,
                policy_version=self.policy_version,
            )
        unreadable = self.gate.verdict is PageGateVerdict.V_UNREADABLE
        return RouteDecision(
            route=Route.QUARANTINE if unreadable else Route.UNRESOLVED,
            route_profile=MODE_PROFILE[context.mode],
            reason_codes=self.reason_codes,
            expected_credits=0.0,
            requires_visual_parse=False,
            require_cross_check=False,
            max_attempts=1,
            policy_version=self.policy_version,
        )


def decide_page_route(
    *, gate: GateResult, page: PageMetrics, context: RouterContext
) -> W36RouteDecision:
    """Apply the confirmed routing table to one judged gate result.

    | text layer (deterministic) | admitted category      | reader         |
    |---------------------------|------------------------|----------------|
    | yes                       | ``V_CLEAN``            | native (free)  |
    | yes                       | ``V_DEGRADED``         | native (free)  |
    | yes                       | ``V_TABLE_DENSE``      | Mistral OCR 4  |
    | no                        | ``V_CLEAN``/``V_DEGRADED``/``V_TABLE_DENSE`` | Mistral OCR 4 |
    | either                    | ``V_NON_TEXT``         | hold           |
    | either                    | ``V_UNREADABLE``       | hold           |

    The text-layer column is the deterministic one: a page whose own text layer
    already passes ``native_candidate`` needs no OCR to be read, and paying for
    one would be the waste the Arena exists to avoid. A dense table is the one
    case where a passing text layer still goes out, because the native layer has
    no row or column order; that column is a policy choice, not a measurement,
    and W36-15's rule-based ablation is what must justify it.
    """
    if gate.state is GateState.HOLD_INADMISSIBLE:
        return W36RouteDecision(
            reader=W36Reader.DEFAULT,
            ocr_required=False,
            gate=gate,
            reason_codes=(*gate.reason_codes, "W36_EGRESS_REFUSED", "W36_DEFAULT_CHAMPION"),
        )
    if gate.state is not GateState.SCORED:
        return W36RouteDecision(
            reader=W36Reader.DEFAULT,
            ocr_required=False,
            gate=gate,
            reason_codes=(*gate.reason_codes, "W36_GATE_OFF_DEFAULT_CHAMPION"),
        )
    verdict = gate.verdict
    if verdict is None:  # pragma: no cover - GateResult forbids this pairing
        raise ValueError("a scored gate result names a verdict")
    if gate.margin is GateMargin.UNSURE:
        return W36RouteDecision(
            reader=W36Reader.DEFAULT,
            ocr_required=False,
            gate=gate,
            reason_codes=(*gate.reason_codes, "W36_GATE_UNSURE_DEFAULT_CHAMPION"),
        )
    if verdict is PageGateVerdict.V_UNREADABLE:
        return W36RouteDecision(
            reader=W36Reader.HOLD,
            ocr_required=False,
            gate=gate,
            reason_codes=("W36_HOLD_UNREADABLE_SOURCE",),
        )
    if verdict is PageGateVerdict.V_NON_TEXT:
        return W36RouteDecision(
            reader=W36Reader.HOLD,
            ocr_required=False,
            gate=gate,
            reason_codes=("W36_HOLD_PAGE_KIND_NOT_ADMITTED",),
        )
    if native_candidate(page) and verdict is not PageGateVerdict.V_TABLE_DENSE:
        codes: tuple[str, ...] = ("W36_NATIVE_TEXT_LAYER", f"W36_{verdict.value}")
        if verdict is PageGateVerdict.V_DEGRADED:
            codes = (*codes, "W36_DEGRADED_IMAGE_TEXT_LAYER_INTACT")
        return W36RouteDecision(
            reader=W36Reader.NATIVE_TEXT,
            ocr_required=False,
            gate=gate,
            reason_codes=codes,
        )
    return W36RouteDecision(
        reader=W36Reader.MISTRAL_OCR_4,
        ocr_required=True,
        gate=gate,
        reason_codes=("W36_MISTRAL_OCR_4", f"W36_{verdict.value}"),
    )


class ReaderRegistryEntry(ContractModel):
    """One measured arm, its evidence, and whether the router may use it."""

    arm_id: str
    reader: W36Reader
    admitted: bool
    role: str
    evidence: str
    stratum_yield_r: Annotated[float, Field(ge=0.0, le=1.0)] | None = None
    stratum_yield_h: Annotated[float, Field(ge=0.0, le=1.0)] | None = None
    trusted_pages_of_450: Annotated[int, Field(ge=0, le=450)] | None = None
    plan_usd_micro_per_page: Annotated[int, Field(ge=0)] = 0
    observed_usd_micro_per_page: Annotated[int, Field(ge=0)] | None = None
    exclusion: str | None = None

    @model_validator(mode="after")
    def admitted_entries_name_no_exclusion(self) -> ReaderRegistryEntry:
        names_exclusion = self.exclusion is not None
        if self.admitted == names_exclusion:
            raise ValueError("an entry is either admitted or excluded, with its reason")
        return self


_RTR12 = "docs/audit/ARENA_RTR12_RESULT_20261208.md"

#: The qualified route registry W36-08 asks for. Only one paid reader is admitted.
READER_REGISTRY: dict[str, ReaderRegistryEntry] = {
    entry.arm_id: entry
    for entry in (
        ReaderRegistryEntry(
            arm_id="mistral_ocr_4",
            reader=W36Reader.MISTRAL_OCR_4,
            admitted=True,
            role="the only paid reader: best degraded stratum and best cost per trusted page",
            evidence=f"{_RTR12} §1-§2 (R 0.9211 / H 0.8997, 256 trusted, $0.004/page plan "
            "and billed, $0.00703 per trusted page)",
            stratum_yield_r=0.9211,
            stratum_yield_h=0.8997,
            trusted_pages_of_450=256,
            plan_usd_micro_per_page=4000,
            observed_usd_micro_per_page=4000,
        ),
        ReaderRegistryEntry(
            arm_id="a0_incumbent",
            reader=W36Reader.NATIVE_TEXT,
            admitted=False,
            role="free local incumbent; keeps the native path, loses as an OCR reader",
            evidence=f"{_RTR12} §3 H4 (R 0.6973 vs 0.9257, H 0.1113, 0 all-exact H pages)",
            stratum_yield_r=0.6973,
            stratum_yield_h=0.1113,
            trusted_pages_of_450=33,
            plan_usd_micro_per_page=0,
            observed_usd_micro_per_page=0,
            exclusion="W36_EXCLUDED_H4_REJECTED",
        ),
        ReaderRegistryEntry(
            arm_id="mineru",
            reader=W36Reader.HOLD,
            admitted=False,
            role="C0, cheap CPU pod reader",
            evidence=f"{_RTR12} §1 (H yield 0.1525, 0 all-exact H pages, false-accept 66.2%)",
            stratum_yield_r=0.7815,
            stratum_yield_h=0.1525,
            trusted_pages_of_450=59,
            plan_usd_micro_per_page=3800,
            observed_usd_micro_per_page=10049,
            exclusion="W36_EXCLUDED_DEGRADED_STRATUM_UNUSABLE",
        ),
        ReaderRegistryEntry(
            arm_id="mineru_vlm",
            reader=W36Reader.HOLD,
            admitted=False,
            role="C3, three-pod hybrid VLM reader",
            evidence=f"{_RTR12} §2-§3 (H 0.8555 vs 0.8997, false-accept 5.36%, H3 no gain)",
            stratum_yield_r=0.9257,
            stratum_yield_h=0.8555,
            trusted_pages_of_450=242,
            plan_usd_micro_per_page=9905,
            observed_usd_micro_per_page=10043,
            exclusion="W36_EXCLUDED_NO_ROUTING_GAIN",
        ),
        ReaderRegistryEntry(
            arm_id="ovisocr3",
            reader=W36Reader.HOLD,
            admitted=False,
            role="C7, cheap pod reader with the best list price",
            evidence=f"{_RTR12} §2-§3 (H 0.8387 vs 0.8997, false-accept 5.58%, H3 no gain)",
            stratum_yield_r=0.9024,
            stratum_yield_h=0.8387,
            trusted_pages_of_450=218,
            plan_usd_micro_per_page=2129,
            observed_usd_micro_per_page=10036,
            exclusion="W36_EXCLUDED_NO_ROUTING_GAIN",
        ),
        ReaderRegistryEntry(
            arm_id="gemini_4_hydrogen",
            reader=W36Reader.HOLD,
            admitted=False,
            role="hosted API challenger",
            evidence=f"{_RTR12} §1 (R 0.5848 / H 0.5963; 113 pages refused, RECITATION)",
            stratum_yield_r=0.5848,
            stratum_yield_h=0.5963,
            trusted_pages_of_450=139,
            plan_usd_micro_per_page=10640,
            observed_usd_micro_per_page=10065,
            exclusion="W36_EXCLUDED_RECITATION_REFUSALS",
        ),
    )
}

#: Arena arm ids in the order the scorecard lists them, admitted first.
REGISTRY_ORDER: tuple[str, ...] = (
    "mistral_ocr_4",
    "a0_incumbent",
    "mineru",
    "mineru_vlm",
    "ovisocr3",
    "gemini_4_hydrogen",
)

ADMITTED_ARMS: frozenset[str] = frozenset(
    arm_id for arm_id, entry in READER_REGISTRY.items() if entry.admitted
)


class ReaderNotAdmitted(LookupError):
    """Asked to use an arm the Arena measured and the policy refuses."""


def require_admitted_reader(arm_id: str) -> ReaderRegistryEntry:
    """Return the registered entry for an admitted arm, or refuse by name."""
    try:
        entry = READER_REGISTRY[arm_id]
    except KeyError as exc:
        raise ReaderNotAdmitted(f"unknown reader arm: {arm_id}") from exc
    if not entry.admitted:
        raise ReaderNotAdmitted(f"{arm_id} is excluded by policy: {entry.exclusion}")
    return entry


class GatePriceSnapshot(ContractModel):
    """The gate's own price, pinned so a call's cost can be checked against it."""

    prompt_usd_per_token: Annotated[float, Field(ge=0.0)] = 0.0000000126
    completion_usd_per_token: Annotated[float, Field(ge=0.0)] = 0.0
    observed_input_tokens_low: Annotated[int, Field(ge=1)] = 1366
    observed_input_tokens_high: Annotated[int, Field(ge=1)] = 1391
    settle_usd_micro_per_call: Annotated[int, Field(ge=1)] = 18
    reserve_usd_micro_per_call: Annotated[int, Field(ge=1)] = 413
    cap_usd_micro_per_run: Annotated[int, Field(ge=1)] = 250_000


class W36PolicyArtifact(ContractModel):
    """The pinned terms of the policy, as committed next to this module."""

    policy_version: str
    decided_at: str
    decision_doc: str
    result_doc: str
    vocabulary: tuple[PageGateVerdict, ...]
    vocabulary_sha256: str
    gate_model_id: str
    gate: GatePriceSnapshot
    readers: tuple[ReaderRegistryEntry, ...]

    @model_validator(mode="after")
    def vocabulary_and_hash_agree(self) -> W36PolicyArtifact:
        if self.vocabulary_sha256 != vocabulary_sha256(self.vocabulary):
            raise ValueError("the pinned vocabulary hash does not match the vocabulary")
        ids = [entry.arm_id for entry in self.readers]
        if len(ids) != len(set(ids)):
            raise ValueError("a reader arm appears twice in the registry")
        return self


def policy_artifact_path() -> Path:
    return Path(__file__).with_name(POLICY_ARTIFACT_NAME)


def load_policy_artifact(path: Path | None = None) -> W36PolicyArtifact:
    """Read and validate the pinned policy terms."""
    source = policy_artifact_path() if path is None else Path(path)
    raw: Any = json.loads(source.read_text(encoding="utf-8"))
    return W36PolicyArtifact.model_validate(raw)


__all__ = [
    "ADMITTED_ARMS",
    "DEFAULT_POLICY",
    "GATE_VOCABULARY",
    "GATE_VOCABULARY_SHA256",
    "MAX_IMAGE_BYTES",
    "POLICY_ARTIFACT_NAME",
    "READER_REGISTRY",
    "REGISTRY_ORDER",
    "W36_POLICY_VERSION",
    "AdmissionDecision",
    "GateFingerprint",
    "GateMargin",
    "GatePriceSnapshot",
    "GateResponse",
    "GateResult",
    "GateState",
    "PageGatePolicy",
    "PageGateVerdict",
    "ReaderNotAdmitted",
    "ReaderRegistryEntry",
    "TenantClass",
    "W36PolicyArtifact",
    "W36Reader",
    "W36RouteDecision",
    "admit_gate",
    "decide_page_route",
    "inadmissible_result",
    "judge_gate_response",
    "load_policy_artifact",
    "policy_artifact_path",
    "require_admitted_reader",
    "vocabulary_sha256",
]
