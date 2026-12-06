"""Anthropic Messages runner against a fake transport only: no network, no key, no spend."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from benchmark.run_benchmark import parser_output_validator
from benchmark.runners import anthropic_messages as am
from benchmark.runners.base import RunnerUnavailable

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = parser_output_validator(ROOT / "benchmark" / "manifest.yaml")
URL = "https://api.anthropic.example/v1/messages"
MODEL = "claude-sonnet-5-5"
KEY = "sk-ant-FAKE-in-process-0000000000000000"
IMAGE = b"\x89PNG fake page bytes"


def case() -> dict[str, Any]:
    return {
        "benchmark_case_id": "page-1",
        "page_index": 0,
        "source": {"content_type": "image/png", "bytes_base64": base64.b64encode(IMAGE).decode()},
    }


def message(**over: Any) -> bytes:
    body: dict[str, Any] = {
        "id": "msg_x",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "# Page\n\n| a | b |"}],
        "usage": {"input_tokens": 1500, "output_tokens": 420, "cache_read_input_tokens": 0},
    }
    body.update(over)
    return json.dumps(body).encode()


class Wire:
    """Answers in order; an Exception in the list is raised; the last answer repeats."""

    def __init__(self, *answers: tuple[int, bytes] | Exception) -> None:
        self.answers, self.calls = list(answers), []

    def __call__(self, config: Any, body: bytes, headers: dict[str, str], **_: Any):  # type: ignore[no-untyped-def]
        self.calls.append((json.loads(body), dict(headers)))
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer[0], "application/json", answer[1]


def go(
    wire: Wire, monkeypatch: pytest.MonkeyPatch, **kw: Any
) -> tuple[dict[str, Any], list[float]]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    sleeps: list[float] = []
    kwargs: dict[str, Any] = {"endpoint": URL, "model": MODEL, "allow_network": True}
    kwargs.update(kw)
    row = am.run(case(), sleep=sleeps.append, transport=wire, **kwargs)
    return row, sleeps


def test_success_pins_request_and_records_the_first_response_id_and_usage(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((200, message()))
    row, sleeps = go(wire, monkeypatch)
    request, headers = wire.calls[0]
    assert request["model"] == MODEL and request["temperature"] == 0.0
    blocks = request["messages"][0]["content"]
    assert [b["type"] for b in blocks] == ["image", "text"]
    assert blocks[0]["source"]["data"] == base64.b64encode(IMAGE).decode()
    assert headers["anthropic-version"] == am.API_VERSION and headers["x-api-key"] == KEY
    receipt = row["metrics"]["receipt"]
    assert receipt["served_model_id"] == MODEL and receipt["api_version"] == am.API_VERSION
    assert receipt["usage"] == {
        "input_tokens": 1500,
        "output_tokens": 420,
        "cache_read_input_tokens": 0,
    }
    assert receipt["attempts"] == 1 and receipt["revision_attested"] is True
    assert row["text"].startswith("# Page") and sleeps == []
    assert not list(VALIDATOR.iter_errors(row))
    assert KEY not in json.dumps(row)


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-latest",
        "claude-sonnet-5-5-latest",
        "claude-sonnet-5",
        "claude-sonnet-5-5-20261201",
        "claude-opus-5-5",
        "CLAUDE-SONNET-5-5",
        "",
        None,
    ],
)
def test_alias_dated_unknown_or_missing_model_is_refused_before_any_request(
    model: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = Wire((200, message()))
    with pytest.raises(RunnerUnavailable):
        go(wire, monkeypatch, model=model)
    assert wire.calls == []


def test_another_anthropic_version_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = Wire((200, message()))
    with pytest.raises(RunnerUnavailable, match="pinned"):
        go(wire, monkeypatch, api_version="2099-01-01")
    assert wire.calls == []


def test_a_response_naming_another_model_is_a_semantic_failure_not_retried(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((200, message(model="claude-sonnet-5-5-20261201")))
    row, sleeps = go(wire, monkeypatch)
    assert row["failure"]["reason"] == "served_model_differs"
    assert len(wire.calls) == 1 and sleeps == []


def test_refusal_is_semantic_and_never_retried(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((200, message(stop_reason="refusal", content=[])))
    row, sleeps = go(wire, monkeypatch)
    assert row["failure"]["reason"] == "model_refusal"
    assert len(wire.calls) == 1 and sleeps == []
    assert row["receipt"]["http_status"] == 200  # an answer, not an outage


@pytest.mark.parametrize(
    "stop,reason",
    [("max_tokens", "output_token_cutoff"), ("pause_turn", "finish_reason_not_stop")],
)
def test_other_stops_are_semantic(stop: str, reason: str, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    row, _ = go(Wire((200, message(stop_reason=stop))), monkeypatch)
    assert row["failure"]["reason"] == reason


def test_rate_limit_then_overload_then_success_is_retried_and_recorded(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((429, b"{}"), (529, b"{}"), (200, message()))
    row, sleeps = go(wire, monkeypatch)
    assert len(wire.calls) == 3 and sleeps == list(am.RETRY_DELAYS)
    assert row["metrics"]["receipt"]["attempts"] == 3


def test_persistent_5xx_ends_in_a_bounded_operational_failure(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((500, b"{}"))
    row, sleeps = go(wire, monkeypatch)
    assert row["failure"]["reason"] == am.EXHAUSTED
    assert row["receipt"]["attempts"] == len(am.RETRY_DELAYS) + 1
    assert row["receipt"]["last_operational"] == "http_500"
    assert len(wire.calls) == 3 and sleeps == list(am.RETRY_DELAYS)


def test_persistent_timeout_is_operational_and_bounded(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire(RunnerUnavailable(am.UNAVAILABLE))
    row, _ = go(wire, monkeypatch)
    assert row["failure"]["reason"] == am.EXHAUSTED
    assert row["receipt"]["last_operational"] == "provider_unavailable"


def test_a_4xx_other_than_429_is_a_recorded_http_failure_not_retried(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((400, b'{"error":"bad"}'))
    row, sleeps = go(wire, monkeypatch)
    assert row["failure"]["reason"] == "http_400" and len(wire.calls) == 1 and sleeps == []


def test_a_refusal_of_the_request_itself_is_raised_at_once_not_retried(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire(RunnerUnavailable("benchmark endpoint host is not allowlisted"))
    with pytest.raises(RunnerUnavailable, match="allowlisted"):
        go(wire, monkeypatch)
    assert len(wire.calls) == 1


def test_no_key_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    wire = Wire((200, message()))
    with pytest.raises(RunnerUnavailable, match="not set"):
        am.run(case(), endpoint=URL, model=MODEL, allow_network=True, transport=wire)
    assert wire.calls == []


def test_without_a_fake_transport_the_real_path_still_needs_network_authority(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    with pytest.raises(RunnerUnavailable, match="allow-network"):
        am.run(case(), endpoint=URL, model=MODEL, allow_network=False)


def test_a_response_echoing_the_key_is_withheld(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    wire = Wire((200, message(content=[{"type": "text", "text": f"the key is {KEY}"}])))
    row, _ = go(wire, monkeypatch)
    assert KEY not in json.dumps(row) and row["failure"]["reason"] == "credential_in_result"


def test_config_records_every_pin_a_receipt_needs() -> None:
    pinned = am.config(model=MODEL)
    assert pinned["api_version"] == am.API_VERSION and pinned["generation"]["temperature"] == 0.0
    assert pinned["model_pin"] == "first_response_reported_id" and pinned["prompt"]
    with pytest.raises(RunnerUnavailable, match="revision must be empty"):
        am.config(model=MODEL, revision="a" * 40)
