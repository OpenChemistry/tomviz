# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# NeXus NXtomo files (ESRF, Diamond and other synchrotrons): HDF5 with a
# group whose "definition" is NXtomo. Following the application definition
# (manual.nexusformat.org/classes/applications/NXtomo.html):
#
# * instrument/detector/data: every frame, (frames, rows, columns).
# * instrument/detector/image_key: 0 projection, 1 flat field, 2 dark
#   field, 3 invalid.
# * sample/rotation_angle: one angle per frame, with units.
# * instrument/detector/x_pixel_size and y_pixel_size (optional, with
#   units); ESRF's nxtomo library also writes real_x_pixel_size.
# * instrument/detector/image_key_control, from ESRF's nxtomo library: as
#   image_key, plus -1 for alignment frames, which image_key calls
#   projections. Alignment frames are left out.
#
# The first group with definition NXtomo is used, wherever it is in the
# file. Diamond's GDA writes the data and keys under data/, and strings as
# one-element arrays; checked on a file from Diamond's i13 beamline. ESRF
# writes .nx files, Diamond .nxs.
#
# A scan too big for the memory available is left to Tomviz's HDF5
# reader, which can open part of it (every n-th frame, or a region).
#
# The projections open as a tilt series with their angles. Flat and dark
# frames are counted but not opened: Tomviz's readers have no way yet to
# hand them on (the Data Exchange reader reads them, and they go no
# further either).

import os

import numpy as np

from tomviz.io import FileType, IOBase, Reader

import tomviz.internal_utils

from vtk import vtkImageData, vtkStringArray

ALIGNMENT, PROJECTION, FLAT, DARK = -1, 0, 1, 2

# Projections read at a time: one frame per read is slow in HDF5, all of
# them at once would double the memory needed.
BLOCK_BYTES = 64 << 20

# Length units to millimetres, angle units to degrees.
_LENGTH = {'m': 1e3, 'metre': 1e3, 'meter': 1e3, 'mm': 1.0,
           'millimetre': 1.0, 'millimeter': 1.0, 'um': 1e-3,
           '\u00b5m': 1e-3, '\u03bcm': 1e-3, 'micron': 1e-3,
           'microns': 1e-3, 'micrometre': 1e-3, 'micrometer': 1e-3,
           'nm': 1e-6, 'nanometre': 1e-6, 'nanometer': 1e-6}
_ANGLE = {'degree': 1.0, 'degrees': 1.0, 'deg': 1.0,
          'radian': np.degrees(1.0), 'radians': np.degrees(1.0),
          'rad': np.degrees(1.0)}


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    # Diamond's GDA writes strings as one-element arrays.
    if isinstance(value, np.ndarray) and value.size == 1:
        return _text(value.ravel()[0])
    return str(value)


def find_nxtomo(f: object) -> str | None:
    """The path of the first group whose definition is NXtomo."""
    def visit(name: str, obj: object) -> str | None:
        # A value other than None stops the walk through the file.
        if not hasattr(obj, 'keys') or 'definition' not in obj:
            return None
        try:
            if _text(obj['definition'][()]).strip() == 'NXtomo':
                return name
        except (TypeError, ValueError, KeyError):
            pass
        return None

    return f.visititems(visit)


def _first(group: object, names: list[str]) -> object | None:
    for name in names:
        if name in group:
            return group[name]
    return None


def _length_mm(dataset: object | None) -> float | None:
    if dataset is None:
        return None
    if 'units' not in dataset.attrs:
        print(f'{dataset.name} has no units, not used')
        return None
    units = _text(dataset.attrs['units']).strip()
    scale = _LENGTH.get(units.lower(), _LENGTH.get(units))
    if scale is None:
        print(f'{dataset.name}: unknown length unit {units!r}, not used')
        return None
    try:
        value = float(np.ravel(dataset[()])[0])
    except (TypeError, ValueError):
        # Placeholders occur: Diamond's i13 files link x_pixel_size to the
        # scan's identifier string.
        return None
    return value * scale if np.isfinite(value) and value > 0 else None


def _missing_sources(path: str, data: object) -> list[str]:
    """The files a virtual dataset's frames come from that are not there.
    h5py reads their frames as zeros, without an error."""
    if not data.is_virtual:
        return []
    folder = os.path.dirname(os.path.abspath(path))
    missing = set()
    for source in data.virtual_sources():
        name = source.file_name
        if name != '.' and not os.path.exists(os.path.join(folder, name)):
            missing.add(name)
    return sorted(missing)


def _runs(index: np.ndarray) -> list[np.ndarray]:
    """Consecutive runs of frame numbers."""
    return np.split(index, np.flatnonzero(np.diff(index) != 1) + 1)


