"""Zero-authority shadow of the router's scalar gates, decided from categorical evidence.

The authoritative router (`engine.LEGACY_GATES`) reads two blind scalars:
`preflight_difficulty` (HPD eligibility < 65, credit tier >= 50) and
`QualitySignal.score >= 0.82` (accept). The campaign published the hypothesis behind a
scalar blind quality score as not supported (docs/evidence/artifacts/
folynta-blind-quality-detection-2026-08-08.json, receipt sha256 3549c359...5ce13), and
CLAUDE.md forbids routing on one.

This module is the *shadow* rung of the Protected Core ladder for those gates:

* `CATEGORICAL_GATES` decide from `PageTechnicalClass` (named, measured features, with
  unmeasured inputs reported as unknown) and from `FailureClass` (operational vs
  semantic vs source), never from a score.
* Nothing here is authoritative. `compare_page_decision` returns the legacy decision
  untouched next to the shadow one and is a no-op unless the flag is on.
* Every threshold inside `classify_page` is still uncalibrated. This is a contract
  and a diff harness, not a measured replacement.

Contract: docs/architecture/ROUTER_SCALAR_GATE_COMPATIBILITY_CONTRACT.md
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from akc_cir import ContractModel
from pydantic import Field

from .engine import (
    LEGACY_GATES,
    RoutingGates,
    _decide_escalation,
    _select_first_route,
    decide_escalation,
    select_first_route,
)
from .expected_verified_cost import RouteCostCandidate, select_expected_verified_cost
from .models import (
    EscalationAction,
    EscalationDecision,
    QualitySignal,
    Route,
    RouteDecision,
    RouterContext,
)
from .preflight import PageMetrics, PageTechnicalClass, RiskTier, classify_page

SHADOW_FLAG = "TAVONEL_ROUTER_CORE_SHADOW"
SHADOW_SCHEMA: Final = "router-core-shadow/1"


def shadow_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Off unless the flag is exactly "1". Anything else, including unset, is off."""
    return (environ if environ is not None else os.environ).get(SHADOW_FLAG) == "1"


class FailureDomain(StrEnum):
    NONE = "none"
    OPERATIONAL = "operational"  # a worker, provider or route died: not a wrong answer
    SEMANTIC = "semantic"  # a reader answered and the answer failed a check
    SOURCE = "source"  # the input, not the reader: security, integrity, unreadable


class FailureClass(StrEnum):
    NONE = "none"
    SECURITY_QUARANTINE = "security_quarantine"
    SOURCE_INTEGRITY = "source_integrity"
    UNREADABLE_SOURCE = "unreadable_source"
    UNSUPPORTED_CONTENT = "unsupported_content"
    CRITICAL_NUMERIC_MISMATCH = "critical_numeric_mismatch"
    CRITICAL_TABLE_ERROR = "critical_table_error"
    HIGH_RISK_NUMERIC_AGREEMENT = "high_risk_numeric_agreement"
    ROUTE_UNAVAILABLE = "route_unavailable"
    PROVIDER_FAILURE = "provider_failure"
    ENGINE_FAILURE = "engine_failure"
    EMPTY_OUTPUT = "empty_output"
    REPETITION = "repetition"
    QUALITY_GATE_NOT_PASSED = "quality_gate_not_passed"


_DOMAIN: dict[FailureClass, FailureDomain] = {
    FailureClass.NONE: FailureDomain.NONE,
    FailureClass.SECURITY_QUARANTINE: FailureDomain.SOURCE,
    FailureClass.SOURCE_INTEGRITY: FailureDomain.SOURCE,
    FailureClass.UNREADABLE_SOURCE: FailureDomain.SOURCE,
    FailureClass.UNSUPPORTED_CONTENT: FailureDomain.SOURCE,
    FailureClass.CRITICAL_NUMERIC_MISMATCH: FailureDomain.SEMANTIC,
    FailureClass.CRITICAL_TABLE_ERROR: FailureDomain.SEMANTIC,
    FailureClass.HIGH_RISK_NUMERIC_AGREEMENT: FailureDomain.SEMANTIC,
    FailureClass.ROUTE_UNAVAILABLE: FailureDomain.OPERATIONAL,
    FailureClass.PROVIDER_FAILURE: FailureDomain.OPERATIONAL,
    FailureClass.ENGINE_FAILURE: FailureDomain.OPERATIONAL,
    FailureClass.EMPTY_OUTPUT: FailureDomain.SEMANTIC,
    FailureClass.REPETITION: FailureDomain.SEMANTIC,
    FailureClass.QUALITY_GATE_NOT_PASSED: FailureDomain.SEMANTIC,
}


def failure_domain(failure: FailureClass) -> FailureDomain:
    return _DOMAIN[failure]


