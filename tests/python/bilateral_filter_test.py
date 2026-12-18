import threading
from types import ModuleType

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def bf() -> ModuleType:
    return load_operator_module('BilateralFilter')


def brute(v: np.ndarray, sigma: float, contrast: float) -> np.ndarray:
    """The filter by its definition, voxel by voxel."""
    out = np.zeros_like(v)
    for p in np.ndindex(v.shape):
        num = den = 0.0
        for q in np.ndindex(v.shape):
            d2 = sum((a - b) ** 2 for a, b in zip(p, q))
            if d2 <= 4 * sigma ** 2 or d2 == 0:
                w = np.exp(-d2 / (2 * sigma ** 2) -
                           (v[q] - v[p]) ** 2 / (2 * contrast ** 2))
                num += w * v[q]
                den += w
        out[p] = num / den
    return out


def test_filter(bf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    noisy = np.random.default_rng(0).normal(0, 1, (9, 8, 7))
    # Blocks of 16 voxels and neighbours: one along each axis here
    monkeypatch.setattr(bf, 'BLOCK', 20)
    for sigma in (0.6, 1.5):
        expected = brute(noisy, sigma, 0.8)
        for order in ('C', 'F'):
            shown: list[float] = []
            result = bf.bilateral(np.asarray(noisy, order=order), sigma, 0.8,
                                  threads=2, progress=shown.append)
            assert result.dtype == np.float32
            assert np.isfortran(result) == (order == 'F')
            assert result == pytest.approx(expected, abs=1e-5)
            assert shown[-1] == 1
    # Blocks along each axis: the same as one block
    larger = np.random.default_rng(1).normal(0, 1, (40, 37, 33))
    whole = bf.bilateral(larger, 1.5, 0.8)
    monkeypatch.setattr(bf, 'BLOCK', 22)
    sizes = []
    original = bf.bilateral_block

    def recorded(block: np.ndarray, *args: float) -> np.ndarray:
        sizes.append(max(block.shape))
        return original(block, *args)

    monkeypatch.setattr(bf, 'bilateral_block', recorded)
    assert np.array_equal(bf.bilateral(larger, 1.5, 0.8, threads=3), whole)
    # 3 blocks of at most 16 voxels and 3 neighbours each way, each axis
    assert len(sizes) == 27 and max(sizes) == 22
    assert bf.bilateral(larger, 1.0, 1.0, should_stop=lambda: True) is None
    with pytest.raises(ValueError, match='NaN'):
        bf.bilateral(np.full((8, 8, 8), np.nan), 1.0, 1.0)
    with pytest.raises(ValueError, match='positive'):
        bf.bilateral(larger, 1.0, 0.0)
    with pytest.raises(ValueError, match='0.5'):
        bf.bilateral(larger, 0.4, 1.0)
    # A stop is seen within a block
    stop = threading.Event()
    stop.set()
    assert bf.bilateral_block(np.zeros((8, 8, 8), np.float32), 1.0, 1.0, 2,
                              stop) is None


def test_offset(bf: ModuleType) -> None:
    """Data far from 0 keep their precision."""
    noisy = np.random.default_rng(3).normal(0, 1, (12, 11, 10))
    expected = brute(noisy, 1.0, 4.0)
    shifted = bf.bilateral((noisy + 1e6).astype(np.float32), 1.0, 4.0)
    assert np.abs(shifted - 1e6 - expected).max() < 0.07


def test_operator(bf: ModuleType) -> None:
    rng = np.random.default_rng(2)
    phases = ndimage.gaussian_filter(rng.random((48, 44, 40)), 3) > 0.5
    clean = (ndimage.gaussian_filter(phases.astype(np.float32), 0.7) +
             0.3 * ndimage.gaussian_filter(rng.random(phases.shape), 6))
    noisy = np.asfortranarray(clean + rng.normal(0, 0.1, clean.shape),
                              dtype=np.float32)
    assert bf.estimate_noise(noisy) == pytest.approx(0.1, rel=0.05)
    # Masked: half the volume exactly 0
    masked = noisy.copy()
    masked[:24] = 0
    assert bf.estimate_noise(masked) == pytest.approx(0.1, rel=0.05)
    # Integer data keep their zeros: a few voxels one count up are not
    # noise
    few = np.full((16, 16, 16), 10, dtype=np.uint8)
    few[::5, ::3, ::2] = 11
    assert bf.estimate_noise(few) == 0
    # A single slice
    assert bf.estimate_noise(noisy[:, :, :1]) == pytest.approx(0.1, rel=0.1)

    def error(volume: np.ndarray) -> float:
        return float(np.sqrt(((volume - clean) ** 2).mean()))

    op = load_operator_class(bf)
    ds = Dataset({'scalars': noisy.copy(order='F')})
    op.transform(ds)
    assert np.isfortran(ds.active_scalars)
    # Better than the best Gaussian blur
    blurred = min(error(ndimage.gaussian_filter(noisy, s))
                  for s in (0.5, 0.75, 1.0, 1.5))
    assert error(ds.active_scalars) < 0.9 * blurred
    # The contrast estimated, or given: 4 times the noise
    given = Dataset({'scalars': noisy.copy(order='F')})
    op.transform(given, contrast=4 * bf.estimate_noise(noisy))
    assert np.array_equal(given.active_scalars, ds.active_scalars)
    with pytest.raises(RuntimeError, match='by hand'):
        op.transform(Dataset({'scalars': np.ones((8, 8, 8))}))
    noisy[1, 2, 3] = np.nan
    with pytest.raises(RuntimeError, match='NaN'):
        op.transform(Dataset({'scalars': noisy}))
