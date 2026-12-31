###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Tests for DICOM, MRC, ZEISS, DigitalMicrograph, Amira, Velox and HyperSpy I/O
format implementations."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest import mock
import zlib

import numpy as np
import numpy.typing as npt
import pytest

from vtk import vtkImageData
import vtk.numpy_interface.dataset_adapter as dsa
import vtk.util.numpy_support as np_s
from vtkmodules.util.vtkConstants import VTK_DOUBLE


# -- VTK helpers that replicate what tomviz.internal_utils does, without
#    requiring the in-application guard.

def _vtk_set_array(
    dataobject: vtkImageData,
    newarray: npt.NDArray[np.generic],
    name: str = 'Scalars',
) -> None:
    arr = np.asfortranarray(newarray)
    flat = arr.reshape(-1, order='F')
    if flat.dtype not in (np.int8, np.int16, np.uint16, np.float32,
                          np.float64, np.uint8):
        flat = flat.astype(np.float32)
    vtkshape = newarray.shape
    extent = [0, vtkshape[0] - 1, 0, vtkshape[1] - 1, 0, vtkshape[2] - 1]
    dataobject.SetExtent(extent)
    do = dsa.WrapDataObject(dataobject)
    do.PointData.append(flat, name)
    do.PointData.SetActiveScalars(name)


def _vtk_get_array(
    dataobject: vtkImageData,
    name: str | None = None,
    order: str = 'F',
) -> npt.NDArray[np.generic]:
    do = dsa.WrapDataObject(dataobject)
    if name is not None:
        rawarray = do.PointData.GetAbstractArray(name)
    else:
        rawarray = do.PointData.GetScalars()
    scalars = dsa.vtkDataArrayToVTKArray(rawarray, do)
    return np.reshape(scalars, dataobject.GetDimensions(), order=order)


def _vtk_set_tilt_angles(
    dataobject: vtkImageData,
    newarray: npt.NDArray[np.float64],
) -> None:
    vtkarray = np_s.numpy_to_vtk(newarray, deep=1, array_type=VTK_DOUBLE)
    vtkarray.SetName('tilt_angles')
    do = dsa.WrapDataObject(dataobject)
    do.FieldData.RemoveArray('tilt_angles')
    do.FieldData.AddArray(vtkarray)


def _vtk_get_tilt_angles(
    dataobject: vtkImageData,
) -> npt.NDArray[np.float64] | None:
    do = dsa.WrapDataObject(dataobject)
    rawarray = do.FieldData.GetArray('tilt_angles')
    if isinstance(rawarray, dsa.VTKNoneArray):
        return None
    return dsa.vtkDataArrayToVTKArray(rawarray, do)


def _make_image_data(
    arr: npt.NDArray[np.generic],
    spacing: tuple[float, float, float] = (1.0, 1.0, 1.0),
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> vtkImageData:
    img = vtkImageData()
    img.SetSpacing(*spacing)
    img.SetOrigin(*origin)
    _vtk_set_array(img, arr)
    return img


# Patch tomviz.internal_utils so that the MRC/DICOM writers can call
# get_array, set_array, etc. without needing the full application.
_iu_patch = mock.patch.dict(
    'tomviz.internal_utils.__dict__',
    {
        'get_array': _vtk_get_array,
        'set_array': _vtk_set_array,
        'get_tilt_angles': _vtk_get_tilt_angles,
        'set_tilt_angles': _vtk_set_tilt_angles,
    },
)


@pytest.fixture(autouse=True)
def _patch_internal_utils() -> Generator[None, None, None]:
    with _iu_patch:
        yield


# ---------------------------------------------------------------------------
# MRC writer
# ---------------------------------------------------------------------------

from tomviz.io.formats.mrc import MrcWriter, HEADER_DTYPE


def test_mrc_writer_float32_round_trip(tmp_path: Path) -> None:
    arr = np.random.default_rng(42).random((4, 5, 6)).astype(np.float32)
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]
        data = np.frombuffer(f.read(), dtype=np.float32)

    assert header['nx'] == 4
    assert header['ny'] == 5
    assert header['nz'] == 6
    assert header['mode'] == 2  # float32
    assert header['map'] == b'MAP '
    data = data.reshape((6, 5, 4))
    np.testing.assert_allclose(data, np.ascontiguousarray(np.transpose(arr)),
                               atol=1e-7)


def test_mrc_writer_preserves_spacing(tmp_path: Path) -> None:
    arr = np.zeros((3, 4, 5), dtype=np.float32)
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr, spacing=(2.0, 3.0, 4.0)))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]

    assert float(header['cella']['x']) == pytest.approx(3 * 2.0)
    assert float(header['cella']['y']) == pytest.approx(4 * 3.0)
    assert float(header['cella']['z']) == pytest.approx(5 * 4.0)


def test_mrc_writer_int16_uses_mode_1(tmp_path: Path) -> None:
    arr = np.arange(24, dtype=np.int16).reshape((2, 3, 4))
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]

    assert header['mode'] == 1  # int16


def test_mrc_writer_uint16_uses_mode_6(tmp_path: Path) -> None:
    arr = np.arange(24, dtype=np.uint16).reshape((2, 3, 4))
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]

    assert header['mode'] == 6  # uint16


def test_mrc_writer_converts_unsupported_dtype_to_float32(tmp_path: Path) -> None:
    arr = np.arange(24, dtype=np.float64).reshape((2, 3, 4))
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]
        data = np.frombuffer(f.read(), dtype=np.float32)

    assert header['mode'] == 2  # float32
    data = data.reshape((4, 3, 2))
    np.testing.assert_allclose(data,
                               np.ascontiguousarray(
                                   np.transpose(arr.astype(np.float32))),
                               atol=1e-7)


def test_mrc_writer_statistics(tmp_path: Path) -> None:
    arr = np.array([[[1.0, 2.0, 3.0, 4.0, 5.0]]], dtype=np.float32)
    path = tmp_path / 'test.mrc'
    MrcWriter().write(str(path), _make_image_data(arr))

    with open(path, 'rb') as f:
        header = np.frombuffer(f.read(1024), dtype=HEADER_DTYPE)[0]

    assert float(header['dmin']) == pytest.approx(1.0)
    assert float(header['dmax']) == pytest.approx(5.0)
    assert float(header['dmean']) == pytest.approx(3.0)
    assert float(header['rms']) == pytest.approx(float(arr.std()), rel=1e-5)


# ---------------------------------------------------------------------------
# DICOM reader/writer
# ---------------------------------------------------------------------------

try:
    import itk
    _HAS_ITK = True
except ImportError:
    _HAS_ITK = False


