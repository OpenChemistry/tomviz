"""Degree of anisotropy by mean intercept length (MIL).

The mean intercept length along a direction w is the length of test
lines over the number of times they cross the objects' surface, as in
BoneJ and the literature. By stereology (Cauchy and Crofton) lines
cross a surface, per unit length, (1/V) times the integral of |n . w|
over it, so MIL(w) = V / sum(area |n . w|) over the surface's
triangles. Here the surface is the marching cubes surface of the
objects (as in Structure Morphometry), which gives the MIL in every
direction exactly, without sampling lines.

As in BoneJ's Anisotropy, an ellipsoid x^T M x = 1 is fitted to the
points MIL(w) w over many directions, and the degree of anisotropy is
DA = 1 - (smallest eigenvalue of M) / (largest): 0 for an isotropic
structure, towards 1 for a strongly oriented one (Harrigan and Mann,
J. Mater. Sci. 19:761, 1984; Odgaard, Bone 20:315, 1997).
"""

import functools
from typing import Optional

import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset

COLUMNS = ['Degree of Anisotropy', 'Longest MIL', 'Middle MIL',
           'Shortest MIL', 'Longest X', 'Longest Y', 'Longest Z',
           'Shortest X', 'Shortest Y', 'Shortest Z']
# Directions over the half sphere: the MIL of w and -w are the same
DIRECTIONS = 2000
# Slices at a time
SLAB = 64
# The longest MIL fitted, in box diagonals: past it a direction all but
# parallel to a flat surface would swamp the fit
LONGEST = 1e4
# Ellipsoid axes this many times longer than the shortest are unbounded
UNBOUNDED = 1e3


def directions(count: int = DIRECTIONS) -> np.ndarray:
    """count unit vectors spread evenly over the half sphere z >= 0
    (a Fibonacci lattice)."""
    i = np.arange(count) + 0.5
    z = i / count
    phi = i * np.pi * (3 - np.sqrt(5))
    r = np.sqrt(1 - z * z)
    return np.stack([r * np.cos(phi), r * np.sin(phi), z], axis=1)


@functools.lru_cache(maxsize=8)
def _projections(spacing: tuple[float, float, float],
                 count: int) -> np.ndarray:
    """For each of the 256 cases of a cell's corners (bit 4 i + 2 j + k
    for corner (i, j, k)), the sum over its marching cubes triangles of
    area |n . w|, for each of count directions w: shape (256, count)."""
    from skimage import measure

    w = directions(count)
    table = np.zeros((256, len(w)))
    corners = np.arange(8)
    for case in range(1, 255):
        cell = ((case >> corners) & 1).astype(np.float32).reshape(2, 2, 2)
        verts, faces, _, _ = measure.marching_cubes(cell, 0.5,
                                                    spacing=spacing)
        a, b, c = (verts[faces[:, k]].astype(np.float64) for k in range(3))
        # Half the cross product: the area times the unit normal
        weighted = np.cross(b - a, c - a) / 2
        table[case] = np.abs(weighted @ w.T).sum(axis=0)
    return table


def cases(mask: np.ndarray, valid: Optional[np.ndarray] = None) -> np.ndarray:
    """How many cells of mask (2 by 2 by 2 voxels) are in each of the 256
    cases, counting only cells whose 8 voxels are all valid."""
    m = np.asarray(mask, dtype=bool)
    counts = np.zeros(256, dtype=np.int64)
    if min(m.shape) < 2:
        return counts
    n = m.shape[2]
    for z0 in range(0, n - 1, SLAB):
        part = slice(z0, min(n, z0 + SLAB + 1))
        block = m[:, :, part].view(np.uint8)
        cells = tuple(s - 1 for s in block.shape)
        case = np.zeros(cells, dtype=np.uint8)
        inside = np.ones(cells, dtype=bool)
        for i in (0, 1):
            for j in (0, 1):
                for k in (0, 1):
                    corner = (slice(i, i + cells[0]), slice(j, j + cells[1]),
                              slice(k, k + cells[2]))
                    case |= block[corner] << np.uint8(4 * i + 2 * j + k)
                    if valid is not None:
                        inside &= valid[:, :, part][corner]
        counts += np.bincount(case[inside], minlength=256)
    return counts


