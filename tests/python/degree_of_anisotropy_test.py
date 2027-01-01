from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def da() -> ModuleType:
    return load_operator_module('DegreeOfAnisotropy')


def grid(n: int) -> list[np.ndarray]:
    return np.meshgrid(*[np.arange(n)] * 3, indexing='ij')


def test_mean_intercept_length(da: ModuleType,
                               monkeypatch: pytest.MonkeyPatch) -> None:
    w = da.directions(50)
    assert np.allclose(np.linalg.norm(w, axis=1), 1)
    assert (w[:, 2] > 0).all()
    # Spread over the half sphere: as many above z = 0.5 as below
    assert (w[:, 2] > 0.5).sum() == 25
    # 4 plates across z, the last one cut by the volume: 7 surfaces over
    # the 31 between the voxel centres, crossed every 31 / 7 / |w_z|
    x, y, z = grid(32)
    plates = (z % 8) >= 4
    mil = da.mean_intercept_length(plates, 50)
    assert mil == pytest.approx(31 / 7 / w[:, 2])
    assert da.mean_intercept_length(plates, 50, (2.0, 2.0, 2.0)) == \
        pytest.approx(2 * mil)
    monkeypatch.setattr(da, 'SLAB', 3)
    assert da.mean_intercept_length(plates, 50) == pytest.approx(mil)
    # Against counting where lines cross the mesh itself
    measure = pytest.importorskip('skimage.measure')
    blobs = ndimage.gaussian_filter(
        np.random.default_rng(0).random((20, 16, 12)), 1.5) > 0.5
    verts, faces, _, _ = measure.marching_cubes(
        blobs.astype(np.float32), 0.5, spacing=(0.5, 1.0, 2.0))
    a, b, c = (verts[faces[:, k]] for k in range(3))
    weighted = np.cross(b - a, c - a) / 2
    volume = 19 * 0.5 * 15 * 1.0 * 11 * 2.0
    expected = volume / np.abs(weighted @ w.T).sum(axis=0)
    assert da.mean_intercept_length(blobs, 50, (0.5, 1.0, 2.0)) == \
        pytest.approx(expected, rel=1e-5)


def test_anisotropy(da: ModuleType,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(1)
    blobs = ndimage.gaussian_filter(rng.random((96,) * 3), 3) > 0.5
    iso = da.anisotropy(blobs)
    assert iso['Degree of Anisotropy'] < 0.1
    # Voxels twice as long along y stretch the structure: DA near
    # 1 - 1 / 2^2, longest along y
    stretched = da.anisotropy(blobs, (1.0, 2.0, 1.0))
    assert stretched['Degree of Anisotropy'] == pytest.approx(0.75, abs=0.03)
    longest = [stretched[f'Longest {a}'] for a in 'XYZ']
    assert longest[1] > 0.99
    assert stretched['Longest MIL'] > stretched['Middle MIL'] > \
        stretched['Shortest MIL']
    # Plates through the volume: the MIL in their plane is unbounded
    x, y, z = grid(40)
    plates = da.anisotropy(z % 10 < 4)
    assert plates['Degree of Anisotropy'] == 1
    assert plates['Longest MIL'] == np.inf
    assert plates['Shortest Z'] == 1
    # Any direction in their plane is longest
    assert np.isnan(plates['Longest X'])
    # Its eigenvalues of 0 come out a rounding error either side of 0
    assert da.anisotropy((x + y) % 10 < 4)['Longest MIL'] == np.inf
    # Normal (1, 2, 0) / sqrt 5: the voxel steps make DA a little under
    # 1 and tilt the fitted normal by about 3 degrees
    plates = da.anisotropy((x + 2 * y) % 12 < 5)
    assert plates['Degree of Anisotropy'] > 0.9999
    shortest = [plates[f'Shortest {a}'] for a in 'XYZ']
    assert shortest == pytest.approx(np.array([1, 2, 0]) / 5 ** 0.5,
                                     abs=0.05)
    # Rods along x: square, so not quite a cylinder, the ellipsoid long
    # but not unbounded
    rods = da.anisotropy((y % 8 < 3) & (z % 8 < 3))
    assert rods['Degree of Anisotropy'] > 0.999
    longest = [rods[f'Longest {a}'] for a in 'XYZ']
    assert longest == pytest.approx([1, 0, 0], abs=1e-3)
    # A direction all but parallel to the plates
    fibonacci = da.directions

    def nearly(count: int = da.DIRECTIONS) -> np.ndarray:
        w = fibonacci(count)
        w[0] = [np.sqrt(1 - 1e-20), 0, 1e-10]
        return w

    monkeypatch.setattr(da, 'directions', nearly)
    da._projections.cache_clear()
    plates = da.anisotropy(z % 10 < 4)
    assert plates['Shortest Z'] == pytest.approx(1)
    monkeypatch.undo()
    da._projections.cache_clear()
    # No surface
    assert np.isnan(da.anisotropy(np.ones((5, 5, 5), dtype=bool))[
        'Degree of Anisotropy'])


def test_operator(da: ModuleType) -> None:
    x, y, z = grid(24)
    volume = np.asfortranarray(((z % 6) < 3) * 2.0, dtype=np.float32)
    volume[0, 0, 0] = np.nan
    ds = Dataset({'scalars': volume})
    ds.spacing = [0.5, 0.5, 0.5]
    op = load_operator_class(da)
    with patch('tomviz.utils.make_spreadsheet',
               side_effect=lambda columns, data: (columns, data)):
        columns, table = op.transform(ds, threshold=2.0)['anisotropy']
        assert columns == da.COLUMNS
        row = dict(zip(columns, table[0]))
        # Cells with the NaN voxel left out
        valid = np.isfinite(volume)
        expected = da.anisotropy(volume >= 2, (0.5, 0.5, 0.5), valid)
        assert row == pytest.approx(expected, nan_ok=True)
        assert row['Shortest Z'] == pytest.approx(1)
        # NaN over part of the volume: the same as cropping it away
        blobs = ndimage.gaussian_filter(
            np.random.default_rng(4).random((40, 36, 30)), 2)
        cut = np.asfortranarray(blobs, dtype=np.float32)
        cut[25:] = np.nan
        ds = Dataset({'scalars': cut})
        _, table = op.transform(ds, threshold=0.5)['anisotropy']
        cropped = da.anisotropy(blobs[:25] >= 0.5)
        assert table[0] == pytest.approx([cropped[c] for c in da.COLUMNS])
    with pytest.raises(RuntimeError, match='2 voxels'):
        op.transform(Dataset({'scalars': np.ones((8, 8, 1))}))