def classify_failure(
    signal: QualitySignal, *, context: RouterContext, current_route: Route
) -> FailureClass:
    """One categorical class per signal, in the precedence `decide_escalation` applies.

    When an operational and a semantic flag are both set the operational one wins: a
    reader that crashed also produced no output, and re-running it is a different
    recovery from re-reading with another reader.
    """
    if signal.security_quarantine_required:
        return FailureClass.SECURITY_QUARANTINE
    if signal.source_integrity_failure:
        return FailureClass.SOURCE_INTEGRITY
    if signal.unreadable:
        return FailureClass.UNREADABLE_SOURCE
    if signal.unsupported_content:
        return FailureClass.UNSUPPORTED_CONTENT
    if signal.critical_numeric_mismatch:
        return FailureClass.CRITICAL_NUMERIC_MISMATCH
    if signal.critical_table_error:
        return FailureClass.CRITICAL_TABLE_ERROR
    if context.risk_tier == RiskTier.HIGH and signal.agreement_numeric != 1.0:
        return FailureClass.HIGH_RISK_NUMERIC_AGREEMENT
    if current_route not in context.ready_routes and current_route != Route.UNLIMITED_LONG:
        return FailureClass.ROUTE_UNAVAILABLE
    if signal.provider_failure:
        return FailureClass.PROVIDER_FAILURE
    if signal.engine_specific_failure:
        return FailureClass.ENGINE_FAILURE
    if signal.empty_output:
        return FailureClass.EMPTY_OUTPUT
    if signal.repetition_failure:
        return FailureClass.REPETITION
    if not signal.passed:
        return FailureClass.QUALITY_GATE_NOT_PASSED
    return FailureClass.NONE


# --- the categorical gates ---------------------------------------------------------

_FAST_PATH_CLASSES = frozenset({PageTechnicalClass.SCAN_TEXT, PageTechnicalClass.MIXED})
_COMPLEX_CLASSES = frozenset(
    {
        PageTechnicalClass.NATIVE_COMPLEX,
        PageTechnicalClass.SCAN_COMPLEX,
        PageTechnicalClass.TABLE_HEAVY,
        PageTechnicalClass.FORMULA_HEAVY,
        PageTechnicalClass.CHART_HEAVY,
        PageTechnicalClass.PHOTO_DOCUMENT,
        PageTechnicalClass.ROTATED_OR_WARPED,
        PageTechnicalClass.HANDWRITTEN,
        # An unknown page is not assumed easy; it is priced as complex.
        PageTechnicalClass.UNKNOWN,
    }
)


def _categorical_hpd_eligible(page: PageMetrics, unknown_metrics: frozenset[str]) -> bool:
    # Fast path only for a page positively classified as plain scanned text. A page
    # whose handwriting or rotation was never measured classifies UNKNOWN, so it
    # fails closed here instead of passing on a 0.5 sentinel.
    return classify_page(page, unknown_metrics=unknown_metrics) in _FAST_PATH_CLASSES


def _categorical_complex_page(page: PageMetrics, unknown_metrics: frozenset[str]) -> bool:
    return classify_page(page, unknown_metrics=unknown_metrics) in _COMPLEX_CLASSES


def _categorical_accept_reason(signal: QualitySignal) -> str | None:
    """Accept on the quality gates' categorical verdict plus complete source evidence.

    No score is read. Reason-code tiers reuse the legacy strings so the two paths are
    comparable: "quality_gate_passed" needs independent corroboration (exact numeric
    agreement, independent signal agreement or an authority match); a pass without
    it is "quality_gate_passed_with_warnings".
    """
    if (
        not signal.passed
        or not signal.source_evidence_complete
        or signal.empty_output
        or signal.repetition_failure
        or signal.provider_failure
        or signal.engine_specific_failure
    ):
        return None
    corroborated = (
        signal.agreement_numeric == 1.0
        or signal.independent_signal_agreement is True
        or signal.authority_match is True
    )
    return "quality_gate_passed" if corroborated else "quality_gate_passed_with_warnings"


CATEGORICAL_GATES = RoutingGates(
    complex_page=_categorical_complex_page,
    hpd_eligible=_categorical_hpd_eligible,
    accept_reason=_categorical_accept_reason,
)


def select_first_route_categorical(
    context: RouterContext,
    page: PageMetrics,
    *,
    unknown_metrics: frozenset[str] = frozenset(),
) -> RouteDecision:
    """Shadow first route. Not authoritative: callers keep `select_first_route`."""
    return _select_first_route(
        context, page, gates=CATEGORICAL_GATES, unknown_metrics=unknown_metrics
    )


