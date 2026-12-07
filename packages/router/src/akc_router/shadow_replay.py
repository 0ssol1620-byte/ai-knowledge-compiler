"""Replay stored routing evidence through legacy and categorical gates and report the diff.

Input is JSON lines, one record per page decision:

    {"id": "...",
     "context": <RouterContext>, "page": <PageMetrics>,
     "unknownMetrics": ["handwriting_probability", ...],      # optional
     "signal": <QualitySignal> | null,                       # optional
     "currentRoute": "native" | null, "attemptNumber": 1, "maxAttempts": 2}

A record that cannot be replayed is counted and listed under `unreplayable`, never
skipped. Disagreement is information, not failure: the process exits non-zero only when
a record could not be replayed or the input is unreadable.

    python -m akc_router.shadow_replay records.jsonl [--out report.json]

No network, no model, no spend: pure functions over stored records.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from akc_cir import ContractModel
from pydantic import ValidationError

from .categorical_shadow import ShadowComparison, compare_page_decision
from .models import QualitySignal, Route, RouterContext
from .preflight import PageMetrics

REPORT_SCHEMA = "router-core-shadow-replay/1"
_SAMPLE_LIMIT = 20


class Unreplayable(ContractModel):
    record_id: str
    reason: str


class DisagreementSample(ContractModel):
    record_id: str
    decision_differences: tuple[str, ...]
    annotation_differences: tuple[str, ...]
    technical_class: str
    legacy_route: str
    shadow_route: str


class ReplayReport(ContractModel):
    schema_version: str = REPORT_SCHEMA
    authority: str = "zero"
    input_sha256: str | None = None
    records: int
    replayed: int
    unreplayable: tuple[Unreplayable, ...]
    decisions_agree: int
    decisions_disagree: int
    annotation_only: int
    decision_difference_counts: dict[str, int]
    annotation_difference_counts: dict[str, int]
    failure_class_counts: dict[str, int]
    technical_class_counts: dict[str, int]
    samples: tuple[DisagreementSample, ...]


def _replay_one(record: dict[str, Any]) -> ShadowComparison:
    context = RouterContext.model_validate(record["context"])
    page = PageMetrics.model_validate(record["page"])
    signal_raw = record.get("signal")
    current_raw = record.get("currentRoute", record.get("current_route"))
    comparison = compare_page_decision(
        context=context,
        page=page,
        unknown_metrics=frozenset(
            record.get("unknownMetrics", record.get("unknown_metrics")) or ()
        ),
        signal=QualitySignal.model_validate(signal_raw) if signal_raw is not None else None,
        current_route=Route(current_raw) if current_raw else None,
        attempt_number=int(record.get("attemptNumber", record.get("attempt_number", 1))),
        max_attempts=int(record.get("maxAttempts", record.get("max_attempts", 2))),
        enabled=True,  # a replay is an explicit request; the flag guards live callers only
    )
    assert comparison is not None
    return comparison


def replay_records(
    records: Iterable[dict[str, Any]], *, input_sha256: str | None = None
) -> ReplayReport:
    decision_counts: Counter[str] = Counter()
    annotation_counts: Counter[str] = Counter()
    failure_counts: Counter[str] = Counter()
    class_counts: Counter[str] = Counter()
    unreplayable: list[Unreplayable] = []
    samples: list[DisagreementSample] = []
    total = agree = disagree = annotation_only = 0
    for index, record in enumerate(records):
        total += 1
        record_id = str(record.get("id", f"#{index}")) if isinstance(record, dict) else f"#{index}"
        try:
            result = _replay_one(record)
        except (KeyError, TypeError, ValueError, ValidationError) as error:
            unreplayable.append(Unreplayable(record_id=record_id, reason=type(error).__name__))
            continue
        class_counts[result.technical_class.value] += 1
        if result.escalation is not None:
            failure_counts[result.escalation.failure_class.value] += 1
        decision_counts.update(result.decision_differences)
        annotation_counts.update(result.annotation_differences)
        if result.decisions_agree:
            agree += 1
            if result.annotation_differences:
                annotation_only += 1
        else:
            disagree += 1
        if (result.decision_differences or result.annotation_differences) and (
            len(samples) < _SAMPLE_LIMIT
        ):
            samples.append(
                DisagreementSample(
                    record_id=record_id,
                    decision_differences=result.decision_differences,
                    annotation_differences=result.annotation_differences,
                    technical_class=result.technical_class.value,
                    legacy_route=result.legacy_route.value,
                    shadow_route=result.shadow_route.value,
                )
            )
    return ReplayReport(
        input_sha256=input_sha256,
        records=total,
        replayed=total - len(unreplayable),
        unreplayable=tuple(unreplayable),
        decisions_agree=agree,
        decisions_disagree=disagree,
        annotation_only=annotation_only,
        decision_difference_counts=dict(sorted(decision_counts.items())),
        annotation_difference_counts=dict(sorted(annotation_counts.items())),
        failure_class_counts=dict(sorted(failure_counts.items())),
        technical_class_counts=dict(sorted(class_counts.items())),
        samples=tuple(samples),
    )


def replay_file(path: Path) -> ReplayReport:
    data = path.read_bytes()
    records: list[dict[str, Any]] = []
    for number, line in enumerate(data.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            parsed = {"id": f"line-{number}", "context": None}  # surfaces as unreplayable
        records.append(parsed if isinstance(parsed, dict) else {"id": f"line-{number}"})
    return replay_records(records, input_sha256=hashlib.sha256(data).hexdigest())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("records", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = replay_file(args.records)
    except (OSError, UnicodeDecodeError) as error:
        print(f"unreadable input: {type(error).__name__}", file=sys.stderr)
        return 2
    text = report.model_dump_json(indent=2, by_alias=False)
    if args.out is not None:
        args.out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 2 if report.unreplayable else 0


if __name__ == "__main__":
    raise SystemExit(main())