@pytest.mark.skipif(not _HAS_ITK, reason='ITK not available')
class TestDicom:

    def test_dicom_writer_reader_uint16_round_trip(self, tmp_path: Path) -> None:
        from tomviz.io.formats.dicom import DicomReader, DicomWriter

        arr = np.random.default_rng(7).integers(0, 65535, (4, 5, 6),
                                                 dtype=np.uint16)
        img = _make_image_data(arr, spacing=(1.5, 2.0, 2.5))
        path = str(tmp_path / 'test.dcm')
        DicomWriter().write(path, img)

        result = DicomReader().read(path)
        result_arr = _vtk_get_array(result)

        assert result_arr.shape == arr.shape
        np.testing.assert_array_equal(result_arr, arr)

        result_spacing = result.GetSpacing()
        assert result_spacing[0] == pytest.approx(1.5)
        assert result_spacing[1] == pytest.approx(2.0)
        assert result_spacing[2] == pytest.approx(2.5)

    def test_dicom_writer_reader_uint8_round_trip(self, tmp_path: Path) -> None:
        from tomviz.io.formats.dicom import DicomReader, DicomWriter

        arr = np.random.default_rng(8).integers(0, 255, (3, 4, 5),
                                                 dtype=np.uint8)
        img = _make_image_data(arr)
        path = str(tmp_path / 'test.dcm')
        DicomWriter().write(path, img)

        result = DicomReader().read(path)
        result_arr = _vtk_get_array(result)
        assert result_arr.shape == arr.shape
        np.testing.assert_array_equal(result_arr, arr)

    def test_dicom_writer_converts_float_to_uint16(self, tmp_path: Path) -> None:
        from tomviz.io.formats.dicom import DicomReader, DicomWriter

        arr = np.array([[[0.0, 0.5, 1.0]]], dtype=np.float32)
        img = _make_image_data(arr)
        path = str(tmp_path / 'test.dcm')
        DicomWriter().write(path, img)

        result = DicomReader().read(path)
        result_arr = _vtk_get_array(result)
        assert result_arr.dtype == np.uint16
        # 0.0 -> 0, 0.5 -> ~32767, 1.0 -> 65535
        assert result_arr.flat[0] == 0
        assert result_arr.flat[2] == 65535
        assert abs(int(result_arr.flat[1]) - 32767) < 2

    def test_dicom_preserves_tilt_angles(self, tmp_path: Path) -> None:
        from tomviz.io.formats.dicom import DicomReader, DicomWriter

        arr = np.zeros((3, 3, 3), dtype=np.uint16)
        img = _make_image_data(arr)
        angles = np.array([-60.0, 0.0, 60.0])
        _vtk_set_tilt_angles(img, angles)

        path = str(tmp_path / 'test.dcm')
        DicomWriter().write(path, img)

        result = DicomReader().read(path)
        result_angles = _vtk_get_tilt_angles(result)
        assert result_angles is not None
        np.testing.assert_allclose(result_angles, angles)

    def test_dicom_reader_handles_no_tilt_angles(self, tmp_path: Path) -> None:
        from tomviz.io.formats.dicom import DicomReader, DicomWriter

        arr = np.zeros((3, 3, 3), dtype=np.uint16)
        img = _make_image_data(arr)

        path = str(tmp_path / 'test.dcm')
        DicomWriter().write(path, img)

        result = DicomReader().read(path)
        result_angles = _vtk_get_tilt_angles(result)
        assert result_angles is None


# ---------------------------------------------------------------------------
# ZEISS Xradia reader
# ---------------------------------------------------------------------------

try:
    import olefile
    _HAS_OLEFILE = True
except ImportError:
    _HAS_OLEFILE = False


class _FakeStream:

    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class _FakeOleFile:
    """Stands in for olefile.OleFileIO, which cannot write OLE files."""

    streams: dict[str, bytes] = {}

    def __init__(self, path: str) -> None:
        pass

    def __enter__(self) -> _FakeOleFile:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def exists(self, name: str) -> bool:
        return name in self.streams

    def openstream(self, name: str) -> _FakeStream:
        return _FakeStream(self.streams[name])


def _zeiss_streams(
    frames: npt.NDArray[np.generic],
    data_type: int,
    mode: int,
    angles: npt.NDArray[np.float32] | None = None,
    pixel_size: float | None = 2.5,
) -> dict[str, bytes]:
    n, height, width = frames.shape
    streams = {
        'ImageInfo/NoOfImages': np.uint32(n).tobytes(),
        'ImageInfo/ImageWidth': np.uint32(width).tobytes(),
        'ImageInfo/ImageHeight': np.uint32(height).tobytes(),
        'ImageInfo/DataType': np.uint32(data_type).tobytes(),
        'ImageInfo/AcquisitionMode': np.uint32(mode).tobytes(),
    }
    if pixel_size is not None:
        streams['ImageInfo/PixelSize'] = np.float32(pixel_size).tobytes()
    if angles is not None:
        streams['ImageInfo/Angles'] = angles.astype('<f4').tobytes()
    for i, frame in enumerate(frames):
        streams[f'ImageData{i // 100 + 1}/Image{i + 1}'] = frame.tobytes()
    return streams


def _read_zeiss(streams: dict[str, bytes], name: str) -> vtkImageData:
    from tomviz.io.formats.zeiss import ZeissReader

    with mock.patch.object(_FakeOleFile, 'streams', streams), \
            mock.patch('olefile.OleFileIO', _FakeOleFile):
        return ZeissReader().read(name)


def _units(image_data: vtkImageData) -> list[str]:
    units = image_data.GetFieldData().GetAbstractArray('units')
    return [units.GetValue(i) for i in range(units.GetNumberOfValues())]


