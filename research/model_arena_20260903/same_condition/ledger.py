"""Append-only, hash-chained cost ledger with a hard envelope cap.

Worst case is reserved before every paid call and replaced by the actual amount
after it (the hosted arm's rule). Committed spend = actual where settled, else
the outstanding reservation. A reservation that would cross the cap is refused.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ALERTS = (0.5, 0.8)  # budget alerts: recorded as events; 100% is a refusal


class BudgetExceeded(RuntimeError):
    pass


class SettlementExceeded(BudgetExceeded):
    """A call cost more than was reserved for it. Spend stays recorded (truthfully); the run
    stops. The reservation is never raised after the fact."""


class Ledger:
    def __init__(self, path: Path, envelope_id: str, cap_usd: float) -> None:
        self.path, self.envelope_id, self.cap = Path(path), envelope_id, float(cap_usd)
        self.events: list[dict[str, Any]] = []
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.events.append(json.loads(line))
            self._verify_chain()

    def _verify_chain(self) -> None:
        prev = "0" * 64
        for ev in self.events:
            body = {k: v for k, v in ev.items() if k != "sha"}
            if ev["prev"] != prev or ev["sha"] != _h(body):
                raise ValueError("ledger hash chain broken; refusing to append")
            prev = ev["sha"]

    def committed(self) -> float:
        reserved: dict[str, float] = {}
        settled: dict[str, float] = {}
        for ev in self.events:
            if ev["envelope_id"] != self.envelope_id:
                continue
            if ev["event"] == "reserve":
                reserved[ev["ref"]] = ev["usd"]
            elif ev["event"] in ("settle", "overrun"):
                settled[ev["ref"]] = ev["usd"]
        return round(
            sum(settled.get(r, u) for r, u in reserved.items())
            + sum(u for r, u in settled.items() if r not in reserved),
            9,
        )

    def _append(self, event: str, ref: str, usd: float, **extra: Any) -> None:
        prev = self.events[-1]["sha"] if self.events else "0" * 64
        body = {
            "seq": len(self.events),
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "envelope_id": self.envelope_id,
            "event": event,
            "ref": ref,
            "usd": usd,
            "prev": prev,
            **extra,
        }
        ev = {**body, "sha": _h(body)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
        self.events.append(ev)

    def reserve(self, ref: str, usd: float, *, allow_zero: bool = False) -> None:
        if not isinstance(usd, int | float) or usd < 0 or (usd == 0 and not allow_zero):
            raise BudgetExceeded("a reservation must be a positive worst-case amount")
        before = self.committed()
        if before + usd > self.cap + 1e-9:
            raise BudgetExceeded(f"reserve {usd} would take committed {before} past cap {self.cap}")
        self._append("reserve", ref, usd)
        after = before + usd
        for a in ALERTS:
            if before < a * self.cap <= after:
                self._append("alert", f"{int(a * 100)}%", after)

    def settle(self, ref: str, usd_actual: float) -> None:
        reserved = {e["ref"]: e["usd"] for e in self.events if e["event"] == "reserve"}
        if ref not in reserved:
            raise SettlementExceeded(f"settle {ref}: nothing was reserved for it")
        if usd_actual > reserved[ref] + 1e-9:
            self._append("overrun", ref, usd_actual, reserved=reserved[ref])
            raise SettlementExceeded(
                f"settle {ref}: actual {usd_actual} is above the reserved {reserved[ref]}"
            )
        self._append("settle", ref, usd_actual)

    def sha256(self) -> str:
        return "sha256:" + hashlib.sha256(self.path.read_bytes()).hexdigest()


def _h(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
