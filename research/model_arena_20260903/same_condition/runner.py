"""Same-condition Arena runner skeleton (WO-ARENA-1). Dry-run by default.

It never calls a provider unless ALL of these hold:
  1. ``--execute`` is passed;
  2. env ``ARENA_BUDGET_ENVELOPE_ID`` equals the plan's and the envelope file's id;
  3. the founder-written envelope is unexpired and covers phase and benchmark;
  4. the plan is fully pinned (alias/floating revision, missing digest, missing
     price snapshot, spent holdout are all refusals);
  5. a provider adapter is registered for the plan's provider_kind;
  6. every page's worst case fits under the cap (reserved before the call).

No adapter is defined here: ``PROVIDERS`` holds only what ``adapters.py`` registers (WO-RTR-8,
keyed by registry id), so this module cannot spend until a reviewed adapter exists, and an
adapter is built only after every gate above passed. Secrets are never read by this module.

    py -3.13 -m same_condition.runner --plan plan.json            # dry run
    py -3.13 -m same_condition.runner --plan plan.json --execute
        --envelope env.json --ledger l.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from jsonschema import Draft202012Validator

from .ledger import BudgetExceeded, InvalidAmount, Ledger, usd_to_micro
from .receipt import load_schema, pin_errors

ENV_NAME = "ARENA_BUDGET_ENVELOPE_ID"
EXIT_OK, EXIT_REFUSED, EXIT_BUDGET = 0, 2, 3
# The only arms that may reserve 0 USD (a subscription is never billed per call). A closed set:
# a plan cannot make a paid arm free by labelling it.
SUBSCRIPTION_ARMS = frozenset({"claude_cli_subscription"})


class Refused(RuntimeError):
    pass


class Stopped(RuntimeError):
    """The caller's ``stop`` callable asked the run to end between pages (signal or STOP file)."""


@dataclass(frozen=True)
class PageResult:
    usd_actual: float
    failure: str | None = None  # None | "operational" | "semantic"
    reason: str | None = None
    note: str | None = None  # journal note: why this amount (e.g. "provably unsent: ...")


class Provider(Protocol):
    def run(self, page_id: str) -> PageResult: ...


# Filled only by ``adapters.py`` (a reviewed change), never by this file.
PROVIDERS: dict[str, Callable[[dict[str, Any]], Provider]] = {}


def plan_errors(plan: dict[str, Any]) -> list[str]:
    full = load_schema()
    root = {"$schema": full["$schema"], "$defs": full["$defs"]}
    errs: list[str] = []
    for key in ("candidate", "conditions"):
        if key not in plan:
            return [f"plan.{key} missing"]
        sub = {**root, "$ref": f"#/$defs/arm_receipt/properties/{key}"}
        errs += [
            f"plan.{key}: {e.message}" for e in Draft202012Validator(sub).iter_errors(plan[key])
        ]
    for key in ("envelope_id", "benchmark_id", "phase", "corpus", "page_ids", "per_page_usd_upper"):
        if key not in plan:
            errs.append(f"plan.{key} missing")
    if errs:
        return errs
    errs += pin_errors(plan["candidate"], plan["conditions"])
    corp = plan["corpus"]
    for k in ("manifest_sha256", "split", "holdout_state"):
        if k not in corp:
            errs.append(f"plan.corpus.{k} missing")
    if corp.get("holdout_state") == "spent":
        errs.append("corpus holdout is spent: a revised policy needs a new holdout")
    if not plan["page_ids"] or len(set(plan["page_ids"])) != len(plan["page_ids"]):
        errs.append("page_ids must be non-empty and unique")
    upper = plan["per_page_usd_upper"]
    cand = plan["candidate"]
    try:  # finite, not a bool/str, 0..MAX_USD, at most 6 decimals
        upper_micro = usd_to_micro(upper, what="per_page_usd_upper")
    except InvalidAmount as exc:
        return [*errs, f"per_page_usd_upper: {exc}"]
    if (cand["provider_kind"] == "subscription") != (cand["registry_id"] in SUBSCRIPTION_ARMS):
        errs.append(
            "provider_kind subscription is valid only for the subscription arm "
            f"({', '.join(sorted(SUBSCRIPTION_ARMS))}) and that arm only"
        )
    free = cand["registry_id"] in SUBSCRIPTION_ARMS  # reserves 0 USD, still logged
    if upper_micro == 0 and not free:
        errs.append(
            "per_page_usd_upper must be a positive worst-case bound (0 only for a subscription)"
        )
    return errs


def estimate_micro(plan: Mapping[str, Any]) -> int:
    return len(plan["page_ids"]) * usd_to_micro(
        plan["per_page_usd_upper"], what="per_page_usd_upper"
    )


def estimate_usd(plan: Mapping[str, Any]) -> float:
    return estimate_micro(plan) / 1_000_000


