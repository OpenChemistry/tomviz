"""Tests for cone-beam FDK reconstruction (tomviz.conebeam) and its
operator, against an ellipsoid phantom with exact projections."""

import inspect
import json
from pathlib import Path

import numpy as np
import pytest

from tomviz.projectors import ConeGeometry, VolumeGeometry
from tomviz.conebeam import fdk
from tomviz.conebeam import filtering
from tomviz.conebeam.operator_support import worker_threads

from tomviz_pipeline.dataset import LegacyDataset as Dataset

from ellipsoid_phantom import SHEPP_LOGAN_3D, EllipsoidPhantom
from utils import OPERATOR_PATH, load_operator_class, load_operator_module

N = 48
SOD, SDD = 200.0, 400.0
PITCH = 0.8
N_U, N_V = 72, 60
FULL = np.arange(0, 360, 1.5)


@pytest.fixture(scope='module')
def phantom() -> EllipsoidPhantom:
    return EllipsoidPhantom.shepp_logan(radius=10.0)


@pytest.fixture(scope='module')
def vol_geom() -> VolumeGeometry:
    return VolumeGeometry((N, N, N), 0.5)


def circular(angles: np.ndarray, **kw) -> ConeGeometry:
    args = dict(sod=SOD, sdd=SDD, pixel_u=PITCH, pixel_v=PITCH,
                n_u=N_U, n_v=N_V)
    args.update(kw)
    return ConeGeometry.circular(angles, **args)


def rmse(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sqrt(np.mean((a - b) ** 2)))


@pytest.mark.parametrize('angles,kw', [
    (FULL, {}),
    (FULL, dict(clockwise=True)),
    (FULL, dict(offset_u=5.3, offset_v=-3.0)),
    (np.random.default_rng(1).permutation(FULL), {}),
    (np.arange(0, 196, 1.0), {}),
    (np.arange(300, 496, 1.0) % 360, {}),
    # The axis 10 columns from the detector's edge, with a frame missing
    (np.delete(FULL, 77), dict(offset_u=26.0)),
    (FULL, dict(offset_u=-26.0)),
], ids=['full', 'clockwise', 'offsets', 'shuffled', 'short', 'short-wrapped',
        'offset-detector', 'offset-detector-other-side'])
