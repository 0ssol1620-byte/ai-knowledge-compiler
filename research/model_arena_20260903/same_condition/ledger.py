"""Append-only, hash-chained cost journal with a hard envelope cap.

Money is an integer number of micro-dollars everywhere (no float drift); every amount that comes
in is validated (finite, not a bool/str/None, not negative, at most ``MAX_USD``, and an input from
a plan or envelope has at most 6 decimals) and a bad one is refused before anything is written.

The journal is an event log, not a map keyed by page id:
  reserve  opens a NEW entry (``id`` = its seq) with the worst case for a ref
  settle   closes that entry with the actual (``res_id``); each settle is its own entry
  overrun  closes it with an actual ABOVE the reservation (spend recorded, run stops)
  release  closes it with 0, an explicit human/driver decision that nothing was spent
Committed = every closed entry's actual + every open reservation. A ref may be reserved again
(a re-run) only as a new entry, and its actuals ADD; a ref with an open reservation cannot be
reserved again until it is settled or released. The cap check is committed + new <= cap.

Two writers: every mutation takes an exclusive lock file, reloads and re-verifies the journal,
then appends one whole line with fsync. A partial or corrupt line fails closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

ALERTS = (50, 80)  # budget alerts in percent: recorded as events; 100% is a refusal
MAX_USD = Decimal(1000)  # no single amount above this is believable in this program
MICRO = 1_000_000
LOCK_WAIT_SECONDS = 10.0


class BudgetExceeded(RuntimeError):
    pass


class InvalidAmount(BudgetExceeded):
    """A monetary input that is not a finite, non-negative, bounded amount."""


class SettlementExceeded(BudgetExceeded):
    """A call cost more than was reserved for it, or there was nothing to settle. Spend stays
    recorded (truthfully); the run stops. The reservation is never raised after the fact."""


class LedgerBusy(BudgetExceeded):
    """Another writer holds the journal lock. Fail closed; never break a lock."""


def usd_to_micro(value: object, *, round_up: bool = False, what: str = "amount") -> int:
    """Exact integer micro-dollars of ``value`` or InvalidAmount. ``round_up`` is for measured
    actuals (more than 6 decimals are rounded UP, the conservative direction); an input such as a
    plan bound or a cap must already be exact to 6 decimals."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise InvalidAmount(f"{what} must be a number")
    d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    if not d.is_finite() or d < 0:
        raise InvalidAmount(f"{what} must be finite and not negative")
    if d > MAX_USD:
        raise InvalidAmount(f"{what} is above {MAX_USD} USD")
    micro = d * MICRO
    whole = micro.to_integral_value(rounding=ROUND_CEILING)
    if whole != micro and not round_up:
        raise InvalidAmount(f"{what} has more than 6 decimals")
    return int(whole)


def micro_to_usd(micro: int) -> float:
    return float(Decimal(micro) / MICRO)


