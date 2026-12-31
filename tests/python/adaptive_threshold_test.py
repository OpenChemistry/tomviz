from types import ModuleType

import numpy as np
import pytest
import scipy.ndimage

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset

N = 64


@pytest.fixture(scope='module')
def at() -> ModuleType:
    return load_operator_module('AdaptiveThreshold')


def cylinder() -> tuple[np.ndarray, np.ndarray]:
    """The sample, a cylinder in air, and the radius across it (0 to 1)."""
    z, y, x = np.mgrid[:N, :N, :N].astype(np.float32)
    r = np.hypot(y - N / 2, x - N / 2) / (N / 2)
    return r < 0.95, r


def spheres(seed: int, count: int) -> np.ndarray:
    z, y, x = np.mgrid[:N, :N, :N]
    rng = np.random.default_rng(seed)
    out = np.zeros((N, N, N), bool)
    for c, rad in zip(rng.uniform(6, N - 6, (count, 3)),
                      rng.uniform(1.5, 3.5, count)):
        out |= (z - c[0]) ** 2 + (y - c[1]) ** 2 + (x - c[2]) ** 2 < rad ** 2
    return out


def scan(objects: np.ndarray, value: float) -> np.ndarray:
    """Objects of the given value in a matrix of 1, in a cylinder in air,
    with cupping (the center 45 % darker) and noise."""
    sample, r = cylinder()
    img = np.where(objects, value, 1.0) * sample
    img = img * np.where(sample, 1 - 0.45 * (1 - r ** 2), 1)
    img = img + np.random.default_rng(9).normal(0, 0.06, img.shape)
    return scipy.ndimage.gaussian_filter(img, 0.7).astype(np.float32)


def dice(a: np.ndarray, b: np.ndarray) -> float:
    a = a.astype(bool)
    return float(2 * (a & b).sum() / (a.sum() + b.sum()))


def best_single_threshold(img: np.ndarray, truth: np.ndarray) -> float:
    return max(dice(img > t, truth)
               for t in np.linspace(img.min(), img.max(), 200))


@pytest.fixture(scope='module')
def grains() -> tuple[np.ndarray, np.ndarray]:
    truth = spheres(0, 60) & cylinder()[0]
    return scan(truth, 1.6), truth


def test_otsu(at: ModuleType) -> None:
    rng = np.random.default_rng(0)
    # Overlapping classes: scikit-image's threshold_otsu gives 1.496 and
    # 0.384, the centres of the bins ending at these edges.
    values = np.concatenate([rng.normal(0, 0.8, 50000),
                             rng.normal(3, 0.8, 50000)])
    assert at.otsu(values) == pytest.approx(1.5, abs=0.05)
    values = np.concatenate([rng.normal(0, 0.8, 90000),
                             rng.normal(2, 0.8, 10000)])
    assert at.otsu(values) == pytest.approx(0.39, abs=0.05)


def test_beats_one_threshold_under_cupping(
        at: ModuleType, grains: tuple[np.ndarray, np.ndarray]) -> None:
    img, truth = grains
    # Measured: 0.72 for the best single threshold, 0.93 for both
    # methods, 0.14 with the air in the background.
    assert best_single_threshold(img, truth) < 0.75
    assert dice(at.adaptive_threshold(img, radius=5), truth) > 0.9
    assert dice(at.adaptive_threshold(img, method='niblack', radius=5),
                truth) > 0.9
    assert dice(at.adaptive_threshold(img, radius=5, air='none'),
                truth) < 0.5


def test_offset_and_scale_do_not_matter(
        at: ModuleType, grains: tuple[np.ndarray, np.ndarray]) -> None:
    img = grains[0]
    expected = at.adaptive_threshold(img)
    # As Hounsfield units: air -1000.
    np.testing.assert_array_equal(
        at.adaptive_threshold(1000 * img - 1000), expected)


def test_darker_objects_and_no_air(at: ModuleType) -> None:
    sample = cylinder()[0]
    pores = spheres(1, 60) & sample
    img = scan(pores, 0.6)
    # Measured: 0.07 for the best single threshold, 0.90 here, 0.74 with
    # the skin at the surface of the sample counted.
    assert max(dice(img < t, pores)
               for t in np.linspace(img.min(), img.max(), 200)) < 0.2
    found = at.adaptive_threshold(img, objects='darker', contrast=0.2,
                                  radius=5)
    assert dice(found, pores) > 0.85
    # A volume wholly inside the sample: no air to leave out.
    inner = (slice(16, 48),) * 3
    img = scan(spheres(0, 60), 1.6)[inner]
    truth = spheres(0, 60)[inner]
    assert dice(at.adaptive_threshold(img, air='none', radius=5),
                truth) > 0.9


