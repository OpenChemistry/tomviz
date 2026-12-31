from types import ModuleType

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def fh() -> ModuleType:
    return load_operator_module('FillHoles')


def scene() -> np.ndarray:
    """Label 3 with a hole holding label 7; label 5 with a one-voxel
    hole; label 4 with a cavity open to the border; a cup, label 6,
    closed by a lid, label 8, below it: the pocket inside lies wholly in
    the cup's bounding box but neither closes it off alone."""
    a = np.zeros((24, 24, 24), dtype=np.uint16)
    a[2:12, 2:12, 2:12] = 3
    a[5:9, 5:9, 5:9] = 0
    a[6:8, 6:8, 6:8] = 7
    a[14:19, 14:19, 14:19] = 5
    a[16, 16, 16] = 0
    a[0:4, 15:20, 0:4] = 4
    a[1:3, 16:19, 0:3] = 0  # open at x = 0
    a[14:22, 2:10, 15:22] = 6
    a[16:20, 4:8, 15:20] = 0  # the pocket, open at the bottom
    a[14:22, 2:10, 14] = 8  # the lid
    return np.asfortranarray(a)


def test_holes(fh: ModuleType) -> None:
    a = scene()
    out = fh.fill_holes(a)
    hole_of_3 = np.zeros(a.shape, dtype=bool)
    hole_of_3[5:9, 5:9, 5:9] = True
    hole_of_3[6:8, 6:8, 6:8] = False
    assert (out[hole_of_3] == 3).all()
    assert (out == 7).sum() == 8  # the object in the hole stays
    assert out[16, 16, 16] == 5
    assert (out[1:3, 16:19, 0:3] == 0).all()  # open to the border
    assert (out[16:20, 4:8, 15:20] == 0).all()  # the cup's pocket
    changed = out != a
    assert changed.sum() == hole_of_3.sum() + 1
    assert out.dtype == a.dtype and out.flags.f_contiguous
    # Only one object's holes
    only = fh.fill_holes(a, object_label=5)
    assert only[16, 16, 16] == 5 and (only[hole_of_3] == 0).all()


def test_nested_objects_and_other_backgrounds(fh: ModuleType) -> None:
    # Shell 1 in a hole of shell 2, with a lump of 2 inside it: the gap
    # between shell 1 and the lump is enclosed by both shells, and goes
    # to the innermost, 1
    a = np.zeros((20, 20, 20), dtype=np.uint8)
    a[1:19, 1:19, 1:19] = 2
    a[3:17, 3:17, 3:17] = 0
    a[5:15, 5:15, 5:15] = 1
    a[7:13, 7:13, 7:13] = 0
    a[9:11, 9:11, 9:11] = 2
    out = fh.fill_holes(a)
    assert (out[7:13, 7:13, 7:13] != 0).all()
    assert (out == 2).sum() == (a == 2).sum() + 14 ** 3 - 10 ** 3
    assert (out[8, 8, 8], out[4, 4, 4]) == (1, 2)
    # The background may have another value, and labels may be 0
    b = np.where(a == 0, 9, a - 1).astype(np.uint8)
    out = fh.fill_holes(b, background_label=9)
    assert (out[8, 8, 8], out[4, 4, 4]) == (0, 1)
    assert (out[3:17, 3:17, 3:17] != 9).all()


def test_labels_in_several_pieces_and_any_values(fh: ModuleType) -> None:
    # The gap inside shell 1 also touches a lump of 2, and 2 encloses it
    # too, from further out. The innermost object is judged by the region
    # around this hole, not by all a label encloses: label 1 has a
    # second, larger hollow piece
    a = np.zeros((14, 30, 14), dtype=np.uint8)
    a[0:13, 0:13, 0:13] = 2
    a[1:12, 1:12, 1:12] = 0
    a[3:10, 3:10, 3:10] = 1
    a[4:9, 4:9, 4:9] = 0
    a[6, 6, 6] = 2
    a[0:14, 15:30, 0:14] = 1
    a[1:13, 16:29, 1:13] = 0
    out = fh.fill_holes(a)
    assert out[4, 4, 4] == 1 and out[2, 2, 2] == 2
    # Only an object the hole touches can claim it: 1 is all round this
    # pocket in 2 that 3 closes, but does not touch it
    b = np.ones((10, 10, 10), dtype=np.uint8)
    b[1:9, 1:9, 1:5] = 2
    b[1:9, 1:9, 5:9] = 3
    b[3:6, 3:6, 3:5] = 0
    b[1, 1:9, 1:9] = 0  # a gap next to 1, 2 and 3: 1's hole
    out = fh.fill_holes(b)
    assert (out[1, 1:9, 1:9] == 1).all() and (out[3:6, 3:6, 3:5] == 0).all()
    # Negative labels, and unsigned ones beyond the signed range
    for dtype, value in ((np.int8, -1), (np.uint64, 2 ** 63 + 5),
                         (np.uint64, 2 ** 64 - 1)):
        b = np.zeros((5, 5, 5), dtype=dtype)
        b[1:4, 1:4, 1:4] = value
        b[2, 2, 2] = 0
        assert fh.fill_holes(b)[2, 2, 2] == value
    c = np.full((5, 5, 5), -1, dtype=np.int8)
    c[1:4, 1:4, 1:4] = 0  # label 0, with background -1
    c[2, 2, 2] = -1
    assert fh.fill_holes(c, background_label=-1)[2, 2, 2] == 0
    assert fh.fill_holes(c, object_label=0, background_label=-1)[2, 2, 2] \
        == 0
    assert fh.fill_holes(c, object_label=5, background_label=-1)[
        2, 2, 2] == -1


def test_masks_match_scipy(fh: ModuleType) -> None:
    rng = np.random.default_rng(0)
    mask = ndimage.gaussian_filter(rng.random((40, 36, 32)), 1.5) > 0.5
    out = fh.fill_holes(np.asfortranarray(mask))
    assert out.dtype == bool
    np.testing.assert_array_equal(out, ndimage.binary_fill_holes(mask))
    assert fh.fill_holes(mask, should_stop=lambda: True) is None
    with pytest.raises(ValueError, match='label map'):
        fh.fill_holes(mask.astype(np.float32))


def test_operator(fh: ModuleType) -> None:
    a = scene()
    ds = Dataset({'scalars': a.copy(order='F')})
    op = load_operator_class(fh)
    op._operator_wrapper._canceled = True
    op.transform(ds)
    np.testing.assert_array_equal(ds.active_scalars, a)
    op._operator_wrapper._canceled = False
    op.transform(ds, which='one', object_label=5)
    np.testing.assert_array_equal(ds.active_scalars,
                                  fh.fill_holes(a, object_label=5))
    with pytest.raises(RuntimeError, match='label map'):
        op.transform(Dataset({'scalars': np.zeros((4, 4, 4))}))
    with pytest.raises(RuntimeError, match='choose'):
        op.transform(ds, which='some')
    ds = Dataset({'scalars': a.copy(order='F')})
    op.transform(ds, object_label=5)  # ignored: every object's holes
    np.testing.assert_array_equal(ds.active_scalars, fh.fill_holes(a))
