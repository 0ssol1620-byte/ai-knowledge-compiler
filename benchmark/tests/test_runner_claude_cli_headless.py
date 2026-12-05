"""Headless Claude CLI arm against a fake spawn only: no process, no network, no login read."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from benchmark.run_benchmark import parser_output_validator
from benchmark.runners import claude_cli_headless as cli
from benchmark.runners.base import RunnerUnavailable

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = parser_output_validator(ROOT / "benchmark" / "manifest.yaml")
MODEL = "claude-sonnet-5-5"
IMAGE = b"\x89PNG fake page bytes"


def case() -> dict[str, Any]:
    return {
        "benchmark_case_id": "page-1",
        "page_index": 0,
        "source": {"content_type": "image/png", "bytes_base64": base64.b64encode(IMAGE).decode()},
    }


def init(**over: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "system",
        "subtype": "init",
        "model": MODEL,
        "tools": [],
        "mcp_servers": [],
        "skills": [],
        "slash_commands": [],
        "apiKeySource": "none",
        "plugins": [{"name": "builtin-plugin"}],
        "agents": ["general-purpose"],  # appear in init, are not tools
    }
    event.update(over)
    return event


def result(**over: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "# Page\n\n| a | b |",
        "stop_reason": "end_turn",
        "total_cost_usd": 0.0028,
        "usage": {
            "input_tokens": 1500,
            "output_tokens": 420,
            "cache_creation_input_tokens": 670,
            "cache_read_input_tokens": 0,
        },
        "modelUsage": {MODEL: {"inputTokens": 1500, "outputTokens": 420, "costUSD": 0.0028}},
    }
    event.update(over)
    return event


def stream(*events: dict[str, Any]) -> bytes:
    return ("\n".join(json.dumps(e) for e in events) + "\n").encode()


CLEAN = stream(init(), {"type": "assistant"}, result())


class Spawn:
    """Answers in order (the last repeats); an Exception in the list is raised."""

    def __init__(self, *answers: tuple[int, bytes] | Exception) -> None:
        self.answers, self.calls = list(answers), []

    def __call__(self, argv, stdin, env, cwd, timeout):  # type: ignore[no-untyped-def]
        self.calls.append({"argv": list(argv), "stdin": stdin, "env": env, "cwd": cwd})
        a = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if isinstance(a, Exception):
            raise a
        return a[0], a[1], b""


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("AKC_BENCHMARK_ENDPOINT_ALLOWLIST", cli.ALLOW_HOST)

    def go(spawn: Spawn, **kw: Any) -> tuple[dict[str, Any], list[float]]:
        monkeypatch.setattr(cli, "spawn", spawn)
        monkeypatch.setattr(cli, "find_executable", lambda: "claude")
        sleeps: list[float] = []
        kwargs: dict[str, Any] = {"model": MODEL, "allow_network": True}
        kwargs.update(kw)
        return cli.run(case(), sleep=sleeps.append, **kwargs), sleeps

    return go


def test_success_uses_exactly_the_verified_invocation(world) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, CLEAN))
    row, sleeps = world(spawn)
    call = spawn.calls[0]
    argv = call["argv"]
    assert argv[:7] == [
        "claude",
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert argv[argv.index("--model") + 1] == MODEL
    assert argv[argv.index("--tools") + 1] == ""  # none
    assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--max-turns") + 1] == "1" and "--no-session-persistence" in argv
    assert argv[argv.index("--system-prompt") + 1] == cli.SYSTEM_PROMPT
    assert "--bare" not in argv and "--allowedTools" not in argv
    assert Path(argv[argv.index("--mcp-config") + 1]).name == "empty-mcp.json"
    env = call["env"]
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    message = json.loads(call["stdin"])
    blocks = message["message"]["content"]
    assert message["type"] == "user" and [b["type"] for b in blocks] == ["image", "text"]
    assert blocks[0]["source"]["data"] == base64.b64encode(IMAGE).decode()
    receipt = row["metrics"]["receipt"]
    assert receipt["served_model_id"] == MODEL and receipt["attempts"] == 1
    assert receipt["cli_reported_cost_usd"] == 0.0028  # list-equivalent, NOT billed
    assert receipt["usage"]["cache_creation_input_tokens"] == 670
    assert receipt["model_usage"] == {
        MODEL: {"inputTokens": 1500, "outputTokens": 420, "costUSD": 0.0028}
    }
    assert receipt["cli_harness_overhead_tokens"] == cli.CLI_HARNESS_OVERHEAD_TOKENS == 670
    assert receipt["init"]["tools"] == [] and receipt["init"]["agents"] == ["general-purpose"]
    assert receipt["deviations"] == list(cli.DEVIATIONS)
    assert "temperature_not_settable" in receipt["deviations"]
    assert receipt["arm"] == "claude_cli_subscription" and receipt["revision_attested"] is True
    assert not list(VALIDATOR.iter_errors(row)) and sleeps == []


def test_the_scratch_directory_is_empty_and_outside_a_repository(world) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, CLEAN))
    world(spawn)
    cwd = Path(spawn.calls[0]["cwd"])
    assert not (ROOT in cwd.parents or cwd == ROOT)
    assert not (cwd.parent / "CLAUDE.md").exists()


SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-FAKE-in-process-1",
    "ANTHROPIC_AUTH_TOKEN": "FAKE-in-process-2",
    "CLAUDE_CODE_OAUTH_TOKEN": "FAKE-in-process-3",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "AKC_BENCHMARK_PROVIDER_TOKEN": "FAKE-in-process-4",
    "ARENA_BUDGET_ENVELOPE_ID": "env-FAKE",
    "GEMINI_API_KEY": "FAKE-in-process-5",
    "MISTRAL_API_KEY": "FAKE-in-process-6",
    "HF_TOKEN": "FAKE-in-process-7",
    "HUGGING_FACE_HUB_TOKEN": "FAKE-in-process-8",
    "RUNPOD_API_KEY": "FAKE-in-process-9",
    "GITHUB_TOKEN": "FAKE-in-process-10",
    "AWS_SECRET_ACCESS_KEY": "FAKE-in-process-11",
    "HTTPS_PROXY": "http://user:FAKEpass@proxy.invalid:8080",
    "SOME_NEW_SECRET": "FAKE-in-process-12",
}


def test_only_the_allow_list_reaches_the_child_environment(
    world,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("path", "C:/somewhere")  # Windows spells names in any case
    spawn = Spawn((0, CLEAN))
    world(spawn)
    env = spawn.calls[0]["env"]
    assert not {k.upper() for k in env} & {k.upper() for k in SECRETS}
    assert not any("FAKE" in v for v in env.values())
    assert {k.upper() for k in env} <= {n.upper() for n in cli.CHILD_ENV_ALLOW} | set(cli.CHILD_ENV)
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


def test_child_env_never_inherits_a_name_it_was_not_given() -> None:
    env = cli.child_env({"PATH": "p", "NEW_VENDOR_TOKEN": "FAKE", "claude_config_dir": "c"})
    assert env["PATH"] == "p" and env["claude_config_dir"] == "c"
    assert "NEW_VENDOR_TOKEN" not in env


# ---- the init event decides validity -------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"tools": ["Bash"]},
        {"mcp_servers": [{"name": "x"}]},
        {"skills": ["s"]},
        {"slash_commands": ["/help"]},
        {"model": "claude-opus-5"},
        {"apiKeySource": "ANTHROPIC_API_KEY"},
        {"tools": None},
    ],
)
def test_a_dirty_or_wrong_session_is_invalid_and_stops_the_runner(world, bad) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, stream(init(**bad), result())))
    with pytest.raises(cli.InvalidCliSession):
        world(spawn)
    assert len(spawn.calls) == 1  # no retry, no recorded result


def test_a_missing_init_event_is_invalid(world) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(cli.InvalidCliSession, match="no init"):
        world(Spawn((0, stream(result()))))


def test_a_missing_init_key_is_invalid_not_assumed_empty(world) -> None:  # type: ignore[no-untyped-def]
    e = init()
    del e["slash_commands"]
    with pytest.raises(cli.InvalidCliSession, match="missing"):
        world(Spawn((0, stream(e, result()))))


def test_model_usage_naming_another_model_is_a_failure_row_not_a_result(world) -> None:  # type: ignore[no-untyped-def]
    other = result(modelUsage={MODEL: {}, "claude-haiku-5-5": {}})
    row, _ = world(Spawn((0, stream(init(), other))))
    assert row["failure"]["reason"] == "served_model_differs"


# ---- failures ------------------------------------------------------------------------------


def test_refusal_is_semantic_and_never_retried(world) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, stream(init(), result(stop_reason="refusal", result=""))))
    row, sleeps = world(spawn)
    assert row["failure"]["reason"] == "model_refusal" and len(spawn.calls) == 1 and sleeps == []
    assert row["receipt"]["usage"]["input_tokens"] == 1500  # an answer: tokens still recorded


@pytest.mark.parametrize(
    "event",
    [
        result(is_error=True, result="Claude AI usage limit reached|1760000000", subtype="error"),
        result(is_error=True, result="x", api_error_status=429),
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
    ],
)
def test_a_usage_or_rate_limit_stops_and_is_never_retried(world, event) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((1, stream(init(), event)))
    with pytest.raises(cli.UsageLimitReached):
        world(spawn)
    assert len(spawn.calls) == 1  # never waits through the reset, never loops


def test_an_allowed_rate_limit_event_is_not_a_stop(world) -> None:  # type: ignore[no-untyped-def]
    ok = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
    row, _ = world(Spawn((0, stream(init(), ok, result()))))
    assert "text" in row


def test_overload_is_operational_retried_then_exhausted(world) -> None:  # type: ignore[no-untyped-def]
    err = result(is_error=True, result="API Error: 529 overloaded", api_error_status=529)
    spawn = Spawn((1, stream(init(), err)))
    row, sleeps = world(spawn)
    assert row["failure"]["reason"] == cli.EXHAUSTED
    assert len(spawn.calls) == len(cli.RETRY_DELAYS) + 1 and sleeps == list(cli.RETRY_DELAYS)


def test_a_crash_with_no_output_and_a_timeout_are_operational(world) -> None:  # type: ignore[no-untyped-def]
    import subprocess

    row, _ = world(Spawn((1, b"")))
    assert row["failure"]["reason"] == cli.EXHAUSTED
    row, _ = world(Spawn(subprocess.TimeoutExpired("claude", 1)))
    assert row["failure"]["reason"] == cli.EXHAUSTED


def test_recovery_after_one_overload_is_recorded_with_its_attempt(world) -> None:  # type: ignore[no-untyped-def]
    err = result(is_error=True, result="overloaded", api_error_status=529)
    row, sleeps = world(Spawn((1, stream(init(), err)), (0, CLEAN)))
    assert row["metrics"]["receipt"]["attempts"] == 2 and len(sleeps) == 1


def test_another_error_is_a_recorded_provider_error_not_retried(world) -> None:  # type: ignore[no-untyped-def]
    err = result(is_error=True, result="invalid request", api_error_status=400)
    spawn = Spawn((1, stream(init(), err)))
    row, _ = world(spawn)
    assert row["failure"]["reason"] == "provider_error" and len(spawn.calls) == 1


def test_empty_answer_and_cutoff_are_semantic(world) -> None:  # type: ignore[no-untyped-def]
    row, _ = world(Spawn((0, stream(init(), result(result="  ")))))
    assert row["failure"]["reason"] == "empty_completion"
    row, _ = world(Spawn((0, stream(init(), result(stop_reason="max_tokens")))))
    assert row["failure"]["reason"] == "output_token_cutoff"


# ---- gates ---------------------------------------------------------------------------------


def test_without_allow_network_nothing_is_spawned(world) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, CLEAN))
    with pytest.raises(RunnerUnavailable, match="allow-network"):
        world(spawn, allow_network=False)
    assert spawn.calls == []


def test_the_egress_host_must_be_allow_listed(world, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("AKC_BENCHMARK_ENDPOINT_ALLOWLIST", "example.com")
    spawn = Spawn((0, CLEAN))
    monkeypatch.setattr(cli, "spawn", spawn)
    monkeypatch.setattr(cli, "find_executable", lambda: "claude")
    with pytest.raises(RunnerUnavailable, match="allowlisted"):
        cli.run(case(), model=MODEL, allow_network=True)
    assert spawn.calls == []


@pytest.mark.parametrize(
    "model", ["claude-sonnet-latest", "claude-opus-5", "claude-sonnet-5", "", None]
)
def test_alias_and_unpinned_models_are_refused_before_a_process_starts(world, model) -> None:  # type: ignore[no-untyped-def]
    spawn = Spawn((0, CLEAN))
    with pytest.raises(RunnerUnavailable):
        world(spawn, model=model)
    assert spawn.calls == []


@pytest.mark.parametrize("exe", ["claude.cmd", "C:/x/claude.BAT"])
def test_a_script_shim_is_refused(exe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AKC_BENCHMARK_ENDPOINT_ALLOWLIST", cli.ALLOW_HOST)
    spawn = Spawn((0, CLEAN))
    monkeypatch.setattr(cli, "spawn", spawn)
    with pytest.raises(RunnerUnavailable, match="shim"):
        cli.run(case(), model=MODEL, allow_network=True, executable=exe)
    assert spawn.calls == []


def test_a_missing_cli_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AKC_BENCHMARK_ENDPOINT_ALLOWLIST", cli.ALLOW_HOST)
    monkeypatch.setattr(cli, "find_executable", lambda: None)
    with pytest.raises(RunnerUnavailable, match="not on PATH"):
        cli.run(case(), model=MODEL, allow_network=True)


def test_a_result_that_echoes_a_set_credential_is_withheld(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    key = "sk-ant-FAKE-in-process-0000000000000000"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    row, _ = world(Spawn((0, stream(init(), result(result=f"the key is {key}")))))
    assert key not in json.dumps(row) and row["failure"]["reason"] == "credential_in_result"