class Ledger:
    def __init__(self, path: Path, envelope_id: str, cap_usd: object) -> None:
        self.path, self.envelope_id = Path(path), envelope_id
        self.cap_micro = usd_to_micro(cap_usd, what="cap")
        if self.cap_micro <= 0:
            raise InvalidAmount("cap must be positive")
        self.cap = micro_to_usd(self.cap_micro)
        self.events: list[dict[str, Any]] = []
        self._reload()

    # -- journal -------------------------------------------------------------------------------

    def _reload(self) -> None:
        self.events = []
        if not self.path.exists():
            return
        raw = self.path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise ValueError("ledger ends in a partial line; refusing to append")
        for n, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                raise ValueError(f"ledger line {n} is blank; refusing to append")
            try:
                ev = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"ledger line {n} is corrupt; refusing to append") from exc
            if not isinstance(ev, dict):
                raise ValueError(f"ledger line {n} is not an event; refusing to append")
            self.events.append(ev)
        prev = "0" * 64
        for i, ev in enumerate(self.events):
            body = {k: v for k, v in ev.items() if k != "sha"}
            if ev.get("seq") != i or ev.get("prev") != prev or ev.get("sha") != _h(body):
                raise ValueError("ledger hash chain broken; refusing to append")
            prev = ev["sha"]

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        lock = self.path.with_name(self.path.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except (FileExistsError, PermissionError):  # Windows: a lock being deleted
                if time.monotonic() > deadline:
                    raise LedgerBusy("the ledger is locked by another writer") from None
                time.sleep(0.02)
        try:
            os.close(fd)
            self._reload()  # what another writer appended since this instance last looked
            yield
        finally:
            lock.unlink(missing_ok=True)

    def _append(self, event: str, ref: str, usd_micro: int, **extra: Any) -> None:
        prev = self.events[-1]["sha"] if self.events else "0" * 64
        body = {
            "seq": len(self.events),
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "envelope_id": self.envelope_id,
            "event": event,
            "ref": ref,
            "usd_micro": usd_micro,
            "prev": prev,
            **extra,
        }
        ev = {**body, "sha": _h(body)}
        line = (json.dumps(ev, sort_keys=True) + "\n").encode("utf-8")
        with self.path.open("ab") as fh:
            fh.write(line)  # one whole line in one write
            fh.flush()
            os.fsync(fh.fileno())
        self.events.append(ev)

    # -- accounting ----------------------------------------------------------------------------

    def _entries(self) -> tuple[dict[int, dict[str, Any]], int]:
        """(open reservations by entry id, closed actuals in micro-dollars) for this envelope."""
        open_: dict[int, dict[str, Any]] = {}
        closed = 0
        for ev in self.events:
            if ev["envelope_id"] != self.envelope_id:
                continue
            if ev["event"] == "reserve":
                open_[ev["seq"]] = ev
            elif ev["event"] in ("settle", "overrun", "release"):
                open_.pop(ev["res_id"], None)
                closed += ev["usd_micro"]
        return open_, closed

    def committed_micro(self) -> int:
        open_, closed = self._entries()
        return int(closed + sum(e["usd_micro"] for e in open_.values()))

    def committed(self) -> float:
        return micro_to_usd(self.committed_micro())

    def open_refs(self) -> list[str]:
        return [e["ref"] for e in self._entries()[0].values()]

    def reserve(self, ref: str, usd: object, *, allow_zero: bool = False) -> None:
        micro = usd_to_micro(usd, what="reservation")
        if micro == 0 and not allow_zero:
            raise InvalidAmount("a reservation must be a positive worst-case amount")
        with self._exclusive():
            if ref in self.open_refs():
                raise BudgetExceeded(f"reserve {ref}: it already has an open reservation")
            before = self.committed_micro()
            if before + micro > self.cap_micro:
                raise BudgetExceeded(
                    f"reserve {micro_to_usd(micro)} would take committed "
                    f"{micro_to_usd(before)} past cap {self.cap}"
                )
            self._append("reserve", ref, micro)
            after = before + micro
            for pct in ALERTS:
                if 100 * before < pct * self.cap_micro <= 100 * after:
                    self._append("alert", f"{pct}%", after)

    def _open_entry(self, ref: str) -> dict[str, Any]:
        mine = [e for e in self._entries()[0].values() if e["ref"] == ref]
        if not mine:
            raise SettlementExceeded(f"settle {ref}: no open reservation for it")
        return mine[-1]

    def settle(self, ref: str, usd_actual: object) -> None:
        # a bad actual leaves the reservation OPEN (still counted): spend is unknown, fail closed
        micro = usd_to_micro(usd_actual, round_up=True, what="settlement")
        with self._exclusive():
            entry = self._open_entry(ref)
            if micro > entry["usd_micro"]:
                self._append(
                    "overrun", ref, micro, res_id=entry["seq"], reserved=entry["usd_micro"]
                )
                raise SettlementExceeded(
                    f"settle {ref}: actual {micro_to_usd(micro)} is above the reserved "
                    f"{micro_to_usd(entry['usd_micro'])}"
                )
            self._append("settle", ref, micro, res_id=entry["seq"])

    def release(self, ref: str, *, reason: str) -> None:
        """Close an open reservation with 0: an explicit decision that nothing was spent."""
        if not reason.strip():
            raise ValueError("a release names its reason")
        with self._exclusive():
            entry = self._open_entry(ref)
            self._append("release", ref, 0, res_id=entry["seq"], reason=reason)

    def sha256(self) -> str:
        return "sha256:" + hashlib.sha256(self.path.read_bytes()).hexdigest()


def _h(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
