"""Tests for cone-beam FDK reconstruction (tomviz.conebeam) and its
operator.

Everything is checked against an ellipsoid phantom whose projections are
exact analytic line integrals, so the tests do not depend on any projector.
"""

import inspect
import json
import sys

import numpy as np
import pytest

from tomviz.projectors import ConeGeometry, VolumeGeometry
from tomviz.conebeam import fdk
from tomviz.conebeam import filtering

from tomviz_pipeline.dataset import LegacyDataset as Dataset

from ellipsoid_phantom import SHEPP_LOGAN_3D, EllipsoidPhantom
from utils import OPERATOR_PATH, load_operator_class, load_operator_module

N = 48
SOD, SDD = 200.0, 400.0
PITCH = 0.8
N_U, N_V = 72, 60
THREADS = 4


@pytest.fixture(scope='module')
def phantom():
    return EllipsoidPhantom.shepp_logan(radius=10.0)


@pytest.fixture(scope='module')
def vol_geom():
    return VolumeGeometry((N, N, N), 0.5)


@pytest.fixture(scope='module')
def reference(phantom, vol_geom):
    return phantom.voxelize(vol_geom, supersample=2)


def circular(angles, **kw):
    args = dict(sod=SOD, sdd=SDD, pixel_u=PITCH, pixel_v=PITCH,
                n_u=N_U, n_v=N_V)
    args.update(kw)
    return ConeGeometry.circular(angles, **args)


def rmse(a, b):
    return float(np.sqrt(np.mean((a - b) ** 2)))


def body_mean_error(rec, ref):
    mid = N // 2
    body = ref[mid] > 0.1
    return abs(rec[mid][body].mean() - ref[mid][body].mean())


# -- filtering ------------------------------------------------------------

