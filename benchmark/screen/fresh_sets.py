"""Fresh evaluation sets for SC-1 (WO-RTR-9 preparation): dev2 (60 source pages) and H2 (225),
filer-disjoint from every earlier set and from each other. Offline: no fetch, no gold.

A fresh holdout is only fresh if no company in it appeared in the dev partition, in the spent
holdout, or in the other new set. "Company" is the SEC filer (``provenance.cik``, leading zeros
ignored, via ``manifest._company``), and a source hash seen twice is the same page twice. The
selection below is deterministic (salted hash order), never tries to be clever, and STOPS with
``InsufficientFilers`` when the unused filers cannot fill both sets: the spent holdout is never
reused to make up the number.

    check      the pairwise overlap report of named manifests; exit 2 when any pair overlaps
    exclusion  one {"documents": [...]} file of the union, for sec_screen.build --exclude-from

Gold is not touched here. The custodian rule (the implementing session never opens H2 gold) and
the H2 access log belong to the step that binds gold, not to this module.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from benchmark.screen.manifest import _company, _order_key
from benchmark.v6.contracts import ContractError

N_DEV2, N_H2 = 60, 225


class InsufficientFilers(ContractError):
    """The unused filers cannot fill dev2 and H2. Stop and report; do not reuse a spent set."""

    def __init__(self, available: int, needed: int, accounting: Mapping[str, int]) -> None:
        self.available, self.needed, self.accounting = available, needed, dict(accounting)
        super().__init__(
            f"only {available} unused filer(s) for {needed} source pages needed "
            f"({dict(accounting)}); the spent holdout is never reused"
        )


def documents_of(item: Any) -> list[dict[str, Any]]:
    """A frozen manifest ({"documents": [...]}) or a list of document records."""
    docs = item.get("documents") if isinstance(item, Mapping) else item
    if not isinstance(docs, list) or not docs:
        raise ContractError("a set needs a non-empty documents list")
    return docs


def _keys(docs: Iterable[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """(filers, source hashes) of a set; derived pages add their source's hash as well."""
    filers: set[str] = set()
    hashes: set[str] = set()
    for d in docs:
        filers.add(_company(d))
        hashes.update(h for h in (d["source_sha256"], d.get("derived_from")) if h)
    return filers, hashes


def overlap_report(sets: Mapping[str, Any]) -> dict[str, Any]:
    keyed = {name: _keys(documents_of(item)) for name, item in sorted(sets.items())}
    overlaps: dict[str, dict[str, list[str]]] = {}
    for a, b in itertools.combinations(keyed, 2):
        filers, hashes = keyed[a][0] & keyed[b][0], keyed[a][1] & keyed[b][1]
        if filers or hashes:
            overlaps[f"{a}|{b}"] = {"filers": sorted(filers, key=int), "sources": sorted(hashes)}
    return {
        "sets": {n: {"filers": len(k[0]), "sources": len(k[1])} for n, k in keyed.items()},
        "overlaps": overlaps,
        "disjoint": not overlaps,
    }


def require_disjoint(sets: Mapping[str, Any]) -> dict[str, Any]:
    report = overlap_report(sets)
    if not report["disjoint"]:
        worst = "; ".join(
            f"{pair}: {len(o['filers'])} filer(s), {len(o['sources'])} source(s)"
            for pair, o in report["overlaps"].items()
        )
        raise ContractError(f"sets are not disjoint by filer: {worst}")
    return report


def select_fresh(
    candidates: Sequence[dict[str, Any]],
    *,
    prior: Mapping[str, Any],
    salt: str,
    n_dev2: int = N_DEV2,
    n_h2: int = N_H2,
) -> dict[str, Any]:
    """dev2 then H2 from the candidates' unused filers, one source page per filer."""
    used_filers: set[str] = set()
    used_hashes: set[str] = set()
    for item in prior.values():
        f, h = _keys(documents_of(item))
        used_filers |= f
        used_hashes |= h
    sources = [d for d in candidates if "derived_from" not in d]
    by_filer: dict[str, dict[str, Any]] = {}
    seen_hash = no_prior = 0
    for d in sorted(sources, key=lambda d: _order_key(salt, d)):
        filer = _company(d)
        if filer in used_filers:
            no_prior += 1
        elif d["source_sha256"] in used_hashes:
            seen_hash += 1
        else:
            by_filer.setdefault(filer, d)  # first in salted order: deterministic
    eligible = sorted(by_filer.values(), key=lambda d: _order_key(salt, d))
    accounting = {
        "candidate_source_pages": len(sources),
        "excluded_filer_used_before": no_prior,
        "excluded_source_used_before": seen_hash,
        "unused_filers": len(eligible),
    }
    need = n_dev2 + n_h2
    if len(eligible) < need:
        raise InsufficientFilers(len(eligible), need, accounting)
    dev2, h2 = eligible[:n_dev2], eligible[n_dev2:need]
    report = require_disjoint({**prior, "dev2": dev2, "h2": h2})
    return {"dev2": dev2, "h2": h2, "accounting": accounting, "overlap_report": report}


def freeze_fresh(
    selection: Mapping[str, Any], salt: str, dev_manifest: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Freeze dev2 as a dev manifest disjoint from the earlier dev manifest, then H2 as a holdout
    manifest disjoint from dev2 (``manifest.freeze`` checks both); returns both manifests."""
    from benchmark.screen.manifest import freeze

    dev2 = freeze(list(selection["dev2"]), salt, "lpc_sec", split="dev", disjoint_from=dev_manifest)
    h2 = freeze(list(selection["h2"]), salt, "lpc_sec", split="holdout", disjoint_from=dev2)
    return {"dev2": dev2, "h2": h2}


def exclusion_document(prior: Mapping[str, Any]) -> dict[str, Any]:
    """The union of earlier sets, shaped for ``sec_screen.frozen_exclusions`` (documents list)."""
    docs: dict[str, dict[str, Any]] = {}
    for name in sorted(prior):
        for d in documents_of(prior[name]):
            docs.setdefault(d["source_sha256"], d)
    return {"documents": [docs[k] for k in sorted(docs)]}


def _load(specs: Sequence[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for spec in specs:
        name, _, path = spec.partition("=")
        if not name or not path:
            raise ContractError("--set needs name=path")
        out[name] = json.loads(Path(path).read_text(encoding="utf-8"))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "exclusion"):
        p = sub.add_parser(name)
        p.add_argument("--set", action="append", default=[], metavar="NAME=PATH")
        if name == "exclusion":
            p.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    sets = _load(a.set)
    if a.cmd == "check":
        report = overlap_report(sets)
        print(json.dumps(report, indent=2))
        return 0 if report["disjoint"] else 2
    a.out.write_text(json.dumps(exclusion_document(sets), indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
