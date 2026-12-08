"""Fit and record the dev2 policy parameters, then replay the five policies on dev2.

Two steps in one run:
  1. fit: per-kind class leader (exact rate on dev2) and, for every reader pair, USD per
     accepted-and-exact field on dev2 (the expected-verified-cost choice);
  2. replay: the real ``policies.replay`` on all 120 dev2 pages with the fitted table, tallied per
     stratum. Step 2 is in-sample by construction (the preregistration freezes on dev2 and runs on
     H2 once), and the output says so.

Costs come from the RTR-10 ledger, per page (`<arm>.<doc_id>` settles), not from an average.

    py -3.13 fit_policies.py --root D:/CodexProjects/v34-lanes --out dev2_policies.json
"""

from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path
from typing import Any

from benchmark.screen import critical_fields as cf

from same_condition import h2_score, policies

STRATA = ("R", "H")


def source_of(doc: str) -> str:
    return doc[: -len("-scan_poor.pdf")] + ".pdf" if doc.endswith("-scan_poor.pdf") else doc


def load_gold(path: Path) -> dict[str, dict[str, Any]]:
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["page_id"].rsplit("#", 1)[0]] = row
    return rows


def load_pages(root: Path, arms: tuple[str, ...]) -> list[tuple[str, str, dict[str, dict[str, Any]], dict[str, float]]]:
    """[(doc_id, stratum, {arm: prepared_row}, {arm: usd})] for every dev2 page-run."""
    out_dir = root / "receipts/WO-RTR-10/run/outputs"
    by_page: dict[str, dict[str, Any]] = {}
    for arm in arms:
        for path in sorted((out_dir / arm).glob("*.json")):
            doc = path.name[len(arm) + 1 : -len(".json")]
            by_page.setdefault(doc, {})[arm] = json.loads(path.read_text(encoding="utf-8"))
    costs: dict[str, dict[str, float]] = {}
    for line in (root / "receipts/WO-RTR-10/run/ledger.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev["event"] not in ("settle", "overrun", "release"):
            continue
        for arm in arms:
            if ev["ref"].startswith(arm + "."):
                doc = ev["ref"][len(arm) + 1 :]
                costs.setdefault(doc, {})[arm] = costs.setdefault(doc, {}).get(arm, 0.0) + ev["usd_micro"] / 1e6
                break
    pages = []
    for doc, rows in sorted(by_page.items()):
        prepared = {arm: h2_score.prepare(arm, row) for arm, row in rows.items()}
        pages.append((doc, "H" if doc.endswith("-scan_poor.pdf") else "R", prepared, costs.get(doc, {})))
    return pages


def fit(pages: list[Any], gold: dict[str, dict[str, Any]]) -> dict[str, Any]:
    arms = [a for a in policies.API_PEER + (policies.S4_PRIMARY, policies.S4_PEER)]
    # 1a. per-kind leader by exact rate
    per_class: dict[str, dict[str, str]] = {}
    for s in STRATA:
        kinds: dict[str, dict[str, list[int]]] = {}
        for doc, st, rows, _ in pages:
            if st != s:
                continue
            fields = gold[source_of(doc)]["truth"]["critical_fields"]
            for arm in arms:
                got = h2_score.read_fields(fields, rows[arm].get("text") or "")
                for f in fields:
                    k = f["kind"]
                    kinds.setdefault(k, {}).setdefault(arm, [0, 0])
                    kinds[k][arm][1] += 1
                    kinds[k][arm][0] += 1 if str(f["field_id"]) in got["exact_ids"] else 0
        per_class[s] = {
            k: max(v.items(), key=lambda kv: (kv[1][0] / kv[1][1] if kv[1][1] else -1, kv[0]))[0]
            for k, v in kinds.items()
        }
    # 1b. every pair: USD per accepted-and-exact field, per stratum
    pairs: dict[str, dict[str, Any]] = {}
    for s in STRATA:
        for a, b in itertools.combinations(arms, 2):
            acc = exact = 0
            usd = 0.0
            for doc, st, rows, cost in pages:
                if st != s:
                    continue
                fields = gold[source_of(doc)]["truth"]["critical_fields"]
                va = h2_score.read_fields(fields, rows[a].get("text") or "")
                vb = h2_score.read_fields(fields, rows[b].get("text") or "")
                usd += cost.get(a, 0.0) + cost.get(b, 0.0)
                for f in fields:
                    fid = str(f["field_id"])
                    x, y = va["values"].get(fid), vb["values"].get(fid)
                    if x is None or y is None or x != y:
                        continue
                    acc += 1
                    exact += 1 if (fid in va["exact_ids"] and fid in vb["exact_ids"]) else 0
            pairs[f"{s}:{a}+{b}"] = {
                "accepted": acc, "accepted_exact": exact, "usd": round(usd, 6),
                "usd_per_accepted_exact": round(usd / exact, 6) if exact else None,
            }
        # the same for the two named pairs so their rows exist even if not the minimum
    best: dict[str, Any] = {}
    for s in STRATA:
        ranked = sorted(
            ((k, v) for k, v in pairs.items() if k.startswith(s + ":") and v["usd_per_accepted_exact"]),
            key=lambda kv: (kv[1]["usd_per_accepted_exact"], kv[0]),
        )
        best[s] = {"pair": ranked[0][0], "usd_per_accepted_exact": ranked[0][1]["usd_per_accepted_exact"]}
    return {"per_class": per_class, "pairs": pairs, "best_pair": best}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    root: Path = a.root
    arms = tuple(sorted(set(policies.API_PEER) | {policies.S4_PRIMARY, policies.S4_PEER}))
    gold = load_gold(root / "corpus-rtr9/build/screen/gold.sealed.jsonl")
    pages = load_pages(root, arms)
    fitted = fit(pages, gold)
    # apply the fit and replay the real policy code
    for s in STRATA:
        if fitted["per_class"].get(s):
            policies.DEV2["per_class"][s] = fitted["per_class"][s]
        pair = fitted["best_pair"][s]["pair"].split(":", 1)[1].split("+")
        policies.DEV2["evc_pair"][s] = (pair[0], pair[1])
    tallies: dict[str, dict[str, dict[str, int]]] = {}
    pages_replayed = 0
    for doc, st, rows, _ in pages:
        src = source_of(doc)
        out = policies.replay(gold[src], rows, stratum=st)
        pages_replayed += 1
        for name, counts in out.items():
            slot = tallies.setdefault(name, {s: {"accepted_fields": 0, "accepted_not_exact": 0,
                                                "held_fields": 0, "trusted_pages": 0, "pages": 0,
                                                "fields": 0} for s in STRATA})
            for k, v in counts.items():
                slot[st][k] = slot[st].get(k, 0) + v
            slot[st]["pages"] += 1
            slot[st]["fields"] += len(gold[src]["truth"]["critical_fields"])
    for name, per in tallies.items():
        for s, b in per.items():
            b["false_accept_rate"] = (
                round(b["accepted_not_exact"] / b["accepted_fields"], 6) if b["accepted_fields"] else None
            )
            b["trusted_page_rate"] = round(b["trusted_pages"] / b["pages"], 6) if b["pages"] else None
    doc = {
        "inputs": {"root": str(root), "pages": pages_replayed, "arms": list(arms)},
        "fit": fitted,
        "applied": policies.DEV2,
        "replay": tallies,
        "in_sample": True,
        "note": "dev2 only: fitted and replayed on the same 120 page-runs; not an H2 result",
    }
    a.out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"best": fitted["best_pair"], "per_class": fitted["per_class"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
