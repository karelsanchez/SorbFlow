"""Freundlich exponent < 1 in LDF columns and batch reactors: slope singular at c = 0.

Regression cases are reduced FAST 2.1 benchmark columns (F00559, n = 0.099;
F00365, n = 0.668) that failed in SorbFlow 0.3.1/0.4.0 with SimulationError
(integrator step below machine spacing / negative liquid concentration) or did
not finish within 300 s.
"""
from dataclasses import replace

import numpy as np
import pytest
from numpy.testing import assert_allclose, assert_array_equal

from sorbflow import LDF, Bed, Freundlich, Langmuir, Linear, Operation, SimulationConfig, Species
from sorbflow.equilibrium import isotherm_from_parameters
from sorbflow.equilibrium.isotherms import (
    regularized_trial_loading,
    regularized_trial_slope,
    singular_at_zero,
    trial_loading,
)
from sorbflow.reactors._ldf_jacobian import LDFColumnJacobian
from sorbflow.reactors.column import AxialTransport
from sorbflow.simulate import column
from sorbflow.solvers import SolverOptions

THRESHOLD = 1e-10


def fast_column(exponent, q_ref, rate, duration_s, length_m=0.05, flow=8.333333333333333e-08):
    return SimulationConfig(
        species=Species(name="independent-test-solute"),
        bed=Bed(length_m=length_m, diameter_m=0.035, porosity=0.4,
                particle_density_kg_m3=900.0, particle_diameter_m=0.0008, material="generic"),
        equilibrium=Freundlich(q_ref_kg_kg=q_ref, c_ref_kg_m3=0.01, exponent=exponent),
        kinetics=LDF(rate_s_inv=rate),
        operation=Operation(flow_m3_s=flow, inlet_concentration_kg_m3=0.01,
                            duration_s=duration_s, axial_dispersion_m2_s=0.0),
    )


@pytest.mark.parametrize("exponent", [0.099, 0.5, 0.8])
def test_regularized_loading_is_exact_above_threshold_and_chord_below(exponent):
    model = isotherm_from_parameters(Freundlich(q_ref_kg_kg=1e-3, c_ref_kg_m3=1e-2,
                                                exponent=exponent))
    assert singular_at_zero(model)
    c = np.array([-1e-3, -THRESHOLD, -1e-12, 0.0, 1e-20, 1e-12, THRESHOLD, 1e-6, 1e-2])
    q = regularized_trial_loading(model, c, THRESHOLD)
    big = np.abs(c) >= THRESHOLD
    assert_array_equal(q[big], trial_loading(model, c[big]))
    chord = float(model.loading(THRESHOLD)) / THRESHOLD
    assert_allclose(q[~big], chord * c[~big], rtol=1e-15, atol=0)
    slope = regularized_trial_slope(model, c, THRESHOLD)
    assert np.all(np.isfinite(slope)) and np.all(slope > 0)
    assert_allclose(slope[~big], chord, rtol=1e-15)
    assert_allclose(slope[big], model.derivative(np.abs(c[big])), rtol=1e-15)


@pytest.mark.parametrize("parameters", [Freundlich(q_ref_kg_kg=1e-3, c_ref_kg_m3=1e-2,
                                                   exponent=1.17),
                                        Langmuir(qmax_kg_kg=2e-4, affinity_m3_kg=20),
                                        Linear(distribution_m3_kg=2e-3)])
def test_nonsingular_isotherms_are_untouched(parameters):
    model = isotherm_from_parameters(parameters)
    assert not singular_at_zero(model)
    c = np.array([-1e-3, -1e-14, 0.0, 1e-14, 1e-3])
    assert_array_equal(regularized_trial_loading(model, c, THRESHOLD), trial_loading(model, c))


