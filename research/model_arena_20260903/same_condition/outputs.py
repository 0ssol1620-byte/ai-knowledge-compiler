"""Raw output store: one JSON file per page per arm, and the manifest digest a receipt binds.

Raw output is preserved before anything is scored (``provenance.raw_outputs_manifest_sha256``).
Files are written once; a second write for the same page is refused (at-least-once delivery
must not silently replace a stored answer).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class OutputStore:
    def __init__(self, root: str | Path | None, arm: str) -> None:
        if not _SAFE.fullmatch(arm):
            raise ValueError("arm id is not a plain label")
        self.dir = None if root is None else Path(root) / arm
        self.entries: dict[str, str] = {}

    def put(self, page_id: str, doc: dict[str, Any]) -> None:
        if not _SAFE.fullmatch(page_id):
            raise ValueError("page id is not a plain label")
        if page_id in self.entries:
            raise ValueError(f"output for {page_id} already stored")
        data = json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")
        self.entries[page_id] = hashlib.sha256(data).hexdigest()
        if self.dir is not None:
            self.dir.mkdir(parents=True, exist_ok=True)
            with (self.dir / f"{page_id}.json").open("xb") as fh:
                fh.write(data)

    def manifest_sha256(self) -> str | None:
        if not self.entries:
            return None
        lines = "".join(f"{p} {s}\n" for p, s in sorted(self.entries.items()))
        return "sha256:" + hashlib.sha256(lines.encode()).hexdigest()
