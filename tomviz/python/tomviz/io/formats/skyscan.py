# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# Bruker micro-CT (SkyScan) scans: a .log file (INI) next to one image per
# projection, <prefix>0000.tif (or .bmp) onwards.
#
# There is no public specification. The keys are the ones TIGRE's
# BrukerDataLoader (BSD-3-Clause) uses, checked on a public SkyScan 1172
# scan (Zenodo 12744181):
#
# * [System] Camera Pixel Size (um).
# * [Acquisition] Filename Prefix, Number of Files (one more than there
#   are projections), Number of Rows and Columns, Camera binning ("2x2"),
#   Resized in image (a scale factor on the pixel size, when present),
#   Object to Source and Camera to Source (mm), Optical Axis (line),
#   Rotation Step (deg), and Flat Field Correction (ON: the images are
#   already divided by the open beam).
# * Rotation Direction (CC or CW), which TIGRE does not use.
#
# Like TIGRE, CameraXYRatio is not applied: which axis it scales is not
# documented, and Cone-Beam FDK takes square pixels.
#
# The horizontal centre of rotation is not in the acquisition log (NRecon
# finds it when it reconstructs), so the offset across the axis is 0;
# Cone-Beam Geometry Calibration can find it from the projections.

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
# Direction" option, for scans the log calls CC (counter-clockwise). NOT
# verified: on the grains scan (Zenodo 12744181) the centre of rotation is
# within a pixel of the detector centre, so the two directions give mirror
# images of equal sharpness, and there is no Bruker reconstruction of that
# scan to compare with. If a reconstruction comes out mirrored, turn on
# Reverse Rotation Direction.
CLOCKWISE_FOR_CC = False

# Optical Axis (line) to the offset along the axis: the row the central
# ray hits minus the centre row, which is FDK's definition, if Bruker
# counts the lines from the first row stored. That is not verified on
# data: on the grains scan either sign gives equally sharp slices (the
# offset mainly moves them up or down).
OPTICAL_AXIS_SIGN = 1.0