_OPERATIONAL_REASON_REWRITES = {
    "primary_route_quality_failed": "primary_route_operational_failure",
    "quality_gate_failed": "operational_recovery_exhausted",
}


def decide_escalation_categorical(
    *,
    current_route: Route,
    signal: QualitySignal,
    attempt_number: int,
    max_attempts: int,
    context: RouterContext,
) -> tuple[EscalationDecision, FailureClass]:
    """Shadow escalation. Same ladder as the legacy path with the accept gate replaced.

    Recovery actions are deliberately the legacy ones (the measured recovery policy is
    not re-decided here). What the categorical class adds is the *label*: an exhausted
    operational failure is no longer reported as a failed quality gate.
    """
    decision = _decide_escalation(
        current_route=current_route,
        signal=signal,
        attempt_number=attempt_number,
        max_attempts=max_attempts,
        context=context,
        gates=CATEGORICAL_GATES,
    )
    failure = classify_failure(signal, context=context, current_route=current_route)
    domain = failure_domain(failure)
    if decision.action == EscalationAction.ACCEPT:
        return decision, failure
    reasons = decision.reason_codes
    if domain == FailureDomain.OPERATIONAL:
        reasons = tuple(_OPERATIONAL_REASON_REWRITES.get(code, code) for code in reasons)
    reasons = (*reasons, f"failure_domain:{domain.value}", f"failure_class:{failure.value}")
    return decision.model_copy(update={"reason_codes": reasons}), failure


# --- cost shadow (the real caller of expected_verified_cost) -----------------------


class CostShadowDecision(ContractModel):
    """Expected-verified-cost choice recorded beside the incumbent, never acted on."""

    authority: Literal["zero"] = "zero"
    calibrated: Literal[False] = False
    evidence_ref: Annotated[str, Field(min_length=1)]
    selected_route_id: str | None
    ranked: tuple[tuple[str, float], ...]


def shadow_verified_cost(
    candidates: Sequence[RouteCostCandidate],
    *,
    maximum_critical_failure_probability: float,
    evidence_ref: str,
) -> CostShadowDecision:
    """Rank candidate routes by expected verified cost under a critical-failure bound.

    `evidence_ref` must name the receipt the probabilities and costs come from. With
    no receipt there is no input to rank, so it raises rather than invent one.
    """
    if not evidence_ref.strip():
        raise ValueError("verified-cost shadow needs the evidence_ref of its cost inputs")
    pool = tuple(candidates)
    chosen = select_expected_verified_cost(
        pool, maximum_critical_failure_probability=maximum_critical_failure_probability
    )
    eligible = sorted(
        (
            item
            for item in pool
            if item.critical_failure_probability <= maximum_critical_failure_probability
        ),
        key=lambda item: (item.expected_verified_cost, item.route_id),
    )
    return CostShadowDecision(
        evidence_ref=evidence_ref,
        selected_route_id=chosen.route_id if chosen is not None else None,
        ranked=tuple((item.route_id, item.expected_verified_cost) for item in eligible),
    )


# --- the comparison record ---------------------------------------------------------


class EscalationShadow(ContractModel):
    legacy_action: EscalationAction
    legacy_route: Route | None
    legacy_reasons: tuple[str, ...]
    shadow_action: EscalationAction
    shadow_route: Route | None
    shadow_reasons: tuple[str, ...]
    failure_class: FailureClass
    failure_domain: FailureDomain


class ShadowComparison(ContractModel):
    """What the shadow said next to what the legacy gate decided. Authority is zero."""

    schema_version: Literal["router-core-shadow/1"] = SHADOW_SCHEMA
    authority: Literal["zero"] = "zero"
    page_index0: int
    technical_class: PageTechnicalClass
    unmeasured_metrics: tuple[str, ...]
    legacy_route: Route
    legacy_reasons: tuple[str, ...]
    legacy_credits: float
    shadow_route: Route
    shadow_reasons: tuple[str, ...]
    shadow_credits: float
    escalation: EscalationShadow | None = None
    cost: CostShadowDecision | None = None
    # decision-level differences; reason-code and credit differences are listed apart
    decision_differences: tuple[str, ...]
    annotation_differences: tuple[str, ...]

    @property
    def decisions_agree(self) -> bool:
        return not self.decision_differences


