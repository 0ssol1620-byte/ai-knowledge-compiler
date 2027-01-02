"""Recompiling against a previous world must not be rejected for its own request stamp.

The four collection-wide artifacts hash values that belong to one compile (`requestedAt`,
the request id, `identityState`). Carrying their previous hashes over always diverged when no
unit change reached them: unchanged documents, or a removed document.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from akc_product_core import ProductCoreCompiler
from akc_product_core.contracts import PreviousWorldSnapshot, ProductCoreDocument

from .test_product_core_bridge import RELEASE, _document, _request, _sha
from .test_product_core_native_text import LINES, _text_payload

GLOBAL_ARTIFACTS = {"canonical/model", "knowledge/model", "retrieval/global", "export/package"}


def _compile(documents, request_id, previous=None, hours_later=0):
    request = _request(documents, request_id=request_id, previous=previous)
    request = request.model_copy(
        update={"requested_at": request.requested_at + timedelta(hours=hours_later)}
    )
    return ProductCoreCompiler(core_release_digest=RELEASE).compile(
        request, input_sha256=_sha(request_id)
    )


def _snapshot(result) -> PreviousWorldSnapshot:
    return PreviousWorldSnapshot(
        world_state_id=result.candidate.world_state_id,
        manifest_digest=result.candidate.manifest_digest,
        units=result.candidate.units,
        artifact_hashes=result.candidate.artifact_hashes,
    )


def _pdf_documents() -> tuple[ProductCoreDocument, ...]:
    return (
        _document("a", "Revenue is 100 million won."),
        _document("b", "The board approved the policy."),
    )


def _native_documents() -> tuple[ProductCoreDocument, ...]:
    return (ProductCoreDocument.model_validate(_text_payload(anchor=LINES)),)


def _assert_accepted(result) -> None:
    assert result.receipt.equivalence == "passed"
    assert result.status != "rejected", result.candidate.review_reasons
    rebuilt = {
        target["artifact_id"]
        for target in result.candidate.recompilation["targets"]
        if target["state"] != "current"
    }
    assert rebuilt >= GLOBAL_ARTIFACTS
    assert result.receipt.rebuilt_artifacts == result.candidate.recompilation["rebuild_count"]


@pytest.mark.parametrize("documents", [_pdf_documents(), _native_documents()])
def test_unchanged_documents_recompile_against_the_previous_world(documents) -> None:
    first = _compile(documents, "first")

    second = _compile(documents, "second", _snapshot(first), hours_later=1)

    _assert_accepted(second)
    # Only the collection-wide artifacts are rebuilt; every per-unit artifact is reused.
    assert second.receipt.rebuilt_artifacts == len(GLOBAL_ARTIFACTS)
    third = _compile(documents, "third", _snapshot(second), hours_later=2)
    _assert_accepted(third)


def test_removing_a_document_is_not_rejected() -> None:
    first = _compile(_pdf_documents(), "first")

    _assert_accepted(_compile(_pdf_documents()[:1], "second", _snapshot(first), hours_later=1))


def test_a_stale_per_unit_artifact_is_still_rejected() -> None:
    first = _compile(_pdf_documents(), "first")
    previous = _snapshot(first)
    stale = next(key for key in previous.artifact_hashes if key.startswith("artifact/rag/"))
    previous = previous.model_copy(
        update={"artifact_hashes": {**previous.artifact_hashes, stale: "sha256:" + "0" * 64}}
    )

    result = _compile(_pdf_documents(), "second", previous, hours_later=1)

    assert result.receipt.equivalence == "failed"
    assert result.status == "rejected"
