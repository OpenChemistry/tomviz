"""Shape measurements of every labelled object, with NumPy and SciPy.

Surface area uses Crofton's formula, as MorphoLibJ does (Legland, Kieu
and Devaux, Image Anal. Stereol. 26:83, 2007): lines along 13 lattice
directions cross an object's boundary, and on average over directions a
line crosses a surface twice per unit of its projected area. Each
direction's count is weighted by its share of the sphere of directions
(its spherical Voronoi cell), worked out for the voxel size, so voxels
need not be cubic. On cubic voxels, balls come out within 0.5 % of
4 pi r^2 from a radius of 10 voxels; on voxels up to 3 times longer one
way, within 2 % from a radius of 10 of the longest side. Flat faces
along the axes come out 10 to 15 % low.

The ellipsoid axes are those of the solid ellipsoid with the object's
second moments: the variance along a semi-axis a is a^2 / 5.
"""

from concurrent.futures import ThreadPoolExecutor
import os
from typing import Callable

import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset

DIRECTIONS = [(1, 0, 0), (0, 1, 0), (0, 0, 1),
              (1, 1, 0), (1, -1, 0), (1, 0, 1), (1, 0, -1), (0, 1, 1),
              (0, 1, -1), (1, 1, 1), (1, 1, -1), (1, -1, 1), (1, -1, -1)]
# Labels above this are refused: the table holds float32, which counts
# whole numbers exactly up to 2^24.
MAX_LABEL = 1 << 24
# Voxels per block for the moments
BLOCK = 1 << 22
COLUMNS = ['Label', 'Volume', 'Surface Area', 'Equivalent Diameter',
           'Sphericity', 'Major Axis', 'Intermediate Axis', 'Minor Axis',
           'Centroid X', 'Centroid Y', 'Centroid Z', 'Touches Border']


def crofton_weights(spacing: np.ndarray) -> np.ndarray:
    """Each direction's share of the sphere: the area of the spherical
    Voronoi cells of its two unit vectors, one each way, as MorphoLibJ
    computes them."""
    from scipy.spatial import SphericalVoronoi

    steps = np.array(DIRECTIONS, dtype=float) * spacing
    steps /= np.linalg.norm(steps, axis=1)[:, None]
    areas = SphericalVoronoi(np.vstack([steps, -steps])).calculate_areas()
    return (areas[:len(steps)] + areas[len(steps):]) / (4 * np.pi)


def _shifted(shape: tuple[int, ...], step: tuple[int, int, int],
             forward: bool) -> tuple[slice, ...]:
    """The voxels v with v + step inside (forward), or v - step inside."""
    sign = 1 if forward else -1
    return tuple(slice(max(0, -sign * s), n - max(0, sign * s))
                 for s, n in zip(step, shape))


def _on_faces(labels: np.ndarray, step: tuple[int, int, int], n: int,
              forward: bool) -> np.ndarray:
    """Per label, the voxels v with v + step (forward) or v - step outside
    the array: the faces the step leaves through, without overlaps."""
    sign = 1 if forward else -1
    region = [slice(None)] * 3
    count = np.zeros(n, dtype=np.int64)
    for axis, s in enumerate(step):
        if s == 0:
            continue
        end = labels.shape[axis] - 1 if sign * s > 0 else 0
        face = list(region)
        face[axis] = slice(end, end + 1)
        count += np.bincount(labels[tuple(face)].ravel(order='K'),
                             minlength=n)
        # The rest of the faces leave this one out
        region[axis] = (slice(0, end) if end else
                        slice(1, labels.shape[axis]))
    return count