def compare_page_decision(
    *,
    context: RouterContext,
    page: PageMetrics,
    unknown_metrics: frozenset[str] = frozenset(),
    signal: QualitySignal | None = None,
    current_route: Route | None = None,
    attempt_number: int = 1,
    max_attempts: int = 2,
    cost_candidates: Sequence[RouteCostCandidate] | None = None,
    cost_evidence_ref: str | None = None,
    maximum_critical_failure_probability: float = 0.01,
    enabled: bool | None = None,
) -> ShadowComparison | None:
    """Run the legacy and categorical gates side by side. None when the flag is off.

    The legacy decision is recomputed by the authoritative functions and is never
    altered; the caller keeps using its own. Raises on invalid input instead of
    returning a partial comparison.
    """
    if not (shadow_enabled() if enabled is None else enabled):
        return None
    if cost_candidates and not cost_evidence_ref:
        raise ValueError("cost_candidates need cost_evidence_ref")

    legacy = select_first_route(context, page)
    shadow = select_first_route_categorical(context, page, unknown_metrics=unknown_metrics)
    legacy_credits = legacy.expected_credits
    shadow_credits = shadow.expected_credits

    decision_diff: list[str] = []
    annotation_diff: list[str] = []
    if legacy.route != shadow.route:
        decision_diff.append("first_route")
    if legacy.require_cross_check != shadow.require_cross_check:
        decision_diff.append("cross_check_required")
    if legacy.requires_visual_parse != shadow.requires_visual_parse:
        decision_diff.append("visual_parse_required")
    if legacy.reason_codes != shadow.reason_codes:
        annotation_diff.append("first_route_reasons")
    if legacy_credits != shadow_credits:
        annotation_diff.append("first_route_credits")

    escalation: EscalationShadow | None = None
    if signal is not None:
        route = current_route if current_route is not None else legacy.route
        legacy_esc = decide_escalation(
            current_route=route,
            signal=signal,
            attempt_number=attempt_number,
            max_attempts=max_attempts,
            context=context,
        )
        shadow_esc, failure = decide_escalation_categorical(
            current_route=route,
            signal=signal,
            attempt_number=attempt_number,
            max_attempts=max_attempts,
            context=context,
        )
        if legacy_esc.action != shadow_esc.action:
            decision_diff.append("escalation_action")
        if legacy_esc.route != shadow_esc.route:
            decision_diff.append("escalation_route")
        if legacy_esc.attempt_number != shadow_esc.attempt_number:
            decision_diff.append("escalation_attempt")
        if legacy_esc.reason_codes != shadow_esc.reason_codes:
            annotation_diff.append("escalation_reasons")
        escalation = EscalationShadow(
            legacy_action=legacy_esc.action,
            legacy_route=legacy_esc.route,
            legacy_reasons=legacy_esc.reason_codes,
            shadow_action=shadow_esc.action,
            shadow_route=shadow_esc.route,
            shadow_reasons=shadow_esc.reason_codes,
            failure_class=failure,
            failure_domain=failure_domain(failure),
        )

    cost = (
        shadow_verified_cost(
            cost_candidates,
            maximum_critical_failure_probability=maximum_critical_failure_probability,
            evidence_ref=cost_evidence_ref or "",
        )
        if cost_candidates
        else None
    )
    return ShadowComparison(
        page_index0=page.page_index0,
        technical_class=classify_page(page, unknown_metrics=unknown_metrics),
        unmeasured_metrics=tuple(sorted(unknown_metrics)),
        legacy_route=legacy.route,
        legacy_reasons=legacy.reason_codes,
        legacy_credits=legacy_credits,
        shadow_route=shadow.route,
        shadow_reasons=shadow.reason_codes,
        shadow_credits=shadow_credits,
        escalation=escalation,
        cost=cost,
        decision_differences=tuple(decision_diff),
        annotation_differences=tuple(annotation_diff),
    )


def shadow_evidence_payload(
    **comparison_arguments: Any,
) -> dict[str, Any] | None:
    """JSON-safe shadow record for a caller that persists routing evidence.

    None when the flag is off (the caller then adds no key, so its output is
    byte-identical). A failure is recorded as `{"status": "error", "error": <type>}`
    with no page content, and never propagates: the shadow has zero authority and must
    not fail or delay the authoritative path.
    """
    try:
        comparison = compare_page_decision(**comparison_arguments)
    except Exception as error:  # flag off never reaches here: it returns None first
        return {"status": "error", "error": type(error).__name__}
    if comparison is None:
        return None
    return {"status": "ok", **comparison.model_dump(mode="json", by_alias=False)}


__all__ = [
    "CATEGORICAL_GATES",
    "LEGACY_GATES",
    "SHADOW_FLAG",
    "SHADOW_SCHEMA",
    "CostShadowDecision",
    "EscalationShadow",
    "FailureClass",
    "FailureDomain",
    "ShadowComparison",
    "classify_failure",
    "compare_page_decision",
    "decide_escalation_categorical",
    "failure_domain",
    "select_first_route_categorical",
    "shadow_enabled",
    "shadow_evidence_payload",
    "shadow_verified_cost",
]
