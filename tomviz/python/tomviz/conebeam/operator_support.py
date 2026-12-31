###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""For the cone-beam operators: operator parameters to geometries, tilt
series to projections, and volumes back into Tomviz datasets."""

import ctypes
import os
import sys

import numpy as np

from tomviz.projectors.backproject_cpu import default_threads
from tomviz.projectors.geometry import ConeGeometry, VolumeGeometry

from .filtering import _detector_halves


def load_geometry_vectors(path):
    """An (n, 12) array of ASTRA cone_vec rows from a text or .npy file."""
    if not path:
        raise RuntimeError('Choose a geometry vectors file')
    if str(path).lower().endswith('.npy'):
        vecs = np.load(path)
    else:
        vecs = np.loadtxt(path, delimiter=',' if str(path).lower()
                          .endswith('.csv') else None, ndmin=2)
    vecs = np.asarray(vecs, dtype=np.float64)
    if vecs.ndim != 2 or vecs.shape[1] != 12:
        raise RuntimeError(f'{path}: expected 12 numbers per row, got an '
                           f'array of shape {vecs.shape}')
    return vecs


def build_geometry(n_angles: int, n_u: int, n_v: int,
                   angles_deg: np.ndarray | None, geometry_source: str,
                   sod: float, sdd: float, pixel_size: float,
                   offset_u: float, offset_v: float, clockwise: bool,
                   geometry_file: str | None,
                   tilt: float = 0.0) -> ConeGeometry:
    """The ConeGeometry the operator parameters describe: a circular
    orbit, or per-projection vectors from a file."""
    if geometry_source == 'file':
        vecs = load_geometry_vectors(geometry_file)
        if len(vecs) != n_angles:
            raise RuntimeError(
                f'The geometry file has {len(vecs)} rows but there are '
                f'{n_angles} projections')
        return ConeGeometry.from_astra_vectors(vecs, n_u, n_v)
    if angles_deg is None or len(angles_deg) != n_angles:
        raise RuntimeError('Every projection needs a tilt angle (degrees)')
    return ConeGeometry.circular(angles_deg, sod, sdd, pixel_size,
                                 pixel_size, n_u, n_v, offset_u=offset_u,
                                 offset_v=offset_v, clockwise=clockwise,
                                 tilt=tilt)


def build_volume(geom, volume_size_xy=0, volume_size_axial=0,
                 voxel_size=0.0):
    """The volume to reconstruct; zeros mean 'cover the field of view' and
    'detector pitch over magnification'. With an offset detector the field
    of view reaches as far as the detector's long side on both sides of
    the axis."""
    default = geom.default_volume(
        voxel_size=voxel_size if voxel_size > 0 else None)
    nz, ny, _ = default.shape
    _, left, right = _detector_halves(geom)
    reach = float(np.median(np.maximum(left, right)))
    if reach > geom.n_u / 2 + 0.5:
        mag = float(np.median(geom.sdd() / geom.sod()))
        pitch = float(np.median(np.linalg.norm(geom.det_u, axis=1)))
        ny = max(1, int(round(2 * reach * pitch / mag /
                              default.voxel_size[1])))
    if volume_size_axial > 0:
        nz = volume_size_axial
    if volume_size_xy > 0:
        ny = volume_size_xy
    vol_geom = VolumeGeometry((nz, ny, ny), default.voxel_size)
    check_memory(vol_geom)
    return vol_geom


def worker_threads(max_threads):
    """At most max_threads, and no more than the CPUs available: beyond a
    few threads backprojection is limited by memory bandwidth, and each
    thread holds its own scratch memory."""
    return max(1, min(int(max_threads), default_threads()))


def available_memory():
    """Bytes of memory available to new allocations, or None if unknown."""
    if sys.platform == 'win32':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong),
                        ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong),
                        ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong),
                        ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong),
                        ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullAvailPhys
        return None
    try:
        # Linux: free memory plus what the kernel can reclaim (caches),
        # within a container's own limit (cgroup v2) if it has one
        with open('/proc/meminfo') as f:
            available = next(int(line.split()[1]) * 1024 for line in f
                             if line.startswith('MemAvailable:'))
        try:
            with open('/sys/fs/cgroup/memory.max') as f:
                limit = f.read().strip()
            with open('/sys/fs/cgroup/memory.current') as f:
                used = int(f.read())
            if limit != 'max':
                available = min(available, max(0, int(limit) - used))
        except (OSError, ValueError):
            pass
        return available
    except (OSError, StopIteration, ValueError):
        pass
    try:
        # Elsewhere (macOS) the total: free pages leave out the file cache,
        # which the system gives back when needed
        return os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
    except (AttributeError, ValueError, OSError):
        return None


def check_memory(vol_geom):
    """Refuse a volume that cannot fit: the reconstruction and its copy in
    Tomviz's layout, 8 bytes per voxel, must fit in the available memory."""
    available = available_memory()
    if available is None:
        return
    needed = 8 * int(np.prod(vol_geom.shape, dtype=np.int64))
    if needed > available:
        nz, ny, nx = vol_geom.shape
        raise RuntimeError(
            f'A {nx} x {ny} x {nz} volume needs about {needed / 1e9:.1f} GB '
            f'but this computer has {available / 1e9:.1f} GB available; '
            'choose a smaller volume or larger voxels')


def projections_from_tilt_series(tilt_series):
    """Tomviz tilt series (x along the rotation axis, y across it, angle)
    to a C-contiguous float32 (angle, v, u) stack, a new array."""
    if tilt_series is None:
        raise RuntimeError('No scalars found!')
    if tilt_series.ndim != 3:
        raise RuntimeError('Expected a stack of projections')
    # A copy even when moveaxis already gives a C-contiguous view (a single
    # detector row does): the reconstruction filters this array in place.
    return np.array(np.moveaxis(tilt_series, 2, 0), dtype=np.float32,
                    order='C', copy=True)


def set_volume(child, vol, vol_geom):
    """Store a (z along the axis, y, x) volume in a tomviz dataset, which
    wants x along the axis. (z, x, y) keeps the axes right-handed."""
    child.active_scalars = np.asfortranarray(vol.transpose(0, 2, 1))
    dz, dy, dx = vol_geom.voxel_size
    child.spacing = [dz, dx, dy]
