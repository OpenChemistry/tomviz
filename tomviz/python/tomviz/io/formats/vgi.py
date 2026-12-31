# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# VGStudio MAX volume descriptions (.vgi) with their raw volume, as
# VGStudio, Waygate (GE) phoenix datos|x and Nikon CT Pro write them.
# There is no public specification. A .vgi is text in {blocks} of
# [sections] of "key = value" lines, keys in either case. Read here:
#
# * {volume1} [file1]: Name (the raw file, often an absolute Windows
#   path: it is looked for next to the .vgi), FileFormat raw, Size
#   (x y z), Datatype ("unsigned integer", "signed integer", "float")
#   and BitsPerElement. The raw file is little endian, x fastest, after
#   SkipHeader bytes (none if it is not given).
# * Mirror (x y z flags) in [file1]: each set flag reverses that axis of
#   the file. Checked on a Waygate scan on Zenodo (20324596, CC-BY-4.0)
#   with Mirror = 0 1 1, against the surface model published with it,
#   in VGStudio's coordinates: with y and z reversed, 99.7 % of the
#   model's vertices lie on the scanned object; with any other
#   combination of reversed axes, 28 % or fewer.
# * The voxel size: resolution and unit in [geometry], or else in the
#   scene's [resolution].

import os
import re

import numpy as np

from tomviz.io import FileType, IOBase, Reader

import tomviz.internal_utils

from vtk import vtkImageData, vtkStringArray

_DTYPES = {('unsigned integer', 8): 'u1', ('unsigned integer', 16): '<u2',
           ('unsigned integer', 32): '<u4', ('signed integer', 8): 'i1',
           ('signed integer', 16): '<i2', ('signed integer', 32): '<i4',
           ('float', 32): '<f4', ('float', 64): '<f8'}
_UNITS = {'mm': 'mm', 'um': 'um', 'µm': 'um', 'nm': 'nm', 'cm': 'cm',
          'm': 'm'}


def _refuse(message: str) -> vtkImageData:
    print(f'Tomviz cannot open this .vgi file: {message}')
    return vtkImageData()


def _parse(text: str) -> dict[tuple[str, str], dict[str, str]]:
    """{(block, section): {key: value}}, names and keys in lower case;
    the first of repeated keys is kept."""
    sections: dict[tuple[str, str], dict[str, str]] = {}
    block = section = ''
    for line in text.splitlines():
        line = line.strip()
        if m := re.fullmatch(r'\{(.*)\}', line):
            block, section = m.group(1).strip().lower(), ''
        elif m := re.fullmatch(r'\[(.*)\]', line):
            section = m.group(1).strip().lower()
        elif '=' in line:
            key, value = line.split('=', 1)
            entries = sections.setdefault((block, section), {})
            entries.setdefault(key.strip().lower(), value.strip())
    return sections


def _numbers(value: str | None, count: int) -> list[float] | None:
    try:
        numbers = [float(v) for v in (value or '').split()]
    except ValueError:
        return None
    return numbers if len(numbers) == count else None


def _voxel_size(sections: dict[tuple[str, str], dict[str, str]]
                ) -> tuple[list[float], str] | None:
    for (block, section), entries in sections.items():
        if section in ('geometry', 'resolution') and \
                'resolution' in entries:
            values = _numbers(entries['resolution'], 3)
            if values is None:
                values = _numbers(entries['resolution'], 1)
                values = values * 3 if values else None
            unit = _UNITS.get(entries.get('unit', '').lower())
            if values and all(np.isfinite(values)) and min(values) > 0:
                return values, unit or ''
    return None


def _decode(data: bytes) -> str:
    # Some files are UTF-8, and others use the Windows encoding
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('latin-1')


def _read(path: str) -> vtkImageData:
    with open(path, 'rb') as f:
        sections = _parse(_decode(f.read()))
    file1 = sections.get(('volume1', 'file1'))
    if file1 is None:
        return _refuse('it has no {volume1} [file1] section')
    if file1.get('fileformat', 'raw').lower() != 'raw':
        return _refuse(f'Tomviz reads raw volumes; this one is '
                       f'{file1["fileformat"]}')
    size = _numbers(file1.get('size'), 3)
    if size is None or min(size) < 1 or any(s % 1 for s in size):
        return _refuse(f'it gives no valid Size ({file1.get("size")})')
    x, y, z = (int(s) for s in size)
    kind = ' '.join(file1.get('datatype', '').lower().split())
    bits = _numbers(file1.get('bitsperelement'), 1)
    dtype = _DTYPES.get((kind, int(bits[0]) if bits else 0))
    if dtype is None:
        return _refuse(f'Tomviz does not read {file1.get("bitsperelement")}'
                       f' bit {kind or "unknown"} data')
    mirror = _numbers(file1.get('mirror', '0 0 0'), 3)
    if mirror is None or any(m not in (0, 1) for m in mirror):
        return _refuse(f'its Mirror value ({file1.get("mirror")}) is not '
                       'three flags')
    skip = _numbers(file1.get('skipheader', '0'), 1)
    if skip is None or skip[0] < 0 or skip[0] % 1:
        return _refuse(f'its SkipHeader value ({file1.get("skipheader")}) '
                       'is not a number of bytes')
    offset = int(skip[0])

    # The raw file next to the .vgi, whatever folder Name gives
    name = file1.get('name', '').strip('"')
    raw = os.path.join(os.path.dirname(path), re.split(r'[\\/]', name)[-1])
    if not name or not os.path.isfile(raw):
        return _refuse(f'its volume file ({name or "no Name"}) is not '
                       'next to it')
    dtype = np.dtype(dtype)
    count = x * y * z
    if os.path.getsize(raw) != offset + count * dtype.itemsize:
        return _refuse(f'{os.path.basename(raw)} is not a {x} x {y} x {z} '
                       f'volume of {dtype.itemsize}-byte voxels after a '
                       f'{offset} byte header')

    volume = np.fromfile(raw, dtype, count, offset=offset)
    volume = volume.astype(dtype.newbyteorder('='), copy=False)
    # Reversed in place along the axes Mirror flags, one slice at a time,
    # so that the volume is held once
    volume = volume.reshape(z, y, x)
    if mirror[2]:
        for k in range(z // 2):
            low = volume[k].copy()
            volume[k] = volume[z - 1 - k]
            volume[z - 1 - k] = low
    if mirror[0] or mirror[1]:
        flip = (slice(None, None, -1 if mirror[1] else 1),
                slice(None, None, -1 if mirror[0] else 1))
        for k in range(z):
            volume[k] = volume[k][flip].copy()
    # (x, y, z), x fastest: the file's own order
    volume = volume.T

    image_data = vtkImageData()
    image_data.SetOrigin(0, 0, 0)
    image_data.SetExtent(0, x - 1, 0, y - 1, 0, z - 1)
    tomviz.internal_utils.set_array(image_data, volume)
    voxel = _voxel_size(sections)
    if voxel is None:
        image_data.SetSpacing(1, 1, 1)
    else:
        image_data.SetSpacing(*voxel[0])
        if voxel[1]:
            units = vtkStringArray()
            units.SetName('units')
            units.SetNumberOfValues(3)
            for i in range(3):
                units.SetValue(i, voxel[1])
            image_data.GetFieldData().AddArray(units)
    return image_data


class VgiBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('VGStudio MAX volume', ['vgi'])


class VgiReader(Reader, VgiBase):

    def read(self, path: str) -> vtkImageData:
        return _read(path)
