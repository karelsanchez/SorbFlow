"""TVD limiter floor (finding F1): properties, exact Jacobians, sparsity and Newton cost."""
from dataclasses import replace

import numpy as np
import pytest
from numpy.testing import assert_allclose

import sorbflow.reactors.hsdm as hsdm_module
from sorbflow import HSDM, LDF, Bed, Freundlich, Langmuir, Operation, SimulationConfig, Species
from sorbflow.equilibrium import isotherm_from_parameters
from sorbflow.equilibrium.isotherms import regularized_trial_loading
from sorbflow.reactors._ldf_jacobian import LDFColumnJacobian
from sorbflow.reactors.column import (
    AxialTransport,
    _jacobian_pattern,
    _van_albada,
    _van_albada_derivatives,
    effluent_concentration,
    limiter_floor,
    outlet_face_value,
)
from sorbflow.reactors.hsdm import _pattern
from sorbflow.simulate import column
from sorbflow.solvers import SolverOptions

BOUND = (1 + np.sqrt(2)) / 2
DELTA = 1e-10


def plain_van_albada(a, b):
    """Historical formula, kept here to prove bit-identity for delta = 0."""
    ab = a * b
    s = np.zeros_like(a)
    same = ab > 0
    x, y = a[same], b[same]
    s[same] = ab[same] * (x + y) / (x * x + y * y)
    return s


def differences(rng, size, scale):
    return (rng.normal(size=size) * scale * 10.0 ** rng.uniform(-3, 3, size),
            rng.normal(size=size) * scale * 10.0 ** rng.uniform(-3, 3, size))


def test_zero_floor_is_the_historical_limiter_bit_for_bit():
    a, b = differences(np.random.default_rng(0), 5000, 1.0)
    assert np.array_equal(_van_albada(a, b), plain_van_albada(a, b))
    assert np.array_equal(_van_albada(a, b, 0.0), plain_van_albada(a, b))


def test_floor_keeps_tvd_bounds_and_moves_faces_by_less_than_a_third_of_delta():
    rng = np.random.default_rng(1)
    a, b = differences(rng, 20000, DELTA)
    s = _van_albada(a, b, DELTA**2)
    s0 = plain_van_albada(a, b)
    same = a * b > 0
    assert np.all(s[~same] == 0)
    assert np.all((s[same] / a[same] >= 0) & (s[same] / a[same] <= BOUND * (1 + 1e-15)))
    assert np.all((s[same] / b[same] >= 0) & (s[same] / b[same] <= BOUND * (1 + 1e-15)))
    assert np.max(np.abs(s - s0)) / 2 <= (1 + np.sqrt(2)) / 8 * DELTA * (1 + 1e-12)
    # Resolved differences: the limiter is unchanged to relative delta^2/(ab).
    big_a, big_b = differences(rng, 2000, 1e-3)
    big0 = plain_van_albada(big_a, big_b)
    relative = DELTA**2 / np.maximum(big_a * big_b, DELTA**2)
    assert np.all(np.abs(_van_albada(big_a, big_b, DELTA**2) - big0)
                  <= np.abs(big0) * (relative * (1 + 1e-6) + 1e-15))


@pytest.mark.parametrize("scale", [1e-12, DELTA, 1e-8, 1.0])
def test_floor_limiter_derivatives_match_central_differences(scale):
    rng = np.random.default_rng(int(-np.log10(scale)))
    a, b = differences(rng, 400, scale)
    keep = (np.abs(a * b) > 1e-6 * np.minimum(a * a, b * b))  # stay away from the a*b = 0 set
    a, b = a[keep], b[keep]
    da, db = _van_albada_derivatives(a, b, DELTA**2)
    h_a, h_b = 1e-6 * np.abs(a), 1e-6 * np.abs(b)
    num_a = (_van_albada(a + h_a, b, DELTA**2) - _van_albada(a - h_a, b, DELTA**2)) / (2 * h_a)
    num_b = (_van_albada(a, b + h_b, DELTA**2) - _van_albada(a, b - h_b, DELTA**2)) / (2 * h_b)
    assert_allclose(da, num_a, rtol=1e-6, atol=1e-8)
    assert_allclose(db, num_b, rtol=1e-6, atol=1e-8)


def test_floor_limiter_is_c1_across_the_switching_set():
    b = np.full(5, 3 * DELTA)
    a = np.array([-1e-14, -1e-16, 0.0, 1e-16, 1e-14]) * DELTA
    da, db = _van_albada_derivatives(a, b, DELTA**2)
    assert np.max(np.abs(da)) < 1e-12 and np.max(np.abs(db)) < 1e-12
    # Without the floor the derivative jumps from 0 to ~1 at a = 0+.
    assert _van_albada_derivatives(a[-1:], b[-1:])[0][0] > 0.9