def _crossings(labels: np.ndarray, step: tuple[int, int, int], n: int,
               z0: int, z1: int) -> np.ndarray:
    """Per label, the neighbours v, v + step with different labels, for
    v in slices z0 to z1 of the last axis of the region where both are
    inside."""
    a = _shifted(labels.shape, step, True)
    b = _shifted(labels.shape, step, False)
    first = labels[a[0], a[1], a[2].start + z0:a[2].start + z1]
    second = labels[b[0], b[1], b[2].start + z0:b[2].start + z1]
    cross = first != second
    return (np.bincount(first[cross], minlength=n) +
            np.bincount(second[cross], minlength=n))


def surface_areas(labels: np.ndarray, spacing: np.ndarray, n: int,
                  should_stop: Callable[[], bool] | None = None,
                  threads: int = 1,
                  progress: Callable[[float], None] | None = None
                  ) -> np.ndarray | None:
    """Surface area of labels 0 to n - 1 (0 is background and gets 0).
    Outside the array counts as background. progress(fraction) after
    each direction."""
    weights = crofton_weights(spacing)
    voxel = float(np.prod(spacing))
    area = np.zeros(n)
    with ThreadPoolExecutor(threads) as pool:
        for k, (step, weight) in enumerate(zip(DIRECTIONS, weights)):
            if should_stop is not None and should_stop():
                return None
            depth = labels.shape[2] - abs(step[2])
            # Each piece counts into arrays of n, so not too many pieces
            pieces = min(depth, 4 * threads, max(1, labels.size // (8 * n)))
            cuts = np.linspace(0, depth, pieces + 1)
            cuts = cuts.astype(int)
            crossings = sum(pool.map(
                lambda z, step=step: _crossings(labels, step, n, *z),
                zip(cuts[:-1], cuts[1:])))
            crossings += _on_faces(labels, step, n, True)
            crossings += _on_faces(labels, step, n, False)
            length = np.linalg.norm(np.array(step) * spacing)
            area += 2 * weight * crossings * voxel / length
            if progress is not None:
                progress((k + 1) / len(DIRECTIONS))
    area[0] = 0
    return area


def _block_moments(labels: np.ndarray, spacing: np.ndarray, n: int,
                   z0: int, z1: int) -> np.ndarray:
    """Sums of 1, x, y, z and their products over the labelled voxels of
    slices z0 to z1 of the last axis: (n, 10), in physical units."""
    nx, ny, _ = labels.shape
    flat = labels[:, :, z0:z1].ravel(order='F')
    where = np.flatnonzero(flat)
    which = flat[where]
    x, rest = np.divmod(where, nx)[::-1]
    y, z = np.divmod(rest, ny)[::-1]
    coords = [x * spacing[0], y * spacing[1], (z + z0) * spacing[2]]
    sums = np.zeros((n, 10))
    sums[:, 0] = np.bincount(which, minlength=n)
    column = 1
    for i in range(3):
        sums[:, column] = np.bincount(which, coords[i], minlength=n)
        column += 1
    for i in range(3):
        for j in range(i, 3):
            sums[:, column] = np.bincount(which, coords[i] * coords[j],
                                          minlength=n)
            column += 1
    return sums


def moments(labels: np.ndarray, spacing: np.ndarray, n: int,
            should_stop: Callable[[], bool] | None = None,
            threads: int = 1
            ) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Voxel counts (n), centroids (n, 3) and covariances (n, 3, 3) of
    labels 0 to n - 1 (0 itself is not counted), in physical units."""
    nx, ny, nz = labels.shape
    per = max(1, BLOCK // (nx * ny))
    sums = np.zeros((n, 10))
    with ThreadPoolExecutor(threads) as pool:
        starts = range(0, nz, per * threads)
        for start in starts:
            if should_stop is not None and should_stop():
                return None
            blocks = [(z0, min(nz, z0 + per)) for z0 in
                      range(start, min(nz, start + per * threads), per)]
            sums += sum(pool.map(
                lambda z: _block_moments(labels, spacing, n, *z), blocks))
    count = sums[:, 0]
    some = np.maximum(count, 1)
    centroid = sums[:, 1:4] / some[:, None]
    second = np.zeros((n, 3, 3))
    column = 4
    for i in range(3):
        for j in range(i, 3):
            second[:, i, j] = (sums[:, column] / some -
                               centroid[:, i] * centroid[:, j])
            second[:, j, i] = second[:, i, j]
            column += 1
    # A voxel is a box, not a point
    second += np.diag(np.asarray(spacing) ** 2 / 12)
    return count, centroid, second


def measure(labels: np.ndarray, spacing: tuple[float, ...],
            progress: Callable[[float], None] | None = None,
            should_stop: Callable[[], bool] | None = None,
            threads: int = 1) -> np.ndarray | None:
    """A row of COLUMNS for every label present but 0, in label order.
    A mask (bool) is one object, label 1."""
    if labels.ndim != 3:
        raise ValueError('The volume must be 3D')
    if labels.dtype == bool:
        labels = labels.view(np.uint8)
    if not np.issubdtype(labels.dtype, np.integer):
        raise ValueError('The volume must hold integer labels; label it '
                         'first, for example with Connected Components')
    if labels.size == 0:
        return np.zeros((0, len(COLUMNS)))
    if labels.min() < 0:
        raise ValueError('Labels must not be negative')
    top = int(labels.max())
    if top >= MAX_LABEL:
        raise ValueError(f'Labels go up to {top}; number them from 1, for '
                         'example with Connected Components')
    spacing = np.asarray(spacing, dtype=float)
    # Number the labels present 1, 2, ..., so that the work follows the
    # number of objects, not the largest label
    seen = np.zeros(top + 1, dtype=bool)
    seen[labels.ravel(order='K')] = True
    seen[0] = True
    ids = np.flatnonzero(seen)  # ids[k] is the label numbered k
    if len(ids) < top + 1:
        lookup = (np.cumsum(seen) - 1).astype(np.int32)
        labels = lookup[labels]
    elif labels.dtype == np.uint64:  # bincount needs a safe cast to intp
        labels = labels.astype(np.int64)
    n = len(ids)
    result = moments(labels, spacing, n, should_stop, threads)
    if result is None:
        return None
    count, centroid, covariance = result
    if progress is not None:
        progress(0.3)

    def part(fraction: float) -> None:
        if progress is not None:
            progress(0.3 + 0.6 * fraction)

    area = surface_areas(labels, spacing, n, should_stop, threads, part)
    if area is None:
        return None
    faces = np.zeros(n, dtype=bool)
    for axis in range(3):
        for end in (0, -1):
            face = [slice(None)] * 3
            face[axis] = end
            faces[np.unique(labels[tuple(face)])] = True

    present = np.flatnonzero(count[1:]) + 1
    volume = count[present] * np.prod(spacing)
    diameter = np.cbrt(6 * volume / np.pi)
    sphericity = np.pi * diameter ** 2 / area[present]
    semi = np.sqrt(5 * np.clip(np.linalg.eigvalsh(covariance[present]),
                               0, None))[:, ::-1]
    table = np.column_stack([
        ids[present], volume, area[present], diameter, sphericity,
        2 * semi, centroid[present], faces[present]])
    if progress is not None:
        progress(1.0)
    return table


class LabelObjectShape(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset,
                  max_threads: int = 8) -> dict | None:
        """Measure the size and shape of every labelled object."""
        labels = dataset.active_scalars
        if labels is None:
            raise RuntimeError('No scalars found!')
        self.progress.maximum = 100
        self.progress.value = 0
        self.progress.message = 'Measuring the objects'

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        try:
            spacing = dataset.spacing
            if spacing is None:
                spacing = (1.0, 1.0, 1.0)
            table = measure(labels, tuple(spacing), progress,
                            lambda: self.canceled,
                            threads=max(1, min(max_threads,
                                               os.cpu_count() or 1)))
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if table is None:
            return None
        return {'shapes': tomviz.utils.make_spreadsheet(COLUMNS, table)}
