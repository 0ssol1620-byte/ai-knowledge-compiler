"""The W36-08 gate must refuse what it cannot justify, and say so by name.

Three kinds of test live here. The first binds the module to the pinned policy
artifact, because a threshold or a reader list that nobody re-checks is a
transcription waiting to be wrong. The second is the contract: every way a gate
call can come back wrong has a named state and lands the page on the champion,
never on a paid reader. The third is the part that costs money if it is wrong --
the cap ledger and the shadow log, where a lost line is an under-counted spend
and a broken chain is an invented one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from akc_router.engine import select_first_route
from akc_router.models import ProcessingMode, Route, RouterContext
from akc_router.page_gate import (
    ADMITTED_ARMS,
    GATE_PROMPT_SHA256,
    GATE_VOCABULARY,
    GATE_VOCABULARY_SHA256,
    READER_REGISTRY,
    W36_POLICY_VERSION,
    AdmissionDecision,
    GateFingerprint,
    GateMargin,
    GatePriceSnapshot,
    GateResponse,
    GateResult,
    GateState,
    PageGatePolicy,
    PageGateVerdict,
    ReaderNotAdmitted,
    TenantClass,
    W36Reader,
    W36RouteDecision,
    admit_gate,
    decide_page_route,
    inadmissible_result,
    judge_gate_response,
    load_policy_artifact,
    policy_artifact_path,
    require_admitted_reader,
    vocabulary_sha256,
)
from akc_router.page_gate_telemetry import (
    BudgetExceeded,
    GateCapLedger,
    GateShadowLog,
    InvalidAmount,
    JournalError,
    SettlementExceeded,
    build_shadow_entry,
    micro_from_usd,
    route_for_reader,
    shadow_record_from_entries,
)
from akc_router.preflight import PageMetrics, RiskTier

REPO_ROOT = Path(__file__).resolve().parents[3]
PAGE_KEY = "a" * 64
IMAGE_KEY = "b" * 64
PINNED_VOCABULARY_SHA256 = "3f68ec9b60902d41868987303bd531df21e3567d8101f7d47c245e8ca3accf82"


def _scanned_page(**overrides: object) -> PageMetrics:
    """A page with no usable text layer: nothing can be read without OCR."""
    base: dict[str, object] = {
        "page_index0": 0,
        "width": 1700,
        "height": 2200,
        "native_text_chars": 0,
        "native_word_count": 0,
        "native_block_count": 0,
        "native_text_coverage": 0.0,
        "image_coverage": 0.95,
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
        "blur_score": 0.1,
        "contrast_score": 0.8,
        "small_text_score": 0.1,
        "script_distribution": {"latin": 1.0},
        "suspected_prompt_injection": False,
    }
    base.update(overrides)
    return PageMetrics(**base)  # type: ignore[arg-type]


def _native_page(**overrides: object) -> PageMetrics:
    """A page whose own text layer passes `native_candidate`."""
    base: dict[str, object] = {
        "native_text_chars": 900,
        "native_word_count": 150,
        "native_block_count": 14,
        "native_text_coverage": 0.42,
        "native_reading_order_score": 0.95,
        "image_coverage": 0.15,
    }
    base.update(overrides)
    return _scanned_page(**base)


def _context(
    *,
    external: bool = True,
    ready: frozenset[Route] = frozenset({Route.NATIVE, Route.MISTRAL_FALLBACK}),
    mode: ProcessingMode = ProcessingMode.BALANCED,
    risk: RiskTier = RiskTier.NORMAL,
    private: bool = False,
    region: str | None = None,
) -> RouterContext:
    return RouterContext(
        mode=mode,
        risk_tier=risk,
        ready_routes=ready,
        data_policy={
            "external_api_allowed": external,
            "private_processing": private,
            "regional_restriction": region,
        },
    )


def _response(
    verdict: str | None = "V_DEGRADED",
    *,
    probabilities: dict[str, float] | None = None,
    state: GateState = GateState.SCORED,
    input_tokens: int = 1381,
    image_sha256: str | None = IMAGE_KEY,
    revision: str | None = None,
    prompt_sha256: str | None = GATE_PROMPT_SHA256,
    vocabulary_sha256: str = GATE_VOCABULARY_SHA256,
) -> GateResponse:
    if probabilities is None:
        probabilities = (
            _sure_probabilities(verdict) if verdict is not None else {"V_CLEAN": 1.0}
        )
    return GateResponse(
        state=state,
        verdict=verdict,
        choice_probabilities=probabilities,
        input_tokens=input_tokens,
        image_sha256=image_sha256,
        fingerprint=GateFingerprint(
            model_revision=revision,
            prompt_sha256=prompt_sha256,
            vocabulary_sha256=vocabulary_sha256,
        ),
    )


def _judged(verdict: str = "V_DEGRADED", **kwargs: object) -> GateResult:
    return judge_gate_response(_response(verdict, **kwargs))  # type: ignore[arg-type]


def _sure_probabilities(winner: str) -> dict[str, float]:
    losers = [member.value for member in GATE_VOCABULARY if member.value != winner]
    share = 0.20 / len(losers)
    return {winner: 0.80, **{loser: share for loser in losers}}


class TestPinnedTerms:
    def test_the_vocabulary_hash_is_the_pinned_one(self) -> None:
        assert vocabulary_sha256() == PINNED_VOCABULARY_SHA256
        assert GATE_VOCABULARY_SHA256 == PINNED_VOCABULARY_SHA256

    def test_the_artifact_beside_the_module_parses_and_agrees(self) -> None:
        artifact = load_policy_artifact()
        assert policy_artifact_path().name == "w36_policy.json"
        assert artifact.policy_version == W36_POLICY_VERSION
        assert artifact.vocabulary == GATE_VOCABULARY
        assert artifact.vocabulary_sha256 == GATE_VOCABULARY_SHA256
        assert artifact.gate_model_id == "sionic-ai/jev-omni"
        # Nothing in the artifact may cite a document this tree does not carry.
        assert (REPO_ROOT / artifact.decision_doc).is_file()
        assert (REPO_ROOT / artifact.result_doc).is_file()

    def test_every_reader_row_matches_the_registry_constant(self) -> None:
        artifact = load_policy_artifact()
        assert tuple(entry.arm_id for entry in artifact.readers) == tuple(READER_REGISTRY)
        for entry in artifact.readers:
            constant = READER_REGISTRY[entry.arm_id]
            # Every number, enum and exclusion must agree; the prose may differ,
            # so the evidence is checked only for citing the same receipt.
            assert entry.model_dump(exclude={"role", "evidence"}) == constant.model_dump(
                exclude={"role", "evidence"}
            )
            assert entry.evidence.split(" ")[0] == constant.evidence.split(" ")[0]

    def test_the_gate_price_is_the_pinned_snapshot(self) -> None:
        artifact = load_policy_artifact()
        assert artifact.gate == GatePriceSnapshot()
        assert artifact.gate.settle_usd_micro_per_call == 18
        assert artifact.gate.reserve_usd_micro_per_call == 413
        assert artifact.gate.cap_usd_micro_per_run == 250_000

    def test_the_artifact_refuses_a_vocabulary_hash_that_does_not_match(self) -> None:
        raw = json.loads(policy_artifact_path().read_text(encoding="utf-8"))
        raw["vocabulary_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="vocabulary hash"):
            from akc_router.page_gate import W36PolicyArtifact

            W36PolicyArtifact.model_validate(raw)


class TestRegistry:
    def test_only_mistral_survives_the_arena(self) -> None:
        assert frozenset({"mistral_ocr_4"}) == ADMITTED_ARMS
        assert require_admitted_reader("mistral_ocr_4").reader is W36Reader.MISTRAL_OCR_4

    @pytest.mark.parametrize(
        ("arm", "code"),
        [
            ("a0_incumbent", "W36_EXCLUDED_H4_REJECTED"),
            ("mineru", "W36_EXCLUDED_DEGRADED_STRATUM_UNUSABLE"),
            ("mineru_vlm", "W36_EXCLUDED_NO_ROUTING_GAIN"),
            ("ovisocr3", "W36_EXCLUDED_NO_ROUTING_GAIN"),
            ("gemini_4_hydrogen", "W36_EXCLUDED_RECITATION_REFUSALS"),
        ],
    )
    def test_an_excluded_arm_is_refused_by_name(self, arm: str, code: str) -> None:
        with pytest.raises(ReaderNotAdmitted) as raised:
            require_admitted_reader(arm)
        assert code in str(raised.value)

    def test_an_unknown_arm_is_not_silently_treated_as_mistral(self) -> None:
        with pytest.raises(ReaderNotAdmitted, match="unknown reader arm"):
            require_admitted_reader("some_new_model")

    def test_every_excluded_entry_carries_its_reason(self) -> None:
        for entry in READER_REGISTRY.values():
            assert (entry.exclusion is None) is entry.admitted


class TestGateContract:
    def test_a_complete_answer_scores_sure(self) -> None:
        result = _judged("V_DEGRADED", probabilities=_sure_probabilities("V_DEGRADED"))
        assert result.state is GateState.SCORED
        assert result.verdict is PageGateVerdict.V_DEGRADED
        assert result.margin is GateMargin.SURE
        assert result.reason_codes == ("GATE_SCORED", "GATE_SURE")
        assert result.top1_probability == pytest.approx(0.80)

    def test_a_thin_lead_is_unsure(self) -> None:
        thin = {"V_DEGRADED": 0.44, "V_CLEAN": 0.41, "V_TABLE_DENSE": 0.15}
        result = _judged("V_DEGRADED", probabilities=thin)
        assert result.margin is GateMargin.UNSURE
        assert "GATE_UNSURE" in result.reason_codes

    def test_a_low_winner_is_unsure_even_with_a_wide_lead(self) -> None:
        flat = {"V_DEGRADED": 0.55, "V_CLEAN": 0.15, "V_TABLE_DENSE": 0.15, "V_NON_TEXT": 0.15}
        assert _judged("V_DEGRADED", probabilities=flat).margin is GateMargin.UNSURE

    def test_an_unpinned_gate_decides_nothing(self) -> None:
        # No revision is required: the API does not expose one and the pin is
        # model + prompt + vocabulary + render (RTR-13).
        assert _judged().state is GateState.SCORED
        unpinned = judge_gate_response(_response(prompt_sha256=None))
        assert unpinned.state is GateState.ERROR_CONTRACT
        assert "GATE_FINGERPRINT_UNPINNED" in unpinned.reason_codes
        assert "GATE_PROMPT_SHA256_MISSING" in unpinned.reason_codes
        drifted = judge_gate_response(_response(prompt_sha256="c" * 64))
        assert "GATE_PROMPT_SHA256_MISMATCH" in drifted.reason_codes

    def test_v_clean_needs_the_calibrated_guard(self) -> None:
        # 0.70 clears the generic sure bar but not the V_CLEAN guard.
        probs = {"V_CLEAN": 0.70, "V_DEGRADED": 0.20, "V_TABLE_DENSE": 0.10}
        assert _judged("V_CLEAN", probabilities=probs).margin is GateMargin.UNSURE
        probs = {"V_CLEAN": 0.75, "V_DEGRADED": 0.15, "V_TABLE_DENSE": 0.10}
        assert _judged("V_CLEAN", probabilities=probs).margin is GateMargin.SURE

    def test_the_token_floor_matches_measured_pages(self) -> None:
        assert _judged(input_tokens=448).state is GateState.SCORED
        result = judge_gate_response(_response(input_tokens=299))
        assert "GATE_IMAGE_NOT_ATTACHED" in result.reason_codes

    def test_a_changed_vocabulary_is_drift_not_a_new_category(self) -> None:
        result = judge_gate_response(_response(vocabulary_sha256="d" * 64))
        assert result.state is GateState.ERROR_CONTRACT
        assert result.reason_codes == ("GATE_VOCABULARY_DRIFT",)

    def test_an_answer_without_an_image_is_thrown_away(self) -> None:
        # jev answers a confident 0.7881 with no image attached, so only the
        # prompt-token count proves it saw the page.
        result = judge_gate_response(_response(input_tokens=120))
        assert result.state is GateState.ERROR_CONTRACT
        assert result.reason_codes == ("GATE_IMAGE_NOT_ATTACHED",)

    def test_a_response_without_an_image_digest_is_a_contract_error(self) -> None:
        result = judge_gate_response(_response(image_sha256=None))
        assert result.reason_codes == ("GATE_IMAGE_DIGEST_MISSING",)

    def test_a_response_without_a_category_is_not_a_default(self) -> None:
        result = judge_gate_response(_response(verdict=None, probabilities={"V_CLEAN": 1.0}))
        assert result.reason_codes == ("GATE_VERDICT_MISSING",)

    def test_a_category_outside_the_vocabulary_is_refused(self) -> None:
        result = judge_gate_response(
            _response("V_EASY", probabilities={"V_EASY": 0.9, "V_CLEAN": 0.1})
        )
        assert result.reason_codes == ("GATE_VERDICT_OUT_OF_VOCABULARY",)

    @pytest.mark.parametrize(
        ("probabilities", "code"),
        [
            ({}, "GATE_PROBABILITIES_MISSING"),
            ({"V_EASY": 0.5, "V_CLEAN": 0.5}, "GATE_PROBABILITIES_OUT_OF_VOCABULARY"),
            ({"V_DEGRADED": 1.4, "V_CLEAN": -0.4}, "GATE_PROBABILITIES_MALFORMED"),
            ({"V_CLEAN": 0.6, "V_TABLE_DENSE": 0.4}, "GATE_VERDICT_NOT_IN_PROBABILITIES"),
            ({"V_DEGRADED": 0.5, "V_CLEAN": 0.2}, "GATE_PROBABILITIES_NOT_NORMALISED"),
        ],
    )
    def test_a_malformed_distribution_is_a_contract_error(
        self, probabilities: dict[str, float], code: str
    ) -> None:
        result = judge_gate_response(_response(probabilities=probabilities))
        assert result.state is GateState.ERROR_CONTRACT
        assert code in result.reason_codes

    def test_transport_states_pass_through_by_name(self) -> None:
        for state in (GateState.OFF_UNREACHABLE, GateState.OFF_TIMEOUT):
            result = judge_gate_response(_response(state=state))
            assert result.state is state
            assert result.reason_codes == (state.value,)
            assert result.verdict is None

    def test_a_scored_result_without_a_category_cannot_be_built(self) -> None:
        with pytest.raises(ValueError, match="only a SCORED gate names a verdict"):
            GateResult(state=GateState.SCORED, reason_codes=("GATE_SCORED",))
        with pytest.raises(ValueError, match="only a SCORED gate names a verdict"):
            GateResult(
                state=GateState.OFF_TIMEOUT,
                verdict=PageGateVerdict.V_CLEAN,
                reason_codes=("OFF_TIMEOUT",),
            )

    def test_the_policy_is_calibrated_and_frozen(self) -> None:
        policy = PageGatePolicy()
        assert policy.calibrated is True
        assert policy.sure_top1 == 0.60
        assert policy.sure_margin == 0.20
        assert policy.v_clean_min_p == 0.75
        assert policy.image_token_floor == 300
        with pytest.raises(ValueError, match="frozen RTR-13"):
            PageGatePolicy(v_clean_min_p=0.60)


class TestAdmission:
    def test_the_default_tenant_is_closed(self) -> None:
        decision = admit_gate(context=_context(), image_bytes=1_200_000)
        assert decision.admitted is False
        assert "ADMISSION_TENANT_NOT_PUBLIC_RECORD" in decision.reason_codes
        # and the gate state that reaches the table is the named hold
        gate = inadmissible_result(decision)
        assert gate.state is GateState.HOLD_INADMISSIBLE
        routed = decide_page_route(gate=gate, page=_native_page(), context=_context())
        assert routed.reader is W36Reader.DEFAULT
        assert "W36_EGRESS_REFUSED" in routed.reason_codes

    def test_a_public_record_page_on_an_allowing_policy_is_admitted(self) -> None:
        decision = admit_gate(
            context=_context(),
            image_bytes=1_200_000,
            tenant=TenantClass.PUBLIC_RECORD,
        )
        assert decision.admitted is True
        assert decision.reason_codes == ("ADMISSION_ALLOWED",)

    def test_every_refusal_is_stated_not_just_the_first(self) -> None:
        decision = admit_gate(
            context=_context(external=False, private=True),
            image_bytes=0,
        )
        assert decision.admitted is False
        assert decision.reason_codes == (
            "ADMISSION_PRIVATE_PROCESSING",
            "ADMISSION_EXTERNAL_API_NOT_ALLOWED",
            "ADMISSION_TENANT_NOT_PUBLIC_RECORD",
            "ADMISSION_IMAGE_MISSING",
        )

    def test_a_high_risk_page_is_not_sent_out(self) -> None:
        decision = admit_gate(
            context=_context(risk=RiskTier.HIGH),
            image_bytes=1_000,
            tenant=TenantClass.PUBLIC_RECORD,
        )
        assert "ADMISSION_HIGH_RISK_PAGE" in decision.reason_codes

    def test_an_injection_suspect_is_not_sent_out(self) -> None:
        decision = admit_gate(
            context=_context(),
            image_bytes=1_000,
            tenant=TenantClass.PUBLIC_RECORD,
            page=_scanned_page(suspected_prompt_injection=True),
        )
        assert "ADMISSION_SUSPECTED_PROMPT_INJECTION" in decision.reason_codes

    def test_an_unknown_region_is_not_sent_out(self) -> None:
        decision = admit_gate(
            context=_context(region="eu-only"),
            image_bytes=1_000,
            tenant=TenantClass.PUBLIC_RECORD,
        )
        assert "ADMISSION_REGION_UNKNOWN" in decision.reason_codes

    def test_an_oversized_image_is_refused_before_the_call(self) -> None:
        decision = admit_gate(
            context=_context(),
            image_bytes=21 * 1024 * 1024,
            tenant=TenantClass.PUBLIC_RECORD,
        )
        assert decision.reason_codes == ("ADMISSION_IMAGE_TOO_LARGE",)

    def test_an_admitted_page_still_needs_a_call(self) -> None:
        with pytest.raises(ValueError, match="needs a gate call"):
            inadmissible_result(
                AdmissionDecision(admitted=True, reason_codes=("ADMISSION_ALLOWED",))
            )


class TestRoutingTable:
    def _route(self, verdict: str, page: PageMetrics, **kw: object):
        gate = _judged(verdict, probabilities=_sure_probabilities(verdict), **kw)  # type: ignore[arg-type]
        return decide_page_route(gate=gate, page=page, context=_context())

    def test_a_clean_page_with_a_text_layer_is_read_for_free(self) -> None:
        routed = self._route("V_CLEAN", _native_page())
        assert routed.reader is W36Reader.NATIVE_TEXT
        assert routed.ocr_required is False

    def test_a_degraded_image_over_a_sound_text_layer_stays_native(self) -> None:
        routed = self._route("V_DEGRADED", _native_page())
        assert routed.reader is W36Reader.NATIVE_TEXT
        assert "W36_DEGRADED_IMAGE_TEXT_LAYER_INTACT" in routed.reason_codes

    def test_a_dense_table_goes_out_even_with_a_text_layer(self) -> None:
        routed = self._route("V_TABLE_DENSE", _native_page(table_density=0.30))
        assert routed.reader is W36Reader.MISTRAL_OCR_4
        assert routed.ocr_required is True

    @pytest.mark.parametrize("verdict", ["V_CLEAN", "V_DEGRADED", "V_TABLE_DENSE"])
    def test_a_page_without_a_text_layer_goes_to_mistral(self, verdict: str) -> None:
        routed = self._route(verdict, _scanned_page())
        assert routed.reader is W36Reader.MISTRAL_OCR_4
        assert routed.reason_codes == ("W36_MISTRAL_OCR_4", f"W36_{verdict}")

    def test_an_unreadable_page_is_held_not_paid_for(self) -> None:
        routed = self._route("V_UNREADABLE", _scanned_page())
        assert routed.reader is W36Reader.HOLD
        assert routed.ocr_required is False
        assert routed.reason_codes == ("W36_HOLD_UNREADABLE_SOURCE",)

    def test_a_page_kind_outside_the_corpus_is_held(self) -> None:
        routed = self._route("V_NON_TEXT", _scanned_page())
        assert routed.reader is W36Reader.HOLD
        assert routed.reason_codes == ("W36_HOLD_PAGE_KIND_NOT_ADMITTED",)

    def test_an_unsure_gate_leaves_the_champion(self) -> None:
        gate = _judged(
            "V_DEGRADED",
            probabilities={"V_DEGRADED": 0.46, "V_CLEAN": 0.44, "V_TABLE_DENSE": 0.10},
        )
        routed = decide_page_route(gate=gate, page=_scanned_page(), context=_context())
        assert routed.reader is W36Reader.DEFAULT
        assert "W36_GATE_UNSURE_DEFAULT_CHAMPION" in routed.reason_codes

    @pytest.mark.parametrize("state", [GateState.OFF_UNREACHABLE, GateState.OFF_TIMEOUT])
    def test_a_gate_that_is_off_changes_nothing(self, state: GateState) -> None:
        routed = decide_page_route(
            gate=judge_gate_response(_response(state=state)),
            page=_scanned_page(),
            context=_context(),
        )
        assert routed.reader is W36Reader.DEFAULT
        assert state.value in routed.reason_codes

    def test_a_contract_error_changes_nothing(self) -> None:
        routed = decide_page_route(
            gate=judge_gate_response(_response(prompt_sha256=None)),
            page=_scanned_page(),
            context=_context(),
        )
        assert routed.reader is W36Reader.DEFAULT
        assert "GATE_FINGERPRINT_UNPINNED" in routed.reason_codes

    def test_the_same_gate_result_always_gives_the_same_route(self) -> None:
        gate = _judged("V_DEGRADED", probabilities=_sure_probabilities("V_DEGRADED"))
        first = decide_page_route(gate=gate, page=_scanned_page(), context=_context())
        second = decide_page_route(gate=gate, page=_scanned_page(), context=_context())
        assert first == second

    def test_a_reader_that_is_not_the_ocr_reader_cannot_claim_ocr(self) -> None:
        gate = _judged("V_CLEAN", probabilities=_sure_probabilities("V_CLEAN"))
        with pytest.raises(ValueError, match="only the OCR reader requires OCR"):
            W36RouteDecision(
                reader=W36Reader.HOLD,
                ocr_required=True,
                gate=gate,
                reason_codes=("W36_HOLD_PAGE_KIND_NOT_ADMITTED",),
            )


class TestRouteDecision:
    def _routed(self, verdict: str, page: PageMetrics, **kw: object):
        gate = _judged(verdict, probabilities=_sure_probabilities(verdict), **kw)  # type: ignore[arg-type]
        return decide_page_route(gate=gate, page=page, context=_context())

    def test_mistral_becomes_the_external_fallback_route(self) -> None:
        decision = self._routed("V_DEGRADED", _scanned_page()).as_route_decision(
            context=_context(), page=_scanned_page()
        )
        assert decision.route is Route.MISTRAL_FALLBACK
        assert decision.requires_visual_parse is True
        assert decision.require_cross_check is False
        assert decision.max_attempts == 2
        assert decision.policy_version == W36_POLICY_VERSION
        assert "W36_MISTRAL_OCR_4" in decision.reason_codes

    def test_mistral_unready_fails_closed_instead_of_using_something_else(self) -> None:
        decision = self._routed("V_DEGRADED", _scanned_page()).as_route_decision(
            context=_context(ready=frozenset({Route.NATIVE})), page=_scanned_page()
        )
        assert decision.route is Route.UNRESOLVED
        assert "fail_closed_unresolved" in decision.reason_codes

    def test_native_reuses_the_champions_branch(self) -> None:
        dominant = self._routed("V_CLEAN", _native_page())
        decision = dominant.as_route_decision(context=_context(), page=_native_page())
        assert decision.route is Route.NATIVE
        assert "W36_NATIVE_TEXT_LAYER" in decision.reason_codes
        champion_codes = select_first_route(_context(), _native_page()).reason_codes
        assert decision.reason_codes[: len(champion_codes)] == champion_codes

    def test_native_is_not_claimed_when_nothing_native_is_servable(self) -> None:
        dominant = self._routed("V_CLEAN", _native_page())
        context = _context(ready=frozenset())
        decision = dominant.as_route_decision(context=context, page=_native_page())
        assert decision.route is Route.UNRESOLVED

    def test_a_delegated_decision_is_the_champion_verbatim(self) -> None:
        page = _scanned_page()
        gate = judge_gate_response(_response(state=GateState.OFF_UNREACHABLE))
        routed = decide_page_route(gate=gate, page=page, context=_context())
        assert routed.as_route_decision(context=_context(), page=page) == select_first_route(
            _context(), page
        )

    def test_an_unreadable_page_quarantines_and_a_non_text_page_is_unresolved(self) -> None:
        unreadable = self._routed("V_UNREADABLE", _scanned_page()).as_route_decision(
            context=_context(), page=_scanned_page()
        )
        assert unreadable.route is Route.QUARANTINE
        assert unreadable.expected_credits == 0.0
        other = self._routed("V_NON_TEXT", _scanned_page()).as_route_decision(
            context=_context(), page=_scanned_page()
        )
        assert other.route is Route.UNRESOLVED


class TestCapLedger:
    def _ledger(self, tmp_path: Path, cap: int = 250_000) -> GateCapLedger:
        return GateCapLedger(tmp_path / "gate.jsonl", cap_usd_micro=cap, envelope_id="w36-run")

    def test_a_call_reserves_the_upper_bound_and_settles_the_measured_cost(
        self, tmp_path: Path
    ) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        assert ledger.committed_usd_micro == 413
        ledger.settle("gate:p1", usd_micro=micro_from_usd(0.0000174, round_up=True, what="actual"))
        assert ledger.committed_usd_micro == 18
        assert ledger.open_refs() == []

    def test_a_measured_cost_rounds_up(self) -> None:
        assert micro_from_usd(0.0000174, round_up=True, what="actual") == 18
        with pytest.raises(InvalidAmount, match="more than 6 decimals"):
            micro_from_usd(0.0000174, what="plan bound")

    @pytest.mark.parametrize("bad", [True, -1, "0.1", None, float("nan"), 5_000])
    def test_an_unbelievable_amount_is_refused(self, bad: object) -> None:
        with pytest.raises(InvalidAmount):
            micro_from_usd(bad)

    def test_the_cap_refuses_the_call_before_it_is_made(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path, cap=413)
        ledger.reserve("gate:p1", usd_micro=413)
        with pytest.raises(BudgetExceeded, match="cap"):
            ledger.reserve("gate:p2", usd_micro=413)

    def test_an_open_reservation_cannot_be_reserved_twice(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        with pytest.raises(BudgetExceeded, match="open reservation"):
            ledger.reserve("gate:p1", usd_micro=413)

    def test_an_overrun_is_recorded_and_the_spend_stays(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        with pytest.raises(SettlementExceeded):
            ledger.settle("gate:p1", usd_micro=500)
        assert ledger.committed_usd_micro == 500

    def test_a_failed_call_after_sending_books_its_upper_bound(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        ledger.book_upper_bound("gate:p1", reason="http_503")
        assert ledger.committed_usd_micro == 413
        assert ledger.open_refs() == []

    def test_a_paid_reservation_is_never_released_at_zero(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        with pytest.raises(InvalidAmount, match="never released at 0"):
            ledger.release("gate:p1", reason="unsent", usd_micro=0)
        ledger.release("gate:p1", reason="unreachable")
        assert ledger.committed_usd_micro == 413

    def test_the_journal_reloads_and_keeps_its_chain(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        ledger.settle("gate:p1", usd_micro=18)
        reopened = self._ledger(tmp_path)
        assert reopened.committed_usd_micro == 18
        assert reopened.sha256() == ledger.sha256()

    def test_a_tampered_journal_refuses_to_load(self, tmp_path: Path) -> None:
        ledger = self._ledger(tmp_path)
        ledger.reserve("gate:p1", usd_micro=413)
        path = tmp_path / "gate.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[0])
        record["usd_micro"] = 1
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with pytest.raises(JournalError, match="chain"):
            self._ledger(tmp_path)

    def test_settling_a_ref_that_was_never_reserved_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SettlementExceeded, match="no open reservation"):
            self._ledger(tmp_path).settle("gate:p9", usd_micro=18)


class TestShadow:
    def _entry(self, decision, champion: Route = Route.NATIVE, seq: int = 0):
        return build_shadow_entry(
            run_id="run-1",
            seq=seq,
            page_key=PAGE_KEY,
            page=_scanned_page(),
            decision=decision,
            admission=("ADMISSION_ALLOWED",),
            champion_route=champion,
            cost_usd_micro=18,
            image_sha256=IMAGE_KEY,
            input_tokens=1381,
            latency_ms=1420,
        )

    def _mistral(self):
        gate = _judged("V_DEGRADED", probabilities=_sure_probabilities("V_DEGRADED"))
        return decide_page_route(gate=gate, page=_scanned_page(), context=_context())

    def test_a_changed_reader_is_a_divergence(self) -> None:
        entry = self._entry(self._mistral(), champion=Route.NATIVE)
        assert entry.would_route is W36Reader.MISTRAL_OCR_4
        assert entry.divergence is True

    def test_a_delegated_decision_is_not_a_divergence(self) -> None:
        gate = judge_gate_response(_response(state=GateState.OFF_TIMEOUT))
        routed = decide_page_route(gate=gate, page=_scanned_page(), context=_context())
        entry = self._entry(routed, champion=Route.PADDLE_VL)
        assert entry.divergence is False
        assert route_for_reader(W36Reader.DEFAULT, None, Route.PADDLE_VL) is Route.PADDLE_VL

    def test_a_mistral_champion_sees_no_divergence(self) -> None:
        entry = self._entry(self._mistral(), champion=Route.MISTRAL_FALLBACK)
        assert entry.divergence is False

    def test_the_log_round_trips_through_disk(self, tmp_path: Path) -> None:
        log = GateShadowLog(tmp_path / "shadow.jsonl")
        entry = self._entry(self._mistral())
        log.append(entry)
        reopened = GateShadowLog(tmp_path / "shadow.jsonl")
        assert reopened.entries == (entry,)
        assert reopened.entries[0].deterministic_class.value == "PHOTO_DOCUMENT"

    def test_the_log_refuses_a_gap_in_sequence(self, tmp_path: Path) -> None:
        log = GateShadowLog(tmp_path / "shadow.jsonl")
        with pytest.raises(ValueError, match="does not continue"):
            log.append(self._entry(self._mistral(), seq=3))

    def test_a_tampered_shadow_line_refuses_to_load(self, tmp_path: Path) -> None:
        path = tmp_path / "shadow.jsonl"
        log = GateShadowLog(path)
        log.append(self._entry(self._mistral()))
        record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        record["wouldRoute"] = "native_text"
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with pytest.raises(JournalError, match="chain"):
            GateShadowLog(path)

    def test_the_aggregate_is_the_existing_zero_authority_record(self, tmp_path: Path) -> None:
        log = GateShadowLog(tmp_path / "shadow.jsonl")
        log.append(self._entry(self._mistral(), champion=Route.NATIVE, seq=0))
        log.append(self._entry(self._mistral(), champion=Route.MISTRAL_FALLBACK, seq=1))
        record = shadow_record_from_entries(
            log.entries,
            champion_revision="router-1.0.0",
            challenger_revision=W36_POLICY_VERSION,
            evidence_sha256=log.entries[0].page_key,
        )
        assert record.authority == "zero"
        assert record.promotion_eligible is False
        assert record.calibration_status == "awaiting_outcomes"
        assert "ZERO_AUTHORITY" in record.reason_codes
        assert sum(record.challenger_route_mix.values()) == pytest.approx(1.0)
        assert record.challenger_route_mix == {"mistral_fallback": 1.0}

    def test_an_empty_log_cannot_be_presented_as_a_record(self) -> None:
        with pytest.raises(ValueError, match="at least one observation"):
            shadow_record_from_entries(
                (),
                champion_revision="a",
                challenger_revision="b",
                evidence_sha256="0" * 64,
            )
