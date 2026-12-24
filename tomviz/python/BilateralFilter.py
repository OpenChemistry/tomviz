"""Bilateral filter (Tomasi and Manduchi, 1998) for volumes.

Each voxel becomes a mean of its neighbours, weighted by a Gaussian of
their distance (in voxels) and a Gaussian of their difference in value,
so noise is smoothed but the edges between phases, where the values
differ by much more than the noise, are kept. Neighbours outside the
volume do not count. The volume is filtered in blocks on parallel
threads; each block carries its neighbours, so the result is the same
as filtering the whole volume at once.
"""

import itertools
import math
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, Optional

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# Voxels along each side of a block, its neighbours included: about 30
# bytes per voxel of a block, so 60 MB per thread
BLOCK = 128
# The edge contrast, in noise levels, when not given
CONTRAST = 4.0


def available_cpus() -> int:
    # Same as tomviz.projectors.backproject_cpu.default_threads, repeated
    # here because that module does not exist in external environments.
    if hasattr(os, 'sched_getaffinity'):
        return max(1, len(os.sched_getaffinity(0)))
    return os.cpu_count() or 1


def estimate_noise(volume: np.ndarray) -> float:
    """The standard deviation of Gaussian noise in volume, from the
    median absolute value of its finest Haar wavelet coefficients in all
    three directions (Donoho and Johnstone, 1994), which the structure
    barely reaches. For floating point data, coefficients of exactly 0,
    from regions of one value such as a mask outside the sample, are left
    out. Axes of length 1, as in a single slice, are skipped."""
    d = volume
    axes = 0
    for axis in range(volume.ndim):
        n = d.shape[axis] // 2 * 2
        if n == 0:
            continue
        even = d[(slice(None),) * axis + (slice(0, n, 2),)]
        odd = d[(slice(None),) * axis + (slice(1, n, 2),)]
        d = np.subtract(even, odd, dtype=np.float32)
        axes += 1
    if axes == 0:
        return 0.0
    d = np.abs(d.ravel())
    if np.issubdtype(volume.dtype, np.floating):
        d = d[d != 0]
    if d.size == 0:
        return 0.0
    # Each difference over sqrt 2, for an orthonormal wavelet
    return float(np.median(d) / np.sqrt(2.0 ** axes) / 0.6745)


def offsets(sigma: float) -> tuple[np.ndarray, np.ndarray]:
    """The neighbour offsets within 2 sigma (the centre included) and
    their spatial weights."""
    r = max(1, math.ceil(2 * sigma))
    grid = np.mgrid[-r:r + 1, -r:r + 1, -r:r + 1].reshape(3, -1).T
    d2 = (grid ** 2).sum(axis=1)
    keep = d2 <= (2 * sigma) ** 2 + 1e-9
    keep[d2 == 0] = True
    return grid[keep], np.exp(-d2[keep] / (2 * sigma ** 2))


def bilateral_block(block: np.ndarray, sigma: float, contrast: float,
                    halo: int, stop: Optional[threading.Event] = None
                    ) -> Optional[np.ndarray]:
    """Filter the voxels of block (float32, NaN outside the volume) at
    least halo away from its sides; None if stop was set. The sums run
    over differences from each voxel, so that an offset in the data costs
    no precision."""
    inner = tuple(s - 2 * halo for s in block.shape)
    centre = block[halo:halo + inner[0], halo:halo + inner[1],
                   halo:halo + inner[2]]
    total = np.zeros(inner, dtype=np.float32)
    weights = np.zeros(inner, dtype=np.float32)
    inverse = np.float32(1 / contrast)
    for (i, j, k), spatial in zip(*offsets(sigma)):
        if stop is not None and stop.is_set():
            return None
        other = block[halo + i:halo + i + inner[0],
                      halo + j:halo + j + inner[1],
                      halo + k:halo + k + inner[2]]
        # In contrasts; NaN outside the volume, which then weighs 0
        t = np.nan_to_num((other - centre) * inverse, copy=False)
        w = np.exp(np.float32(-0.5) * t * t) * np.float32(spatial)
        w[np.isnan(other)] = 0
        total += w * t
        weights += w
    return centre + total / weights * np.float32(contrast)


