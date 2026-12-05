"""Claude on Anthropic's Messages API (``POST /v1/messages``), one page image per request.

Model id: ``claude-sonnet-5-5`` only, by exact string. The models page lists that one string as
both the API id and the alias and names no dated snapshot (intake register row
``hosted_anthropic_claude``), so the pin cannot come from the request: the receipt records the
id the FIRST RESPONSE reports (``served_model_id``) and a response naming any other id is
refused (``served_model_differs``). A new id is added to ``GA_MODEL_IDS`` by a reviewed change,
never matched by a pattern; ``latest`` spellings, dated forms and unknown ids are refused before
any call.

Pinned and recorded: ``anthropic-version`` header (``API_VERSION``), ``temperature`` 0, the
prompt every other API arm gets, the page as a base64 image block from ``vlm.page_image`` (the
same renderer, scale and pixel cap every candidate gets), ``max_tokens``. The key
(``ANTHROPIC_API_KEY``) travels in the ``x-api-key`` header only; ``run`` opens with the shared
door (``base.guarded``) and everything after it runs inside the exit guard.

Two kinds of failure, never mixed. SEMANTIC: the model answered and declined or cut off
(``model_refusal`` for ``stop_reason: refusal``, ``output_token_cutoff``, an unexpected stop
reason, an empty completion): a result, recorded, never retried (a retry would sample the same
decision again and spend again). OPERATIONAL: HTTP 429, 5xx (529 overloaded included) or a
transport timeout: retried up to ``len(RETRY_DELAYS) + 1`` attempts with the fixed delays below,
then a failure row ``provider_unavailable_exhausted`` that carries the attempt count. A refusal
of the request itself (no network authority, host not allow-listed, endpoint shape) is not
operational and is raised at once, as everywhere else.

Token usage (``input_tokens``, ``output_tokens``) is recorded per call in
``metrics.receipt.usage`` for the cost table; no price is applied here.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable, Collection
from typing import Any

from .base import RunnerConfig, RunnerUnavailable, guarded
from .vlm import GENERIC_PROMPT, ResponseRefused, exchange, failure, render_settings

PROVIDER = "anthropic_messages"
CREDENTIAL = "ANTHROPIC_API_KEY"
API_VERSION = "2023-06-01"  # the anthropic-version header; a new value is a reviewed change
PROMPT = GENERIC_PROMPT
GENERATION = {"temperature": 0.0, "max_tokens": 8192}
GA_MODEL_IDS = frozenset({"claude-sonnet-5-5"})
# The ids a response may name for each pinned id: exact strings (alias == id on the models page).
SERVED_IDS: dict[str, frozenset[str]] = {"claude-sonnet-5-5": frozenset({"claude-sonnet-5-5"})}
# Seconds to wait before attempt 2, 3, ...: bounded and fixed so a run's cost and duration are.
RETRY_DELAYS: tuple[float, ...] = (2.0, 8.0)
RETRY_STATUSES = frozenset({429})  # raised as RunnerUnavailable by exchange; 5xx arrive as rows
UNAVAILABLE = "benchmark provider is unavailable"  # base.request_bytes / vlm.exchange text
EXHAUSTED = (
    "provider_unavailable_exhausted"  # == benchmark.screen.hosted.EXHAUSTED (a test pins it)
)


def accepted_ids(model: str, served_ids: Collection[str] | None) -> frozenset[str]:
    allowed = SERVED_IDS.get(model) if isinstance(model, str) else None
    if allowed is None:
        raise RunnerUnavailable("anthropic model id is not a pinned id")
    if served_ids is None:
        return frozenset({model})
    if not isinstance(served_ids, (list, tuple, set, frozenset)) or not served_ids:
        raise RunnerUnavailable("served ids are a non-empty collection of exact ids")
    if not all(isinstance(s, str) for s in served_ids) or not set(served_ids) <= allowed:
        raise RunnerUnavailable("a served id is not on the reviewed list")
    return frozenset(served_ids)


def config(
    *, revision: str | None = None, model: str | None = None, api_version: str | None = None
) -> dict[str, Any]:
    if revision:
        raise RunnerUnavailable("a hosted model is pinned by model id; revision must be empty")
    if not isinstance(model, str) or not model:
        raise RunnerUnavailable("anthropic runner requires an explicit model id")
    if model not in GA_MODEL_IDS:
        raise RunnerUnavailable("anthropic model id is an alias or not a pinned id")
    if api_version is not None and api_version != API_VERSION:
        raise RunnerUnavailable("anthropic-version is pinned; another value is refused")
    return {
        "provider": PROVIDER,
        "model": model,
        "api_version": API_VERSION,
        "prompt": PROMPT,
        "prompt_source": "generic: hosted model, no vendor document-parsing prompt pinned",
        "generation": dict(GENERATION),
        "input_mode": "page_image_base64",
        "model_pin": "first_response_reported_id",
        **render_settings(),
    }


def request_body(pinned: dict[str, Any], mime: str, image: bytes) -> dict[str, Any]:
    return {
        "model": pinned["model"],
        **pinned["generation"],
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime,
                            "data": base64.b64encode(image).decode("ascii"),
                        },
                    },
                    {"type": "text", "text": pinned["prompt"]},
                ],
            }
        ],
    }


def _extract(
    accepted: frozenset[str], served: list[str]
) -> Callable[[dict[str, Any]], tuple[str, Any, bool]]:
    def extract(response: dict[str, Any]) -> tuple[str, Any, bool]:
        model = response.get("model")
        if model not in accepted:
            raise ResponseRefused("served_model_differs")
        served.append(model)
        if response.get("type") != "message":
            raise ResponseRefused("malformed_response")
        stop = response.get("stop_reason")
        if stop == "refusal":
            raise ResponseRefused("model_refusal")  # a decision, not an outage: never retried
        if stop == "max_tokens":
            raise ResponseRefused("output_token_cutoff")
        if stop != "end_turn":
            raise ResponseRefused("finish_reason_not_stop")
        content = response.get("content")
        if not isinstance(content, list):
            raise ResponseRefused("malformed_response")
        texts = []
        for block in content:
            if not isinstance(block, dict) or not isinstance(block.get("type"), str):
                raise ResponseRefused("malformed_response")
            if block["type"] != "text":
                continue  # thinking and other non-page blocks are not transcription
            if not isinstance(block.get("text"), str):
                raise ResponseRefused("malformed_response")
            texts.append(block["text"])
        return "".join(texts), response.get("usage"), True  # id equals the pinned id

    return extract


def _reason(row: dict[str, Any]) -> str | None:
    found = row.get("failure")
    reason = found.get("reason") if isinstance(found, dict) else None
    return reason if isinstance(reason, str) else None


def run(
    case: dict[str, Any],
    *,
    endpoint: str | None,
    revision: str | None = None,
    allow_network: bool = False,
    model: str | None = None,
    served_ids: Collection[str] | None = None,
    api_version: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    transport: Callable[..., tuple[int, str, bytes]] | None = None,
) -> dict[str, Any]:
    def body(key: str | None) -> dict[str, Any]:  # after the door, inside the exit guard
        if not key:
            raise RunnerUnavailable("ANTHROPIC_API_KEY is not set")
        pinned = config(revision=revision, model=model, api_version=api_version)
        run_config = RunnerConfig(PROVIDER, pinned["model"], endpoint, allow_network)
        accepted = accepted_ids(pinned["model"], served_ids)

        def build(mime: str, image: bytes) -> tuple[dict[str, Any], dict[str, str]]:
            headers = {"x-api-key": key, "anthropic-version": API_VERSION}
            return request_body(pinned, mime, image), headers

        last = "none"
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS), start=1):
            if delay:
                sleep(delay)
            served: list[str] = []
            try:
                row = exchange(
                    run_config,
                    case,
                    build=build,
                    extract=_extract(accepted, served),
                    receipt_base=pinned,
                    unavailable_statuses=RETRY_STATUSES,
                    transport=transport,
                )
            except RunnerUnavailable as exc:
                if str(exc) != UNAVAILABLE:  # a refusal of the request itself, not an outage
                    raise
                last = "provider_unavailable"
                continue
            reason = _reason(row)
            if reason is not None and reason.startswith("http_5"):
                last = reason
                continue
            receipt = row["receipt"] if "failure" in row else row["metrics"]["receipt"]
            receipt.update(
                attempts=attempt,
                api_version=API_VERSION,
                served_model_id=served[0] if served else None,
            )
            return row
        return failure(
            run_config,
            case,
            EXHAUSTED,
            {**pinned, "attempts": len(RETRY_DELAYS) + 1, "last_operational": last},
        )

    return guarded(CREDENTIAL, endpoint, PROVIDER, case, body, model_revision=model)
