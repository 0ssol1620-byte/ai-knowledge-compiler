"""The default test environment holds no credential (WO-RTR-8, RTR-6 review section 2)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmark.tests.conftest import CREDENTIAL_NAMES, scrub

ROOT = Path(__file__).resolve().parents[2]
FAKE = "FAKE-SCRUB-PROBE-0000"


def test_scrub_removes_named_and_credential_shaped_variables_and_nothing_else() -> None:
    env = {
        "AKC_BENCHMARK_PROVIDER_TOKEN": FAKE,
        "ANTHROPIC_API_KEY": FAKE,
        "SOME_NEW_VENDOR_API_KEY": FAKE,
        "DEPLOY_TOKEN": FAKE,
        "PATH": "kept",
        "AKC_BENCHMARK_ENDPOINT_ALLOWLIST": "kept",
    }
    removed = scrub(env)
    assert env == {"PATH": "kept", "AKC_BENCHMARK_ENDPOINT_ALLOWLIST": "kept"}
    assert removed == sorted(removed) and FAKE not in " ".join(removed)


def test_every_credential_the_runners_read_is_listed() -> None:
    from benchmark.runners import base

    assert set(base.CREDENTIAL_ENV) <= CREDENTIAL_NAMES


def test_no_credential_is_visible_to_a_test() -> None:
    assert not [n for n in os.environ if n in CREDENTIAL_NAMES]


def test_the_autouse_fixture_hides_a_credential_set_in_the_parent_environment() -> None:
    """Run a probe under a child pytest whose environment holds a fake token: it must not see it."""
    probe = ROOT / "benchmark" / "tests" / "test_credential_scrub.py"
    env = {**os.environ, **{n: FAKE for n in CREDENTIAL_NAMES}, "PYTHONUTF8": "1"}
    done = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"{probe}::test_no_credential_is_visible_to_a_test",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, "the fixture did not hide the credential"
    assert FAKE not in done.stdout + done.stderr


@pytest.mark.parametrize("name", sorted(CREDENTIAL_NAMES))
def test_a_test_may_set_a_fake_and_the_fixture_does_not_fight_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, FAKE)
    assert os.environ[name] == FAKE
