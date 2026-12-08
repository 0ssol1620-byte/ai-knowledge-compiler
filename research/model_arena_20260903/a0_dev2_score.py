"""A0's dev2 field-level yield, both RapidOCR configs (free, local, off the rtr12 prep runs).

    py -3.13 a0_dev2_score.py --root D:/CodexProjects/v34-lanes --out dev2_a0.json

Not a receipt: the reads were made by the prep track, the scoring is reader v1 + normaliser v2 in
this process, and dev2 gold is opened here only because H4 is descriptive (D14 leaves A0's
production definition open).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from same_condition import h2_score

CONFIGS = ("multi_pass", "ko_pass")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    root: Path = a.root
    gold = {}
    for line in (root / "corpus-rtr9/build/screen/gold.sealed.jsonl").read_text("utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            gold[row["page_id"].rsplit("#", 1)[0]] = row
    out: dict[str, object] = {"configs": {}}
    for cfg in CONFIGS:
        d = root / "receipts/WO-RTR-12-PREP/results/a0_dev2_raw" / cfg
        per = {s: {"pages": 0, "fields": 0, "exact": 0, "present": 0, "trusted": 0} for s in ("R", "H")}
        for path in sorted(d.glob("*.json")):
            doc = path.name[:-5] + ".pdf"
            src = doc[: -len("-scan_poor.pdf")] + ".pdf" if doc.endswith("-scan_poor.pdf") else doc
            if src not in gold:
                continue
            text = (json.loads(path.read_text("utf-8"))["pages"][0].get("text") or "")
            row = h2_score.prepare("a0_incumbent", {"text": text})
            fields = h2_score.gold_fields(gold[src])
            got = h2_score.read_fields(fields, row["text"])
            b = per["H" if doc.endswith("-scan_poor.pdf") else "R"]
            b["pages"] += 1
            b["fields"] += got["fields"]
            b["exact"] += got["exact"]
            b["present"] += got["present"]
            b["trusted"] += 1 if got["fields"] and got["exact"] == got["fields"] else 0
        for s, b in per.items():
            b["yield"] = round(b["exact"] / b["fields"], 6) if b["fields"] else None
            b["trusted_rate"] = round(b["trusted"] / b["pages"], 6) if b["pages"] else None
        out["configs"][cfg] = per
    out["note"] = "dev2, descriptive: reader v1 + normaliser v2 over A0's stored reads; H4's margin is not fixed by this (D14)"
    a.out.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(out["configs"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
