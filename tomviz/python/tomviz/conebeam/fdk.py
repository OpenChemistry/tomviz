###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""FDK (Feldkamp, Davis and Kress) cone-beam reconstruction."""

from collections.abc import Callable

import numpy as np

from tomviz.projectors import backproject_cpu
from tomviz.projectors.geometry import ConeGeometry, VolumeGeometry
from tomviz.projectors.webgpu import choose_backprojector, forget_gpu

from .filtering import offset_padding, pad_detector, preweight_and_filter


def fdk(projections: np.ndarray, geom: ConeGeometry,
        vol_geom: VolumeGeometry | None = None, filter_name: str = 'ram-lak',
        cutoff: float = 1.0, short_scan: str | bool = 'auto',
        threads: int | None = None,
        progress: Callable[[float], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        log: Callable[[str], None] | None = None, overwrite: bool = False,
        backend: str = 'cpu') -> np.ndarray | None:
    """Reconstruct a volume from cone-beam line-integral projections.

    projections: (n_angles, n_v, n_u) array of -log(I/I0) values.
    geom: ConeGeometry. vol_geom: VolumeGeometry (default: geom's default).
    threads: threads for filtering and backprojection (default: all CPUs).
    backend: where to backproject: 'cpu', 'gpu' or 'auto' (the GPU when
    one works, else the CPU, also when the GPU fails during the run); see
    projectors.webgpu.
    short_scan: 'auto' (Parker weights when the scan is shorter than a
    full circle), True or False.
    progress(fraction) is called with values in [0, 1].
    should_stop() is polled; FDK returns None when it says True.
    log(message) receives human-readable notes on the weights and on where
    the backprojection runs.
    overwrite: filter in place, reusing the projections' memory, when they
    are a C-contiguous float32 array and the detector needs no padding
    (see offset_padding). This saves a copy of the projections.

    Returns a float32 (n_z, n_y, n_x) volume in units of 1 / length.
    """
    log = log or (lambda msg: None)
    backproject, where = choose_backprojector(backend)
    if vol_geom is None:
        vol_geom = geom.default_volume()

    # An offset detector needs filtered columns beyond its short side.
    pad = offset_padding(geom, short_scan)
    out = None
    if (overwrite and not any(pad) and
            isinstance(projections, np.ndarray) and
            projections.dtype == np.float32 and
            projections.flags.c_contiguous and projections.flags.writeable):
        out = projections

    # The share of the time spent filtering: about a tenth on the CPU, and
    # on a GPU, which backprojects much faster, a quarter to a half
    share = 0.1 if where.startswith('CPU') else 0.3

    def filter_progress(done: int, total: int) -> None:
        if progress is not None:
            progress(share * done / total)

    filtered, note = preweight_and_filter(projections, geom, filter_name,
                                          cutoff, short_scan, out=out,
                                          pad=pad, progress=filter_progress,
                                          should_stop=should_stop,
                                          threads=threads)
    if filtered is None:
        return None
    geom = pad_detector(geom, *pad)
    log(f'Redundancy weights: {note}')
    log(f'Backprojection on {where}')
    if should_stop is not None and should_stop():
        return None

    def bp_progress(done: int, total: int) -> None:
        if progress is not None:
            progress(share + (1 - share) * done / total)

    try:
        return backproject(filtered, geom, vol_geom, threads=threads,
                           progress=bp_progress, should_stop=should_stop)
    except Exception as e:
        if backend != 'auto' or backproject is backproject_cpu.backproject:
            raise
        # Out of GPU memory, or the device was lost: finish on the CPU
        forget_gpu()
        log(f'The GPU failed ({e}); backprojection on the CPU')
        return backproject_cpu.backproject(
            filtered, geom, vol_geom, threads=threads, progress=bp_progress,
            should_stop=should_stop)
