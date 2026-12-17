###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Cone-beam geometry calibration from the scan itself, without a phantom.

For a circular orbit, two detector misalignments blur the reconstruction:
a horizontal offset of the rotation axis on the detector (offset_u) and a
rotation of the detector in its own plane (tilt). Both are found by
reconstructing a few slices at different heights with FDK for trial
values and keeping the values that make them sharpest.

Sharpness is measured two ways, each where it works:

- The coarse search, over the whole range, uses the entropy of the
  histogram of voxel values (lowest is sharpest): misalignment smears each
  material over a range of values. Gradient energy fails here: a badly
  wrong offset doubles every edge, which raises it, and on simulated scans
  it picked offsets far from the truth.
- The refinement, near the answer, uses gradient energy within the
  slices, which peaks at the true values, where the entropy of a few
  slices is too noisy to place the tilt.

The vertical offset (offset_v) is not fitted: in a circular scan it mostly
moves the reconstruction along the axis, which leaves it equally sharp.

Checked on CWI's Walnut 1, whose geometry was measured (offset_u 0,
tilt -0.5 degrees), binned 2 x 2: from a level, centered start it finds
offset_u -0.08 pixels and tilt -0.43 degrees; from a start 4 pixels and
2 degrees off, 0.21 pixels and -0.39 degrees.

