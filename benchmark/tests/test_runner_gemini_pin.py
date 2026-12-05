"""Gemini model ids: an alias or an unpinned id is refused before any call (RTR-6 review N1)."""

from __future__ import annotations

import pytest

from benchmark.runners import gemini_api
from benchmark.runners.base import RunnerUnavailable

ALIASES = [
    "gemini-2.5-flash-latest",  # matches _PINNED: only the explicit "latest" clause refuses it
    "gemini-2-pro-latest",
    "gemini-3-latest-preview",
    "gemini-latest",
    "GEMINI-2.5-FLASH-latest",
]
UNPINNED = ["gemini-pro", "gemini", "models/gemini-4-hydrogen", "gemini-4-hydrogen ", ""]


@pytest.mark.parametrize("model", ALIASES + UNPINNED)
def test_alias_or_unpinned_model_is_refused(model: str) -> None:
    with pytest.raises(RunnerUnavailable):
        gemini_api.check_model(model, None)


def test_a_missing_model_is_refused_there_is_no_default() -> None:
    with pytest.raises(RunnerUnavailable, match="explicit model id"):
        gemini_api.check_model(None, None)


def test_the_alias_in_the_endpoint_path_is_refused_too() -> None:
    url = "https://gemini.example/v1beta/models/gemini-2.5-flash-latest:generateContent"
    with pytest.raises(RunnerUnavailable):
        gemini_api.check_model(None, url)


def test_a_pinned_id_is_accepted() -> None:
    assert gemini_api.check_model("gemini-4-hydrogen", None) == "gemini-4-hydrogen"


@pytest.mark.parametrize("model", ALIASES)
def test_run_refuses_an_alias_before_any_request(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-test-0000")

    def no_network(*_a: object, **_k: object) -> None:
        raise AssertionError("a request was attempted for an alias")

    monkeypatch.setattr("benchmark.runners.vlm.post_bytes", no_network)
    with pytest.raises(RunnerUnavailable):
        gemini_api.run(
            {"benchmark_case_id": "p1"},
            endpoint="https://gemini.example/v1beta/models/x:generateContent",
            model=model,
            allow_network=True,
            thinking_config={"thinkingBudget": 0},
            media_resolution="MEDIA_RESOLUTION_HIGH",
        )