@pytest.mark.skipif(not _HAS_OLEFILE, reason='olefile not available')
class TestZeiss:

    def test_zeiss_txrm_reads_tilt_series(self) -> None:
        # 101 projections, so the last one is in the second storage
        # (ImageData2/Image101).
        frames = np.arange(101 * 3 * 4, dtype=np.uint16).reshape((101, 3, 4))
        angles = np.linspace(-90.0, 90.0, 101, dtype=np.float32)
        result = _read_zeiss(_zeiss_streams(frames, 5, 0, angles), 'a.txrm')

        # x is the image row, y the image column, z the projection.
        result_arr = _vtk_get_array(result)
        assert result_arr.dtype == np.uint16
        np.testing.assert_array_equal(result_arr,
                                      np.transpose(frames, (1, 2, 0)))

        result_angles = _vtk_get_tilt_angles(result)
        assert result_angles is not None
        np.testing.assert_allclose(result_angles, angles)

        assert result.GetSpacing() == pytest.approx((2.5, 2.5, 2.5))
        assert _units(result) == ['um', 'um', 'um']

    def test_zeiss_txrm_keeps_alignment_shifts(self) -> None:
        frames = np.arange(3 * 2 * 4, dtype=np.uint16).reshape((3, 2, 4))
        angles = np.array([-1.0, 0.0, 1.0], dtype=np.float32)
        streams = _zeiss_streams(frames, 5, 0, angles)
        streams['Alignment/X-Shifts'] = np.array(
            [0.5, 1.5, -2.0], dtype='<f4').tobytes()
        streams['Alignment/Y-Shifts'] = np.array(
            [3.0, 0.0, 0.25], dtype='<f4').tobytes()
        result = _read_zeiss(streams, 'a.txrm')

        # (x, y) in the tilt series' axes: x runs down the image rows, so
        # it takes the y-shift.
        shifts = np_s.vtk_to_numpy(
            result.GetFieldData().GetArray('alignment_shifts'))
        np.testing.assert_allclose(
            shifts, [[3.0, 0.5], [0.0, 1.5], [0.25, -2.0]])
        # They are pixels of the 2 x 4 images (x runs down the 2 rows).
        size = result.GetFieldData().GetArray('alignment_shifts_image_size')
        assert [size.GetValue(0), size.GetValue(1)] == [2, 4]
        # Kept, not applied.
        np.testing.assert_array_equal(_vtk_get_array(result),
                                      np.transpose(frames, (1, 2, 0)))

    def test_zeiss_txm_reads_volume(self) -> None:
        frames = np.random.default_rng(9).random((5, 3, 4)).astype(np.float32)
        angles = np.zeros(5, dtype=np.float32)
        result = _read_zeiss(_zeiss_streams(frames, 10, 10, angles), 'a.txm')

        # x is the image column, y the image row reversed (as VTK reads
        # ZEISS's TIFF export), z the slice.
        result_arr = _vtk_get_array(result)
        assert result_arr.dtype == np.float32
        np.testing.assert_array_equal(
            result_arr, np.transpose(frames[:, ::-1, :], (2, 1, 0)))

        assert _vtk_get_tilt_angles(result) is None
        assert _units(result) == ['um', 'um', 'um']

    def test_zeiss_single_image_is_not_a_tilt_series(self) -> None:
        frames = np.arange(12, dtype=np.uint16).reshape((1, 3, 4))
        angles = np.zeros(1, dtype=np.float32)
        result = _read_zeiss(_zeiss_streams(frames, 5, 0, angles), 'a.xrm')

        assert result.GetDimensions() == (4, 3, 1)
        assert _vtk_get_tilt_angles(result) is None

    def test_zeiss_projections_without_all_angles_read_as_volume(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        frames = np.arange(3 * 3 * 4, dtype=np.uint16).reshape((3, 3, 4))
        angles = np.array([0.0, 1.0], dtype=np.float32)
        result = _read_zeiss(_zeiss_streams(frames, 5, 0, angles), 'a.txrm')

        assert result.GetDimensions() == (4, 3, 3)
        assert _vtk_get_tilt_angles(result) is None
        assert '3 projections but 2 angles' in capsys.readouterr().out

    @pytest.mark.parametrize('pixel_size', [None, 0.0, float('nan')])
    def test_zeiss_without_pixel_size_has_no_units(
        self, pixel_size: float | None,
    ) -> None:
        frames = np.zeros((1, 3, 4), dtype=np.uint16)
        streams = _zeiss_streams(frames, 5, 2, pixel_size=pixel_size)
        result = _read_zeiss(streams, 'a.xrm')

        assert result.GetSpacing() == (1.0, 1.0, 1.0)
        assert result.GetFieldData().GetAbstractArray('units') is None

    def test_zeiss_unsupported_data_type_reads_nothing(self) -> None:
        frames = np.zeros((2, 3, 4), dtype=np.uint8)
        angles = np.zeros(2, dtype=np.float32)
        result = _read_zeiss(_zeiss_streams(frames, 3, 0, angles), 'a.txrm')

        assert result.GetNumberOfPoints() == 0

# ---------------------------------------------------------------------------
# Gatan DigitalMicrograph reader
# ---------------------------------------------------------------------------

class _FakeFileDM:
    """Stands in for tomviz.io.dm.FileDM, returning a dataset as its
    getDataset() does: the data in C order with one calibration per
    axis."""

    dataset: dict[str, object] | Exception = {}
    numObjects = 2
    thumbnail = True

    def __init__(self, path: str, on_memory: bool = True) -> None:
        pass

    def __enter__(self) -> _FakeFileDM:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def getDataset(self, index: int) -> dict[str, object]:
        if isinstance(self.dataset, Exception):
            raise self.dataset
        return self.dataset


def _read_dm(dataset: dict[str, object] | Exception,
             num_objects: int = 2) -> vtkImageData:
    from tomviz.io.formats.digitalmicrograph import DigitalMicrographReader

    with mock.patch.object(_FakeFileDM, 'dataset', dataset), \
            mock.patch.object(_FakeFileDM, 'numObjects', num_objects), \
            mock.patch('tomviz.io.dm.FileDM', _FakeFileDM):
        return DigitalMicrographReader().read('a.dm4')


def test_dm_image_reads_with_calibration() -> None:
    image = np.arange(12, dtype=np.uint16).reshape((3, 4))
    result = _read_dm({
        'data': image,
        'pixelSize': [0.5, 0.25],
        'pixelOrigin': [0.0, 0.0],
        'pixelUnit': ['nm', 'nm'],
    })

    # x is the image column, y the image row (as VTK reads a TIFF).
    result_arr = _vtk_get_array(result)
    assert result_arr.dtype == np.uint16
    np.testing.assert_array_equal(result_arr[:, :, 0], image.T)

    assert result.GetSpacing() == pytest.approx((0.25, 0.5, 0.25))
    assert _units(result) == ['nm', 'nm', 'nm']
    assert _vtk_get_tilt_angles(result) is None


def test_dm_stack_in_degrees_reads_as_tilt_series() -> None:
    # As Gatan's tomography acquisition writes it: -90 to +90 degrees.
    stack = np.arange(91 * 3 * 4, dtype=np.float32).reshape((91, 3, 4))
    result = _read_dm({
        'data': stack,
        'pixelSize': [2.0, 0.018, 0.018],
        'pixelOrigin': [45.0, 0.0, 0.0],
        'pixelUnit': ['deg', '\u00b5m', '\u00b5m'],
    })

    np.testing.assert_array_equal(_vtk_get_array(result),
                                  np.transpose(stack, (2, 1, 0)))

    result_angles = _vtk_get_tilt_angles(result)
    assert result_angles is not None
    np.testing.assert_allclose(result_angles, np.arange(-90.0, 91.0, 2.0))

    assert result.GetSpacing() == pytest.approx((0.018, 0.018, 0.018))
    assert _units(result) == ['um', 'um', 'um']


def test_dm_stack_calibrated_in_its_images_only() -> None:
    # Stacks can carry a calibration for the images and none for the
    # stack axis.
    stack = np.zeros((3, 2, 4), dtype=np.uint8)
    result = _read_dm({
        'data': stack,
        'pixelSize': [0.06, 0.06],
        'pixelOrigin': [0.0, 0.0],
        'pixelUnit': ['\u00b5m', '\u00b5m'],
    })

    assert result.GetDimensions() == (4, 2, 3)
    assert result.GetSpacing() == pytest.approx((0.06, 0.06, 0.06))
    assert _vtk_get_tilt_angles(result) is None


def test_dm_uncalibrated_image_has_no_units() -> None:
    result = _read_dm({
        'data': np.zeros((3, 4), dtype=np.int16),
        'pixelSize': [1.0, 1.0],
        'pixelOrigin': [0.0, 0.0],
        'pixelUnit': ['', ''],
    })

    assert result.GetSpacing() == (1.0, 1.0, 1.0)
    assert result.GetFieldData().GetAbstractArray('units') is None


def test_dm_complex_data_reads_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _read_dm({
        'data': np.zeros((3, 4), dtype=np.complex64),
        'pixelSize': [1.0, 1.0],
        'pixelOrigin': [0.0, 0.0],
        'pixelUnit': ['', ''],
    })

    assert result.GetNumberOfPoints() == 0
    assert 'complex64' in capsys.readouterr().out


def test_dm_rgb_data_reads_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # As tomviz.io.dm raises it for DM data type 23.
    error = OSError('Unsupported binary data type during conversion to '
                    'numpy dtype. DM dataType == 23')
    result = _read_dm(error)

    assert result.GetNumberOfPoints() == 0
    assert 'RGB or binary' in capsys.readouterr().out


def test_dm_file_with_several_images_reads_the_first(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A thumbnail and three images.
    result = _read_dm({
        'data': np.zeros((3, 4), dtype=np.uint8),
        'pixelSize': [1.0, 1.0],
        'pixelOrigin': [0.0, 0.0],
        'pixelUnit': ['', ''],
    }, num_objects=4)

    assert result.GetDimensions() == (4, 3, 1)
    assert 'has 3 images; opening the first' in capsys.readouterr().out

# ---------------------------------------------------------------------------
# Amira / Avizo reader
# ---------------------------------------------------------------------------

def _rle_encode(data: bytes) -> bytes:
    """HxByteRLE: a count byte n, then n literal bytes if n > 127 (minus
    128), else one byte repeated n times."""
    out = bytearray()
    literal = bytearray()

    def flush() -> None:
        if literal:
            out.extend(bytes([128 + len(literal)]) + literal)
            literal.clear()

    i = 0
    while i < len(data):
        n = 1
        while i + n < len(data) and data[i + n] == data[i] and n < 127:
            n += 1
        if n > 2:
            flush()
            out.extend(bytes([n, data[i]]))
        else:
            literal.extend(data[i:i + n])
            if len(literal) >= 120:
                flush()
        i += n
    flush()
    return bytes(out)


def _write_amira(
    path: Path,
    data: npt.NDArray[np.generic],
    kind: str,
    mode: str = 'BINARY-LITTLE-ENDIAN',
    encoding: str | None = None,
    bounding_box: str = '0 3 0 4 0 5',
    coord_type: str = 'uniform',
    first_line: str = '# AmiraMesh',
) -> Path:
    """An AmiraMesh file of the (x, y, z) array, written x fastest."""
    nx, ny, nz = data.shape
    values = np.transpose(data, (2, 1, 0)).ravel()
    if mode == 'ASCII':
        body = ' '.join(str(v) for v in values).encode() + b'\n'
        section = '@1'
    else:
        order = '<' if mode == 'BINARY-LITTLE-ENDIAN' else '>'
        body = values.astype(values.dtype.newbyteorder(order)).tobytes()
        section = '@1'
        if encoding == 'HxZip':
            body = zlib.compress(body)
        elif encoding == 'HxByteRLE':
            body = _rle_encode(body)
        if encoding:
            section = f'@1({encoding},{len(body)})'
    header = (f'{first_line} {mode} 2.1\n\n'
              f'define Lattice {nx} {ny} {nz}\n\n'
              'Parameters {\n'
              f'    BoundingBox {bounding_box},\n'
              f'    CoordType "{coord_type}"\n'
              '}\n\n'
              f'Lattice {{ {kind} Data }} {section}\n\n'
              '# Data section follows\n@1\n')
    path.write_bytes(header.encode() + body)
    return path


@pytest.mark.parametrize('mode,encoding', [
    ('BINARY-LITTLE-ENDIAN', None),
    ('BINARY', None),
    ('BINARY-LITTLE-ENDIAN', 'HxZip'),
    ('BINARY-LITTLE-ENDIAN', 'HxByteRLE'),
    ('ASCII', None),
])
def test_amira_reads_uniform_lattice(tmp_path: Path, mode: str,
                                     encoding: str | None) -> None:
    from tomviz.io.formats.amira import AmiraReader

    # A few long runs and some noise, so RLE has repeats and literals.
    arr = np.zeros((4, 5, 6), dtype=np.uint16)
    arr[1:3, 2:4, :] = np.arange(12, dtype=np.uint16).reshape((2, 2, 3)) \
        .repeat(2, axis=2) * 300
    path = _write_amira(tmp_path / 'a.am', arr, 'ushort', mode, encoding)
    result = AmiraReader().read(str(path))

    result_arr = _vtk_get_array(result)
    assert result_arr.dtype == np.uint16
    np.testing.assert_array_equal(result_arr, arr)
    # The bounding box spans the voxel centres.
    assert result.GetOrigin() == pytest.approx((0.0, 0.0, 0.0))
    assert result.GetSpacing() == pytest.approx((1.0, 1.0, 1.0))


def test_amira_float_volume_with_offset_box(tmp_path: Path) -> None:
    from tomviz.io.formats.amira import AmiraReader

    arr = np.random.default_rng(3).random((3, 4, 2)).astype(np.float32)
    path = _write_amira(tmp_path / 'a.am', arr, 'float',
                        bounding_box='-1 0 0 1.5 10 12',
                        first_line='# Avizo')
    result = AmiraReader().read(str(path))

    np.testing.assert_array_equal(_vtk_get_array(result), arr)
    assert result.GetOrigin() == pytest.approx((-1.0, 0.0, 10.0))
    assert result.GetSpacing() == pytest.approx((0.5, 0.5, 2.0))


def test_amira_single_slice_takes_box_size_as_spacing(
        tmp_path: Path) -> None:
    from tomviz.io.formats.amira import AmiraReader

    arr = np.ones((2, 2, 1), dtype=np.uint8)
    path = _write_amira(tmp_path / 'a.am', arr, 'byte',
                        bounding_box='0 0.5 0 0.5 0 2')
    result = AmiraReader().read(str(path))
    assert result.GetSpacing() == pytest.approx((0.5, 0.5, 2.0))


@pytest.mark.parametrize('kind,coord_type,message', [
    ('float[3]', 'uniform', 'not a scalar field'),
    ('float', 'rectilinear', 'not uniform'),
])
def test_amira_refuses_what_tomviz_cannot_show(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str,
        coord_type: str, message: str) -> None:
    from tomviz.io.formats.amira import AmiraReader

    arr = np.zeros((2, 2, 2), dtype=np.float32)
    path = _write_amira(tmp_path / 'a.am', arr, kind, coord_type=coord_type)
    assert AmiraReader().read(str(path)).GetNumberOfPoints() == 0
    assert message in capsys.readouterr().out


@pytest.mark.parametrize('encoding', [None, 'HxZip', 'HxByteRLE'])
def test_amira_refuses_truncated_data(
        tmp_path: Path, capsys: pytest.CaptureFixture[str],
        encoding: str | None) -> None:
    from tomviz.io.formats.amira import AmiraReader

    arr = np.arange(64, dtype=np.uint8).reshape((4, 4, 4))
    path = _write_amira(tmp_path / 'a.am', arr, 'byte', encoding=encoding)
    path.write_bytes(path.read_bytes()[:-10])
    assert AmiraReader().read(str(path)).GetNumberOfPoints() == 0
    assert 'damaged or shorter' in capsys.readouterr().out


def test_amira_header_as_nat_writes_it(tmp_path: Path) -> None:
    # natverse's writer puts "=" before @1 and no "# Data section follows";
    # extra spaces are allowed, and a 2D lattice is one slice.
    from tomviz.io.formats.amira import AmiraReader

    path = tmp_path / 'a.am'
    path.write_bytes(
        b'# AmiraMesh BINARY-LITTLE-ENDIAN 2.1\n'
        b'define Lattice  3   2\n'
        b'Parameters {\n'
        b'    Sub {\n        BoundingBox 9 9 9 9 9 9\n    }\n'
        b'    BoundingBox 0 2 0 1 0 0,\n'
        b'    CoordType "uniform"\n}\n'
        b'Lattice { float ScalarField } = @1\n'
        b'@1\n' + np.arange(6, dtype='<f4').tobytes())
    result = AmiraReader().read(str(path))

    assert result.GetDimensions() == (3, 2, 1)
    np.testing.assert_array_equal(_vtk_get_array(result)[:, :, 0],
                                  [[0, 3], [1, 4], [2, 5]])
    # The top-level BoundingBox, not the nested one.
    assert result.GetOrigin() == pytest.approx((0.0, 0.0, 0.0))
    assert result.GetSpacing() == pytest.approx((1.0, 1.0, 1.0))


def test_amira_byte_rle_by_hand(tmp_path: Path) -> None:
    # Bytes 5 5 5 200 201 202 0 0 as HxByteRLE: 3 x 5, then 3 literal
    # bytes (0x80 + 3), then 2 x 0. Byte data is unsigned.
    from tomviz.io.formats.amira import AmiraReader

    rle = bytes([3, 5, 0x83, 200, 201, 202, 2, 0])
    path = tmp_path / 'a.am'
    path.write_bytes(
        b'# AmiraMesh 3D BINARY 2.0\n'
        b'define Lattice 2 2 2\n'
        b'Parameters {\n    CoordType "uniform"\n}\n'
        b'Lattice { byte Labels } @1(HxByteRLE,8)\n'
        b'# Data section follows\n'
        b'@1\n' + rle)
    result_arr = _vtk_get_array(AmiraReader().read(str(path)))

    assert result_arr.dtype == np.uint8
    np.testing.assert_array_equal(
        np.transpose(result_arr, (2, 1, 0)).ravel(),
        [5, 5, 5, 200, 201, 202, 0, 0])


def test_amira_long_volume(tmp_path: Path) -> None:
    from tomviz.io.formats.amira import AmiraReader

    # Big endian 64-bit integers. (This file's VTK helper stores them as
    # float32, so the values stay below 2**24.)
    arr = (np.arange(24, dtype=np.int64) * 1000 - 5000).reshape((2, 3, 4))
    path = _write_amira(tmp_path / 'a.am', arr, 'long', 'BINARY')
    result_arr = _vtk_get_array(AmiraReader().read(str(path)))
    np.testing.assert_array_equal(result_arr, arr)


# ---------------------------------------------------------------------------
# Thermo Fisher Velox reader
# ---------------------------------------------------------------------------

def _write_velox(
    path: Path,
    images: list[npt.NDArray[np.generic]],
    frames: list[dict[str, object]],
    fmt: str = 'Velox',
) -> Path:
    """A Velox file: /Version, then /Data/Image/<id>/Data (y, x, frames)
    and /Data/Image/<id>/Metadata (uint8, one JSON column per frame)."""
    import json

    import h5py

    with h5py.File(path, 'w') as f:
        f['Version'] = np.array(
            [json.dumps({'format': fmt, 'version': '3'}).encode()])
        f.create_group('Data/Image')
        for n, data in enumerate(images):
            group = f.create_group(f'Data/Image/{n:032x}')
            # Velox stores one frame per chunk.
            group.create_dataset('Data', data=data,
                                 chunks=data.shape[:2] + (1,)
                                 if data.ndim == 3 else None)
            columns = [json.dumps(frame).encode() for frame in frames]
            length = max(len(c) for c in columns) + 8
            metadata = np.zeros((length, len(columns)), dtype=np.uint8)
            for i, column in enumerate(columns):
                metadata[:len(column), i] = np.frombuffer(column, np.uint8)
            group['Metadata'] = metadata
    return path


def _velox_frame(alpha: float = 0.0, width: str = '5.3e-10',
                 unit: str = 'm') -> dict[str, object]:
    return {
        'BinaryResult': {'PixelSize': {'width': width, 'height': width},
                         'PixelUnitX': unit},
        # A number as a string, in radians, as Velox writes it.
        'Stage': {'AlphaTilt': repr(float(alpha))},
    }


def test_velox_image_reads_with_calibration(tmp_path: Path) -> None:
    from tomviz.io.formats.velox import VeloxReader

    image = np.arange(12, dtype=np.uint16).reshape((3, 4, 1))
    path = _write_velox(tmp_path / 'a.emd', [image], [_velox_frame()])
    result = VeloxReader().read(str(path))

    # x is the image column, y the image row (as VTK reads a TIFF).
    result_arr = _vtk_get_array(result)
    assert result_arr.dtype == np.uint16
    np.testing.assert_array_equal(result_arr[:, :, 0], image[:, :, 0].T)
    assert result.GetSpacing() == pytest.approx((0.53, 0.53, 0.53))
    assert _units(result) == ['nm', 'nm', 'nm']
    assert _vtk_get_tilt_angles(result) is None


def test_velox_stack_at_different_tilts_is_a_tilt_series(
        tmp_path: Path) -> None:
    from tomviz.io.formats.velox import VeloxReader

    stack = np.arange(3 * 4 * 3, dtype=np.float32).reshape((3, 4, 3))
    radians = np.radians([-20.0, 0.0, 20.0])
    path = _write_velox(tmp_path / 'a.emd', [stack],
                        [_velox_frame(a) for a in radians])
    result = VeloxReader().read(str(path))

    np.testing.assert_array_equal(_vtk_get_array(result),
                                  np.transpose(stack, (1, 0, 2)))
    angles = _vtk_get_tilt_angles(result)
    assert angles is not None
    np.testing.assert_allclose(angles, [-20.0, 0.0, 20.0])


@pytest.mark.parametrize('degrees', [[-12.6, -12.6], [-12.6, -12.4]])
def test_velox_stack_at_one_tilt_is_not_a_tilt_series(
        tmp_path: Path, degrees: list[float]) -> None:
    # The same tilt, or the stage readout of a time series wandering by
    # less than a degree.
    from tomviz.io.formats.velox import VeloxReader

    stack = np.zeros((3, 4, 2), dtype=np.uint16)
    path = _write_velox(tmp_path / 'a.emd', [stack],
                        [_velox_frame(np.radians(d)) for d in degrees])
    assert _vtk_get_tilt_angles(VeloxReader().read(str(path))) is None


def test_velox_developers_kit_file_is_read(tmp_path: Path) -> None:
    from tomviz.io.formats.velox import VeloxReader

    image = np.ones((3, 4, 1), dtype=np.uint16)
    path = _write_velox(tmp_path / 'a.emd', [image], [_velox_frame()],
                        fmt='DevelopersKit')
    assert VeloxReader().read(str(path)).GetDimensions() == (4, 3, 1)


def test_velox_file_without_images_reads_nothing(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A spectrum, for example: an empty /Data/Image.
    from tomviz.io.formats.velox import VeloxReader

    path = _write_velox(tmp_path / 'a.emd', [], [_velox_frame()])
    assert VeloxReader().read(str(path)).GetNumberOfPoints() == 0
    assert 'has no images' in capsys.readouterr().out


def test_velox_file_with_several_images_reads_the_first(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.velox import VeloxReader

    first = np.ones((3, 4, 1), dtype=np.uint16)
    second = np.zeros((3, 4, 1), dtype=np.uint16)
    path = _write_velox(tmp_path / 'a.emd', [first, second],
                        [_velox_frame()])
    result = VeloxReader().read(str(path))

    np.testing.assert_array_equal(_vtk_get_array(result), 1)
    assert 'has 2 images; opening the first' in capsys.readouterr().out


def test_velox_unknown_unit_has_no_units(tmp_path: Path) -> None:
    from tomviz.io.formats.velox import VeloxReader

    image = np.zeros((3, 4, 1), dtype=np.uint16)
    path = _write_velox(tmp_path / 'a.emd', [image],
                        [_velox_frame(unit='1/m')])
    result = VeloxReader().read(str(path))

    assert result.GetSpacing() == (1.0, 1.0, 1.0)
    assert result.GetFieldData().GetAbstractArray('units') is None


def test_velox_reader_refuses_other_hdf5_files(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import h5py

    from tomviz.io.formats.velox import VeloxReader

    # Velox's layout, but /Version names another format.
    image = np.zeros((3, 4, 1), dtype=np.uint16)
    path = _write_velox(tmp_path / 'a.emd', [image], [_velox_frame()])
    with h5py.File(path, 'r+') as f:
        del f['Version']
        f['Version'] = np.array([b'{"format": "Other"}'])
    result = VeloxReader().read(str(path))

    assert result.GetNumberOfPoints() == 0
    assert 'neither Berkeley EMD nor Velox' in capsys.readouterr().out


def test_velox_complex_data_reads_nothing(tmp_path: Path) -> None:
    from tomviz.io.formats.velox import VeloxReader

    image = np.zeros((3, 4, 1), dtype=np.complex64)
    path = _write_velox(tmp_path / 'a.emd', [image], [_velox_frame()])
    assert VeloxReader().read(str(path)).GetNumberOfPoints() == 0


# ---------------------------------------------------------------------------
# HyperSpy reader
# ---------------------------------------------------------------------------

def _hspy_axis(name: str, size: int, units: str, navigate: bool,
               scale: float = 1.0, offset: float = 0.0,
               values: npt.NDArray[np.float64] | None = None
               ) -> dict[str, object]:
    axis: dict[str, object] = {'name': name, 'size': size, 'units': units,
                               'navigate': navigate}
    if values is None:
        axis.update(_type='UniformDataAxis', scale=scale, offset=offset)
    else:
        axis.update(_type='DataAxis', axis=values)
    return axis


def _write_hspy(path: Path, data: npt.NDArray[np.generic],
                axes: list[dict[str, object]],
                etspy_tilts: npt.NDArray[np.float64] | None = None,
                name: str = '__unnamed__') -> Path:
    """A HyperSpy file as RosettaSciIO writes one: the signal in
    /Experiments/<name>/data, an axis-<i> group per axis of the data array
    (a non-uniform axis keeps its values in a dataset "axis"), and, as
    ETSpy saves a tilt series, the angles in metadata/Tomography."""
    import h5py

    with h5py.File(path, 'a') as f:
        f.attrs['file_format'] = 'HyperSpy'
        f.attrs['file_format_version'] = '3.3'
        group = f.create_group(f'Experiments/{name}')
        group['data'] = data
        for i, axis in enumerate(axes):
            axis_group = group.create_group(f'axis-{i}')
            for key, value in axis.items():
                if key == 'axis':
                    axis_group['axis'] = value
                else:
                    axis_group.attrs[key] = value
        if etspy_tilts is not None:
            group['metadata/Tomography/_sig_tilts/data'] = \
                etspy_tilts.reshape(-1, 1).astype(np.float32)
    return path


def _hspy_tilt_axes(n: int, scale: float = 2.0, offset: float = -76.0,
                    pixel: float = 3.36) -> list[dict[str, object]]:
    return [_hspy_axis('Projections', n, 'degrees', True, scale, offset),
            _hspy_axis('y', 3, 'nm', False, pixel),
            _hspy_axis('x', 4, 'nm', False, pixel)]


def test_hspy_tilt_series_reads_with_angles_and_pixel_size(
        tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    # (projection, y, x), as ETSpy saves a tilt series.
    stack = np.arange(3 * 3 * 4, dtype=np.float32).reshape((3, 3, 4))
    path = _write_hspy(tmp_path / 'a.hspy', stack, _hspy_tilt_axes(3))
    result = HyperSpyReader().read(str(path))

    # x is the image column, y the image row, z the projection.
    np.testing.assert_array_equal(_vtk_get_array(result),
                                  np.transpose(stack, (2, 1, 0)))
    assert result.GetSpacing() == pytest.approx((3.36, 3.36, 3.36))
    assert _units(result) == ['nm', 'nm', 'nm']
    np.testing.assert_allclose(_vtk_get_tilt_angles(result),
                               [-76.0, -74.0, -72.0])


def test_hspy_etspy_tilts_are_used_for_a_tilt_series(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    stack = np.zeros((3, 3, 4), dtype=np.float32)
    tilts = np.array([-60.0, -1.5, 58.0])
    path = _write_hspy(tmp_path / 'a.hspy', stack, _hspy_tilt_axes(3),
                       etspy_tilts=tilts)
    result = HyperSpyReader().read(str(path))

    np.testing.assert_allclose(_vtk_get_tilt_angles(result), tilts)


def test_hspy_etspy_zero_tilts_leave_the_axis_angles(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    # ETSpy fills its list with zeros for a stack made without tilts.
    stack = np.zeros((3, 3, 4), dtype=np.float32)
    path = _write_hspy(tmp_path / 'a.hspy', stack,
                       _hspy_tilt_axes(3, scale=60.0, offset=-60.0),
                       etspy_tilts=np.zeros(3))
    result = HyperSpyReader().read(str(path))

    np.testing.assert_allclose(_vtk_get_tilt_angles(result),
                               [-60.0, 0.0, 60.0])


def test_hspy_non_uniform_image_axis_has_no_spacing(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    stack = np.zeros((3, 3, 4), dtype=np.float32)
    axes = _hspy_tilt_axes(3)
    axes[1] = _hspy_axis('y', 3, 'nm', False,
                         values=np.array([0.0, 1.0, 5.0]))
    path = _write_hspy(tmp_path / 'a.hspy', stack, axes)
    result = HyperSpyReader().read(str(path))

    assert result.GetSpacing() == (1.0, 1.0, 1.0)
    assert result.GetFieldData().GetAbstractArray('units') is None
    np.testing.assert_allclose(_vtk_get_tilt_angles(result),
                               [-76.0, -74.0, -72.0])


def test_hspy_non_uniform_tilt_axis(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    stack = np.zeros((3, 3, 4), dtype=np.float32)
    values = np.array([-50.0, 0.0, 65.0])
    axes = _hspy_tilt_axes(3)
    axes[0] = _hspy_axis('Projections', 3, 'degrees', True, values=values)
    path = _write_hspy(tmp_path / 'a.hspy', stack, axes)
    result = HyperSpyReader().read(str(path))

    np.testing.assert_allclose(_vtk_get_tilt_angles(result), values)


def test_hspy_volume_is_not_a_tilt_series(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    # A reconstruction: three signal axes in nm. ETSpy's tilt metadata,
    # carried over from its tilt series, does not make it one.
    volume = np.zeros((2, 3, 4), dtype=np.float32)
    axes = [_hspy_axis('z', 2, 'nm', False, 0.5),
            _hspy_axis('y', 3, 'nm', False, 0.25),
            _hspy_axis('x', 4, 'nm', False, 0.25)]
    path = _write_hspy(tmp_path / 'a.hspy', volume, axes,
                       etspy_tilts=np.array([-10.0, 10.0]))
    result = HyperSpyReader().read(str(path))

    assert result.GetDimensions() == (4, 3, 2)
    assert result.GetSpacing() == pytest.approx((0.25, 0.25, 0.5))
    assert _vtk_get_tilt_angles(result) is None


def test_hspy_image_reads_with_calibration(tmp_path: Path) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    image = np.arange(12, dtype=np.uint16).reshape((3, 4))
    axes = [_hspy_axis('y', 3, 'µm', False, 0.1),
            _hspy_axis('x', 4, 'µm', False, 0.1)]
    path = _write_hspy(tmp_path / 'a.hspy', image, axes)
    result = HyperSpyReader().read(str(path))

    np.testing.assert_array_equal(_vtk_get_array(result)[:, :, 0], image.T)
    assert result.GetSpacing() == pytest.approx((0.1, 0.1, 0.1))
    assert _units(result) == ['um', 'um', 'um']
    assert _vtk_get_tilt_angles(result) is None


# HyperSpy 2 writes an unset unit as "_None_".
@pytest.mark.parametrize('unset', ['_None_', '<undefined>'])
def test_hspy_uncalibrated_stack_has_no_units(tmp_path: Path,
                                              unset: str) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    stack = np.zeros((2, 3, 4), dtype=np.float32)
    axes = [_hspy_axis('', 2, unset, True),
            _hspy_axis('', 3, unset, False),
            _hspy_axis('', 4, unset, False)]
    path = _write_hspy(tmp_path / 'a.hspy', stack, axes)
    result = HyperSpyReader().read(str(path))

    assert result.GetSpacing() == (1.0, 1.0, 1.0)
    assert result.GetFieldData().GetAbstractArray('units') is None
    assert _vtk_get_tilt_angles(result) is None


def test_hspy_spectrum_image_reads_nothing(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    # (y, x, energy): two navigation axes and a spectrum.
    data = np.zeros((3, 4, 5), dtype=np.float32)
    axes = [_hspy_axis('y', 3, 'nm', True), _hspy_axis('x', 4, 'nm', True),
            _hspy_axis('Energy loss', 5, 'eV', False)]
    path = _write_hspy(tmp_path / 'a.hspy', data, axes)
    result = HyperSpyReader().read(str(path))

    assert result.GetNumberOfPoints() == 0
    assert 'not spectra' in capsys.readouterr().out


@pytest.mark.parametrize('data', [np.zeros((3, 4), dtype=np.complex64),
                                  np.zeros((2, 2, 3, 4), dtype=np.float32)])
def test_hspy_complex_or_4d_data_reads_nothing(
        tmp_path: Path, data: npt.NDArray[np.generic]) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    axes = [_hspy_axis('', n, '', i < data.ndim - 2)
            for i, n in enumerate(data.shape)]
    path = _write_hspy(tmp_path / 'a.hspy', data, axes)
    assert HyperSpyReader().read(str(path)).GetNumberOfPoints() == 0


def test_hspy_file_with_several_signals_reads_the_first(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.hyperspy import HyperSpyReader

    path = tmp_path / 'a.hspy'
    _write_hspy(path, np.ones((3, 4), dtype=np.float32),
                [_hspy_axis('y', 3, '', False), _hspy_axis('x', 4, '', False)],
                name='first')
    _write_hspy(path, np.zeros((3, 4), dtype=np.float32),
                [_hspy_axis('y', 3, '', False), _hspy_axis('x', 4, '', False)],
                name='second')
    result = HyperSpyReader().read(str(path))

    assert _vtk_get_array(result).min() == 1.0
    assert 'has 2 signals' in capsys.readouterr().out


def test_hspy_reader_refuses_other_hdf5_files(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import h5py

    from tomviz.io.formats.hyperspy import HyperSpyReader

    path = tmp_path / 'a.hspy'
    with h5py.File(path, 'w') as f:
        f['volume'] = np.zeros((2, 3, 4), dtype=np.float32)
        # A dataset, not a signal group, under /Experiments.
        f['Experiments/notes'] = np.zeros(3)
    result = HyperSpyReader().read(str(path))

    assert result.GetNumberOfPoints() == 0
    assert 'no HyperSpy signal' in capsys.readouterr().out


# ---------------------------------------------------------------------------
# NeXus NXtomo
# ---------------------------------------------------------------------------

def _write_nxtomo(path: Path, keys: list[int], angles: list[float],
                  control: list[int] | None = None) -> None:
    import h5py

    with h5py.File(path, 'w') as f:
        g = f.create_group('entry/tomo')
        g['definition'] = 'NXtomo'
        frames = 1000 * np.arange(len(keys))[:, None, None] + \
            10 * np.arange(3)[:, None] + np.arange(4)
        # Big-endian, as some detectors write it.
        g['instrument/detector/data'] = frames.astype('>u2')
        g['instrument/detector/image_key'] = np.array(keys)
        if control is not None:
            g['instrument/detector/image_key_control'] = np.array(control)
        g['instrument/detector/x_pixel_size'] = 2e-6
        g['instrument/detector/x_pixel_size'].attrs['units'] = 'm'
        g['instrument/detector/y_pixel_size'] = 3.0
        g['instrument/detector/y_pixel_size'].attrs['units'] = '\u03bcm'
        g['sample/rotation_angle'] = np.array(angles)
        g['sample/rotation_angle'].attrs['units'] = 'rad'


def test_nxtomo_reads_the_projections(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.nxtomo import NXtomoReader

    path = tmp_path / 'scan.nxs'
    # Two darks, a projection, a flat, a projection.
    _write_nxtomo(path, [2, 2, 0, 1, 0], [0, 0, 0, 0, np.pi / 2])
    result = NXtomoReader().read(str(path))

    data = _vtk_get_array(result)
    # (row, column, projection): x along the rotation axis.
    assert data.shape == (3, 4, 2)
    assert data.dtype == np.uint16
    assert data[2, 1, 1] == 4021
    np.testing.assert_allclose(_vtk_get_tilt_angles(result), [0, 90])
    assert result.GetSpacing() == pytest.approx((0.003, 0.002, 0.002))
    assert '1 flat and 2 dark frames are not opened' in capsys.readouterr().out


def test_nxtomo_leaves_out_alignment_frames(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats import nxtomo

    # One frame per block read.
    monkeypatch.setattr(nxtomo, 'BLOCK_BYTES', 1)
    path = tmp_path / 'scan.nx'
    # ESRF's image_key calls the alignment frames (-1) projections.
    _write_nxtomo(path, [0, 1, 0, 0, 0], [0, 0, 1, 2, 0],
                  control=[0, 1, 0, 0, -1])
    result = nxtomo.NXtomoReader().read(str(path))

    data = _vtk_get_array(result)
    assert data[0, 0, :].tolist() == [0, 2000, 3000]
    assert '1 alignment frames left out' in capsys.readouterr().out


def test_nxtomo_passes_on_other_and_too_big_files(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import h5py

    from tomviz.conebeam import operator_support
    from tomviz.io.formats.nxtomo import NXtomoReader

    path = tmp_path / 'other.nxs'
    with h5py.File(path, 'w') as f:
        f['entry/definition'] = 'NXxas'
        f['entry/data/data'] = np.zeros((2, 3, 4))
    assert NXtomoReader().read(str(path)) is None

    # The HDF5 reader can open part of a scan that does not fit.
    _write_nxtomo(path, [0, 0], [0, 1])
    monkeypatch.setattr(operator_support, 'available_memory', lambda: 10)
    assert NXtomoReader().read(str(path)) is None


def test_nxtomo_refuses_angles_that_do_not_match(tmp_path: Path) -> None:
    from tomviz.io.formats.nxtomo import NXtomoReader

    path = tmp_path / 'scan.nxs'
    _write_nxtomo(path, [0, 0, 0], [0, 1])
    with pytest.raises(ValueError, match='3 frames, but 3 image keys and 2'):
        NXtomoReader().read(str(path))


def test_nxtomo_says_when_one_pixel_size_serves_both_axes(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import h5py
    from tomviz.io.formats.nxtomo import NXtomoReader

    path = tmp_path / 'scan.nxs'
    _write_nxtomo(path, [0, 0], [0, 1])
    with h5py.File(path, 'r+') as f:
        del f['entry/tomo/instrument/detector/y_pixel_size']
    result = NXtomoReader().read(str(path))
    assert result.GetSpacing() == pytest.approx((0.002, 0.002, 0.002))
    assert 'used for both axes' in capsys.readouterr().out


def test_nxtomo_refuses_frames_in_missing_files(tmp_path: Path) -> None:
    import h5py

    from tomviz.io.formats.nxtomo import NXtomoReader

    layout = h5py.VirtualLayout((2, 3, 4), np.uint16)
    layout[:] = h5py.VirtualSource('raw.h5', 'frames', (2, 3, 4))
    path = tmp_path / 'scan.nx'
    with h5py.File(path, 'w') as f:
        g = f.create_group('entry')
        g['definition'] = 'NXtomo'
        g.create_virtual_dataset('instrument/detector/data', layout)
        g['sample/rotation_angle'] = [0.0, 1.0]
    with pytest.raises(ValueError, match='not next to it: raw.h5'):
        NXtomoReader().read(str(path))


# ---------------------------------------------------------------------------
# Fraunhofer EZRT volumes (.rek)
# ---------------------------------------------------------------------------

def _rek_file(path: Path, volume: npt.NDArray[np.generic], bits: int = 16,
              voxel_size: float = 3.5, extra: bytes = b'') -> str:
    """A .rek file holding volume, indexed (slice, row, column)."""
    import struct

    z, y, x = volume.shape
    header = bytearray(2048)
    struct.pack_into('<5H', header, 0, x, y, bits, z, 2048)
    struct.pack_into('<2f', header, 584, voxel_size, voxel_size)
    dtype = '<u2' if bits == 16 else '<f4'
    path.write_bytes(bytes(header) + volume.astype(dtype).tobytes() + extra)
    return str(path)


def test_rek_reads_volume(tmp_path: Path) -> None:
    from tomviz.io.formats.rek import RekReader

    volume = np.arange(2 * 3 * 4, dtype=np.uint16).reshape(2, 3, 4)
    result = RekReader().read(_rek_file(tmp_path / 'a.rek', volume))
    data = _vtk_get_array(result)
    # x along the columns, y along the rows, z through the slices
    assert data.shape == (4, 3, 2) and data.dtype == np.uint16
    assert data[1, 0, 1] == volume[1, 0, 1]
    assert data[3, 2, 0] == volume[0, 2, 3]
    assert result.GetSpacing() == pytest.approx((3.5, 3.5, 3.5))
    assert _units(result) == ['um', 'um', 'um']
    result = RekReader().read(_rek_file(tmp_path / 'f.rek', volume / 4, 32))
    np.testing.assert_array_equal(_vtk_get_array(result), volume.T / 4)


def test_rek_refuses_what_it_cannot_read(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.rek import RekReader

    volume = np.zeros((2, 3, 4), dtype=np.uint16)
    for name, bits, extra, message in (
            ('byte.rek', 8, b'', '8 bits'),
            ('long.rek', 32, b'\0', 'does not fill')):
        path = _rek_file(tmp_path / name, volume, bits, extra=extra)
        assert RekReader().read(path).GetNumberOfPoints() == 0
        assert message in capsys.readouterr().out


# ---------------------------------------------------------------------------
# VGStudio MAX volumes (.vgi)
# ---------------------------------------------------------------------------

_VGI = """{volume1}
[representation]
size = 4 3 2
[file1]
Mirror = %s
 FileFormat = raw
Size = 4 3 2
Name = S:\\CT data\\scan.vol
Datatype = %s
BitsPerElement = %d
{volumeprimitive1}
[geometry]
resolution = 0.05 0.05 0.05
unit = mm
"""


def _vgi_file(folder: Path, volume: npt.NDArray[np.generic],
              mirror: str = '0 0 0', datatype: str = 'unsigned integer',
              bits: int = 16) -> str:
    """A .vgi and its raw file holding volume, indexed (z, y, x)."""
    (folder / 'scan.vol').write_bytes(volume.astype('<u2').tobytes())
    (folder / 'scan.vgi').write_text(_VGI % (mirror, datatype, bits))
    return str(folder / 'scan.vgi')


def test_vgi_reads_raw_volume(tmp_path: Path) -> None:
    from tomviz.io.formats.vgi import VgiReader

    volume = np.arange(2 * 3 * 4, dtype=np.uint16).reshape(2, 3, 4)
    result = VgiReader().read(_vgi_file(tmp_path, volume))
    data = _vtk_get_array(result)
    assert data.shape == (4, 3, 2) and data.dtype == np.uint16
    np.testing.assert_array_equal(data, volume.T)
    assert result.GetSpacing() == pytest.approx((0.05, 0.05, 0.05))
    assert _units(result) == ['mm', 'mm', 'mm']
    # Mirror reverses the flagged axes, as Waygate's datos|x writes it
    result = VgiReader().read(_vgi_file(tmp_path, volume, '0 1 1'))
    np.testing.assert_array_equal(_vtk_get_array(result),
                                  volume.T[:, ::-1, ::-1])
    result = VgiReader().read(_vgi_file(tmp_path, volume, '1 0 0'))
    np.testing.assert_array_equal(_vtk_get_array(result), volume.T[::-1])


def test_vgi_reads_header_and_encodings(tmp_path: Path) -> None:
    from tomviz.io.formats.vgi import VgiReader

    volume = np.arange(2 * 3 * 4, dtype=np.uint16).reshape(2, 3, 4)
    path = Path(_vgi_file(tmp_path, volume))
    text = path.read_text().replace('scan.vol', 'Prüfling.vol')
    text = text.replace('[file1]', '[file1]\nSkipHeader = 10')
    (tmp_path / 'Prüfling.vol').write_bytes(bytes(10) + volume.tobytes())
    for encoding in ('latin-1', 'utf-8', 'utf-8-sig'):
        path.write_text(text, encoding=encoding)
        result = VgiReader().read(str(path))
        np.testing.assert_array_equal(_vtk_get_array(result), volume.T)


def test_vgi_refuses_what_it_cannot_read(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tomviz.io.formats.vgi import VgiReader

    volume = np.zeros((2, 3, 4), dtype=np.uint16)
    path = _vgi_file(tmp_path, volume, datatype='float', bits=32)
    assert VgiReader().read(path).GetNumberOfPoints() == 0
    assert 'is not a 4 x 3 x 2 volume' in capsys.readouterr().out
    path = _vgi_file(tmp_path, volume, datatype='complex')
    assert VgiReader().read(path).GetNumberOfPoints() == 0
    assert 'does not read' in capsys.readouterr().out
