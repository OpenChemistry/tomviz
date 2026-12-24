# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# Fraunhofer EZRT volumes (.rek), as VOLEX and Werth WinWerth write them.
# There is no public specification. The header is 2048 bytes, little
# endian:
#
# * the width, height, bits per voxel and number of slices as uint16 at
#   bytes 0, 2, 4 and 6, and the header size at byte 8, as TuvokIO's
#   REKConverter (MIT) reads them;
# * the voxel size and the slice step in micrometers as float32 at bytes
#   584 and 588, as gkv311/rekheader (MIT), a header writer, writes them.
#   It defines 16 bits as unsigned integers and 32 bits as float, and
#   leaves byte 8 zero, read here as 2048.
#
# The voxels follow, x fastest, one slice after another. Checked on a
# Werth scan on Zenodo (10042987, CC-BY-4.0): the slices fetched from the
# 16-bit file equal the TIFF stack published with it, and read the same
# as vtkTIFFReader reads those TIFFs. That record's 32-bit file is 20 MB
# longer than its header says and is not plain float32 after the header,
# so the size check refuses it.

import struct

import numpy as np

from tomviz.io import FileType, IOBase, Reader

import tomviz.internal_utils

from vtk import vtkImageData, vtkStringArray

_HEADER_SIZE = 2048
_DTYPES = {16: np.dtype('<u2'), 32: np.dtype('<f4')}


def _refuse(message: str) -> vtkImageData:
    print(f'Tomviz cannot open this .rek file: {message}')
    return vtkImageData()


def _read(path: str) -> vtkImageData:
    with open(path, 'rb') as f:
        header = f.read(_HEADER_SIZE)
        f.seek(0, 2)
        file_size = f.tell()
    if len(header) < _HEADER_SIZE:
        return _refuse('it is shorter than a .rek header')
    x, y, bits, z, header_size = struct.unpack_from('<5H', header)
    voxel_size, slice_step = struct.unpack_from('<2f', header, 584)
    if bits not in _DTYPES:
        return _refuse(f'Tomviz reads 16 and 32 bit .rek files; this one '
                       f'has {bits} bits per voxel')
    if header_size == 0:
        header_size = _HEADER_SIZE
    dtype = _DTYPES[bits]
    count = x * y * z
    if count == 0 or file_size != header_size + count * dtype.itemsize:
        return _refuse(f'a {x} x {y} x {z} volume of {bits} bit voxels '
                       f'after a {header_size} byte header does not fill '
                       f'the file\'s {file_size} bytes')

    volume = np.fromfile(path, dtype, count, offset=header_size)
    volume = volume.astype(dtype.newbyteorder('='), copy=False)
    volume = volume.reshape(z, y, x)

    image_data = vtkImageData()
    image_data.SetOrigin(0, 0, 0)
    image_data.SetExtent(0, x - 1, 0, y - 1, 0, z - 1)
    # (x, y, z), x fastest: the file's own order. Rows are not flipped:
    # a slice then shows as the same image in a TIFF stack does
    tomviz.internal_utils.set_array(image_data, volume.T)
    if (np.isfinite(voxel_size) and voxel_size > 0 and
            np.isfinite(slice_step) and slice_step > 0):
        image_data.SetSpacing(voxel_size, voxel_size, slice_step)
        units = vtkStringArray()
        units.SetName('units')
        units.SetNumberOfValues(3)
        for i in range(3):
            units.SetValue(i, 'um')
        image_data.GetFieldData().AddArray(units)
    else:
        image_data.SetSpacing(1, 1, 1)
    return image_data


class RekBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('Fraunhofer EZRT REK', ['rek'])


class RekReader(Reader, RekBase):

    def read(self, path: str) -> vtkImageData:
        return _read(path)
