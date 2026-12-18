# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# Waygate Technologies (GE) phoenix CT scans: a .pca file (INI) next to
# one TIFF per projection, <name>0001.tif onwards (as many digits as the
# scanner chose), and often a .pcp table with each image's rotation
# position.
#
# There is no public specification, and neither CIL nor TIGRE reads these
# scans. The keys below are read from a public scan, with Waygate's own
# reconstruction of it (Zenodo 14993754):
#
# * [Geometry] FDD and FOD (mm, source to detector and to object),
#   VoxelSizeX/Y (mm, at the object), cx and cy (pixels, where the
#   central ray hits the detector), CalibValue.
# * [CT] NumberImages and RotationSector (degrees); the .pcp table's
#   RotPos column when there is one.
# * [Image] DimX and DimY (pixels), FreeRay (the open-beam intensity).

import configparser
import glob
import json
import os
import re

import numpy as np

from tomviz.io import FileType, IOBase, Reader

import tomviz.internal_utils

from vtk import vtkImageData, vtkStringArray

# The direction of rotation, as Cone-Beam FDK's "Reverse Rotation
# Direction" option. Found on the plug scan (Zenodo 14993754):
# counter-clockwise reconstructs the pins as sharp dots, clockwise turns
# each into a ring of arcs, and the slices match Waygate's own
# reconstruction turned but not mirrored.
CLOCKWISE = False


