import numpy as np
import pytest

from tomviz_pipeline import PortData
from tomviz_pipeline.dataset import Dataset
from tomviz_pipeline.nodes.transforms.legacy_python import (
    LegacyPythonTransform,
)

from utils import OPERATOR_PATH


def _transform(**arguments):
    t = LegacyPythonTransform()
    t.deserialize({
        'description': (OPERATOR_PATH / 'FlatDarkCorrection.json').read_text(),
        'script': (OPERATOR_PATH / 'FlatDarkCorrection.py').read_text(),
        'arguments': arguments,
    })
    return t


def _ports(inputs, angles=None):
    ports = {}
    for port, arr in inputs.items():
        ds = Dataset({'ImageScalars': np.asfortranarray(arr)},
                     'ImageScalars')
        ds.spacing = (1.0, 1.0, 1.0)
        if port == 'volume' and angles is not None:
            ds.tilt_angles = angles
        ports[port] = PortData(ds, 'ImageData')
    return ports


def _run_raw(inputs, angles=None, **arguments):
    t = _transform(**arguments)
    return t, t.transform(_ports(inputs, angles))


def _run(inputs, **arguments):
    t, result = _run_raw(inputs, **arguments)
    return result[t.output_ports()[0].name].payload.active_scalars


def _scan(rng, nx=12, ny=10, n=5):
    """Line integrals p, a detector with uneven gain and offset, and the
    counts it records: I = dark + (flat - dark) * exp(-p)."""
    p = rng.uniform(0.0, 3.0, (nx, ny, n))
    dark = rng.uniform(90.0, 110.0, (nx, ny))
    flat = dark + rng.uniform(500.0, 2000.0, (nx, ny))
    counts = dark[..., None] + (flat - dark)[..., None] * np.exp(-p)
    return p, flat, dark, counts


def _inputs(counts, flat, dark):
    return {'volume': counts, 'flat': flat[..., None],
            'dark': dark[..., None]}


def test_flat_dark_gives_line_integrals() -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(0))
    out = _run(_inputs(counts, flat, dark))
    assert out.dtype == np.float32
    assert np.allclose(out, p, atol=1e-4)

    out = _run(_inputs(counts, flat, dark), line_integrals=False)
    assert np.allclose(out, np.exp(-p), atol=1e-5)


def test_flat_dark_on_detector_counts() -> None:
    # Integer counts as a detector delivers them
    p, flat, dark, counts = _scan(np.random.default_rng(1))
    flat, dark = np.round(flat), np.round(dark)
    counts = np.round(dark[..., None] + (flat - dark)[..., None] *
                      np.exp(-p))
    out = _run(_inputs(counts.astype(np.uint16), flat.astype(np.uint16),
                       dark.astype(np.uint16)))
    expected = -np.log((counts - dark[..., None]) / (flat - dark)[..., None])
    assert np.allclose(out, expected, atol=1e-4)


def test_flat_dark_averages_reference_stacks() -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(2))
    # Frames whose mean (not median) is the true reference
    d = np.random.default_rng(3).uniform(5.0, 20.0, flat.shape)
    flats = np.stack([flat - d, flat - d, flat + 2 * d], axis=2)
    darks = np.stack([dark - d / 4, dark - d / 4, dark - d / 4,
                      dark + 3 * d / 4], axis=2)
    out = _run({'volume': counts, 'flat': flats, 'dark': darks})
    assert np.allclose(out, p, atol=1e-4)


def test_flat_dark_takes_single_images_and_float64() -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(8))
    out = _run({'volume': counts, 'flat': flat, 'dark': dark})
    assert out.dtype == np.float32
    assert np.allclose(out, p, atol=1e-4)


def test_flat_dark_dead_and_starved_pixels_stay_finite() -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(4))
    # A dead reference pixel (flat not above dark) and a projection pixel
    # below the dark level
    flat[2, 3] = dark[2, 3]
    counts[5, 5, 1] = dark[5, 5] - 10.0
    out = _run(_inputs(counts, flat, dark), min_transmission=1e-3)
    assert np.all(np.isfinite(out))
    assert np.all(out[2, 3] == 0.0)
    assert out[5, 5, 1] == pytest.approx(-np.log(1e-3), rel=1e-5)
    keep = np.ones(out.shape, bool)
    keep[2, 3] = False
    keep[5, 5, 1] = False
    assert np.allclose(out[keep], p[keep], atol=1e-4)

    # As transmission, the dead pixel is fully transmitting and the
    # starved one is left as computed, below 0
    out = _run(_inputs(counts, flat, dark), line_integrals=False)
    assert np.all(out[2, 3] == 1.0)
    assert out[5, 5, 1] == pytest.approx(-10.0 / (flat - dark)[5, 5],
                                         rel=1e-5)


def test_flat_dark_keeps_angles_and_leaves_references_alone() -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(5))
    angles = np.linspace(0.0, 180.0, counts.shape[2], endpoint=False)
    t = _transform()
    ports = _ports(_inputs(counts, flat, dark), angles)
    result = t.transform(ports)
    assert np.array_equal(
        result[t.output_ports()[0].name].payload.tilt_angles, angles)
    # The reference datasets themselves, which the application passes
    # without copying
    assert np.array_equal(ports['flat'].payload.active_scalars[..., 0],
                          flat)
    assert np.array_equal(ports['dark'].payload.active_scalars[..., 0],
                          dark)


@pytest.mark.parametrize('which', ['flat', 'dark'])
def test_flat_dark_rejects_wrong_detector_size(caplog, which) -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(6))
    inputs = _inputs(counts, flat, dark)
    # A stack of transposed frames does not fit either
    inputs[which] = np.stack([flat.T, flat.T], axis=2)
    _, result = _run_raw(inputs)
    assert result == {}
    assert f'The {which} field has shape (10, 12, 2)' in caplog.text
    assert 'does not fit projections of 12 x 10 pixels' in caplog.text


def test_flat_dark_rejects_swapped_references(caplog) -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(9))
    _, result = _run_raw(_inputs(counts, dark, flat))
    assert result == {}
    assert 'are not swapped' in caplog.text

    # A reference that is wrong in most pixels is refused too, not turned
    # into zeros there
    caplog.clear()
    flat[:8] = dark[:8]
    _, result = _run_raw(_inputs(counts, flat, dark))
    assert result == {}
    assert 'in 67% of the pixels' in caplog.text


def test_flat_dark_rejects_zero_minimum_transmission(caplog) -> None:
    p, flat, dark, counts = _scan(np.random.default_rng(7))
    _, result = _run_raw(_inputs(counts, flat, dark), min_transmission=0.0)
    assert result == {}
    assert 'minimum transmission must be above 0' in caplog.text
