"""Shadow telemetry and the cap ledger for the W36-08 page gate.

Two things a challenger needs before anyone may trust it, and neither of them
changes a production route:

* **A page-level shadow log** (:class:`GateShadowLog`). Today's
  ``LearnedRouterShadowRecord`` is an aggregate: two route mixes, an evidence
  hash and reason codes. That is the right contract to hand to review, and it is
  not enough to score a gate, because a gate is judged per page. The log holds
  one line per page -- page digest, the deterministic class, the category the
  gate gave, the reader it would have picked against the champion's, and what
  the call cost -- with no page image and no model text. The aggregate is
  computed from it, so the two cannot disagree.
* **A cap ledger** (:class:`GateCapLedger`). Money is an integer number of
  micro-dollars here as everywhere in this tree. A call is reserved at its worst
  case before it is made and settled at its measured cost afterwards; a call
  that failed after being sent is booked at its reservation, because the
  provider may have billed it.

**What this is not.** The arena's own journal
(``research/model_arena_20260903/same_condition/ledger.py``) additionally takes
an exclusive lock, keeps a tail anchor so dropped trailing lines cannot
under-count spend, and refuses a re-reservation of an open ref. This ledger keeps
the accounting rules, the round-up settlement and the hash chain, and it is
single-writer: one process per journal, no lock, no anchor. A deployment with
several gate writers must use the arena journal instead of this one. That limit
is written here rather than discovered later.

Shadow entries carry no authority: nothing in this module returns a reader that
a caller has to obey, and the aggregate it builds is the existing
``LearnedRouterShadowRecord`` with ``authority="zero"`` and
``promotion_eligible=False``. A promotion is a separate, reviewed act.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

from akc_cir import ContractModel
from pydantic import Field, model_validator

from .estimation import LearnedRouterShadowRecord, build_zero_authority_learned_router_shadow
from .models import Route
from .page_gate import (
    W36_POLICY_VERSION,
    GateMargin,
    GateState,
    PageGateVerdict,
    W36Reader,
    W36RouteDecision,
)
from .preflight import PageMetrics, PageTechnicalClass, classify_page

MICRO = 1_000_000
MAX_USD = Decimal(1000)

SPLITS: tuple[str, ...] = ("dev", "holdout", "prod_shadow")

ZERO_SHA = "0" * 64


class BudgetExceeded(RuntimeError):
    """A gate call that the cap refuses, or an amount that is not believable."""


class InvalidAmount(BudgetExceeded):
    """A monetary input that is not a finite, non-negative, bounded amount."""


class SettlementExceeded(BudgetExceeded):
    """A call cost more than was reserved for it. The spend stays recorded."""


class JournalError(ValueError):
    """The journal is corrupt or has a broken hash chain."""


def micro_from_usd(value: object, *, round_up: bool = False, what: str = "amount") -> int:
    """Exact integer micro-dollars of ``value``, or :class:`InvalidAmount`.

    ``round_up`` is for measured actuals: more than six decimals rounds up, the
    conservative direction. A plan bound or a cap must already be exact.
    """
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise InvalidAmount(f"{what} must be a number")
    amount = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    if not amount.is_finite() or amount < 0:
        raise InvalidAmount(f"{what} must be finite and not negative")
    if amount > MAX_USD:
        raise InvalidAmount(f"{what} is above {MAX_USD} USD")
    micro = amount * MICRO
    whole = micro.to_integral_value(rounding=ROUND_CEILING)
    if whole != micro and not round_up:
        raise InvalidAmount(f"{what} has more than 6 decimals")
    return int(whole)


def _chain(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(dict(body), sort_keys=True).encode()).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class GateCapLedger:
    """Append-only, hash-chained cost journal with a hard per-run cap."""

    def __init__(self, path: Path | str, *, cap_usd_micro: int, envelope_id: str) -> None:
        if cap_usd_micro <= 0:
            raise InvalidAmount("cap must be positive")
        if not envelope_id.strip():
            raise ValueError("a ledger names its envelope")
        self.path = Path(path)
        self.envelope_id = envelope_id
        self.cap_usd_micro = cap_usd_micro
        self.events: list[dict[str, Any]] = []
        self._reload()

    # -- journal ---------------------------------------------------------------------------
    def _reload(self) -> None:
        self.events = []
        if not self.path.exists():
            return
        raw = self.path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise JournalError("journal ends in a partial line; refusing to append")
        for number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                raise JournalError(f"journal line {number} is blank; refusing to append")
            try:
                event = json.loads(line)
            except ValueError as exc:
                raise JournalError(f"journal line {number} is corrupt") from exc
            if not isinstance(event, dict):
                raise JournalError(f"journal line {number} is not an event")
            self.events.append(event)
        previous = ZERO_SHA
        for index, event in enumerate(self.events):
            body = {key: value for key, value in event.items() if key != "sha"}
            if event.get("seq") != index:
                raise JournalError("journal sequence numbers are not contiguous")
            if event.get("prev") != previous or event.get("sha") != _chain(body):
                raise JournalError("journal hash chain broken; refusing to append")
            previous = event["sha"]

    def _append(self, event: str, ref: str, usd_micro: int, **extra: Any) -> None:
        previous = self.events[-1]["sha"] if self.events else ZERO_SHA
        body = {
            "seq": len(self.events),
            "ts": _utc_now(),
            "envelope_id": self.envelope_id,
            "event": event,
            "ref": ref,
            "usd_micro": usd_micro,
            "prev": previous,
            **extra,
        }
        record = {**body, "sha": _chain(body)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as handle:
            handle.write((json.dumps(record, sort_keys=True) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        self.events.append(record)

    # -- accounting ------------------------------------------------------------------------
    def _entries(self) -> tuple[dict[int, dict[str, Any]], int]:
        open_reservations: dict[int, dict[str, Any]] = {}
        closed = 0
        for event in self.events:
            if event["envelope_id"] != self.envelope_id:
                continue
            if event["event"] == "reserve":
                open_reservations[event["seq"]] = event
            elif event["event"] in {"settle", "overrun", "release"}:
                open_reservations.pop(event["res_id"], None)
                closed += event["usd_micro"]
        return open_reservations, closed

    @property
    def committed_usd_micro(self) -> int:
        open_reservations, closed = self._entries()
        return int(closed + sum(event["usd_micro"] for event in open_reservations.values()))

    def open_refs(self) -> list[str]:
        return [event["ref"] for event in self._entries()[0].values()]

    def reserve(self, ref: str, *, usd_micro: int) -> None:
        if usd_micro <= 0:
            raise InvalidAmount("a reservation must be a positive worst case")
        if ref in self.open_refs():
            raise BudgetExceeded(f"reserve {ref}: it already has an open reservation")
        if self.committed_usd_micro + usd_micro > self.cap_usd_micro:
            raise BudgetExceeded(
                f"reserve {ref}: {self.committed_usd_micro + usd_micro} micro-dollars would "
                f"pass the cap of {self.cap_usd_micro}"
            )
        self._append("reserve", ref, usd_micro)

    def _open_entry(self, ref: str) -> dict[str, Any]:
        mine = [event for event in self._entries()[0].values() if event["ref"] == ref]
        if not mine:
            raise SettlementExceeded(f"settle {ref}: no open reservation for it")
        return mine[-1]

    def settle(self, ref: str, *, usd_micro: int, note: str | None = None) -> None:
        """Close the open reservation with the measured cost."""
        entry = self._open_entry(ref)
        if usd_micro > entry["usd_micro"]:
            self._append(
                "overrun", ref, usd_micro, res_id=entry["seq"], reserved=entry["usd_micro"]
            )
            raise SettlementExceeded(
                f"settle {ref}: actual {usd_micro} is above the reserved {entry['usd_micro']}"
            )
        extra = {} if note is None else {"note": note[:200]}
        self._append("settle", ref, usd_micro, res_id=entry["seq"], **extra)

    def book_upper_bound(self, ref: str, *, reason: str) -> None:
        """Book a call that may have been billed (5xx, timeout) at its reservation."""
        if not reason.strip():
            raise ValueError("a booking names its reason")
        entry = self._open_entry(ref)
        self._append("settle", ref, entry["usd_micro"], res_id=entry["seq"], note=reason[:200])

    def release(self, ref: str, *, reason: str, usd_micro: int | None = None) -> None:
        """Close a reservation with no provider result; a paid one books its upper bound."""
        if not reason.strip():
            raise ValueError("a release names its reason")
        entry = self._open_entry(ref)
        reserved = entry["usd_micro"]
        amount = reserved if usd_micro is None else usd_micro
        if amount == 0 and reserved > 0:
            raise InvalidAmount("a paid reservation is never released at 0 USD")
        if amount > reserved:
            self._append("overrun", ref, amount, res_id=entry["seq"], reserved=reserved)
            raise SettlementExceeded(f"release {ref}: actual is above the reserved amount")
        self._append("release", ref, amount, res_id=entry["seq"], reason=reason[:200])

    def sha256(self) -> str:
        return "sha256:" + hashlib.sha256(self.path.read_bytes()).hexdigest()


def route_for_reader(
    reader: W36Reader, verdict: PageGateVerdict | None, champion_route: Route
) -> Route:
    """The route a reader stands for. A delegated decision is the champion's."""
    if reader is W36Reader.NATIVE_TEXT:
        return Route.NATIVE
    if reader is W36Reader.MISTRAL_OCR_4:
        return Route.MISTRAL_FALLBACK
    if reader is W36Reader.HOLD:
        return Route.QUARANTINE if verdict is PageGateVerdict.V_UNREADABLE else Route.UNRESOLVED
    return champion_route


