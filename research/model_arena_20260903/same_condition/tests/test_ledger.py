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
    lg.release("b", reason="aborted before any call")
    assert lg.committed_micro() == 300_000 and lg.open_refs() == []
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
