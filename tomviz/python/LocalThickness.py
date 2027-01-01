"""Local thickness: every voxel of a structure gets the diameter of the
largest ball that contains it and fits inside the structure
(Hildebrand and Ruegsegger, J. Microsc. 185, 67, 1997).

The balls are centered on voxels, with radius the distance to the nearest
voxel outside the structure, so a ball holds the voxels strictly closer to
its center than that. Every ball is painted with its diameter, largest
last, after dropping balls that a neighbouring ball contains on the voxel
grid (Dougherty and Kunzelmann, Microsc. Microanal. 13, 1678, 2007).
The result is exact for that definition. Thicknesses come in steps of the
voxel grid: a plate 9 or 10 voxels thick measures 10.
"""

from collections.abc import Callable
import itertools

import numpy as np
import scipy.ndimage

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset

# Offsets painted per array operation (about 32 MB of index arrays).
CHUNK = 1 << 22
# Painting writes about 3e8 voxels per second on one CPU core: refuse
# work that would take much more than half an hour, and balls so large
# that their offsets alone take gigabytes.
MAX_WRITES = 10 ** 12
MAX_RADIUS = 200


class TooMuchWork(ValueError):
    pass


def _squared_distances(mask: np.ndarray) -> np.ndarray:
    """Squared distance from every voxel of mask to the nearest False
    voxel, as int32 (exact: computed from the nearest voxel's indices)."""
    nearest = np.empty((3,) + mask.shape, dtype=np.int32)
    scipy.ndimage.distance_transform_edt(mask, return_distances=False,
                                         return_indices=True,
                                         indices=nearest)
    d2 = np.empty(mask.shape, dtype=np.int32)
    y, x = np.ogrid[:mask.shape[1], :mask.shape[2]]
    for z in range(mask.shape[0]):
        d2[z] = ((nearest[0, z] - z) ** 2 + (nearest[1, z] - y) ** 2 +
                 (nearest[2, z] - x) ** 2)
    return d2


def _lattice(max_k: int) -> tuple[np.ndarray, np.ndarray]:
    """Integer offsets p with |p|^2 < max_k as int16, sorted by |p|^2, and
    their squared lengths. The ball of squared radius k is the prefix of
    the points with |p|^2 < k."""
    r = int(np.ceil(np.sqrt(max_k)))
    y, x = np.ogrid[-r:r + 1, -r:r + 1]
    points, lengths = [], []
    for z in range(-r, r + 1):
        n2 = z * z + y * y + x * x
        iy, ix = np.nonzero(n2 < max_k)
        points.append(np.stack([np.full(iy.size, z), iy - r, ix - r],
                               axis=1).astype(np.int16))
        lengths.append(n2[iy, ix].astype(np.int32))
    points, n2 = np.concatenate(points), np.concatenate(lengths)
    order = np.argsort(n2, kind='stable')
    return points[order], n2[order]


def _ridge(d2: np.ndarray, points: np.ndarray, n2: np.ndarray,
           should_stop: Callable[[], bool] | None = None
           ) -> np.ndarray | None:
    """The voxels whose ball no 26-neighbour's ball contains. d2: squared
    distances, 0 outside the structure. None if stopped."""
    keys = np.arange(int(d2.max()) + 1)
    last = np.searchsorted(n2, keys, side='left') - 1  # end of each ball
    keep = d2 > 0
    padded = np.pad(d2, 1)
    shape = d2.shape
    for off in itertools.product((-1, 0, 1), repeat=3):
        if off == (0, 0, 0):
            continue
        if should_stop is not None and should_stop():
            return None
        # The squared radius a ball at -off needs to hold the ball of
        # squared radius k at the origin: one more than the farthest of
        # its points.
        f = np.zeros(len(points), dtype=np.int32)
        for axis, o in enumerate(off):
            f += (points[:, axis].astype(np.int32) + o) ** 2
        farthest = np.maximum.accumulate(f)
        need = np.where(last >= 0, farthest[np.maximum(last, 0)] + 1, 0)
        neighbour = padded[tuple(slice(1 + o, 1 + o + n)
                                 for o, n in zip(off, shape))]
        keep &= neighbour < need.astype(np.int32)[d2]
    return keep


