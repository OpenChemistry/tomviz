from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest
import scipy.ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def lt() -> ModuleType:
    return load_operator_module('LocalThickness')


def shapes() -> dict[str, tuple[np.ndarray, float]]:
    """A plate, a rod with a rounded end and a ball, and their
    thicknesses in voxels."""
    z, y, x = np.mgrid[:40, :40, :40]
    rod = (y - 20) ** 2 + (x - 20) ** 2
    return {
        'plate': (np.abs(z - 20) < 5, 10.0),  # 9 voxels: rounds up
        'rod': ((rod < 36) & (z > 5) | (rod + (z - 6) ** 2 < 36), 12.0),
        'ball': ((z - 20) ** 2 + rod < 15 ** 2, 30.0),
    }


def by_definition(mask: np.ndarray) -> np.ndarray:
    """The diameter of the largest ball holding each voxel, one voxel at a
    time."""
    d2 = np.rint(scipy.ndimage.distance_transform_edt(mask) ** 2)
    centers, k = np.argwhere(mask), d2[mask]
    out = np.zeros(mask.shape)
    for p in np.argwhere(mask):
        out[tuple(p)] = 2 * np.sqrt(k[((centers - p) ** 2).sum(1) < k].max())
    return out


@pytest.mark.parametrize('name', ['plate', 'rod', 'ball'])
def test_shapes(lt: ModuleType, name: str) -> None:
    mask, thickness = shapes()[name]
    got = lt.local_thickness(mask)
    assert got.dtype == np.float32
    assert np.all(got[~mask] == 0)
    np.testing.assert_allclose(got[mask], thickness)


def test_matches_the_definition(lt: ModuleType) -> None:
    rng = np.random.default_rng(0)
    for sigma in (1.5, 3.0):
        f = scipy.ndimage.gaussian_filter(rng.random((22, 26, 20)), sigma)
        mask = f > np.median(f)
        mask[:, :, :2] = True  # touching the edges of the array
        mask[-2:] = True
        np.testing.assert_allclose(lt.local_thickness(mask),
                                   by_definition(mask), rtol=1e-6)


def test_only_the_largest_balls_are_painted(lt: ModuleType) -> None:
    """Balls inside a neighbour's ball are dropped: a plate keeps its
    middle plane, a ball a few percent of its voxels."""
    def ridge(mask: np.ndarray) -> np.ndarray:
        d2 = np.rint(scipy.ndimage.distance_transform_edt(mask) ** 2)
        d2 = d2.astype(np.int32)
        return lt._ridge(d2, *lt._lattice(int(d2.max())))

    plate = shapes()['plate'][0]
    middle = np.zeros_like(plate)
    middle[20] = True
    np.testing.assert_array_equal(ridge(plate), middle)
    ball = shapes()['ball'][0]
    assert ridge(ball).sum() < 0.05 * ball.sum()


def test_exact_squared_distances(lt: ModuleType) -> None:
    f = scipy.ndimage.gaussian_filter(
        np.random.default_rng(2).random((30, 20, 25)), 2)
    mask = f > np.median(f)
    expected = np.rint(scipy.ndimage.distance_transform_edt(mask) ** 2)
    np.testing.assert_array_equal(lt._squared_distances(mask), expected)


def test_progress_stop_and_limits(lt: ModuleType,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    mask = shapes()['ball'][0]
    seen: list[float] = []
    lt.local_thickness(mask, progress=seen.append)
    assert seen == sorted(seen) and seen[-1] == pytest.approx(1.0)
    # Stopped at once: before painting starts.
    seen.clear()
    assert lt.local_thickness(mask, progress=seen.append,
                              should_stop=lambda: True) is None
    assert max(seen) < 0.1
    # Stopped while painting, after some of the balls.
    monkeypatch.setattr(lt, 'CHUNK', 1)
    calls: list[int] = []

    def later() -> bool:
        calls.append(1)
        return len(calls) > 30

    assert lt.local_thickness(mask, should_stop=later) is None
    monkeypatch.undo()

    assert not lt.local_thickness(np.zeros((4, 5, 6), bool)).any()
    with pytest.raises(ValueError, match='No voxel lies outside'):
        lt.local_thickness(np.ones((4, 5, 6), bool))
    with pytest.raises(ValueError, match='3D'):
        lt.local_thickness(np.ones((4, 5), bool))
    monkeypatch.setattr(lt, 'MAX_RADIUS', 10)
    with pytest.raises(lt.TooMuchWork, match='30 voxels thick'):
        lt.local_thickness(mask)
    monkeypatch.setattr(lt, 'MAX_WRITES', 1000)
    with pytest.raises(lt.TooMuchWork, match='Crop the volume'):
        lt.local_thickness(shapes()['plate'][0])


def test_operator(lt: ModuleType) -> None:
    ball, thickness = shapes()['ball']
    # A thin plate beside the ball: 3 voxels thick, measured 4.
    plate = np.zeros_like(ball)
    plate[1:4] = True
    mask = ball | plate
    expected = np.where(ball, 0.5 * thickness, 0.5 * 4.0)[mask]
    # Grey shapes on a noisy background, voxels 0.5 wide.
    noise = np.random.default_rng(1).uniform(0, 0.4, mask.shape)
    ds = Dataset({'scalars': np.asfortranarray(np.where(mask, 1.0, noise))})
    ds.spacing = [0.5, 0.5, 0.5]
    op = load_operator_class(lt)
    with patch('tomviz.utils.make_spreadsheet',
               side_effect=lambda columns, data: (columns, data)):
        out = op.transform(ds)
    child = out['thickness_map'].active_scalars
    np.testing.assert_allclose(child[mask], expected)
    assert np.all(child[~mask] == 0)
    columns, data = out['thickness']
    assert columns[0] == 'Mean Thickness'
    np.testing.assert_allclose(
        data, [[expected.mean(), expected.std(), 15.0]], rtol=1e-6)

    # The pores: everything outside the shapes.
    with patch('tomviz.utils.make_spreadsheet'):
        pores = op.transform(ds, phase='below')['thickness_map']
    np.testing.assert_array_equal(
        pores.active_scalars,
        0.5 * lt.local_thickness(~mask))

    # Values at the threshold belong to the structure, not the pores.
    with patch('tomviz.utils.make_spreadsheet'):
        np.testing.assert_array_equal(
            op.transform(ds, threshold=1.0)['thickness_map'].active_scalars,
            child)
        np.testing.assert_array_equal(
            op.transform(ds, threshold=1.0,
                         phase='below')['thickness_map'].active_scalars,
            pores.active_scalars)

    ds.spacing = [0.5, 0.5, 1.0]
    with pytest.raises(RuntimeError, match='cubic voxels'):
        op.transform(ds)
    ds.spacing = [0.5, 0.5, 0.5]
    with pytest.raises(ValueError, match='phase'):
        op.transform(ds, phase='inside')
    op._operator_wrapper._canceled = True
    assert op.transform(ds) is None
