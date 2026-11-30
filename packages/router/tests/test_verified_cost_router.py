import pytest
from akc_router.calibration import CalibrationBin, expected_calibration_error
from akc_router.champion_matrix import ChampionCandidate, ChampionMatrix
from akc_router.expected_verified_cost import RouteCostCandidate, select_expected_verified_cost


def test_unapproved_candidate_never_becomes_champion() -> None:
    matrix = ChampionMatrix(
        (
            ChampionCandidate("shadow", "table", "r1", "ev1", True, False),
            ChampionCandidate("champion", "table", "r2", "ev2", True, True),
        )
    )
    assert matrix.select("table").candidate_id == "champion"  # type: ignore[union-attr]


def test_verified_cost_accounts_for_recovery_and_critical_risk() -> None:
    cheap_risky = RouteCostCandidate("cheap", 1, 1, 0.5, 10, 0.1, 100)
    stable = RouteCostCandidate("stable", 3, 1, 0.01, 10, 0.001, 100)
    selected = select_expected_verified_cost(
        (cheap_risky, stable), maximum_critical_failure_probability=0.01
    )
    assert selected is stable


@pytest.mark.parametrize("invalid_cost", [-1.0, float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize(
    "field_name",
    ["inference_cost", "verification_cost", "recovery_cost", "critical_failure_penalty"],
)
def test_route_cost_candidate_rejects_invalid_costs(
    field_name: str, invalid_cost: float
) -> None:
    values = {
        "route_id": "invalid",
        "inference_cost": 1.0,
        "verification_cost": 1.0,
        "recovery_probability": 0.1,
        "recovery_cost": 1.0,
        "critical_failure_probability": 0.01,
        "critical_failure_penalty": 1.0,
    }
    values[field_name] = invalid_cost

    with pytest.raises(ValueError, match=rf"^{field_name} must be finite and non-negative$"):
        RouteCostCandidate(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("invalid_probability", [-1.0, 1.01, float("nan"), float("inf")])
@pytest.mark.parametrize(
    "field_name", ["recovery_probability", "critical_failure_probability"]
)
def test_route_cost_candidate_rejects_invalid_probabilities(
    field_name: str, invalid_probability: float
) -> None:
    values = {
        "route_id": "invalid",
        "inference_cost": 1.0,
        "verification_cost": 1.0,
        "recovery_probability": 0.1,
        "recovery_cost": 1.0,
        "critical_failure_probability": 0.01,
        "critical_failure_penalty": 1.0,
    }
    values[field_name] = invalid_probability

    with pytest.raises(ValueError, match=rf"^{field_name} must be finite and between 0 and 1$"):
        RouteCostCandidate(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("invalid_bound", [-1.0, 1.01, float("nan"), float("inf")])
def test_verified_cost_selection_rejects_invalid_critical_failure_bound(
    invalid_bound: float,
) -> None:
    with pytest.raises(
        ValueError, match=r"^critical failure bound must be finite and between 0 and 1$"
    ):
        select_expected_verified_cost((), maximum_critical_failure_probability=invalid_bound)


def test_route_cost_candidate_rejects_non_finite_computed_cost() -> None:
    candidate = RouteCostCandidate("overflow", 1e308, 1e308, 0, 0, 0, 0)

    with pytest.raises(ValueError, match=r"^expected verified cost must be finite$"):
        _ = candidate.expected_verified_cost


def test_calibration_error_is_zero_for_perfect_binary_confidence() -> None:
    assert expected_calibration_error((CalibrationBin(1, True), CalibrationBin(0, False))) == 0
