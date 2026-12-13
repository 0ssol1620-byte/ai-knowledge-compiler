"""Excluded OCR readers must never map to a servable route.

Policy 2026-12-08: jev-omni gate + Mistral OCR 4, nothing else. A registry
row naming an excluded reader is not an approved route and fails closed.
"""

from types import SimpleNamespace

from akc_api.routing_runtime import _registry_route, _route_enabled
from akc_router import FeatureFlags, Route


def test_excluded_reader_identities_map_to_no_route() -> None:
    for endpoint, model_id in [
        ("hpd_fast_ep", "hpd_parsing_1b"),
        ("paddle_fast_ep", "paddle_fast_model"),
        ("unlimited_ep", "unlimited_ocr"),
        ("ovisocr2_reader", "OvisOCR2"),
        ("ovisocr3_reader", "OvisOCR3"),
        ("infinity_parser2_flash", "Infinity-Parser2-Flash"),
        ("mineru_ep", "mineru_vlm"),
    ]:
        assert _registry_route(SimpleNamespace(endpoint=endpoint, model_id=model_id)) is None


def test_admitted_and_interim_identities_still_map() -> None:
    assert (
        _registry_route(SimpleNamespace(endpoint="mistral_ep", model_id="mistral-ocr-4-1"))
        == Route.MISTRAL_FALLBACK
    )
    assert (
        _registry_route(SimpleNamespace(endpoint="paddle_ocr_ep", model_id="paddleocr_vl_1_6"))
        == Route.PADDLE_VL
    )


def test_mistral_route_requires_flag_and_external_consent() -> None:
    closed = FeatureFlags()
    assert not _route_enabled(Route.MISTRAL_FALLBACK, closed, external_allowed=True)
    opened = FeatureFlags(external_fallback_enabled=True)
    assert not _route_enabled(Route.MISTRAL_FALLBACK, opened, external_allowed=False)
    assert _route_enabled(Route.MISTRAL_FALLBACK, opened, external_allowed=True)
