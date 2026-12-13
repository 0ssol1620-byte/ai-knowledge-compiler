"""S1 shadow preflight for the W36-08 jev-omni page gate.

Entering shadow mode (S1) is an operator act with two halves: environment
settings on the service and a ``w36_page_gate_shadow`` feature-flag row in
the database. This module checks the environment half only, so an operator
can prove the settings are coherent *before* flipping the flag row and
discovering a missing pin or ledger path from shadow-log silence.

The checker is read-only and side-effect free: it creates nothing, opens no
network connection, and never prints a secret value or a tenant id (presence
and counts only). The database half cannot be seen from the environment, so
it is reported as a manual checklist and deliberately excluded from the
``ready`` verdict: exit code 0 means "environment ready", never "shadow is
on". See ``docs/audit/ARENA_W36_08_S1_SHADOW_OPS_RUNBOOK_20261213.md`` for
the full entry sequence and ``akc_api.page_gate_runtime`` for what the
settings mean at runtime. Every default here mirrors
``akc_api.settings`` so an absent variable is judged exactly as the service
would see it.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlparse

from akc_router.page_gate import GATE_PROMPT_SHA256, GATE_RENDER_SPEC

#: Settings defaults (akc_api.settings), restated so the checker can judge an
#: absent variable the way the service would. The prompt hash, allowlist, key,
#: and ledger/log paths have no enabling default: absent means closed.
DEFAULT_BASE_URL = "https://apis.opengateway.ai"
DEFAULT_CAP_USD_MICRO = 250_000
MAX_CAP_USD_MICRO = 10_000_000

_MANUAL_CHECKS: tuple[str, ...] = (
    "feature_flags row key='w36_page_gate_shadow' exists, enabled=true, "
    "rollout_percent>0, scoped to each allowlisted tenant (tenant_id set, "
    "not global); this checker cannot see the database",
    "no enabled w36_page_gate_canary row: canary is S2 and stays absent in S1",
    "cap ledger and shadow log live on a durable volume written by exactly "
    "one service process (single-writer journal; see runbook)",
    "AKC_OPENGATEWAY_API_KEY was injected from the secret store, not "
    "committed or pasted into a shell history",
)


class CheckStatus(StrEnum):
    """Outcome of one preflight check.

    ``FAIL`` is a blocker. ``WARN`` and ``INFO`` never block: they name
    operator choices that are legal but worth a second look (a cap above the
    S1 default, an unknown provider region, a recorded model revision).
    """

    PASS = "pass"  # noqa: S105 - check status label, not a credential
    FAIL = "fail"
    WARN = "warn"
    INFO = "info"


@dataclass(frozen=True)
class ShadowCheck:
    """One named preflight result. ``detail`` never carries a secret value."""

    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class ShadowReadinessReport:
    """Environment readiness plus the manual checks the env cannot prove."""

    checks: tuple[ShadowCheck, ...]
    manual_checks: tuple[str, ...] = _MANUAL_CHECKS

    @property
    def blockers(self) -> tuple[ShadowCheck, ...]:
        return tuple(check for check in self.checks if check.status is CheckStatus.FAIL)

    @property
    def ready(self) -> bool:
        """True when no environment check blocks. Says nothing about the DB."""
        return not self.blockers

    def render(self) -> str:
        lines = ["W36-08 jev page gate: S1 shadow environment preflight"]
        for check in self.checks:
            lines.append(f"[{check.status.value.upper():4}] {check.name}: {check.detail}")
        lines.append("")
        lines.append("Manual checks (not verified here, not part of the verdict):")
        lines.extend(f"  - {item}" for item in self.manual_checks)
        lines.append("")
        if self.ready:
            lines.append(
                "ENVIRONMENT READY: settings are coherent. Shadow stays off "
                "until the manual flag-row step is done (see runbook)."
            )
        else:
            names = ", ".join(check.name for check in self.blockers)
            lines.append(f"NOT READY: {len(self.blockers)} blocker(s): {names}")
        return "\n".join(lines)


def _value(env: Mapping[str, str], name: str) -> str:
    return env.get(name, "").strip()


def _check_api_key(env: Mapping[str, str]) -> ShadowCheck:
    if _value(env, "AKC_OPENGATEWAY_API_KEY"):
        return ShadowCheck(
            "opengateway_api_key",
            CheckStatus.PASS,
            "present (value not shown); the key alone enables nothing",
        )
    return ShadowCheck(
        "opengateway_api_key",
        CheckStatus.FAIL,
        "absent: no gate client is constructed (W36_GATE_CLIENT_UNCONFIGURED); "
        "inject AKC_OPENGATEWAY_API_KEY from the secret store",
    )


def _check_base_url(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_OPENGATEWAY_BASE_URL") or DEFAULT_BASE_URL
    parsed = urlparse(raw)
    if parsed.scheme == "https" and parsed.netloc:
        return ShadowCheck("opengateway_base_url", CheckStatus.PASS, f"https endpoint {raw}")
    return ShadowCheck(
        "opengateway_base_url",
        CheckStatus.FAIL,
        "must be an https URL or no gate client is built; "
        f"leave unset for the default {DEFAULT_BASE_URL}",
    )


def _check_prompt_sha256(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_W36_GATE_PROMPT_SHA256")
    if not raw:
        return ShadowCheck(
            "gate_prompt_sha256",
            CheckStatus.FAIL,
            "not set: an unpinned gate decides nothing; set "
            f"AKC_W36_GATE_PROMPT_SHA256={GATE_PROMPT_SHA256} (RTR-13 pin)",
        )
    if raw != GATE_PROMPT_SHA256:
        return ShadowCheck(
            "gate_prompt_sha256",
            CheckStatus.FAIL,
            "does not match the calibrated pin in akc_router.page_gate "
            f"({GATE_PROMPT_SHA256}); a different prompt was never calibrated",
        )
    return ShadowCheck(
        "gate_prompt_sha256",
        CheckStatus.PASS,
        "matches the RTR-13 calibrated pin in akc_router.page_gate",
    )


def _check_render_spec(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_W36_GATE_RENDER_SPEC") or GATE_RENDER_SPEC
    if raw == GATE_RENDER_SPEC:
        return ShadowCheck("gate_render_spec", CheckStatus.PASS, f"{raw} (calibrated render)")
    return ShadowCheck(
        "gate_render_spec",
        CheckStatus.FAIL,
        f"must be exactly {GATE_RENDER_SPEC}; the calibration measured that render only",
    )


def _check_public_record_tenants(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_W36_PUBLIC_RECORD_TENANT_IDS")
    items = [item.strip() for item in raw.split(",") if item.strip()]
    if not items:
        return ShadowCheck(
            "public_record_tenant_ids",
            CheckStatus.FAIL,
            "empty: no tenant is a public-record corpus, so admission refuses "
            "every page; list the public-record tenant UUID(s), comma-separated",
        )
    invalid = 0
    for item in items:
        try:
            uuid.UUID(item)
        except ValueError:
            invalid += 1
    if invalid:
        return ShadowCheck(
            "public_record_tenant_ids",
            CheckStatus.FAIL,
            f"{invalid} of {len(items)} entries are not valid UUIDs (values not "
            "shown); the runtime drops malformed ids, silently narrowing the "
            "allowlist, so fix the list instead",
        )
    return ShadowCheck(
        "public_record_tenant_ids",
        CheckStatus.PASS,
        f"{len(items)} tenant id(s) configured (values not shown); only these "
        "tenants can be admitted, customer documents stay refused",
    )


def _check_path(env: Mapping[str, str], name: str, env_name: str, purpose: str) -> ShadowCheck:
    raw = _value(env, env_name)
    if not raw:
        return ShadowCheck(
            name,
            CheckStatus.FAIL,
            f"{env_name} not set: a gate call is refused without {purpose}",
        )
    parent = Path(raw).expanduser().parent
    if not parent.is_dir():
        return ShadowCheck(
            name,
            CheckStatus.FAIL,
            f"parent directory of {raw} does not exist; create it on a durable "
            "volume first (this checker creates nothing)",
        )
    return ShadowCheck(name, CheckStatus.PASS, f"{raw} (parent exists)")


def _check_paths_distinct(env: Mapping[str, str]) -> ShadowCheck | None:
    ledger = _value(env, "AKC_W36_GATE_CAP_LEDGER_PATH")
    shadow = _value(env, "AKC_W36_GATE_SHADOW_LOG_PATH")
    if not ledger or not shadow:
        return None  # the unset path already failed its own check
    ledger_key = os.path.normcase(str(Path(ledger).expanduser().absolute()))
    shadow_key = os.path.normcase(str(Path(shadow).expanduser().absolute()))
    if ledger_key == shadow_key:
        return ShadowCheck(
            "ledger_shadow_paths_distinct",
            CheckStatus.FAIL,
            "cap ledger and shadow log point at the same file; they are two "
            "hash-chained journals and must be separate paths",
        )
    return ShadowCheck(
        "ledger_shadow_paths_distinct",
        CheckStatus.PASS,
        "cap ledger and shadow log are separate files",
    )


def _check_cap(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_W36_GATE_CAP_USD_MICRO")
    if not raw:
        return ShadowCheck(
            "gate_cap_usd_micro",
            CheckStatus.PASS,
            f"unset: settings default {DEFAULT_CAP_USD_MICRO} micro-USD "
            f"(${DEFAULT_CAP_USD_MICRO / 1_000_000:.2f}) applies",
        )
    try:
        cap = int(raw, 10)
    except ValueError:
        return ShadowCheck(
            "gate_cap_usd_micro",
            CheckStatus.FAIL,
            "not an integer number of micro-USD (250000 means $0.25)",
        )
    if not 1 <= cap <= MAX_CAP_USD_MICRO:
        return ShadowCheck(
            "gate_cap_usd_micro",
            CheckStatus.FAIL,
            f"{cap} is outside the settings range 1..{MAX_CAP_USD_MICRO} micro-USD",
        )
    if cap > DEFAULT_CAP_USD_MICRO:
        return ShadowCheck(
            "gate_cap_usd_micro",
            CheckStatus.WARN,
            f"{cap} micro-USD (${cap / 1_000_000:.2f}) exceeds the S1 default "
            f"{DEFAULT_CAP_USD_MICRO} ($0.25); legal, but S1 observation does "
            "not need a larger envelope",
        )
    return ShadowCheck(
        "gate_cap_usd_micro",
        CheckStatus.PASS,
        f"{cap} micro-USD (${cap / 1_000_000:.2f}) hard cap, reserved before each call",
    )


def _check_region_known(env: Mapping[str, str]) -> ShadowCheck:
    raw = _value(env, "AKC_W36_GATE_REGION_KNOWN").lower()
    if raw in {"true", "1", "yes", "on"}:
        return ShadowCheck(
            "gate_region_known",
            CheckStatus.INFO,
            "true: operator asserts the provider region is known, so "
            "regionally restricted pages are not refused on region grounds",
        )
    return ShadowCheck(
        "gate_region_known",
        CheckStatus.INFO,
        "false (default): acceptable for S1 public-record observation; a page "
        "under regional restriction is refused ADMISSION_REGION_UNKNOWN and "
        "stays on the champion. Set true only with provider region evidence",
    )


def _check_model_revision(env: Mapping[str, str]) -> ShadowCheck:
    if _value(env, "AKC_W36_GATE_MODEL_REVISION"):
        return ShadowCheck(
            "gate_model_revision",
            CheckStatus.WARN,
            "set: the provider API exposes no revision and it is not part of "
            "the pin; keep it empty unless a response actually carried one, "
            "never fabricate a revision string",
        )
    return ShadowCheck(
        "gate_model_revision",
        CheckStatus.INFO,
        "empty (expected): the provider API exposes no model revision, so "
        "none is recorded and none may be invented",
    )


def evaluate_shadow_readiness(env: Mapping[str, str]) -> ShadowReadinessReport:
    """Judge S1 shadow environment readiness. Read-only; creates nothing.

    ``env`` is the process environment (or a test double) keyed by the
    ``AKC_``-prefixed names from ``akc_api.settings``. Secret values and
    tenant ids are never copied into the report.
    """
    checks: list[ShadowCheck] = [
        _check_api_key(env),
        _check_base_url(env),
        _check_prompt_sha256(env),
        _check_render_spec(env),
        _check_public_record_tenants(env),
        _check_path(
            env,
            "gate_cap_ledger_path",
            "AKC_W36_GATE_CAP_LEDGER_PATH",
            "a cap ledger to reserve spend against",
        ),
        _check_path(
            env,
            "gate_shadow_log_path",
            "AKC_W36_GATE_SHADOW_LOG_PATH",
            "a shadow log to record the observation in",
        ),
    ]
    distinct = _check_paths_distinct(env)
    if distinct is not None:
        checks.append(distinct)
    checks.extend(
        [
            _check_cap(env),
            _check_region_known(env),
            _check_model_revision(env),
        ]
    )
    return ShadowReadinessReport(checks=tuple(checks))


def main() -> int:
    """Print the preflight checklist; 0 = environment ready, 2 = blockers."""
    report = evaluate_shadow_readiness(os.environ)
    print(report.render())
    return 0 if report.ready else 2


if __name__ == "__main__":
    sys.exit(main())
