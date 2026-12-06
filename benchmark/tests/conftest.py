"""No test in this directory sees a real credential.

A test that needs a value sets a fake with ``monkeypatch.setenv``. Without this, a runner that
adds ``Authorization`` whenever a token is set (and a failing assertion that prints the headers)
would write the founder's real token into a pytest report (WO-RTR-6 review, section 2).
"""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping

import pytest

# Every name a runner or the Arena harness reads as a credential, plus any name that has the
# shape of one. The pattern is the safety net for a runner added later.
CREDENTIAL_NAMES = frozenset(
    {
        "AKC_BENCHMARK_PROVIDER_TOKEN",
        "GEMINI_API_KEY",
        "MISTRAL_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "RUNPOD_API_KEY",
        "HF_TOKEN",
        "GITHUB_TOKEN",
    }
)
_SHAPE = re.compile(r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD)$", re.IGNORECASE)


def scrub(environ: MutableMapping[str, str]) -> list[str]:
    """Remove every credential-named variable; return the names removed (never the values)."""
    doomed = sorted(n for n in environ if n in CREDENTIAL_NAMES or _SHAPE.search(n))
    for name in doomed:
        del environ[name]
    return doomed


@pytest.fixture(autouse=True)
def _no_real_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in scrub(os.environ.copy()):  # names only; the delete goes through monkeypatch
        monkeypatch.delenv(name, raising=False)