def mean_intercept_length(mask: np.ndarray, count: int = DIRECTIONS,
                          spacing: tuple[float, float, float] = (1.0, 1.0,
                                                                 1.0),
                          valid: Optional[np.ndarray] = None) -> np.ndarray:
    """MIL(w) of the objects in mask (axes x, y, z), in the units of
    spacing, for directions(count), over the cells between the voxel
    centres (where the surface is) whose voxels are all valid; inf where
    no line meets the surface."""
    spacing = tuple(float(s) for s in spacing)
    counts = cases(mask, valid)
    volume = float(counts.sum() * np.prod(spacing))
    crossings = counts @ _projections(spacing, count)
    with np.errstate(divide='ignore', invalid='ignore'):
        return volume / crossings


def fabric(points: np.ndarray) -> np.ndarray:
    """The symmetric M of the ellipsoid x^T M x = 1 through points (n by
    3) by least squares."""
    x, y, z = points.T
    rows = np.stack([x * x, y * y, z * z, 2 * x * y, 2 * x * z, 2 * y * z],
                    axis=1)
    a, b, c, d, e, f = np.linalg.lstsq(rows, np.ones(len(points)),
                                       rcond=None)[0]
    return np.array([[a, d, e], [d, b, f], [e, f, c]])


def anisotropy(mask: np.ndarray,
               spacing: tuple[float, float, float] = (1.0, 1.0, 1.0),
               valid: Optional[np.ndarray] = None) -> dict[str, float]:
    """The table's values: DA, the ellipsoid's radii (the MIL along its
    axes) from longest to shortest, and the directions of the longest
    and the shortest (unit vectors in x, y, z, with their largest
    component positive). Axes over UNBOUNDED times the shortest are
    inf, as for plates through the whole volume (DA 1); the longest
    direction is then NaN if two axes are. NaN if the objects have no
    surface among the valid voxels or no ellipsoid fits."""
    w = directions()
    mil = mean_intercept_length(mask, DIRECTIONS, spacing, valid)
    if not (mil < np.inf).any():
        return dict.fromkeys(COLUMNS, np.nan)
    diagonal = np.linalg.norm([s * d for s, d in zip(mask.shape, spacing)])
    mil = np.minimum(mil, LONGEST * diagonal)
    values, vectors = np.linalg.eigh(fabric(mil[:, None] * w))
    if values[2] <= 0:
        return dict.fromkeys(COLUMNS, np.nan)
    # An unbounded MIL fits an eigenvalue of about 0, or a little below
    # (a hyperboloid) when the structure is not quite ellipsoidal
    values = np.where(values < values[2] / UNBOUNDED ** 2, 0, values)
    with np.errstate(divide='ignore'):
        radii = 1 / np.sqrt(values)

    def oriented(v: np.ndarray) -> list[float]:
        return list(v * np.sign(v[np.argmax(np.abs(v))]))

    longest = oriented(vectors[:, 0]) if values[1] > 0 else [np.nan] * 3
    return dict(zip(COLUMNS, [1 - values[0] / values[2], *radii, *longest,
                              *oriented(vectors[:, 2])]))


class DegreeOfAnisotropy(tomviz.operators.Operator):

    def transform(self, dataset: Dataset, threshold: float = 0.5) -> dict:
        """Measure the degree of anisotropy of the surface between the
        voxels at or above threshold and those below."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if scalars.ndim != 3 or min(scalars.shape) < 2:
            raise RuntimeError('The volume must be 3D, at least 2 voxels '
                               'along each axis')
        # Cells with a NaN voxel are left out
        valid = np.isfinite(scalars)
        with np.errstate(invalid='ignore'):
            mask = scalars >= threshold
        spacing = dataset.spacing
        spacing = (1.0, 1.0, 1.0) if spacing is None else \
            tuple(float(s) for s in spacing)
        values = anisotropy(mask, spacing,
                            None if valid.all() else valid)
        table = np.array([[values[c] for c in COLUMNS]])
        return {'anisotropy': tomviz.utils.make_spreadsheet(COLUMNS, table)}
