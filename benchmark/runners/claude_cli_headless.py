"""Claude through the headless Claude Code CLI on the user's own subscription (WO-RTR-8 addendum).

ARM NAME ``claude_cli_subscription``. It is NOT the API arm (``anthropic_messages``, arm
``claude_api``): different transport, different system prompt, no temperature control, a cost
that is never billed. The two are never merged and never compared as one condition
(``receipt.validate_benchmark`` refuses a benchmark that holds a subscription arm beside any
other kind).

What it runs (the shape the lead verified with two real calls on the subscription login,
``apiKeySource`` none; flags checked against ``claude --help`` 2.1.337):

    claude -p --input-format stream-json --output-format stream-json --verbose
           --model <pinned id> --tools "" --strict-mcp-config --mcp-config <{"mcpServers":{}}>
           --disable-slash-commands --setting-sources "" --system-prompt <fixed>
           --no-session-persistence --max-turns 1

run from an EMPTY scratch directory (never inside a repository, so no CLAUDE.md up the tree)
with ``CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`` and ``CLAUDE_CODE_DISABLE_CLAUDE_MDS=1``. ``--tools ""``
is "none" per the help; the page travels as a base64 ``image`` block in one stream-json user
line on stdin (an image without a tool). ``--bare`` is NOT usable: it ignores OAuth/keychain and
needs ``ANTHROPIC_API_KEY``.

The ``system``/``init`` event is checked on EVERY call: ``tools``, ``mcp_servers``, ``skills``
and ``slash_commands`` must be present and empty and ``model`` must equal the pinned id
(built-in plugin and agent names may appear and are not tools). Anything else makes the call
INVALID: ``InvalidCliSession`` is raised and the runner STOPS, it is never recorded as a result.

DEVIATIONS from the API arm, recorded in every receipt (``config.deviations``):
  temperature_not_settable   the CLI has no temperature flag; sampling is the CLI's default
  claude_code_harness        a Claude Code request, not a bare Messages call: the harness
                             adds its own request framing (token counts are higher than the
                             API arm's for the same page; cache tokens appear)
  system_prompt_fixed        ``--system-prompt`` replaces the default prompt with one fixed line
  fixed_cli_overhead         every call carries ``CLI_HARNESS_OVERHEAD_TOKENS`` (about 670
                             input tokens in the empty-prompt probe) that an API call does not;
                             recorded as ``cli_harness_overhead_tokens`` so a cost table can
                             subtract or at least consider it
  no_seed_control            nothing pins sampling; repeats are not bit-identical by design
Known and not a defect: built-in plugin and agent names appear in ``init`` with no tool.
UNVERIFIED (no network in this lane): ``stop_reason`` on the result event (refusal and cutoff
are read from it when present). The runner refuses (never guesses) when ``modelUsage`` names any
model other than the pinned one.

Failures. SEMANTIC: ``model_refusal`` (stop_reason refusal), cutoff, empty answer; never
retried. OPERATIONAL: a non-zero exit, a timeout, an API 5xx/overload result: bounded retries
(``anthropic_messages.RETRY_DELAYS``), then ``provider_unavailable_exhausted``. USAGE LIMIT or
rate limit (429, a ``rate_limit_event`` that is rejected, or the CLI's limit message): the
runner raises ``UsageLimitReached`` and STOPS. It never retries and never waits through the
reset (founder rule 2026-10-28); a stopped run is resumed by the founder, by hand.

Cost: nothing is billed. ``receipt.usage`` and ``receipt.model_usage`` carry the CLI's token
counts and ``receipt.cli_reported_total_cost_usd`` the CLI's own figure; the adapter prices
the tokens at list price as ``subscription_cli_equivalent`` (input and output only; cache
tokens unpriced) and the ledger reservation for this arm is 0 USD. This is the user's own
benchmark on the user's own subscription: no token is read, copied or passed on; the CLI holds
its own login.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .anthropic_messages import GA_MODEL_IDS, RETRY_DELAYS
from .base import RunnerConfig, RunnerUnavailable, environment_only, host_allowlist, seal
from .vlm import GENERIC_PROMPT, _flat_usage, config_sha256, failure, page_image, render_settings

PROVIDER = "claude_cli_headless"
ARM = "claude_cli_subscription"
PRICE_BASIS = "subscription_cli_equivalent"
PROMPT = GENERIC_PROMPT
SYSTEM_PROMPT = "You are a document transcription engine. Follow the user's instruction exactly."
TIMEOUT_SECONDS = 300.0
ALLOW_HOST = "api.anthropic.com"  # the egress the CLI uses; it must be on the allow-list
EXHAUSTED = "provider_unavailable_exhausted"
DEVIATIONS = (
    "temperature_not_settable",
    "no_seed_control",
    "claude_code_harness",
    "fixed_cli_overhead",
    "system_prompt_fixed",
)
CLI_HARNESS_OVERHEAD_TOKENS = 670  # input tokens of the empty-prompt probe (lead, 2026-12-06)
CHILD_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
# ALLOW-LIST of what the child process may inherit: enough to start and to read its own login
# (profile and config directories), nothing else. No AKC_*, no *_KEY/*_TOKEN/*_SECRET, no HF_*,
# no RUNPOD_*, no proxy variables (they can carry credentials). The login is the CLI's own.
# CLAUDE_CONFIG_DIR is passed only when the founder set it; a token-based login
# (CLAUDE_CODE_OAUTH_TOKEN) is NOT passed: a founder who needs it decides that on the canary.
CHILD_ENV_ALLOW = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "CLAUDE_CONFIG_DIR",
)
_LIMIT_TEXT = re.compile(
    r"usage limit|rate limit|limit reached|limit will reset|out of extra usage|too many requests",
    re.IGNORECASE,
)
_OVERLOAD_TEXT = re.compile(r"overloaded|internal server error|service unavailable", re.IGNORECASE)


class UsageLimitReached(RunnerUnavailable):
    """The subscription's usage limit or a rate limit was hit. Stop; the founder resumes."""


