"""Expected verified cost routing; raw inference cost is never the objective."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True, slots=True)
class RouteCostCandidate:
    route_id: str
    inference_cost: float
    verification_cost: float
    recovery_probability: float
    recovery_cost: float
    critical_failure_probability: float
    critical_failure_penalty: float

    def __post_init__(self) -> None:
        for field_name in (
            "inference_cost",
            "verification_cost",
            "recovery_cost",
            "critical_failure_penalty",
        ):
            value = getattr(self, field_name)
            if not isfinite(value) or value < 0:
                raise ValueError(f"{field_name} must be finite and non-negative")

        for field_name in ("recovery_probability", "critical_failure_probability"):
            value = getattr(self, field_name)
            if not isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"{field_name} must be finite and between 0 and 1")

    @property
    def expected_verified_cost(self) -> float:
        cost = (
            self.inference_cost
            + self.verification_cost
            + self.recovery_probability * self.recovery_cost
            + self.critical_failure_probability * self.critical_failure_penalty
        )
        if not isfinite(cost):
            raise ValueError("expected verified cost must be finite")
        return cost


def select_expected_verified_cost(
    candidates: tuple[RouteCostCandidate, ...], *, maximum_critical_failure_probability: float
) -> RouteCostCandidate | None:
    if (
        not isfinite(maximum_critical_failure_probability)
        or not 0 <= maximum_critical_failure_probability <= 1
    ):
        raise ValueError("critical failure bound must be finite and between 0 and 1")
    eligible = tuple(
        item
        for item in candidates
        if item.critical_failure_probability <= maximum_critical_failure_probability
    )
    return (
        min(eligible, key=lambda item: (item.expected_verified_cost, item.route_id))
        if eligible
        else None
    )


__all__ = ["RouteCostCandidate", "select_expected_verified_cost"]
