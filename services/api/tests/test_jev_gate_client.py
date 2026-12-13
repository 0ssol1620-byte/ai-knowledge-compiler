"""jev-omni HTTP client: the payload allowlist, locked by captured transport.

Every test here runs against ``httpx.MockTransport``; no paid call is made.
The properties pinned are the subprocessors premise at wire level (rendered
page image + fixed processing metadata, no filename or account identity),
the RTR-13 calibrated prompt hash, and fail-closed behaviour before and
after egress.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import zlib
from types import SimpleNamespace

import httpx
import pytest
from akc_api.jev_gate_client import (
    GATE_CHOICES,
    GATE_INSTRUCTION,
    JevGateClient,
    build_gate_payload,
    gate_prompt_sha256,
)
from akc_api.page_gate_runtime import PageGateConfig, default_gate_client
from akc_router.page_gate import (
    GATE_MODEL_ID,
    GATE_PROMPT_SHA256,
    GATE_VOCABULARY,
    GateFingerprint,
    GateState,
    judge_gate_response,
)
from pydantic import SecretStr

TEST_KEY = "test-opengateway-key"
SENTINELS = ("secret-file.pdf", "tenant-123", "11111111-1111-1111-1111-111111111111")


def _png(extra_chunks: tuple[tuple[bytes, bytes], ...] = ()) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    parts.extend(chunk(kind, data) for kind, data in extra_chunks)
    parts.extend([chunk(b"IDAT", idat), chunk(b"IEND", b"")])
    return b"".join(parts)


IMAGE = _png()
IMAGE_SHA256 = hashlib.sha256(IMAGE).hexdigest()
PINNED = GateFingerprint(prompt_sha256=GATE_PROMPT_SHA256)


def _body(
    *,
    verdict: str = "V_DEGRADED",
    probabilities: dict[str, float] | None = None,
    input_tokens: int = 455,
    model: str = GATE_MODEL_ID,
) -> dict[str, object]:
    probs = probabilities or {
        "V_CLEAN": 0.05,
        "V_TABLE_DENSE": 0.05,
        "V_DEGRADED": 0.85,
        "V_NON_TEXT": 0.03,
        "V_UNREADABLE": 0.02,
    }
    return {
        "id": "req-jev-1",
        "model": model,
        "usage": {"input_tokens": input_tokens},
        "answers": {
            "page_category": {"choice": verdict, "probabilities": probs},
        },
    }


def _client(handler: object) -> tuple[JevGateClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)  # type: ignore[operator]

    transport = httpx.MockTransport(capture)
    http_client = httpx.AsyncClient(transport=transport)
    client = JevGateClient(
        api_key=SecretStr(TEST_KEY),
        base_url="https://apis.opengateway.ai",
        client=http_client,
    )
    return client, requests


def test_prompt_constants_recompute_to_the_calibrated_pin() -> None:
    assert gate_prompt_sha256() == GATE_PROMPT_SHA256
    assert tuple(GATE_CHOICES) == tuple(member.value for member in GATE_VOCABULARY)
    assert GATE_INSTRUCTION


async def test_captured_payload_is_exactly_the_allowlist() -> None:
    client, requests = _client(lambda request: httpx.Response(200, json=_body()))
    response = await client.classify(
        image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
    )
    assert response.state is GateState.SCORED
    assert judge_gate_response(response).margin.value == "SURE"
    assert response.request_id == "req-jev-1"
    assert response.fingerprint.pinned is True

    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://apis.opengateway.ai/v1/decisions"
    assert TEST_KEY not in str(request.url)
    assert request.headers["authorization"] == f"Bearer {TEST_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept"] == "application/json"
    # Only framing headers beyond the two this module sets; no identity.
    assert set(request.headers) <= {
        "authorization",
        "content-type",
        "accept",
        "host",
        "content-length",
        "accept-encoding",
        "connection",
        "user-agent",
    }

    payload = json.loads(request.content)
    assert set(payload) == {"model", "state", "questions", "images", "extra"}
    assert payload["model"] == GATE_MODEL_ID
    assert payload["state"] == "A rendered document page image is attached."
    assert set(payload["questions"]) == {"page_category"}
    question = payload["questions"]["page_category"]
    assert set(question) == {"type", "instructions", "criteria"}
    assert question["type"] == "choice"
    assert question["instructions"] == GATE_INSTRUCTION
    assert question["criteria"] == GATE_CHOICES
    assert payload["extra"] == {"debug": ["routing"]}
    assert len(payload["images"]) == 1
    assert base64.b64decode(payload["images"][0], validate=True) == IMAGE
    wire = json.dumps(
        {key: value for key, value in payload.items() if key != "images"},
        sort_keys=True,
    )
    for sentinel in (*SENTINELS, TEST_KEY):
        assert sentinel not in wire


@pytest.mark.parametrize(
    ("verdict", "top1", "margin"),
    [("V_CLEAN", 0.70, "UNSURE"), ("V_CLEAN", 0.80, "SURE")],
)
async def test_v_clean_guard_flows_through_the_policy_judge(
    verdict: str, top1: float, margin: str
) -> None:
    rest = (1.0 - top1) / 4
    probabilities = {member.value: rest for member in GATE_VOCABULARY}
    probabilities[verdict] = top1
    client, _ = _client(
        lambda request: httpx.Response(
            200, json=_body(verdict=verdict, probabilities=probabilities)
        )
    )
    response = await client.classify(
        image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
    )
    assert judge_gate_response(response).margin.value == margin


async def test_served_model_mismatch_is_named_by_the_judge() -> None:
    client, _ = _client(
        lambda request: httpx.Response(200, json=_body(model="other/model"))
    )
    response = await client.classify(
        image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
    )
    result = judge_gate_response(response)
    assert result.state is GateState.ERROR_CONTRACT
    assert "GATE_MODEL_ID_MISMATCH" in result.reason_codes
    assert response.input_tokens == 455  # real cost still settles


async def test_token_floor_means_the_image_was_not_attached() -> None:
    client, _ = _client(
        lambda request: httpx.Response(200, json=_body(input_tokens=120))
    )
    response = await client.classify(
        image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
    )
    result = judge_gate_response(response)
    assert result.state is GateState.ERROR_CONTRACT
    assert result.reason_codes == ("GATE_IMAGE_NOT_ATTACHED",)


@pytest.mark.parametrize(
    ("image", "sha256", "fingerprint"),
    [
        # Unpinned prompt: refused before egress, no spend.
        (IMAGE, IMAGE_SHA256, GateFingerprint()),
        # Digest mismatch.
        (IMAGE, "0" * 64, PINNED),
        # Metadata-bearing PNG: a text chunk is where a filename hides.
        (
            _png(((b"tEXt", b"Title\x00secret-file.pdf"),)),
            hashlib.sha256(_png(((b"tEXt", b"Title\x00secret-file.pdf"),))).hexdigest(),
            PINNED,
        ),
        # Not a PNG at all.
        (b"fake-page-png-bytes", hashlib.sha256(b"fake-page-png-bytes").hexdigest(), PINNED),
    ],
)
async def test_pre_egress_refusals_send_nothing(
    image: bytes, sha256: str, fingerprint: GateFingerprint
) -> None:
    client, requests = _client(lambda request: httpx.Response(200, json=_body()))
    response = await client.classify(
        image=image, image_sha256=sha256, fingerprint=fingerprint
    )
    assert response.state is GateState.ERROR_CONTRACT
    assert response.input_tokens == 0
    assert requests == []


async def test_timeout_raises_so_the_reservation_books_its_upper_bound() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    client, _ = _client(handler)
    with pytest.raises(TimeoutError):
        await client.classify(
            image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
        )


async def test_http_failure_raises_status_only_never_the_key_or_body() -> None:
    client, _ = _client(
        lambda request: httpx.Response(503, text=f"echo {TEST_KEY} secret-file.pdf")
    )
    with pytest.raises(RuntimeError) as caught:
        await client.classify(
            image=IMAGE, image_sha256=IMAGE_SHA256, fingerprint=PINNED
        )
    assert "503" in str(caught.value)
    assert TEST_KEY not in str(caught.value)
    assert "secret-file.pdf" not in str(caught.value)


def test_build_payload_refuses_invalid_images() -> None:
    with pytest.raises(ValueError):
        build_gate_payload(b"")
    with pytest.raises(ValueError):
        build_gate_payload(b"not a png")


def test_constructor_refuses_empty_key_and_plaintext() -> None:
    with pytest.raises(ValueError):
        JevGateClient(api_key="", base_url="https://apis.opengateway.ai")
    with pytest.raises(ValueError):
        JevGateClient(api_key=TEST_KEY, base_url="http://apis.opengateway.ai")


def test_default_gate_client_is_none_without_a_key() -> None:
    assert default_gate_client(PageGateConfig()) is None
    assert default_gate_client(PageGateConfig(opengateway_api_key=SecretStr("  "))) is None
    assert (
        default_gate_client(
            PageGateConfig(
                opengateway_api_key=SecretStr(TEST_KEY),
                opengateway_base_url="http://apis.opengateway.ai",
            )
        )
        is None
    )
    client = default_gate_client(
        PageGateConfig(opengateway_api_key=SecretStr(TEST_KEY))
    )
    assert isinstance(client, JevGateClient)


def test_config_from_settings_reads_the_key_defensively() -> None:
    assert PageGateConfig.from_settings(SimpleNamespace()).opengateway_api_key is None
    assert (
        PageGateConfig.from_settings(
            SimpleNamespace(opengateway_api_key="  ")
        ).opengateway_api_key
        is None
    )
    from_str = PageGateConfig.from_settings(
        SimpleNamespace(opengateway_api_key=f" {TEST_KEY} ")
    )
    assert from_str.opengateway_api_key is not None
    assert from_str.opengateway_api_key.get_secret_value() == TEST_KEY
    assert TEST_KEY not in repr(from_str)
    from_secret = PageGateConfig.from_settings(
        SimpleNamespace(opengateway_api_key=SecretStr(TEST_KEY))
    )
    assert from_secret.opengateway_api_key is not None
    assert from_secret.opengateway_base_url == "https://apis.opengateway.ai"