def test_ramp_kernel_has_no_dc_and_rises():
    for name in filtering.FILTERS:
        H, n_fft = filtering.ramp_kernel(N_U, name)
        assert n_fft >= 2 * N_U
        # Built from the exact spatial ramp, so DC is small but not zero.
        assert 0 <= H[0] < 1.0 / n_fft
        assert H[len(H) // 4] > H[1] > 0


@pytest.mark.parametrize('name, at_half, at_nyquist', [
    ('ram-lak', 1.0, 1.0),
    ('shepp-logan', np.sin(np.pi / 4) / (np.pi / 4), 2 / np.pi),
    ('cosine', np.cos(np.pi / 4), 0.0),
    ('hamming', 0.54, 0.08),
    ('hann', 0.5, 0.0)])
def test_filter_windows(name, at_half, at_nyquist):
    ramp, _ = filtering.ramp_kernel(64, 'ram-lak')
    H, _ = filtering.ramp_kernel(64, name)
    half, last = (len(H) - 1) // 2, len(H) - 1
    assert H[half] / ramp[half] == pytest.approx(at_half, abs=1e-9)
    assert H[last] / ramp[last] == pytest.approx(at_nyquist, abs=1e-9)


def test_a_missing_frame_leaves_a_full_scan_full():
    angles = np.deg2rad(np.arange(0, 360, 1.0))
    assert filtering.is_full_circle(angles)
    assert filtering.is_full_circle(np.delete(angles, 100))
    assert filtering.is_full_circle(np.delete(angles, [100, 101]))
    assert not filtering.is_full_circle(angles[:300])
    steps = filtering.angular_steps(np.delete(angles, 100))
    assert steps.sum() == pytest.approx(2 * np.pi)


def test_angular_steps():
    full = filtering.angular_steps(np.deg2rad(np.arange(0, 360, 2)))
    assert np.allclose(full, np.deg2rad(2))
    assert full.sum() == pytest.approx(2 * np.pi)
    part = filtering.angular_steps(np.deg2rad(np.arange(0, 200, 1.0)))
    assert np.allclose(part, np.deg2rad(1))


def test_angular_steps_follow_the_projections():
    # A full circle in uneven steps, in shuffled order: each projection
    # gets half the distance to its two neighbors on the circle.
    gaps = [20.0] * 15 + [15.0] * 4
    gaps = np.random.default_rng(1).permutation(gaps)
    ordered = np.deg2rad(np.cumsum(np.append(0.0, gaps[:-1])))
    expected = (np.diff(np.append(ordered, 2 * np.pi)) +
                np.diff(np.append(ordered[-1] - 2 * np.pi, ordered))) / 2
    order = np.random.default_rng(0).permutation(len(ordered))
    got = filtering.angular_steps(ordered[order])
    np.testing.assert_allclose(got, expected[order])


def test_parker_weights_make_rays_count_once():
    g = circular(np.arange(0, 230, 0.25), sod=120, pixel_u=1.6)
    w = filtering.parker_weights(g)
    assert w.min() >= 0 and w.max() <= 1
    # Every ray (beta, gamma) has a conjugate (beta + pi + 2 gamma, -gamma).
    # Parker weights of a ray and its conjugate sum to one. Rays and
    # conjugates are matched on the sampled grid by nearest angle.
    beta = g.angles()
    pu, _ = g.principal_point()
    gam = np.arctan((np.arange(N_U) - pu[0]) * 1.6 / SDD)
    checked = 0
    for k in range(0, len(beta), 37):
        for iu in range(0, N_U, 7):
            # Detector side for a counter-clockwise orbit: gamma at column
            # iu corresponds to -gamma at the mirrored column.
            bc = beta[k] + np.pi - 2 * gam[iu]
            kc = int(np.argmin(np.abs(beta - bc)))
            if abs(beta[kc] - bc) > np.deg2rad(0.13):
                continue
            iu_c = int(np.argmin(np.abs(gam + gam[iu])))
            assert w[k, iu] + w[kc, iu_c] == pytest.approx(1.0, abs=0.03)
            checked += 1
    assert checked > 20


# -- FDK on the phantom ---------------------------------------------------

def test_fdk_fan_beam_is_exact_on_a_uniform_cylinder():
    # One detector row through a tall cylinder is a fan-beam scan, which
    # FDK reconstructs exactly; a wide fan (22 degrees each side) makes
    # the cosine weight matter. Without it the core is 20x less flat.
    ph = EllipsoidPhantom(np.array([[1.0, 0.5, 0.5, 50.0, 0.3, 0.1, 0.0,
                                     0.0]]), radius=10.0)
    vg = VolumeGeometry((1, 80, 80), 0.25)
    g = ConeGeometry.circular(np.arange(0, 360, 1.0), 40, 80, 0.4, 0.4, 160,
                              1)
    rec = fdk(ph.project(g), g, vg, threads=THREADS)[0]
    yy, xx = np.meshgrid(vg.y_coords(), vg.x_coords(), indexing='ij')
    core = rec[(xx - 3) ** 2 + (yy - 1) ** 2 < 3.5 ** 2]
    assert core.mean() == pytest.approx(1.0, abs=1e-3)
    assert core.std() < 1e-3


def test_fdk_full_scan(phantom, vol_geom, reference):
    g = circular(np.arange(0, 360, 1.5))
    rec = fdk(phantom.project(g), g, vol_geom, threads=THREADS)
    assert rec.shape == vol_geom.shape and rec.dtype == np.float32
    assert rmse(rec, reference) < 0.035
    assert body_mean_error(rec, reference) < 0.01


@pytest.mark.parametrize('angles,kw', [
    (np.arange(0, 360, 1.5), dict(clockwise=True)),
    (np.arange(0, 360, 1.5), dict(offset_u=5.3, offset_v=-3.0)),
    (np.arange(0, 196, 1.0), {}),
    (-np.arange(0, 196, 1.0) + 40, {}),
    (np.arange(0, 196, 1.0), dict(offset_u=4.0)),
], ids=['clockwise', 'offsets', 'short', 'short-reversed',
        'short-offset'])
def test_fdk_variants(phantom, vol_geom, reference, angles, kw):
    g = circular(angles, **kw)
    rec = fdk(phantom.project(g), g, vol_geom, threads=THREADS)
    assert rmse(rec, reference) < 0.045
    assert body_mean_error(rec, reference) < 0.01


@pytest.mark.parametrize('offset_u', [26.0, -26.0])
def test_fdk_offset_detector_full_scan(phantom, vol_geom, reference,
                                       offset_u):
    """A 360 degree scan with the rotation axis 10 columns from one edge
    of the detector (a half-fan or offset scan): the field of view is
    almost twice the detector's, and most rays are measured only once.
    Uniform 1/2 weights left those rays at half weight (+21 % bias)."""
    g = circular(np.arange(0, 360, 1.5), offset_u=offset_u)
    rec = fdk(phantom.project(g), g, vol_geom, threads=THREADS)
    assert rmse(rec, reference) < 0.035
    assert body_mean_error(rec, reference) < 0.01


def test_fdk_offset_detector_with_a_missing_frame(phantom, vol_geom,
                                                  reference):
    # Still a full scan: Parker weights here would drop the offset
    # detector weights (measured 3.4 times the error)
    angles = np.delete(np.arange(0, 360, 1.5), 77)
    g = circular(angles, offset_u=26.0)
    notes = []
    rec = fdk(phantom.project(g), g, vol_geom, threads=THREADS,
              log=notes.append)
    assert 'full scan, offset detector weights' in notes[0]
    assert rmse(rec, reference) < 0.035


def test_offset_detector_weights_make_rays_count_once():
    g = circular(np.arange(0, 360, 1.5), offset_u=26.0)
    w, note = filtering.redundancy_weights(g)
    assert 'offset detector' in note
    # The axis projects onto column 61.5: columns 52..71 mirror each
    # other (column iu and 123 - iu), the rest are measured once.
    np.testing.assert_allclose(w[:, :52], 1.0)
    mirror = 123 - np.arange(52, 72)
    np.testing.assert_allclose(w[:, 52:72] + w[:, mirror], 1.0)
    assert w[0, 71] < 0.01
    # A centered detector keeps the plain full-scan weights.
    w, note = filtering.redundancy_weights(circular(np.arange(0, 360, 1.5)))
    np.testing.assert_array_equal(w, 0.5)
    assert note == 'full scan'


def test_parker_sign_matters(phantom, vol_geom):
    """A short scan with a wide fan: correct Parker weights must be much
    closer to the full-scan result than the same weights mirrored across
    the detector. Comparing with the full scan cancels the errors both
    share (voxelization, cone-beam artifacts)."""
    kw = dict(sod=120, pixel_u=1.6, pixel_v=1.6, n_u=48, n_v=40)
    g_full = circular(np.arange(0, 360, 1.0), **kw)
    full = fdk(phantom.project(g_full), g_full, vol_geom, threads=THREADS)
    g = circular(np.arange(0, 205, 1.0), **kw)
    proj = phantom.project(g)
    good = rmse(fdk(proj, g, vol_geom, threads=THREADS), full)
    orig = filtering.parker_weights
    try:
        filtering.parker_weights = lambda geom: orig(geom)[:, ::-1]
        bad = rmse(fdk(proj, g, vol_geom, threads=THREADS), full)
    finally:
        filtering.parker_weights = orig
    assert good < 0.6 * bad


def test_fdk_measured_vector_geometry(phantom, vol_geom, reference):
    """A perturbed per-projection geometry (wobbling source and tilted
    detector) reconstructs as well as an ideal one when FDK is given the
    same vectors the data were simulated with."""
    rng = np.random.default_rng(1)
    g = circular(np.arange(0, 360, 1.5))
    n = g.n_angles
    vecs = np.concatenate([g.source, g.det_center, g.det_u, g.det_v], 1)
    vecs[:, 0:3] += rng.normal(0, 0.5, (n, 3))
    vecs[:, 3:6] += rng.normal(0, 0.5, (n, 3))
    tilt = np.deg2rad(1.0)
    vecs[:, 11] *= np.cos(tilt)
    vecs[:, 9:11] = np.sin(tilt) * vecs[:, 6:8]  # lean det_v along u
    gv = ConeGeometry.from_astra_vectors(vecs, N_U, N_V)
    rec = fdk(phantom.project(gv), gv, vol_geom, threads=THREADS)
    assert rmse(rec, reference) < 0.035
    assert body_mean_error(rec, reference) < 0.01


def test_fdk_progress_and_cancel(phantom, vol_geom):
    g = circular(np.arange(0, 360, 6.0))
    proj = phantom.project(g)
    seen = []
    fdk(proj, g, vol_geom, threads=THREADS, progress=seen.append)
    assert seen and seen[-1] == pytest.approx(1.0)
    assert all(b >= a for a, b in zip(seen, seen[1:]))
    assert fdk(proj, g, vol_geom, threads=THREADS,
               should_stop=lambda: True) is None


def test_fdk_cancel_while_filtering(phantom, vol_geom, monkeypatch):
    g = circular(np.arange(0, 360, 6.0))
    proj = phantom.project(g)
    seen = []
    backprojected = []
    module = sys.modules['tomviz.conebeam.fdk']
    monkeypatch.setattr(module, 'backproject',
                        lambda *a, **k: backprojected.append(1))
    assert fdk(proj, g, vol_geom, threads=THREADS, progress=seen.append,
               should_stop=lambda: len(seen) >= 2) is None
    # Filtering reports up to 0.1; stopped after its second report it
    # must not have gone much further
    assert not backprojected and max(seen) < 0.05


def test_fdk_overwrite_gives_same_result(phantom, vol_geom):
    g = circular(np.arange(0, 360, 6.0))
    proj = phantom.project(g)
    normal = fdk(proj.copy(), g, vol_geom, threads=THREADS)
    inplace = fdk(proj, g, vol_geom, threads=THREADS, overwrite=True)
    assert np.array_equal(normal, inplace)


def test_fdk_rejects_mismatched_projections(vol_geom):
    g = circular(np.arange(0, 360, 6.0))
    with pytest.raises(ValueError):
        fdk(np.zeros((g.n_angles, N_V, N_U + 1)), g, vol_geom)


_FULL = np.arange(0, 360, 1.5)
_SHORT = np.arange(300, 496, 1.0)


@pytest.mark.parametrize('angles,ordered', [
    ((_FULL + 180) % 360, _FULL + 180),
    (np.random.default_rng(1).permutation(_FULL), _FULL),
    (_SHORT % 360, _SHORT),
    (np.random.default_rng(2).permutation(_SHORT) % 360, _SHORT),
], ids=['full-wrapped', 'full-shuffled', 'short-wrapped', 'short-shuffled'])
def test_fdk_angles_in_any_order(phantom, vol_geom, angles, ordered):
    # Angles that wrap past 360 degrees, or come in any order, describe
    # the same scan as when ordered and unwrapped.
    g = circular(angles)
    rec = fdk(phantom.project(g), g, vol_geom, threads=THREADS)
    go = circular(ordered)
    ref = fdk(phantom.project(go), go, vol_geom, threads=THREADS)
    assert np.abs(rec - ref).max() < 1e-4 * np.abs(ref).max()


# -- the operator ---------------------------------------------------------

OP_ANGLES = np.arange(0, 360, 2.0)
OP_N_U, OP_N_V = 64, 56


def to_tomviz(stack):
    """(n, v, u) frames -> tomviz tilt series (v, u, n), Fortran order."""
    return np.asfortranarray(np.moveaxis(stack, 0, 2).astype(np.float32))


def make_dataset(array, angles=None):
    ds = Dataset({'scalars': array})
    ds.spacing = [1.0, 1.0, 1.0]
    if angles is not None:
        ds.tilt_angles = np.asarray(angles, dtype=np.float64)
    return ds


@pytest.fixture(scope='module')
def marked_phantom():
    # Shepp-Logan is almost mirror-symmetric, so add a blob off every axis
    # to make a mirrored or transposed reconstruction clearly wrong.
    marker = [0.6, 0.15, 0.15, 0.15, 0.45, 0.35, 0.3, 0.0]
    return EllipsoidPhantom(np.vstack([SHEPP_LOGAN_3D, marker]), radius=9.0)


@pytest.fixture(scope='module')
def op_geometry():
    return ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U,
                                 OP_N_V)