The tilt can only be found when the object shows it. On a Shepp-Logan
phantom, FDK's own cone-beam artifacts outweigh a 2 degree tilt (the
reconstruction error is lowest at no tilt), and the tilt found is
unreliable; the offset is still found.
"""

from typing import Callable, Optional, Sequence

import numpy as np

from ..projectors.geometry import ConeGeometry, VolumeGeometry
from .fdk import fdk

PARAMETERS = ('offset_u', 'tilt')


def gradient_energy(volume: np.ndarray) -> float:
    """Mean squared gradient within each z slice of a (z, y, x) volume,
    inside the inscribed cylinder; higher is sharper."""
    gy, gx = np.gradient(volume, axis=(1, 2))
    return float(np.mean((gx * gx + gy * gy)[:, _inside(volume)]))


def _inside(volume: np.ndarray) -> np.ndarray:
    """The (y, x) mask of a volume's inscribed cylinder, slightly
    shrunk."""
    ny, nx = volume.shape[1:]
    y, x = np.ogrid[:ny, :nx]
    r = 0.45 * min(ny, nx)
    return (y - (ny - 1) / 2) ** 2 + (x - (nx - 1) / 2) ** 2 < r * r


def negative_entropy(volume: np.ndarray, bins: int = 256) -> float:
    """Negative entropy of the histogram of the voxel values inside the
    inscribed cylinder of a (z, y, x) volume; higher is sharper. The
    histogram spans the 0.1 to 99.9 percentiles, so a few extreme voxels
    do not set its range."""
    values = volume[:, _inside(volume)]
    lo, hi = np.percentile(values, [0.1, 99.9])
    if not hi > lo:
        return 0.0
    counts, _ = np.histogram(values, bins=bins, range=(lo, hi))
    p = counts[counts > 0] / counts.sum()
    return float(np.sum(p * np.log(p)))


def bin_detector(projections: np.ndarray, factor: int,
                 block: int = 32) -> np.ndarray:
    """Average factor x factor detector pixels of (n, v, u) projections
    into a new C-contiguous float32 array; trailing rows and columns that
    do not fill a bin are dropped. Works through block projections at a
    time, so a view of a large scan is never copied whole."""
    n, nv, nu = projections.shape
    mv, mu = nv // factor, nu // factor
    out = np.empty((n, mv, mu), dtype=np.float32)
    for i in range(0, n, block):
        p = np.asarray(projections[i:i + block, :mv * factor, :mu * factor],
                       dtype=np.float32)
        out[i:i + block] = p.reshape(len(p), mv, factor, mu, factor).mean(
            axis=(2, 4), dtype=np.float32)
    return out


def _binned_offset(offset: float, n: int, factor: int) -> float:
    """An offset in pixels of an n-pixel axis, in bins of factor pixels
    (bin_detector drops the trailing n % factor pixels)."""
    return (offset - (factor * (n // factor) - n) / 2) / factor


def _slices(geom: ConeGeometry, n_slices: int) -> VolumeGeometry:
    """n_slices z slices of the default volume, evenly spread over the
    middle 70 % of its height: a tilted detector blurs most away from the
    middle, and there the cone still covers the slice. One volume with
    widely spaced slices, so each trial filters the projections once."""
    vg = geom.default_volume()
    nz, ny, nx = vg.shape
    dz, dy, dx = vg.voxel_size
    if n_slices == 1:
        return VolumeGeometry((1, ny, nx), vg.voxel_size)
    spacing = 0.7 * nz * dz / (n_slices - 1)
    return VolumeGeometry((n_slices, ny, nx), (spacing, dy, dx))


def calibrate(projections: np.ndarray, angles_deg: Sequence[float],
              sod: float, sdd: float, pixel_u: float, pixel_v: float,
              offset_u: float = 0.0, offset_v: float = 0.0,
              tilt: float = 0.0, clockwise: bool = False,
              fit: Sequence[str] = PARAMETERS, offset_range: float = 10.0,
              tilt_range: float = 3.0, n_slices: int = 7,
              binning: int = 0,
              threads: Optional[int] = None,
              backend: str = 'auto',
              progress: Optional[Callable[[int, int], None]] = None,
              should_stop: Optional[Callable[[], bool]] = None,
              log: Optional[Callable[[str], None]] = None
              ) -> Optional[dict]:
    """Find offset_u (pixels) and tilt (degrees) of a circular cone-beam
    scan from its line-integral projections (n_angles, n_v, n_u).

    The other arguments are those of ConeGeometry.circular; offset_u and
    tilt are the starting values. fit: which of 'offset_u' and 'tilt' to
    find. The coarse search covers +- offset_range pixels and +- tilt_range
    degrees around the start (the refinement can reach a little further);
    a value found at the edge of that grid is logged and listed in the
    result's 'at_edge', as the true value may lie beyond it. Meant for
    small tilts, a few degrees: FDK filters along the detector rows, and
    its quality drops as the tilt grows. binning: average binning x
    binning detector pixels first, which makes each trial faster; 0 picks
    a factor that leaves about 200 columns. progress(done, total) is
    called after each step of the search. should_stop() is polled between
    trial reconstructions; then the function returns None.

    Returns {'offset_u', 'tilt', 'sharpness', 'start_sharpness',
    'trials', 'at_edge'}: offset_u in unbinned pixels, tilt in degrees,
    the gradient energy at the result and at the start, the number of
    trial reconstructions, and the names of the values found at the edge
    of the coarse search.
    """
    log = log or (lambda msg: None)
    should_stop = should_stop or (lambda: False)
    unknown = set(fit) - set(PARAMETERS)
    if unknown:
        raise ValueError(f'Cannot fit {sorted(unknown)}; choose from '
                         f'{PARAMETERS}')
    ranges = {'offset_u': (float(offset_range), 0.05),
              'tilt': (float(tilt_range), 0.02)}
    for name in fit:
        if not ranges[name][0] > 0:
            raise ValueError(f'The search range for {name} must be '
                             'positive')
    if projections.ndim != 3 or projections.shape[0] != len(angles_deg):
        raise ValueError('Need one (n_v, n_u) projection per angle')
    n_v, n_u = projections.shape[1:]
    b = int(binning) if binning else max(1, int(round(n_u / 200)))
    if b < 1 or n_u // b < 8 or n_v // b < 1:
        raise ValueError(f'Cannot bin {n_u} x {n_v} pixels by {b}')
    if b > 1:
        log(f'Binning the detector {b} x {b}')
    proj = bin_detector(projections, b)
    values = {'offset_u': float(offset_u), 'tilt': float(tilt)}
    cache = {}
    at_edge = []
    labels = {'offset_u': ('Offset across the axis', 'pixels', 2),
              'tilt': ('Tilt', 'degrees', 3)}

    def geom(v: dict[str, float]) -> ConeGeometry:
        # Offsets are kept in unbinned pixels and converted here.
        return ConeGeometry.circular(
            angles_deg, sod, sdd, pixel_u * b, pixel_v * b, n_u // b,
            n_v // b, offset_u=_binned_offset(v['offset_u'], n_u, b),
            offset_v=_binned_offset(offset_v, n_v, b), clockwise=clockwise,
            tilt=v['tilt'])

    slices = _slices(geom(values), n_slices)
    passes = (1.0, 0.25)

    def steps(half: float, tol: float) -> int:
        """Scores one search asks for: the grid and the halvings."""
        step, n = half / 4, 0
        while step > tol:
            step, n = step / 2, n + 1
        return 9 + 3 * n

    total = 2 + sum(steps(ranges[name][0] * shrink, ranges[name][1])
                    for shrink in passes for name in PARAMETERS
                    if name in fit)
    done = [0]

    def score(v: dict[str, float], coarse: bool = False) -> float:
        """Negative entropy for the coarse grid, else gradient energy."""
        key = (round(v['offset_u'], 4), round(v['tilt'], 4))
        if key not in cache:
            if should_stop():
                raise _Stopped
            vol = fdk(proj, geom(v), slices, threads=threads,
                      backend=backend, should_stop=should_stop)
            if vol is None:
                raise _Stopped
            cache[key] = (negative_entropy(vol), gradient_energy(vol))
        done[0] += 1
        if progress is not None:
            progress(min(done[0], total), total)
        return cache[key][0 if coarse else 1]

    def search(name: str, half: float, tol: float, coarse: bool) -> None:
        """Grid of 9 over +- half, then halve the step around the best
        until it is below tol."""
        best = dict(values)
        step = half / 4
        grid = values[name] + step * np.arange(-4, 5)
        scores = [score({**values, name: x}, coarse) for x in grid]
        i = int(np.argmax(scores))
        best[name] = float(grid[i])
        if coarse and i in (0, len(grid) - 1) and name not in at_edge:
            at_edge.append(name)
        while step > tol:
            step /= 2
            xs = best[name] + step * np.array([-1.0, 0.0, 1.0])
            ys = [score({**best, name: x}) for x in xs]
            best[name] = float(xs[int(np.argmax(ys))])
        values[name] = best[name]
        label, unit, digits = labels[name]
        log(f'{label}: {values[name]:.{digits}f} {unit}')

    try:
        start = score(values)
        # Coarse first, then again around the result: the two interact.
        for shrink in passes:
            for name in PARAMETERS:
                if name in fit:
                    half, tol = ranges[name]
                    search(name, half * shrink, tol, shrink == 1.0)
        final = score(values)
    except _Stopped:
        return None
    for name in at_edge:
        log(f'The {labels[name][0].lower()} was found at the edge of its '
            'search range: widen the range or start nearer')
    return {**values, 'sharpness': final, 'start_sharpness': start,
            'trials': len(cache), 'at_edge': at_edge}


class _Stopped(Exception):
    pass
