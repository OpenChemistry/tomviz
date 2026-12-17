"""Tests for cone-beam geometry calibration (tomviz.conebeam.calibration):
recovering a known axis offset and detector tilt from simulated
projections."""

from unittest.mock import patch

import numpy as np
import pytest

from tomviz.projectors import ConeGeometry
from tomviz.conebeam import calibration

from tomviz_pipeline.dataset import LegacyDataset as Dataset

from ellipsoid_phantom import EllipsoidPhantom
from utils import load_operator_class, load_operator_module

SOD, SDD, PITCH = 100.0, 200.0, 0.4
ANGLES = np.arange(0, 360, 4.0)
TRUE = dict(offset_u=2.3, tilt=1.2)


def balls() -> EllipsoidPhantom:
    """Small balls spread through the field of view: their edges move
    when the offset or the tilt is wrong."""
    rng = np.random.default_rng(1)
    n = 40
    r = 5.0 * np.sqrt(rng.uniform(0, 1, n))
    phi = rng.uniform(0, 2 * np.pi, n)
    rad = rng.uniform(0.3, 0.7, n)
    return EllipsoidPhantom(np.column_stack([
        rng.uniform(0.5, 1.5, n), rad, rad, rad, r * np.cos(phi),
        r * np.sin(phi), rng.uniform(-3.5, 3.5, n), np.zeros(n)]))


@pytest.fixture(scope='module')
def scan() -> np.ndarray:
    g = ConeGeometry.circular(ANGLES, SOD, SDD, PITCH, PITCH, 64, 48, **TRUE)
    return balls().project(g).astype(np.float32)


def test_tilt_turns_the_detector_in_its_plane() -> None:
    level = ConeGeometry.circular(ANGLES, SOD, SDD, 0.5, 0.5, 8, 6)
    g = ConeGeometry.circular(ANGLES, SOD, SDD, 0.5, 0.5, 8, 6, tilt=30.0)
    assert np.allclose(np.cross(g.det_u, g.det_v),
                       np.cross(level.det_u, level.det_v))
    cos = np.einsum('ij,ij->i', g.det_u, level.det_u) / 0.25
    sin = np.einsum('ij,ij->i', g.det_u, level.det_v) / 0.25
    assert np.allclose(cos, np.cos(np.radians(30)))
    assert np.allclose(sin, np.sin(np.radians(30)))  # rows turn towards v
    # The axis still projects to the same pixel.
    h = g.projection_matrices() @ np.array([0.0, 0.0, 0.0, 1.0])
    assert np.allclose(h[:, :2] / h[:, 2:], [3.5, 2.5])


@pytest.mark.parametrize('n', [64, 65, 67])
def test_binned_offset_hits_the_same_point(n: int) -> None:
    angles, b, off = [0.0], 3, 1.7
    full = ConeGeometry.circular(angles, SOD, SDD, 0.5, 0.5, n, 4,
                                 offset_u=off)
    binned = ConeGeometry.circular(
        angles, SOD, SDD, 1.5, 0.5, n // b, 4,
        offset_u=calibration._binned_offset(off, n, b))
    point = np.array([0.0, 2.0, 0.0, 1.0])
    u_full = (full.projection_matrices() @ point)[0]
    u_bin = (binned.projection_matrices() @ point)[0]
    # Bin k covers pixels b k to b k + b - 1, centred at b k + (b - 1) / 2.
    assert u_full[0] / u_full[2] == pytest.approx(
        b * u_bin[0] / u_bin[2] + (b - 1) / 2)


def test_binning_fitting_one_parameter_and_the_edge(
        scan: np.ndarray) -> None:
    kw = dict(tilt=TRUE['tilt'], fit=['offset_u'], binning=2, threads=1,
              backend='cpu')
    res = calibration.calibrate(scan, ANGLES, SOD, SDD, PITCH, PITCH,
                                offset_range=6.0, **kw)
    assert abs(res['offset_u'] - TRUE['offset_u']) < 0.3
    assert res['tilt'] == TRUE['tilt']
    assert res['sharpness'] > res['start_sharpness']
    assert res['at_edge'] == []
    # The true offset lies beyond a 1 pixel search: say so.
    logs: list[str] = []
    res = calibration.calibrate(scan, ANGLES, SOD, SDD, PITCH, PITCH,
                                offset_range=1.0, log=logs.append, **kw)
    assert res['at_edge'] == ['offset_u']
    assert any('edge of its search range' in m for m in logs)


def test_stop_and_bad_input(scan: np.ndarray) -> None:
    calls: list[int] = []

    def stop() -> bool:
        calls.append(1)
        return len(calls) > 3

    assert calibration.calibrate(scan, ANGLES, SOD, SDD, PITCH, PITCH,
                                 threads=2, backend='cpu',
                                 should_stop=stop) is None
    with pytest.raises(ValueError, match='Cannot fit'):
        calibration.calibrate(scan, ANGLES, SOD, SDD, PITCH, PITCH,
                              fit=['offset_v'])
    with pytest.raises(ValueError, match='one'):
        calibration.calibrate(scan[1:], ANGLES, SOD, SDD, PITCH, PITCH)


def test_operator() -> None:
    # Its own scan: reversed rotation and a vertical offset, so that
    # dropping either on the way to calibrate() shows; and a start far
    # from the truth, where the entropy search is needed.
    true = dict(offset_u=-2.0, tilt=-1.5)
    g = ConeGeometry.circular(ANGLES, SOD, SDD, PITCH, PITCH, 64, 48,
                              offset_v=-4.0, clockwise=True, **true)
    stack = balls().project(g).astype(np.float32)
    tilt = np.asfortranarray(np.moveaxis(stack, 0, 2))  # Tomviz (v, u, n)
    ds = Dataset({'scalars': tilt})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = ANGLES.copy()
    op = load_operator_class(load_operator_module('CalibrateConeBeamGeometry'))
    kw = dict(sod=SOD, sdd=SDD, pixel_size=PITCH, offset_u=3.0, tilt=1.0,
              offset_v=-4.0, clockwise=True, offset_range=8.0,
              tilt_range=4.0, binning=1, max_threads=1, backend='cpu')

    def run(**more: object) -> np.ndarray:
        with patch('tomviz.utils.make_spreadsheet',
                   lambda names, table: table.copy()):
            return op.transform(ds, **{**kw, **more})['geometry']

    table = run()
    assert table.shape == (1, 2)
    assert table[0, 0] == pytest.approx(true['offset_u'], abs=0.2)
    assert table[0, 1] == pytest.approx(true['tilt'], abs=0.2)
    assert op.progress.value == 100
    assert f'{table[0, 1]:.3f} degrees' in op.progress.message
    assert np.array_equal(ds.active_scalars, tilt)  # data left alone

    # The starting tilt is passed on and kept when only the offset is found
    table = run(fit='offset_u', binning=2, tilt=true['tilt'])
    assert table[0, 1] == true['tilt']

    op._operator_wrapper._canceled = True
    assert op.transform(ds, **kw) is None
    op._operator_wrapper._canceled = False
    with pytest.raises(RuntimeError, match='fit'):
        op.transform(ds, **{**kw, 'fit': 'tilt'})
    ds.tilt_angles = ANGLES[:-1]
    with pytest.raises(RuntimeError, match='tilt angle'):
        op.transform(ds, **kw)
