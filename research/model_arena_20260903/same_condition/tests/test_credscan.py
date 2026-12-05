"""The receipt-directory credential scan finds shapes and set values, and never prints either."""

from __future__ import annotations

from pathlib import Path

import pytest
from same_condition import credscan

FAKE = "FAKE-" + "Z9" * 12  # an in-process fake: no real credential shape


def write(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "text,rule",
    [
        ("key sk-ant-api03-" + "a" * 40, "anthropic_key"),
        ("AIza" + "b" * 35, "google_api_key"),
        ("hf_" + "c" * 34, "huggingface_token"),
        ("Authorization: Bearer " + "d" * 30, "bearer_value"),
        ('"x-api-key": "' + "e" * 30 + '"', "key_header_value"),
        # built at run time: the repository secret scanner must never see this as one literal
        ("-----BEGIN " + "PRIVATE " + "KEY-----", "private_key_block"),
    ],
)
def test_a_known_shape_is_a_hit(tmp_path: Path, text: str, rule: str) -> None:
    write(tmp_path, "r.json", text)
    assert (str(tmp_path / "r.json"), rule) in credscan.scan_tree([tmp_path])


def test_a_set_environment_value_is_a_hit_and_is_not_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", FAKE)
    write(tmp_path, "r.txt", f"leaked {FAKE} here")
    assert credscan.main([str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert FAKE not in out.out + out.err and "environment_credential_value" in out.out


def test_digests_placeholders_and_redactions_are_clean(tmp_path: Path) -> None:
    write(
        tmp_path,
        "r.json",
        '{"sha256": "'
        + "a" * 64
        + '", "auth": "Bearer <redacted>", "x-api-key": "<redacted secret>"}',
    )
    assert credscan.scan_tree([tmp_path]) == []
    assert credscan.main([str(tmp_path)]) == 0
