"""Cone-beam SIRT (tomviz.conebeam.sirt) and its operator."""

import importlib
from types import ModuleType
from typing import Any

import numpy as np
import pytest

from tomviz.projectors import ConeGeometry, VolumeGeometry
from tomviz.conebeam import fdk, sirt

from tomviz_pipeline.dataset import LegacyDataset as Dataset

from ellipsoid_phantom import EllipsoidPhantom
from utils import load_operator_class, load_operator_module

FEW = np.arange(0, 360, 18.0)  # 20 views
# The package exports the function under the module's name.
sirt_module: ModuleType = importlib.import_module('tomviz.conebeam.sirt')
# Geometry, volume, projections and the phantom's voxels.
Scan = tuple[ConeGeometry, VolumeGeometry, np.ndarray, np.ndarray]


@pytest.fixture(scope='module')
def scan() -> Scan:
    g = ConeGeometry.circular(FEW, 200.0, 400.0, 0.8, 0.8, 40, 32)
    vg = VolumeGeometry((20, 24, 24), 0.5)
    # Two ellipsoids, one tilted, off the axis.
    ph = EllipsoidPhantom([[1.0, 0.7, 0.5, 0.6, 0.1, -0.1, 0.0, 20.0],
                           [0.5, 0.25, 0.25, 0.25, -0.3, 0.4, 0.2, 0.0]],
                          radius=5.0)
    return (g, vg, ph.project(g).astype(np.float32),
            ph.voxelize(vg, supersample=2))


def rel(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.linalg.norm(a - b) / np.linalg.norm(b))


def test_sirt_beats_fdk_on_few_views(scan: Scan) -> None:
    g, vg, proj, truth = scan
    # Measured: FDK 0.262, SIRT 0.135 after 20 iterations (0.103 after
    # 50).
    seen = []
    vol = sirt(proj, g, vg, iterations=20, threads=2,
               progress=seen.append)
    assert rel(vol, truth) < 0.6 * rel(fdk(proj.copy(), g, vg), truth)
    assert seen[-1] == pytest.approx(1.0)


def test_sirt_stops_finishes_and_checks(scan: Scan) -> None:
    g, vg, proj, _ = scan
    assert sirt(proj, g, vg, threads=2, should_stop=lambda: True) is None
    two = sirt(proj, g, vg, iterations=2, threads=2)
    # Finish after the second iteration keeps the volume so far.
    early = sirt(proj, g, vg, iterations=20, threads=2,
                 callback=lambda it, x: it == 1)
    np.testing.assert_array_equal(early, two)
    with pytest.raises(ValueError):
        sirt(proj, g, vg, relaxation=2.0)
    with pytest.raises(ValueError):
        sirt(proj[1:], g, vg)
    # A geometry error is not a GPU failure: no fallback, GPU kept.
    near = ConeGeometry.circular(FEW, 3.0, 6.0, 0.8, 0.8, 40, 32)
    with pytest.raises(ValueError, match='behind the source'):
        sirt(proj, near, vg, backend='auto',
             log=lambda m: pytest.fail(m) if 'failed' in m else None)


def test_auto_finishes_on_the_cpu_when_the_gpu_fails(
        scan: Scan, monkeypatch: pytest.MonkeyPatch) -> None:
    g, vg, proj, _ = scan
    expected = sirt(proj, g, vg, iterations=3, threads=2)
    calls: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> np.ndarray | None:
        calls.append(1)
        if len(calls) == 3:   # in the second iteration
            raise RuntimeError('device lost')
        return sirt_module.forward_cpu.forward_project(*args, **kwargs)

    monkeypatch.setattr(sirt_module, 'choose_forward_projector',
                        lambda backend: (flaky, 'GPU: test'))
    monkeypatch.setattr(sirt_module, 'choose_backprojector', lambda backend: (
        sirt_module.backproject_cpu.backproject, 'GPU: test'))
    notes: list[str] = []
    vol = sirt(proj, g, vg, iterations=3, threads=2, backend='auto',
               log=notes.append)
    np.testing.assert_array_equal(vol, expected)
    assert 'device lost' in notes[-1]
    calls.clear()
    with pytest.raises(RuntimeError, match='device lost'):
        sirt(proj, g, vg, iterations=3, threads=2, backend='gpu')


class Progress:
    """Stands in for the operator's progress and counts live updates."""
    maximum = value = 0
    message = ''
    updates = 0

    @property
    def data(self) -> None:
        return None

    @data.setter
    def data(self, value: object) -> None:
        self.updates += 1


def test_operator(scan: Scan) -> None:
    g, vg, proj, _ = scan
    # Tomviz tilt series: (x along the axis, y across it, angle).
    ds = Dataset({'scalars': np.asfortranarray(np.moveaxis(proj, 0, 2))})
    ds.spacing = [1.0, 1.0, 1.0]
    ds.tilt_angles = FEW
    op = load_operator_class(load_operator_module('Recon_ConeBeam_SIRT'))
    op.progress = Progress()
    # Finish once two live updates were shown, after the second iteration.
    type(op).completed = property(lambda self: self.progress.updates >= 2)
    out = op.transform(ds, sod=200.0, sdd=400.0, pixel_size=0.8,
                       iterations=10, update_every=1, volume_size_xy=24,
                       volume_size_axial=20, voxel_size=0.5,
                       max_threads=2, backend='cpu')['reconstruction']
    assert op.progress.updates == 3  # two live ones and the final one
    expected = sirt(proj, g, vg, iterations=2, threads=2)
    # Tomviz volumes have x along the axis: (z, y, x) -> (z, x, y).
    np.testing.assert_array_equal(out.active_scalars,
                                  expected.transpose(0, 2, 1))
    assert list(out.spacing) == pytest.approx([0.5, 0.5, 0.5])
