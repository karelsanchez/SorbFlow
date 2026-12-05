"""Negativity guard consistent with the integrator's RMS error control (finding F1b)."""
import numpy as np
import pytest

from sorbflow.solvers import SolverOptions
from sorbflow.solvers.integration import IntegrationOutput, SimulationError
from sorbflow.solvers.results import (
    PhysicsViolation,
    StreamingPhysics,
    check_physics,
    negativity_threshold,
)


def test_threshold_is_ten_atol_for_small_systems_and_sqrt_n_atol_for_large_ones():
    assert negativity_threshold(1e-10, 2) == -10 * 1e-10
    assert negativity_threshold(1e-10, 100) == -10 * 1e-10
    assert negativity_threshold(1e-10, 2 * 12800 + 2) == pytest.approx(-np.sqrt(25602) * 1e-10)


def states(cells, undershoot):
    """Two accepted states of an empty LDF column, one with a single negative cell."""
    y = np.zeros((2 * cells + 2, 2), order="F")
    y[cells // 2, 1] = undershoot
    y[cells // 2 + 1, 1] = -undershoot  # zero inventory: only the sign guard is exercised
    return y


@pytest.mark.parametrize("cells,factor,passes", [
    (12800, 31, True),     # F1b strict-profile undershoot, within sqrt(n) = 160 atol
    (12800, 143, True),    # pre-fix default-profile undershoot
    (12800, 200, False),
    (3, 11, False),        # small systems keep 10*atol
    (3, 9, True),
])
def test_dense_and_streaming_guards_agree_and_report_unclipped_minimum(cells, factor, passes):
    options = SolverOptions(atol_concentration_kg_m3=1e-12)
    y = states(cells, -factor * options.atol_concentration_kg_m3)
    integrated = IntegrationOutput(y, y, 1, 1, 1, 1)
    zero = np.zeros(2)
    dense_args = (y[:cells], y[cells:2 * cells], zero, zero, zero, 0., options, integrated)
    stream = StreamingPhysics(cells=cells, area=1., dz=1., epsilon=1., rho_b=0.,
                              initial_mass=0., options=options, n_states=2 * cells + 2)
    for i in range(2):
        stream.push_state(y[:, i], "accepted", i, float(i))
    if passes:
        dense = check_physics(*dense_args)
        assert dense.min_concentration_kg_m3 == float(y.min())
        assert stream.finalize(1, 1, 1, 1).min_concentration_kg_m3 == float(y.min())
    else:
        with pytest.raises(SimulationError, match="Negative liquid"):
            check_physics(*dense_args)
        with pytest.raises(PhysicsViolation, match="Negative liquid"):
            stream.finalize(1, 1, 1, 1)
