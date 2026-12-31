from typing import Callable

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# Beyond this, float32 distances lose their precision
MAX_DEPTH = 1000.0


# Half of the 26 neighbors of a voxel: each touching pair once
_OFFSETS = [o for o in np.ndindex(3, 3, 3) if o > (1, 1, 1)]


def _distance(mine: np.ndarray, sampling: np.ndarray) -> np.ndarray:
    """The Euclidean distance from each voxel of mine to the nearest
    voxel outside it, as float32. scipy's own distances take about 49
    bytes per voxel; from its nearest-voxel indices, one slab at a time,
    the same values take about 17."""
    from scipy import ndimage

    nearest = np.empty((3,) + mine.shape, dtype=np.int32)
    ndimage.distance_transform_edt(mine, sampling=sampling,
                                   return_distances=False,
                                   return_indices=True, indices=nearest)
    distance = np.empty(mine.shape, dtype=np.float32)
    rows = np.arange(mine.shape[1])[:, None]
    columns = np.arange(mine.shape[2])
    for k in range(mine.shape[0]):
        squared = (sampling[0] * (nearest[0, k] - k)) ** 2
        squared += (sampling[1] * (nearest[1, k] - rows)) ** 2
        squared += (sampling[2] * (nearest[2, k] - columns)) ** 2
        distance[k] = np.sqrt(squared)
    return distance