@pytest.mark.parametrize("scheme", ["upwind1", "tvd"])
@pytest.mark.parametrize("exponent", [0.099, 0.668, 1.17])
def test_freundlich_analytic_jacobian_matches_regularized_residual(scheme, exponent):
    cells = 6
    config = fast_column(exponent, 1e-3, 8e-5, 100.0)
    transport = AxialTransport.from_config(config, cells, scheme)
    model = isotherm_from_parameters(config.equilibrium)
    bed = config.bed
    jac = LDFColumnJacobian(config, cells, transport=None if scheme == "upwind1" else transport,
                            regularization_kg_m3=THRESHOLD)

    def rhs(state):
        c, q = state[:cells], state[cells:2 * cells]
        source = 8e-5 * (regularized_trial_loading(model, c, THRESHOLD) - q)
        flux = transport.face_flux(c)
        dz = bed.length_m / cells
        dc = -np.diff(flux) / (bed.porosity * dz) - bed.bulk_density_kg_m3 / bed.porosity * source
        area = bed.volume_m3 / bed.length_m
        return np.concatenate((dc, source, [area * flux[0], area * flux[-1]]))

    # Smooth states away from the threshold kink and limiter switches, plus zeros.
    # c_0 != c_in: the TVD limiter is not differentiable where a backward difference is 0.
    for c in (np.linspace(0.009, 1e-3, cells), np.full(cells, 3e-11), np.zeros(cells),
              np.array([5e-3, 1e-4, 1e-7, 5e-11, -2e-11, -5e-11])):
        state = np.concatenate((c, np.linspace(0, 1e-4, cells), [0.0, 0.0]))
        direction = np.zeros_like(state)
        direction[:2 * cells] = np.linspace(0.5, 1.0, 2 * cells) * np.maximum(
            np.abs(state[:2 * cells]), 1e-13) * 1e-3
        step = 1e-3
        numeric = (rhs(state + step * direction) - rhs(state - step * direction)) / (2 * step)
        actual = jac(0.0, state) @ direction
        assert np.all(np.isfinite(jac(0.0, state).data))
        # Elements that cancel to ~1e-17 carry central-difference rounding noise.
        assert_allclose(actual, numeric, rtol=2e-3, atol=1e-8 * np.max(np.abs(numeric)))


def check_physical(result, options):
    d = result.diagnostics
    assert d.min_concentration_kg_m3 >= -10 * options.atol_concentration_kg_m3
    assert d.min_loading_kg_kg >= -10 * options.atol_loading_kg_kg
    assert d.max_scaled_mass_residual < 1e-6
    outlet = result.outlet_concentration_kg_m3 / 0.01
    assert outlet[0] == 0 and 0.0 <= outlet.min() and outlet.max() <= 1.0 + 1e-6


@pytest.mark.parametrize("scheme", ["upwind1", "tvd"])
@pytest.mark.parametrize("jacobian", ["finite_difference", "analytic"])
def test_fast_f00559_reduced_strongly_favourable_freundlich_completes(scheme, jacobian):
    # F00559 (n = 0.099) on 10 cells and 10 % of its duration: 0.4.0 raised
    # "Required step size is less than spacing between numbers" after ~70 s.
    config = fast_column(0.09900661371656896, 0.0010356160201919753,
                         8.396724481146039e-05, 7200.0)
    options = SolverOptions(axial_cells=10, axial_scheme=scheme, jacobian=jacobian)
    result = column(config, options=options)
    check_physical(result, options)


def f00365(duration_s):
    return SimulationConfig(
        species=Species(name="independent-test-solute"),
        bed=Bed(length_m=0.05, diameter_m=0.035, porosity=0.42,
                particle_density_kg_m3=900.0, particle_diameter_m=0.0008, material="generic"),
        equilibrium=Freundlich(q_ref_kg_kg=0.0028726438827130257, c_ref_kg_m3=0.005,
                               exponent=0.6681859810961709),
        kinetics=LDF(rate_s_inv=5.694432649120865e-05),
        operation=Operation(flow_m3_s=3.3333333333333334e-08, inlet_concentration_kg_m3=0.005,
                            duration_s=duration_s, axial_dispersion_m2_s=0.0),
    )


