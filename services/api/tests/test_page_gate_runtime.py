"""W36-08 service wiring: the gate may observe, and only a canary may move.

Every test here pins one fail-closed property of the wiring in
``akc_api.page_gate_runtime``: default off, shadow never changes the route,
customer/private pages are never sent out, an unpinned or unconfigured gate
decides nothing, spend is reserved before it happens, and a canary page the
gate cannot help stays on the deterministic champion.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from akc_api.page_gate_runtime import (
    PageGateConfig,
    PageGateMode,
    default_gate_client,
    evaluate_page_gate,
)
from akc_router import (
    GateCapLedger,
    GateResponse,
    GateShadowLog,
    GateState,
    PageMetrics,
    ProcessingMode,
    Route,
    RouterContext,
    TenantClass,
    W36Reader,
)
from akc_router.page_gate import (
    GATE_PROMPT_SHA256,
    GATE_VOCABULARY_SHA256,
    GateFingerprint,
)
from akc_router.preflight import RiskTier

TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DOCUMENT_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
PAGE_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
IMAGE = b"fake-page-png-bytes"
IMAGE_SHA256 = hashlib.sha256(IMAGE).hexdigest()


def _scanned_page(**overrides: object) -> PageMetrics:
    """A page with no usable text layer: the champion needs a visual parse."""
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


def _context(
    *,
    external: bool = True,
    private: bool = False,
    mode: ProcessingMode = ProcessingMode.BALANCED,
    ready: frozenset[Route] = frozenset(
        {Route.NATIVE, Route.PADDLE_VL, Route.MISTRAL_FALLBACK}
    ),
) -> RouterContext:
    return RouterContext(
        mode=mode,
        risk_tier=RiskTier.NORMAL,
        ready_routes=ready,
        data_policy={
            "external_api_allowed": external,
            "private_processing": private,
            "regional_restriction": None,
        },
    )


def _config(tmp_path: Path, **overrides: object) -> PageGateConfig:
    base: dict[str, object] = {
        "model_revision": "jev-omni@2026-12-13",
        "prompt_sha256": GATE_PROMPT_SHA256,
        "public_record_tenant_ids": frozenset({TENANT_ID}),
        "cap_ledger_path": tmp_path / "cap.jsonl",
        "shadow_log_path": tmp_path / "shadow.jsonl",
    }
    base.update(overrides)
    return PageGateConfig(**base)  # type: ignore[arg-type]


class _FakeClient:
    """A pinned gate client; records every call so egress is assertable."""

    def __init__(
        self,
        *,
        verdict: str = "V_DEGRADED",
        pinned: bool = True,
        error: Exception | None = None,
        input_tokens: int = 1381,
    ) -> None:
        self.calls = 0
        self.verdict = verdict
        self.pinned = pinned
        self.error = error
        self.input_tokens = input_tokens

    async def classify(
        self,
        *,
        image: bytes,
        image_sha256: str,
        fingerprint: GateFingerprint,
    ) -> GateResponse:
        self.calls += 1
        if self.error is not None:
            raise self.error
        vocabulary = ("V_CLEAN", "V_TABLE_DENSE", "V_DEGRADED", "V_NON_TEXT", "V_UNREADABLE")
        probabilities = {verdict: 0.05 for verdict in vocabulary}
        probabilities[self.verdict] = 0.8
        return GateResponse(
            state=GateState.SCORED,
            verdict=self.verdict,
            choice_probabilities=probabilities,
            input_tokens=self.input_tokens,
            latency_ms=120,
            image_sha256=image_sha256,
            request_id="req-1",
            fingerprint=GateFingerprint(
                model_revision=fingerprint.model_revision if self.pinned else None,
                prompt_sha256=fingerprint.prompt_sha256 if self.pinned else None,
                vocabulary_sha256=GATE_VOCABULARY_SHA256,
            ),
        )


async def _evaluate(
    tmp_path: Path,
    *,
    mode: PageGateMode,
    client: _FakeClient | None,
    config: PageGateConfig | None = None,
    context: RouterContext | None = None,
    metrics: PageMetrics | None = None,
    mistral_ready: bool = True,
):
    async def load_image() -> bytes:
        return IMAGE

    return await evaluate_page_gate(
        mode=mode,
        config=config or _config(tmp_path),
        context=context or _context(),
        metrics=metrics or _scanned_page(),
        tenant_id=TENANT_ID,
        document_id=DOCUMENT_ID,
        page_id=PAGE_ID,
        run_id="job-1",
        image_size_bytes=len(IMAGE),
        image_sha256=IMAGE_SHA256,
        image_loader=load_image,
        client=client,
        mistral_ready=mistral_ready,
    )


async def test_off_mode_is_the_champion_and_calls_nothing(tmp_path: Path) -> None:
    client = _FakeClient()
    outcome = await _evaluate(tmp_path, mode=PageGateMode.OFF, client=client)
    assert outcome.effective == outcome.champion
    assert outcome.effective.route is Route.PADDLE_VL
    assert client.calls == 0
    assert outcome.shadow_entry is None
    assert not (tmp_path / "shadow.jsonl").exists()


async def test_shadow_records_divergence_but_never_moves_the_route(
    tmp_path: Path,
) -> None:
    client = _FakeClient()
    outcome = await _evaluate(tmp_path, mode=PageGateMode.SHADOW, client=client)
    assert client.calls == 1
    assert outcome.decision is not None
    assert outcome.decision.reader is W36Reader.MISTRAL_OCR_4
    assert outcome.effective == outcome.champion
    assert outcome.effective.route is Route.PADDLE_VL
    assert "W36_SHADOW_ROUTE_UNCHANGED" in outcome.codes
    entry = outcome.shadow_entry
    assert entry is not None
    assert entry.divergence is True
    assert entry.champion_route is Route.PADDLE_VL
    assert entry.cost_usd_micro == outcome.cost_usd_micro > 0
    assert len(GateShadowLog(tmp_path / "shadow.jsonl")) == 1
    ledger = GateCapLedger(
        tmp_path / "cap.jsonl", cap_usd_micro=250_000, envelope_id="w36-page-gate"
    )
    assert ledger.committed_usd_micro == outcome.cost_usd_micro
    assert ledger.open_refs() == []


async def test_canary_applies_the_gate_when_mistral_is_ready(tmp_path: Path) -> None:
    outcome = await _evaluate(tmp_path, mode=PageGateMode.CANARY, client=_FakeClient())
    assert outcome.effective.route is Route.MISTRAL_FALLBACK
    assert outcome.effective.policy_version == "w36-08-router-1.0.0"


async def test_canary_without_mistral_readiness_stays_on_the_champion(
    tmp_path: Path,
) -> None:
    outcome = await _evaluate(
        tmp_path,
        mode=PageGateMode.CANARY,
        client=_FakeClient(),
        mistral_ready=False,
    )
    assert outcome.effective == outcome.champion
    assert outcome.effective.route is not Route.UNRESOLVED
    assert "W36_MISTRAL_NOT_READY" in outcome.codes


async def test_customer_tenant_is_never_sent_out(tmp_path: Path) -> None:
    client = _FakeClient()
    config = _config(tmp_path, public_record_tenant_ids=frozenset())
    assert config.tenant_class(TENANT_ID) is TenantClass.CUSTOMER
    outcome = await _evaluate(
        tmp_path, mode=PageGateMode.CANARY, client=client, config=config
    )
    assert client.calls == 0
    assert outcome.effective == outcome.champion
    assert "ADMISSION_TENANT_NOT_PUBLIC_RECORD" in outcome.admission_codes


async def test_private_processing_is_never_sent_out(tmp_path: Path) -> None:
    client = _FakeClient()
    outcome = await _evaluate(
        tmp_path,
        mode=PageGateMode.CANARY,
        client=client,
        context=_context(
            external=False,
            private=True,
            mode=ProcessingMode.PRIVATE,
            ready=frozenset({Route.NATIVE, Route.PADDLE_VL}),
        ),
    )
    assert client.calls == 0
    assert outcome.effective == outcome.champion
    assert "ADMISSION_PRIVATE_PROCESSING" in outcome.admission_codes


async def test_unpinned_gate_decides_nothing_even_in_canary(tmp_path: Path) -> None:
    outcome = await _evaluate(
        tmp_path, mode=PageGateMode.CANARY, client=_FakeClient(pinned=False)
    )
    assert outcome.effective == outcome.champion
    assert "GATE_FINGERPRINT_UNPINNED" in outcome.codes


async def test_unconfigured_client_is_a_named_refusal(tmp_path: Path) -> None:
    assert default_gate_client(_config(tmp_path)) is None
    outcome = await _evaluate(tmp_path, mode=PageGateMode.SHADOW, client=None)
    assert outcome.effective == outcome.champion
    assert "W36_GATE_CLIENT_UNCONFIGURED" in outcome.codes
    assert outcome.shadow_entry is not None


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"cap_ledger_path": None}, "W36_CAP_LEDGER_UNCONFIGURED"),
        ({"shadow_log_path": None}, "W36_SHADOW_LOG_UNCONFIGURED"),
        ({"cap_usd_micro": 100}, "W36_CAP_EXHAUSTED"),
    ],
)
async def test_no_cap_or_no_telemetry_means_no_call(
    tmp_path: Path, overrides: dict[str, object], code: str
) -> None:
    client = _FakeClient()
    outcome = await _evaluate(
        tmp_path,
        mode=PageGateMode.CANARY,
        client=client,
        config=_config(tmp_path, **overrides),
    )
    assert client.calls == 0
    assert outcome.effective == outcome.champion
    assert code in outcome.codes


async def test_client_timeout_books_the_reservation_and_fails_up(
    tmp_path: Path,
) -> None:
    outcome = await _evaluate(
        tmp_path,
        mode=PageGateMode.CANARY,
        client=_FakeClient(error=TimeoutError()),
    )
    assert outcome.effective == outcome.champion
    assert "W36_GATE_TIMEOUT" in outcome.codes
    assert outcome.cost_usd_micro == 413
    ledger = GateCapLedger(
        tmp_path / "cap.jsonl", cap_usd_micro=250_000, envelope_id="w36-page-gate"
    )
    assert ledger.committed_usd_micro == 413
    assert ledger.open_refs() == []


async def test_a_second_writer_is_refused_by_the_ledger_lock(tmp_path: Path) -> None:
    (tmp_path / "cap.lock").write_text("pid=1 token=other\n", encoding="utf-8")
    client = _FakeClient()
    outcome = await _evaluate(tmp_path, mode=PageGateMode.CANARY, client=client)
    assert client.calls == 0
    assert outcome.effective == outcome.champion
    assert "W36_CAP_LEDGER_LOCKED" in outcome.codes
    # The other writer's lock is left exactly as found.
    assert "token=other" in (tmp_path / "cap.lock").read_text(encoding="utf-8")


def test_config_from_settings_defaults_closed() -> None:
    config = PageGateConfig.from_settings(SimpleNamespace())
    assert config.public_record_tenant_ids == frozenset()
    assert config.tenant_class(TENANT_ID) is TenantClass.CUSTOMER
    assert config.cap_ledger_path is None
    assert config.shadow_log_path is None
    assert config.fingerprint.pinned is False
    assert config.gate_region_known is False


def test_config_from_settings_parses_only_valid_tenant_ids() -> None:
    config = PageGateConfig.from_settings(
        SimpleNamespace(
            w36_public_record_tenant_ids=f"{TENANT_ID}, not-a-uuid, ",
            w36_gate_model_revision="jev-omni@2026-12-13",
            w36_gate_prompt_sha256=GATE_PROMPT_SHA256,
        )
    )
    assert config.public_record_tenant_ids == frozenset({TENANT_ID})
    assert config.fingerprint.pinned is True


def test_config_from_settings_treats_empty_paths_as_unset() -> None:
    config = PageGateConfig.from_settings(
        SimpleNamespace(
            w36_gate_cap_ledger_path=Path("."),
            w36_gate_shadow_log_path="",
        )
    )
    assert config.cap_ledger_path is None
    assert config.shadow_log_path is None


async def test_a_corrupt_cap_journal_refuses_spend_without_crashing(
    tmp_path: Path,
) -> None:
    (tmp_path / "cap.jsonl").write_text("not json\n", encoding="utf-8")
    client = _FakeClient()
    outcome = await _evaluate(tmp_path, mode=PageGateMode.CANARY, client=client)
    assert client.calls == 0
    assert outcome.effective == outcome.champion
    assert "W36_CAP_LEDGER_UNREADABLE" in outcome.codes
