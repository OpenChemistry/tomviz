from types import ModuleType

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def rw() -> ModuleType:
    return load_operator_module('RandomWalker')


def noisy(shape: tuple[int, int, int],
          seed: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """Blobs and their noisy image, scaled to 0 to 1."""
    rng = np.random.default_rng(seed)
    clean = ndimage.gaussian_filter(rng.random(shape), 3)
    clean = clean > clean.mean()
    v = clean + rng.normal(0, 0.35, shape)
    return clean, (v - v.min()) / (v.max() - v.min())


def test_against_scikit_image(rw: ModuleType) -> None:
    segmentation = pytest.importorskip('skimage.segmentation')
    clean, v = noisy((24, 30, 20))
    background, objects = v < 0.3, v > 0.7
    labels = np.where(objects, 2, np.where(background, 1, 0))
    for order, spacing in (('C', (1.0, 1.0, 1.0)), ('F', (1.0, 2.0, 0.5))):
        p = rw.random_walker(np.asarray(v, order=order), background,
                             objects, 130, spacing, threads=3)
        expected = segmentation.random_walker(
            v, labels, beta=130, mode='cg_j', tol=1e-8, spacing=spacing,
            return_full_prob=True)[1]
        np.testing.assert_allclose(p, expected, atol=5e-3)
        # The same labels, but where it is a close call
        sure = abs(expected - 0.5) > 0.01
        np.testing.assert_array_equal((p > 0.5)[sure], (expected > 0.5)[sure])
    # Better than the best single threshold (0.923)
    assert ((p > 0.5) == clean).mean() > 0.96


def test_solver(rw: ModuleType) -> None:
    _, v = noisy((20, 16, 12), seed=1)
    background, objects = v < 0.3, v > 0.7
    p = rw.random_walker(v, background, objects, threads=4)
    assert p.dtype == np.float32 and 0 <= p.min() and p.max() <= 1
    assert (p[objects] == 1).all() and (p[background] == 0).all()
    # One seed of each kind: the probability falls from one to the other
    flat = np.zeros((9, 5, 5))
    seed = np.zeros(flat.shape, dtype=bool)
    left, right = seed.copy(), seed.copy()
    left[0], right[-1] = True, True
    line = rw.random_walker(flat, left, right)[:, 2, 2]
    np.testing.assert_allclose(line, np.arange(9) / 8, atol=1e-4)
    # Weights that underflow keep their floor: the middle voxel is cut off
    # equally from both seeds
    spike = np.array([0.0, 1.0, 0.0]).reshape(3, 1, 1)
    ends = np.zeros(spike.shape, dtype=bool)
    first, last = ends.copy(), ends.copy()
    first[0], last[2] = True, True
    middle = rw.random_walker(spike, first, last, beta=1e4)[1, 0, 0]
    assert middle == pytest.approx(0.5)
    # A strong bond between two floors: the floors still count, next to 1
    plateau = np.array([0.0, 1.0, 1.0, 0.0]).reshape(4, 1, 1)
    first, last = np.zeros((2, 4, 1, 1), dtype=bool)
    first[0], last[3] = True, True
    np.testing.assert_allclose(
        rw.random_walker(plateau, first, last, beta=1e4)[1:3, 0, 0], 0.5,
        atol=1e-5)
    # The same in any units
    np.testing.assert_allclose(
        rw.random_walker(100 * v - 7, background, objects, threads=4), p,
        atol=1e-5)
    # Without seeds of one kind
    none = np.zeros(v.shape, dtype=bool)
    assert not rw.random_walker(v, background, none).any()
    assert (rw.random_walker(v, none, objects) == 1).all()
    with pytest.raises(ValueError, match='both'):
        rw.random_walker(v, background, background)
    calls: list[float] = []
    assert rw.random_walker(v, background, objects, beta=1e4,
                            progress=calls.append,
                            should_stop=lambda: len(calls) > 1) is None
    assert 0 <= min(calls) and max(calls) <= 1
    with pytest.raises(rw.NotConverged, match='beta'):
        rw.random_walker(v, background, objects, max_iterations=2)


def test_operator(rw: ModuleType) -> None:
    clean, v = noisy((20, 24, 16), seed=2)
    v = np.asfortranarray(100 * v, dtype=np.float32)
    v[0, 0, 0] = np.nan
    ds = Dataset({'scalars': v})
    ds.spacing = [1.0, 1.0, 1.0]
    op = load_operator_class(rw)
    out = op.transform(ds, background_threshold=30,
                       object_threshold=70)['label_map'].active_scalars
    assert out.dtype == np.uint8 and out[0, 0, 0] == 0
    assert (out == clean).mean() > 0.95
    # The voxel size counts
    ds.spacing = [1.0, 1.0, 3.0]
    tall = op.transform(ds, background_threshold=30,
                        object_threshold=70)['label_map'].active_scalars
    clipped = np.nan_to_num(np.clip(v, 30, 70), nan=30)
    p = rw.random_walker(clipped, clipped <= 30, clipped >= 70, beta=30,
                         spacing=(1.0, 1.0, 3.0))
    np.testing.assert_array_equal(tall, p > 0.5)
    assert (tall != out).any()
    ds.spacing = [1.0, 1.0, 1.0]
    # An outlier or an infinity changes nothing beyond itself
    for value in (1e6, np.inf):
        hot = v.copy()
        hot[np.unravel_index(np.nanargmax(v), v.shape)] = value
        ds.active_scalars = hot
        np.testing.assert_array_equal(op.transform(
            ds, background_threshold=30,
            object_threshold=70)['label_map'].active_scalars, out)
    # No seeds of one kind (the NaN voxel would seed the background)
    ds.active_scalars = np.nan_to_num(v, nan=50)
    for kwargs, match in (({'object_threshold': 1e3}, 'object threshold'),
                          ({'background_threshold': -1}, 'background')):
        with pytest.raises(RuntimeError, match=match):
            op.transform(ds, **{'background_threshold': 30,
                                'object_threshold': 70, **kwargs})
    ds.active_scalars = v
    # Not a number seeds the background, even below every threshold
    flat = np.full((6, 6, 6), 50, dtype=np.float32)
    flat[0, 0, 0], flat[5, 5, 5] = np.nan, 100
    alone = op.transform(Dataset({'scalars': flat}), background_threshold=10,
                         object_threshold=70)['label_map'].active_scalars
    assert alone[5, 5, 5] == 1 and alone[0, 0, 0] == 0
    # Darker objects: the same on the negated data
    ds.active_scalars = -v
    dark = op.transform(ds, objects='darker', background_threshold=-30,
                        object_threshold=-70)['label_map'].active_scalars
    np.testing.assert_array_equal(dark, out)
    for kwargs, match in (({'background_threshold': 70,
                            'object_threshold': 30}, 'above'),
                          ({'objects': 'grey'}, 'objects'),
                          ({'beta': 0}, 'Beta')):
        with pytest.raises(RuntimeError, match=match):
            op.transform(ds, **kwargs)
    ds.active_scalars = v
    op._operator_wrapper._canceled = True
    assert op.transform(ds, background_threshold=30,
                        object_threshold=70) is None
