"""jev-omni HTTP gate client: the one egress path for the W36-08 page gate.

This is the transplant of the RTR-13 calibration runner's exact call shape
into the service tree. The payload is deliberately boring and closed:

* ``model`` is the pinned ``sionic-ai/jev-omni`` id and nothing else; there
  is no provider override, so routing cannot drift away from Sionic.
* ``state`` is a fixed sentence. No filename, tenant, document, page, or
  account identifier is accepted by this API, so none can reach the wire.
* ``questions.page_category`` carries the calibrated instruction and the
  five category criteria verbatim; their hash is the frozen
  ``GATE_PROMPT_SHA256`` and a test recomputes it from these constants.
* ``images`` is the single rendered page PNG, base64. PNG metadata chunks
  (``tEXt``/``iTXt``/``zTXt``/``eXIf``/``iCCP``/``tIME`` and friends) are
  refused before sending: a derived page raster needs none of them, and a
  text chunk is exactly where a filename would hide.
* The only headers this module sets are ``Authorization``, ``Content-Type``,
  and ``Accept: application/json``. The API key lives in the Authorization
  header only and
  is never logged, returned, or embedded in an exception message.

Fail-closed, in order:

* An unpinned fingerprint (model/prompt/vocabulary/render mismatch), a
  digest mismatch, or an invalid/metadata-bearing PNG returns
  ``ERROR_CONTRACT`` *before* any byte leaves the process, so no spend is
  booked for a call that was never made.
* A timeout or transport/HTTP failure raises, because the provider may
  have billed the call; the runtime books the reservation's upper bound
  for raised failures instead of settling at zero.
* A 200 response is passed through unjudged, even out of contract (wrong
  served model, malformed probabilities, missing tokens):
  ``judge_gate_response`` names the exact breach, and the measured
  ``input_tokens`` let the runtime settle the real cost. Thresholds live
  in the router policy, never here.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import struct
import time
from typing import Any

import httpx
from akc_router.page_gate import (
    GATE_MODEL_ID,
    GATE_PROMPT_SHA256,
    MAX_IMAGE_BYTES,
    GateFingerprint,
    GateResponse,
    GateState,
)
from pydantic import SecretStr

#: Calibrated instruction, verbatim from the RTR-13 runner. Changing one
#: character changes the prompt hash and unpins the gate.
GATE_INSTRUCTION = (
    "Classify the visual condition of this document page image "
    "into exactly one category."
)

#: Calibrated category criteria, verbatim and in vocabulary order.
GATE_CHOICES: dict[str, str] = {
    "V_CLEAN": "A sharp, clean printed page with simple body text or a simple table.",
    "V_TABLE_DENSE": (
        "A dense multi-column or complex table page with many numbers and small type."
    ),
    "V_DEGRADED": (
        "A blurred, skewed, noisy or low-contrast page that looks like a poor scan."
    ),
    "V_NON_TEXT": (
        "A page that is mostly a chart, photo, handwriting or form "
        "rather than printed text."
    ),
    "V_UNREADABLE": "A blank page or a page whose content cannot be read at all.",
}

#: Fixed state sentence. It names no document, tenant, or file.
GATE_STATE_TEXT = "A rendered document page image is attached."

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Raster chunks only. Anything that can carry names, timestamps, or
# profiles is refused; a derived page raster needs none of it.
_PNG_ALLOWED_CHUNKS = frozenset(
    {
        b"IHDR",
        b"PLTE",
        b"IDAT",
        b"IEND",
        b"gAMA",
        b"cHRM",
        b"sRGB",
        b"pHYs",
        b"tRNS",
        b"sBIT",
        b"bKGD",
    }
)


def gate_prompt_sha256() -> str:
    """Recompute the calibrated prompt hash from the wire constants."""
    payload = {"instruction": GATE_INSTRUCTION, "choices": GATE_CHOICES}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()


def _png_is_metadata_free(image: bytes) -> bool:
    """True only for a structurally sound PNG with raster chunks only."""
    if not image.startswith(_PNG_SIGNATURE):
        return False
    offset = len(_PNG_SIGNATURE)
    seen_ihdr = seen_iend = False
    while offset < len(image):
        if offset + 12 > len(image):
            return False
        (length,) = struct.unpack(">I", image[offset : offset + 4])
        chunk_type = image[offset + 4 : offset + 8]
        end = offset + 12 + length
        if end > len(image):
            return False
        if chunk_type not in _PNG_ALLOWED_CHUNKS:
            return False
        (crc,) = struct.unpack(">I", image[offset + 8 + length : end])
        if binascii.crc32(image[offset + 4 : offset + 8 + length]) & 0xFFFFFFFF != crc:
            return False
        seen_ihdr |= chunk_type == b"IHDR"
        seen_iend |= chunk_type == b"IEND"
        offset = end
        if seen_iend:
            break
    return seen_ihdr and seen_iend and offset == len(image)


def build_gate_payload(image_png: bytes) -> dict[str, Any]:
    """The exact decisions payload. Raises ValueError on an invalid image."""
    if not image_png or len(image_png) > MAX_IMAGE_BYTES:
        raise ValueError("image size out of range")
    if not _png_is_metadata_free(image_png):
        raise ValueError("image must be a metadata-free PNG")
    return {
        "model": GATE_MODEL_ID,
        "state": GATE_STATE_TEXT,
        "questions": {
            "page_category": {
                "type": "choice",
                "instructions": GATE_INSTRUCTION,
                "criteria": dict(GATE_CHOICES),
            }
        },
        "images": [base64.b64encode(image_png).decode("ascii")],
        "extra": {"debug": ["routing"]},
    }


class JevGateClient:
    """One jev-omni classification call, seam-compatible with GateClient.

    ``api_key``/``base_url`` come from operator settings at construction.
    An injected ``httpx.AsyncClient`` (tests use ``MockTransport``) is used
    as-is and never closed here; without one, a client is created per call
    so a per-job construction cannot leak connections.
    """

    def __init__(
        self,
        *,
        api_key: SecretStr | str,
        base_url: str,
        timeout_seconds: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        if not key or not key.strip():
            raise ValueError("gate client requires an api key")
        if not base_url.startswith("https://"):
            raise ValueError("gate client requires an https base_url")
        self._api_key = key.strip()
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._client = client

    async def classify(
        self,
        *,
        image: bytes,
        image_sha256: str,
        fingerprint: GateFingerprint,
    ) -> GateResponse:
        # Pre-egress refusals: nothing is sent, nothing is spent.
        if not fingerprint.pinned or gate_prompt_sha256() != GATE_PROMPT_SHA256:
            return GateResponse(
                state=GateState.ERROR_CONTRACT,
                image_sha256=image_sha256,
                fingerprint=fingerprint,
            )
        if hashlib.sha256(image).hexdigest() != image_sha256:
            return GateResponse(
                state=GateState.ERROR_CONTRACT,
                image_sha256=image_sha256,
                fingerprint=fingerprint,
            )
        try:
            payload = build_gate_payload(image)
        except ValueError:
            return GateResponse(
                state=GateState.ERROR_CONTRACT,
                image_sha256=image_sha256,
                fingerprint=fingerprint,
            )

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        url = f"{self._base_url}/v1/decisions"
        started = time.monotonic()
        try:
            if self._client is not None:
                response = await self._client.post(
                    url, headers=headers, json=payload, timeout=self._timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            # The provider may have billed this; the runtime books the
            # reservation's upper bound for raised failures.
            raise TimeoutError("jev gate call timed out") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError("jev gate call unreachable") from exc
        latency_ms = int((time.monotonic() - started) * 1000)

        if response.status_code != 200:
            # Status only: the body may echo request material and the key
            # must never ride an exception into a log.
            raise RuntimeError(f"jev gate call failed with HTTP {response.status_code}")

        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return GateResponse(
                state=GateState.ERROR_CONTRACT,
                latency_ms=latency_ms,
                image_sha256=image_sha256,
                fingerprint=fingerprint,
            )

        raw_usage = body.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        raw_tokens = usage.get("input_tokens")
        input_tokens = (
            raw_tokens
            if isinstance(raw_tokens, int) and not isinstance(raw_tokens, bool)
            and raw_tokens >= 0
            else 0
        )
        request_id = body.get("id") if isinstance(body.get("id"), str) else None
        served_model = body.get("model") if isinstance(body.get("model"), str) else None
        # The fingerprint records the call that actually happened: served
        # model from the response, calibrated prompt/vocabulary/render.
        # A revision is recorded only if the provider ever returns one.
        revision = body.get("revision") if isinstance(body.get("revision"), str) else None
        actual = GateFingerprint(
            model_id=served_model or "",
            model_revision=revision,
            prompt_sha256=GATE_PROMPT_SHA256,
            vocabulary_sha256=fingerprint.vocabulary_sha256,
            render_spec=fingerprint.render_spec,
        )

        raw_answers = body.get("answers")
        answers: dict[str, Any] = raw_answers if isinstance(raw_answers, dict) else {}
        raw_answer = answers.get("page_category")
        answer: dict[str, Any] = raw_answer if isinstance(raw_answer, dict) else {}
        raw_verdict = answer.get("choice")
        verdict = raw_verdict if isinstance(raw_verdict, str) else None
        raw_probabilities = answer.get("probabilities")
        raw_probs: dict[str, Any] = (
            raw_probabilities if isinstance(raw_probabilities, dict) else {}
        )
        probabilities = {
            str(name): float(value)
            for name, value in raw_probs.items()
            if isinstance(value, int | float)
            and not isinstance(value, bool)
        }
        # Pass the observation through unjudged, even out of contract:
        # judge_gate_response names the exact breach (served-model
        # mismatch, token floor, probability contract), and the measured
        # tokens let the runtime settle the real cost either way.
        return GateResponse(
            state=GateState.SCORED,
            verdict=verdict,
            choice_probabilities=probabilities,
            input_tokens=input_tokens,
            latency_ms=latency_ms,
            image_sha256=image_sha256,
            request_id=request_id,
            fingerprint=actual,
        )


__all__ = [
    "GATE_CHOICES",
    "GATE_INSTRUCTION",
    "GATE_STATE_TEXT",
    "JevGateClient",
    "build_gate_payload",
    "gate_prompt_sha256",
]
