###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Cone-beam SIRT: iterative reconstruction for few views or noisy scans.

    x <- x + relaxation * C * BP(R * (b - FP(x)))

with R = 1 / FP(1), one over each ray's length through the volume, and
C = 1 / BP(1). FP is the ray-driven forward projector (forward_cpu) and BP
the voxel-driven FDK backprojector (backproject_cpu). They are not exact
transposes of each other, but BP is the transpose up to a smooth weight,
which C normalises away; ASTRA's GPU SIRT pairs its projectors the same
way.
"""

from typing import Callable, Optional

import numpy as np

from ..projectors import backproject_cpu, forward_cpu
from ..projectors.geometry import ConeGeometry, VolumeGeometry
from ..projectors.webgpu import (
    choose_backprojector, choose_forward_projector, forget_gpu)


def _invert(a: np.ndarray, scale: float = 1.0,
            rel: float = 1e-6) -> np.ndarray:
    """scale / a in place where a is meaningfully positive, 0 elsewhere
    (voxels no ray reaches, pixels whose ray misses the volume)."""
    top = float(a.max()) if a.size else 0.0
    ok = a > rel * top
    np.divide(np.float32(scale), a, out=a, where=ok)
    a[~ok] = 0
    return a


def sirt(projections: np.ndarray, geom: ConeGeometry,
         vol_geom: Optional[VolumeGeometry] = None, iterations: int = 50,
         relaxation: float = 1.0, nonnegative: bool = True,
         threads: Optional[int] = None, backend: str = 'cpu',
         progress: Optional[Callable[[float], None]] = None,
         should_stop: Optional[Callable[[], bool]] = None,
         callback: Optional[Callable[[int, np.ndarray], bool]] = None,
         log: Optional[Callable[[str], None]] = None,
         iteration: Optional[Callable[[int], None]] = None
         ) -> Optional[np.ndarray]:
    """Reconstruct a volume from cone-beam line-integral projections.

    projections: (n_angles, n_v, n_u) array of -log(I/I0) values.
    geom: ConeGeometry. vol_geom: VolumeGeometry (default: geom's default).
    relaxation: between 0 and 2; 1 is the usual choice.
    nonnegative: clip negative values after every iteration.
    threads: CPU threads (default: all CPUs).
    backend: 'cpu', 'gpu' or 'auto' (the GPU when one works, else the
    CPU, also when the GPU fails during the run); see projectors.webgpu.
    progress(fraction) is called with values in [0, 1]. should_stop() is
    polled; SIRT returns None when it says True.
    callback(iteration, x) runs after every iteration, for live views; if
    it returns True, SIRT stops early and returns the volume so far.
    log(message) receives human-readable notes.
    iteration(i) is called as iteration i (from 0) starts.

    Returns a float32 (n_z, n_y, n_x) volume in units of 1 / length.
    """
    log = log or (lambda msg: None)
    log_iteration = iteration or (lambda i: None)
    should_stop = should_stop or (lambda: False)
    if vol_geom is None:
        vol_geom = geom.default_volume()
    if not 0 < relaxation < 2:
        raise ValueError('The relaxation must be between 0 and 2')
    if iterations < 1:
        raise ValueError('SIRT needs at least one iteration')
    b = np.ascontiguousarray(projections, dtype=np.float32)
    if b.shape != (geom.n_angles, geom.n_v, geom.n_u):
        raise ValueError(f'The projections must have shape '
                         f'{(geom.n_angles, geom.n_v, geom.n_u)} (angles, '
                         f'detector rows, detector columns), not {b.shape}')

    fp, fp_where = choose_forward_projector(backend)
    bp, bp_where = choose_backprojector(backend)
    log(f'Projections on {fp_where}' if fp_where == bp_where else
        f'Forward projection on {fp_where}; backprojection on {bp_where}')

    # Two projections' worth of work before the iterations, for R and C.
    steps = iterations + 1
    state = {'step': 0, 'shown': 0.0}

    def report(done: float, total: float) -> None:
        # Never backwards, also when a step starts again on the CPU.
        fraction = (state['step'] + 0.5 * done / total) / steps
        if progress is not None and fraction > state['shown']:
            state['shown'] = fraction
            progress(fraction)

    def run(name: str, *args: object) -> Optional[np.ndarray]:
        """fp or bp; in 'auto', after a GPU failure, the CPU from then on."""
        nonlocal fp, bp
        f = fp if name == 'fp' else bp
        try:
            return f(*args, threads=threads, progress=report,
                     should_stop=should_stop)
        except ValueError:
            raise  # the input or geometry, not the device
        except Exception as e:
            if backend != 'auto' or f in (forward_cpu.forward_project,
                                          backproject_cpu.backproject):
                raise
            forget_gpu()
            log(f'The GPU failed ({e}); continuing on the CPU')
            fp, bp = forward_cpu.forward_project, backproject_cpu.backproject
            return run(name, *args)

    R = run('fp', np.ones(vol_geom.shape, np.float32), geom, vol_geom)
    if R is None:
        return None
    if not R.any():
        log('No ray passes through the volume; check the geometry')
    R = _invert(R)
    state['step'] = 0.5
    C = run('bp', np.ones_like(b), geom, vol_geom)
    if C is None:
        return None
    C = _invert(C, relaxation)

    x = np.zeros(vol_geom.shape, np.float32)
    for it in range(iterations):
        state['step'] = it + 1
        if should_stop():
            return None
        log_iteration(it)
        r = run('fp', x, geom, vol_geom)
        if r is None:
            return None
        np.subtract(b, r, out=r)
        r *= R
        state['step'] = it + 1.5
        u = run('bp', r, geom, vol_geom)
        if u is None:
            return None
        del r
        u *= C
        x += u
        del u
        if nonnegative:
            np.maximum(x, 0, out=x)
        if progress is not None:
            progress((it + 2) / steps)
        if callback is not None and callback(it, x):
            break
    return x
