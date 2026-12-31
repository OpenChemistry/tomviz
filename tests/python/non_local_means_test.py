from types import ModuleType

import numpy as np
import pytest
from scipy import ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def nlm() -> ModuleType:
    return load_operator_module('NonLocalMeans')


def phantom(shape: tuple[int, int, int]) -> np.ndarray:
    """Two phases with soft edges on a slowly varying background."""
    rng = np.random.default_rng(0)
    phases = ndimage.gaussian_filter(rng.random(shape), 3) > 0.5
    background = ndimage.gaussian_filter(rng.random(shape), 6)
    return (ndimage.gaussian_filter(phases.astype(np.float32), 0.7) +
            0.3 * background).astype(np.float32)


def test_noise_estimate(nlm: ModuleType) -> None:
    clean = phantom((40, 36, 30))
    rng = np.random.default_rng(1)
    for sigma in (0.05, 0.3):
        noisy = clean + rng.normal(0, sigma, clean.shape)
        assert nlm.estimate_noise(noisy) == pytest.approx(sigma, rel=0.05)
        assert nlm.estimate_noise(np.asfortranarray(noisy)) == \
            pytest.approx(nlm.estimate_noise(noisy))
    # A single slice
    noisy = clean + rng.normal(0, 0.1, clean.shape)
    assert nlm.estimate_noise(noisy[:1]) == pytest.approx(0.1, rel=0.1)
    # Masked: half the volume exactly 0
    noisy[:20] = 0
    assert nlm.estimate_noise(noisy) == pytest.approx(0.1, rel=0.05)
    # Integer data keep their zeros: a few voxels one count up are not
    # noise
    few = np.full((16, 16, 16), 10, dtype=np.uint8)
    few[::5, ::3, ::2] = 11
    assert nlm.estimate_noise(few) == 0
    assert nlm.estimate_noise(np.ones((1, 1, 1))) == 0


def test_blocks(nlm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    from skimage.restoration import denoise_nl_means

    noisy = np.random.default_rng(2).normal(0, 1, (41, 37, 29))
    whole = denoise_nl_means(noisy.astype(np.float32), patch_size=5,
                             patch_distance=3, h=0.5, sigma=1.0,
                             preserve_range=True)
    # Blocks of 16 voxels and neighbours, several along each axis
    monkeypatch.setattr(nlm, 'BLOCK', 26)
    import skimage.restoration
    sizes = []

    def recorded(block: np.ndarray, **kwargs: object) -> np.ndarray:
        sizes.append(max(block.shape))
        return denoise_nl_means(block, **kwargs)

    monkeypatch.setattr(skimage.restoration, 'denoise_nl_means', recorded)
    for order in ('C', 'F'):
        shown: list[float] = []
        result = nlm.non_local_means(np.asarray(noisy, order=order), 1.0,
                                     0.5, 5, 3, threads=3,
                                     progress=shown.append)
        assert result.dtype == np.float32
        assert np.isfortran(result) == (order == 'F')
        # The same but for the order of the sums: within a float32 step
        np.testing.assert_array_max_ulp(result, whole, maxulp=2)
        assert shown == sorted(shown) and shown[-1] == 1
    # 3 by 3 by 2 blocks, for each layout
    assert max(sizes) == 26 and len(sizes) == 2 * 18
    # Blocks shared out over the threads: 2 a thread at least
    monkeypatch.setattr(nlm, 'BLOCK', 160)
    sizes.clear()
    nlm.non_local_means(noisy[:30, :30, :30], 1.0, 0.5, 1, 1, threads=8)
    assert len(sizes) == 27
    # A single slice, which scikit-image would squeeze
    slice_ = nlm.non_local_means(noisy[:, :, :1], 1.0, 0.5, 5, 3)
    assert slice_.shape == (41, 37, 1)
    assert slice_[..., 0] == pytest.approx(denoise_nl_means(
        noisy[:, :, 0].astype(np.float32), patch_size=5, patch_distance=3,
        h=0.5, sigma=1.0, preserve_range=True), abs=1e-6)
    assert nlm.non_local_means(noisy, 1.0, should_stop=lambda: True) is None
    with pytest.raises(ValueError, match='NaN'):
        nlm.non_local_means(np.full((8, 8, 8), np.inf), 1.0)
    with pytest.raises(ValueError, match='positive'):
        nlm.non_local_means(noisy, 0.0)


def test_operator(nlm: ModuleType) -> None:
    clean = phantom((48, 44, 40))
    noisy = clean + np.random.default_rng(3).normal(0, 0.1, clean.shape)
    noisy = np.asfortranarray(noisy, dtype=np.float32)
    op = load_operator_class(nlm)

    def error(volume: np.ndarray) -> float:
        return float(np.sqrt(((volume - clean) ** 2).mean()))

    ds = Dataset({'scalars': noisy.copy(order='F')})
    op.transform(ds)
    result = ds.active_scalars
    assert np.isfortran(result)
    # Better than the best Gaussian blur
    blurred = min(error(ndimage.gaussian_filter(noisy, s))
                  for s in (0.5, 0.75, 1.0, 1.5))
    assert error(result) < 0.8 * blurred
    # The noise level estimated, or given
    ds = Dataset({'scalars': noisy.copy(order='F')})
    op.transform(ds, noise=0.1)
    assert error(ds.active_scalars) == pytest.approx(error(result), rel=0.1)
    op.transform(ds, noise=1.0)
    assert error(ds.active_scalars) > 2 * error(result)
    noisy[3, 4, 5] = np.nan
    with pytest.raises(RuntimeError, match='NaN'):
        op.transform(Dataset({'scalars': noisy}))
    with pytest.raises(RuntimeError, match='No noise'):
        op.transform(Dataset({'scalars': np.ones((8, 8, 8))}))
