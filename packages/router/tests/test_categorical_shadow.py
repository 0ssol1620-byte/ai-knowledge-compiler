"""Shadow of the router's scalar gates: contract, failure classes, replay harness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from akc_router import (
    LEGACY_GATES,
    UNMEASURABLE_VISUAL_METRICS,
    EscalationAction,
    FailureClass,
    FailureDomain,
    FeatureFlags,
    PageMetrics,
    PageTechnicalClass,
    ProcessingMode,
    QualitySignal,
    RiskTier,
    Route,
    RouteCostCandidate,
    RouterContext,
    classify_failure,
    classify_page,
    compare_page_decision,
    decide_escalation,
    decide_escalation_categorical,
    failure_domain,
    replay_file,
    replay_records,
    select_first_route,
    select_first_route_categorical,
    shadow_enabled,
    shadow_evidence_payload,
    shadow_verified_cost,
)
from akc_router.shadow_replay import main as replay_main

WORKER_UNKNOWN = frozenset(UNMEASURABLE_VISUAL_METRICS)


def page(**overrides: Any) -> PageMetrics:
    values: dict[str, Any] = {
        "page_index0": 0,
        "width": 1000,
        "height": 1400,
        "native_text_chars": 0,
        "native_word_count": 0,
        "native_block_count": 0,
        "native_text_coverage": 0.0,
        "image_coverage": 0.9,
        "invalid_unicode_ratio": 0.0,
        "replacement_char_ratio": 0.0,
        "whitespace_anomaly_score": 0.0,
        "native_reading_order_score": 0.0,
        "estimated_columns": 1,
        "table_density": 0.0,
        "formula_density": 0.0,
        "chart_probability": 0.0,
        "handwriting_probability": 0.0,
        "rotation_degrees": 0,
        "skew_degrees": 0.0,
        "blur_score": 0.0,
        "contrast_score": 1.0,
        "small_text_score": 0.0,
        "script_distribution": {"Latin": 1.0},
        "suspected_prompt_injection": False,
    }
    values.update(overrides)
    return PageMetrics.model_validate(values)


def hpd_context(**overrides: Any) -> RouterContext:
    values: dict[str, Any] = {
        "mode": ProcessingMode.SPEED,
        "dominant_language": "en",
        "feature_flags": FeatureFlags(hpd_enabled=True, paddle_fast_enabled=True),
        "ready_routes": frozenset(
            {Route.NATIVE, Route.HPD_FAST, Route.PADDLE_FAST, Route.PADDLE_VL}
        ),
    }
    values.update(overrides)
    return RouterContext(**values)


# --- classify_page: an unprovable class is UNKNOWN -----------------------------------


def test_scan_page_with_unmeasured_handwriting_is_unknown_not_handwritten_or_scan() -> None:
    scan = page(handwriting_probability=0.5, blur_score=0.5, small_text_score=0.5)
    assert classify_page(scan) is PageTechnicalClass.HANDWRITTEN  # the defect, kept for old callers
    assert classify_page(scan, unknown_metrics=WORKER_UNKNOWN) is PageTechnicalClass.UNKNOWN


@pytest.mark.parametrize(
    "overrides",
    [
        {"image_coverage": 0.95},  # photo document
        {"native_text_chars": 50, "image_coverage": 0.3},  # mixed
        {"image_coverage": 0.6},  # scan text
    ],
)
def test_every_visual_class_is_unknown_while_its_preconditions_are_unmeasured(
    overrides: dict[str, Any],
) -> None:
    measured = classify_page(page(**overrides))
    assert measured is not PageTechnicalClass.UNKNOWN
    assert classify_page(page(**overrides), unknown_metrics=WORKER_UNKNOWN) is (
        PageTechnicalClass.UNKNOWN
    )


def test_measured_inputs_are_still_classified_when_only_blur_is_unmeasured() -> None:
    assert (
        classify_page(page(image_coverage=0.6), unknown_metrics=frozenset({"blur_score"}))
        is PageTechnicalClass.SCAN_TEXT
    )


def test_native_page_keeps_its_class_when_visual_metrics_are_unmeasured() -> None:
    native = page(
        native_text_chars=500,
        native_text_coverage=0.2,
        native_reading_order_score=0.9,
        image_coverage=0.1,
        handwriting_probability=0.5,
    )
    assert classify_page(native, unknown_metrics=WORKER_UNKNOWN) is PageTechnicalClass.NATIVE_CLEAN


def test_unrecognised_unknown_metric_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="names no unmeasurable metric"):
        classify_page(page(), unknown_metrics=frozenset({"handwritting_probability"}))


# --- failure classes: operational vs semantic ----------------------------------------


def test_operational_failure_outranks_the_empty_output_it_caused() -> None:
    context = RouterContext()
    signal = QualitySignal(provider_failure=True, empty_output=True)
    failure = classify_failure(signal, context=context, current_route=Route.NATIVE)
    assert failure is FailureClass.PROVIDER_FAILURE
    assert failure_domain(failure) is FailureDomain.OPERATIONAL
    empty = classify_failure(
        QualitySignal(empty_output=True), context=context, current_route=Route.NATIVE
    )
    assert failure_domain(empty) is FailureDomain.SEMANTIC


def test_unavailable_route_is_operational_and_unreadable_source_is_source() -> None:
    context = RouterContext()
    assert (
        classify_failure(QualitySignal(), context=context, current_route=Route.PADDLE_VL)
        is FailureClass.ROUTE_UNAVAILABLE
    )
    assert (
        classify_failure(
            QualitySignal(unreadable=True), context=context, current_route=Route.NATIVE
        )
        is FailureClass.UNREADABLE_SOURCE
    )


def test_exhausted_operational_failure_is_not_reported_as_a_failed_quality_gate() -> None:
    context = RouterContext(ready_routes=frozenset({Route.NATIVE, Route.PADDLE_VL}))
    signal = QualitySignal(provider_failure=True)
    kwargs: dict[str, Any] = {
        "current_route": Route.NATIVE,
        "signal": signal,
        "attempt_number": 2,
        "max_attempts": 2,
        "context": context,
    }
    legacy = decide_escalation(**kwargs)
    shadow, failure = decide_escalation_categorical(**kwargs)
    assert (legacy.action, legacy.route) == (shadow.action, shadow.route)
    assert "primary_route_quality_failed" in legacy.reason_codes
    assert "primary_route_operational_failure" in shadow.reason_codes
    assert "failure_domain:operational" in shadow.reason_codes
    assert failure is FailureClass.PROVIDER_FAILURE


def test_semantic_failure_keeps_the_quality_failed_label() -> None:
    context = RouterContext(ready_routes=frozenset({Route.NATIVE, Route.PADDLE_VL}))
    shadow, failure = decide_escalation_categorical(
        current_route=Route.NATIVE,
        signal=QualitySignal(),
        attempt_number=1,
        max_attempts=2,
        context=context,
    )
    assert "primary_route_quality_failed" in shadow.reason_codes
    assert "failure_domain:semantic" in shadow.reason_codes
    assert failure is FailureClass.QUALITY_GATE_NOT_PASSED


def test_attempt_counts_still_fail_loudly() -> None:
    with pytest.raises(ValueError, match="attempt counts"):
        decide_escalation_categorical(
            current_route=Route.NATIVE,
            signal=QualitySignal(),
            attempt_number=0,
            max_attempts=1,
            context=RouterContext(),
        )


# --- the accept gate: no score is read -------------------------------------------------


def test_accept_without_a_score_threshold_and_tier_by_corroboration() -> None:
    context = RouterContext()
    base: dict[str, Any] = {
        "current_route": Route.NATIVE,
        "attempt_number": 1,
        "max_attempts": 2,
        "context": context,
    }
    corroborated = QualitySignal(passed=True, score=0.83, agreement_numeric=1.0)
    legacy = decide_escalation(signal=corroborated, **base)
    shadow, _ = decide_escalation_categorical(signal=corroborated, **base)
    assert legacy.action is shadow.action is EscalationAction.ACCEPT
    # the legacy tier follows the score (0.83 < 0.90); the shadow's follows evidence
    assert legacy.reason_codes == ("quality_gate_passed_with_warnings",)
    assert shadow.reason_codes == ("quality_gate_passed",)

    uncorroborated = QualitySignal(passed=True, score=0.95)
    legacy = decide_escalation(signal=uncorroborated, **base)
    shadow, _ = decide_escalation_categorical(signal=uncorroborated, **base)
    assert legacy.reason_codes == ("quality_gate_passed",)
    assert shadow.reason_codes == ("quality_gate_passed_with_warnings",)


def test_incomplete_source_evidence_blocks_the_shadow_accept_only() -> None:
    signal = QualitySignal(passed=True, score=0.95, source_evidence_complete=False)
    comparison = compare_page_decision(
        context=RouterContext(),
        page=page(native_text_chars=500, native_text_coverage=0.2, native_reading_order_score=0.9),
        signal=signal,
        enabled=True,
    )
    assert comparison is not None and comparison.escalation is not None
    assert comparison.escalation.legacy_action is EscalationAction.ACCEPT
    assert comparison.escalation.shadow_action is not EscalationAction.ACCEPT
    assert "escalation_action" in comparison.decision_differences
    assert not comparison.decisions_agree


def test_score_is_never_read_by_the_categorical_accept_gate() -> None:
    # model_copy skips validation: a passed signal with a nonsense score must not matter
    signal = QualitySignal(passed=True, score=0.95).model_copy(update={"score": None})
    shadow, _ = decide_escalation_categorical(
        current_route=Route.NATIVE,
        signal=signal,
        attempt_number=1,
        max_attempts=2,
        context=RouterContext(),
    )
    assert shadow.action is EscalationAction.ACCEPT
    assert LEGACY_GATES.accept_reason(signal) is None


# --- first route: HPD gate and credit tier ---------------------------------------------


def test_hpd_gate_agrees_on_a_plain_measured_scan() -> None:
    context = hpd_context()
    plain = page(image_coverage=0.6)
    assert select_first_route(context, plain).route is Route.HPD_FAST
    assert select_first_route_categorical(context, plain).route is Route.HPD_FAST


def test_hpd_gate_disagrees_where_a_scalar_hid_a_structural_class() -> None:
    context = hpd_context()
    table_scan = page(image_coverage=0.8, table_density=0.3)
    assert select_first_route(context, table_scan).route is Route.HPD_FAST  # difficulty 35 < 65
    assert select_first_route_categorical(context, table_scan).route is Route.PADDLE_FAST
    comparison = compare_page_decision(context=context, page=table_scan, enabled=True)
    assert comparison is not None
    assert comparison.technical_class is PageTechnicalClass.TABLE_HEAVY
    assert "first_route" in comparison.decision_differences


def test_hpd_fails_closed_when_handwriting_was_never_measured() -> None:
    context = hpd_context()
    scan = page(image_coverage=0.6, handwriting_probability=0.5)
    shadow = select_first_route_categorical(context, scan, unknown_metrics=WORKER_UNKNOWN)
    assert shadow.route is Route.PADDLE_FAST


def test_credit_tier_prices_an_unknown_page_as_complex() -> None:
    context = RouterContext(ready_routes=frozenset({Route.PADDLE_VL}), feature_flags=FeatureFlags())
    scan = page(image_coverage=0.6)
    legacy = select_first_route(context, scan)
    known = select_first_route_categorical(context, scan)
    unknown = select_first_route_categorical(context, scan, unknown_metrics=WORKER_UNKNOWN)
    assert legacy.expected_credits == known.expected_credits == 1.0
    assert unknown.expected_credits == 1.5


# --- the flag and the record ------------------------------------------------------------


def test_shadow_is_off_unless_the_flag_is_exactly_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAVONEL_ROUTER_CORE_SHADOW", raising=False)
    assert shadow_enabled() is False
    assert compare_page_decision(context=RouterContext(), page=page()) is None
    assert shadow_evidence_payload(context=RouterContext(), page=page()) is None
    for value in ("true", "0", "", "yes"):
        monkeypatch.setenv("TAVONEL_ROUTER_CORE_SHADOW", value)
        assert shadow_enabled() is False
    monkeypatch.setenv("TAVONEL_ROUTER_CORE_SHADOW", "1")
    payload = shadow_evidence_payload(context=RouterContext(), page=page())
    assert payload is not None and payload["status"] == "ok"
    assert payload["authority"] == "zero"
    assert json.dumps(payload)  # JSON-safe


def test_payload_records_an_error_without_page_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAVONEL_ROUTER_CORE_SHADOW", "1")
    payload = shadow_evidence_payload(
        context=RouterContext(), page=page(), unknown_metrics=frozenset({"nonsense"})
    )
    assert payload == {"status": "error", "error": "ValueError"}


def test_shadow_never_changes_the_legacy_decision() -> None:
    context = hpd_context()
    scan = page(image_coverage=0.8, table_density=0.3)
    before = select_first_route(context, scan)
    compare_page_decision(context=context, page=scan, enabled=True)
    assert select_first_route(context, scan) == before


# --- expected verified cost: the caller ------------------------------------------------


def test_verified_cost_shadow_names_its_evidence_and_is_uncalibrated() -> None:
    cheap_risky = RouteCostCandidate("cheap", 1, 1, 0.5, 10, 0.1, 100)
    stable = RouteCostCandidate("stable", 3, 1, 0.01, 10, 0.001, 100)
    decision = shadow_verified_cost(
        (cheap_risky, stable),
        maximum_critical_failure_probability=0.01,
        evidence_ref="test-fixture",
    )
    assert decision.selected_route_id == "stable"
    assert [route for route, _ in decision.ranked] == ["stable"]
    assert decision.calibrated is False
    assert decision.authority == "zero"
    with pytest.raises(ValueError, match="evidence_ref"):
        shadow_verified_cost((stable,), maximum_critical_failure_probability=0.01, evidence_ref=" ")


def test_comparison_carries_the_cost_shadow_only_with_evidence() -> None:
    stable = RouteCostCandidate("stable", 3, 1, 0.01, 10, 0.001, 100)
    with pytest.raises(ValueError, match="cost_evidence_ref"):
        compare_page_decision(
            context=RouterContext(), page=page(), cost_candidates=(stable,), enabled=True
        )
    comparison = compare_page_decision(
        context=RouterContext(),
        page=page(),
        cost_candidates=(stable,),
        cost_evidence_ref="test-fixture",
        enabled=True,
    )
    assert comparison is not None and comparison.cost is not None
    assert comparison.cost.selected_route_id == "stable"


def test_invalid_cost_inputs_cannot_reach_a_decision() -> None:
    with pytest.raises(ValueError, match="finite"):
        RouteCostCandidate("bad", float("nan"), 0, 0, 0, 0, 0)


# --- replay harness --------------------------------------------------------------------


def _grid_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    contexts = {
        "balanced": RouterContext(ready_routes=frozenset({Route.NATIVE, Route.PADDLE_VL})),
        "speed-hpd": hpd_context(),
        "high-risk": RouterContext(
            risk_tier=RiskTier.HIGH, ready_routes=frozenset({Route.NATIVE, Route.PADDLE_VL})
        ),
    }
    pages = {
        "native": page(
            native_text_chars=500,
            native_text_coverage=0.2,
            native_reading_order_score=0.9,
            image_coverage=0.1,
        ),
        "plain-scan": page(image_coverage=0.6),
        "table-scan": page(image_coverage=0.8, table_density=0.3),
        "sentinel-scan": page(image_coverage=0.6, handwriting_probability=0.5),
    }
    signals: dict[str, QualitySignal | None] = {
        "none": None,
        "pass-corroborated": QualitySignal(passed=True, score=0.83, agreement_numeric=1.0),
        "pass-plain": QualitySignal(passed=True, score=0.95),
        "provider": QualitySignal(provider_failure=True),
        "empty": QualitySignal(empty_output=True),
        "numeric": QualitySignal(critical_numeric_mismatch=True),
        "unreadable": QualitySignal(unreadable=True),
        "incomplete": QualitySignal(passed=True, score=0.95, source_evidence_complete=False),
    }
    for c_name, context in contexts.items():
        for p_name, metrics in pages.items():
            unknown = sorted(WORKER_UNKNOWN) if p_name == "sentinel-scan" else []
            for s_name, signal in signals.items():
                records.append(
                    {
                        "id": f"{c_name}/{p_name}/{s_name}",
                        "context": context.model_dump(mode="json"),
                        "page": metrics.model_dump(mode="json"),
                        "unknownMetrics": unknown,
                        "signal": signal.model_dump(mode="json") if signal else None,
                        "attemptNumber": 1,
                        "maxAttempts": 2,
                    }
                )
    return records


def test_replay_over_the_grid_reports_every_disagreement_and_fails_none_silently() -> None:
    report = replay_records(_grid_records())
    assert report.records == report.replayed == 96
    assert report.unreplayable == ()
    assert report.decisions_agree + report.decisions_disagree == report.replayed
    # decision-level differences come only from the two documented causes: the HPD
    # gate (first_route) and incomplete source evidence (escalation_*)
    assert set(report.decision_difference_counts) <= {
        "first_route",
        "escalation_action",
        "escalation_route",
        "escalation_attempt",
    }
    assert report.decision_difference_counts["first_route"] > 0
    assert report.decision_difference_counts["escalation_action"] > 0
    # operational and semantic classes both appear, and reason-only drift is separate
    assert {"provider_failure", "empty_output", "critical_numeric_mismatch"} <= set(
        report.failure_class_counts
    )
    assert report.annotation_only > 0
    assert report.samples


def test_replay_file_binds_the_input_hash_and_surfaces_bad_records(tmp_path: Path) -> None:
    good = _grid_records()[:3]
    path = tmp_path / "records.jsonl"
    lines = [json.dumps(r) for r in good] + ["{not json", json.dumps({"id": "no-context"})]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = replay_file(path)
    assert report.records == 5 and report.replayed == 3
    assert {u.record_id for u in report.unreplayable} == {"line-4", "no-context"}
    assert report.input_sha256 is not None and len(report.input_sha256) == 64
    assert replay_main([str(path), "--out", str(tmp_path / "out.json")]) == 2
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["records"] == 5


def test_replay_cli_exit_codes(tmp_path: Path) -> None:
    clean = tmp_path / "clean.jsonl"
    clean.write_text(json.dumps(_grid_records()[0]) + "\n", encoding="utf-8")
    assert replay_main([str(clean), "--out", str(tmp_path / "r.json")]) == 0
    assert replay_main([str(tmp_path / "missing.jsonl")]) == 2