@pytest.fixture(scope='module')
def line_integrals(marked_phantom, op_geometry):
    return marked_phantom.project(op_geometry)


def run_fdk(dataset, **kw):
    operator = load_operator_class(load_operator_module('Recon_ConeBeam_FDK'))
    args = dict(sod=SOD, sdd=SDD, pixel_size=PITCH)
    args.update(kw)
    return operator.transform(dataset, **args)


def reference_in_tomviz_order(phantom, shape_zyx, voxel):
    ref = phantom.voxelize(VolumeGeometry(shape_zyx, voxel), supersample=2)
    return ref.transpose(0, 2, 1)


def test_fdk_operator_circular(marked_phantom, line_integrals):
    ds = make_dataset(to_tomviz(line_integrals), OP_ANGLES)
    result = run_fdk(ds, volume_size_xy=40, volume_size_axial=36,
                     voxel_size=0.5)
    recon = result['reconstruction']
    vol = recon.active_scalars
    assert vol.shape == (36, 40, 40)
    assert vol.flags.f_contiguous
    assert list(recon.spacing) == pytest.approx([0.5, 0.5, 0.5])
    ref = reference_in_tomviz_order(marked_phantom, (36, 40, 40), 0.5)
    assert rmse(vol, ref) < 0.045
    # Orientation: the marker must be where it belongs, not at any of
    # its mirror images. World (x, y, z) is tomviz (y, z, x).
    mx, my, mz = 0.45 * 9.0, 0.35 * 9.0, 0.3 * 9.0

    def at(wx, wy, wz):
        i = [int(round(c / 0.5 + (n - 1) / 2))
             for c, n in zip((wz, wx, wy), vol.shape)]
        return vol[i[0] - 1:i[0] + 2, i[1] - 1:i[1] + 2,
                   i[2] - 1:i[2] + 2].mean()

    here = at(mx, my, mz)
    assert here > 0.5
    for sx, sy, sz in [(-1, 1, 1), (1, -1, 1), (1, 1, -1)]:
        assert at(sx * mx, sy * my, sz * mz) < here - 0.4
    assert at(my, mx, mz) < here - 0.4


