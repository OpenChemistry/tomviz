###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Voxel-driven cone-beam backprojection in numpy.

Work is split into slabs of z slices that run on a thread pool. numpy
releases the GIL in the array arithmetic, so the threads overlap, though
memory bandwidth limits the gain.
"""

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
import threading

import numpy as np

from .geometry import ConeGeometry, VolumeGeometry


def default_threads() -> int:
    if hasattr(os, 'sched_getaffinity'):
        return max(1, len(os.sched_getaffinity(0)))
    return os.cpu_count() or 1


def check_in_front_of_source(P: np.ndarray, corners: np.ndarray) -> None:
    """Raise if any of the box corners (n, 3) is at or behind the source
    for any projection matrix in P. The depth h[2] is linear, so the
    corners decide it for the whole box."""
    h = np.einsum('kij,cj->kci', P,
                  np.concatenate([corners, np.ones((len(corners), 1))],
                                 axis=1))
    if np.any(h[:, :, 2] <= 0):
        raise ValueError('Part of the volume is behind the source; '
                         'make the volume smaller')


def _bilinear(img: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Sample img (n_v, n_u) at fractional index coordinates; zero outside
    the detector."""
    n_v, n_u = img.shape
    u0 = np.floor(u)
    v0 = np.floor(v)
    fu = (u - u0).astype(np.float32)
    fv = (v - v0).astype(np.float32)
    u0 = u0.astype(np.int64)
    v0 = v0.astype(np.int64)
    flat = img.ravel()
    out = np.zeros(u.shape, dtype=np.float32)
    for dv, wv in ((0, 1 - fv), (1, fv)):
        vi = v0 + dv
        okv = (vi >= 0) & (vi < n_v)
        for du, wu in ((0, 1 - fu), (1, fu)):
            ui = u0 + du
            ok = okv & (ui >= 0) & (ui < n_u)
            idx = np.where(ok, vi * n_u + ui, 0)
            out += np.where(ok, flat[idx], 0.0) * (wu * wv)
    return out


# Voxels sampled at once by each thread. Every voxel holds about 120
# bytes of temporaries, so this caps them near 30 MB per thread whatever
# the slab or slice size.
BLOCK_VOXELS = 1 << 18


def _backproject_slab(filtered: np.ndarray, P: np.ndarray, x: np.ndarray,
                      y: np.ndarray, z: np.ndarray, acc: np.ndarray,
                      stop: threading.Event) -> bool:
    """Backproject every projection into acc, the voxels z (nzs,) x y x x,
    a block of voxels at a time. False if stopped."""
    nz = max(1, BLOCK_VOXELS // (len(y) * len(x)))
    ny = len(y) if nz > 1 else max(1, BLOCK_VOXELS // len(x))
    for z0 in range(0, len(z), nz):
        for y0 in range(0, len(y), ny):
            if not _backproject_block(filtered, P, x, y[y0:y0 + ny],
                                      z[z0:z0 + nz],
                                      acc[z0:z0 + nz, y0:y0 + ny], stop):
                return False
    return True


def _backproject_block(filtered: np.ndarray, P: np.ndarray, x: np.ndarray,
                       y: np.ndarray, z: np.ndarray, acc: np.ndarray,
                       stop: threading.Event) -> bool:
    """Add every projection into acc, the voxels z x y x x. False if
    stopped."""
    X = x[None, None, :]
    Y = y[None, :, None]
    Z = z[:, None, None]
    for k in range(len(P)):
        if stop.is_set():
            return False
        m = P[k]
        den = m[2, 0] * X + m[2, 1] * Y + m[2, 2] * Z + m[2, 3]
        inv = 1.0 / den
        u = (m[0, 0] * X + m[0, 1] * Y + m[0, 2] * Z + m[0, 3]) * inv
        v = (m[1, 0] * X + m[1, 1] * Y + m[1, 2] * Z + m[1, 3]) * inv
        acc += _bilinear(filtered[k], u, v) * (inv * inv).astype(np.float32)
    return True


def backproject(filtered: np.ndarray, geom: ConeGeometry,
                vol_geom: VolumeGeometry, threads: int | None = None,
                slab: int | None = None,
                progress: Callable[[int, int], None] | None = None,
                should_stop: Callable[[], bool] | None = None
                ) -> np.ndarray | None:
    """Backproject projections (n_angles, n_v, n_u) into a new
    (n_z, n_y, n_x) float32 volume: each voxel gets the sum over the
    projections of the projection's value where the voxel projects
    (bilinear, zero off the detector), times FDK's distance weight
    1 / h[2]**2 (see ConeGeometry.projection_matrices). Other float
    inputs are converted to a float32 copy.

    threads: worker threads (default: the CPUs available to the process).
    slab: z slices per work item (default: about 2 M voxels, at least one
    item per thread).
    progress(done_slices, total_slices) is called as slabs finish, in any
    order. should_stop() is polled; if it returns True the function
    returns None.
    """
    threads = threads or default_threads()
    should_stop = should_stop or (lambda: False)
    expected = (geom.n_angles, geom.n_v, geom.n_u)
    if np.shape(filtered) != expected:
        raise ValueError(f'The projections must have shape {expected} '
                         '(angles, detector rows, detector columns), not '
                         f'{np.shape(filtered)}')
    if slab is not None and slab < 1:
        raise ValueError('slab must be at least 1')
    filtered = np.ascontiguousarray(filtered, dtype=np.float32)
    P = geom.projection_matrices()
    nz, ny, nx = vol_geom.shape
    check_in_front_of_source(P, vol_geom.slab_corners(0, nz))
    x, y, z = vol_geom.x_coords(), vol_geom.y_coords(), vol_geom.z_coords()
    if slab is None:
        # About 2 M voxels per slab: big enough for numpy to be efficient,
        # small enough to spread over the threads and keep memory low.
        slab = max(1, min(nz, (1 << 21) // max(1, ny * nx)))
        slab = max(1, min(slab, -(-nz // threads)))
    vol = np.zeros(vol_geom.shape, dtype=np.float32)
    # progress() and should_stop() are only ever called from this thread;
    # workers see cancellation, or another worker's failure, through the
    # event.
    stop = threading.Event()
    done = 0
    with ThreadPoolExecutor(max_workers=threads) as pool:
        pending = {
            pool.submit(_backproject_slab, filtered, P, x, y,
                        z[s:s + slab], vol[s:s + slab], stop): s
            for s in range(0, nz, slab)
        }
        try:
            while pending:
                finished, _ = wait(pending, timeout=0.2,
                                   return_when=FIRST_COMPLETED)
                if should_stop():
                    return None
                for fut in finished:
                    s = pending.pop(fut)
                    fut.result()
                    done += min(slab, nz - s)
                    if progress is not None:
                        progress(done, nz)
        finally:
            stop.set()
    return vol
