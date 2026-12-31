import numpy as np
import pytest

vtk = pytest.importorskip('vtk')

from vtkmodules.util import numpy_support as np_s  # noqa: E402

from tomviz import _boundary, itkutils  # noqa: E402
from tomviz_pipeline.dataset import LegacyDataset as Dataset  # noqa: E402

from utils import load_operator_class, load_operator_module  # noqa: E402


@pytest.fixture(autouse=True)
def in_application(monkeypatch: pytest.MonkeyPatch) -> None:
    # The axes and center are only available inside the application
    monkeypatch.setenv('TOMVIZ_APPLICATION', '1')


def box_dataset() -> Dataset:
    """A box with label 2 that is longest along z, then x, then y"""
    labels = np.zeros((20, 20, 30), dtype=np.uint8, order='F')
    labels[4:14, 8:12, 5:25] = 2
    image = vtk.vtkImageData()
    image.SetDimensions(*labels.shape)
    image.SetSpacing(1, 1, 2)
    scalars = np_s.numpy_to_vtk(labels.ravel(order='F'), deep=1)
    scalars.SetName('Scalars')
    image.GetPointData().SetScalars(scalars)
    return _boundary.wrap_vtk_image(image, legacy=True)


def test_principal_axes() -> None:
    dataset = box_dataset()
    module = load_operator_module('LabelObjectPrincipalAxes')
    module.transform(dataset, label_value=2)

    assert itkutils.get_center(dataset) == pytest.approx([8.5, 9.5, 29])
    for i, expected in enumerate(([0, 0, 1], [1, 0, 0], [0, 1, 0])):
        axis = itkutils.get_principal_axes(dataset, i)
        assert np.abs(axis) == pytest.approx(expected, abs=1e-6)


def test_distance_from_principal_axis() -> None:
    pytest.importorskip('itk')
    dataset = box_dataset()
    # Use the x axis, so the distance only depends on y and z
    itkutils.set_principal_axes(dataset, np.eye(3))
    itkutils.set_center(dataset, [0, 0, 0])

    module = load_operator_module('LabelObjectDistanceFromPrincipalAxis')
    load_operator_class(module).transform(dataset, label_value=2)

    distance = dataset.active_scalars
    assert distance[8, 10, 15] == pytest.approx(np.hypot(9.5, 29))
    assert distance[0, 0, 0] == 0