def test_fdk_operator_default_volume(line_integrals):
    ds = make_dataset(to_tomviz(line_integrals), OP_ANGLES)
    vol = run_fdk(ds)['reconstruction'].active_scalars
    assert vol.shape == (OP_N_V, OP_N_U, OP_N_U)
    # An offset detector sees as far as its long side on both sides of
    # the axis: here 32 + 10 columns
    vol = run_fdk(ds, offset_u=10.0)['reconstruction'].active_scalars
    assert vol.shape == (OP_N_V, OP_N_U + 20, OP_N_U + 20)


def test_fdk_operator_offsets(marked_phantom):
    # Projections whose central ray hits the detector off its center
    # reconstruct with the same offsets, and not with the opposite ones
    g = ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U,
                              OP_N_V, offset_u=2.0, offset_v=-3.0)
    ds = make_dataset(to_tomviz(marked_phantom.project(g)), OP_ANGLES)
    ref = reference_in_tomviz_order(marked_phantom, (36, 40, 40), 0.5)
    errors = {}
    for sign in (1, -1):
        vol = run_fdk(make_dataset(ds.active_scalars.copy(order='F'),
                                   OP_ANGLES),
                      offset_u=2.0 * sign, offset_v=-3.0 * sign,
                      volume_size_xy=40, volume_size_axial=36,
                      voxel_size=0.5)['reconstruction'].active_scalars
        errors[sign] = rmse(vol, ref)
    assert errors[1] < 0.045
    assert errors[-1] > 2 * errors[1]


