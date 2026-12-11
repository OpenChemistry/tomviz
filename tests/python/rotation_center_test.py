"""Finding the rotation axis from projections 180 degrees apart (parallel
beam), on exact projections of discs with the axis off center."""

import inspect

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset

N_DET, N_ROWS = 160, 6
# (x, y, radius, density) in pixels, in the plane across the axis.
DISCS = [(10.0, -5.0, 22.0, 1.0), (-30.0, 18.0, 9.0, 2.5),
         (25.0, 30.0, 6.0, 1.5)]


def tilt_series(angles_deg, axis_offset, n_det=N_DET, discs=DISCS):
    """Exact parallel projections: x along the axis (rows), y across it
    (detector), z the angle; the axis projects axis_offset pixels from
    the detector center."""
    # Each detector pixel integrates over its width (16 sub-samples), as
    # a real detector does.
    sub = (np.arange(16) + 0.5) / 16 - 0.5
    s = (np.arange(n_det)[:, None] + sub[None, :] - (n_det - 1) / 2 -
         axis_offset)
    out = np.zeros((N_ROWS, n_det, len(angles_deg)))
    for k, a in enumerate(np.radians(angles_deg)):
        p = np.zeros(n_det)
        for x0, y0, r, rho in discs:
            s0 = x0 * np.cos(a) + y0 * np.sin(a)
            chord = 2 * np.sqrt(np.clip(r ** 2 - (s - s0) ** 2, 0, None))
            p += rho * chord.mean(axis=1)
        out[:, :, k] = p * (1 + 0.05 * np.arange(N_ROWS))[:, None]
    return np.asfortranarray(out)


@pytest.fixture(scope='module')
def module():
    return load_operator_module('AutoTiltAxisShiftAlignment')


@pytest.mark.parametrize('angles', [np.arange(0, 180.5, 1.0),
                                    np.arange(0, 360, 1.5)],
                         ids=['0-180 with both ends', '0-360'])
@pytest.mark.parametrize('offset,tolerance', [
    (7.3, 0.01), (-15.6, 0.01), (30.4, 0.01),
    # The discs reach 45 px from the axis: with the axis 40 px off center
    # part of the object leaves the 160 px detector in some views, and
    # truncated projections are no longer exact mirror images.
    (40.2, 0.15)])
def test_finds_the_axis(module, angles, offset, tolerance):
    found = module.opposite_projection_offset(tilt_series(angles, offset),
                                              angles)
    assert found == pytest.approx(offset, abs=tolerance)


def test_finds_the_axis_in_transmission_and_with_blur(module):
    from scipy import ndimage
    angles = np.arange(0, 180.5, 1.0)
    ts = tilt_series(angles, 7.3)
    blurred = ndimage.gaussian_filter1d(ts, 1.0, axis=1)  # 1 px PSF
    for data in (np.exp(-ts / 40.0), blurred):
        found = module.opposite_projection_offset(data, angles)
        assert found == pytest.approx(7.3, abs=0.01)


@pytest.mark.parametrize('angles,offset,n_det', [
    (np.arange(0, 180.5, 1.0), 7.3, 70),
    (np.arange(0, 180.5, 1.0), -15.6, 80),
    (np.arange(0, 360, 1.5), -15.6, 70),
    (np.arange(0, 360, 1.5), 40.2, 90)])
def test_refuses_an_object_much_wider_than_the_detector(module, angles,
                                                        offset, n_det):
    # The largest disc alone spans 44 px; on these detectors the object
    # leaves the field of view in most views and the correlation peaks
    # far from the axis (7.3 came out as -19.0, -15.6 as +10.7). That must
    # be an error, not a confident wrong shift.
    ts = tilt_series(angles, offset, n_det)
    with pytest.raises(RuntimeError, match='trial reconstructions'):
        module.opposite_projection_offset(ts, angles)


def test_needs_opposite_projections(module):
    angles = np.arange(0, 180, 1.0)  # 180 itself is missing
    with pytest.raises(RuntimeError, match='180 degrees apart'):
        module.opposite_projection_offset(tilt_series(angles, 3.0), angles)


def test_operator_centers_the_axis(module):
    angles = np.arange(0, 180.5, 1.0)
    ds = Dataset({'scalars': tilt_series(angles, 12.4)})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = angles
    load_operator_class(module).transform(ds, method='opposite')
    after = module.opposite_projection_offset(ds.active_scalars, angles)
    # The shift is applied with linear interpolation, which blurs a
    # little; the axis ends up on column n // 2 (0.5 pixel right of the
    # center of an even detector) well within a pixel.
    assert after == pytest.approx(0.5, abs=0.1)


@pytest.mark.parametrize('n_det, offset', [(160, 3.5), (160, -2.5),
                                           (161, 3.0)])
def test_both_methods_give_the_same_shift(module, tmp_path, n_det,
                                          offset):
    # Offsets that put the axis on a whole column, which the trial
    # reconstructions can find exactly; both methods move it to n // 2.
    # Small features: the trial reconstructions' sharpness measure needs
    # them (on the large discs it misses by several pixels).
    angles = np.arange(0, 180.5, 1.0)
    points = [(x, y, 1.5, rho) for x, y, _, rho in DISCS]
    shifts = {}
    for method in ('reconstruction', 'opposite'):
        ds = Dataset({'scalars': tilt_series(angles, offset, n_det,
                                             points)})
        ds.spacing = [1.0, 1.0, 1.0]
        ds.tilt_angles = angles
        saved = tmp_path / f'{method}.npz'
        load_operator_class(module).transform(
            ds, method=method, transforms_save_file=str(saved))
        with np.load(saved) as f:
            shifts[method] = float(f['shift'])
    assert shifts['reconstruction'] == n_det // 2 - (n_det - 1) / 2 - offset
    assert shifts['opposite'] == pytest.approx(shifts['reconstruction'],
                                               abs=0.05)


def test_pairs_jittered_angles(module):
    angles = np.arange(0, 360, 1.5)
    angles = angles + np.random.default_rng(0).uniform(-0.3, 0.3,
                                                       angles.shape)
    found = module.opposite_projection_offset(tilt_series(angles, 7.3),
                                              angles)
    assert found == pytest.approx(7.3, abs=0.05)


def test_keeps_positional_arguments_and_refuses_unknown_methods(module):
    angles = np.arange(0, 180.5, 2.0)
    ds = Dataset({'scalars': tilt_series(angles, 5.0)})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = angles
    operator = load_operator_class(module)
    with pytest.raises(RuntimeError, match="Unknown method 'opposit'"):
        operator.transform(ds, method='opposit')
    # The arguments before method keep their positions
    names = list(inspect.signature(operator.transform_generate).parameters)
    assert names[-1] == 'method' and names[0] == 'dataset'
    names = list(inspect.signature(operator.transform).parameters)
    assert names[:3] == ['dataset', 'transform_source', 'transform_file']
