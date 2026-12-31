"""Tests for tomviz.projectors: cone-beam scan geometry and
backprojection. The projection matrices and the backprojector are checked
against rays traced independently of them."""

import contextlib
import time
import tracemalloc
from collections.abc import Callable

import numpy as np
import pytest

from tomviz.projectors import ConeGeometry, VolumeGeometry
from tomviz.projectors import backproject_cpu
from tomviz.projectors.backproject_cpu import backproject
from tomviz.projectors import forward_cpu
from tomviz.projectors.forward_cpu import forward_project

SOD, SDD = 200.0, 400.0
PITCH = 0.8
N_U, N_V = 72, 60
THREADS = 4


def circular(angles, **kw):
    args = dict(sod=SOD, sdd=SDD, pixel_u=PITCH, pixel_v=PITCH,
                n_u=N_U, n_v=N_V)
    args.update(kw)
    return ConeGeometry.circular(angles, **args)


def tilted_cone():
    """A skewed detector and a source orbit raised off the center plane."""
    g = ConeGeometry.circular(np.arange(0, 360, 30), 40, 80, 1.2, 1.2, 64,
                              56)
    vecs = np.concatenate([g.source + [0, 0, 6], g.det_center,
                           g.det_u + 0.2 * g.det_v, g.det_v], axis=1)
    return ConeGeometry.from_astra_vectors(vecs, 64, 56)


def slowed(module, name, monkeypatch, calls):
    """Make module.name take 20 ms per call and count its calls, so tests
    can see how much work still ran after a cancel or a failure."""
    original = getattr(module, name)

    def wrapper(*args, **kwargs):
        calls.append(1)
        time.sleep(0.02)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, name, wrapper)


# -- geometry -------------------------------------------------------------

def test_cone_projection_matrix_maps_points_onto_pixels():
    g = circular(np.arange(0, 360, 30), offset_u=3.5, offset_v=-2.0)
    P = g.projection_matrices()
    for k in range(g.n_angles):
        pix = g.pixel_positions(k)
        # A point between the source and a known pixel must project onto
        # that pixel, with depth weight 1 on the rotation axis.
        for (iv, iu) in [(0, 0), (10, 40), (N_V - 1, N_U - 1)]:
            pt = g.source[k] + 0.4 * (pix[iv, iu] - g.source[k])
            h = P[k] @ np.append(pt, 1.0)
            assert h[0] / h[2] == pytest.approx(iu, abs=1e-9)
            assert h[1] / h[2] == pytest.approx(iv, abs=1e-9)
        assert (P[k] @ [0, 0, 0, 1])[2] == pytest.approx(1.0)


def test_circular_geometry_distances_and_offsets():
    g = circular([0, 90, 200], offset_u=4.0, offset_v=-3.0)
    assert np.allclose(g.sod(), SOD)
    assert np.allclose(g.sdd(), SDD)
    pu, pv = g.principal_point()
    assert np.allclose(pu, (N_U - 1) / 2 + 4.0)
    assert np.allclose(pv, (N_V - 1) / 2 - 3.0)


def test_clockwise_mirrors_the_orbit():
    ccw = circular([30, 100])
    cw = circular([30, 100], clockwise=True)
    mirror = np.array([1.0, -1.0, 1.0])
    assert np.allclose(cw.source, ccw.source * mirror)
    assert np.allclose(cw.det_center, ccw.det_center * mirror)
    # The detector columns keep their direction relative to the motion,
    # so a point and its mirror image land on mirrored columns: the
    # reconstruction comes out mirrored.
    assert np.allclose(cw.det_u, -ccw.det_u * mirror)
    assert np.allclose(cw.angles(), -ccw.angles())
    pt = np.array([3.0, 5.0, 2.0, 1.0])
    h_ccw = ccw.projection_matrices() @ pt
    h_cw = cw.projection_matrices() @ (pt * np.append(mirror, 1.0))
    u_ccw, v_ccw = (h_ccw[:, :2] / h_ccw[:, 2:]).T
    u_cw, v_cw = (h_cw[:, :2] / h_cw[:, 2:]).T
    assert np.allclose(u_cw, (N_U - 1) - u_ccw)
    assert np.allclose(v_cw, v_ccw)