BED = Bed(length_m=.1, diameter_m=.01, particle_diameter_m=1e-4, porosity=.4,
          particle_density_kg_m3=1000, material="generic")


def ldf_config(dispersion=0.0, equilibrium=None):
    return SimulationConfig(
        species=Species(name="floor-test"), bed=BED,
        operation=Operation(flow_m3_s=1e-7, inlet_concentration_kg_m3=1e-3, duration_s=100.,
                            axial_dispersion_m2_s=dispersion),
        equilibrium=equilibrium or Langmuir(qmax_kg_kg=2e-4, affinity_m3_kg=2e4),
        kinetics=LDF(rate_s_inv=0.05))


def independent_rhs(config, cells, state, delta):
    """Scalar MUSCL/van Albada-with-floor LDF assembly, written independently of AxialTransport."""
    bed, op = config.bed, config.operation
    dz, u = bed.length_m / cells, op.flow_m3_s / (bed.volume_m3 / bed.length_m)
    eps, disp = bed.porosity, op.axial_dispersion_m2_s
    c, q = state[:cells], state[cells:2*cells]

    def va(a, b):
        if a * b <= 0:
            return 0.
        return a*b*(a+b)/(a*a+b*b) * (a*b/(a*b + delta*delta))

    w = 2*eps*disp/dz / (u + 2*eps*disp/dz)
    face_b = op.inlet_concentration_kg_m3 + w*(c[0]-op.inlet_concentration_kg_m3)
    flux = [u*op.inlet_concentration_kg_m3]
    for f in range(1, cells):
        i = f - 1
        back = 2*(c[0]-face_b) if i == 0 else c[i]-c[i-1]
        flux.append(u*(c[i] + .5*va(back, c[i+1]-c[i])) - eps*disp*(c[i+1]-c[i])/dz)
    a = c[-1]-c[-2]
    g = a if a >= 0 else a*max(c[-1], 0)/(max(c[-1], 0)-a)
    flux.append(u*(c[-1] + .5*va(a, g)))
    model = isotherm_from_parameters(config.equilibrium)
    source = config.kinetics.rate_s_inv*(regularized_trial_loading(model, c, delta) - q)
    dc = [-(flux[i+1]-flux[i])/(eps*dz) - bed.bulk_density_kg_m3/eps*source[i]
          for i in range(cells)]
    area = bed.volume_m3/bed.length_m
    return np.concatenate((dc, source, [area*flux[0], area*flux[-1]]))


@pytest.mark.parametrize("cells", [3, 9])
@pytest.mark.parametrize("dispersion", [0., 1e-6])
def test_ldf_tvd_analytic_jacobian_with_floor_matches_finite_differences(cells, dispersion):
    config = ldf_config(dispersion)
    transport = AxialTransport.from_config(config, cells, "tvd", DELTA)
    jac = LDFColumnJacobian(config, cells, transport=transport, regularization_kg_m3=DELTA)
    pattern = _jacobian_pattern(cells, "tvd").toarray() != 0
    rng = np.random.default_rng(cells)
    for amplitude in (1e-3, 3 * DELTA, DELTA / 3):
        # noisy toe-like profiles: differences of either sign at the floor scale
        profile = amplitude * (1 + rng.uniform(-.9, .9, cells)) * np.geomspace(1, 1e-2, cells)
        state = np.concatenate((profile, rng.uniform(0, 1e-4, cells), [0., 0.]))
        direction = rng.normal(size=state.size) * np.concatenate(
            (np.full(cells, amplitude * 1e-3), np.full(cells, 1e-6), [1., 1.]))
        step = 1e-4
        numeric = (independent_rhs(config, cells, state + step*direction, DELTA)
                   - independent_rhs(config, cells, state - step*direction, DELTA)) / (2*step)
        matrix = jac(0., state)
        assert_allclose(matrix @ direction, numeric, rtol=1e-5, atol=1e-7*np.max(abs(numeric)))
        assert np.all(pattern[matrix.toarray() != 0])
        flux = transport.face_flux(state[:cells])
        area = BED.volume_m3 / BED.length_m
        assert_allclose(independent_rhs(config, cells, state, DELTA)[-1], area*flux[-1],
                        rtol=1e-14)


