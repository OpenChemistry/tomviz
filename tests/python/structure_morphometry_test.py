from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def sm() -> ModuleType:
    return load_operator_module('StructureMorphometry')


def ball(n: int, center: tuple[float, float, float],
         radius: float) -> np.ndarray:
    x, y, z = np.meshgrid(*[np.arange(n)] * 3, indexing='ij')
    return ((x - center[0]) ** 2 + (y - center[1]) ** 2 +
            (z - center[2]) ** 2) <= radius ** 2


def contribution(sm: ModuleType, mask: np.ndarray) -> float:
    return sm.euler(mask) - sm.edge_correction(mask)


def test_euler(sm: ModuleType) -> None:
    solid = ball(30, (15, 15, 15), 10)
    assert sm.euler(solid) == 1
    assert sm.euler(solid & ~ball(30, (15, 15, 15), 7)) == 2  # a shell
    ring = ball(30, (15, 15, 15), 10) & ~ball(30, (15, 15, 15), 7)
    ring[:, :, :13] = ring[:, :, 18:] = False
    ring[12:19, 12:19] = False
    assert sm.euler(ring) == 0  # a torus
    # Touching at a corner only: one object
    corner = np.zeros((4, 4, 4), dtype=bool)
    corner[1, 1, 1] = corner[2, 2, 2] = True
    assert sm.euler(corner) == 1
    measure = pytest.importorskip('skimage.measure')
    rng = np.random.default_rng(0)
    for _ in range(20):
        m = rng.random(tuple(rng.integers(1, 9, 3))) < 0.5
        assert sm.euler(m) == measure.euler_number(m, connectivity=3)


def test_contribution(sm: ModuleType) -> None:
    # A ball counts 1 inside the volume, and a half, a quarter or an
    # eighth when a face, an edge or a corner cuts it through its centre
    for center, share in (((15, 15, 15), 1), ((0, 15, 15), 1 / 2),
                          ((15, 29, 29), 1 / 4), ((0, 0, 0), 1 / 8),
                          ((29, 0, 29), 1 / 8)):
        assert contribution(sm, ball(30, center, 8)) == share
    # A cubic lattice of rods, cut through the rods: -2 per cell
    period, cells = 10, 3
    on = (np.arange(period * cells) + 3) % period < 2
    every = np.ones(on.size, dtype=bool)
    lattice = np.zeros((on.size,) * 3, dtype=bool)
    for axes in ((every, on, on), (on, every, on), (on, on, every)):
        lattice[np.ix_(*axes)] = True
    assert contribution(sm, lattice) == -2 * cells ** 3
    # Filling the volume: nothing
    assert contribution(sm, np.ones((5, 6, 7), dtype=bool)) == 0


def test_surface(sm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    solid = ball(50, (24.5, 24.5, 24.5), 15)
    area = sm.surface(solid)
    assert 1 < area / (4 * np.pi * 15 ** 2) < 1.1
    assert sm.surface(solid, (2.0, 2.0, 2.0)) == pytest.approx(4 * area)
    monkeypatch.setattr(sm, 'SLAB', 3)
    assert sm.surface(solid) == pytest.approx(area)
    # Full slabs have no surface
    deep = np.zeros((6, 6, 12), dtype=bool)
    deep[:, :, :8] = True
    assert sm.surface(deep) == pytest.approx(25)
    # The same as meshing the whole volume, with any voxel size
    measure = pytest.importorskip('skimage.measure')
    blobs = ndimage.gaussian_filter(
        np.random.default_rng(2).random((20, 16, 12)), 1.5) > 0.5
    verts, faces, _, _ = measure.marching_cubes(
        blobs.astype(np.float32), 0.5, spacing=(0.5, 1.0, 2.0))
    assert sm.surface(blobs, (0.5, 1.0, 2.0)) == pytest.approx(
        measure.mesh_surface_area(verts, faces), rel=1e-6)
    # The faces where the volume cuts the objects do not count
    assert sm.surface(np.ones((5, 5, 5), dtype=bool)) == 0
    half = np.zeros((6, 6, 6), dtype=bool)
    half[:3] = True
    # Between the voxel centres: 5 by 5
    assert sm.surface(half) == pytest.approx(25)


def test_operator(sm: ModuleType) -> None:
    rng = np.random.default_rng(1)
    foam = ndimage.gaussian_filter(rng.random((30, 24, 20)), 2)
    volume = np.asfortranarray(foam, dtype=np.float32)
    volume[0, 0, 0] = np.nan
    ds = Dataset({'scalars': volume})
    ds.spacing = [0.5, 0.5, 2.0]
    op = load_operator_class(sm)
    with patch('tomviz.utils.make_spreadsheet',
               side_effect=lambda columns, data: (columns, data)):
        threshold = float(np.nanmedian(volume))
        columns, table = op.transform(ds, threshold=threshold)['morphometry']
        row = dict(zip(columns, table[0]))
        mask = volume >= threshold
        assert row['Total Volume'] == pytest.approx(volume.size * 0.5)
        assert row['Volume Fraction'] == pytest.approx(mask.mean())
        assert row['Object Surface'] == pytest.approx(
            sm.surface(mask, (0.5, 0.5, 2.0)))
        assert row['Surface to Volume'] == pytest.approx(
            row['Object Surface'] / row['Object Volume'])
        assert row['Euler Characteristic'] == sm.euler(mask)
        assert row['Connectivity'] == pytest.approx(
            1 - contribution(sm, mask))
        assert row['Connectivity Density'] == pytest.approx(
            row['Connectivity'] / row['Total Volume'])
        _, table = op.transform(ds, threshold=threshold,
                                phase='below')['morphometry']
        below = (volume < threshold).mean()
        assert table[0, 2] == pytest.approx(below)
        assert table[0, 2] + row['Volume Fraction'] < 1  # NaN in neither
        empty = sm.morphometry(np.zeros((4, 4, 4), dtype=bool))
        assert np.isnan(empty['Connectivity'])
        assert empty['Volume Fraction'] == 0
    with pytest.raises(RuntimeError, match='phase'):
        op.transform(ds, phase='pores')
    with pytest.raises(RuntimeError, match='2 voxels'):
        op.transform(Dataset({'scalars': np.ones((8, 8, 1))}))