def test_geometry_checks():
    g = circular([0, 90])
    # An origin behind a source would flip the depth weights' sign
    vecs = np.concatenate([g.source, g.det_center, g.det_u, g.det_v], 1)
    # Source and detector moved together until the origin is behind both
    vecs[0, 0:6] -= np.tile(2 * g.source[0], 2)
    with pytest.raises(ValueError, match='in front of every source'):
        ConeGeometry.from_astra_vectors(vecs, N_U, N_V)
    with pytest.raises(ValueError, match='one angle per projection'):
        ConeGeometry(g.source, g.det_center, g.det_u, g.det_v, N_U, N_V,
                     nominal_angles=[0.0])
    # Geometries hold arrays, so they compare by identity
    assert g == g and g != circular([0, 90])


def test_astra_vectors_round_trip():
    g = circular(np.arange(0, 360, 45), offset_u=2.0)
    vecs = np.concatenate([g.source, g.det_center, g.det_u, g.det_v], 1)
    g2 = ConeGeometry.from_astra_vectors(vecs, N_U, N_V)
    assert np.allclose(g2.projection_matrices(), g.projection_matrices())
    assert np.allclose(g2.angles(), np.deg2rad(np.arange(0, 360, 45)))


@pytest.mark.parametrize('clockwise', [False, True])
def test_angles_follow_the_sources(clockwise):
    angles = np.arange(0, 360, 40.0)
    g = circular(angles, clockwise=clockwise)
    sign = -1 if clockwise else 1
    assert np.allclose(g.angles(), sign * np.deg2rad(angles))
    from_sources = np.arctan2(g.source[:, 1], g.source[:, 0])
    assert np.allclose(np.exp(1j * g.angles()), np.exp(1j * from_sources))


@pytest.mark.parametrize('kw', [
    dict(sod=0), dict(sod=500), dict(pixel_u=0), dict(n_u=0)])
def test_invalid_geometry_rejected(kw):
    with pytest.raises(ValueError):
        circular([0, 1], **kw)


def test_default_volume_uses_magnified_pitch():
    g = circular([0, 1])
    vg = g.default_volume()
    assert vg.voxel_size == pytest.approx((PITCH * SOD / SDD,) * 3)
    assert vg.shape == (N_V, N_U, N_U)


# -- backprojection -------------------------------------------------------

def _ray_hit(g, k, points):
    """Detector index coordinates (u, v) where the rays from the source of
    projection k through the points meet its detector, and the depth of
    the points along the central axis over the SOD: traced directly from
    the geometry's vectors, not with its projection matrices."""
    s, c, du, dv = g.source[k], g.det_center[k], g.det_u[k], g.det_v[k]
    n = np.cross(du, dv)
    d = points - s
    t = ((c - s) @ n) / (d @ n)
    rel = s + t[:, None] * d - c
    # Solve rel = a du + b dv in the detector plane
    a, b = np.linalg.lstsq(np.stack([du, dv], 1), rel.T, rcond=None)[0]
    axis = n / np.linalg.norm(n) * np.sign((c - s) @ n)
    depth = (d @ axis) / (-s @ axis)
    return a + (g.n_u - 1) / 2, b + (g.n_v - 1) / 2, depth


def test_backprojection_matches_traced_rays():
    # A projection that is linear in u and v is sampled exactly by
    # bilinear interpolation, so every voxel that projects onto the
    # detector in all views must get exactly sum_k f_k(u, v) / depth**2.
    g = tilted_cone()
    vg = VolumeGeometry((10, 12, 14), 0.7, center=(1.0, -0.5, 0.3))
    coef = np.random.default_rng(0).uniform(-1, 1, (g.n_angles, 3))
    iv, iu = np.mgrid[0:g.n_v, 0:g.n_u]
    proj = (coef[:, 0, None, None] + coef[:, 1, None, None] * iu +
            coef[:, 2, None, None] * iv).astype(np.float32)
    vol = backproject(proj, g, vg, threads=THREADS)

    Z, Y, X = np.meshgrid(vg.z_coords(), vg.y_coords(), vg.x_coords(),
                          indexing='ij')
    pts = np.stack([X, Y, Z], -1).reshape(-1, 3)
    expected = np.zeros(len(pts))
    inside = np.ones(len(pts), bool)
    for k in range(g.n_angles):
        u, v, depth = _ray_hit(g, k, pts)
        inside &= (u >= 0) & (u <= g.n_u - 1) & (v >= 0) & (v <= g.n_v - 1)
        expected += (coef[k, 0] + coef[k, 1] * u + coef[k, 2] * v) / depth**2
    assert inside.mean() > 0.9
    got = vol.reshape(-1)[inside]
    np.testing.assert_allclose(got, expected[inside], rtol=1e-4,
                               atol=1e-4 * abs(expected).max())


