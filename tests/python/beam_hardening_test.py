from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest

from ellipsoid_phantom import EllipsoidPhantom
from utils import load_operator_class, load_operator_module

from tomviz.projectors import ConeGeometry
from tomviz_pipeline.dataset import LegacyDataset as Dataset

# An 80 kVp-like spectrum and aluminium-like attenuation, per mm
ENERGIES = np.arange(20, 81, 4.0)
SPECTRUM = ENERGIES * (80 - ENERGIES) * np.exp(-90 / ENERGIES ** 1.5)
SPECTRUM /= SPECTRUM.sum()
MU = (71100 / ENERGIES ** 3 + 0.406) / 10


@pytest.fixture(scope='module')
def bh() -> ModuleType:
    return load_operator_module('BeamHardeningCorrection')


def geometry(offset_v: float = 0.0) -> ConeGeometry:
    return ConeGeometry.circular(np.arange(180) * 2.0, 200.0, 400.0, 0.4,
                                 0.4, 96, 32, offset_v=offset_v)


def scan(dense: bool = False, offset_v: float = 0.0,
         radius: float = 9.0) -> np.ndarray:
    """Polychromatic projections of an aluminium cylinder 18 mm across
    (2 radius), with a rod a fifth as wide of a denser material in it if
    dense. The field of view is 19.2 mm across."""
    def lengths(rows: list[list[float]]) -> np.ndarray:
        return EllipsoidPhantom(np.array(rows), radius=radius).project(
            geometry(offset_v))

    mu = MU[:, None, None, None]
    attenuation = mu * lengths([[1.0, 1.0, 1.0, 30.0, 0, 0, 0, 0]])
    if dense:
        rod = lengths([[1.0, 0.2, 0.2, 30.0, 0.45, 0.2, 0, 0]])
        attenuation += 3 * mu * rod + 2e4 / ENERGIES[
            :, None, None, None] ** 3 * rod
    return -np.log(np.tensordot(SPECTRUM, np.exp(-attenuation),
                                axes=1)).astype(np.float32)


def cupping(bh: ModuleType, projections: np.ndarray) -> float:
    """Middle of the cylinder's reconstruction over its rim: 1 is flat."""
    _, slab, _ = bh.fit_slab(geometry(), slices=1, size=64)
    image = bh.fdk(np.ascontiguousarray(projections), geometry(), slab)[0]
    n = image.shape[0]
    r = np.hypot(*np.mgrid[:n, :n] - (n - 1) / 2) * slab.voxel_size[1]
    return float(image[r < 2].mean() / image[(r > 7) & (r < 8)].mean())


def test_powers(bh: ModuleType) -> None:
    p = np.array([-1.0, 0.0, 0.5, 2.0], dtype=np.float32)
    np.testing.assert_allclose(bh.powers(p, [0.5, 0.25]),
                               p + 0.5 * p * abs(p) + 0.25 * p ** 3)
    assert bh.increasing([0.1, 0.0], 10.0)
    assert not bh.increasing([-0.1], 10.0)  # slope 1 - 0.2 p


def test_fit_slab_needs_only_the_middle_rows(bh: ModuleType) -> None:
    g = geometry(offset_v=5.0)
    p = scan(offset_v=5.0)
    cropped, slab, rows = bh.fit_slab(g, slices=4, size=48)
    assert slab.shape == (4, 48, 48) and 0 < rows.start < rows.stop < 32
    assert rows.start + rows.stop - 1 > 31  # off the detector's middle
    np.testing.assert_array_equal(
        bh.fdk(np.ascontiguousarray(p[:, rows]), cropped, slab),
        bh.fdk(p, g, slab))


def test_fit_removes_cupping(bh: ModuleType) -> None:
    p = scan()
    assert cupping(bh, p) < 0.93
    for degree, flat in ((2, 0.015), (3, 0.005)):
        seen: list[float] = []
        c, before, after, _ = bh.fit(p, geometry(), degree,
                                  progress=seen.append)
        assert len(c) == degree - 1 and after < before / 5
        assert abs(cupping(bh, bh.powers(p, c)) - 1) < flat
        assert seen == sorted(seen) and seen[-1] == 1.0
    # Photon noise, 5000 photons a pixel without the sample
    rng = np.random.default_rng(0)
    noisy = -np.log(np.maximum(rng.poisson(5e3 * np.exp(-p)), 1) / 5e3)
    noisy = noisy.astype(np.float32)
    clean, *_ = bh.fit(p, geometry())
    c, *_ = bh.fit(noisy, geometry())
    assert c[0] == pytest.approx(clean[0], rel=0.03)


