"""Tests for GPU backprojection (tomviz.projectors.webgpu), against the CPU
code. They run wherever wgpu finds a device, including software drivers
such as Mesa's lavapipe, and are skipped elsewhere."""

import importlib
from types import SimpleNamespace

import numpy as np
import pytest

from tomviz.conebeam import fdk
from tomviz.projectors import ConeGeometry, VolumeGeometry, webgpu
from tomviz.projectors.backproject_cpu import backproject


def gpu_or_skip() -> webgpu.WebGPUBackprojector:
    # Made directly, not through gpu_backprojector(): its self-test would
    # turn a bug here into "no GPU" and a skipped test.
    wgpu = pytest.importorskip('wgpu')
    try:
        adapter = webgpu.candidate_adapters(wgpu)[0]
    except RuntimeError as e:
        pytest.skip(str(e))
    return webgpu.WebGPUBackprojector(adapter)


def test_gpu_backprojection_matches_cpu(monkeypatch) -> None:
    gpu = gpu_or_skip()
    g = ConeGeometry.circular(np.arange(0, 360, 7.5), 200, 400, 0.8, 0.8,
                              40, 36, offset_u=2.5, offset_v=-1.5)
    # Taller than the field of view, so that some slices project off the
    # detector rows
    vg = VolumeGeometry((40, 24, 24), 0.5)
    filtered = np.random.default_rng(0).random(
        (g.n_angles, g.n_v, g.n_u), dtype=np.float32)
    expected = backproject(filtered, g, vg, threads=2)
    # Small buffers, so that the volume goes through in several slabs and
    # the projections in several batches of rows
    monkeypatch.setattr(gpu, 'max_binding', 5 * 24 * 24 * 4)
    seen = []
    got = gpu.backproject(filtered, g, vg, progress=lambda d, n: seen.append(
        d / n))
    np.testing.assert_allclose(got, expected, rtol=1e-4,
                               atol=1e-4 * np.abs(expected).max())
    assert seen[-1] == pytest.approx(1.0)
    assert gpu.backproject(filtered, g, vg, should_stop=lambda: True) is None


def test_without_a_gpu_auto_uses_the_cpu(monkeypatch) -> None:
    def no_gpu():
        raise RuntimeError('no WebGPU device found')

    monkeypatch.setattr(webgpu, 'gpu_backprojector', no_gpu)
    function, where = webgpu.choose_backprojector('auto')
    assert function is backproject
    assert where == 'CPU (no WebGPU device found)'
    with pytest.raises(RuntimeError, match='No GPU available'):
        webgpu.choose_backprojector('gpu')


def test_auto_finishes_on_the_cpu_when_the_gpu_fails(monkeypatch) -> None:
    def lost(*args, **kwargs):
        raise RuntimeError('device lost')

    g = ConeGeometry.circular(np.arange(0, 360, 30.0), 200, 400, 0.8, 0.8,
                              16, 12)
    vg = VolumeGeometry((8, 8, 8), 0.5)
    proj = np.ones((g.n_angles, 12, 16), dtype=np.float32)
    expected = fdk(proj, g, vg, backend='cpu')
    module = importlib.import_module('tomviz.conebeam.fdk')
    monkeypatch.setattr(module, 'choose_backprojector',
                        lambda backend: (lost, 'GPU: test'))
    notes = []
    vol = fdk(proj, g, vg, backend='auto', log=notes.append)
    np.testing.assert_array_equal(vol, expected)
    assert 'device lost' in notes[-1]
    with pytest.raises(RuntimeError, match='device lost'):
        fdk(proj, g, vg, backend='gpu')


def test_the_fastest_working_device_is_chosen(monkeypatch) -> None:
    class Fake:
        def __init__(self, adapter: SimpleNamespace) -> None:
            self.device_name = adapter.info['device']
            self.description = f'GPU: {self.device_name}'
            self.seconds, self.broken = adapter.seconds, adapter.broken

        def self_test(self) -> None:
            if self.broken:
                raise RuntimeError('wrong results')

        def timing(self) -> float:
            return self.seconds

    adapters = [SimpleNamespace(info=dict(device=d), seconds=t, broken=b)
                for d, t, b in [('A', 0.03, False), ('B', 0.01, False),
                                ('C', 0.001, True)]]
    pytest.importorskip('wgpu')
    monkeypatch.setattr(webgpu, 'candidate_adapters', lambda wgpu: adapters)
    monkeypatch.setattr(webgpu, 'WebGPUBackprojector', Fake)
    monkeypatch.setattr(webgpu, '_backprojector', None)
    chosen = webgpu.gpu_backprojector()
    assert chosen.device_name == 'B'
    assert chosen.description == ('GPU: B, the fastest of A 30 ms, B 10 ms '
                                  '(not used: C: wrong results)')


def test_an_error_listing_devices_falls_back_to_the_cpu(monkeypatch) -> None:
    def broken(wgpu):
        raise OSError('cannot load the Vulkan loader')

    pytest.importorskip('wgpu')
    monkeypatch.setattr(webgpu, 'candidate_adapters', broken)
    monkeypatch.setattr(webgpu, '_backprojector', None)
    function, where = webgpu.choose_backprojector('auto')
    assert function is backproject and 'Vulkan loader' in where
