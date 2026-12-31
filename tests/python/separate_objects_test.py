from types import ModuleType

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def so() -> ModuleType:
    return load_operator_module('SeparateObjects')


def balls(shape: tuple[int, int, int],
          balls: list[tuple[float, float, float, float]],
          spacing: tuple[float, float, float] = (1, 1, 1)) -> np.ndarray:
    """A label map with ball k + 1 at (x, y, z, radius), in physical
    units; later balls overwrite earlier ones."""
    x, y, z = (np.arange(n) * s for n, s in zip(shape, spacing))
    x, y, z = np.meshgrid(x, y, z, indexing='ij')
    a = np.zeros(shape, dtype=np.int32)
    for k, (cx, cy, cz, r) in enumerate(balls):
        a[(x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2 <= r * r] = k + 1
    return np.asfortranarray(a)


def same_partition(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether a and b split the volume the same way, whatever the
    numbers."""
    pairs = np.unique(np.stack([a.ravel(), b.ravel()]), axis=1)
    return len(pairs[0]) == len(np.unique(a)) == len(np.unique(b))


def matches_balls(out: np.ndarray, truth: np.ndarray) -> bool:
    """One object per ball, each a different object holding nearly all
    its ball: the cut runs through the neck, not where the balls'
    surfaces cross."""
    n = int(truth.max())
    overlap = np.zeros((n + 1, int(out.max()) + 1), dtype=np.int64)
    np.add.at(overlap, (truth.ravel(), out.ravel()), 1)
    best = overlap[1:, 1:].argmax(axis=1)
    kept = overlap[1:, 1:].max(axis=1).sum()
    return (out.max() == n and len(set(best)) == n and
            kept > 0.97 * (truth > 0).sum())


def test_touching_balls(so: ModuleType) -> None:
    truth = balls((60, 40, 40), [(12, 20, 20, 9), (27, 20, 20, 10),
                                 (44, 20, 20, 8)])
    out = so.separate_objects(truth > 0)
    assert out.dtype == np.uint32 and out.flags.f_contiguous
    assert matches_balls(out, truth)
    # A deep split depth keeps them together
    assert so.separate_objects(truth > 0, depth=20).max() == 1


def test_split_depth(so: ModuleType) -> None:
    # Two equal cubes with distance 6 at their centers, joined by a rod
    # with distance 2 (a dip of 4) or 5 (a dip of 1) along its axis
    for width, dip in ((3, 4), (9, 1)):
        a = np.zeros((40, 15, 15), dtype=bool)
        a[2:13, 2:13, 2:13] = a[27:38, 2:13, 2:13] = True
        low = (15 - width) // 2
        a[13:27, low:low + width, low:low + width] = True
        assert so.separate_objects(a, dip - 0.1).max() == 2
        assert so.separate_objects(a, dip + 0.1).max() == 1


def test_h_maxima_transform(so: ModuleType) -> None:
    # Against the definition, on random blobs: each object holds exactly
    # one plateau of the h-maxima transform of the distance map
    from scipy import ndimage
    from skimage.morphology import local_maxima, reconstruction

    noise = np.random.default_rng(4).random((40, 40, 40))
    mask = ndimage.gaussian_filter(noise, 2) > 0.5
    for depth, spacing in ((0.5, (1, 1, 1)), (1, (1, 1, 1)),
                           (2, (1, 1, 1)), (1, (1, 2.5, 1))):
        sampling = np.array(spacing) / min(spacing)
        d = ndimage.distance_transform_edt(mask, sampling=sampling)
        d = d.astype(np.float32) + np.float32(depth) * mask
        flat = reconstruction(d - np.float32(depth), d)
        plateaus, n = ndimage.label(local_maxima(flat) & mask,
                                    structure=np.ones((3, 3, 3)))
        out = so.separate_objects(mask, depth, spacing)
        pairs = np.unique(np.stack([plateaus[plateaus > 0],
                                    out[plateaus > 0]]), axis=1)
        assert len(pairs[0]) == n == out.max() > 10


def test_small_objects_kept(so: ModuleType) -> None:
    a = np.zeros((12, 12, 12), dtype=bool)
    a[1, 1, 1] = True
    a[5:7, 5:7, 5:7] = True
    a[10, 1:11, 10] = True  # a thin rod: no split along it
    out = so.separate_objects(a, depth=3)
    assert out.max() == 3 and (out[a] > 0).all() and (out[~a] == 0).all()


def test_touching_labels_and_corners(so: ModuleType) -> None:
    # Convex cells filling a ball: each connected piece of a cell is one
    # object, and stays so when separated again
    rng = np.random.default_rng(1)
    seeds = rng.uniform(0, 48, (30, 3))
    grid = np.indices((48, 48, 48)).reshape(3, -1).T
    nearest = ((grid[:, None] - seeds) ** 2).sum(-1).argmin(1) + 1
    cells = np.where(((grid - 23.5) ** 2).sum(1) < 22 ** 2, nearest, 0)
    cells = np.asfortranarray(cells.reshape(48, 48, 48).astype(np.uint16))
    from skimage.measure import label

    pieces = label(cells, connectivity=3)
    out = so.separate_objects(cells)
    assert same_partition(out, pieces)
    assert same_partition(so.separate_objects(out), pieces)
    # Voxels joined at a corner only keep a label; a volume with no
    # background is one object
    a = balls((24, 24, 24), [(10, 10, 10, 8)]) > 0
    a[16, 16, 16] = a[17, 17, 17] = True
    assert (so.separate_objects(a)[a] > 0).all()
    assert (so.separate_objects(np.ones((2, 2, 2), dtype=bool)) == 1).all()
    # Two cubes meeting at a corner, along each diagonal: the pass there
    # is 2 below their centers
    cubes = np.zeros((12, 12, 12), dtype=bool)
    cubes[1:6, 1:6, 1:6] = cubes[6:11, 6:11, 6:11] = True
    for flip in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
        a = cubes[:, ::flip[0], ::flip[1]]
        assert so.separate_objects(a, depth=3).max() == 1
        assert so.separate_objects(a, depth=1).max() == 2
    with pytest.raises(ValueError, match='depth'):
        so.separate_objects(a, depth=1e8)


def test_labels_spacing_and_background(so: ModuleType) -> None:
    # Two touching input objects stay apart, even with no neck between
    a = np.full((30, 20, 20), 7, dtype=np.uint8)
    a[4:26, 4:16, 4:16] = 1
    a[15:26, 4:16, 4:16] = 2
    out = so.separate_objects(a, background_label=7)
    assert same_partition(out, a)
    # Two balls of label 1 resting on a slab of label 2: measured from
    # the slab, the balls are split, though the slab is foreground
    truth = balls((44, 24, 30), [(13, 12, 17, 9), (30, 12, 17, 9)])
    b = np.where(truth > 0, 1, 0).astype(np.uint8)
    b[:, :, :9] = 2
    out = so.separate_objects(b)
    assert out.max() == 3 and out[13, 12, 17] != out[30, 12, 17]
    # A plate one voxel thin, of label 2, on a ball of label 1: the
    # ball's region floods it, but it stays an object of its own
    c = (balls((30, 30, 30), [(15, 15, 15, 10)]) > 0).astype(np.uint8)
    c[15, 10:21, 25] = 2
    assert same_partition(so.separate_objects(c), c)
    # Balls in physical units, on voxels three times longer along z
    spacing = (1.0, 1.0, 3.0)
    truth = balls((48, 24, 10), [(14, 12, 14, 9), (31, 12, 14, 9)],
                  spacing)
    out = so.separate_objects(truth > 0, spacing=spacing)
    assert matches_balls(out, truth)
    with pytest.raises(ValueError, match='voxel size'):
        so.separate_objects(truth, spacing=(1, 0, 1))


def test_operator(so: ModuleType) -> None:
    truth = balls((40, 24, 24), [(10, 12, 12, 8), (26, 12, 12, 9)])
    ds = Dataset({'scalars': (truth > 0).astype(np.uint8, order='F')})
    op = load_operator_class(so)
    op._operator_wrapper._canceled = True
    op.transform(ds)
    assert ds.active_scalars.max() == 1
    # A mask is a single label, so a cancel is also seen within it
    for stops in ([False, True], [False, False, True]):
        assert so.separate_objects(truth > 0,
                                   should_stop=iter(stops).__next__) is None
    op._operator_wrapper._canceled = False
    op.transform(ds)
    assert matches_balls(ds.active_scalars, truth)
    with pytest.raises(RuntimeError, match='label map'):
        op.transform(Dataset({'scalars': np.zeros((4, 4, 4))}))
    with pytest.raises(RuntimeError, match='depth'):
        op.transform(ds, depth=0)
