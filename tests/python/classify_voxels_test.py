import sys
from types import ModuleType

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset

pytest.importorskip('sklearn')


@pytest.fixture(scope='module')
def cv() -> ModuleType:
    return load_operator_module('ClassifyVoxels')


def scene() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A volume, its true classes and sparse training labels. Class 2 is
    as bright as class 1 on average and differs only in texture; class 3
    is brighter."""
    rng = np.random.default_rng(0)
    x, y, z = np.indices((40, 36, 32))
    truth = np.ones(x.shape, dtype=np.uint8)
    truth[(x - 12) ** 2 + (y - 18) ** 2 + (z - 16) ** 2 < 81] = 2
    truth[26:36, 8:28, 8:24] = 3
    volume = 1.0 + 0.05 * rng.standard_normal(x.shape)
    volume += np.where(truth == 2, 0.6 * rng.standard_normal(x.shape), 0)
    volume += np.where(truth == 3, 1.0, 0)
    labels = np.zeros_like(truth)
    for c, (i, j, k) in ((1, (3, 3, 3)), (1, (20, 30, 28)), (2, (12, 18, 16)),
                         (3, (31, 18, 16))):
        box = (slice(i - 2, i + 3), slice(j - 2, j + 3), slice(k - 1, k + 2))
        labels[box] = c
    return np.asfortranarray(volume), truth, np.asfortranarray(labels)


def test_brightness_and_texture(cv: ModuleType,
                                monkeypatch: pytest.MonkeyPatch) -> None:
    volume, truth, labels = scene()
    out = cv.classify(volume, labels, trees=30)
    assert out.dtype == np.uint8 and out.shape == volume.shape
    # Near a boundary the features see both classes; beyond the largest
    # scale (4 voxels) nearly all voxels are right
    from scipy import ndimage
    for c in (1, 2, 3):
        inner = ndimage.distance_transform_edt(truth == c) > 4
        assert (out[truth == c] == c).mean() > 0.8
        assert (out[inner] == c).mean() > 0.95
    # In blocks (with a margin as wide as the filters reach), the same
    monkeypatch.setattr(cv, 'MIN_EDGE', 12)
    monkeypatch.setattr(cv, 'BLOCK_VOXELS', 1)
    monkeypatch.setattr(cv, 'EIGEN_VOXELS', 1000)
    assert len(cv.blocks(volume.shape, cv.scales(4.0))) == 2 * 2 * 1
    np.testing.assert_array_equal(cv.classify(volume, labels, trees=30), out)


def test_features_and_scales(cv: ModuleType) -> None:
    assert cv.scales(1.0) == [1.0]
    assert cv.scales(4.0) == [1.0, 2.0, 4.0]
    assert cv.scales(6.0) == [1.0, 2.0, 4.0, 6.0]
    # Cores of about 128^3 with their margins, but at least twice the
    # margin (4 sigma) across
    assert cv.blocks((300,) * 3, [4.0])[0][1][0] == slice(0, 128 - 32)
    assert cv.blocks((300,) * 3, [16.0])[0][1][0] == slice(0, 128)
    # Closed-form eigenvalues, with zero and identity matrices among them
    h = np.random.default_rng(1).standard_normal((50, 3, 3))
    h = h + np.swapaxes(h, 1, 2)
    h[0] = 0
    h[1] = 2.5 * np.eye(3)
    h[2, 0, 0] = h[2, 1, 1]
    mine = np.stack(cv.eigenvalues(*(h[:, i, j] for i, j in (
        (0, 0), (1, 1), (2, 2), (0, 1), (0, 2), (1, 2)))), axis=-1)
    np.testing.assert_allclose(mine, np.linalg.eigvalsh(h), atol=1e-5)
    volume = scene()[0]
    f = cv.features(volume, [1.0, 2.5])
    assert f.shape == volume.shape + (13,) and f.dtype == np.float32
    # Against the plain scipy filters and eigvalsh
    from scipy import ndimage
    v = volume.astype(np.float32)
    ref = [v]
    for s in (1.0, 2.5):
        ref += [ndimage.gaussian_filter(v, s),
                ndimage.gaussian_gradient_magnitude(v, s),
                ndimage.gaussian_laplace(v, s)]
        hessian = np.empty(v.shape + (3, 3), dtype=np.float32)
        for i in range(3):
            for j in range(3):
                order = [0, 0, 0]
                order[i] += 1
                order[j] += 1
                hessian[..., i, j] = ndimage.gaussian_filter(v, s, order=order)
        ref += list(np.moveaxis(np.linalg.eigvalsh(hessian), -1, 0))
    np.testing.assert_allclose(f, np.stack(ref, axis=-1), atol=1e-4)
    # A block with margins of 11 voxels, more than the filters reach (10)
    wide = (slice(2, 38), slice(1, 30), slice(3, 31))
    here = (slice(13, 27), slice(12, 19), slice(14, 20))
    inner = tuple(slice(h.start - w.start, h.stop - w.start)
                  for w, h in zip(wide, here))
    np.testing.assert_array_equal(
        cv.features(volume[wide], [1.0, 2.5], threads=2)[inner], f[here])


def test_errors(cv: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    volume, _, labels = scene()
    for bad_labels, message in ((labels[:-1], 'voxels'),
                                (np.where(labels > 1, 1, 0), 'two classes'),
                                (labels + 0.5, 'whole'),
                                (-labels.astype(np.int8), '0 to')):
        with pytest.raises(ValueError, match=message):
            cv.classify(volume, bad_labels)
    with pytest.raises(ValueError, match='scale'):
        cv.classify(volume, labels, largest_scale=0.5)
    # Float labels with whole values are fine, and large ones are kept
    cv.classify(volume, labels.astype(np.float32), trees=2)
    out = cv.classify(volume, labels.astype(np.uint16) * 100, trees=2)
    assert out.dtype == np.uint16 and set(np.unique(out)) == {100, 200, 300}
    # Stopped while labeling, before the last of 4 blocks
    monkeypatch.setattr(cv, 'MIN_EDGE', 12)
    monkeypatch.setattr(cv, 'BLOCK_VOXELS', 1)
    done = []
    assert cv.classify(volume, labels, trees=2, progress=done.append,
                       should_stop=lambda: done[-1] > 0.6) is None
    assert 0.6 < done[-1] < 0.7
    for bad, message in ((volume * np.nan, 'NaN'),
                         (labels.astype(np.int64) * 2 ** 32, '0 to')):
        with pytest.raises(ValueError, match=message):
            if bad.dtype == volume.dtype:
                cv.classify(bad, labels)
            else:
                cv.classify(volume, bad)
    monkeypatch.setitem(sys.modules, 'sklearn.ensemble', None)
    with pytest.raises(ValueError, match='scikit-learn'):
        cv.classify(volume, labels)


def test_operator(cv: ModuleType) -> None:
    volume, _, labels = scene()
    ds = Dataset({'scalars': volume})
    op = load_operator_class(cv)
    out = op.transform(ds, Dataset({'scalars': labels}), trees=10)
    np.testing.assert_array_equal(out['label_map'].active_scalars,
                                  cv.classify(volume, labels, trees=10))
    np.testing.assert_array_equal(ds.active_scalars, volume)  # left alone
    with pytest.raises(RuntimeError, match='training labels'):
        op.transform(ds)
    op._operator_wrapper._canceled = True
    assert op.transform(ds, Dataset({'scalars': labels})) is None