class GateShadowEntry(ContractModel):
    """One page's gate observation. No image, no model text, no public exposure."""

    schema_version: Literal["1.0"] = "1.0"
    run_id: str
    seq: Annotated[int, Field(ge=0)]
    ts_utc: str
    page_key: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    doc_key: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    split: Literal["dev", "holdout", "prod_shadow"]
    gate_version: str
    admission: tuple[str, ...]
    deterministic_class: PageTechnicalClass
    gate_state: GateState
    gate_verdict: PageGateVerdict | None = None
    margin: GateMargin
    would_route: W36Reader
    champion_route: Route
    divergence: bool
    reason_codes: tuple[str, ...]
    cost_usd_micro: Annotated[int, Field(ge=0)] = 0
    image_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    input_tokens: Annotated[int, Field(ge=0)] = 0
    latency_ms: Annotated[int, Field(ge=0)] = 0
    request_id: str | None = None

    @model_validator(mode="after")
    def divergence_matches_readers(self) -> GateShadowEntry:
        if self.gate_state is GateState.SCORED and self.gate_verdict is None:
            raise ValueError("a scored shadow entry names the category it saw")
        delegated = self.would_route is W36Reader.DEFAULT
        expected = (
            False
            if delegated
            else route_for_reader(self.would_route, self.gate_verdict, self.champion_route)
            is not self.champion_route
        )
        if self.divergence != expected:
            raise ValueError("divergence must say whether the gate would change the reader")
        return self