def test_fdk_operator_short_scan_choices(line_integrals):
    ds = make_dataset(to_tomviz(line_integrals), OP_ANGLES)
    with pytest.raises(RuntimeError, match="choose 'auto', 'on' or 'off'"):
        run_fdk(ds, short_scan='yes')
    assert run_fdk(ds, short_scan=False, volume_size_xy=8,
                   volume_size_axial=4) is not None


def test_fdk_operator_refuses_a_volume_too_big_for_memory(line_integrals):
    ds = make_dataset(to_tomviz(line_integrals), OP_ANGLES)
    with pytest.raises(RuntimeError, match='choose a smaller volume'):
        run_fdk(ds, volume_size_xy=16384, volume_size_axial=16384)


def test_fdk_operator_geometry_file(tmp_path, marked_phantom, op_geometry,
                                    line_integrals):
    g = op_geometry
    vecs = np.concatenate([g.source, g.det_center, g.det_u, g.det_v], axis=1)
    path = tmp_path / 'scan.geom'
    np.savetxt(path, vecs)
    ds = make_dataset(to_tomviz(line_integrals))  # no angles needed
    vol = run_fdk(ds, geometry_source='file', geometry_file=str(path),
                  volume_size_xy=40, volume_size_axial=36,
                  voxel_size=0.5)['reconstruction'].active_scalars
    ref = reference_in_tomviz_order(marked_phantom, (36, 40, 40), 0.5)
    assert rmse(vol, ref) < 0.045

    np.savetxt(path, vecs[:-1])
    with pytest.raises(RuntimeError, match='rows'):
        run_fdk(ds, geometry_source='file', geometry_file=str(path))


