# -*- coding: utf-8 -*-

###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################

# Nikon Metrology XT H (X-TEK) CT scans: a .xtekct file (INI, section
# [XTekCT]) next to one TIFF per projection, <Name>_0001.tif onwards.
#
# There is no public specification. The keys are the ones the open readers
# use (CIL's NikonDataReader, Apache-2.0, and TIGRE, BSD-3-Clause), checked
# on public scans (Zenodo 6874123 and 4912635):
#
# * SrcToObject, SrcToDetector (mm); DetectorPixelsX/Y and
#   DetectorPixelSizeX/Y (mm); DetectorOffsetX/Y (mm). The rotation axis
#   is taken to be at the centre of rotation minus DetectorOffsetX, as
#   CIL has it (TIGRE adds them); not checked on a scan, since both
#   public scans have no detector offset.
# * Projections, InitialAngle and AngularStep (degrees). The scanner
#   writes one image more than Projections (the first one again, at 360
#   degrees); only the first Projections are read.
# * The centre of rotation: ObjectOffsetX (mm, at the object) if present,
#   else the mean of CentreOfRotationTop and CentreOfRotationBottom (mm, at
#   the detector). A scan file often has 0 there with
#   AutomaticCentreOfRotation=1; Nikon's software then writes the centre
#   it found to <Name>_recon.xtekct, which is used when it exists.
# * WhiteLevel, the open-beam intensity.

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
# Direction" option. Found on the Korn scan (Zenodo 6874123): reversed,
# with the centre offset as Nikon gives it, reconstructs sharp seeds;
# the other direction, or the offset's sign flipped, smears every edge.
CLOCKWISE = True


def read_xtekct(path: str) -> dict[str, str]:
    """The [XTekCT] section of a .xtekct file."""
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # keep the case of the keys
    with open(path, encoding='latin-1') as f:
        parser.read_string(f.read())
    if not parser.has_section('XTekCT'):
        raise ValueError(f'{path} is not a Nikon CT scan (no [XTekCT])')
    return dict(parser['XTekCT'])


def _num(params: dict[str, str], key: str,
         default: float | None = None) -> float:
    value = params.get(key, '').strip()
    if not value:
        if default is None:
            raise ValueError(f'The .xtekct file has no {key}')
        return default
    return float(value)


def centre_of_rotation(params: dict[str, str],
                       recon: dict[str, str] | None) -> tuple[float, str]:
    """The rotation axis offset at the detector in mm, and the file it
    came from. ObjectOffsetX is at the object, so it is magnified."""
    for source, p in (('reconstruction file', recon), ('scan file', params)):
        if not p:
            continue
        if p.get('ObjectOffsetX', '').strip():
            magnification = _num(p, 'SrcToDetector') / _num(p, 'SrcToObject')
            return _num(p, 'ObjectOffsetX') * magnification, source
        top = _num(p, 'CentreOfRotationTop', 0.0)
        bottom = _num(p, 'CentreOfRotationBottom', 0.0)
        if top or bottom or source == 'scan file':
            return 0.5 * (top + bottom), source
    return 0.0, 'scan file'


def projection_files(path: str, params: dict[str, str]) -> list[str]:
    folder = os.path.dirname(path)
    subfolder = params.get('InputFolderName', '').strip()
    if subfolder:
        folder = os.path.join(folder, subfolder)
    name = (params.get('Name', '').strip() or
            os.path.splitext(os.path.basename(path))[0])
    pattern = re.compile(re.escape(name) + r'_(\d+)\.tiff?$', re.IGNORECASE)
    files = {}
    for f in glob.glob(os.path.join(glob.escape(folder), '*')):
        match = pattern.match(os.path.basename(f))
        if match:
            files[int(match.group(1))] = f
    n = int(_num(params, 'Projections'))
    if not all(i in files for i in range(1, n + 1)):
        raise ValueError(f'{n} projections expected: {name}_0001.tif to '
                         f'{name}_{n:04d}.tif in {folder}, found '
                         f'{len(files)} of them')
    return [files[i] for i in range(1, n + 1)]


def scan_geometry(params: dict[str, str],
                  recon: dict[str, str] | None) -> dict[str, object]:
    """The cone-beam geometry, in the terms of Cone-Beam FDK's
    parameters: distances and pixel sizes in mm, offsets in pixels."""
    pixel_u = _num(params, 'DetectorPixelSizeX')
    pixel_v = _num(params, 'DetectorPixelSizeY', pixel_u)
    centre, source = centre_of_rotation(params, recon)
    notes = [f'centre of rotation from the {source}']
    for key in ('ObjectRoll', 'ObjectTilt'):
        if _num(params, key, 0.0):
            notes.append(f'{key} = {params[key]} is not applied')
    p = recon or params
    tilt = (_num(p, 'CentreOfRotationTop', 0.0) -
            _num(p, 'CentreOfRotationBottom', 0.0)) / pixel_u
    if abs(tilt) >= 0.5 and not p.get('ObjectOffsetX', '').strip():
        notes.append(f'the axis leans {tilt:.1f} pixels between the top '
                     'and the bottom of the detector; not applied')
    return {
        'sod': _num(params, 'SrcToObject'),
        'sdd': _num(params, 'SrcToDetector'),
        'pixel_size_u': pixel_u,
        'pixel_size_v': pixel_v,
        'offset_u': (centre - _num(params, 'DetectorOffsetX', 0.0)) / pixel_u,
        'offset_v': _num(params, 'DetectorOffsetY', 0.0) / pixel_v,
        'clockwise': CLOCKWISE,
        'white_level': _num(params, 'WhiteLevel', 0.0) or None,
        'units': 'mm',
        'notes': '; '.join(notes),
    }


def _read(path: str) -> vtkImageData:
    import tifffile

    params = read_xtekct(path)
    recon_path = os.path.splitext(path)[0] + '_recon.xtekct'
    recon = None
    if not path.lower().endswith('_recon.xtekct') and \
            os.path.exists(recon_path):
        recon = read_xtekct(recon_path)
    files = projection_files(path, params)
    n = len(files)
    angles = (_num(params, 'InitialAngle', 0.0) +
              _num(params, 'AngularStep') * np.arange(n))
    geometry = scan_geometry(params, recon)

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


class NikonBase(IOBase):

    @staticmethod
    def file_type() -> FileType:
        return FileType('Nikon XT CT scan', ['xtekct'])


class NikonReader(Reader, NikonBase):

    def read(self, path: str) -> vtkImageData:
        try:
            return _read(path)
        except ValueError as e:
            print(f'Tomviz cannot open this Nikon scan: {e}')
            return vtkImageData()
