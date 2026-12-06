"""SC-1 dry run with a fake transport (WO-RTR-8). No network, no key, no spend, no pod.

    py -3.13 -m same_condition.dry_run --out DIR        # PYTHONPATH: repo root, packages/*/src

It does two things, both offline:

1. rebuilds the cost table from the price snapshot and writes it as ``cost_table.out.json``;
   the bytes are identical to WO-ARENA-1's (a test pins the sha256 of that file);
2. drives every registered adapter through the real ``runner.execute`` path (plan validation,
   envelope, env gate, prepaid ledger reserve/settle, factory built after the gates) against a
   fake wire that answers with the planning assumption's token counts, and reports per arm the
   actual per-page USD next to the table's.

The fake wire replaces ``post_bytes`` in the two runner modules only; the credentials it sets are
labelled fakes that exist only for the duration of the call.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

from benchmark.runners import base, claude_cli_headless, vlm

from . import adapters, cost_plan, runner
from .ledger import Ledger

IMAGE = b"\x89PNG dry-run page"
HEX, DIGEST = "a" * 40, "sha256:" + "b" * 64
ENVELOPE_ID = "ARENA-DRYRUN-NOSPEND"
FAKE_KEYS = {
    "MISTRAL_API_KEY": "DRYRUN-FAKE-MISTRAL-0000000000",
    "GEMINI_API_KEY": "DRYRUN-FAKE-GEMINI-00000000000",
    "ANTHROPIC_API_KEY": "DRYRUN-FAKE-ANTHROPIC-000000000",
    "AKC_BENCHMARK_PROVIDER_TOKEN": "DRYRUN-FAKE-POD-TOKEN-0000000",
}
# registry id -> (provider_kind, model_id, endpoint path, planned table row or None)
SPECS: dict[str, tuple[str, str, str]] = {
    "mistral_ocr_4": ("hosted_api", "mistral-ocr-4-1", "/v1/ocr"),
    "gemini_4_hydrogen": (
        "hosted_api",
        "gemini-4-hydrogen",
        "/v1beta/models/gemini-4-hydrogen:generateContent",
    ),
    "claude_sonnet_5_5": ("hosted_api", "claude-sonnet-5-5", "/v1/messages"),
    "claude_cli_subscription": ("subscription", "claude-sonnet-5-5", ""),
    "mineru": ("self_hosted", "opendatalab/PDF-Extract-Kit-1.0", "/page"),
    "mineru_vlm": ("self_hosted", "opendatalab/MinerU2.5-Pro-2605-1.2B", "/page"),
    "ovisocr3": ("self_hosted", "ATH-MaaS/OvisOCR3", "/v1/chat/completions"),
}
POD_LATENCY_MS = 4000


def cost_table_bytes() -> bytes:
    return (cost_plan.table_json() + "\n").encode("utf-8")


def _fake_wire(
    config: Any, body: bytes, headers: dict[str, str], **_: Any
) -> tuple[int, str, bytes]:
    provider = config.provider
    request = json.loads(body)
    tokens = cost_plan.load()[0]["planning_assumptions"]
    n_in, n_out = (
        tokens["token_arm_input_tokens_per_page_run"],
        tokens["token_arm_output_tokens_per_page_run"],
    )
    text = "| item | amount |\n|---|---|\n| total | 1,234 |"
    if provider == "mistral_ocr_4":
        doc: dict[str, Any] = {
            "model": "mistral-ocr-4-1",
            "pages": [{"index": 0, "markdown": text}],
            "usage_info": {"pages_processed": 1},
        }
    elif provider == "gemini_api":
        doc = {
            "modelVersion": "gemini-4-hydrogen",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": n_in, "candidatesTokenCount": n_out},
        }
    elif provider == "anthropic_messages":
        doc = {
            "type": "message",
            "model": "claude-sonnet-5-5",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": n_in, "output_tokens": n_out},
        }
    elif provider == "ovis_ocr3":
        doc = {
            "model": request["model"],
            "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            "usage": {},
        }
    else:  # the external protocol: mineru, mineru_vlm
        doc = {
            "schema_version": "1.0",
            "benchmark_case_id": request["benchmark_case_id"],
            "provider": provider,
            "model_revision": config.model_revision,
            "text": text,
            "metrics": {"latency_ms": POD_LATENCY_MS},
        }
    return 200, "application/json", json.dumps(doc).encode()


def cli_events(
    model: str = "claude-sonnet-5-5", *, text: str = "| item | amount |", **result: Any
) -> bytes:
    """A recorded-shape stream-json answer of the headless CLI (fields as the lead observed)."""
    tokens = cost_plan.load()[0]["planning_assumptions"]
    init = {
        "type": "system",
        "subtype": "init",
        "model": model,
        "tools": [],
        "mcp_servers": [],
        "skills": [],
        "slash_commands": [],
        "apiKeySource": "none",
        "plugins": [{"name": "built-in"}],
        "agents": ["general-purpose"],
    }
    final = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "stop_reason": "end_turn",
        "total_cost_usd": 0.0123,
        "usage": {
            "input_tokens": tokens["token_arm_input_tokens_per_page_run"],
            "output_tokens": tokens["token_arm_output_tokens_per_page_run"],
            "cache_creation_input_tokens": 700,
            "cache_read_input_tokens": 0,
        },
        "modelUsage": {model: {"inputTokens": 1, "outputTokens": 1}},
        **result,
    }
    return ("\n".join(json.dumps(e) for e in (init, {"type": "assistant"}, final)) + "\n").encode()


def _fake_spawn(argv: Any, stdin: bytes, env: dict[str, str], cwd: str, timeout: float):  # type: ignore[no-untyped-def]
    return 0, cli_events(), b""


@contextlib.contextmanager
def fake_world(wire: Any = None, spawn: Any = None) -> Iterator[None]:
    """Fake keys and a fake wire (the default answers like the providers); nothing else is
    touched, and everything is undone on exit."""
    wire = wire or _fake_wire
    with (
        mock.patch.dict(
            os.environ, {**FAKE_KEYS, "AKC_BENCHMARK_ENDPOINT_ALLOWLIST": "api.anthropic.com"}
        ),
        mock.patch.object(vlm, "post_bytes", wire),
        mock.patch.object(base, "post_bytes", wire),
        mock.patch.object(claude_cli_headless, "spawn", spawn or _fake_spawn),
        mock.patch.object(claude_cli_headless, "find_executable", lambda: "claude"),
    ):
        yield


def _plan(registry_id: str, root: Path, pages: list[str], per_page_upper: float) -> dict[str, Any]:
    kind, model, path = SPECS[registry_id]
    hosted = kind in ("hosted_api", "subscription")
    _snap, sha = cost_plan.load()
    axis = {"verdict": "not_applicable", "register_entry_id": "dry_run"}
    plan: dict[str, Any] = {
        "envelope_id": ENVELOPE_ID,
        "benchmark_id": "SC-1-DRYRUN",
        "phase": "P2",
        "candidate": {
            "registry_id": registry_id,
            "provider_kind": kind,
            "model_id": model,
            "revision": "dry-run" if hosted else HEX,
            "api_version": "v1" if hosted else None,
            "runtime": {"version": "dry-run", "image_digest": None if hosted else DIGEST},
            "licences": {k: axis for k in ("code", "weights", "dataset", "hosted")},
        },
        "conditions": {
            "input_mode": "page_image_png",
            "render": {"dpi": 144, "format": "png", "spec_sha256": DIGEST},
            "prompt": {"id": "generic", "sha256": DIGEST},
            "schema": {"id": "dry-run", "sha256": DIGEST},
            "normaliser": {"id": "normalise_v2+arms", "sha256": adapters.normaliser_pin()},
            "evaluator": {"id": "dry-run", "revision": "0", "sha256": DIGEST},
            "decoding": {"temperature": 0, "max_output_tokens": 8192, "seed": None},
            "price_snapshot": {
                "id": "ARENA-PRICE-SNAPSHOT-20261130",
                "sha256": sha,
                "captured_at": "2026-11-30T00:00:00Z",
                "basis": "unpriced_subscription" if kind == "subscription" else "priced",
            },
        },
        "corpus": {"manifest_sha256": DIGEST, "split": "dev", "holdout_state": "not_applicable"},
        "page_ids": pages,
        "per_page_usd_upper": per_page_upper,
        "endpoint": f"https://dry-run.invalid{path}",
        "corpus_root": str(root),
        "cases": {
            p: {
                "page_index": 0,
                "source": {
                    "path": f"{p}.png",
                    "sha256": hashlib.sha256(IMAGE).hexdigest(),
                    "content_type": "image/png",
                    "filename": f"{p}.png",
                },
            }
            for p in pages
        },
        "allow_network": True,
        "pod_price_key": "runpod-pod-a40-secure",
        "outputs_dir": str(root / "outputs"),
    }
    if registry_id == "gemini_4_hydrogen":
        plan.update(thinking_config={"thinkingBudget": 0}, media_resolution="MEDIA_RESOLUTION_HIGH")
    return plan


def run_dry(out: Path, *, pages: int = 3) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    table = cost_table_bytes()
    (out / "cost_table.out.json").write_bytes(table)
    planned = {r["arm"]: r["usd"] for r in cost_plan.table(cost_plan.load()[0])["arms"]}
    page_ids = [f"dry-{i:03d}" for i in range(pages)]
    summary: dict[str, Any] = {
        "mode": "DRY_RUN",
        "cost_table_sha256": "sha256:" + hashlib.sha256(table).hexdigest(),
        "arms": {},
    }
    with tempfile.TemporaryDirectory() as tmp, fake_world():
        root = Path(tmp)
        for p in page_ids:
            (root / f"{p}.png").write_bytes(IMAGE)
        for rid in SPECS:
            plan = _plan(rid, root, page_ids, 0.0 if rid == "claude_cli_subscription" else 0.05)
            env = {
                "envelope_id": ENVELOPE_ID,
                "cap_usd": 10.0,
                "expires_at": "2099-01-01T00:00:00Z",
                "phases": ["P2"],
                "benchmark_id": "SC-1-DRYRUN",
            }
            env_path = root / f"{rid}.env.json"
            env_path.write_text(json.dumps(env), encoding="utf-8")
            ledger_path = root / f"{rid}.ledger.jsonl"
            result = runner.execute(
                plan, env_path, ledger_path, environ={runner.ENV_NAME: ENVELOPE_ID}
            )
            ledger = Ledger(ledger_path, ENVELOPE_ID, 10.0)
            summary["arms"][rid] = {
                "pages": result["pages"],
                "usd": result["usd"],
                "usd_per_page": round(result["usd"] / result["pages"], 9),
                "failures": {k: result[k] for k in ("operational", "semantic")},
                "ledger_committed_usd": ledger.committed(),
            }
    summary["planned_usd_per_page_run"] = planned
    (out / "dry_run_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    summary = run_dry(args.out)
    print(json.dumps({k: summary[k] for k in ("mode", "cost_table_sha256")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
