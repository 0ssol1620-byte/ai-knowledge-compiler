"""Credential scan of a receipt directory. Prints rule names and paths, never a matched value.

    py -3.13 -m same_condition.credscan DIR [DIR ...]       # exit 1 on any hit

Two checks: (1) well-known token shapes; (2) the value of every credential environment variable
that is set in this process (``benchmark.runners.base.CREDENTIAL_ENV`` plus the extra names
below), in every spelling ``base.carries_credential`` knows. 64-hex strings are sha256 digests
and are not a shape this scan flags.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path

SHAPES = {
    "anthropic_key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "google_api_key": re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    "huggingface_token": re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    "runpod_key": re.compile(r"\brpa_[A-Za-z0-9]{20,}"),
    "openai_key": re.compile(r"\bsk-[A-Za-z0-9]{32,}"),
    "bearer_value": re.compile(r"[Bb]earer\s+(?!<|\{|\*|redacted)[A-Za-z0-9._~+/=-]{20,}"),
    "key_header_value": re.compile(
        r"(?i)(x-api-key|x-goog-api-key|api[_-]?key)[\"']?\s*[:=]\s*[\"']?(?!<|\{|\*|redacted)"
        r"[A-Za-z0-9._~+/=-]{20,}"
    ),
    "private_key_block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}
EXTRA_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "RUNPOD_API_KEY")


def scan_text(text: str) -> list[str]:
    from benchmark.runners.base import carries_credential

    hits = [name for name, rx in SHAPES.items() if rx.search(text)]
    if carries_credential(text):
        hits.append("environment_credential_value")
    for name in EXTRA_ENV:
        value = os.getenv(name)
        if value and value in text:
            hits.append(f"environment_value:{name}")
    return hits


def scan_tree(roots: Iterable[Path]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for root in roots:
        for path in sorted(p for p in Path(root).rglob("*") if p.is_file()):
            text = path.read_bytes().decode("utf-8", "replace")
            found += [(str(path), rule) for rule in scan_text(text)]
    return found


def main(argv: list[str] | None = None) -> int:
    dirs = [Path(a) for a in (sys.argv[1:] if argv is None else argv)]
    if not dirs:
        print("usage: credscan DIR [DIR ...]", file=sys.stderr)
        return 2
    hits = scan_tree(dirs)
    for path, rule in hits:
        print(f"HIT {rule} {path}")
    print(f"scanned {len(dirs)} dir(s): {'FAIL' if hits else 'clean'}")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
