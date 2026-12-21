"""Beam hardening correction of cone-beam projections, before FDK.

A lab X-ray source sends a spectrum, and low energies are absorbed first,
so the line integrals -ln(I/I0) grow more slowly than the path length
through the sample. In the reconstruction a uniform material then looks
darker inside than at its edges (cupping), with dark streaks between
dense parts.

The correction maps each line integral p to a polynomial
p + c2 p^2 + c3 p^3 that grows linearly with the path length again. The
coefficients are typed in, or fitted as in the empirical cupping
correction of Kachelriess, Sourbelle and Kalender, Med. Phys. 33:1269
(2006). Reconstruction is linear, so the reconstruction of the corrected
projections is f1 + c2 f2 + c3 f3, where fi reconstructs p^i. A thin
slab through the middle of the volume is reconstructed for each power,
and the coefficients are those that make the main material there as
uniform as possible. Voxels much denser than it, and their surroundings,
are left out of the fit: one polynomial can only linearise one material.
"""

from typing import Callable

import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.conebeam import fdk
from tomviz.conebeam.operator_support import build_geometry, worker_threads
from tomviz.dataset import Dataset
from tomviz.projectors import ConeGeometry, VolumeGeometry

DEGREES = (2, 3)
# The slab reconstructed for the fit: slices, and voxels across at most
FIT_SLICES = 4
FIT_SIZE = 256
# Voxels of the fit slab left out next to the material's edges, and
# around anything denser than DENSER times the material
EDGE = 4
DENSER = 1.3
MIN_VOXELS = 1000
# Above this share of the sample denser than the fitted material, the
# operator warns: the correction is extrapolated there
WARN_DENSER = 0.05
# The basis images are low-passed: noise in p^2 follows the noise in p,
# and an unfiltered fit would cancel noise instead of cupping
FIT_FILTER = 'hann'
FIT_CUTOFF = 0.5


def powers(p: np.ndarray, coefficients: list[float]) -> np.ndarray:
    """p + c2 p^2 + c3 p^3 + ..., for coefficients [c2, c3, ...]. The
    powers keep the sign of p, so that noise around 0 stays around 0."""
    out = np.array(p, dtype=np.float32)
    magnitude = np.abs(out)
    term = out.copy()
    for c in coefficients:
        term *= magnitude
        out += np.float32(c) * term
    return out


def increasing(coefficients: list[float], top: float) -> bool:
    """Whether p + c2 p^2 + ... keeps growing from 0 to top."""
    p = np.linspace(0.0, top, 1001)
    slope = 1 + sum((i + 2) * c * p ** (i + 1)
                    for i, c in enumerate(coefficients))
    return bool(np.all(slope > 0))


def material_level(image: np.ndarray, bins: int = 256) -> float | None:
    """The level of the most common material in a reconstruction of line
    integrals, where air is about 0: the peak of the histogram of the
    voxels that are clearly not air. None if there are none."""
    top = float(np.percentile(image, 99.9))
    values = image[image > 0.1 * top]
    if top <= 0 or values.size == 0:
        return None
    counts, edges = np.histogram(values, bins)
    counts = np.convolve(counts, np.ones(5), mode='same')
    peak = int(np.argmax(counts))
    return float((edges[peak] + edges[peak + 1]) / 2)


def spread(values: np.ndarray) -> float:
    """Median absolute deviation over the median."""
    middle = np.median(values)
    return float(np.median(np.abs(values - middle)) / middle)


