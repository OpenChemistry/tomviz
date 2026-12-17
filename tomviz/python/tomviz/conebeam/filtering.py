###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""FDK pre-weighting, ramp filtering and redundancy weights.

Follows Feldkamp, Davis & Kress (1984) in the form given by Kak & Slaney,
"Principles of Computerized Tomographic Imaging", ch. 3: projections are
rescaled to a virtual detector through the rotation axis, cosine weighted,
ramp filtered along detector rows, and backprojected with the inverse square
distance weight.
"""

import dataclasses
from collections.abc import Callable

import numpy as np

from tomviz.projectors.geometry import ConeGeometry

FILTERS = ('ram-lak', 'shepp-logan', 'cosine', 'hamming', 'hann')

# scipy's FFT works in float32 and on several threads: measured 6 ms per
# 1024 x 1024 projection, against 28 ms through pyfftw's numpy interface
# (float64). numpy's FFT gives the same result, more slowly.
try:
    import scipy.fft as _fft
except ImportError:
    _fft = None


def _fft_len(n: int) -> int:
    """At least 2n (so the linear convolution does not wrap), rounded up to
    a size the FFT handles fast."""
    m = 2 * n
    best = 1 << int(np.ceil(np.log2(m)))
    # 2^a * 3^b * 5^c sizes are fast too and often much smaller.
    for p3 in (1, 3, 9, 27):
        for p5 in (1, 5, 25):
            base = p3 * p5
            k = 1
            while base * k < m:
                k *= 2
            best = min(best, base * k)
    return best


def ramp_kernel(n_u: int, filter_name: str = 'ram-lak',
                cutoff: float = 1.0) -> tuple[np.ndarray, int]:
    """Frequency response (length n_fft // 2 + 1, for rfft) of the band-
    limited ramp filter for unit sample spacing, with an apodization window.

    The ramp is built from its exact spatial-domain samples (Kak & Slaney
    eq. 3.61) rather than |f|, so it has no DC bias.
    """
    name = filter_name.lower()
    if name not in FILTERS:
        raise ValueError(f'Unknown filter {filter_name!r}; '
                         f'choose one of {FILTERS}')
    if not 0 < cutoff <= 1:
        raise ValueError('Cutoff must be in (0, 1]')
    n_fft = _fft_len(n_u)
    idx = np.concatenate([np.arange(0, n_fft // 2 + 1),
                          np.arange(-(n_fft // 2) + (n_fft % 2 == 0), 0)])
    h = np.zeros(n_fft)
    h[0] = 0.25
    odd = idx % 2 == 1
    h[odd] = -1.0 / (np.pi * idx[odd]) ** 2
    H = np.real(np.fft.rfft(h))
    # Normalized frequency: 0 at DC, 1 at Nyquist.
    f = np.linspace(0, 1, len(H))
    with np.errstate(divide='ignore', invalid='ignore'):
        if name == 'shepp-logan':
            x = np.pi * f / (2 * cutoff)
            w = np.where(f == 0, 1.0, np.sin(x) / x)
        elif name == 'cosine':
            w = np.cos(np.pi * f / (2 * cutoff))
        elif name == 'hamming':
            w = 0.54 + 0.46 * np.cos(np.pi * f / cutoff)
        elif name == 'hann':
            w = 0.5 + 0.5 * np.cos(np.pi * f / cutoff)
        else:
            w = np.ones_like(f)
    w = np.where(f > cutoff, 0.0, w)
    return H * w, n_fft


def scan_arc(beta: np.ndarray) -> tuple[float, float]:
    """Where a circular scan starts and how much of the circle it covers,
    for projection angles (radians) in any order and wrapped or not.

    The angles are taken as points on the circle. The scan is the arc
    outside the largest gap between them, starting where that gap ends and
    running counter-clockwise. Returns (start, coverage) in radians;
    coverage counts one typical angular step beyond the last projection,
    so a full circle in n equal steps covers exactly 2 pi.
    """
    t, order, gaps = _on_circle(beta)
    n = len(t)
    if n == 1:
        return float(t[0]), 0.0
    hole = int(np.argmax(gaps))
    start = float(t[order[(hole + 1) % n]])
    step = _typical_step(gaps)
    coverage = min(2 * np.pi - gaps[hole] + step, 2 * np.pi)
    return start, float(coverage)


def _on_circle(beta: np.ndarray
               ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Angles modulo 2 pi, the order that sorts them, and the gap from
    each sorted angle to the next one counter-clockwise."""
    t = np.mod(np.asarray(beta, dtype=np.float64), 2 * np.pi)
    order = np.argsort(t)
    b = t[order]
    gaps = np.diff(np.append(b, b[0] + 2 * np.pi))
    return t, order, gaps


def _typical_step(gaps: np.ndarray) -> float:
    """The usual angular step: the median gap, ignoring repeated angles
    (a scan of more than one turn, or one that ends where it started)."""
    nonzero = gaps[gaps > 1e-9]
    return float(np.median(nonzero)) if nonzero.size else 0.0


def is_full_circle(beta: np.ndarray) -> bool:
    """True when the projection angles go all the way round: no gap
    between neighbors on the circle is more than three typical steps, so
    a full scan with a missing frame or two still counts as one."""
    beta = np.asarray(beta, dtype=np.float64)
    if len(beta) < 2:
        return False
    _, _, gaps = _on_circle(beta)
    return bool(gaps.max() <= 3 * _typical_step(gaps) + 1e-9)


def angular_steps(beta: np.ndarray) -> np.ndarray:
    """Integration weight (radians) for each projection angle: half the
    distance to its neighbors on the circle, for angles in any order.
    A full circle wraps around; a partial scan gives each end projection
    the step to its one neighbor. Repeated angles share their step, so
    over a full circle the weights always sum to 2 pi."""
    beta = np.asarray(beta, dtype=np.float64)
    n = len(beta)
    if n == 1:
        return np.array([np.pi])
    t, order, gaps = _on_circle(beta)
    before = np.roll(gaps, 1)
    steps = (before + gaps) / 2
    if not is_full_circle(beta):
        hole = int(np.argmax(gaps))
        first, last = (hole + 1) % n, hole
        steps[first] = gaps[first]
        steps[last] = before[last]
    out = np.empty(n)
    out[order] = steps
    return out


def scan_coverage(geom: ConeGeometry) -> tuple[float, float]:
    """Angular coverage in radians, and the half fan angle of the
    detector, for deciding between full-scan and short-scan weights."""
    _, coverage = scan_arc(geom.angles())
    pu, _ = geom.principal_point()
    pitch = np.linalg.norm(geom.det_u, axis=1)
    sdd = geom.sdd()
    far = np.maximum(np.abs(pu + 0.5), np.abs(geom.n_u - 0.5 - pu))
    half_fan = float(np.max(np.arctan(far * pitch / sdd)))
    return coverage, half_fan


def parker_weights(geom: ConeGeometry) -> np.ndarray:
    """Parker (1982) short-scan weights, shape (n_angles, n_u).

    They make every ray in a scan of pi + 2 * half_fan (or more) count
    once in total. The projections may come in any order.
    """
    # The angle from the start of the scan, measured counter-clockwise
    # from the clockwise end of the arc, whatever order the projections
    # come in. Parker weights depend only on which rays were measured, so
    # this gives the same weights as following the source.
    start, _ = scan_arc(geom.angles())
    b = np.mod(geom.angles() - start, 2 * np.pi)
    coverage, delta = scan_coverage(geom)
    # Stretch a scan longer than the minimum so the weights cover it.
    delta = max(delta, (coverage - np.pi) / 2)
    pu, _ = geom.principal_point()
    pitch = np.linalg.norm(geom.det_u, axis=1)
    iu = np.arange(geom.n_u)[None, :]
    # Parker's fan angle is positive on the side of the detector the source
    # is moving away from. Find which way det_u points relative to the
    # source's motion, so mirrored detectors and measured geometries work.
    motion = np.cross([0.0, 0.0, 1.0], geom.source)
    side = np.sign(np.einsum('ij,ij->i', geom.det_u, motion))
    side[side == 0] = 1.0
    fan = (iu - pu[:, None]) * pitch[:, None] / geom.sdd()[:, None]
    gamma = -side[:, None] * np.arctan(fan)
    b = b[:, None]
    w = np.ones_like(gamma)
    with np.errstate(divide='ignore', invalid='ignore'):
        rise = b < 2 * (delta - gamma)
        w = np.where(rise, np.sin(np.pi / 4 * b / (delta - gamma)) ** 2, w)
        fall = b > np.pi - 2 * gamma
        x = (np.pi + 2 * delta - b) / (delta + gamma)
        w = np.where(fall, np.sin(np.pi / 4 * x) ** 2, w)
    w = np.where(b > np.pi + 2 * delta, 0.0, w)
    return np.clip(np.nan_to_num(w), 0.0, 1.0)


def _detector_halves(geom: ConeGeometry
                     ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per projection: the principal point, and how far the detector
    reaches from it to the left (low u) and right, in pixels, edges
    included."""
    pu, _ = geom.principal_point()
    return pu, pu + 0.5, geom.n_u - 0.5 - pu


def _offset_detector(geom: ConeGeometry) -> bool:
    """True when the detector reaches at least a column further on one
    side of the principal point than on the other in some projection, so
    that a full scan measures some rays only once."""
    _, left, right = _detector_halves(geom)
    return bool(np.any(np.abs(right - left) >= 1.0))


def offset_detector_weights(geom: ConeGeometry) -> np.ndarray:
    """Full-scan weights for a detector that is off center (an offset or
    half-fan scan), shape (n_angles, n_u), after Wang (2002), "X-ray
    micro-CT with a displaced detector array", Med. Phys. 29, 1634.

    Columns whose mirror image in the principal point is also on the
    detector are measured twice in a full circle; their weights and their
    mirrors' add up to one. Columns without a mirror are measured once
    and get weight 1. The weight changes smoothly (sin^2) over a band at
    each end of the overlap as wide as the unpaired part, or the whole
    overlap if that is narrower, so a nearly centered detector keeps 1/2
    almost everywhere.
    """
    pu, left, right = _detector_halves(geom)
    overlap = np.minimum(left, right)
    band = np.minimum(overlap, np.abs(right - left))[:, None]
    # x > 0 on the long side.
    side = np.where(right >= left, 1.0, -1.0)
    x = (np.arange(geom.n_u)[None, :] - pu[:, None]) * side[:, None]
    with np.errstate(divide='ignore', invalid='ignore'):
        ramp = (np.abs(x) - (overlap[:, None] - band)) / band
    ramp = np.clip(np.nan_to_num(ramp), 0.0, 1.0)
    return 0.5 + 0.5 * np.sign(x) * np.sin(np.pi / 2 * ramp) ** 2


def offset_padding(geom: ConeGeometry,
                   short_scan: str | bool = 'auto') -> tuple[int, int]:
    """Columns (low, high) to add to each side of the detector before
    ramp filtering. With an offset detector, points inside the field of
    view project beyond the short side of the detector in some views, and
    the ramp filter's response reaches there: without these columns that
    part of the filtered projection is lost and the reconstruction comes
    out too bright. (0, 0) for centered detectors and short scans."""
    if _uses_parker(geom, short_scan) or not _offset_detector(geom):
        return 0, 0
    _, left, right = _detector_halves(geom)
    low = int(np.ceil(max(0.0, float(np.max(right - left)))))
    high = int(np.ceil(max(0.0, float(np.max(left - right)))))
    return low, high


def pad_detector(geom: ConeGeometry, low: int, high: int) -> ConeGeometry:
    """The same geometry with `low` columns added before column 0 and
    `high` after the last one."""
    if not low and not high:
        return geom
    return dataclasses.replace(
        geom, det_center=geom.det_center +
        (high - low) / 2 * geom.det_u, n_u=geom.n_u + low + high)


def _uses_parker(geom: ConeGeometry, short_scan: str | bool) -> bool:
    if short_scan == 'auto':
        return not is_full_circle(geom.angles())
    return bool(short_scan)


def redundancy_weights(geom: ConeGeometry, short_scan: str | bool = 'auto'
                       ) -> tuple[np.ndarray, str]:
    """Weights that make every ray count once: 1/2 for a full circle
    (offset_detector_weights when the detector is off center), Parker
    weights for a short scan. Returns (n_angles, n_u) and a string
    saying which was used.

    short_scan: 'auto', True or False.
    """
    coverage, half_fan = scan_coverage(geom)
    full = is_full_circle(geom.angles())
    use_parker = _uses_parker(geom, short_scan)
    if not use_parker:
        note = 'full scan'
        if _offset_detector(geom):
            _, left, right = _detector_halves(geom)
            columns = 2 * float(np.median(np.minimum(left, right)))
            note += (f', offset detector weights ({columns:.0f} of '
                     f'{geom.n_u} columns overlap)')
            w = offset_detector_weights(geom)
        else:
            w = np.full((geom.n_angles, geom.n_u), 0.5)
        if not full:
            note += (f' (warning: only {np.rad2deg(coverage):.1f} degrees '
                     'covered; consider short-scan weights)')
        return w, note
    needed = np.pi + 2 * half_fan
    note = (f'short scan with Parker weights ({np.rad2deg(coverage):.1f} of '
            f'{np.rad2deg(needed):.1f} degrees needed)')
    if coverage < needed - 1e-3:
        note += '; warning: the scan is too short, expect artifacts'
    if _offset_detector(geom):
        note += ('; warning: Parker weights assume a centered detector, so '
                 'with this offset detector expect artifacts')
    return parker_weights(geom), note


def preweight_and_filter(
        projections: np.ndarray, geom: ConeGeometry,
        filter_name: str = 'ram-lak', cutoff: float = 1.0,
        short_scan: str | bool = 'auto', out: np.ndarray | None = None,
        pad: tuple[int, int] = (0, 0),
        progress: Callable[[int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        threads: int | None = None) -> tuple[np.ndarray | None, str]:
    """Turn raw line-integral projections (n_angles, n_v, n_u) into filtered
    projections ready for FDK backprojection. Every weight except the
    backprojection's own distance weight is folded in here, including the
    angular step, so backprojection is a plain weighted sum.

    threads: FFT threads (default: all CPUs).

    pad: (low, high) extra columns of filtered output before column 0 and
    after the last (see offset_padding); backproject them with
    pad_detector(geom, low, high).

    progress(done, total) is called every few projections; should_stop()
    is polled as often, and when it says True this returns (None, note).

    Returns (filtered float32 array, note about the redundancy weights).
    """
    proj = np.asarray(projections)
    if proj.shape != (geom.n_angles, geom.n_v, geom.n_u):
        raise ValueError(
            f'Projections have shape {proj.shape}, geometry expects '
            f'{(geom.n_angles, geom.n_v, geom.n_u)}')
    low, high = (int(p) for p in pad)
    if out is None:
        out = np.empty(proj.shape[:2] + (geom.n_u + low + high,),
                       dtype=np.float32)

    H, n_fft = ramp_kernel(geom.n_u + low + high, filter_name, cutoff)
    red, note = redundancy_weights(geom, short_scan)
    dbeta = angular_steps(geom.angles())
    pu, pv = geom.principal_point()
    sod, sdd = geom.sod(), geom.sdd()
    pitch_u = np.linalg.norm(geom.det_u, axis=1)
    iu = np.arange(geom.n_u, dtype=np.float64)
    iv = np.arange(geom.n_v, dtype=np.float64)

    uu = np.einsum('ij,ij->i', geom.det_u, geom.det_u)
    vv = np.einsum('ij,ij->i', geom.det_v, geom.det_v)
    uv = np.einsum('ij,ij->i', geom.det_u, geom.det_v)
    H = H.astype(np.complex64)
    if _fft is not None:
        fft, fft_kw = _fft, {'workers': threads or -1}
    else:
        fft, fft_kw = np.fft, {}

    cos_key, cos_w = None, None
    for k in range(geom.n_angles):
        if k % 8 == 0:
            if should_stop is not None and should_stop():
                return None, note
            if progress is not None:
                progress(k, geom.n_angles)
        # The cosine weight depends on the principal point, the distance
        # and the pixel steps, which on a circular orbit are the same for
        # every projection: compute it again only when they change (beyond
        # rounding: computed per view, they differ by about 1e-12).
        key = np.array([pu[k], pv[k], sdd[k], uu[k], vv[k], uv[k]])
        if cos_key is None or not (
                np.all(np.abs(key[:2] - cos_key[:2]) < 1e-6) and
                np.allclose(key[2:], cos_key[2:], rtol=1e-9, atol=0)):
            # Squared distance of each pixel from the principal point:
            # |a U + b V|^2 = a^2 U.U + 2 a b U.V + b^2 V.V, from 1D
            # offsets a, b (separable, so no (v, u, 3) temporaries).
            a = iu - pu[k]
            b = iv - pv[k]
            r2 = ((a * a * uu[k])[None, :] + (b * b * vv[k])[:, None] +
                  (2 * uv[k] * b)[:, None] * a[None, :])
            cos_w = (sdd[k] / np.sqrt(sdd[k] ** 2 + r2)).astype(np.float32)
            cos_key = key
        # Sample spacing on the virtual detector through the axis; the
        # angular step and this spacing scale the whole projection, so
        # they join the per-column redundancy weight in one multiply.
        tau = pitch_u[k] * sod[k] / sdd[k]
        column = (red[k] * (dbeta[k] / tau)).astype(np.float32)
        row = proj[k] * cos_w
        row *= column[None, :]
        F = fft.rfft(row, n=n_fft, axis=1, **fft_kw)
        F *= H
        res = fft.irfft(F, n=n_fft, axis=1, **fft_kw)
        # Columns before 0 are at the end of the circular result.
        if low:
            out[k, :, :low] = res[:, n_fft - low:]
        out[k, :, low:] = res[:, :geom.n_u + high]
    return out, note