def build_shadow_entry(
    *,
    run_id: str,
    seq: int,
    page_key: str,
    page: PageMetrics,
    decision: W36RouteDecision,
    admission: Sequence[str],
    champion_route: Route,
    cost_usd_micro: int = 0,
    split: Literal["dev", "holdout", "prod_shadow"] = "prod_shadow",
    doc_key: str | None = None,
    image_sha256: str | None = None,
    input_tokens: int = 0,
    latency_ms: int = 0,
    request_id: str | None = None,
) -> GateShadowEntry:
    """Record what the gate would have done, next to what the champion did."""
    delegated = decision.reader is W36Reader.DEFAULT
    return GateShadowEntry(
        run_id=run_id,
        seq=seq,
        ts_utc=_utc_now(),
        page_key=page_key,
        doc_key=doc_key,
        split=split,
        gate_version=decision.policy_version or W36_POLICY_VERSION,
        admission=tuple(admission),
        deterministic_class=classify_page(page),
        gate_state=decision.gate.state,
        gate_verdict=decision.gate.verdict,
        margin=decision.gate.margin,
        would_route=decision.reader,
        champion_route=champion_route,
        divergence=not delegated
        and route_for_reader(decision.reader, decision.gate.verdict, champion_route)
        is not champion_route,
        reason_codes=decision.reason_codes,
        cost_usd_micro=cost_usd_micro,
        image_sha256=image_sha256,
        input_tokens=input_tokens,
        latency_ms=latency_ms,
        request_id=request_id,
    )