def _read(path: str) -> vtkImageData | None:
    from tomviz.conebeam.operator_support import available_memory
    import h5py

    with h5py.File(path, 'r') as f:
        name = find_nxtomo(f)
        if name is None:
            # Not NXtomo: Tomviz's other HDF5 readers take the file.
            return None
        group = f[name]
        data = _first(group, ['instrument/detector/data', 'data/data'])
        if data is None or data.ndim != 3:
            raise ValueError(f'{path}: the NXtomo group {name} has no '
                             '3D detector data')
        missing = _missing_sources(path, data)
        if missing:
            raise ValueError(f'{path}: the frames are in other files, and '
                             f'these are not next to it: {", ".join(missing)}')
        n = data.shape[0]
        keys = _first(group, ['instrument/detector/image_key_control',
                              'instrument/detector/image_key',
                              'data/image_key'])
        keys = (np.zeros(n, int) if keys is None else
                np.asarray(keys[()]).astype(int).ravel())
        angles = _first(group, ['sample/rotation_angle',
                                'data/rotation_angle'])
        if angles is None:
            raise ValueError(f'{path}: the NXtomo group {name} has no '
                             'rotation angles')
        units = _text(angles.attrs.get('units', 'degree')).strip()
        if units.lower() not in _ANGLE:
            print(f'{angles.name}: unknown angle unit {units!r}, read as '
                  'degrees')
        theta = (np.asarray(angles[()], dtype=np.float64).ravel() *
                 _ANGLE.get(units.lower(), 1.0))
        if len(keys) != n or len(theta) != n:
            raise ValueError(f'{path}: {n} frames, but {len(keys)} image '
                             f'keys and {len(theta)} rotation angles')
        projections = np.flatnonzero(keys == PROJECTION)
        alignment = int(np.sum(keys == ALIGNMENT))
        if len(projections) == 0:
            raise ValueError(f'{path}: no projections (image key 0)')

        detector = group.get('instrument/detector', {})
        pixel_u = _length_mm(_first(detector, ['real_x_pixel_size',
                                               'x_pixel_size']))
        pixel_v = _length_mm(_first(detector, ['real_y_pixel_size',
                                               'y_pixel_size']))
        if bool(pixel_u) != bool(pixel_v):
            print(f'{path}: only one pixel size is usable; it is used for '
                  'both axes')
        pixel_u = pixel_u or pixel_v
        pixel_v = pixel_v or pixel_u

        rows, columns = data.shape[1:]
        dtype = data.dtype.newbyteorder('=')
        size = len(projections) * rows * columns * dtype.itemsize
        available = available_memory()
        if available is not None and size > 0.8 * available:
            print(f'{path}: the projections need {size / 2**30:.1f} GB, '
                  f'{available / 2**30:.1f} GB is available; opening the '
                  'file with the HDF5 reader, which can read part of it')
            return None

        # The rotation axis runs along the image columns, so each image
        # row is a line of the sinogram. Tomviz reconstructs one sinogram
        # per x, so x is the image row: (row, column, projection), as the
        # ZEISS reader.
        out = np.empty((rows, columns, len(projections)), dtype, order='F')
        block = max(1, BLOCK_BYTES // max(1, rows * columns * dtype.itemsize))
        done = 0
        for run in _runs(projections):
            for start in range(0, len(run), block):
                first = run[start]
                count = min(block, len(run) - start)
                frames = data[first:first + count]
                out[:, :, done:done + count] = np.moveaxis(frames, 0, 2)
                done += count

    image_data = vtkImageData()
    image_data.SetOrigin(0, 0, 0)
    image_data.SetExtent(0, rows - 1, 0, columns - 1,
                         0, len(projections) - 1)
    tomviz.internal_utils.set_array(image_data, out)
    tomviz.internal_utils.set_tilt_angles(image_data, theta[projections])
    if pixel_u:
        image_data.SetSpacing(pixel_v, pixel_u, pixel_u)
        units = vtkStringArray()
        units.SetName('units')
        units.SetNumberOfValues(3)
        for i in range(3):
            units.SetValue(i, 'mm')
        image_data.GetFieldData().AddArray(units)

    flats = int(np.sum(keys == FLAT))
    darks = int(np.sum(keys == DARK))
    print(f'{path}: {len(projections)} projections from the NXtomo group '
          f'{name}' + ('' if pixel_u else ', pixel size unknown') +
          (f'; {alignment} alignment frames left out' if alignment else '') +
          (f'; its {flats} flat and {darks} dark frames are not opened'
           if flats or darks else ''))
    return image_data


class NXtomoBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('NeXus NXtomo', ['nxs', 'nx'])


class NXtomoReader(Reader, NXtomoBase):

    def read(self, path: str) -> vtkImageData | None:
        return _read(path)