def local_thickness(
        mask: np.ndarray,
        progress: Callable[[float], None] | None = None,
        should_stop: Callable[[], bool] | None = None) -> np.ndarray | None:
    """Local thickness in voxels of the True voxels of mask, 0 elsewhere,
    as float32 in Fortran order. Voxels outside the array do not count as
    outside the structure. progress(fraction) is called as it goes;
    should_stop() is polled, and when it says True this returns None.
    Raises ValueError if no voxel is outside the structure, and
    TooMuchWork (a ValueError) if the structure is too thick for the
    voxel grid."""
    mask = np.asarray(mask, dtype=bool)
    if mask.ndim != 3:
        raise ValueError('The volume must be 3D')
    if not mask.any():
        return np.zeros(mask.shape, dtype=np.float32, order='F')
    if mask.all():
        raise ValueError('No voxel lies outside the structure; check the '
                         'threshold and the phase')
    d2 = _squared_distances(mask)
    if progress is not None:
        progress(0.05)
    radius = float(np.sqrt(d2.max()))
    if radius > MAX_RADIUS:
        raise TooMuchWork(
            f'The structure is up to {2 * radius:.0f} voxels thick, more '
            f'than this can measure ({2 * MAX_RADIUS}); bin the volume, or '
            'crop it to the sample')
    points, n2 = _lattice(int(d2.max()))
    ridge = _ridge(d2, points, n2, should_stop)
    if ridge is None:
        return None
    centers = np.argwhere(ridge)
    del ridge
    k = d2[tuple(centers.T)]
    del d2
    order = np.argsort(k, kind='stable')
    centers, k = centers[order], k[order]
    sizes = np.searchsorted(n2, k, side='left')
    total = float(sizes.sum())
    if total > MAX_WRITES:
        raise TooMuchWork(
            f'Measuring this would take {total / 3e8 / 3600:.0f} hours or '
            'more: it has large open regions. Crop the volume to the '
            'sample, so that the air around it is not measured, or bin it')
    if progress is not None:
        progress(0.1)

    # Pad so that balls never leave the array: no bounds checks.
    pad = int(np.ceil(np.sqrt(k[-1])))
    out = np.zeros(tuple(n + 2 * pad for n in mask.shape), dtype=np.float32)
    strides = np.array([out.shape[1] * out.shape[2], out.shape[2], 1])
    offsets = points.astype(np.int64) @ strides
    flat_out = out.reshape(-1)
    flat_centers = (centers + pad) @ strides
    done = 0.0
    starts = np.flatnonzero(np.r_[True, k[1:] != k[:-1]])
    ends = np.r_[starts[1:], len(k)]
    # Smallest balls first, so each voxel keeps the largest.
    for s, e in zip(starts, ends):
        ball = offsets[:sizes[s]]
        diameter = np.float32(2 * np.sqrt(k[s]))
        per = max(1, CHUNK // len(ball))
        for a in range(s, e, per):
            if should_stop is not None and should_stop():
                return None
            b = min(e, a + per)
            flat_out[(flat_centers[a:b, None] + ball).ravel()] = diameter
            done += (b - a) * len(ball)
            if progress is not None:
                progress(0.1 + 0.9 * done / total)
    return np.asfortranarray(out[tuple(slice(pad, pad + n)
                                       for n in mask.shape)])


class LocalThickness(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, threshold: float = 0.5,
                  phase: str = 'above') -> dict | None:
        """Measure the local thickness of the voxels at or above the
        threshold (phase 'above'), or below it ('below', for pores), in
        the units of the voxel size."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if phase not in ('above', 'below'):
            raise ValueError(f"Unknown phase {phase!r}; choose 'above' or "
                             "'below'")
        spacing = np.asarray(dataset.spacing, dtype=float)
        if not np.allclose(spacing, spacing[0], rtol=1e-3):
            raise RuntimeError(
                'Local thickness needs cubic voxels, but the voxel size is '
                f'{tuple(spacing)}; resample the volume first')
        # NaN is in neither phase.
        mask = (scalars >= threshold if phase == 'above'
                else scalars < threshold)

        self.progress.maximum = 100
        self.progress.value = 0
        self.progress.message = 'Measuring local thickness'

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        try:
            thickness = local_thickness(mask, progress=progress,
                                        should_stop=lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if thickness is None:
            return None
        thickness *= np.float32(spacing[0])

        values = thickness[mask]
        if values.size:
            row = [values.mean(), values.std(), values.max()]
        else:
            row = [0.0, 0.0, 0.0]
        table = tomviz.utils.make_spreadsheet(
            ['Mean Thickness', 'Standard Deviation', 'Maximum Thickness'],
            np.array([row]))

        child = dataset.create_child_dataset()
        child.active_scalars = thickness
        return {'thickness_map': child, 'thickness': table}
