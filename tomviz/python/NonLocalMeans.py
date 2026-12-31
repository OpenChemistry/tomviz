"""Non-local means denoising (Buades, Coll and Morel, 2005).

Each voxel becomes a weighted mean of the voxels in a search window
around it, weighted by how alike the patches around the two are, so
edges and textures that repeat are kept while noise averages out. This
uses scikit-image's fast mode (Darbon et al., 2008) on blocks of the
volume in parallel threads; each block carries enough of its neighbours
that the result is the same as denoising the whole volume at once.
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

# Voxels along each side of a block at most, its neighbours included:
# scikit-image needs about 55 bytes per voxel of a block, so 225 MB per
# thread with the default settings
BLOCK = 160
# Blocks per thread to aim for, so that the threads share the work, the
# progress moves and a cancel waits for at most a small block
BLOCKS_PER_THREAD = 2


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


def non_local_means(volume: np.ndarray, sigma: float, strength: float = 0.5,
                    patch_size: int = 5, search_radius: int = 5,
                    threads: int = 8,
                    progress: Optional[Callable[[float], None]] = None,
                    should_stop: Optional[Callable[[], bool]] = None
                    ) -> Optional[np.ndarray]:
    """Denoise volume (any layout) for Gaussian noise of standard
    deviation sigma, with filter strength h = strength * sigma, cubic
    patches of patch_size voxels a side (an even size acts as the next odd
    one) and a search window search_radius voxels around each voxel.
    Returns a float32 array of the same shape and layout, or None if
    should_stop said to stop. progress and should_stop are called from
    this thread only."""
    from skimage.restoration import denoise_nl_means

    if not np.isfinite(volume).all():
        raise ValueError('The volume contains NaN or infinite values; fix or '
                         'remove those voxels first')
    if patch_size < 1 or search_radius < 1:
        raise ValueError('The patch size and search radius must be at '
                         'least 1')
    if sigma <= 0 or strength <= 0:
        raise ValueError('The noise level and strength must be positive')
    # Work on the C-ordered view: Tomviz keeps volumes in Fortran order
    fortran = np.isfortran(volume)
    source = volume.T if fortran else volume
    out = np.empty(source.shape, dtype=np.float32)
    # A voxel's result depends on voxels at most this far away
    halo = search_radius + patch_size // 2
    threads = max(1, int(threads))
    # Small enough for BLOCKS_PER_THREAD blocks a thread, but at least 4
    # neighbour widths a side, below which the neighbours cost too much;
    # and within BLOCK
    share = math.ceil((source.size / (BLOCKS_PER_THREAD * threads)) ** (1 / 3))
    core = max(min(BLOCK - 2 * halo, max(share, 4 * halo)), 1)
    starts = [range(0, n, core) for n in source.shape]
    blocks = list(itertools.product(*starts))
    stop = threading.Event()

    def work(corner: tuple[int, ...]) -> None:
        if stop.is_set():
            return
        inner = tuple(slice(a, min(a + core, n))
                      for a, n in zip(corner, source.shape))
        outer = tuple(slice(max(s.start - halo, 0), min(s.stop + halo, n))
                      for s, n in zip(inner, source.shape))
        block = np.ascontiguousarray(source[outer], dtype=np.float32)
        # scikit-image drops axes of length 1, as in a single slice
        result = denoise_nl_means(np.squeeze(block), patch_size=patch_size,
                                  patch_distance=search_radius,
                                  h=strength * sigma, sigma=sigma,
                                  fast_mode=True, preserve_range=True
                                  ).reshape(block.shape)
        out[inner] = result[tuple(slice(i.start - o.start, i.stop - o.start)
                                  for i, o in zip(inner, outer))]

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


class NonLocalMeans(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, noise: float = 0.0,
                  strength: float = 0.5, patch_size: int = 5,
                  search_radius: int = 5, max_threads: int = 8) -> None:
        """Denoise a volume by non-local means."""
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
            sigma = noise if noise > 0 else estimate_noise(scalars)
            if sigma <= 0:
                raise ValueError('No noise found to remove; set the noise '
                                 'level by hand')
            result = non_local_means(
                scalars, sigma, strength=strength, patch_size=patch_size,
                search_radius=search_radius,
                threads=min(max_threads, available_cpus()),
                progress=progress, should_stop=lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if result is not None:
            dataset.active_scalars = result