def read_log(path: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # keep the case of the keys
    try:
        with open(path, encoding='latin-1') as f:
            parser.read_string(f.read())
    except (configparser.Error, UnicodeDecodeError):
        parser = None
    if parser is None or not parser.has_section('Acquisition'):
        raise ValueError(f'{path} is not a Bruker SkyScan scan log (no '
                         '[Acquisition] section)')
    return parser


def _get(log: configparser.ConfigParser, section: str, key: str,
         default: str | None = None) -> str:
    # The case of the keys differs between versions ("Number Of Files").
    if log.has_section(section):
        for k, v in log[section].items():
            if k.lower() == key.lower():
                return v.strip()
    if default is None:
        raise ValueError(f'The scan log has no [{section}] {key}')
    return default


def _num(log: configparser.ConfigParser, section: str, key: str,
         default: float | None = None) -> float:
    return float(_get(log, section, key,
                      None if default is None else str(default)))


def projection_files(path: str, log: configparser.ConfigParser) -> list[str]:
    folder = os.path.dirname(path)
    prefix = _get(log, 'Acquisition', 'Filename Prefix',
                  os.path.splitext(os.path.basename(path))[0])
    pattern = re.compile(re.escape(prefix) + r'(\d{4,})\.(tiff?|bmp)$',
                         re.IGNORECASE)
    files = {}
    for f in glob.glob(os.path.join(glob.escape(folder),
                                    glob.escape(prefix) + '*')):
        match = pattern.match(os.path.basename(f))
        if match:
            files[int(match.group(1))] = f
    n = int(_num(log, 'Acquisition', 'Number of Files')) - 1
    if not all(i in files for i in range(n)):
        raise ValueError(f'{n} projections expected: {prefix}0000 to '
                         f'{prefix}{n - 1:04d} next to {path}, found '
                         f'{len(files)} of them')
    return [files[i] for i in range(n)]


def scan_geometry(log: configparser.ConfigParser) -> dict[str, object]:
    """The cone-beam geometry, in the terms of Cone-Beam FDK's
    parameters: distances and pixel sizes in mm, offsets in pixels."""
    binning = _get(log, 'Acquisition', 'Camera binning', '1x1').lower()
    bin_u, _, bin_v = binning.partition('x')
    pixel = (_num(log, 'System', 'Camera Pixel Size (um)') / 1000.0 *
             _num(log, 'Acquisition', 'Resized in image', 1.0))
    rows = int(_num(log, 'Acquisition', 'Number of Rows'))
    axis_row = _num(log, 'Acquisition', 'Optical Axis (line)',
                    (rows - 1) / 2)
    direction = _get(log, 'Acquisition', 'Rotation Direction', 'CC').upper()
    flat_corrected = _get(log, 'Acquisition', 'Flat Field Correction',
                          'OFF').upper() == 'ON'
    notes = ['the centre of rotation is not in the log: find it with '
             'Cone-Beam Geometry Calibration',
             'the rotation direction is not verified']
    rotation = _num(log, 'Acquisition', 'Image Rotation', 0.0)
    if abs(rotation) > 0.01:
        notes.append(f'Image Rotation = {rotation:g} degrees is not applied')
    if flat_corrected:
        notes.append('the images are already flat-field corrected')
    return {
        'sod': _num(log, 'Acquisition', 'Object to Source (mm)'),
        'sdd': _num(log, 'Acquisition', 'Camera to Source (mm)'),
        'pixel_size_u': pixel * float(bin_u or 1),
        'pixel_size_v': pixel * float(bin_v or bin_u or 1),
        'offset_u': 0.0,
        'offset_v': OPTICAL_AXIS_SIGN * (axis_row - (rows - 1) / 2),
        'clockwise': (CLOCKWISE_FOR_CC if direction == 'CC'
                      else not CLOCKWISE_FOR_CC),
        'flat_field_corrected': flat_corrected,
        'units': 'mm',
        'notes': '; '.join(notes),
    }


def _read_frame(path: str) -> np.ndarray:
    if path.lower().endswith('.bmp'):
        from PIL import Image
        with Image.open(path) as image:
            # SkyScan's 8-bit BMPs have a palette, which is not always
            # the identity.
            if image.mode in ('P', 'RGB', 'RGBA'):
                image = image.convert('L')
            return np.asarray(image)
    import tifffile
    return tifffile.imread(path)


def _read(path: str) -> vtkImageData:
    log = read_log(path)
    files = projection_files(path, log)
    n = len(files)
    angles = _num(log, 'Acquisition', 'Rotation Step (deg)') * np.arange(n)
    geometry = scan_geometry(log)
    shifts = os.path.join(os.path.dirname(path),
                          _get(log, 'Acquisition', 'Filename Prefix', '') +
                          '.csv')
    if os.path.exists(shifts):
        geometry['notes'] += (f'; the shifts in {os.path.basename(shifts)} '
                              'are not applied')

    first = _read_frame(files[0])
    if first.ndim != 2:
        raise ValueError(f'{files[0]}: expected a single grayscale image')
    rows, columns = first.shape
    # The rotation axis runs along the image columns, so each image row is
    # a line of the sinogram. Tomviz reconstructs one sinogram per x, so x
    # is the image row: (row, column, projection), as the ZEISS reader.
    data = np.empty((rows, columns, n), first.dtype, order='F')
    data[:, :, 0] = first
    for i in range(1, n):
        frame = _read_frame(files[i])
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
    tomviz.internal_utils.set_tilt_angles(image_data, angles)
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


class SkyScanBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('Bruker SkyScan scan log', ['log'])


class SkyScanReader(Reader, SkyScanBase):

    def read(self, path: str) -> vtkImageData:
        try:
            return _read(path)
        except ValueError as e:
            print(f'Tomviz cannot open this SkyScan scan: {e}')
            return vtkImageData()
