"""The cost journal: every amount validated, spend accumulates across re-runs, two writers."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from same_condition import adapters, dry_run, ledger, runner  # noqa: F401
from same_condition.ledger import BudgetExceeded, InvalidAmount, Ledger, LedgerBusy

ENV = "env-test"
BAD = [
    float("nan"),
    float("inf"),
    float("-inf"),
    -0.01,
    -5,
    True,
    False,
    "0.05",
    None,
    [0.05],
    Decimal("NaN"),
    Decimal("-1"),
    1e9,
    10**9,
]


def jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text("utf-8").splitlines()]


@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_every_bad_amount_is_refused_by_reserve_settle_and_cap(bad: Any, tmp_path: Path) -> None:
    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV, 1.0)
    with pytest.raises(InvalidAmount):
        lg.reserve("a", bad, allow_zero=True)
    assert not p.exists()  # nothing written
    lg.reserve("a", 0.5)
    with pytest.raises(InvalidAmount):
        lg.settle("a", bad)
    assert [e["event"] for e in jsonl(p) if e["event"] != "alert"] == ["reserve"]  # open, counted
    assert lg.committed() == 0.5
    with pytest.raises(InvalidAmount):
        Ledger(tmp_path / "c.jsonl", ENV, bad)


def test_an_input_with_more_than_six_decimals_is_refused_but_a_measured_actual_rounds_up(
    tmp_path: Path,
) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV, 1.0)
    with pytest.raises(InvalidAmount, match="6 decimals"):
        lg.reserve("a", 0.0000001)
    with pytest.raises(InvalidAmount, match="6 decimals"):
        Ledger(tmp_path / "c.jsonl", ENV, 1.0000001)
    lg.reserve("a", 0.01)
    lg.settle("a", 0.0012345671)  # measured: rounded UP to the next micro-dollar
    assert lg.committed_micro() == 1235


def test_money_is_exact_integer_micro_dollars(tmp_path: Path) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV, 10.0)
    for i in range(10):
        lg.reserve(f"p{i}", 0.1)
        lg.settle(f"p{i}", 0.1)
    assert lg.committed_micro() == 1_000_000 and lg.committed() == 1.0  # no 0.9999999 drift
    assert all(isinstance(e["usd_micro"], int) for e in lg.events)


@pytest.mark.parametrize("bad", [b for b in BAD if not isinstance(b, bool)], ids=repr)
def test_a_plan_with_a_bad_upper_bound_is_refused_at_validation(bad: Any, tmp_path: Path) -> None:
    plan = dry_run._plan("claude_sonnet_5_5", tmp_path, ["p0"], 0.05)
    plan["per_page_usd_upper"] = bad
    errs = runner.plan_errors(plan)
    assert any("per_page_usd_upper" in e for e in errs), errs
    plan["per_page_usd_upper"] = True
    assert any("per_page_usd_upper" in e for e in runner.plan_errors(plan))


def envelope(tmp_path: Path, cap: Any) -> Path:
    path = tmp_path / "env.json"
    path.write_text(
        json.dumps(
            {
                "envelope_id": dry_run.ENVELOPE_ID,
                "cap_usd": cap,
                "expires_at": "2099-01-01T00:00:00Z",
                "phases": ["P2"],
                "benchmark_id": "SC-1-DRYRUN",
            }
        ),
        encoding="utf-8",
    )
    return path


def run(plan: dict[str, Any], tmp_path: Path, cap: Any) -> dict[str, Any]:
    with dry_run.fake_world():
        return runner.execute(
            plan,
            envelope(tmp_path, cap),
            tmp_path / "ledger.jsonl",
            environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
            now=datetime(2026, 12, 6, tzinfo=UTC),
        )


def test_a_nan_bound_cannot_void_the_reservation_or_the_cap(tmp_path: Path) -> None:
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    plan = dry_run._plan("claude_sonnet_5_5", tmp_path, ["p0", "p1", "p2"], 0.05)
    plan["per_page_usd_upper"] = float("nan")
    with pytest.raises(runner.Refused, match="per_page_usd_upper"):
        run(plan, tmp_path, 0.01)
    assert not (tmp_path / "ledger.jsonl").exists()
    # the literal NaN as a plan file carries it
    plan["per_page_usd_upper"] = json.loads('{"x": NaN}')["x"]
    with pytest.raises(runner.Refused):
        run(plan, tmp_path, 0.01)
    # a NaN or negative cap in the envelope
    plan["per_page_usd_upper"] = 0.05
    for cap in (float("nan"), -1, "10", None):
        with pytest.raises(BudgetExceeded):
            run(plan, tmp_path, cap)


def test_re_running_a_plan_on_one_ledger_accumulates_spend(tmp_path: Path) -> None:
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    (tmp_path / "p1.png").write_bytes(dry_run.IMAGE)
    seen = []
    for i in range(3):
        plan = dry_run._plan("claude_sonnet_5_5", tmp_path, ["p0", "p1"], 0.03)
        plan["outputs_dir"] = str(tmp_path / f"raw{i}")  # a fresh store each time
        out = run(plan, tmp_path, 10.0)
        seen.append(Ledger(tmp_path / "ledger.jsonl", dry_run.ENVELOPE_ID, 10.0).committed())
        assert out["usd"] == 0.048
    assert seen == [0.048, 0.096, 0.144]


def test_the_third_re_run_is_refused_when_it_would_cross_the_cap(tmp_path: Path) -> None:
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    (tmp_path / "p1.png").write_bytes(dry_run.IMAGE)
    for i in range(2):
        plan = dry_run._plan("claude_sonnet_5_5", tmp_path, ["p0", "p1"], 0.03)
        plan["outputs_dir"] = str(tmp_path / f"raw{i}")
        run(plan, tmp_path, 0.13)
    plan["outputs_dir"] = str(tmp_path / "raw2")
    with pytest.raises(BudgetExceeded, match="does not fit"):
        run(plan, tmp_path, 0.13)
    assert Ledger(tmp_path / "ledger.jsonl", dry_run.ENVELOPE_ID, 10.0).committed() == 0.096


def test_an_open_reservation_blocks_a_second_one_until_it_is_settled_or_released(
    tmp_path: Path,
) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV, 1.0)
    lg.reserve("a", 0.3)
    with pytest.raises(BudgetExceeded, match="already has an open"):
        lg.reserve("a", 0.3)
    lg.settle("a", 0.1)
    lg.reserve("a", 0.3)  # a re-run: a NEW entry
    lg.settle("a", 0.2)
    assert lg.committed_micro() == 300_000  # 0.1 + 0.2 add
    lg.reserve("b", 0.4)
    with pytest.raises(ValueError, match="reason"):
        lg.release("b", reason=" ")
    lg.release("b", reason="aborted before any call")  # a paid release books the upper bound
    assert lg.committed_micro() == 700_000 and lg.open_refs() == []
    with pytest.raises(BudgetExceeded, match="no open reservation"):
        lg.settle("b", 0.0)


def test_a_stale_second_writer_sees_the_first_writers_reservation(tmp_path: Path) -> None:
    p = tmp_path / "l.jsonl"
    a, b = Ledger(p, ENV, 1.0), Ledger(p, ENV, 1.0)
    a.reserve("x", 0.6)
    with pytest.raises(BudgetExceeded, match="past cap"):
        b.reserve("y", 0.6)  # b was loaded before a wrote
    b.reserve("y", 0.4)
    assert Ledger(p, ENV, 1.0).committed_micro() == 1_000_000


def test_concurrent_writers_never_exceed_the_cap_or_fork_the_chain(tmp_path: Path) -> None:
    p = tmp_path / "l.jsonl"
    Ledger(p, ENV, 1.0)
    results: list[str] = []

    def worker(n: int) -> None:
        try:
            Ledger(p, ENV, 1.0).reserve(f"r{n}", 0.2)
            results.append("ok")
        except BudgetExceeded:
            results.append("refused")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 5 and results.count("refused") == 5
    final = Ledger(p, ENV, 1.0)  # a forked chain would raise here
    assert final.committed_micro() == 1_000_000


def test_a_held_lock_fails_closed_and_is_never_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV, 1.0)
    monkeypatch.setattr(ledger, "LOCK_WAIT_SECONDS", 0.2)
    lock = tmp_path / "l.jsonl.lock"
    lock.write_text("held", encoding="utf-8")
    with pytest.raises(LedgerBusy):
        lg.reserve("a", 0.1)
    assert lock.exists() and not p.exists()


def test_a_partial_or_corrupt_line_fails_closed(tmp_path: Path) -> None:
    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV, 1.0)
    lg.reserve("a", 0.1)
    good = p.read_bytes()
    p.write_bytes(good + b'{"seq": 2, "ev')  # a crash mid-write
    with pytest.raises(ValueError, match="partial"):
        Ledger(p, ENV, 1.0)
    p.write_bytes(good + b"not json\n")
    with pytest.raises(ValueError, match="corrupt"):
        Ledger(p, ENV, 1.0)
    p.write_bytes(good + b"\n")
    with pytest.raises(ValueError, match="blank"):
        Ledger(p, ENV, 1.0)
    p.write_bytes(good)
    assert Ledger(p, ENV, 1.0).committed_micro() == 100_000
    with pytest.raises(ValueError, match="partial"):
        p.write_bytes(good[:-5])
        lg.reserve("b", 0.1)  # a writer holding a stale view reloads and refuses too


def test_a_stopped_free_arm_closes_its_zero_reservation(tmp_path: Path) -> None:
    from benchmark.runners import claude_cli_headless as cli

    limit = (
        json.dumps({"type": "result", "is_error": True, "result": "usage limit"}) + "\n"
    ).encode()
    plan = dry_run._plan("claude_cli_subscription", tmp_path, ["p0"], 0.0)
    plan["outputs_dir"] = str(tmp_path / "raw")
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    spawn = lambda *a, **k: (1, limit, b"")  # noqa: E731
    with dry_run.fake_world(spawn=spawn), pytest.raises(cli.UsageLimitReached):
        runner.execute(
            plan,
            envelope(tmp_path, 1.0),
            tmp_path / "ledger.jsonl",
            environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
            now=datetime(2026, 12, 6, tzinfo=UTC),
        )
    assert [e["event"] for e in jsonl(tmp_path / "ledger.jsonl")] == ["reserve", "release"]
    assert Ledger(tmp_path / "ledger.jsonl", dry_run.ENVELOPE_ID, 1.0).open_refs() == []


# ---- release never books a paid call at 0 ----------------------------------------------------


def test_a_paid_release_books_the_upper_bound_unless_a_measured_actual_is_given(
    tmp_path: Path,
) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV, 10.0)
    lg.reserve("a", 0.3)
    with pytest.raises(InvalidAmount, match="never released at 0"):
        lg.release("a", reason="call died", actual=0)
    assert lg.open_refs() == ["a"] and lg.committed_micro() == 300_000
    lg.release("a", reason="call died")  # no measured figure: the worst case stands
    assert lg.open_refs() == [] and lg.committed_micro() == 300_000
    assert jsonl(tmp_path / "l.jsonl")[-1]["usd_micro"] == 300_000
    lg.reserve("b", 0.3)
    lg.release("b", reason="provider billing says 0.05", actual=0.05)
    assert lg.committed_micro() == 350_000
    lg.reserve("c", 0.3)
    with pytest.raises(BudgetExceeded):
        lg.release("c", reason="over", actual=0.31)
    assert jsonl(tmp_path / "l.jsonl")[-1]["event"] == "overrun"
    with pytest.raises(InvalidAmount):
        lg.release("c", reason="x", actual=float("nan"))


def test_only_a_zero_reservation_may_release_at_zero(tmp_path: Path) -> None:
    lg = Ledger(tmp_path / "l.jsonl", ENV, 1.0)
    lg.reserve("s", 0.0, allow_zero=True)
    lg.release("s", reason="subscription call aborted")
    lg.reserve("t", 0.0, allow_zero=True)
    lg.release("t", reason="aborted", actual=0)
    assert lg.committed_micro() == 0 and lg.open_refs() == []


# ---- tail anchor -----------------------------------------------------------------------------


def seeded(tmp_path: Path, n_pages: int = 3) -> tuple[Path, Ledger]:
    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV, 10.0)
    for i in range(n_pages):
        lg.reserve(f"p{i}", 0.5)
        lg.settle(f"p{i}", 0.4)
    return p, lg


def keep_lines(p: Path, k: int) -> None:
    lines = p.read_bytes().splitlines(keepends=True)
    p.write_bytes(b"".join(lines[:k]))


@pytest.mark.parametrize("drop", [1, 2, 4])
def test_dropping_trailing_lines_is_detected_not_under_counted(tmp_path: Path, drop: int) -> None:
    p, lg = seeded(tmp_path)
    total = len(lg.events)
    keep_lines(p, total - drop)
    with pytest.raises(ledger.LedgerAnchorError, match="trailing lines are gone"):
        Ledger(p, ENV, 10.0)


def test_a_missing_sidecar_next_to_a_journal_refuses_until_an_explicit_init(
    tmp_path: Path,
) -> None:
    p, _ = seeded(tmp_path)
    tail = tmp_path / "l.jsonl.tail"
    tail.unlink()
    with pytest.raises(ledger.LedgerAnchorError, match="init-anchor"):
        Ledger(p, ENV, 10.0)
    keep_lines(p, 3)  # an attacker deletes both: the person running --init-anchor checks first
    lg = Ledger(p, ENV, 10.0, init_anchor=True)
    assert tail.exists() and lg.committed_micro() > 0
    Ledger(p, ENV, 10.0)  # loads normally now
    empty = tmp_path / "new.jsonl"
    Ledger(empty, ENV, 1.0)  # an empty journal needs no anchor


def test_init_anchor_does_not_override_an_existing_anchor(tmp_path: Path) -> None:
    p, lg = seeded(tmp_path)
    keep_lines(p, len(lg.events) - 1)
    with pytest.raises(ledger.LedgerAnchorError):
        Ledger(p, ENV, 10.0, init_anchor=True)


def test_a_journal_one_entry_ahead_of_the_sidecar_is_re_anchored(tmp_path: Path) -> None:
    p, lg = seeded(tmp_path)
    tail = tmp_path / "l.jsonl.tail"
    before = json.loads(tail.read_text("utf-8"))
    lg.reserve("late", 0.5)
    assert json.loads(tail.read_text("utf-8"))["count"] == before["count"] + 1
    tail.write_text(json.dumps(before), encoding="utf-8")  # the crash: appended, not anchored
    again = Ledger(p, ENV, 10.0)
    assert json.loads(tail.read_text("utf-8"))["count"] == before["count"] + 1
    assert again.open_refs() == ["late"]


def test_a_crash_between_append_and_anchor_is_survivable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p, lg = seeded(tmp_path)

    def die(self: Ledger) -> None:
        raise OSError("killed")

    monkeypatch.setattr(Ledger, "_write_anchor", die)
    with pytest.raises(OSError):
        lg.reserve("x", 0.5)
    monkeypatch.undo()
    again = Ledger(p, ENV, 10.0)  # one ahead: accepted and re-anchored
    assert "x" in again.open_refs()
    again.settle("x", 0.1)


def test_two_entries_ahead_or_a_wrong_hash_or_a_garbled_sidecar_refuse(tmp_path: Path) -> None:
    p, lg = seeded(tmp_path)
    tail = tmp_path / "l.jsonl.tail"
    good = json.loads(tail.read_text("utf-8"))
    behind2 = {"count": good["count"] - 2, "sha": lg.events[good["count"] - 3]["sha"]}
    tail.write_text(json.dumps(behind2), encoding="utf-8")
    with pytest.raises(ledger.LedgerAnchorError, match="not a one-entry crash gap"):
        Ledger(p, ENV, 10.0)
    tail.write_text(json.dumps({**good, "sha": "0" * 64}), encoding="utf-8")
    with pytest.raises(ledger.LedgerAnchorError, match="not the anchored one"):
        Ledger(p, ENV, 10.0)
    for junk in ("not json", "{}", '{"count": true, "sha": "x"}', '{"count": 0, "sha": "x"}'):
        tail.write_text(junk, encoding="utf-8")
        with pytest.raises(ledger.LedgerAnchorError, match="unreadable"):
            Ledger(p, ENV, 10.0)


def test_a_different_journal_of_the_same_length_is_refused(tmp_path: Path) -> None:
    p, lg = seeded(tmp_path)
    other = tmp_path / "o" / "l.jsonl"
    other.parent.mkdir()
    o = Ledger(other, ENV, 10.0)
    for i in range(len(lg.events) // 2):
        o.reserve(f"q{i}", 0.1)
        o.settle(f"q{i}", 0.0)
    p.write_bytes(other.read_bytes())  # a valid chain, a different history
    with pytest.raises(ledger.LedgerAnchorError):
        Ledger(p, ENV, 10.0)


def test_the_lock_names_its_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    p = tmp_path / "l.jsonl"
    lg = Ledger(p, ENV, 1.0)
    seen: list[str] = []
    real = lg._append

    def spy(*a: Any, **k: Any) -> None:
        seen.append((tmp_path / "l.jsonl.lock").read_text("ascii"))
        real(*a, **k)

    monkeypatch.setattr(lg, "_append", spy)
    lg.reserve("a", 0.1)
    assert seen and seen[0].startswith(f"pid={os.getpid()} ts=")
    assert not (tmp_path / "l.jsonl.lock").exists()


def test_the_runner_refuses_a_ledger_without_its_anchor_until_init_anchor(tmp_path: Path) -> None:
    (tmp_path / "p0.png").write_bytes(dry_run.IMAGE)
    plan = dry_run._plan("claude_sonnet_5_5", tmp_path, ["p0"], 0.03)
    run(plan, tmp_path, 10.0)
    (tmp_path / "ledger.jsonl.tail").unlink()
    plan["outputs_dir"] = str(tmp_path / "raw2")
    with pytest.raises(ledger.LedgerAnchorError):
        run(plan, tmp_path, 10.0)
    with dry_run.fake_world():
        out = runner.execute(
            plan,
            tmp_path / "env.json",
            tmp_path / "ledger.jsonl",
            environ={runner.ENV_NAME: dry_run.ENVELOPE_ID},
            now=datetime(2026, 12, 6, tzinfo=UTC),
            init_anchor=True,
        )
    assert out["pages"] == 1