def _voxel_at(g, u, v):
    """A one-voxel volume on the rotation axis's plane of projection 0
    that projects onto detector index (u, v), and its depth weight."""
    pix = g.det_center[0] + (u - (g.n_u - 1) / 2) * g.det_u[0] + \
        (v - (g.n_v - 1) / 2) * g.det_v[0]
    # Where the ray to that point crosses the plane x = 0
    s = g.source[0]
    pt = s + (pix - s) * (-s[0] / (pix[0] - s[0]))
    h = g.projection_matrices()[0] @ np.append(pt, 1.0)
    return VolumeGeometry((1, 1, 1), 1.0, center=pt[::-1]), 1 / h[2] ** 2


@pytest.mark.parametrize('u, v, value', [
    # Off the detector: nothing, not the edge pixel's value
    (-3.0, 3.0, 0.0), (13.0, 3.0, 0.0), (5.0, 7.0, 0.0),
    # Within half a pixel outside the last column or row: the bilinear
    # weight of the edge pixel only
    (9.25, 3.0, 0.75), (-0.25, 3.0, 0.75), (5.0, 3.5, 0.5),
    # On the detector, up to its last column and row
    (8.5, 3.0, 1.0), (9.0, 3.0, 1.0), (5.0, 3.0, 1.0)])
def test_backprojection_at_the_detector_edges(u, v, value):
    g = ConeGeometry.circular([0.0], 50.0, 100.0, 1.0, 1.0, 10, 4)
    proj = np.ones((1, 4, 10), np.float32)
    vg, weight = _voxel_at(g, u, v)
    got = backproject(proj, g, vg, threads=1)[0, 0, 0]
    assert got == pytest.approx(value * weight, rel=1e-5, abs=1e-7)


def test_backprojection_checks_the_projection_shape():
    g = circular([0.0, 90.0])
    vg = VolumeGeometry((4, 4, 4), 1.0)
    for shape in [(2, N_U, N_V), (3, N_V, N_U), (1, N_V, N_U)]:
        with pytest.raises(ValueError, match='projections must have shape'):
            backproject(np.ones(shape, np.float32), g, vg, threads=1)


def test_backprojection_progress():
    g = circular(np.arange(0, 360, 20.0))
    vg = VolumeGeometry((24, 24, 24), 0.5)
    proj = np.ones((g.n_angles, N_V, N_U), np.float32)
    calls = []
    vol = backproject(proj, g, vg, threads=2, slab=5,
                      progress=lambda done, total: calls.append(
                          (done, total)))
    assert vol is not None
    # Slabs may finish in any order: progress counts finished slices
    done = [d for d, _ in calls]
    assert all(t == 24 for _, t in calls) and done[-1] == 24
    assert sorted(np.diff([0] + done)) == [4, 5, 5, 5, 5]


def test_backprojection_cancel_stops_the_work(monkeypatch):
    # Cancel after the first slab: the slabs still queued or running
    # stop at their next projection.
    g = circular(np.arange(0, 360, 20.0))
    vg = VolumeGeometry((24, 24, 24), 0.5)
    proj = np.ones((g.n_angles, N_V, N_U), np.float32)
    calls = []
    slowed(backproject_cpu, '_bilinear', monkeypatch, calls)
    progressed = []
    assert backproject(proj, g, vg, threads=2, slab=1,
                       progress=lambda d, t: progressed.append(d),
                       should_stop=lambda: bool(progressed)) is None
    assert len(calls) < 0.25 * 24 * g.n_angles