def test_columns_use_atol_as_limiter_floor_and_effluent_matches_outlet_flux():
    settings = SolverOptions(axial_cells=12, axial_scheme="tvd", atol_concentration_kg_m3=3e-11)
    assert limiter_floor(settings) == 3e-11
    config = ldf_config()
    result = column(config, options=settings)
    c = result.concentration_kg_m3
    assert_allclose(effluent_concentration(result), outlet_face_value(c[:, -1], c[:, -2], 3e-11),
                    rtol=0, atol=0)
    assert result.diagnostics.max_scaled_mass_residual < 1e-8


def tce_like(days=4.0):
    """EPA TCE example (HSDM limit, Freundlich 1/n = 0.43, plug flow), shortened."""
    c0 = .05
    return SimulationConfig(
        species=Species(name="TCE-like"),
        bed=Bed(length_m=2.765, diameter_m=3.048, particle_diameter_m=2*.000513,
                porosity=.4400293707862486, particle_density_kg_m3=803., material="GAC"),
        operation=Operation(flow_m3_s=.0357699962921224, inlet_concentration_kg_m3=c0,
                            duration_s=days*86400.),
        equilibrium=Freundlich(q_ref_kg_kg=5026.04*(c0*1e6)**.43*1e-6, c_ref_kg_m3=c0,
                               exponent=.43),
        kinetics=HSDM(surface_diffusivity_m2_s=3.22931e-13, film_coefficient_m_s=3.805767e-05))


# scipy num_jac step-factor overflow on zero-derivative columns (benign, see F1 notes)
@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_hsdm_tvd_freundlich_front_needs_few_jacobians(monkeypatch):
    """Regression for F1: without the floor this case needs ~400 Jacobians and ~1200 steps."""
    options = SolverOptions(axial_cells=40, radial_cells=5, axial_scheme="tvd")
    fixed = column(tce_like(), options=options)
    assert fixed.diagnostics.njev <= 60 and fixed.diagnostics.accepted_steps <= 500
    assert fixed.diagnostics.min_concentration_kg_m3 >= -10 * options.atol_concentration_kg_m3
    assert fixed.diagnostics.max_scaled_mass_residual < 1e-8
    monkeypatch.setattr(hsdm_module, "limiter_floor", lambda _settings: 0.0)
    plain = column(tce_like(), options=options)
    assert plain.diagnostics.njev > 5 * fixed.diagnostics.njev
    # Same discretisation up to sub-atol limiter activity: within integrator tolerance.
    scale = tce_like().operation.inlet_concentration_kg_m3
    effluent_change = effluent_concentration(plain) - effluent_concentration(fixed)
    assert np.max(np.abs(effluent_change)) < 1e-6 * scale
    assert np.max(np.abs(plain.loading_kg_kg - fixed.loading_kg_kg)) < 1e-6 * np.max(
        fixed.loading_kg_kg)


@pytest.mark.parametrize("scheme", ["upwind1", "tvd"])
def test_hsdm_sparsity_covers_dense_finite_difference_jacobian(monkeypatch, scheme):
    """The FD Jacobian is only as good as its declared pattern: check it column by column."""
    captured = {}

    class Captured(Exception):
        pass

    def capture(rhs, initial, times, atol, options, sparsity=None, jac=None):
        captured.update(rhs=rhs, pattern=sparsity)
        raise Captured

    monkeypatch.setattr(hsdm_module, "integrate", capture)
    nz, nr = 6, 4
    with pytest.raises(Captured):
        column(tce_like(), options=SolverOptions(axial_cells=nz, radial_cells=nr,
                                                 axial_scheme=scheme))
    rhs = captured["rhs"]
    pattern = captured["pattern"].toarray() != 0
    assert np.array_equal(pattern, _pattern(nz, nr, scheme).toarray() != 0)
    rng = np.random.default_rng(3)
    for amplitude in (.05, 3 * DELTA):
        y = np.concatenate((amplitude * rng.uniform(0, 1, nz), rng.uniform(0, .5, nz * nr),
                            [0., 0.]))
        for j in range(y.size):
            h = 1e-6 * max(abs(y[j]), amplitude if j < nz else 1e-3)
            yp, ym = y.copy(), y.copy()
            yp[j] += h
            ym[j] -= h
            column_j = (rhs(0., yp) - rhs(0., ym)) / (2 * h)
            assert np.all(column_j[~pattern[:, j]] == 0), (scheme, amplitude, j)


def test_upwind1_ignores_the_floor():
    c = np.linspace(.2, .9, 6)
    config = replace(ldf_config(1e-6))
    plain = AxialTransport.from_config(config, 6)
    floored = AxialTransport.from_config(config, 6, "upwind1", 1e-3)
    assert np.array_equal(plain.face_flux(c), floored.face_flux(c))
    with pytest.raises(ValueError):
        AxialTransport.from_config(config, 6, "tvd", -1.)