def read_pca(path: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # keep the case of the keys
    with open(path, encoding='latin-1') as f:
        parser.read_string(f.read())
    if not parser.has_section('Geometry') or not parser.has_section('CT'):
        raise ValueError(f'{path} is not a Waygate phoenix CT scan (no '
                         '[Geometry] or [CT] section)')
    return parser


def _num(pca: configparser.ConfigParser, section: str, key: str,
         default: float | None = None) -> float:
    try:
        text = pca[section][key]
    except KeyError:
        if default is None:
            raise ValueError(f'The .pca file has no [{section}] {key}')
        return default
    try:
        return float(text)
    except ValueError:
        raise ValueError(f'The .pca file\'s [{section}] {key} is not a '
                         f'number: {text!r}')


def rotation_positions(path: str, n: int) -> np.ndarray | None:
    """RotPos (degrees) of images 1 to n from the .pcp table, or None
    when there is no complete table."""
    pcp = os.path.splitext(path)[0] + '.pcp'
    if not os.path.exists(pcp):
        return None
    with open(pcp, encoding='latin-1') as f:
        lines = [line.split('\t') for line in f.read().splitlines()]
    for i, columns in enumerate(lines):
        if 'ImgNr' in columns and 'RotPos' in columns:
            nr, rot = columns.index('ImgNr'), columns.index('RotPos')
            table = {int(c[nr]): float(c[rot]) for c in lines[i + 1:]
                     if len(c) > max(nr, rot) and c[nr].strip().isdigit()}
            if all(k in table for k in range(1, n + 1)):
                return np.array([table[k] for k in range(1, n + 1)])
    return None


def projection_files(path: str, n: int) -> list[str]:
    base = os.path.splitext(path)[0]
    pattern = re.compile(re.escape(os.path.basename(base)) + r'(\d+)\.tiff?$',
                         re.IGNORECASE)
    files = {}
    for f in glob.glob(glob.escape(base) + '*'):
        match = pattern.match(os.path.basename(f))
        if match:
            files[int(match.group(1))] = f
    if not all(k in files for k in range(1, n + 1)):
        raise ValueError(f'{n} projections expected next to {path}, found '
                         f'{len(files)} numbered images')
    return [files[k] for k in range(1, n + 1)]


def scan_geometry(pca: configparser.ConfigParser) -> dict[str, object]:
    """The cone-beam geometry, in the terms of Cone-Beam FDK's
    parameters: distances and pixel sizes in mm, offsets in pixels."""
    columns = int(_num(pca, 'Image', 'DimX'))
    rows = int(_num(pca, 'Image', 'DimY'))
    magnification = (_num(pca, 'Geometry', 'FDD') /
                     _num(pca, 'Geometry', 'FOD'))
    # The detector pitch of the images (binned or not), from the voxel
    # size of a reconstruction at the object.
    pixel_u = _num(pca, 'Geometry', 'VoxelSizeX') * magnification
    pixel_v = _num(pca, 'Geometry', 'VoxelSizeY',
                   pixel_u / magnification) * magnification
    cx = _num(pca, 'Geometry', 'cx', (columns - 1) / 2)
    cy = _num(pca, 'Geometry', 'cy', (rows - 1) / 2)
    # CalibValue (-0.428 on the plug scan) is undocumented; the
    # reconstruction file repeats it as CorrectionValue. On the plug, FDK
    # slices are sharpest with the centre 0.44 pixel left of cx, so it is
    # applied as an offset in the images' pixels, sign as written (not in
    # the detector's unbinned pixels, which would halve it there). Read as
    # millimetres it visibly doubles every pin.
    calib = _num(pca, 'Geometry', 'CalibValue', 0.0)
    notes = []
    for key in ('DetectorRot', 'Tilt'):
        if abs(_num(pca, 'Geometry', key, 0.0)) > 0.01:
            notes.append(f'{key} = {pca["Geometry"][key]} is not applied')
    if _num(pca, 'DetectorShift', 'Enable', 0.0):
        notes.append('the detector was shifted between images, which is '
                     'not applied')
    return {
        'sod': _num(pca, 'Geometry', 'FOD'),
        'sdd': _num(pca, 'Geometry', 'FDD'),
        'pixel_size_u': pixel_u,
        'pixel_size_v': pixel_v,
        'offset_u': cx - (columns - 1) / 2 + calib,
        'offset_v': cy - (rows - 1) / 2,
        'clockwise': CLOCKWISE,
        'white_level': _num(pca, 'Image', 'FreeRay', 0.0) or None,
        'units': 'mm',
        'notes': '; '.join(notes),
    }


def _read(path: str) -> vtkImageData:
    import tifffile

    pca = read_pca(path)
    n = int(_num(pca, 'CT', 'NumberImages'))
    angles = rotation_positions(path, n)
    if angles is None:
        angles = np.arange(n) * _num(pca, 'CT', 'RotationSector', 360.0) / n
    files = projection_files(path, n)
    geometry = scan_geometry(pca)

    first = tifffile.imread(files[0])
    if first.ndim != 2:
        raise ValueError(f'{files[0]}: expected a single grayscale image')
    rows, columns = first.shape
    # The rotation axis runs along the image columns, so each image row is
    # a line of the sinogram. Tomviz reconstructs one sinogram per x, so x
    # is the image row: (row, column, projection), as the ZEISS reader.
    data = np.empty((rows, columns, n), first.dtype, order='F')
    data[:, :, 0] = first
    for i in range(1, n):
        frame = tifffile.imread(files[i])
        if frame.shape != first.shape:
            raise ValueError(f'{files[i]} is {frame.shape[1]} x '
                             f'{frame.shape[0]} pixels, the first image '
                             f'{columns} x {rows}')
        data[:, :, i] = frame

    # The spacing is the pixel size at the rotation axis, as the ZEISS
    # reader's, so that sizes measured on the projections are the
    # object's; the geometry keeps the detector's.
    scale = geometry['sod'] / geometry['sdd']
    image_data = vtkImageData()
    image_data.SetOrigin(0, 0, 0)
    image_data.SetSpacing(geometry['pixel_size_v'] * scale,
                          geometry['pixel_size_u'] * scale,
                          geometry['pixel_size_u'] * scale)
    image_data.SetExtent(0, rows - 1, 0, columns - 1, 0, n - 1)
    tomviz.internal_utils.set_array(image_data, data)
    tomviz.internal_utils.set_tilt_angles(image_data,
                                          angles.astype(np.float64))
    _add_units(image_data, 'mm')
    _add_geometry(image_data, geometry)
    _print_geometry(path, geometry)
    return image_data


def _add_units(image_data: vtkImageData, unit: str) -> None:
    units = vtkStringArray()
    units.SetName('units')
    units.SetNumberOfValues(3)
    for i in range(3):
        units.SetValue(i, unit)
    image_data.GetFieldData().AddArray(units)


def _add_geometry(image_data: vtkImageData,
                  geometry: dict[str, object]) -> None:
    # Kept with the projections as JSON, for the reconstruction operators.
    array = vtkStringArray()
    array.SetName('cone_beam_geometry')
    array.SetNumberOfValues(1)
    array.SetValue(0, json.dumps(geometry))
    image_data.GetFieldData().AddArray(array)


def _print_geometry(path: str, geometry: dict[str, object]) -> None:
    g = geometry
    print(f'{os.path.basename(path)}, the geometry for Cone-Beam FDK:\n'
          f'  Source to Rotation Axis Distance: {g["sod"]:g}\n'
          f'  Source to Detector Distance: {g["sdd"]:g}\n'
          f'  Detector Pixel Size: {g["pixel_size_u"]:g}\n'
          f'  Detector Offset Across the Axis: {g["offset_u"]:.2f}\n'
          f'  Detector Offset Along the Axis: {g["offset_v"]:.2f}\n'
          f'  Reverse Rotation Direction: '
          f'{"on" if g["clockwise"] else "off"}\n'
          f'  (distances in mm{"; " + g["notes"] if g["notes"] else ""})')


class WaygateBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('Waygate phoenix CT scan', ['pca'])


class WaygateReader(Reader, WaygateBase):

    def read(self, path: str) -> vtkImageData:
        try:
            return _read(path)
        except ValueError as e:
            print(f'Tomviz cannot open this Waygate scan: {e}')
            return vtkImageData()
