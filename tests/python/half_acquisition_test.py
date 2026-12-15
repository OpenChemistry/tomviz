"""Stitching a 360 degree half-acquisition scan: a sample wider than the
detector, projected exactly on a wide virtual detector, then cut to what a
detector with the axis near one edge sees. Stitching must give back the
full-width 180 degree projections."""

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset

ROWS = 3
R = 120                    # full sample half-width on the virtual detector
DISCS = [(30.0, -10.0, 70.0, 1.0), (-60.0, 40.0, 25.0, 2.0),
         (85.0, 20.0, 20.0, 1.5)]


def projections(angles_deg, width, axis):
    """Exact, pixel-integrated parallel projections on a detector of
    `width` pixels with the axis at pixel position `axis`."""
    sub = (np.arange(8) + 0.5) / 8 - 0.5
    s = np.arange(width)[:, None] + sub[None, :] - axis
    out = np.zeros((ROWS, width, len(angles_deg)))
    for k, a in enumerate(np.radians(angles_deg)):
        p = np.zeros(width)
        for x0, y0, r, rho in DISCS:
            s0 = x0 * np.cos(a) + y0 * np.sin(a)
            p += rho * (2 * np.sqrt(np.clip(r ** 2 - (s - s0) ** 2, 0,
                                            None))).mean(axis=1)
        out[:, :, k] = p
    return out


@pytest.fixture(scope='module')
def module():
    return load_operator_module('StitchHalfAcquisition')


@pytest.mark.parametrize('side', ['right', 'left'])
def test_stitch_recovers_the_full_projections(module, side):
    angles = np.arange(0, 360, 2.0)
    full = projections(angles, 2 * R + 1, R)       # axis in the middle
    overlap = 30
    n = R + 1 + overlap                             # detector width
    if side == 'right':      # axis 30 px from the right edge
        half = full[:, :n]
        axis_offset = R - (n - 1) / 2
    else:                    # axis 30 px from the left edge
        half = full[:, -n:]
        axis_offset = (n - 1) / 2 - overlap
        axis_offset = -axis_offset
    out, new_angles = module.stitch(half, angles, axis_offset)
    assert out.shape == (ROWS, 2 * R + 1, len(angles) // 2)
    np.testing.assert_allclose(new_angles, angles[angles < 180])
    expected = full[:, :, angles < 180]
    np.testing.assert_allclose(out, expected, atol=1e-4 * full.max())


def test_finds_the_axis(module):
    angles = np.arange(0, 360, 2.0)
    full = projections(angles, 2 * R + 1, R + 0.4)
    n = R + 1 + 40
    half = np.asfortranarray(full[:, :n])
    true = (R + 0.4) - (n - 1) / 2
    found, agreement = module.find_axis(half, module.opposite_pairs(angles))
    assert found == pytest.approx(true, abs=0.05)
    assert agreement > 0.99


@pytest.mark.parametrize('fraction', [0.25, 0.5])
def test_stitch_with_a_fractional_axis(module, fraction):
    # The output is resampled with linear interpolation: measured 1.7 %
    # and 2.3 % of the peak at most on these sharp-edged discs, at their
    # edges, and far less on average.
    angles = np.arange(0, 360, 2.0)
    n = R + 1 + 30
    axis = R + fraction
    half = projections(angles, n, axis)
    full = projections(angles[angles < 180], 2 * R + 1, R)
    out, _ = module.stitch(half, angles, axis - (n - 1) / 2)
    err = np.abs(out - full)
    assert err.max() < 0.03 * full.max()
    assert err.mean() < 0.002 * full.max()


def test_blend_ramps_across_the_whole_overlap(module):
    # A partner twice as bright shows the weights: the first projection's
    # weight falls linearly from 1 to 0 across the overlap.
    n, overlap = 50, 10
    axis_offset = (n - 1) / 2 - overlap
    p = np.ones((1, n, 2))
    p[:, :, 1] = 2.0
    out, _ = module.stitch(p, [0.0, 180.0], axis_offset, pairs=[(0, 1)])
    c = int(round((n - 1) / 2 + axis_offset))
    t = np.arange(out.shape[1]) - out.shape[1] // 2
    w = np.clip((overlap - t) / (2 * overlap), 0, 1)
    np.testing.assert_allclose(out[0, :, 0], w * 1 + (1 - w) * 2,
                               atol=1e-6)
    assert c == n - 1 - overlap


def test_operator_end_to_end(module):
    angles = np.arange(0, 360, 2.0)
    full = projections(angles, 2 * R + 1, R)
    n = R + 1 + 30
    ds = Dataset({'scalars': np.asfortranarray(full[:, :n])})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = angles
    load_operator_class(module).transform(ds)        # finds the axis
    assert ds.active_scalars.shape[2] == len(angles) // 2
    assert len(ds.tilt_angles) == len(angles) // 2
    width = ds.active_scalars.shape[1]
    center = full[:, R - width // 2:R + width // 2 + 1, angles < 180]
    np.testing.assert_allclose(ds.active_scalars, center,
                               atol=2e-3 * full.max())


@pytest.mark.parametrize('stop', [180, 182])
def test_refuses_a_180_degree_scan(module, stop):
    # With both ends (0 and 180), a 180 degree scan has one pair
    angles = np.arange(0, stop, 2.0)
    with pytest.raises(RuntimeError, match='360 degree scan'):
        module.stitch(projections(angles, 100, 70), angles, 20.5)


@pytest.mark.parametrize('offset', [49.0, -55.5, 0.5])
def test_refuses_an_axis_off_the_detector(module, offset):
    angles = np.arange(0, 360, 2.0)
    with pytest.raises(RuntimeError, match='axis'):
        module.stitch(projections(angles, 100, 70), angles, offset)


def test_operator_stitches_every_array_alike(module):
    angles = np.arange(0, 360, 4.0)
    full = projections(angles, 2 * R + 1, R + 0.3)
    n = R + 1 + 30
    ds = Dataset({'one': np.asfortranarray(full[:, :n]),
                  'two': np.asfortranarray(2 * full[:, :n] + 1)})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = angles
    load_operator_class(module).transform(ds)
    one, two = ds.scalars('one'), ds.scalars('two')
    assert one.shape == two.shape
    np.testing.assert_allclose(two, 2 * one + 1, rtol=1e-5, atol=1e-4)


def test_operator_cancels(module):
    angles = np.arange(0, 360, 4.0)
    data = projections(angles, R + 31, R)
    ds = Dataset({'scalars': np.asfortranarray(data)})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = angles
    operator = load_operator_class(module)
    # What a cancel request from the pipeline runtime sets
    operator._operator_wrapper._canceled = True
    operator.transform(ds, axis_offset=R - (R + 30) / 2)
    np.testing.assert_array_equal(ds.active_scalars, data)
