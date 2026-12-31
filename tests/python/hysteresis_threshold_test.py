from types import ModuleType

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def ht() -> ModuleType:
    return load_operator_module('HysteresisThreshold')


def test_known_answers(ht: ModuleType) -> None:
    v = np.zeros((5, 9, 9))
    v[2, 2, 2] = 10  # strong
    v[2, 2, 3:7] = 5  # weak, joined to it
    v[2, 6, 6] = 5  # weak, alone
    v[2, 3, 7] = 5  # touches the chain along an edge
    v[3, 3, 7] = 5  # touches that one through a face
    v[1, 1, 7] = 5  # touches the chain at a corner only
    faces = ht.hysteresis(v, 5, 10)
    assert faces.sum() == 5 and faces[2, 2, 2:7].all()
    edges = ht.hysteresis(v, 5, 10, connectivity=2)
    assert edges.sum() == 7 and edges[2, 3, 7] and edges[3, 3, 7]
    corners = ht.hysteresis(v, 5, 10, connectivity=3)
    assert corners.sum() == 8 and corners[1, 1, 7]
    # Darker objects, and the same thresholds for both
    np.testing.assert_array_equal(
        ht.hysteresis(-v, -5, -10, brighter=False), faces)
    assert ht.hysteresis(v, 10, 10).sum() == 1
    with pytest.raises(ValueError, match='above'):
        ht.hysteresis(v, 10, 5)
    with pytest.raises(ValueError, match='below'):
        ht.hysteresis(-v, -10, -5, brighter=False)
    with pytest.raises(ValueError, match='numbers'):
        ht.hysteresis(v, 5, np.nan)
    # NaN breaks the chain
    v[2, 2, 4] = np.nan
    assert ht.hysteresis(v, 5, 10).sum() == 2


def test_against_scikit_image(ht: ModuleType) -> None:
    skimage = pytest.importorskip('skimage.filters')
    rng = np.random.default_rng(0)
    volume = ndimage.gaussian_filter(rng.random((40, 50, 30)), 1.5)
    for order in 'CF':
        v = np.asarray(volume, order=order)
        mask = ht.hysteresis(v, 0.5003, 0.5101)
        # It counts the threshold itself as below; no voxel lies on one
        np.testing.assert_array_equal(
            mask, skimage.apply_hysteresis_threshold(v, 0.5003, 0.5101))
        assert 0.1 < mask.mean() < 0.9


def test_operator(ht: ModuleType) -> None:
    v = np.zeros((5, 9, 9), dtype=np.float32, order='F')
    v[2, 2, 2] = 200
    v[2, 2, 3:7] = 50
    v[2, 6, 6] = 50
    v[2, 3, 7] = 50  # touches the chain along an edge
    v[1, 1, 7] = 50  # and at a corner only
    ds = Dataset({'scalars': v})
    op = load_operator_class(ht)
    child = op.transform(ds)['label_map']
    out = child.active_scalars
    assert out.dtype == np.uint8 and out.flags.f_contiguous
    np.testing.assert_array_equal(out, ht.hysteresis(v, 40, 100))
    assert ds.active_scalars.max() == 200  # left as it was
    for connectivity, joined in (('faces', [0, 0]), ('edges', [1, 0]),
                                 ('corners', [1, 1])):
        out = op.transform(ds, connectivity=connectivity)['label_map']
        assert [out.active_scalars[2, 3, 7],
                out.active_scalars[1, 1, 7]] == joined
    out = op.transform(ds, weak_threshold=10, strong_threshold=0,
                       objects='darker',
                       connectivity='corners')['label_map'].active_scalars
    assert out.sum() == v.size - 8
    with pytest.raises(RuntimeError, match='strong threshold'):
        op.transform(ds, weak_threshold=100, strong_threshold=40)
    with pytest.raises(RuntimeError, match='objects'):
        op.transform(ds, objects='grey')
    with pytest.raises(RuntimeError, match='connectivity'):
        op.transform(ds, connectivity='diagonal')
