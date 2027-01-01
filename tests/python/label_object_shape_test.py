from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def shape() -> ModuleType:
    return load_operator_module('LabelObjectShape')


def ellipsoid(semi: tuple[float, float, float], spacing: tuple[float, ...],
              angle: float = 0.0, size: float = 64.0) -> np.ndarray:
    """A solid ellipsoid with these semi-axes along x, y, z, turned by
    angle degrees about z, sampled on a grid of this spacing."""
    axes = [(np.arange(int(size / s)) - (int(size / s) - 1) / 2) * s
            for s in spacing]
    x, y, z = np.meshgrid(*axes, indexing='ij')
    c, s = np.cos(np.radians(angle)), np.sin(np.radians(angle))
    u, v = c * x + s * y, -s * x + c * y
    inside = (u / semi[0]) ** 2 + (v / semi[1]) ** 2 + (z / semi[2]) ** 2
    return np.asfortranarray((inside <= 1).astype(np.uint8))


def row(table: np.ndarray, shape: ModuleType, label: int) -> dict:
    return dict(zip(shape.COLUMNS, table[table[:, 0] == label][0]))


def test_ball_and_ellipsoid(shape: ModuleType) -> None:
    for spacing in ((1.0, 1.0, 1.0), (1.0, 1.0, 2.0)):  # cubic and not
        ball = row(shape.measure(ellipsoid((14, 14, 14), spacing),
                                 spacing), shape, 1)
        assert ball['Volume'] == pytest.approx(4 / 3 * np.pi * 14 ** 3,
                                               rel=0.02)
        assert ball['Surface Area'] == pytest.approx(4 * np.pi * 14 ** 2,
                                                     rel=0.015)
        assert ball['Equivalent Diameter'] == pytest.approx(28, rel=0.01)
        assert ball['Sphericity'] == pytest.approx(1, abs=0.02)
        assert ball['Touches Border'] == 0
    # Turned, so that the axes do not lie along the grid
    turned = row(shape.measure(ellipsoid((24, 12, 6), (1, 1, 1), 30),
                               (1, 1, 1)), shape, 1)
    axes = [turned[k] for k in ('Major Axis', 'Intermediate Axis',
                                'Minor Axis')]
    np.testing.assert_allclose(axes, [48, 24, 12], rtol=0.02)
    np.testing.assert_allclose(
        [turned[f'Centroid {k}'] for k in 'XYZ'], [31.5] * 3, atol=0.01)
    assert turned['Sphericity'] < 0.85
    # A flattened ellipsoid sees different crossings along each direction,
    # so it checks the weights, also for voxels that are not cubic
    a, c = 24.0, 6.0
    e = np.sqrt(1 - c * c / a / a)
    area = 2 * np.pi * a * a * (1 + (1 - e * e) / e * np.arctanh(e))
    for spacing in ((1.0, 1.0, 1.0), (1.0, 1.0, 2.0), (2.0, 1.0, 1.0)):
        flat = shape.measure(ellipsoid((a, a, c), spacing), spacing)
        assert flat[0, 2] == pytest.approx(area, rel=0.05)
    # A box's ellipsoid: variance L^2 / 12 along a side of length L
    box = np.zeros((12, 10, 8), dtype=np.uint8)
    box[2:10, 2:8, 2:6] = 1
    sides = row(shape.measure(box, (1, 1, 1)), shape, 1)
    np.testing.assert_allclose(
        [sides[k] for k in ('Major Axis', 'Intermediate Axis',
                            'Minor Axis')],
        np.array([8, 6, 4]) * np.sqrt(5 / 3))


def test_labels_touching_each_other_and_the_border(
        shape: ModuleType) -> None:
    labels = np.zeros((10, 12, 14), dtype=np.uint64, order='F')
    labels[2:6, 2:8, 2:10] = 5
    labels[6:9, 2:8, 2:10] = 2  # shares a 6 x 8 face with label 5
    labels[0:3, 10:12, 0:2] = 9  # in a corner
    table = shape.measure(labels, (1.0, 1.0, 1.0))
    assert table[:, 0].tolist() == [2, 5, 9]
    two, five, nine = (row(table, shape, k) for k in (2, 5, 9))
    assert (two['Volume'], five['Volume'], nine['Volume']) == (144, 192, 12)
    assert (two['Touches Border'], five['Touches Border'],
            nine['Touches Border']) == (0, 0, 1)
    # Touching does not change a box's area: the shared face counts for
    # both, as do the faces on the border
    alone = shape.measure(np.where(labels == 5, 5, 0).astype(np.uint8),
                          (1.0, 1.0, 1.0))
    assert five['Surface Area'] == pytest.approx(alone[0, 2])
    corner = np.zeros_like(labels)
    corner[3:6, 4:6, 5:7] = 9
    moved = shape.measure(corner, (1.0, 1.0, 1.0))
    assert nine['Surface Area'] == pytest.approx(moved[0, 2])