def test_review_cases(at: ModuleType,
                      grains: tuple[np.ndarray, np.ndarray]) -> None:
    img, truth = grains
    expected = at.adaptive_threshold(img, radius=5)
    # One extreme voxel (metal, a hot pixel) does not move the air.
    hot = img.copy()
    hot[3, 3, 3] = 1e6
    assert dice(at.adaptive_threshold(hot, radius=5), truth) > 0.9
    # Niblack keeps its precision far from zero: what differs comes from
    # rounding the input (float32 steps of 0.008 at 1e5, noise 0.06).
    # Measured: 74 voxels, against 60400 before.
    shifted = at.adaptive_threshold(img + 1e5, 'niblack', radius=5)
    assert (shifted != at.adaptive_threshold(img, 'niblack', radius=5)
            ).mean() < 1e-3
    inner = (slice(16, 48),) * 3
    # Without air, the same at 1e4 (measured: 0.015 % differ, 27 % without
    # the shift).
    shifted = at.adaptive_threshold(img[inner] + 1e4, 'niblack', radius=5,
                                    air='none')
    assert (shifted != at.adaptive_threshold(img[inner], 'niblack',
                                             radius=5, air='none')
            ).mean() < 1e-3
    # Inside the sample, in Hounsfield units: the air level says where
    # zero attenuation is.
    hu = 1000 * img[inner] - 1000
    found = at.adaptive_threshold(hu, radius=5, air='none',
                                  air_level=-1000)
    np.testing.assert_array_equal(
        found, at.adaptive_threshold(img[inner], radius=5, air='none'))
    # Automatic says what it took for air, and warns when that is an
    # unusual amount: here one face of 33 slices.
    notes: list[str] = []
    at.adaptive_threshold(img, radius=5, log=notes.append)
    assert notes == ['Air: values below 0.3863, 29 % of the volume, '
                     'level 0.006831']
    notes.clear()
    at.adaptive_threshold(np.pad(img[inner], ((1, 0), (0, 0), (0, 0))),
                          radius=5, log=notes.append)
    assert 'set the air to None' in notes[1]
    np.testing.assert_array_equal(at.adaptive_threshold(img, radius=5),
                                  expected)


def test_pores_at_the_faces_of_the_volume(at: ModuleType) -> None:
    """The skin left out for darker objects is at the sample's surface,
    not at the faces of the volume, where the sample goes on. (A pore
    darker than the air cut and open to a face cannot be told from the
    air.)"""
    sample, r = cylinder()
    z, y, x = np.mgrid[:N, :N, :N]
    pore = (z ** 2 + (y - 30) ** 2 + (x - 30) ** 2) < 4 ** 2
    img = scan(pore, 0.75)
    found = at.adaptive_threshold(img, objects='darker', contrast=0.12,
                                  radius=5)
    # Measured: 0.77; none before the fix.
    assert found[:2][pore[:2]].mean() > 0.6


def test_nan_order_stop_and_errors(
        at: ModuleType, grains: tuple[np.ndarray, np.ndarray]) -> None:
    img = np.asfortranarray(grains[0])
    img[0, 0, 0] = img[N // 2, N // 2, N // 2] = np.nan
    seen: list[float] = []
    out = at.adaptive_threshold(img, progress=seen.append)
    assert out.dtype == np.uint8 and out.flags.f_contiguous
    assert out[0, 0, 0] == 0 and out[N // 2, N // 2, N // 2] == 0
    # A missing value changes nothing around it.
    clean = at.adaptive_threshold(np.asfortranarray(grains[0]))
    out[0, 0, 0] = clean[0, 0, 0]
    out[N // 2, N // 2, N // 2] = clean[N // 2, N // 2, N // 2]
    assert (out != clean).sum() < 10
    assert seen[-1] == 1.0
    assert at.adaptive_threshold(img, should_stop=lambda: True) is None
    assert not at.adaptive_threshold(np.full((4, 5, 6), np.nan)).any()
    for bad in ({'method': 'sauvola'}, {'objects': 'both'},
                {'radius': 0.0}, {'air': 'some'}):
        with pytest.raises(ValueError):
            at.adaptive_threshold(img, **bad)


def test_operator(at: ModuleType,
                  grains: tuple[np.ndarray, np.ndarray]) -> None:
    img = grains[0]
    ds = Dataset({'scalars': np.asfortranarray(img)})
    op = load_operator_class(at)
    out = op.transform(ds, method='niblack', k=2.0, radius=6.0)
    np.testing.assert_array_equal(
        out['label_map'].active_scalars,
        at.adaptive_threshold(img, method='niblack', k=2.0, radius=6.0))
    np.testing.assert_array_equal(ds.active_scalars, img)  # left alone
    with pytest.raises(RuntimeError, match='method'):
        op.transform(ds, method='otsu')
    op._operator_wrapper._canceled = True
    assert op.transform(ds) is None