def test_fdk_reconstructs_the_phantom(phantom: EllipsoidPhantom,
                                      vol_geom: VolumeGeometry,
                                      angles: np.ndarray, kw: dict) -> None:
    reference = phantom.voxelize(vol_geom, supersample=2)
    g = circular(angles, **kw)
    rec = fdk(phantom.project(g), g, vol_geom, threads=2)
    assert rec.shape == vol_geom.shape and rec.dtype == np.float32
    assert rmse(rec, reference) < 0.045
    body = reference[N // 2] > 0.1
    assert rec[N // 2][body].mean() == pytest.approx(
        reference[N // 2][body].mean(), abs=0.01)


def test_parker_weights_make_rays_count_once() -> None:
    # A ray (beta, gamma) and its conjugate (beta + pi - 2 gamma, -gamma)
    # have weights that sum to one; matched by nearest sampled angle.
    g = circular(np.arange(0, 230, 0.25), sod=120, pixel_u=1.6)
    w = filtering.parker_weights(g)
    assert w.min() >= 0 and w.max() <= 1
    beta = g.angles()
    pu, _ = g.principal_point()
    gamma = np.arctan((np.arange(N_U) - pu[0]) * 1.6 / SDD)
    checked = 0
    for k in range(0, len(beta), 37):
        for iu in range(0, N_U, 7):
            conjugate = beta[k] + np.pi - 2 * gamma[iu]
            kc = int(np.argmin(np.abs(beta - conjugate)))
            if abs(beta[kc] - conjugate) > np.deg2rad(0.13):
                continue
            iu_c = int(np.argmin(np.abs(gamma + gamma[iu])))
            assert w[k, iu] + w[kc, iu_c] == pytest.approx(1.0, abs=0.03)
            checked += 1
    assert checked > 20


def test_offset_detector_weights_make_rays_count_once() -> None:
    w, note = filtering.redundancy_weights(circular(FULL, offset_u=26.0))
    assert 'offset detector' in note
    # The axis projects onto column 61.5: columns 52..71 mirror each
    # other (column iu and 123 - iu), the rest are measured once.
    np.testing.assert_allclose(w[:, :52], 1.0)
    mirror = 123 - np.arange(52, 72)
    np.testing.assert_allclose(w[:, 52:72] + w[:, mirror], 1.0)


# -- the operator ---------------------------------------------------------

OP_ANGLES = np.arange(0, 360, 2.0)
OP_N_U, OP_N_V = 64, 56


@pytest.fixture(scope='module')
def marked_phantom() -> EllipsoidPhantom:
    # Shepp-Logan is almost mirror-symmetric, so add a blob off every axis
    # to make a mirrored or transposed reconstruction clearly wrong.
    marker = [0.6, 0.15, 0.15, 0.15, 0.45, 0.35, 0.3, 0.0]
    return EllipsoidPhantom(np.vstack([SHEPP_LOGAN_3D, marker]), radius=9.0)


@pytest.fixture(scope='module')
def op_geometry() -> ConeGeometry:
    return ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U,
                                 OP_N_V)


@pytest.fixture(scope='module')
def reference(marked_phantom: EllipsoidPhantom) -> np.ndarray:
    """The marked phantom in Tomviz's (x along the axis, y, z) order."""
    ref = marked_phantom.voxelize(VolumeGeometry((36, 40, 40), 0.5),
                                  supersample=2)
    return ref.transpose(0, 2, 1)


def make_dataset(stack: np.ndarray, angles: np.ndarray | None = None
                 ) -> Dataset:
    """(n, v, u) projections as a Tomviz tilt series (v, u, n)."""
    tilt = np.asfortranarray(np.moveaxis(stack, 0, 2).astype(np.float32))
    ds = Dataset({'scalars': tilt})
    ds.spacing = [1.0, 1.0, 1.0]
    if angles is not None:
        ds.tilt_angles = np.asarray(angles, dtype=np.float64)
    return ds


def run_fdk(dataset: Dataset, **kw) -> dict[str, Dataset] | None:
    operator = load_operator_class(load_operator_module('Recon_ConeBeam_FDK'))
    args = dict(sod=SOD, sdd=SDD, pixel_size=PITCH, volume_size_xy=40,
                volume_size_axial=36, voxel_size=0.5, max_threads=2)
    args.update(kw)
    return operator.transform(dataset, **args)


def test_fdk_operator_orientation(marked_phantom: EllipsoidPhantom,
                                  reference: np.ndarray) -> None:
    # Detector offsets and tilt too, so a sign error in passing them on
    # shows
    g = ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U,
                              OP_N_V, offset_u=2.0, offset_v=-3.0, tilt=4.0)
    stack = marked_phantom.project(g)
    ds = make_dataset(stack, OP_ANGLES)
    recon = run_fdk(ds, offset_u=2.0, offset_v=-3.0, tilt=4.0)[
        'reconstruction']
    vol = recon.active_scalars
    assert vol.shape == (36, 40, 40)
    assert list(recon.spacing) == pytest.approx([0.5, 0.5, 0.5])
    assert rmse(vol, reference) < 0.045
    direct = fdk(stack.astype(np.float32), g,
                 VolumeGeometry((36, 40, 40), 0.5), threads=2)
    assert np.allclose(vol, direct.transpose(0, 2, 1), atol=1e-5)

    # The marker must be where it belongs, not at any of its mirror
    # images. World (x, y, z) is tomviz (y, z, x).
    mx, my, mz = 0.45 * 9.0, 0.35 * 9.0, 0.3 * 9.0

    def at(wx: float, wy: float, wz: float) -> float:
        i = [int(round(c / 0.5 + (n - 1) / 2))
             for c, n in zip((wz, wx, wy), vol.shape)]
        return vol[i[0] - 1:i[0] + 2, i[1] - 1:i[1] + 2,
                   i[2] - 1:i[2] + 2].mean()

    here = at(mx, my, mz)
    assert here > 0.5
    for sx, sy, sz in [(-1, 1, 1), (1, -1, 1), (1, 1, -1)]:
        assert at(sx * mx, sy * my, sz * mz) < here - 0.4
    assert at(my, mx, mz) < here - 0.4


def test_fdk_operator_geometry_file(tmp_path: Path,
                                    marked_phantom: EllipsoidPhantom,
                                    op_geometry: ConeGeometry,
                                    reference: np.ndarray) -> None:
    g = op_geometry
    vecs = np.concatenate([g.source, g.det_center, g.det_u, g.det_v], axis=1)
    path = tmp_path / 'scan.geom'
    np.savetxt(path, vecs)
    ds = make_dataset(marked_phantom.project(g))  # no angles needed
    vol = run_fdk(ds, geometry_source='file', geometry_file=str(path))[
        'reconstruction'].active_scalars
    assert rmse(vol, reference) < 0.045

    np.savetxt(path, vecs[:-1])
    with pytest.raises(RuntimeError, match='rows'):
        run_fdk(ds, geometry_source='file', geometry_file=str(path))


def test_fdk_operator_refuses_a_volume_too_big_for_memory() -> None:
    ds = make_dataset(np.zeros((len(OP_ANGLES), OP_N_V, OP_N_U)), OP_ANGLES)
    with pytest.raises(RuntimeError, match='choose a smaller volume'):
        run_fdk(ds, volume_size_xy=16384, volume_size_axial=16384)


def test_fdk_operator_leaves_single_row_input_alone(
        marked_phantom: EllipsoidPhantom) -> None:
    # One detector row moves into a C-contiguous view without a copy, and
    # FDK filters its working copy in place: it must be a real copy.
    g = ConeGeometry.circular(OP_ANGLES, SOD, SDD, PITCH, PITCH, OP_N_U, 1)
    ds = make_dataset(marked_phantom.project(g), OP_ANGLES)
    before = ds.active_scalars.copy()
    run_fdk(ds, volume_size_axial=1)
    np.testing.assert_array_equal(ds.active_scalars, before)


def test_fdk_stops_when_asked(phantom: EllipsoidPhantom,
                              vol_geom: VolumeGeometry) -> None:
    g = circular(np.arange(0, 360, 6.0))
    assert fdk(phantom.project(g), g, vol_geom,
               should_stop=lambda: True) is None


def test_worker_threads_stay_within_the_limit() -> None:
    assert worker_threads(1) == 1
    assert 1 <= worker_threads(8) <= 8


def test_fdk_operator_defaults_match_the_description() -> None:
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
