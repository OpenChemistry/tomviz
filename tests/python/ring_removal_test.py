from types import ModuleType

import numpy as np
import pytest

from utils import load_operator_class, load_operator_module

from tomviz_pipeline.dataset import LegacyDataset as Dataset


@pytest.fixture(scope='module')
def rings() -> ModuleType:
    return load_operator_module('RemoveRingArtifacts')


@pytest.fixture(scope='module')
def scan() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(angle, v, u) line integrals of a blob circling the axis, and the
    same with stripes (small gain errors) and two dead pixel columns."""
    rng = np.random.default_rng(0)
    n_a, n_v, n_u = 180, 4, 128
    t = np.deg2rad(2.0 * np.arange(n_a))[:, None, None]
    u = np.arange(n_u) - n_u / 2
    clean = (np.exp(-((u - 30 * np.cos(t)) / 8) ** 2) +
             0.5 * np.exp(-(u / 25) ** 2))
    clean = clean + rng.normal(0, 0.005, (n_a, n_v, n_u))
    offset = np.where(rng.random((n_v, n_u)) < 0.05,
                      rng.normal(0, 0.05, (n_v, n_u)), 0)
    dead = np.zeros((n_v, n_u), bool)
    dead[:, [40, 90]] = True
    bad = clean + offset
    bad[:, dead] = 0
    return clean.astype(np.float32), bad.astype(np.float32), dead


def rms(a: np.ndarray) -> float:
    return float(np.sqrt(np.mean(a ** 2)))


def test_removes_stripes_and_leaves_clean_data(
        rings: ModuleType,
        scan: tuple[np.ndarray, np.ndarray, np.ndarray]) -> None:
    clean, bad, dead = scan
    # Measured: 0.073 before, 0.0051 after, 0.0028 on clean data.
    assert rms(rings.remove_rings(bad) - clean) < 0.1 * rms(bad - clean)
    assert rms(rings.remove_rings(clean) - clean) < 0.005
    assert np.array_equal(rings.find_dead_pixels(bad), dead)
    assert not rings.find_dead_pixels(clean).any()


def test_sorting_over_angle(rings: ModuleType) -> None:
    # Every column holds the same values in a different angular order, so
    # only after sorting do neighbouring columns differ by their stripe.
    # Measured: 0.080 before, 0.029 after, 0.21 without the sort.
    t = np.deg2rad(2.0 * np.arange(180))[:, None, None]
    clean = np.cos(t + 0.7 * np.arange(128)).astype(np.float32)
    offset = np.where(np.random.default_rng(0).random(128) < 0.05, 0.3, 0)
    out = rings.remove_rings(clean + offset.astype(np.float32), dead=False)
    assert rms(out - clean) < 0.5 * rms(offset)


def test_threads_progress_cancel_and_nan(
        rings: ModuleType,
        scan: tuple[np.ndarray, np.ndarray, np.ndarray]) -> None:
    _, bad, _ = scan
    seen: list[float] = []
    np.testing.assert_array_equal(rings.remove_rings(bad, threads=1),
                                  rings.remove_rings(bad, threads=4,
                                                     progress=seen.append))
    assert seen[-1] == 1.0
    assert rings.remove_rings(bad, should_stop=lambda: True) is None
    with pytest.raises(ValueError, match='NaN'):
        rings.remove_rings(np.where(bad == bad.max(), np.nan, bad))


def test_operator(rings: ModuleType,
                  scan: tuple[np.ndarray, np.ndarray, np.ndarray]) -> None:
    # Tomviz tilt series are (x along the tilt axis, y across it, angle).
    _, bad, _ = scan
    ds = Dataset({'scalars': np.asfortranarray(np.moveaxis(bad, 0, 2))})
    ds.tilt_angles = 2.0 * np.arange(bad.shape[0])
    op = load_operator_class(rings)
    op._operator_wrapper._canceled = True
    op.transform(ds)
    np.testing.assert_array_equal(np.moveaxis(ds.active_scalars, 2, 0), bad)
    op._operator_wrapper._canceled = False
    op.transform(ds)
    np.testing.assert_array_equal(np.moveaxis(ds.active_scalars, 2, 0),
                                  rings.remove_rings(bad))
