"""Custody of the sealed H2 gold: a hash-chained access log that makes "opened once" mechanical.

Offline, stdlib only. This module NEVER reads the real H2 gold in any test or dry run:
``dry_run=True`` refuses the real H2 path and digest by name. The real open is performed by
the custodian (a person
or a separate agent with no implementation context), on the custodian's machine, after the lead and
an independent reviewer froze the preregistration. Nothing here is calibrated.

Concurrency: every append takes an exclusive lock file (``<log>.lock``, O_EXCL) and re-reads the
whole log under it; an instance whose in-memory view differs from the file is STALE and refuses
(``LOG_STALE``) before anything is written or read, so two processes cannot both open. A lock
left by a crash is never broken automatically (``LOG_LOCKED``): the custodian removes it by hand.

Sequence: ``seal`` (once) -> ``request_open`` (every precondition, refusals are logged) ->
``open_gold``
(once, ever). The ``open`` line is written BEFORE the file is read (write-ahead): a crash after the
read still leaves the open on record, and a second open is refused whatever happens to the first.
A policy changed after the open is a new policy version and needs a new holdout (not a re-open).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# RTR-9 build receipt, profile eg04 (the digest of the sealed file; the file is never read here)
H2_GOLD_SEALED_SHA256 = "sha256:34cb15b43e4ce0e4cb77ac29a906f29ce91dcfed1843c19297a1ebb652337cae"
# RTR-9 r2 manifest.h2.json (225 documents)
H2_MANIFEST_SHA256 = "sha256:48202887e9b905898c09923f52d9a7622ee06ca9d03a83398c495317ef4b5a3b"
REQUIRED_SHA = (
    "prereg_sha256",
    "independent_review_receipt_sha256",
    "policies_sha256",
    "runner_code_sha256",
    "scorer_code_sha256",
    "a0_raw_manifest_sha256",
)
_SHA = re.compile(r"sha256:[0-9a-f]{64}")
_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class CustodyError(RuntimeError):
    """Named refusal; ``code`` is the stable name tests and operators match on."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code} {detail}".strip())
        self.code = code