class InvalidCliSession(RunnerUnavailable):
    """The init event shows a tool, an MCP server, a skill, a slash command, another model or an
    API-key source: the call is not the arm that was asked for. Stop; nothing is recorded."""


Spawn = Callable[[Sequence[str], bytes, dict[str, str], str, float], tuple[int, bytes, bytes]]


def find_executable() -> str | None:
    return shutil.which("claude")


def spawn(
    argv: Sequence[str], stdin: bytes, env: dict[str, str], cwd: str, timeout: float
) -> tuple[int, bytes, bytes]:
    """The one place a process starts: no shell, a scrubbed environment, an empty working dir."""
    done = subprocess.run(
        list(argv), input=stdin, env=env, cwd=cwd, capture_output=True, timeout=timeout, check=False
    )
    return done.returncode, done.stdout, done.stderr


def config(*, revision: str | None = None, model: str | None = None) -> dict[str, Any]:
    if revision:
        raise RunnerUnavailable("a hosted model is pinned by model id; revision must be empty")
    if not isinstance(model, str) or model not in GA_MODEL_IDS:
        raise RunnerUnavailable("claude cli model id is an alias or not a pinned id")
    return {
        "provider": PROVIDER,
        "arm": ARM,
        "model": model,
        "transport": "claude_code_cli_headless",
        "prompt": PROMPT,
        "system_prompt": SYSTEM_PROMPT,
        "tools": "none",
        "cli_harness_overhead_tokens": CLI_HARNESS_OVERHEAD_TOKENS,
        "input_mode": "page_image_stream_json_base64",
        "price_basis": PRICE_BASIS,
        "deviations": list(DEVIATIONS),
        "model_pin": "result_modelUsage_id",
        **render_settings(),
    }


def argv_for(executable: str, model: str, mcp_config: str) -> list[str]:
    return [
        executable,
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        mcp_config,
        "--disable-slash-commands",
        "--setting-sources",
        "",
        "--system-prompt",
        SYSTEM_PROMPT,
        "--no-session-persistence",
        "--max-turns",
        "1",
    ]