def test_backprojection_failure_stops_the_work(monkeypatch):
    g = circular(np.arange(0, 360, 20.0))
    vg = VolumeGeometry((24, 24, 24), 0.5)
    proj = np.ones((g.n_angles, N_V, N_U), np.float32)
    calls = []
    original = backproject_cpu._bilinear

    def failing(*args):
        calls.append(1)
        if len(calls) == 3:
            raise MemoryError('test')
        time.sleep(0.02)
        return original(*args)
    monkeypatch.setattr(backproject_cpu, '_bilinear', failing)
    with pytest.raises(MemoryError):
        backproject(proj, g, vg, threads=2, slab=1)
    assert len(calls) < 0.25 * 24 * g.n_angles


@pytest.mark.parametrize('block', [2 * 48 * 48 + 7, 5 * 48 + 3])
def test_backprojection_blocks_give_the_same_volume(monkeypatch, block):
    vg = VolumeGeometry((48, 48, 48), 0.5)
    g = circular(np.arange(0, 360, 20.0))
    proj = np.random.default_rng(5).random((g.n_angles, N_V, N_U),
                                           dtype=np.float32)
    ref = backproject(proj, g, vg, threads=THREADS)
    # Several slices per block, or a few rows of one slice.
    monkeypatch.setattr(backproject_cpu, 'BLOCK_VOXELS', block)
    got = backproject(proj, g, vg, threads=THREADS)
    np.testing.assert_array_equal(got, ref)


def test_backprojection_memory_per_thread_is_bounded(monkeypatch):
    monkeypatch.setattr(backproject_cpu, 'BLOCK_VOXELS', 2048)
    vg = VolumeGeometry((48, 48, 48), 0.5)
    g = circular(np.arange(0, 360, 60.0))
    proj = np.ones((g.n_angles, N_V, N_U), np.float32)
    tracemalloc.start()
    try:
        vol = backproject(proj, g, vg, threads=4)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # A slab of 12 slices here; without blocks each thread held about
    # 120 bytes per voxel of it (3.3 MB), with them per voxel of a block.
    # Each slab's own result (vol.nbytes / 4) is in flight too.
    assert peak - 2 * vol.nbytes < 4 * 2048 * 200


@pytest.mark.parametrize('shape, center_x, behind', [
    ((4, 60, 60), 0.0, True),     # reaches 30 past the axis
    ((4, 10, 10), 17.0, True),    # behind only because of its center
    ((4, 10, 10), 14.4, False)])  # reaches 19.4, just in front
def test_backprojection_volume_behind_the_source_is_rejected(
        shape, center_x, behind):
    # One projection with the source at x = 20. The volume center is
    # (z, y, x), so x is its last component.
    g = ConeGeometry.circular([0.0], 20, 40, 1.0, 1.0, 16, 8)
    proj = np.ones((1, 8, 16), dtype=np.float32)
    vg = VolumeGeometry(shape, 1.0, center=(0.0, 0.0, center_x))
    if behind:
        with pytest.raises(ValueError, match='behind the source'):
            backproject(proj, g, vg, threads=1)
    else:
        assert backproject(proj, g, vg, threads=1) is not None


# -- forward projection ---------------------------------------------------

def ball(vg: VolumeGeometry, center: np.ndarray, radius: float,
         ss: int = 4) -> np.ndarray:
    """A ball, supersampled ss times along each axis, as a volume."""
    off = ((np.arange(ss) + 0.5) / ss - 0.5)[:, None] * vg.voxel_size
    vol = np.zeros(vg.shape)
    for dz, dy, dx in np.stack(np.meshgrid(*off.T, indexing='ij'),
                               -1).reshape(-1, 3):
        z, y, x = np.meshgrid(vg.z_coords() + dz, vg.y_coords() + dy,
                              vg.x_coords() + dx, indexing='ij')
        vol += (np.linalg.norm(np.stack([x, y, z], -1) - center, axis=-1)
                < radius)
    return (vol / ss ** 3).astype(np.float32)


def chords(g: ConeGeometry, center: np.ndarray,
           radius: float | None = None,
           box: tuple[np.ndarray, np.ndarray] | None = None) -> np.ndarray:
    """Exact chord lengths along every ray through a ball (center,
    radius) or an axis-aligned box (lo, hi), in world (x, y, z)."""
    out = np.empty((g.n_angles, g.n_v, g.n_u))
    for k in range(g.n_angles):
        d = g.pixel_positions(k) - g.source[k]
        d /= np.linalg.norm(d, axis=-1, keepdims=True)
        if box is None:
            w = center - g.source[k]
            dist2 = w @ w - (d @ w) ** 2
            out[k] = 2 * np.sqrt(np.clip(radius ** 2 - dist2, 0, None))
            continue
        with np.errstate(divide='ignore', invalid='ignore'):
            t = (np.stack(box)[:, None, None] - g.source[k]) / d
        near = np.nanmax(np.minimum(t[0], t[1]), axis=-1)
        far = np.nanmin(np.maximum(t[0], t[1]), axis=-1)
        out[k] = np.clip(far - near, 0, None)
    return out


