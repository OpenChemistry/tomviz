"""Ring artifact removal on projections, before reconstruction.

A detector pixel that responds a little differently from its neighbours
puts a stripe into every sinogram it takes part in, and a stripe
reconstructs as a ring around the rotation axis. This follows Vo, Atwood
and Drakopoulos, "Superior techniques for eliminating ring artifacts in
X-ray micro-tomography", Opt. Express 26:28396 (2018), adapted to line
integrals: a gain error multiplies the intensity, so after the logarithm
it adds an offset. Every correction here is therefore additive, which
keeps data near zero (air, the detector margins) safe, where the ratios of
the original intensity-domain formulation are unstable.

Two steps, both per sinogram (one detector row over all angles):

1. Dead pixels: a pixel whose values hardly vary over all angles while
   its neighbours' do carries no signal, and is interpolated across.

2. Stripes (Vo's algorithm 2). Each column is split into a slowly varying
   part (a Gaussian low-pass over angle) and the rest. Stripes live in the
   slow part; it is sorted over angle, median filtered across columns, and
   put back in each column's own order, which keeps the object's signal.

Vo's large-stripe detection (algorithms 4 and 5) is deliberately not
used: on real cone-beam data (CWI Walnut 1) it flagged 7 to 20 per cent
of the pixels of clean data and left more error than no correction.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, Optional
import os
import threading

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# Sinogram values a thread works on at once, when one sinogram is smaller.
# Each value needs about 33 bytes of temporaries (measured): 35 MB a block
# here, or a single sinogram's worth when that is larger (120 MB for 1800
# angles of 2048 pixels).
BLOCK_VALUES = 1 << 20


def available_cpus() -> int:
    # Same as tomviz.projectors.backproject_cpu.default_threads, repeated
    # here because that module does not exist in external environments.
    if hasattr(os, 'sched_getaffinity'):
        return max(1, len(os.sched_getaffinity(0)))
    return os.cpu_count() or 1


def find_dead_pixels(block: np.ndarray) -> np.ndarray:
    """Pixels that do not respond: over all angles their values vary far
    less than their neighbours' do. block is (n_angles, rows, n_u); returns
    a (rows, n_u) mask. In air every pixel varies by noise, so nothing is
    flagged there."""
    from scipy.ndimage import median_filter
    spread = np.median(np.abs(block - np.median(block, axis=0)), axis=0)
    local = median_filter(spread, size=(1, 9), mode='reflect')
    return spread < 0.1 * local


def interpolate_across(block: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Replace masked pixels of each row, at every angle, by linear
    interpolation from the nearest good pixels across the detector."""
    out = block.copy()
    for r in np.where(mask.any(axis=1))[0]:
        bad = np.where(mask[r])[0]
        good = np.where(~mask[r])[0]
        if good.size < 2:
            continue
        # Linear weights between the good neighbours, for all angles at once.
        right = np.clip(np.searchsorted(good, bad), 1, good.size - 1)
        g0, g1 = good[right - 1], good[right]
        w = np.clip((bad - g0) / (g1 - g0), 0, 1)
        out[:, r, bad] = (1 - w) * block[:, r, g0] + w * block[:, r, g1]
    return out


def remove_stripes(block: np.ndarray, sigma: float, size: int) -> np.ndarray:
    """Vo's algorithm 2: sort the low-pass part over angle, median filter
    it across the detector, and put it back in each column's order."""
    from scipy.ndimage import median_filter
    n_a = block.shape[0]
    pad = min(150, int(0.1 * n_a))
    padded = np.pad(block, ((pad, pad), (0, 0), (0, 0)), mode='reflect')
    m = padded.shape[0]
    window = np.exp(-0.5 * (np.fft.rfftfreq(m) * m / sigma) ** 2)
    low = np.fft.irfft(np.fft.rfft(padded, axis=0) * window[:, None, None],
                       n=m, axis=0)[pad:pad + n_a].astype(block.dtype)
    order = np.argsort(low, axis=0, kind='stable')
    s = median_filter(np.take_along_axis(low, order, axis=0),
                      size=(1, 1, size), mode='reflect')
    corrected = np.empty_like(low)
    np.put_along_axis(corrected, order, s, axis=0)
    return block - low + corrected


def remove_rings(projections: np.ndarray, size: Optional[int] = None,
                 sigma: float = 3.0, dead: bool = True, threads: int = 1,
                 progress: Optional[Callable[[float], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None,
                 out: Optional[np.ndarray] = None) -> Optional[np.ndarray]:
    """Remove ring artifacts from (n_angles, n_v, n_u) line integrals,
    with u across the rotation axis.

    size: median width across the detector, in pixels; default 1% of the
        detector width, at least 5.
    sigma: width of the Gaussian low-pass over angle, in frequency samples.
    dead: also repair pixels that do not respond.
    progress and should_stop are called from this thread only. Returns the
    corrected float32 array (out, if given), or None when stopped.
    """
    proj = np.asarray(projections)
    if proj.ndim != 3:
        raise ValueError('Projections must be a 3D stack of frames')
    n_a, n_v, n_u = proj.shape
    if n_a < 8:
        raise ValueError('Ring removal needs at least 8 projections')
    size = max(5, int(0.01 * n_u)) if size is None else int(size)
    if size < 3:
        raise ValueError('The filter width must be at least 3 pixels')
    if sigma <= 0:
        raise ValueError('The smoothing over angle must be positive')
    if out is None:
        out = np.empty(proj.shape, dtype=np.float32)

    threads = max(1, int(threads))
    rows = max(1, min(16, n_v // threads, BLOCK_VALUES // (n_a * n_u)))
    chunks = [slice(r, min(r + rows, n_v)) for r in range(0, n_v, rows)]
    stop = threading.Event()

    def work(sl: slice) -> None:
        if stop.is_set():
            return
        block = np.asarray(proj[:, sl, :], dtype=np.float32)
        if not np.isfinite(block).all():
            raise ValueError(
                'The projections contain NaN or infinite values, which the '
                'filter would spread over every angle; fix or remove those '
                'pixels first')
        if dead:
            block = interpolate_across(block, find_dead_pixels(block))
        out[:, sl, :] = remove_stripes(block, sigma, size)

    done = 0
    with ThreadPoolExecutor(threads) as ex:
        pending = {ex.submit(work, sl) for sl in chunks}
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
                        progress(done / len(chunks))
        except BaseException:
            # Skip the blocks not yet started instead of finishing them.
            stop.set()
            raise
    return out


class RemoveRingArtifactsOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, size: int = 0, sigma: float = 3.0,
                  dead_pixels: bool = True, max_threads: int = 8) -> None:
        """Remove ring artifacts from a tilt series of line integrals."""
        tilt_series = dataset.active_scalars
        if tilt_series is None:
            raise RuntimeError('No scalars found!')
        if tilt_series.ndim != 3:
            raise RuntimeError('Expected a stack of projections')

        self.progress.maximum = 100
        self.progress.value = 0

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        # Tomviz keeps (x along the axis, y across it, angle) in Fortran
        # order; moveaxis views it as (angle, v, u) without a copy, and the
        # result is written straight into an array of the same layout.
        result = np.empty(tilt_series.shape, dtype=np.float32, order='F')
        try:
            out = remove_rings(np.moveaxis(tilt_series, 2, 0),
                               size=size or None, sigma=sigma,
                               dead=dead_pixels,
                               threads=min(max_threads, available_cpus()),
                               progress=progress,
                               should_stop=lambda: self.canceled,
                               out=np.moveaxis(result, 2, 0))
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if out is not None:
            dataset.active_scalars = result