def fit_slab(geom: ConeGeometry, slices: int = FIT_SLICES,
             size: int = FIT_SIZE) -> tuple[ConeGeometry, VolumeGeometry,
                                            slice]:
    """The slab to fit on, through the plane of the source orbit (where
    FDK is exact), and the detector rows it needs: the cropped geometry,
    the slab and those rows."""
    default = geom.default_volume()
    _, n, _ = default.shape
    voxel = default.voxel_size[1] * max(1.0, n / size)
    n = max(1, int(round(n * default.voxel_size[1] / voxel)))
    z = float(np.median(geom.source[:, 2]))
    slab = VolumeGeometry((slices, n, n), voxel, center=(z, 0.0, 0.0))
    corners = np.c_[slab.slab_corners(0, slices), np.ones(8)]
    h = np.einsum('kij,cj->kci', geom.projection_matrices(), corners)
    v = h[..., 1] / h[..., 2]
    r0 = max(0, int(np.floor(v.min())) - 1)
    r1 = min(geom.n_v, int(np.ceil(v.max())) + 2)
    if r1 <= r0:
        raise ValueError('The middle of the volume is not on the detector')
    shift = (r0 + r1 - 1) / 2 - (geom.n_v - 1) / 2
    cropped = ConeGeometry(geom.source, geom.det_center + shift * geom.det_v,
                           geom.det_u, geom.det_v, geom.n_u, r1 - r0,
                           nominal_angles=geom.nominal_angles)
    return cropped, slab, slice(r0, r1)


def fit(projections: np.ndarray, geom: ConeGeometry, degree: int = 2,
        threads: int | None = None, backend: str = 'cpu',
        progress: Callable[[float], None] | None = None,
        should_stop: Callable[[], bool] | None = None
        ) -> tuple[list[float], float, float, float] | None:
    """Fit [c2, ...] (up to degree) to (n_angles, n_v, n_u) projections.
    Returns them with the spread of the material in the fit slab before
    and after, as the median absolute deviation over the median, and the
    share of the sample there denser than DENSER times the material (the
    correction is extrapolated for it); None if stopped. Raises
    ValueError if it cannot fit, or if the correction would not grow with
    the attenuation over all the projections."""
    if degree not in DEGREES:
        raise ValueError(f'Degree {degree}: choose 2 or 3')
    cropped, slab, rows = fit_slab(geom)
    reach = float(np.nanmax(np.abs(projections)))
    p = projections[:, rows]
    if not np.isfinite(p).all():
        raise ValueError('The projections hold NaN or infinite values')
    top = float(np.abs(p).max())
    if top <= 0:
        raise ValueError('The projections are all 0')
    basis = []
    for i in range(1, degree + 1):
        def part(fraction: float, i: int = i) -> None:
            if progress is not None:
                progress((i - 1 + fraction) / degree)

        x = (p / np.float32(top)).astype(np.float32)
        x *= np.abs(x) ** (i - 1)  # keeps the sign, as powers() does
        f = fdk(np.ascontiguousarray(x), cropped, slab,
                filter_name=FIT_FILTER, cutoff=FIT_CUTOFF,
                threads=threads, backend=backend, progress=part,
                should_stop=should_stop, overwrite=True)
        if f is None:
            return None
        basis.append(f)

    import scipy.ndimage
    plane = np.zeros((3, 3, 3), dtype=bool)
    plane[1] = scipy.ndimage.generate_binary_structure(2, 1)
    f1 = basis[0]
    level = material_level(f1)
    inner = np.zeros(f1.shape, dtype=bool)
    denser = 0.0
    if level is not None:
        material = f1 > level / 2
        # The field of view is the disk the slab is drawn around
        n = f1.shape[1]
        yy, xx = np.ogrid[:n, :n]
        r = np.hypot(yy - (n - 1) / 2, xx - (n - 1) / 2)
        if material[:, (r > n / 2 - 2) & (r < n / 2)].mean() > 0.5:
            raise ValueError('The sample is wider than the field of view, '
                             'so its projections are cut off; the fit '
                             'needs the whole sample in view')
        material &= r < n / 2 - 2
        denser = float((material & (f1 > DENSER * level)).sum() /
                       max(1, material.sum()))
        inner = scipy.ndimage.binary_erosion(material, plane,
                                             iterations=EDGE)
        # Denser parts, and the streaks around them
        inner &= ~scipy.ndimage.binary_dilation(f1 > DENSER * level, plane,
                                                iterations=EDGE)
    if inner.sum() < MIN_VOXELS:
        raise ValueError('Too little material in the middle of the volume '
                         'to fit the correction to')
    # The most uniform f1 + c2 f2 + ... relative to its mean: minimising
    # c C c / (c m)^2 gives c along C^-1 m (C the covariance of the
    # basis over the material, m the means), scaled to c1 = 1
    values = np.stack([b[inner] for b in basis], axis=1).astype(np.float64)
    c = np.linalg.solve(np.cov(values, rowvar=False), values.mean(axis=0))
    c = c[1:] / c[0]
    coefficients = [float(ci) / top ** (i + 1) for i, ci in enumerate(c)]
    if not increasing(coefficients, reach):
        raise ValueError('The fitted correction does not grow with the '
                         'attenuation; the sample may hold several dense '
                         'materials. Try degree 2, or type in coefficients')
    before = spread(f1[inner])
    after = spread(sum(b[inner] * w for b, w in zip(basis, [1.0, *c])))
    if after >= before:
        raise ValueError('No correction found that makes the material more '
                         'uniform; the data may be too noisy, or hold '
                         'several materials. Type in coefficients instead')
    return coefficients, before, after, denser


class BeamHardeningCorrectionOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, mode: str = 'fit',
                  degree: int = 2, coefficient_2: float = 0.0,
                  coefficient_3: float = 0.0,
                  geometry_source: str = 'circular', sod: float = 100.0,
                  sdd: float = 200.0, pixel_size: float = 0.1,
                  offset_u: float = 0.0, offset_v: float = 0.0,
                  clockwise: bool = False, geometry_file: str | None = None,
                  max_threads: int = 8,
                  backend: str = 'auto') -> dict | None:
        """Correct beam hardening in a tilt series of line integrals."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if scalars.ndim != 3:
            raise RuntimeError('Expected a stack of projections')
        if mode not in ('fit', 'manual'):
            raise RuntimeError(f"Unknown mode {mode!r}; choose 'fit' or "
                               "'manual'")
        self.progress.maximum = 100
        self.progress.value = 0

        def progress(fraction: float) -> None:
            self.progress.value = int(round(90 * fraction))

        before = after = denser = float('nan')
        if mode == 'manual':
            coefficients = [coefficient_2, coefficient_3]
            reach = float(np.nanmax(np.abs(scalars)))
            if not increasing(coefficients, reach):
                raise RuntimeError(
                    'These coefficients make the correction fall as the '
                    f'attenuation grows, before it reaches {reach:.3g}')
        else:
            self.progress.message = 'Fitting the correction'
            # Tomviz keeps (x along the axis, y across it, angle)
            projections = np.moveaxis(scalars, 2, 0)
            n_angles, n_v, n_u = projections.shape
            try:
                geom = build_geometry(
                    n_angles, n_u, n_v, dataset.tilt_angles,
                    geometry_source, sod, sdd, pixel_size, offset_u,
                    offset_v, clockwise, geometry_file)
                result = fit(projections, geom, degree,
                             threads=worker_threads(max_threads),
                             backend=backend, progress=progress,
                             should_stop=lambda: self.canceled)
            except ValueError as e:
                raise RuntimeError(str(e)) from e
            if result is None:
                return None
            coefficients, before, after, denser = result
            if denser > WARN_DENSER:
                print(f'Warning: {100 * denser:.0f} % of the sample is '
                      f'more than {DENSER} times as dense as the material '
                      'the correction was fitted on; it is extrapolated '
                      'there, and may under- or overcorrect it')
            coefficients += [0.0] * (2 - len(coefficients))
        self.progress.message = 'Correcting the projections'
        corrected = np.empty(scalars.shape, dtype=np.float32, order='F')
        for k in range(scalars.shape[2]):
            if self.canceled:
                return None
            corrected[:, :, k] = powers(scalars[:, :, k], coefficients)
            self.progress.value = 90 + int(10 * (k + 1) / scalars.shape[2])
        dataset.active_scalars = corrected

        table = tomviz.utils.make_spreadsheet(
            ['Coefficient of p^2', 'Coefficient of p^3',
             'Spread Before (%)', 'Spread After (%)',
             'Denser Than Fitted (%)'],
            np.array([[*coefficients, 100 * before, 100 * after,
                       100 * denser]]))
        return {'correction': table}