@pytest.mark.parametrize('shape', ['ball', 'box'])
@pytest.mark.parametrize('voxel', [0.5, (0.4, 0.5, 0.6)])
@pytest.mark.parametrize('make', [lambda: circular(np.arange(0, 360, 30.0)),
                                  tilted_cone])
def test_forward_projection_matches_exact_chords(
        make: Callable[[], ConeGeometry],
        voxel: float | tuple[float, float, float], shape: str) -> None:
    g = make()
    vg = VolumeGeometry((50, 40, 34), voxel, center=(0.7, -1.3, 0.9))
    if shape == 'ball':
        center = np.array([1.5, -2.0, 1.0])
        vol = ball(vg, center, 6.0)
        exact = chords(g, center, radius=6.0)
    else:
        # The whole box, so the outermost voxel planes count too.
        half = np.multiply(vg.shape, vg.voxel_size)[::-1] / 2
        center = np.array(vg.center[::-1])
        vol = np.ones(vg.shape, np.float32)
        exact = chords(g, center, box=(center - half, center + half))
    fp = forward_project(vol, g, vg, threads=THREADS)
    # Measured: totals within 0.1 %; long chords at most 0.5 % short on
    # average, 99 % of them within 3.7 % (rays grazing an edge are worst).
    assert fp.sum() == pytest.approx(exact.sum(), rel=0.003)
    m = exact > 0.5 * exact.max()
    rel = (fp - exact)[m] / exact[m]
    assert abs(rel.mean()) < 0.01 and np.percentile(abs(rel), 99) < 0.05


def test_forward_projection_threads_blocks_progress_and_cancel(
        monkeypatch: pytest.MonkeyPatch) -> None:
    g = circular(np.arange(0, 360, 45.0))
    vg = VolumeGeometry((16, 24, 24), 1.0)
    vol = ball(vg, np.zeros(3), 8.0, ss=1)
    one = forward_project(vol, g, vg, threads=1)
    monkeypatch.setattr(forward_cpu, 'BLOCK_PIXELS', 3 * g.n_u + 5)
    seen: list[tuple[int, int]] = []
    np.testing.assert_array_equal(
        forward_project(vol, g, vg, threads=THREADS,
                        progress=lambda done, n: seen.append((done, n))),
        one)
    assert seen[-1] == (g.n_angles, g.n_angles)
    assert forward_project(vol, g, vg, should_stop=lambda: True) is None
    with pytest.raises(ValueError):
        forward_project(vol[1:], g, vg)
    # The rays would also sum voxels behind the source.
    near = circular([0.0], sod=10.0, sdd=20.0)
    with pytest.raises(ValueError, match='behind the source'):
        forward_project(vol, near, vg)


@pytest.mark.parametrize('fail', [False, True])
def test_forward_projection_cancel_or_failure_stops_the_work(
        monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    g = circular(np.arange(0, 360, 20.0))
    vg = VolumeGeometry((24, 24, 24), 0.5)
    monkeypatch.setattr(forward_cpu, 'BLOCK_PIXELS', N_U)  # one row each
    calls: list[int] = []
    original = forward_cpu._project_rows

    def counted(*args: object) -> np.ndarray | None:
        calls.append(1)
        if fail and len(calls) == 3:
            raise MemoryError('test')
        time.sleep(0.02)
        return original(*args)
    monkeypatch.setattr(forward_cpu, '_project_rows', counted)
    vol = np.ones(vg.shape, np.float32)
    with pytest.raises(MemoryError) if fail else contextlib.nullcontext():
        assert forward_project(vol, g, vg, threads=2,
                               should_stop=lambda: not fail and
                               len(calls) >= 3) is None
    assert len(calls) < 0.25 * N_V * g.n_angles