def test_moments_in_blocks(shape: ModuleType,
                           monkeypatch: pytest.MonkeyPatch) -> None:
    labels = np.random.default_rng(1).integers(0, 4, (9, 7, 11))
    labels = np.asfortranarray(labels.astype(np.uint8))
    whole = shape.measure(labels, (1.0, 2.0, 3.0))
    monkeypatch.setattr(shape, 'BLOCK', 1)  # one slice a block
    table = shape.measure(labels, (1.0, 2.0, 3.0), threads=3)
    for label in (1, 2, 3):
        where = np.argwhere(labels == label) * [1.0, 2.0, 3.0]
        np.testing.assert_allclose(table[label - 1, 8:11],
                                   where.mean(axis=0))
    np.testing.assert_allclose(table, whole)


def test_sparse_labels_masks_and_empty_volumes(shape: ModuleType) -> None:
    labels = np.zeros((40, 40, 40), dtype=np.uint32)
    labels[2:5, 2:5, 2:5] = 7
    labels[10:20, 10:20, 10:20] = shape.MAX_LABEL - 1
    table = shape.measure(labels, (1, 1, 1))
    assert table[:, 0].tolist() == [7, shape.MAX_LABEL - 1]
    assert table[:, 1].tolist() == [27, 1000]
    mask = shape.measure(labels > 0, (1, 1, 1))
    assert mask[:, 0].tolist() == [1] and mask[0, 1] == 1027
    assert shape.measure(np.zeros((0, 4, 4), np.uint8), (1, 1, 1)).shape \
        == (0, len(shape.COLUMNS))
    assert shape.measure(np.zeros((3, 4, 5), np.uint8), (1, 1, 1)).shape \
        == (0, len(shape.COLUMNS))


def test_weights_threads_stop_and_errors(shape: ModuleType) -> None:
    weights = shape.crofton_weights(np.ones(3))
    assert weights.sum() == pytest.approx(1)
    np.testing.assert_allclose(weights[:3], weights[0], rtol=1e-3)
    assert weights[0] > weights[3] > weights[9]  # axes, faces, corners
    labels = np.random.default_rng(0).integers(0, 30, (20, 18, 16))
    labels = np.asfortranarray(labels.astype(np.uint16))
    seen: list[float] = []
    one = shape.measure(labels, (1.0, 2.0, 3.0), threads=1)
    np.testing.assert_allclose(
        shape.measure(labels, (1.0, 2.0, 3.0), progress=seen.append,
                      threads=4), one)
    assert seen == sorted(seen) and seen[-1] == 1.0
    seen.clear()
    assert shape.measure(labels, (1, 1, 1), progress=seen.append,
                         should_stop=lambda: True) is None
    assert seen == []  # stopped before the moments were done
    assert shape.measure(labels, (1, 1, 1), progress=seen.append,
                         should_stop=lambda: bool(seen)) is None
    assert seen == [0.3]  # and before the areas were
    with pytest.raises(ValueError, match='integer'):
        shape.measure(labels.astype(float), (1, 1, 1))
    with pytest.raises(ValueError, match='must not be negative'):
        shape.measure(labels.astype(np.int16) - 1, (1, 1, 1))
    with pytest.raises(ValueError, match='number them'):
        shape.measure(labels.astype(np.uint32) * shape.MAX_LABEL, (1, 1, 1))


def test_operator(shape: ModuleType) -> None:
    ds = Dataset({'scalars': ellipsoid((10, 10, 10), (1, 1, 1), size=24)})
    ds.spacing = [0.5, 0.5, 0.5]
    op = load_operator_class(shape)
    with patch('tomviz.utils.make_spreadsheet',
               side_effect=lambda columns, data: (columns, data)):
        columns, data = op.transform(ds)['shapes']
        assert columns == shape.COLUMNS and data.shape == (1, 12)
        assert data[0, 1] == pytest.approx(4 / 3 * np.pi * 5 ** 3, rel=0.02)
        op._operator_wrapper._canceled = True
        assert op.transform(ds) is None
        op._operator_wrapper._canceled = False
    with pytest.raises(RuntimeError, match='integer'):
        op.transform(Dataset({'scalars': np.zeros((4, 4, 4))}))