def test_fit_refuses(bh: ModuleType) -> None:
    p = scan()
    assert bh.fit(p, geometry(), should_stop=lambda: True) is None
    with patch.object(bh, 'increasing', return_value=False), \
            pytest.raises(ValueError, match='does not grow'):
        bh.fit(p, geometry())
    with pytest.raises(ValueError, match='Degree'):
        bh.fit(p, geometry(), 4)
    with pytest.raises(ValueError, match='all 0'):
        bh.fit(np.zeros_like(p), geometry())
    noise = np.random.default_rng(0).normal(0, 1e-3, p.shape)
    with pytest.raises(ValueError, match='Too little material'):
        bh.fit(noise.astype(np.float32), geometry())
    with pytest.raises(ValueError, match='NaN'):
        bh.fit(np.where(p > p.max() * 0.99, np.nan, p), geometry())
    with pytest.raises(ValueError, match='field of view'):
        bh.fit(scan(radius=14.0), geometry())
    with patch.object(bh, 'spread', side_effect=[0.01, 0.02]), \
            pytest.raises(ValueError, match='more uniform'):
        bh.fit(p, geometry())
    # The fit is checked over all the projections, not only its rows
    reach = []
    with patch.object(bh, 'increasing',
                      side_effect=lambda c, top: reach.append(top) or True):
        far = p.copy()
        far[:, :3] *= 3  # rows the fit does not reconstruct
        bh.fit(far, geometry())
    assert reach == [pytest.approx(3 * p[:, :3].max())]


def test_a_denser_material_is_left_out(bh: ModuleType) -> None:
    p = scan(dense=True)
    assert cupping(bh, p) < 0.9
    c, before, after, denser = bh.fit(p, geometry())
    assert after < 0.2 * before and 0.03 < denser < 0.1  # the rod: 4 %
    assert abs(cupping(bh, bh.powers(p, c)) - 1) < 0.02


def test_operator(bh: ModuleType,
                  capsys: pytest.CaptureFixture[str]) -> None:
    p = scan()
    op = load_operator_class(bh)

    def dataset() -> Dataset:
        # Tomviz tilt series are (x along the axis, y across it, angle)
        ds = Dataset({'scalars': np.asfortranarray(np.moveaxis(p, 0, 2))})
        ds.tilt_angles = np.arange(180) * 2.0
        return ds

    ds = dataset()
    with patch('tomviz.utils.make_spreadsheet',
               side_effect=lambda columns, data: (columns, data)):
        out = op.transform(ds, mode='manual', coefficient_2=0.1,
                           coefficient_3=0.01)
        np.testing.assert_allclose(
            np.moveaxis(ds.active_scalars, 2, 0),
            bh.powers(p, [0.1, 0.01]), rtol=1e-6)
        assert out['correction'][1][0, :2].tolist() == [0.1, 0.01]

        ds = dataset()
        out = op.transform(ds, sod=200.0, sdd=400.0, pixel_size=0.4)
        c2, c3, before, after, denser = out['correction'][1][0]
        np.testing.assert_allclose(
            np.moveaxis(ds.active_scalars, 2, 0),
            bh.powers(p, [c2]), rtol=1e-6)
        assert c3 == 0 and after < before / 5 and denser == 0

        ds = dataset()
        op._operator_wrapper._canceled = True
        assert op.transform(ds, sod=200.0, sdd=400.0,
                            pixel_size=0.4) is None
        assert op.transform(ds, mode='manual', coefficient_2=0.1) is None
        op._operator_wrapper._canceled = False
        np.testing.assert_array_equal(ds.active_scalars,
                                      dataset().active_scalars)
        with pytest.raises(RuntimeError, match='mode'):
            op.transform(ds, mode='guess')
        with pytest.raises(RuntimeError, match='fall'):
            op.transform(ds, mode='manual', coefficient_2=-0.5)

        # A warning when much of the sample is denser than the material
        p = scan(dense=True)  # the rod: 4 % of the area, measured 6 %
        for limit, warned in ((0.1, False), (0.03, True)):
            with patch.object(bh, 'WARN_DENSER', limit):
                op.transform(dataset(), sod=200.0, sdd=400.0,
                             pixel_size=0.4)
            assert ('extrapolated' in capsys.readouterr().out) == warned