def _highest(low: np.ndarray, high: np.ndarray, level: np.ndarray
             ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each pair (low, high) once, with its highest level."""
    order = np.lexsort((level, high, low))
    low, high, level = low[order], high[order], level[order]
    last = np.ones(len(low), dtype=bool)
    last[:-1] = (low[1:] != low[:-1]) | (high[1:] != high[:-1])
    return low[last], high[last], level[last]


def _passes(basins: np.ndarray, distance: np.ndarray
            ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each pair of touching basins (a < b) and the height of the highest
    pass between them: the highest of the lower ends of their touching
    voxel pairs."""
    found = []
    for offset in _OFFSETS:
        here = tuple(slice(max(-d + 1, 0), n - max(d - 1, 0))
                     for d, n in zip(offset, basins.shape))
        there = tuple(slice(max(d - 1, 0), n - max(-d + 1, 0))
                      for d, n in zip(offset, basins.shape))
        a, b = basins[here], basins[there]
        touch = (a != b) & (a > 0) & (b > 0)
        a, b = a[touch], b[touch]
        # Reduced right away: there are far fewer pairs than voxels
        found.append(_highest(np.minimum(a, b), np.maximum(a, b),
                              np.minimum(distance[here][touch],
                                         distance[there][touch])))
    return _highest(*(np.concatenate(f) for f in zip(*found)))


def _separate(mine: np.ndarray, depth: float, sampling: np.ndarray,
              should_stop: Callable[[], bool] | None = None
              ) -> np.ndarray | None:
    """Objects numbered from 1 (0 elsewhere) in mine, the voxels of one
    input label in its bounding box; everything else is background. None
    if stopped."""
    from scipy import ndimage
    from skimage.morphology import local_maxima
    from skimage.segmentation import watershed

    if mine.all():
        # Nothing to measure a distance from: the volume's border is not
        # background
        return mine.astype(np.int32)
    distance = _distance(mine, sampling)
    if should_stop is not None and should_stop():
        return None
    # A basin for every maximum of the distance map (full connectivity
    # throughout, so that a voxel joined only at an edge or a corner is
    # reached too)
    peaks = local_maxima(distance, allow_borders=True)
    peaks &= mine
    basins, count = ndimage.label(peaks, structure=np.ones((3, 3, 3)))
    if count == 1:
        # Every piece has a maximum of its own: this is one piece, and
        # the watershed would give all of it to that one basin
        return mine.astype(np.int32)
    # Each maximum is a plateau: its height is that of any of its voxels
    top = np.zeros(count + 1, dtype=np.float32)
    at = np.nonzero(peaks)
    top[basins[at]] = distance[at]
    del peaks, at
    basins = watershed(-distance, basins, mask=mine, connectivity=3)
    if should_stop is not None and should_stop():
        return None
    # The h-maxima transform, by merging basins: highest passes first, a
    # basin whose maximum rises no more than depth above the pass joins
    # the basin across it. Basins of separate pieces never touch, so
    # every piece keeps at least one object
    low, high, level = _passes(basins, distance)
    del distance
    root = np.arange(count + 1)

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    h = np.float32(depth)
    for k in np.argsort(-level, kind='stable'):
        a, b = find(low[k]), find(high[k])
        if a == b:
            continue
        if top[a] > top[b]:
            a, b = b, a
        if top[a] - h <= level[k]:
            root[a] = b
    for i in range(count + 1):
        root[i] = find(i)
    # Numbered from 1 in the order of their first basin
    _, number = np.unique(root, return_inverse=True)
    return number.astype(np.int32)[basins]


def separate_objects(labels: np.ndarray, depth: float = 2.0,
                     spacing: tuple[float, float, float] = (1.0, 1.0, 1.0),
                     background_label: int = 0,
                     should_stop: Callable[[], bool] | None = None,
                     progress: Callable[[float], None] | None = None
                     ) -> np.ndarray | None:
    """Split touching objects at their necks: a label map in which the
    voxels of each label of labels (a mask or a label map) are cut along
    the watershed of their distance map, wherever the distance dips by
    more than depth between two maxima. depth is in units of the
    smallest voxel size. Other labels count as background, so no object
    crosses a boundary between two labels. Objects are numbered from 1.
    progress(fraction) as labels finish. None if stopped."""
    from scipy import ndimage

    if labels.ndim != 3:
        raise ValueError('The volume must be 3D')
    if not (np.issubdtype(labels.dtype, np.integer) or
            labels.dtype == bool):
        raise ValueError('Separate Objects needs a mask or a label map; '
                         f'the active scalars are {labels.dtype}')
    if not (np.isfinite(depth) and 0 < depth <= MAX_DEPTH):
        raise ValueError('The split depth must be greater than 0 and at '
                         f'most {MAX_DEPTH}')
    spacing = np.asarray(spacing, dtype=float)
    if spacing.shape != (3,) or not (np.isfinite(spacing).all() and
                                     (spacing > 0).all()):
        raise ValueError(f'Invalid voxel size {tuple(spacing)}')
    sampling = spacing / spacing.min()

    values = labels.view(np.uint8) if labels.dtype == bool else labels
    foreground = values != background_label
    # Each label in its own bounding box, one voxel larger so that the
    # background around it is in it (the volume's border is not
    # background); a mask is one label, done in one pass
    present = values[foreground]
    if present.size == 0 or present.min() == present.max():
        del present
        dense = foreground.view(np.uint8)
    else:
        _, index = np.unique(present, return_inverse=True)
        del present
        dense = np.zeros(labels.shape, dtype=np.int32)
        dense[foreground] = index + 1
        del index
    boxes = ndimage.find_objects(dense)
    result = np.zeros(labels.shape, dtype=np.uint32, order='F')
    count = 0
    for k, box in enumerate(boxes, start=1):
        if should_stop is not None and should_stop():
            return None
        box = tuple(slice(max(b.start - 1, 0), b.stop + 1) for b in box)
        mine = foreground[box] if len(boxes) == 1 else dense[box] == k
        objects = _separate(mine, depth, sampling, should_stop)
        if objects is None:
            return None
        result[box][mine] = objects[mine] + count
        count += int(objects.max())
        if progress is not None:
            progress(k / len(boxes))
    # The smallest type that fits, as in Connected Components. Label Object
    # Attributes cannot read 32-bit labels.
    return result.astype(np.min_scalar_type(count), copy=False)


class SeparateObjects(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, depth: float = 2.0,
                  background_label: int = 0) -> None:
        """Split touching objects at their necks, by a marker watershed of
        the distance map."""
        labels = dataset.active_scalars
        if labels is None:
            raise RuntimeError('No data array found!')
        self.progress.maximum = 100

        def report(fraction: float) -> None:
            self.progress.value = int(100 * fraction)

        try:
            spacing = dataset.spacing
            result = separate_objects(
                labels, depth,
                (1.0, 1.0, 1.0) if spacing is None else tuple(spacing),
                background_label,
                lambda: self.canceled, report)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if result is not None:
            dataset.active_scalars = result