def stdin_for(mime: str, image: bytes) -> bytes:
    message = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime,
                        "data": base64.b64encode(image).decode("ascii"),
                    },
                },
                {"type": "text", "text": PROMPT},
            ],
        },
    }
    return (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")


def child_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """Allow-listed environment for the ``claude`` child, plus the two harness switches."""
    return {**environment_only(CHILD_ENV_ALLOW, source), **CHILD_ENV}


def _events(raw: bytes) -> list[dict[str, Any]]:
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


def _is_limit(event: dict[str, Any]) -> bool:
    if event.get("type") == "rate_limit_event":
        info = event.get("rate_limit_info")
        return isinstance(info, dict) and info.get("status") == "rejected"
    if event.get("type") == "result" and event.get("is_error") is True:
        text = event.get("result")
        return event.get("api_error_status") == 429 or (
            isinstance(text, str) and _LIMIT_TEXT.search(text) is not None
        )
    return False


def _transient(event: dict[str, Any]) -> bool:
    status = event.get("api_error_status")
    if isinstance(status, int) and 500 <= status <= 599:
        return True
    text = event.get("result")
    return isinstance(text, str) and _OVERLOAD_TEXT.search(text) is not None


def check_init(init: dict[str, Any] | None, model: str) -> dict[str, Any]:
    """The init event, or InvalidCliSession. Returns the fields the receipt records."""
    if init is None:
        raise InvalidCliSession("no init event: the session cannot be verified")
    keys = ("tools", "mcp_servers", "skills", "slash_commands")
    if not all(isinstance(init.get(k), list) for k in keys):
        raise InvalidCliSession(
            "an init list (tools, mcp_servers, skills, slash_commands) is missing"
        )
    if any(init[k] for k in keys):
        raise InvalidCliSession(
            "an init list (tools, mcp_servers, skills, slash_commands) is not empty"
        )
    if init.get("model") != model:
        raise InvalidCliSession("init.model is not the pinned model id")
    source = init.get("apiKeySource")
    if isinstance(source, str) and source not in ("none", "None", ""):
        raise InvalidCliSession("the session uses an API key, not the subscription")
    return {
        "model": init["model"],
        "tools": [],
        "mcp_servers": [],
        "skills": [],
        "slash_commands": [],
        "api_key_source": source if isinstance(source, str) else None,
        "plugins": [
            str(p.get("name", p)) if isinstance(p, dict) else str(p)
            for p in init.get("plugins", [])
            if p
        ][:20]
        if isinstance(init.get("plugins"), list)
        else [],
        "agents": [str(a) for a in init.get("agents", [])][:20]
        if isinstance(init.get("agents"), list)
        else [],
    }


def interpret(
    config_: RunnerConfig,
    payload: dict[str, Any],
    pinned: dict[str, Any],
    receipt: dict[str, Any],
    events: list[dict[str, Any]],
    latency_ms: float,
) -> tuple[str, dict[str, Any] | None]:
    """("ok"|"retry", row). Raises UsageLimitReached or RunnerUnavailable (a refused setup)."""
    if any(_is_limit(e) for e in events):
        raise UsageLimitReached("usage or rate limit reached: stop; the founder resumes by hand")
    init = next(
        (e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None
    )
    receipt["init"] = check_init(init, pinned["model"])
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None:
        return "retry", None
    if result.get("is_error") is True:
        if _transient(result):
            return "retry", None
        return "ok", failure(config_, payload, "provider_error", receipt)
    model_usage = result.get("modelUsage")
    if not isinstance(model_usage, dict) or not model_usage:
        return "ok", failure(config_, payload, "malformed_response", receipt)
    receipt["model_usage"] = {
        str(m): _flat_usage(u) for m, u in model_usage.items() if isinstance(u, dict)
    }
    receipt["usage"] = _flat_usage(result.get("usage"))
    # list-price equivalent computed by the CLI, NOT billed: a subscription pays nothing per call
    cost = result.get("total_cost_usd")
    receipt["cli_reported_cost_usd"] = (
        cost if isinstance(cost, int | float) and not isinstance(cost, bool) else None
    )
    receipt["stop_reason"] = result.get("stop_reason")
    if set(model_usage) != {pinned["model"]}:
        return "ok", failure(config_, payload, "served_model_differs", receipt)
    receipt["served_model_id"] = pinned["model"]
    if result.get("stop_reason") == "refusal":
        return "ok", failure(config_, payload, "model_refusal", receipt)
    if result.get("stop_reason") == "max_tokens":
        return "ok", failure(config_, payload, "output_token_cutoff", receipt)
    text = result.get("result")
    if not isinstance(text, str) or not text.strip():
        return "ok", failure(config_, payload, "empty_completion", receipt)
    receipt["revision_attested"] = True
    return "ok", {
        "schema_version": "1.0",
        "benchmark_case_id": payload["benchmark_case_id"],
        "provider": config_.provider,
        "model_revision": config_.model_revision,
        "text": text,
        "reading_order": [],
        "blocks": [],
        "generated_claims": [],
        "metrics": {"latency_ms": latency_ms, "receipt": receipt},
        "warnings": [],
    }


def run(
    case: dict[str, Any],
    *,
    allow_network: bool = False,
    model: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    executable: str | None = None,
    scratch_root: str | None = None,
    **_unused: Any,
) -> dict[str, Any]:
    pinned = config(model=model)
    run_config = RunnerConfig(PROVIDER, pinned["model"], None, allow_network)
    label = pinned["model"]

    def body() -> dict[str, Any]:
        if not allow_network:
            raise RunnerUnavailable("network runner requires explicit --allow-network")
        if ALLOW_HOST not in host_allowlist():
            raise RunnerUnavailable("benchmark endpoint host is not allowlisted")
        exe = executable or find_executable()
        if not exe:
            raise RunnerUnavailable("the claude cli is not on PATH")
        if exe.lower().endswith((".cmd", ".bat", ".ps1")):
            raise RunnerUnavailable("a script shim cannot carry the empty --tools argument")
        env = child_env()
        mime, image, render = page_image(case)
        stdin = stdin_for(mime, image)
        argv = argv_for(exe, pinned["model"], "<scratch>/empty-mcp.json")
        base_receipt = {
            **pinned,
            "config_sha256": config_sha256(pinned),
            "model_revision": label,
            "image_mime": mime,
            "image_sha256": hashlib.sha256(image).hexdigest(),
            "render": render,
            "request_sha256": hashlib.sha256(stdin).hexdigest(),
            "argv_sha256": hashlib.sha256("\0".join(argv[1:]).encode()).hexdigest(),
        }
        last = "none"
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS), start=1):
            if delay:
                sleep(delay)
            started = time.perf_counter()
            # an empty scratch dir outside any repository: no CLAUDE.md up the tree
            with tempfile.TemporaryDirectory(dir=scratch_root) as cwd:
                mcp = Path(cwd) / "empty-mcp.json"
                mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
                real_argv = [str(mcp) if a == "<scratch>/empty-mcp.json" else a for a in argv]
                try:
                    code, out, _err = spawn(real_argv, stdin, env, cwd, TIMEOUT_SECONDS)
                except (subprocess.TimeoutExpired, OSError):
                    last = "provider_unavailable"
                    continue
            events = _events(out)
            if code != 0 and not events:
                last = "provider_unavailable"
                continue
            receipt = {**base_receipt, "attempts": attempt, "exit_code": code}
            verdict, row = interpret(
                run_config,
                case,
                pinned,
                receipt,
                events,
                (time.perf_counter() - started) * 1000.0,
            )
            if verdict == "retry":
                last = "provider_unavailable"
                continue
            assert row is not None
            return row
        return failure(
            run_config,
            case,
            EXHAUSTED,
            {**base_receipt, "attempts": len(RETRY_DELAYS) + 1, "last_operational": last},
        )

    return seal(run_config, case, body)