class GateShadowLog:
    """Append-only JSONL of :class:`GateShadowEntry`, hash-chained line to line."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._entries: list[GateShadowEntry] = []
        self._previous = ZERO_SHA
        self._load()

    @property
    def entries(self) -> tuple[GateShadowEntry, ...]:
        return tuple(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def _load(self) -> None:
        self._entries = []
        self._previous = ZERO_SHA
        if not self.path.exists():
            return
        raw = self.path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise JournalError("shadow log ends in a partial line; refusing to append")
        for number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                raise JournalError(f"shadow line {number} is blank")
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise JournalError(f"shadow line {number} is corrupt") from exc
            if not isinstance(record, dict):
                raise JournalError(f"shadow line {number} is not an entry")
            digest = record.pop("sha", None)
            chained_from = record.pop("prev", None)
            if chained_from != self._previous or digest != _chain(record):
                raise JournalError("shadow log hash chain broken")
            self._entries.append(GateShadowEntry.model_validate(record))
            self._previous = digest

    def append(self, entry: GateShadowEntry) -> None:
        if entry.seq != len(self._entries):
            raise ValueError(
                f"shadow entry seq {entry.seq} does not continue the log at {len(self._entries)}"
            )
        body = entry.model_dump(by_alias=True, mode="json")
        record = {**body, "prev": self._previous, "sha": _chain(body)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as handle:
            handle.write((json.dumps(record, sort_keys=True) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        self._entries.append(entry)
        self._previous = record["sha"]


def shadow_record_from_entries(
    entries: Iterable[GateShadowEntry],
    *,
    champion_revision: str,
    challenger_revision: str,
    evidence_sha256: str,
) -> LearnedRouterShadowRecord:
    """Aggregate the log into the existing zero-authority shadow contract."""
    rows = list(entries)
    if not rows:
        raise ValueError("a shadow record needs at least one observation")
    champion: dict[str, int] = {}
    challenger: dict[str, int] = {}
    for row in rows:
        champion[row.champion_route.value] = champion.get(row.champion_route.value, 0) + 1
        key = route_for_reader(row.would_route, row.gate_verdict, row.champion_route).value
        challenger[key] = challenger.get(key, 0) + 1
    total = float(len(rows))
    return build_zero_authority_learned_router_shadow(
        champion_revision=champion_revision,
        challenger_revision=challenger_revision,
        evidence_sha256=evidence_sha256,
        champion_route_mix={key: value / total for key, value in sorted(champion.items())},
        challenger_route_mix={key: value / total for key, value in sorted(challenger.items())},
        # Outcomes join to a page offline by `page_key`, so no live entry has one.
        calibration_observations=0,
    )


__all__ = [
    "MICRO",
    "SPLITS",
    "BudgetExceeded",
    "GateCapLedger",
    "GateShadowEntry",
    "GateShadowLog",
    "InvalidAmount",
    "JournalError",
    "SettlementExceeded",
    "build_shadow_entry",
    "micro_from_usd",
    "route_for_reader",
    "shadow_record_from_entries",
]
