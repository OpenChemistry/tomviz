###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Cone-beam acquisition geometry, and volume geometry.

Coordinates
-----------
World coordinates are (x, y, z) in physical units (usually mm). The
rotation axis is the world z axis and passes through the origin.

Every projection is described by four vectors, the same layout as ASTRA's
``cone_vec`` geometry, so measured per-projection geometries can be used
as they are:

* ``source``: the X-ray source position.
* ``det_center``: the center of the detector.
* ``det_u``: the step from one detector column to the next.
* ``det_v``: the step from one detector row to the next.

Projections are stored as ``(n_angles, n_v, n_u)`` arrays: index ``v`` runs
along ``det_v`` (roughly parallel to the rotation axis), index ``u`` runs
along ``det_u``. Detector index ``(n - 1) / 2`` is the detector center.

Volumes are stored as C-order ``(n_z, n_y, n_x)`` arrays, ``z`` along the
rotation axis, centered on the origin unless a ``center`` is given. Note
the order: ``VolumeGeometry`` takes its shape, voxel size and center as
(z, y, x), like the array, while world vectors are (x, y, z). A Tomviz
dataset is indexed (x, y, z) in Fortran order, so its spacing must be
reversed.

``projection_matrices()`` is all the backprojector needs.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Optional, Tuple

import numpy as np


@dataclass
class VolumeGeometry:
    """A box of voxels, centered on the origin unless center is given.
    shape, voxel_size and center are all (z, y, x), unlike world vectors;
    see the module docstring."""

    shape: tuple  # (n_z, n_y, n_x)
    voxel_size: tuple  # (dz, dy, dx), physical units
    center: tuple = (0.0, 0.0, 0.0)  # (z, y, x) of the box center

    def __post_init__(self):
        self.shape = tuple(int(n) for n in self.shape)
        if np.isscalar(self.voxel_size):
            self.voxel_size = (float(self.voxel_size),) * 3
        self.voxel_size = tuple(float(s) for s in self.voxel_size)
        if len(self.shape) != 3 or min(self.shape) < 1:
            raise ValueError(f'Invalid volume shape {self.shape}')
        if len(self.voxel_size) != 3 or min(self.voxel_size) <= 0:
            raise ValueError(f'Invalid voxel size {self.voxel_size}')
        self.center = tuple(float(c) for c in self.center)
        if len(self.center) != 3:
            raise ValueError(f'Invalid volume center {self.center}')

    def axis_coords(self, axis):
        """World coordinates of voxel centers along one array axis."""
        n = self.shape[axis]
        return ((np.arange(n) - (n - 1) / 2) * self.voxel_size[axis] +
                self.center[axis])

    def z_coords(self):
        return self.axis_coords(0)

    def y_coords(self):
        return self.axis_coords(1)

    def x_coords(self):
        return self.axis_coords(2)

    def slab_corners(self, z0, z1):
        """World coordinates of the 8 corners of the slab of z slices
        [z0, z1), measured at the outer voxel faces."""
        dz, dy, dx = self.voxel_size
        nz, ny, nx = self.shape
        zs = ((z0 - nz / 2) * dz, (z1 - nz / 2) * dz)
        ys = (-ny * dy / 2, ny * dy / 2)
        xs = (-nx * dx / 2, nx * dx / 2)
        cz, cy, cx = self.center
        return np.array([[x + cx, y + cy, z + cz]
                         for z in zs for y in ys for x in xs])


def _orbit(angles_deg, clockwise):
    """Angles in radians and the orbit basis for rotation about z: e_s
    from the axis towards the source (opposite to the rays), e_u along
    the detector rows, e_v along the axis. Each is (n_angles, 3)."""
    beta = np.deg2rad(np.asarray(angles_deg, dtype=np.float64).ravel())
    if clockwise:
        beta = -beta
    c, s = np.cos(beta), np.sin(beta)
    zero = np.zeros_like(beta)
    e_s = np.stack([c, s, zero], axis=1)
    e_u = np.stack([-s, c, zero], axis=1)
    e_v = np.tile([0.0, 0.0, 1.0], (len(beta), 1))
    return beta, e_s, e_u, e_v


def _astra_vectors(vectors):
    v = np.asarray(vectors, dtype=np.float64)
    if v.ndim != 2 or v.shape[1] != 12:
        raise ValueError('ASTRA vectors must have shape (n_angles, 12)')
    return v[:, 0:3], v[:, 3:6], v[:, 6:9], v[:, 9:12]


