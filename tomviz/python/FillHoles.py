from typing import Callable, Iterator

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# Face neighbours, so that a hole in a 26-connected shell stays a hole
FACES = np.array([[[0, 0, 0], [0, 1, 0], [0, 0, 0]],
                  [[0, 1, 0], [1, 1, 1], [0, 1, 0]],
                  [[0, 0, 0], [0, 1, 0], [0, 0, 0]]], dtype=bool)


def _across_faces(parts: np.ndarray, labels: np.ndarray,
                  background_label: int
                  ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """(part, label) of every pair of face neighbours where a background
    part meets an object, one direction at a time."""
    for axis in range(3):
        for a, b in ((slice(None, -1), slice(1, None)),
                     (slice(1, None), slice(None, -1))):
            here = [slice(None)] * 3
            there = [slice(None)] * 3
            here[axis], there[axis] = a, b
            part = parts[tuple(here)]
            label = labels[tuple(there)]
            touch = (part > 0) & (label != background_label)
            yield part[touch], label[touch]


def _enclosures(labels: np.ndarray, value: object, box: tuple,
                parts: np.ndarray, which: np.ndarray) -> np.ndarray:
    """For the background parts which (inside box), the size of the
    region label value encloses around each: the part's connected
    component of the volume without that label, or 0 if that reaches
    the outside. box bounds the label, and so everything it encloses."""
    from scipy import ndimage

    other, _ = ndimage.label(labels[box] != value, structure=FACES)
    # A component that reaches the box's edge goes on outside it, or
    # reaches the volume's border: either way it is not enclosed
    edge = np.unique(np.concatenate(
        [other[0].ravel(), other[-1].ravel(), other[:, 0].ravel(),
         other[:, -1].ravel(), other[:, :, 0].ravel(),
         other[:, :, -1].ravel()]))
    size = np.bincount(other.ravel(order='K'))
    size[edge] = 0
    size[0] = 0
    local = parts[box].ravel(order='K')
    # Every voxel of a part lies in the same component; a part that
    # leaves the box lies in one that reaches the edge, of size 0
    first = np.searchsorted(which, local)
    first[first == len(which)] = 0
    hit = which[first] == local
    component = np.zeros(len(which), dtype=np.int64)
    component[first[hit]] = other.ravel(order='K')[hit]
    return size[component]


def fill_holes(labels: np.ndarray, object_label: int | None = None,
               background_label: int = 0,
               should_stop: Callable[[], bool] | None = None
               ) -> np.ndarray | None:
    """A copy of labels in which every hole takes the label of the object
    around it. A hole is a connected part of the background (through
    faces) that cannot reach the volume's border without crossing an
    object it touches; it takes the innermost such object's label, the
    one that encloses the least around it. Another object may sit
    inside the hole and keeps its label. A pocket that only two objects
    close off together belongs to neither. object_label None fills the
    holes of every object, a value only that object's. None if
    stopped."""
    from scipy import ndimage

    if labels.ndim != 3:
        raise ValueError('The volume must be 3D')
    if not (np.issubdtype(labels.dtype, np.integer) or
            labels.dtype == bool):
        raise ValueError('Fill Holes needs a label map; the active scalars '
                         f'are {labels.dtype}')
    parts, n = ndimage.label(labels == background_label, structure=FACES)
    if should_stop is not None and should_stop():
        return None
    # The lowest and highest label next to each background part, in the
    # labels' own type (bool as uint8)
    values = labels.view(np.uint8) if labels.dtype == bool else labels
    limits = np.iinfo(values.dtype)
    low = np.full(n + 1, limits.max, dtype=values.dtype)
    high = np.full(n + 1, limits.min, dtype=values.dtype)
    touches = np.zeros(n + 1, dtype=bool)
    for part, label in _across_faces(parts, values, background_label):
        np.minimum.at(low, part, label)
        np.maximum.at(high, part, label)
        touches[part] = True
    # Parts that reach the border are open, not holes
    closed = touches.copy()
    closed[0] = False
    for axis in range(3):
        for end in (0, -1):
            face = [slice(None)] * 3
            face[axis] = end
            closed[np.unique(parts[tuple(face)])] = False
    # Next to one object only: enclosed by it
    owned = closed & (low == high)
    owner = low.copy()
    if should_stop is not None and should_stop():
        return None

    # Next to several objects: the innermost of them that encloses it
    several = closed & (low != high)
    if several.any():
        pairs = [(part[several[part]], label[several[part]])
                 for part, label in _across_faces(parts, values,
                                                  background_label)]
        part = np.concatenate([p for p, _ in pairs])
        label = np.concatenate([q for _, q in pairs])
        # Each candidate's neighbouring parts, grouped by label
        order = np.lexsort((part, label))
        part, label = part[order], label[order]
        candidates, starts = np.unique(label, return_index=True)
        ends = np.r_[starts[1:], len(label)]
        # Every candidate's bounding box, in one pass
        index = np.searchsorted(candidates, values)
        index[index == len(candidates)] = 0
        dense = np.where(candidates[index] == values, index + 1, 0)
        boxes = ndimage.find_objects(dense.astype(np.int32))
        del index, dense
        smallest = np.full(n + 1, np.iinfo(np.int64).max)
        for k, value in enumerate(candidates):
            if should_stop is not None and should_stop():
                return None
            near = np.unique(part[starts[k]:ends[k]])
            region = _enclosures(values, value, boxes[k], parts, near)
            take = (region > 0) & (region < smallest[near])
            owned[near[take]] = True
            owner[near[take]] = value
            smallest[near[take]] = region[take]
    if object_label is not None:
        owned &= owner == object_label
    result = labels.copy(order='F')
    hole = owned[parts]
    result.view(values.dtype)[hole] = owner[parts[hole]]
    return result


class FillHoles(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, which: str = 'all',
                  object_label: int = 1,
                  background_label: int = 0) -> None:
        """Fill the holes in the objects of a label map: background voxels
        an object encloses take its label."""
        labels = dataset.active_scalars
        if labels is None:
            raise RuntimeError('No data array found!')
        if which not in ('all', 'one'):
            raise RuntimeError(f"Unknown choice {which!r}; choose 'all' or "
                               "'one'")
        try:
            result = fill_holes(
                labels, object_label if which == 'one' else None,
                background_label, lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if result is not None:
            dataset.active_scalars = result
