###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""FDK (Feldkamp, Davis and Kress) cone-beam reconstruction."""

import numpy as np

from tomviz.projectors.backproject_cpu import backproject

from .filtering import offset_padding, pad_detector, preweight_and_filter


def fdk(projections, geom, vol_geom=None, filter_name='ram-lak', cutoff=1.0,
        short_scan='auto', threads=None, progress=None, should_stop=None,
        log=None, overwrite=False):
    """Reconstruct a volume from cone-beam line-integral projections.

    projections: (n_angles, n_v, n_u) array of -log(I/I0) values.
    geom: ConeGeometry. vol_geom: VolumeGeometry (default: geom's default).
    threads: threads for filtering and backprojection (default: all CPUs).
    short_scan: 'auto' (Parker weights when the scan is shorter than a
    full circle), True or False.
    progress(fraction) is called with values in [0, 1].
    should_stop() is polled; FDK returns None when it says True.
    log(message) receives a human-readable note on the weights used.
    overwrite: filter in place, reusing the projections' memory, when they
    are a C-contiguous float32 array and the detector needs no padding
    (see offset_padding). This saves a copy of the projections.

    Returns a float32 (n_z, n_y, n_x) volume in units of 1 / length.
    """
    log = log or (lambda msg: None)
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

    # Filtering takes about a tenth of the time of backprojection.
    def filter_progress(done, total):
        if progress is not None:
            progress(0.1 * done / total)

    filtered, note = preweight_and_filter(projections, geom, filter_name,
                                          cutoff, short_scan, out=out,
                                          pad=pad, progress=filter_progress,
                                          should_stop=should_stop,
                                          threads=threads)
    if filtered is None:
        return None
    geom = pad_detector(geom, *pad)
    log(f'Redundancy weights: {note}')
    if should_stop is not None and should_stop():
        return None

    def bp_progress(done, total):
        if progress is not None:
            progress(0.1 + 0.9 * done / total)

    return backproject(filtered, geom, vol_geom, threads=threads,
                       progress=bp_progress, should_stop=should_stop)
