# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# HyperSpy files (.hspy): HDF5 with the signal in /Experiments/<name>/data
# and one group per axis of the data array, in its order, beside it:
# /Experiments/<name>/axis-<i>, with the attributes navigate, units, and
# for a uniform axis scale and offset, or for a non-uniform one the axis
# values (an attribute or a dataset named "axis"). The C++ reader hands
# on the .hspy files that have /Experiments, and reads what this reader
# refuses (spectra, complex data) as plain HDF5, as before. Checked
# against the test files of ETSpy (NIST's electron tomography package,
# which saves its tilt series as .hspy), files saved by HyperSpy 2.6, and
# the hspy writer of RosettaSciIO.
#
# A tilt series is a stack whose first axis is in degrees. ETSpy also
# keeps the angles in metadata/Tomography/_sig_tilts/data, one per image;
# for a tilt series they are used when they are there.

import h5py
import numpy as np

from tomviz.io import FileType, IOBase, Reader

import tomviz.internal_utils

from vtk import vtkImageData, vtkStringArray

_DEGREES = ('deg', 'degree', 'degrees', '°')


def _text(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    value = str(value).strip()
    # HyperSpy 2 saves an unset unit as "_None_" (an unset value of any
    # kind); "<undefined>" is accepted as well.
    return '' if value in ('_None_', '<undefined>') else value


def _length_unit(unit):
    # Compare micrometres however they are spelled.
    return unit.replace('µ', 'u').replace('μ', 'u')


def _axis(group, size):
    """(values, scale, unit, navigate) of one axis group. values is None
    when the axis has none of its own, scale when it is not uniform."""
    attrs = group.attrs if group is not None else {}
    unit = _text(attrs.get('units', ''))
    navigate = bool(attrs.get('navigate', False))
    try:
        # A non-uniform axis (HyperSpy's DataAxis) has no scale.
        scale = float(attrs['scale']) if 'scale' in attrs else None
        offset = float(attrs.get('offset', 0.0))
    except (TypeError, ValueError):
        scale, offset = None, 0.0
    values = None
    if group is not None:
        if 'axis' in attrs:
            values = np.ravel(np.asarray(attrs['axis'], dtype=np.float64))
        elif isinstance(group.get('axis'), h5py.Dataset):
            values = np.ravel(group['axis'][()]).astype(np.float64)
    if values is None and scale is not None:
        values = offset + scale * np.arange(size)
    if values is not None and len(values) != size:
        values = None
    return values, scale, unit, navigate


def _etspy_tilts(group, size):
    dataset = group.get('metadata/Tomography/_sig_tilts/data')
    if not isinstance(dataset, h5py.Dataset):
        return None
    tilts = np.ravel(dataset[()]).astype(np.float64)
    # ETSpy fills the list with zeros for a stack made without tilts; the
    # stack's own axis has the angles then.
    if (len(tilts) != size or not np.isfinite(tilts).all() or
            np.ptp(tilts) == 0):
        return None
    return tilts


class HyperSpyBase(IOBase):

    @staticmethod
    def file_type():
        return FileType('HyperSpy', ['hspy'])


class HyperSpyReader(Reader, HyperSpyBase):

    def read(self, path):
        with h5py.File(path, 'r') as f:
            experiments = f.get('Experiments')
            names = [] if not isinstance(experiments, h5py.Group) else [
                name for name in experiments
                if isinstance(experiments[name], h5py.Group) and
                isinstance(experiments[name].get('data'), h5py.Dataset)]
            if not names:
                print('This .hspy file has no HyperSpy signal in '
                      '/Experiments')
                return vtkImageData()
            if len(names) > 1:
                print(f'This HyperSpy file has {len(names)} signals; '
                      'opening the first')
            group = experiments[names[0]]
            dataset = group['data']
            if dataset.ndim not in (2, 3) or dataset.dtype.kind not in 'uif':
                print('The HyperSpy reader opens images, stacks and volumes '
                      f'of real numbers, not {dataset.ndim}D {dataset.dtype} '
                      'data')
                return vtkImageData()
            axes = [_axis(group.get(f'axis-{i}'), n)
                    for i, n in enumerate(dataset.shape)]
            # The images are the last two axes; a spectrum image has its
            # signal (the spectrum) last instead.
            if any(navigate for (_, _, _, navigate) in axes[-2:]):
                print('The HyperSpy reader opens images and stacks of '
                      'images, not spectra or spectrum images')
                return vtkImageData()
            data = dataset[()]
            tilts = _etspy_tilts(group, data.shape[0]) \
                if data.ndim == 3 else None

        if data.ndim == 2:
            data = data[np.newaxis]
            axes.insert(0, (None, None, '', True))
        (values_z, scale_z, unit_z, _), (_, scale_y, unit_y, _), \
            (_, scale_x, unit_x, _) = axes

        # (image, row, column) to (column, row, image), the layout VTK
        # reads a TIFF of the same images in. The transpose is a view.
        data = np.transpose(data, (2, 1, 0))

        image_data = vtkImageData()
        image_data.SetOrigin(0, 0, 0)
        image_data.SetSpacing(1, 1, 1)
        x, y, z = data.shape
        image_data.SetExtent(0, x - 1, 0, y - 1, 0, z - 1)
        tomviz.internal_utils.set_array(image_data, data)

        unit = _length_unit(unit_x)
        if (unit and unit == _length_unit(unit_y) and
                scale_x is not None and scale_y is not None and
                np.isfinite([scale_x, scale_y]).all() and
                scale_x > 0 and scale_y > 0):
            spacing_z = scale_x
            if (_length_unit(unit_z) == unit and scale_z is not None and
                    np.isfinite(scale_z) and scale_z > 0):
                spacing_z = scale_z
            image_data.SetSpacing(scale_x, scale_y, spacing_z)
            units = vtkStringArray()
            units.SetName('units')
            units.SetNumberOfValues(3)
            for i in range(3):
                units.SetValue(i, unit)
            image_data.GetFieldData().AddArray(units)

        # Only a stack calibrated in degrees is a tilt series (ETSpy may
        # carry its tilt metadata over to a reconstruction).
        if unit_z.lower() not in _DEGREES:
            tilts = None
        elif tilts is None:
            tilts = values_z
        if tilts is not None and z > 1 and np.isfinite(tilts).all():
            tomviz.internal_utils.set_tilt_angles(image_data,
                                                  tilts.astype(np.float64))

        return image_data
