"""Open and closed porosity, percolation, and a porosity profile.

A pore is a connected part (through faces) of the pore phase. It is
open if it reaches one of the chosen faces of the volume, and closed if
it does not. NaN voxels are outside the sample: with any face chosen, a
pore next to them is open too. The pore space percolates along an axis
if one pore reaches both faces across that axis. Air around the sample
counts as pores, so crop it away or set it to NaN first.

As in Bruker's CT-Analyser, total and open porosity are shares of the
whole volume (without NaN), and closed porosity is the share of closed
pores in the solid and closed pores together.
"""

from typing import Callable

import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset

# Face neighbours
FACES = np.array([[[0, 0, 0], [0, 1, 0], [0, 0, 0]],
                  [[0, 1, 0], [1, 1, 1], [0, 1, 0]],
                  [[0, 0, 0], [0, 1, 0], [0, 0, 0]]], dtype=bool)
AXES = ('x', 'y', 'z')
SOLID, OPEN, CLOSED, OUTSIDE = 0, 1, 2, 3
COLUMNS = ['Total Porosity (%)', 'Open Porosity (%)',
           'Closed Porosity (%)', 'Closed Pores', 'Percolates X',
           'Percolates Y', 'Percolates Z']
PROFILE_COLUMNS = ['Position', 'Pores (% of slice)',
                   'Open Pores (% of slice)', 'Closed Pores (% of slice)']


def _face(array: np.ndarray, axis: int, end: int) -> np.ndarray:
    """The labels on one face of the volume."""
    index = [slice(None)] * 3
    index[axis] = end
    return np.unique(array[tuple(index)])


def classify(pores: np.ndarray, open_to: str = 'any',
             outside: np.ndarray | None = None,
             should_stop: Callable[[], bool] | None = None
             ) -> tuple[np.ndarray, int, list[bool]] | None:
    """For a 3D mask of the pore phase: a uint8 map of SOLID, OPEN,
    CLOSED and OUTSIDE voxels, the number of closed pores, and whether
    the pores percolate along x, y and z. open_to is 'any' (any face of
    the volume, or the outside), or 'x', 'y' or 'z' (the two faces
    across that axis). outside, if given, marks voxels outside the
    sample, which are not pores. None if stopped."""
    from scipy import ndimage

    if pores.ndim != 3:
        raise ValueError('The volume must be 3D')
    if open_to != 'any' and open_to not in AXES:
        raise ValueError(f"Unknown faces {open_to!r}; choose 'any', 'x', "
                         "'y' or 'z'")
    if outside is not None:
        pores = pores & ~outside
    parts, n = ndimage.label(pores, structure=FACES)
    if should_stop is not None and should_stop():
        return None
    reaches = np.zeros(n + 1, dtype=bool)
    percolates = []
    for axis in range(3):
        first, last = _face(parts, axis, 0), _face(parts, axis, -1)
        if open_to in ('any', AXES[axis]):
            reaches[first] = True
            reaches[last] = True
        percolates.append(bool(np.intersect1d(first[first > 0],
                                              last[last > 0]).size))
    if open_to == 'any' and outside is not None and outside.any():
        near = ndimage.binary_dilation(outside, structure=FACES)
        reaches[np.unique(parts[near])] = True
    reaches[0] = False
    kind = np.full(n + 1, CLOSED, dtype=np.uint8)
    kind[reaches] = OPEN
    kind[0] = SOLID
    kinds = kind[parts]
    if outside is not None:
        kinds[outside] = OUTSIDE
    return kinds, n - int(reaches.sum()), percolates


class Porosity(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, threshold: float = 0.5,
                  phase: str = 'below', open_to: str = 'any',
                  profile_axis: str = 'z') -> dict | None:
        """Split the pores into open and closed ones, and measure the
        porosity."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if phase not in ('above', 'below'):
            raise RuntimeError(f"Unknown phase {phase!r}; choose 'above' or "
                               "'below'")
        if profile_axis not in AXES:
            raise RuntimeError(f"Unknown axis {profile_axis!r}; choose 'x', "
                               "'y' or 'z'")
        self.progress.maximum = 3
        self.progress.value = 0
        self.progress.message = 'Finding the pores'
        pores = scalars < threshold if phase == 'below' else \
            scalars >= threshold
        outside = np.isnan(scalars) if np.issubdtype(scalars.dtype,
                                                     np.floating) else None
        try:
            result = classify(pores, open_to, outside, lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if result is None:
            return None
        kinds, closed_pores, percolates = result
        del pores, outside
        self.progress.value = 2
        self.progress.message = 'Measuring the porosity'

        k = AXES.index(profile_axis)
        others = tuple(a for a in range(3) if a != k)
        counts = [np.count_nonzero(kinds == kind, axis=others)
                  for kind in (SOLID, OPEN, CLOSED)]
        solid, open_, closed = (int(c.sum()) for c in counts)
        whole = solid + open_ + closed
        with np.errstate(invalid='ignore', divide='ignore'):
            table = np.array([[100 * (open_ + closed) / np.float64(whole),
                               100 * open_ / np.float64(whole),
                               100 * closed / np.float64(solid + closed),
                               closed_pores, *percolates]])
            slices = np.sum(counts, axis=0).astype(np.float64)
            shares = [100 * c / slices for c in counts[1:]]
        spacing = dataset.spacing if dataset.spacing is not None else (
            1.0, 1.0, 1.0)
        position = np.arange(scalars.shape[k]) * spacing[k]
        rows = np.column_stack([position, shares[0] + shares[1], *shares])

        child = dataset.create_child_dataset()
        child.set_scalars('Pores', np.asfortranarray(kinds))
        child.active_name = 'Pores'
        self.progress.value = 3
        return {
            'pores': child,
            'porosity': tomviz.utils.make_spreadsheet(COLUMNS, table),
            'porosity_profile': tomviz.utils.make_spreadsheet(
                PROFILE_COLUMNS, rows,
                axes_labels=(f'Position along {profile_axis.upper()}',
                             'Pores (% of slice)')),
        }