def _envelope(path: Path | None, plan: dict[str, Any], now: datetime) -> dict[str, Any]:
    if path is None or not path.is_file():
        raise Refused("no budget envelope file (founder-written)")
    env: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    for k in ("envelope_id", "cap_usd", "expires_at", "phases", "benchmark_id"):
        if k not in env:
            raise Refused(f"envelope missing {k}")
    if env["envelope_id"] != plan["envelope_id"]:
        raise Refused("envelope id differs from plan")
    if datetime.fromisoformat(env["expires_at"].replace("Z", "+00:00")) <= now:
        raise Refused("envelope expired")
    if plan["phase"] not in env["phases"] or plan["benchmark_id"] != env["benchmark_id"]:
        raise Refused("envelope does not cover this benchmark/phase")
    return env


def execute(
    plan: dict[str, Any],
    envelope_path: Path | None,
    ledger_path: Path | None,
    environ: Mapping[str, str] | None = None,
    providers: Mapping[str, Callable[[dict[str, Any]], Provider]] | None = None,
    now: datetime | None = None,
    init_anchor: bool = False,
    stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    environ = os.environ if environ is None else environ
    if providers is None:
        from . import adapters  # noqa: F401  (registers the reviewed adapters into PROVIDERS)

        providers = PROVIDERS
    now = now or datetime.now(UTC)
    errs = plan_errors(plan)
    if errs:
        raise Refused("plan not pinned: " + "; ".join(errs))
    if environ.get(ENV_NAME) != plan["envelope_id"]:
        raise Refused(f"env {ENV_NAME} must name the plan's envelope id")
    env = _envelope(envelope_path, plan, now)
    if ledger_path is None:
        raise Refused("--ledger required with --execute")
    cand = plan["candidate"]
    # a reviewed adapter is keyed by the candidate's registry id; a bare kind is for fakes
    factory = providers.get(cand["registry_id"]) or providers.get(cand["provider_kind"])
    if factory is None:
        raise Refused(f"no provider adapter registered for {cand['registry_id']}")
    ledger = Ledger(ledger_path, env["envelope_id"], env["cap_usd"], init_anchor=init_anchor)
    if ledger.committed_micro() + estimate_micro(plan) > ledger.cap_micro:
        raise BudgetExceeded("plan worst case does not fit under the envelope cap")
    provider = factory(plan)  # the adapter is built only after every gate passed
    pages, usd_micro = 0, 0
    free_arm = cand["registry_id"] in SUBSCRIPTION_ARMS
    buckets: dict[str, dict[str, int]] = {"operational": {}, "semantic": {}}
    for page in plan["page_ids"]:
        if stop is not None and stop():  # between pages: nothing reserved, nothing in flight
            raise Stopped("stop requested")
        ledger.reserve(page, plan["per_page_usd_upper"], allow_zero=free_arm)
        try:
            res = provider.run(page)
        except BaseException:
            if free_arm:  # a 0 USD reservation has nothing at risk: close it so a re-run can open
                ledger.release(page, reason="aborted before a result; reserved 0 USD")
            raise  # a paid reservation stays open (still counted) until someone releases it
        parts = [f"{res.failure}:{res.reason}" if res.failure else None, res.note]
        note = "; ".join(x for x in parts if x) or None
        ledger.settle(page, res.usd_actual, note=note)
        pages += 1
        usd_micro += usd_to_micro(res.usd_actual, round_up=True)  # as the ledger booked it
        if res.failure in buckets:
            reason = res.reason or "unspecified"
            buckets[res.failure][reason] = buckets[res.failure].get(reason, 0) + 1
    return {
        "pages": pages,
        "usd": usd_micro / 1_000_000,
        **buckets,
        "ledger_sha256": ledger.sha256(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--plan", type=Path, required=True)
    ap.add_argument(
        "--execute", action="store_true", help="spend money; needs the env var and an envelope"
    )
    ap.add_argument("--envelope", type=Path)
    ap.add_argument("--ledger", type=Path)
    ap.add_argument(
        "--init-anchor",
        action="store_true",
        help="once, after a person checked the journal: create a missing tail anchor",
    )
    a = ap.parse_args(argv)
    plan = json.loads(a.plan.read_text(encoding="utf-8"))
    errs = plan_errors(plan)
    if not a.execute:
        print(
            json.dumps(
                {
                    "mode": "DRY_RUN",
                    "plan_errors": errs,
                    "pages": len(plan.get("page_ids", [])),
                    "worst_case_usd": estimate_usd(plan) if not errs else None,
                },
                indent=2,
            )
        )
        return EXIT_OK if not errs else EXIT_REFUSED
    try:
        print(json.dumps(execute(plan, a.envelope, a.ledger, init_anchor=a.init_anchor), indent=2))
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except BudgetExceeded as exc:  # includes SettlementExceeded: spend recorded, run stopped
        print(f"BUDGET: {exc}", file=sys.stderr)
        return EXIT_BUDGET
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