class _FlatDetector:
    """Per-projection vectors ``first`` (the source), det_center, det_u
    and det_v, and a flat detector of n_v rows by n_u columns."""

    def _check_vectors(self, first):
        names = (first, 'det_center', 'det_u', 'det_v')
        for name in names:
            v = np.asarray(getattr(self, name), dtype=np.float64)
            if v.ndim != 2 or v.shape[1] != 3:
                raise ValueError(f'{name} must have shape (n_angles, 3)')
            setattr(self, name, v)
        n = len(getattr(self, first))
        if n < 1:
            raise ValueError('Need at least one projection')
        for name in names[1:]:
            if len(getattr(self, name)) != n:
                raise ValueError(f'{name} has a different number of '
                                 f'projections from {first}')
        self.n_u = int(self.n_u)
        self.n_v = int(self.n_v)
        if self.n_u < 1 or self.n_v < 1:
            raise ValueError('Detector must have at least one pixel')

    @property
    def n_angles(self):
        return len(self.det_center)

    @property
    def detector_shape(self):
        return (self.n_v, self.n_u)

    def _pitch(self):
        """Typical detector pixel pitch (u, v)."""
        return (float(np.median(np.linalg.norm(self.det_u, axis=1))),
                float(np.median(np.linalg.norm(self.det_v, axis=1))))

    def pixel_positions(self, k):
        """World positions of the centers of every pixel of projection k,
        shape (n_v, n_u, 3)."""
        iu = np.arange(self.n_u) - (self.n_u - 1) / 2
        iv = np.arange(self.n_v) - (self.n_v - 1) / 2
        return (self.det_center[k] +
                iu[None, :, None] * self.det_u[k] +
                iv[:, None, None] * self.det_v[k])