def _h(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if path.exists():
        prev = "0" * 64
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            try:
                ev = json.loads(line)
                body = {k: v for k, v in ev.items() if k != "sha"}
                ok = ev["seq"] == i and ev["prev"] == prev and ev["sha"] == _h(body)
            except (ValueError, KeyError, TypeError):
                ok = False
            if not ok:
                raise CustodyError("LOG_CHAIN_BROKEN", f"line {i}")
            prev = ev["sha"]
            events.append(ev)
    return events


class AccessLog:
    """Append-only, hash-chained, one line per touch. A broken chain refuses everything.

    Not a cache: ``append`` locks, re-reads the file and refuses a stale instance, so the open-once
    rule holds across processes (a stale instance must be rebuilt with a fresh ``AccessLog``)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.events: list[dict[str, Any]] = _read(self.path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock = self.path.with_name(self.path.name + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise CustodyError(
                "LOG_LOCKED", f"{lock.name} exists: another touch, or a crash"
            ) from None
        try:
            yield
        finally:
            os.close(fd)
            lock.unlink()

    def append(self, event: str, now: datetime, **fields: Any) -> dict[str, Any]:
        with self._locked():
            if _read(self.path) != self.events:
                raise CustodyError("LOG_STALE", "the log changed since this instance loaded it")
            body = {
                "seq": len(self.events),
                "prev": self.events[-1]["sha"] if self.events else "0" * 64,
                "event": event,
                "ts": _stamp(now),
                **fields,
            }
            ev = {**body, "sha": _h(body)}
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(ev, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())  # durable before anything is read
            self.events.append(ev)
            return ev

    def of(self, event: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] == event]


def scorer_digest(paths: Sequence[Path]) -> str:
    """Digest of the scorer bundle: sha256 of ``<file sha256>  <file name>`` lines, sorted by name.

    One file or several (the scorer plus the frozen reader); the names are part of the pin."""
    lines = sorted(
        f"{hashlib.sha256(Path(p).read_bytes()).hexdigest()}  {Path(p).name}\n" for p in paths
    )
    return "sha256:" + hashlib.sha256("".join(lines).encode()).hexdigest()


def seal(
    log: AccessLog, *, gold_sha256: str, manifest_sha256: str, custodian: str, now: datetime
) -> None:
    """Record, once, which sealed file is in custody. The file itself is not read."""
    if log.of("seal"):
        raise CustodyError("ALREADY_SEALED")
    if (
        not (_SHA.fullmatch(gold_sha256) and _SHA.fullmatch(manifest_sha256))
        or not custodian.strip()
    ):
        raise CustodyError(
            "BAD_SEAL", "needs sha256:<64 hex> for gold and manifest, and a custodian"
        )
    log.append(
        "seal", now, gold_sha256=gold_sha256, manifest_sha256=manifest_sha256, custodian=custodian
    )


def _refuse(log: AccessLog, now: datetime, code: str, who: str, detail: str = "") -> CustodyError:
    log.append("refused", now, code=code, requester=who)  # refusals are touches too
    return CustodyError(code, detail)


def request_open(log: AccessLog, pre: dict[str, Any], *, requester: str, now: datetime) -> str:
    """Check every precondition; on success log a one-time grant and return its id."""
    sealed = log.of("seal")
    if not sealed:
        raise _refuse(log, now, "NOT_SEALED", requester)
    if log.of("open"):
        raise _refuse(
            log,
            now,
            "ALREADY_OPENED",
            requester,
            "H2 is opened once; a changed policy needs a new holdout",
        )
    if requester.strip() == sealed[0]["custodian"]:
        raise _refuse(
            log, now, "SELF_CUSTODY", requester, "the custodian does not request their own open"
        )
    for name in REQUIRED_SHA:
        if name not in pre:
            raise _refuse(log, now, f"PRECONDITION_MISSING:{name}", requester)
        if not (isinstance(pre[name], str) and _SHA.fullmatch(pre[name])):
            raise _refuse(log, now, f"PRECONDITION_BAD:{name}", requester)
    frozen = pre.get("prereg_frozen_at")
    if not (isinstance(frozen, str) and _UTC.fullmatch(frozen)):
        raise _refuse(log, now, "PRECONDITION_MISSING:prereg_frozen_at", requester)
    if pre.get("h2_manifest_sha256") != sealed[0]["manifest_sha256"]:
        raise _refuse(
            log,
            now,
            "PRECONDITION_BAD:h2_manifest_sha256",
            requester,
            "the runs used a different manifest",
        )
    arms = pre.get("arm_raw_manifests")
    if not isinstance(arms, dict) or len(arms) < 2:
        raise _refuse(log, now, "PRECONDITION_MISSING:arm_raw_manifests", requester)
    for arm, m in arms.items():
        if not (
            isinstance(m, dict)
            and _SHA.fullmatch(str(m.get("sha256")))
            and _UTC.fullmatch(str(m.get("created_at")))
        ):
            raise _refuse(log, now, f"PRECONDITION_BAD:arm_raw_manifests.{arm}", requester)
        if m["created_at"] <= frozen:  # fixed-width UTC strings compare as time
            raise _refuse(
                log,
                now,
                "FREEZE_NOT_BEFORE_RUN",
                requester,
                f"{arm} output is not after prereg_frozen_at",
            )
    grant = hashlib.sha256(
        json.dumps([sealed[0]["sha"], pre, _stamp(now)], sort_keys=True).encode()
    ).hexdigest()[:24]
    log.append(
        "grant",
        now,
        grant_id=grant,
        requester=requester,
        preconditions_sha256="sha256:" + _h(pre),
        scorer_code_sha256=pre["scorer_code_sha256"],
    )
    return grant


def open_gold(
    log: AccessLog,
    grant_id: str,
    path: Path,
    *,
    scorer_paths: Sequence[Path],
    now: datetime,
    dry_run: bool = False,
) -> bytes:
    """The one open. The scorer bundle must hash to the granted pin BEFORE anything is opened;
    then write-ahead: the line is appended (locked, fsync'd), then the file is read."""
    path = Path(path)
    if dry_run and ("eg04" in {p.lower() for p in path.parts} or path.name == "gold.sealed.jsonl"):
        raise CustodyError("DRYRUN_TOUCHES_H2", "a dry run never names the sealed H2 file")
    sealed = log.of("seal")
    if not sealed:
        raise _refuse(log, now, "NOT_SEALED", "?")
    if log.of("open"):
        raise _refuse(log, now, "ALREADY_OPENED", "?")
    grants = [g for g in log.of("grant") if g["grant_id"] == grant_id]
    if not grants:
        raise _refuse(log, now, "GRANT_UNKNOWN", "?")
    if scorer_digest(scorer_paths) != grants[0]["scorer_code_sha256"]:
        raise _refuse(log, now, "SCORER_HASH_MISMATCH", "?", "the scorer is not the pinned one")
    log.append(
        "open",
        now,
        grant_id=grant_id,
        path_name=path.name,
        expected_sha256=sealed[0]["gold_sha256"],
    )
    data = path.read_bytes()
    got = "sha256:" + hashlib.sha256(data).hexdigest()
    if dry_run and got == H2_GOLD_SEALED_SHA256:
        raise CustodyError("DRYRUN_TOUCHES_H2", "the bytes are the real H2 gold")
    if got != sealed[0]["gold_sha256"]:
        log.append("refused", now, code="GOLD_SHA_MISMATCH", requester="?")
        raise CustodyError("GOLD_SHA_MISMATCH", "the file in custody is not the sealed one")
    return data
