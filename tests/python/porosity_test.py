from types import ModuleType
from unittest.mock import patch

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def po() -> ModuleType:
    return load_operator_module('Porosity')


def scene() -> np.ndarray:
    """Solid (1) with pores (0): a channel through x, a cavity, a dead
    end from the y = 0 face, and a voxel touching the cavity only at a
    corner."""
    v = np.ones((10, 8, 6), dtype=np.float32, order='F')
    v[:, 2, 2] = 0       # channel, 10 voxels
    v[4:6, 5:7, 4] = 0   # cavity, 4 voxels
    v[7, 0:3, 4] = 0     # dead end, 3 voxels
    v[6, 4, 3] = 0       # at the cavity's corner: a pore of its own
    return v


def test_classify(po: ModuleType) -> None:
    pores = scene() < 0.5
    kinds, closed, percolates = po.classify(pores)
    assert percolates == [True, False, False]
    assert closed == 2
    assert (kinds[:, 2, 2] == po.OPEN).all()
    assert (kinds[7, 0:3, 4] == po.OPEN).all()
    assert (kinds[4:6, 5:7, 4] == po.CLOSED).all()
    assert kinds[6, 4, 3] == po.CLOSED
    assert (kinds[~pores] == po.SOLID).all() and kinds.dtype == np.uint8
    # Reversed, the dead end reaches the last y face instead
    flipped = po.classify(np.asfortranarray(pores[::-1, ::-1, ::-1]))
    np.testing.assert_array_equal(flipped[0], kinds[::-1, ::-1, ::-1])
    assert flipped[1:] == (closed, percolates)
    # Only the y faces: the channel is closed, the dead end open
    kinds, closed, _ = po.classify(pores, 'y')
    assert closed == 3 and kinds[0, 2, 2] == po.CLOSED
    assert kinds[7, 1, 4] == po.OPEN
    assert po.classify(pores, 'z')[1] == 4
    # Outside the sample (NaN): next to it the cavity opens; within the
    # channel it cuts the channel in two
    outside = np.zeros(pores.shape, dtype=bool)
    outside[4:6, 5:7, 5] = True
    outside[5, 2, 2] = True
    kinds, closed, percolates = po.classify(pores, 'any', outside)
    assert closed == 1 and percolates == [False, False, False]
    assert kinds[4, 5, 4] == po.OPEN and kinds[5, 2, 2] == po.OUTSIDE
    assert (kinds[:, 2, 2] != po.CLOSED).all()
    assert po.classify(pores, 'x', outside)[1] == 3
    assert po.classify(pores, should_stop=lambda: True) is None
    with pytest.raises(ValueError, match='faces'):
        po.classify(pores, 'w')


def test_operator(po: ModuleType) -> None:
    v = scene()
    v[:, :, 0] = np.nan  # a slice outside the sample
    ds = Dataset({'scalars': v})
    ds.spacing = [1.0, 1.0, 0.5]
    op = load_operator_class(po)
    axes = []

    def table(columns: list[str], data: np.ndarray,
              **kw: object) -> tuple[list[str], np.ndarray]:
        axes.append(kw.get('axes_labels'))
        return columns, data
    with patch('tomviz.utils.make_spreadsheet', side_effect=table):
        result = op.transform(ds)
        columns, table = result['porosity']
        assert columns == po.COLUMNS
        row = dict(zip(columns, table[0]))
        valid = 10 * 8 * 5
        assert row['Open Porosity (%)'] == pytest.approx(100 * 13 / valid)
        # Closed: of the solid (valid - 18) and closed pores (5) together
        assert row['Closed Porosity (%)'] == pytest.approx(
            100 * 5 / (valid - 18 + 5))
        assert row['Total Porosity (%)'] == pytest.approx(100 * 18 / valid)
        assert row['Closed Pores'] == 2 and row['Percolates X'] == 1
        columns, rows = result['porosity_profile']
        assert columns == po.PROFILE_COLUMNS
        np.testing.assert_allclose(rows[:, 0], np.arange(6) * 0.5)
        assert np.isnan(rows[0, 1:]).all()
        assert rows[2, 2] == pytest.approx(100 * 10 / 80)
        assert rows[4, 3] == pytest.approx(100 * 4 / 80)
        np.testing.assert_allclose(rows[1:, 1], rows[1:, 2] + rows[1:, 3])
        assert axes[-1] == ('Position along Z', 'Pores (% of slice)')
        child = result['pores']
        assert child.active_name == 'Pores'
        assert (child.active_scalars[:, :, 0] == po.OUTSIDE).all()

        # The solid as the phase: it reaches every face
        result = op.transform(ds, phase='above', profile_axis='x')
        _, table = result['porosity']
        assert table[0, 0] == pytest.approx(100 * (valid - 18) / valid)
        _, rows = result['porosity_profile']
        assert rows.shape == (10, 4)
        assert rows[7, 1] == pytest.approx(100 * (40 - 4) / 40)
        assert table[0, 3] == 0

        # A label map: every voxel counts
        labels = Dataset({'scalars': np.asfortranarray(scene() > 0.5,
                                                       dtype=np.uint8)})
        _, table = op.transform(labels)['porosity']
        assert table[0, 0] == pytest.approx(100 * 18 / 480)

        op._operator_wrapper._canceled = True
        assert op.transform(ds) is None
        op._operator_wrapper._canceled = False
    with pytest.raises(RuntimeError, match='phase'):
        op.transform(ds, phase='pores')
    with pytest.raises(RuntimeError, match='axis'):
        op.transform(ds, profile_axis='w')