@pytest.mark.parametrize(("scheme", "cells"), [("upwind1", 20), ("tvd", 40)])
def test_fast_f00365_reduced_stays_nonnegative(scheme, cells):
    # F00365 (n = 0.668), half duration: 0.4.0 raised "Negative solid loading" (upwind1,
    # 20 cells) and "Negative liquid concentration" (tvd, 40 cells).
    options = SolverOptions(axial_cells=cells, axial_scheme=scheme)
    result = column(f00365(476094.0), options=options)
    d = result.diagnostics
    assert d.min_concentration_kg_m3 >= -10 * options.atol_concentration_kg_m3
    assert d.min_loading_kg_kg >= -10 * options.atol_loading_kg_kg
    assert d.max_scaled_mass_residual < 1e-6
    assert result.outlet_concentration_kg_m3[-1] / 0.005 > 0.5


def test_f00365_breakthrough_is_insensitive_to_regularization_level():
    base = SolverOptions(axial_cells=20, jacobian="analytic")
    tight = replace(base, atol_concentration_kg_m3=1e-13)
    a = column(f00365(476094.0), options=base).outlet_concentration_kg_m3 / 0.005
    b = column(f00365(476094.0), options=tight).outlet_concentration_kg_m3 / 0.005
    assert np.max(np.abs(a - b)) < 1e-5


def batch_case(exponent, dose_kg_m3, c_ref=1e-2):
    from sorbflow import BatchConfig
    return BatchConfig(species=Species(name="independent-test-solute"), material="generic",
                       liquid_volume_m3=1e-3, adsorbent_mass_kg=dose_kg_m3 * 1e-3,
                       duration_s=2e4, initial_concentration_kg_m3=1e-2, initial_loading_kg_kg=0.0,
                       equilibrium=Freundlich(q_ref_kg_kg=1e-3, c_ref_kg_m3=c_ref,
                                              exponent=exponent),
                       kinetics=LDF(rate_s_inv=1e-1))


def closed_form_equilibrium(exponent, dose, c_ref=1e-2, c0=1e-2, q_ref=1e-3):
    from scipy.optimize import brentq

    def f(log_c):
        return c0 - np.exp(log_c) - dose * q_ref * np.exp(exponent * (log_c - np.log(c_ref)))
    c = float(np.exp(brentq(f, -745.0, np.log(c0), xtol=1e-14)))
    return c, (c0 - c) / dose


@pytest.mark.parametrize("c_ref", [1e-2, 1e-5])
def test_batch_ldf_strongly_favourable_high_dose_reaches_equilibrium(c_ref):
    # n = 0.099, 1 kg/m3 adsorbent: exact c_eq ~ 1e-22 kg/m3, far below atol. 0.4.0 raised
    # "Required step size is less than spacing between numbers" within 0.2 s.
    from sorbflow.simulate import batch
    options = SolverOptions()
    result = batch(batch_case(0.099, 1000.0, c_ref), options=options)
    c_eq, q_eq = closed_form_equilibrium(0.099, 1000.0, c_ref)
    d = result.diagnostics
    assert abs(result.concentration_kg_m3[-1, 0] - c_eq) <= options.atol_concentration_kg_m3
    assert_allclose(result.loading_kg_kg[-1, 0], q_eq, rtol=1e-6)
    assert d.min_concentration_kg_m3 >= -10 * options.atol_concentration_kg_m3
    assert d.min_loading_kg_kg >= 0 and d.max_scaled_mass_residual < 1e-6


@pytest.mark.parametrize("exponent", [0.099, 0.5, 0.668])
def test_batch_ldf_equilibrium_above_threshold_matches_closed_form(exponent):
    from sorbflow.simulate import batch
    result = batch(batch_case(exponent, 10.0))
    c_eq, q_eq = closed_form_equilibrium(exponent, 10.0)
    assert c_eq > 1e-6
    assert_allclose(result.concentration_kg_m3[-1, 0], c_eq, rtol=1e-5)
    assert_allclose(result.loading_kg_kg[-1, 0], 1e-3 * (c_eq / 1e-2) ** exponent, rtol=1e-5)
    assert result.diagnostics.max_scaled_mass_residual < 1e-6