def test_fdk_operator_needs_angles(line_integrals):
    ds = make_dataset(to_tomviz(line_integrals))
    with pytest.raises(RuntimeError, match='angle'):
        run_fdk(ds)


def test_fdk_operator_bad_geometry(line_integrals):
    ds = make_dataset(to_tomviz(line_integrals), OP_ANGLES)
    with pytest.raises(RuntimeError):
        run_fdk(ds, sod=500.0, sdd=400.0)


def test_fdk_operator_leaves_single_row_input_alone(marked_phantom):
    # A single detector row moves into a C-contiguous view without a copy;
    # FDK filters its working copy in place, so it must be a real copy.
    g = ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U, 1)
    tilt = to_tomviz(marked_phantom.project(g))
    ds = make_dataset(tilt.copy(order='F'), OP_ANGLES)
    run_fdk(ds, volume_size_xy=40, volume_size_axial=1, voxel_size=0.5)
    np.testing.assert_array_equal(ds.active_scalars, tilt)


def test_fdk_operator_defaults_match_the_description():
    # The GUI fills in the JSON defaults; the script's own defaults are
    # what scripts and older states get. They must agree.
    spec = json.loads((OPERATOR_PATH / 'Recon_ConeBeam_FDK.json')
                      .read_text())
    operator = load_operator_class(load_operator_module('Recon_ConeBeam_FDK'))
    defaults = {k: v.default for k, v in
                inspect.signature(operator.transform).parameters.items()}
    for p in spec['parameters']:
        value = p.get('default')
        if p['type'] == 'enumeration':
            value = list(p['options'][value].values())[0]
        if value is not None:
            assert defaults[p['name']] == value, p['name']