@dataclass(eq=False)
class ConeGeometry(_FlatDetector):
    """Per-projection cone-beam geometry. See the module docstring."""

    source: np.ndarray  # (n_angles, 3)
    det_center: np.ndarray  # (n_angles, 3)
    det_u: np.ndarray  # (n_angles, 3), one column step
    det_v: np.ndarray  # (n_angles, 3), one row step
    n_u: int
    n_v: int
    # Nominal angles in radians, one per projection, when the geometry
    # came from a circular orbit. Otherwise they are derived from the
    # source positions.
    nominal_angles: Optional[np.ndarray] = field(default=None)

    def __post_init__(self):
        self._check_vectors('source')
        if np.any(np.linalg.norm(np.cross(self.det_u, self.det_v),
                                 axis=1) == 0):
            raise ValueError('det_u and det_v must not be parallel')
        # Depths are measured from the source towards the detector and
        # scaled to 1 at the origin, so it must be in front of the source.
        if np.any(self.sod() <= 0):
            raise ValueError('The origin (the center of the rotation) must '
                             'be in front of every source')
        if self.nominal_angles is not None:
            self.nominal_angles = np.asarray(self.nominal_angles,
                                             dtype=np.float64).ravel()
            if len(self.nominal_angles) != self.n_angles:
                raise ValueError('nominal_angles needs one angle per '
                                 'projection')

    # -- constructors ------------------------------------------------------

    @classmethod
    def circular(cls, angles_deg: Sequence[float], sod: float, sdd: float,
                 pixel_u: float, pixel_v: float, n_u: int, n_v: int,
                 offset_u: float = 0.0, offset_v: float = 0.0,
                 clockwise: bool = False,
                 tilt: float = 0.0) -> 'ConeGeometry':
        """A circular orbit around the z axis.

        angles_deg: projection angles in degrees.
        sod: source to rotation axis distance.
        sdd: source to detector distance.
        pixel_u, pixel_v: detector pixel pitch.
        n_u, n_v: detector columns and rows.
        offset_u, offset_v: where the central ray (the ray through the
            rotation axis, perpendicular to the detector) hits the detector,
            in pixels from the detector center. Use offset_u to correct a
            rotation axis that does not project onto the center column.
        clockwise: rotation direction seen from +z. Flipping it mirrors the
            reconstruction.
        tilt: rotation of the detector in its own plane, in degrees,
            about the central ray: positive turns the rows (det_u) towards
            det_v. Offsets are in the tilted pixel grid.
        """
        if not sod > 0 or not sdd > sod:
            raise ValueError('Need 0 < source-object distance < '
                             f'source-detector distance (got {sod}, {sdd})')
        if not pixel_u > 0 or not pixel_v > 0:
            raise ValueError('Pixel pitch must be positive')
        beta, e_s, e_u, e_v = _orbit(angles_deg, clockwise)
        if tilt:
            c, s = np.cos(np.deg2rad(tilt)), np.sin(np.deg2rad(tilt))
            e_u, e_v = c * e_u + s * e_v, c * e_v - s * e_u
        source = sod * e_s
        # The central ray hits the detector at index (n-1)/2 + offset, so
        # the detector center sits -offset pixels from that point.
        det_center = (-(sdd - sod) * e_s -
                      offset_u * pixel_u * e_u -
                      offset_v * pixel_v * e_v)
        geom = cls(source, det_center, pixel_u * e_u, pixel_v * e_v,
                   n_u, n_v, nominal_angles=beta)
        return geom

    @classmethod
    def from_astra_vectors(cls, vectors, n_u, n_v):
        """From an ASTRA ``cone_vec`` array of shape (n_angles, 12):
        source, detector center, u step, v step."""
        return cls(*_astra_vectors(vectors), n_u, n_v)

    # -- derived quantities ------------------------------------------------

    def _normal_unit(self):
        n = np.cross(self.det_u, self.det_v)
        return n / np.linalg.norm(n, axis=1, keepdims=True)

    def central_axis(self):
        """Unit vector from each source perpendicular to its detector."""
        n = self._normal_unit()
        sign = np.sign(np.einsum('ij,ij->i', n,
                                 self.det_center - self.source))
        return n * sign[:, None]

    def sod(self):
        """Distance from each source to the origin, measured along the
        central axis (the source to rotation axis distance when the
        detector is parallel to the axis)."""
        return np.einsum('ij,ij->i', -self.source, self.central_axis())

    def sdd(self):
        """Perpendicular distance from each source to its detector."""
        return np.einsum('ij,ij->i', self.det_center - self.source,
                         self.central_axis())

    def angles(self):
        """Source angle around z for every projection, in radians,
        counter-clockwise seen from +z, in the order of the projections
        and unwrapped from one to the next. Code using it must not assume
        the angles are sorted or cover less than one turn."""
        if self.nominal_angles is not None:
            beta = np.asarray(self.nominal_angles, dtype=np.float64)
        else:
            beta = np.arctan2(self.source[:, 1], self.source[:, 0])
        return np.unwrap(beta)

    def projection_matrices(self):
        """(n_angles, 3, 4) matrices P such that for a world point r,
        ``h = P @ [r, 1]`` gives detector index coordinates
        ``u = h[0] / h[2]``, ``v = h[1] / h[2]``, and ``h[2]`` is the
        point's depth along the central axis divided by the SOD (so it is
        1 at the origin, and along the rotation axis when the detector is
        parallel to it). FDK's distance weight is ``1 / h[2]**2``.
        """
        S, D, U, V = self.source, self.det_center, self.det_u, self.det_v
        n = np.cross(U, V)
        # Dual basis vectors: x . u_star gives the u coordinate of an
        # in-plane vector x, even when U and V are not orthogonal.
        u_star = np.cross(V, n)
        u_star /= np.einsum('ij,ij->i', U, u_star)[:, None]
        v_star = np.cross(n, U)
        v_star /= np.einsum('ij,ij->i', V, v_star)[:, None]
        d = D - S
        dn = np.einsum('ij,ij->i', d, n)
        cu = (self.n_u - 1) / 2
        cv = (self.n_v - 1) / 2

        def row(vec):
            # Linear form x -> vec . (x - S), as a 4-vector.
            return np.concatenate(
                [vec, -np.einsum('ij,ij->i', vec, S)[:, None]], axis=1)

        den = row(n)
        sd_u = np.einsum('ij,ij->i', S - D, u_star)
        sd_v = np.einsum('ij,ij->i', S - D, v_star)
        num_u = sd_u[:, None] * den + dn[:, None] * row(u_star) + cu * den
        num_v = sd_v[:, None] * den + dn[:, None] * row(v_star) + cv * den
        P = np.stack([num_u, num_v, den], axis=1)
        # Scale so that h[2] is 1 at the origin (on the rotation axis).
        P /= P[:, 2, 3][:, None, None]
        return P

    def principal_point(self):
        """Detector index coordinates (u, v) of the foot of the
        perpendicular from each source onto its detector plane."""
        P = self.projection_matrices()
        foot = self.source + self.central_axis() * self.sdd()[:, None]
        h = np.einsum('kij,kj->ki', P,
                      np.concatenate([foot, np.ones((len(foot), 1))],
                                     axis=1))
        return h[:, 0] / h[:, 2], h[:, 1] / h[:, 2]

    def ray_parameters(self) -> Tuple[np.ndarray, ...]:
        """Rays as origin(iu, iv) + t * direction(iu, iv), both linear in
        the pixel indices: six (n_angles, 3) arrays (o0, o_u, o_v, d0, d_u,
        d_v) with origin = o0 + iu o_u + iv o_v and likewise direction.
        Rays start at the source and reach pixel (iu, iv) at t = 1."""
        cu = (self.n_u - 1) / 2
        cv = (self.n_v - 1) / 2
        zero = np.zeros_like(self.source)
        d0 = self.det_center - cu * self.det_u - cv * self.det_v - self.source
        return (self.source.copy(), zero, zero, d0, self.det_u.copy(),
                self.det_v.copy())

    def default_volume(self, shape=None, voxel_size=None):
        """A volume that covers the field of view, with the voxel size
        equal to the detector pitch demagnified to the rotation axis."""
        mag = float(np.median(self.sdd() / self.sod()))
        pu, pv = self._pitch()
        if voxel_size is None:
            voxel_size = pu / mag
        if shape is None:
            nxy = max(1, int(round(self.n_u * pu / mag / voxel_size)))
            nz = max(1, int(round(self.n_v * pv / mag / voxel_size)))
            shape = (nz, nxy, nxy)
        return VolumeGeometry(shape, voxel_size)