def bilateral(volume: np.ndarray, sigma: float, contrast: float,
              threads: int = 8,
              progress: Optional[Callable[[float], None]] = None,
              should_stop: Optional[Callable[[], bool]] = None
              ) -> Optional[np.ndarray]:
    """Bilateral filter volume (any layout) with a spatial Gaussian of
    sigma voxels and a Gaussian of contrast in the values. Returns a
    float32 array of the same shape and layout, or None if should_stop
    said to stop. progress and should_stop are called from this thread
    only."""
    if not np.isfinite(volume).all():
        raise ValueError('The volume contains NaN or infinite values; fix or '
                         'remove those voxels first')
    if sigma < 0.5:
        raise ValueError('The smoothing must be at least 0.5 voxels, which '
                         'reaches the 6 face neighbours')
    if not contrast > 0:
        raise ValueError('The edge contrast must be positive')
    # Work on the C-ordered view: Tomviz keeps volumes in Fortran order
    fortran = np.isfortran(volume)
    source = volume.T if fortran else volume
    out = np.empty(source.shape, dtype=np.float32)
    halo = max(1, math.ceil(2 * sigma))
    core = max(BLOCK - 2 * halo, 16)
    threads = max(1, int(threads))
    starts = [range(0, n, core) for n in source.shape]
    blocks = list(itertools.product(*starts))
    stop = threading.Event()

    def work(corner: tuple[int, ...]) -> None:
        if stop.is_set():
            return
        inner = tuple(slice(a, min(a + core, n))
                      for a, n in zip(corner, source.shape))
        # The block and its neighbours, NaN outside the volume
        shape = tuple(s.stop - s.start + 2 * halo for s in inner)
        block = np.full(shape, np.nan, dtype=np.float32)
        lo = [max(s.start - halo, 0) for s in inner]
        hi = [min(s.stop + halo, n) for s, n in zip(inner, source.shape)]
        at = tuple(slice(a - s.start + halo, b - s.start + halo)
                   for a, b, s in zip(lo, hi, inner))
        block[at] = source[tuple(slice(a, b) for a, b in zip(lo, hi))]
        result = bilateral_block(block, sigma, contrast, halo, stop)
        if result is not None:
            out[inner] = result

    done = 0
    with ThreadPoolExecutor(threads) as ex:
        pending = {ex.submit(work, corner) for corner in blocks}
        try:
            while pending:
                finished, pending = wait(pending, timeout=0.2,
                                         return_when=FIRST_COMPLETED)
                if should_stop is not None and should_stop():
                    stop.set()
                    return None
                for fut in finished:
                    fut.result()
                    done += 1
                    if progress is not None:
                        progress(done / len(blocks))
        except BaseException:
            # Skip the blocks not yet started instead of finishing them.
            stop.set()
            raise
    return out.T if fortran else out


class BilateralFilter(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, sigma: float = 1.0,
                  contrast: float = 0.0, max_threads: int = 8) -> None:
        """Smooth a volume while keeping its edges."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if scalars.ndim != 3:
            raise RuntimeError('The volume must be 3D')

        self.progress.maximum = 100
        self.progress.value = 0

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        try:
            if not np.isfinite(scalars).all():
                raise ValueError('The volume contains NaN or infinite '
                                 'values; fix or remove those voxels first')
            if contrast <= 0:
                contrast = CONTRAST * estimate_noise(scalars)
            if not contrast > 0:
                raise ValueError('No noise found to set the edge contrast '
                                 'from; set it by hand')
            result = bilateral(scalars, sigma, contrast,
                               threads=min(max_threads, available_cpus()),
                               progress=progress,
                               should_stop=lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if result is not None:
            dataset.active_scalars = result
