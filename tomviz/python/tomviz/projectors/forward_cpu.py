###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Ray-driven forward projection in numpy (Joseph's method).

Every detector pixel's ray is sampled once per voxel plane along its
dominant axis (the axis it is most nearly parallel to), with bilinear
interpolation inside the plane, and the samples are summed times the ray
length per plane. Voxels outside the volume count as zero. Rays are
sampled along their whole line through the volume, also past the
detector, so the volume belongs between source and detector.

Iterative reconstruction (SIRT) pairs it with the voxel-driven
backprojector in backproject_cpu. The two are not exact transposes of
each other, but close enough for SIRT's normalisation, as with ASTRA's
GPU SIRT.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, Optional, Tuple
import threading

import numpy as np

from .backproject_cpu import check_in_front_of_source, default_threads
from .geometry import ConeGeometry, VolumeGeometry


def index_space_rays(geom: ConeGeometry, vol_geom: VolumeGeometry
                     ) -> Tuple[Tuple[np.ndarray, ...], np.ndarray]:
    """ray_parameters() converted to continuous voxel index coordinates
    (ix, iy, iz), where voxel centers are integers, plus the voxel size
    (dx, dy, dz) to convert index steps back to physical lengths."""
    dz, dy, dx = vol_geom.voxel_size
    scale = np.array([dx, dy, dz])
    first = np.array([vol_geom.x_coords()[0], vol_geom.y_coords()[0],
                      vol_geom.z_coords()[0]])
    o0, o_u, o_v, d0, d_u, d_v = geom.ray_parameters()
    return ((o0 - first) / scale, o_u / scale, o_v / scale, d0 / scale,
            d_u / scale, d_v / scale), scale


# Detector pixels sampled at once by each thread. Every pixel holds about
# 250 bytes of temporaries, so this caps them near 16 MB per thread
# whatever the detector size; larger blocks were no faster.
BLOCK_PIXELS = 1 << 16


def _project_one(vol: np.ndarray, rays: Tuple[np.ndarray, ...],
                 scale: np.ndarray, k: int, n_u: int, n_v: int,
                 out: np.ndarray, stop: threading.Event) -> bool:
    """Forward projection k into out (n_v, n_u), a block of detector rows
    at a time. False if stopped."""
    rows = max(1, BLOCK_PIXELS // n_u)
    for v0 in range(0, n_v, rows):
        if stop.is_set():
            return False
        v1 = min(n_v, v0 + rows)
        rows_out = _project_rows(vol, rays, scale, k, n_u, v0, v1, stop)
        if rows_out is None:
            return False
        out[v0:v1] = rows_out
    return True


def _project_rows(vol: np.ndarray, rays: Tuple[np.ndarray, ...],
                  scale: np.ndarray, k: int, n_u: int, v0: int, v1: int,
                  stop: threading.Event) -> Optional[np.ndarray]:
    """Detector rows v0 to v1 of forward projection k, or None if
    stopped (checked once per voxel plane)."""
    nz, ny, nx = vol.shape
    sizes = np.array([nx, ny, nz])
    strides = np.array([1, nx, nx * ny])
    flat = vol.ravel()
    o0, o_u, o_v, d0, d_u, d_v = (r[k] for r in rays)
    iv, iu = np.mgrid[v0:v1, 0:n_u]
    iu = iu.ravel().astype(np.float64)
    iv = iv.ravel().astype(np.float64)
    o = o0 + iu[:, None] * o_u + iv[:, None] * o_v
    d = d0 + iu[:, None] * d_u + iv[:, None] * d_v
    dom = np.argmax(np.abs(d), axis=1)
    out = np.zeros(len(iu), dtype=np.float64)
    for a in range(3):
        sel = np.nonzero(dom == a)[0]
        if len(sel) == 0:
            continue
        b, c = [i for i in range(3) if i != a]
        oa, ob, oc = o[sel, a], o[sel, b], o[sel, c]
        da, db, dc = d[sel, a], d[sel, b], d[sel, c]
        # Physical length of ray per unit step along axis a.
        step = np.linalg.norm(d[sel] * scale, axis=1) / np.abs(da)
        acc = np.zeros(len(sel))
        for p in range(sizes[a]):
            if stop.is_set():
                return None
            t = (p - oa) / da
            qb = ob + t * db
            qc = oc + t * dc
            b0 = np.floor(qb)
            c0 = np.floor(qc)
            fb = qb - b0
            fc = qc - c0
            b0 = b0.astype(np.int64)
            c0 = c0.astype(np.int64)
            for db_, wb in ((0, 1 - fb), (1, fb)):
                bi = b0 + db_
                okb = (bi >= 0) & (bi < sizes[b])
                for dc_, wc in ((0, 1 - fc), (1, fc)):
                    ci = c0 + dc_
                    ok = okb & (ci >= 0) & (ci < sizes[c])
                    idx = np.where(ok, p * strides[a] + bi * strides[b] +
                                   ci * strides[c], 0)
                    acc += np.where(ok, flat[idx], 0.0) * (wb * wc)
        out[sel] = acc * step
    return out.reshape(v1 - v0, n_u).astype(np.float32)


def forward_project(
        volume: np.ndarray, geom: ConeGeometry, vol_geom: VolumeGeometry,
        threads: Optional[int] = None,
        progress: Optional[Callable[[int, int], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
) -> Optional[np.ndarray]:
    """Line integrals of a (n_z, n_y, n_x) volume through every detector
    pixel: a new float32 (n_angles, n_v, n_u) array.

    threads: worker threads (default: the CPUs available to the process).
    progress(done, total) is called as projections finish. should_stop()
    is polled; if it returns True the function returns None. Both are
    called from this thread only.
    """
    threads = threads or default_threads()
    should_stop = should_stop or (lambda: False)
    if np.shape(volume) != vol_geom.shape:
        raise ValueError(f'Volume shape {np.shape(volume)} does not match '
                         f'{vol_geom.shape}')
    vol = np.ascontiguousarray(volume, dtype=np.float32)
    # Rays are sampled along their whole line, so a volume reaching
    # behind a cone-beam source would also be summed there.
    check_in_front_of_source(geom.projection_matrices(),
                             vol_geom.slab_corners(0, vol_geom.shape[0]))
    rays, scale = index_space_rays(geom, vol_geom)
    n = geom.n_angles
    out = np.empty((n, geom.n_v, geom.n_u), dtype=np.float32)
    # Workers see cancellation, or another worker's failure, through the
    # event.
    stop = threading.Event()
    done = 0
    with ThreadPoolExecutor(max_workers=threads) as pool:
        pending = {pool.submit(_project_one, vol, rays, scale, k, geom.n_u,
                               geom.n_v, out[k], stop) for k in range(n)}
        try:
            while pending:
                finished, pending = wait(pending, timeout=0.2,
                                         return_when=FIRST_COMPLETED)
                if should_stop():
                    return None
                done += len(finished)
                for fut in finished:
                    fut.result()
                if progress is not None and finished:
                    progress(done, n)
        finally:
            stop.set()
    return out
