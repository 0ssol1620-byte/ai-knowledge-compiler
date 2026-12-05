"""Make the namespace root importable for tests without installing anything."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


import os
import re

import pytest

_CREDENTIAL = re.compile(r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD)$", re.IGNORECASE)


@pytest.fixture(autouse=True)
def _no_real_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """No same-condition test sees a real credential; a test that needs one sets a fake."""
    for name in [n for n in os.environ if _CREDENTIAL.search(n)]:
        monkeypatch.delenv(name, raising=False)


# the adapters import the repo's `benchmark` package; make the repo root importable too
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
