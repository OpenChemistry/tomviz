###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Cone-beam backprojection and forward projection on any GPU through
WebGPU (wgpu-py).

WebGPU runs on Vulkan, Metal and DirectX 12, so this works on NVIDIA, AMD,
Intel and Apple GPUs alike. It also runs on software drivers such as Mesa's
lavapipe or Windows' WARP, which compile the shader to vectorized code on
every CPU core and are still much faster than the numpy code.

Forward projection computes what forward_cpu.forward_project does, in
float32, with the volume uploaded in slabs of z slices; each ray sums the
samples whose z falls in the slab.

Backprojection computes what backproject_cpu.backproject does. The volume
goes through the GPU in slabs of z slices; for each slab the projections
are uploaded in batches holding only the detector rows the slab projects
onto. So large volumes fit on small GPUs, and each dispatch stays short:
some drivers (Windows in particular) reset the GPU when one runs for more
than about two seconds.

wgpu is optional: choose_backprojector() and choose_forward_projector()
fall back to the CPU code when it is not installed or no device works.
"""

import os
import time
from collections.abc import Callable
from typing import Any

import numpy as np

from . import backproject_cpu, forward_cpu
from .geometry import ConeGeometry, VolumeGeometry

SHADER = """
struct Params {
    nx: u32, ny: u32, nz: u32, n_proj: u32,
    n_u: u32, n_rows: u32, pad0: u32, pad1: u32,
}

@group(0) @binding(0) var<storage, read> proj: array<f32>;
// Three rows per projection, mapping (ix, iy, iz, 1) of this slab's voxel
// indices to homogeneous detector coordinates (u, v - first row, depth).
@group(0) @binding(1) var<storage, read> mats: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read_write> vol: array<f32>;
@group(0) @binding(3) var<uniform> params: Params;

fn sample(k: u32, u: f32, v: f32) -> f32 {
    let fu = floor(u);
    let fv = floor(v);
    let au = u - fu;
    let av = v - fv;
    let u0 = i32(fu);
    let v0 = i32(fv);
    let nu = i32(params.n_u);
    let nr = i32(params.n_rows);
    let base = k * params.n_u * params.n_rows;
    var acc = 0.0;
    for (var dv = 0; dv < 2; dv++) {
        let vi = v0 + dv;
        if (vi < 0 || vi >= nr) { continue; }
        let wv = select(1.0 - av, av, dv == 1);
        for (var du = 0; du < 2; du++) {
            let ui = u0 + du;
            if (ui < 0 || ui >= nu) { continue; }
            let wu = select(1.0 - au, au, du == 1);
            acc += proj[base + u32(vi) * params.n_u + u32(ui)] * wu * wv;
        }
    }
    return acc;
}

@compute @workgroup_size(8, 8, 4)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
    if (gid.x >= params.nx || gid.y >= params.ny || gid.z >= params.nz) {
        return;
    }
    let p = vec4<f32>(f32(gid.x), f32(gid.y), f32(gid.z), 1.0);
    var acc = 0.0;
    for (var k = 0u; k < params.n_proj; k++) {
        let h_u = dot(mats[3u * k], p);
        let h_v = dot(mats[3u * k + 1u], p);
        let inv = 1.0 / dot(mats[3u * k + 2u], p);
        acc += sample(k, h_u * inv, h_v * inv) * inv * inv;
    }
    let idx = (gid.z * params.ny + gid.y) * params.nx + gid.x;
    vol[idx] += acc;
}
"""

FORWARD_SHADER = """
struct Params {
    n_u: u32, n_v: u32, n_proj: u32, nx: u32,
    ny: u32, nz: u32, z_first: i32, nzb: i32,
    own0: i32, own1: i32, v_first: u32, pad1: u32,
    sx: f32, sy: f32, sz: f32, pad2: f32,
}

@group(0) @binding(0) var<storage, read> vol: array<f32>;
// Six rows per projection, in voxel index coordinates: ray origin o0, o_u,
// o_v and direction d0, d_u, d_v; origin = o0 + iu o_u + iv o_v, etc.
@group(0) @binding(1) var<storage, read> rays: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read_write> out: array<f32>;
@group(0) @binding(3) var<uniform> params: Params;

// One axis of the uploaded slab: flat-index stride, number of slices in
// the buffer, and the global index of its first slice.
struct Axis { stride: i32, size: i32, first: i32, }

fn axis(i: u32) -> Axis {
    let nx = i32(params.nx);
    if (i == 0u) { return Axis(1, nx, 0); }
    if (i == 1u) { return Axis(nx, i32(params.ny), 0); }
    return Axis(nx * i32(params.ny), params.nzb, params.z_first);
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
    if (gid.x >= params.n_u || gid.y >= params.n_v ||
        gid.z >= params.n_proj) {
        return;
    }
    let fu = f32(gid.x);
    let fv = f32(gid.y + params.v_first);
    let r = 6u * gid.z;
    let o = (rays[r] + fu * rays[r + 1u] + fv * rays[r + 2u]).xyz;
    let d = (rays[r + 3u] + fu * rays[r + 4u] + fv * rays[r + 5u]).xyz;
    let ad = abs(d);
    // Dominant axis a and the other two axes b < c. When a is x or y, c
    // is z.
    var a = 0u; var b = 1u; var c = 2u;
    var oa = o.x; var ob = o.y; var oc = o.z;
    var da = d.x; var db = d.y; var dc = d.z;
    var na = i32(params.nx);
    if (ad.y > ad.x && ad.y >= ad.z) {
        a = 1u; b = 0u;
        oa = o.y; ob = o.x; da = d.y; db = d.x; na = i32(params.ny);
    } else if (ad.z > ad.x && ad.z > ad.y) {
        a = 2u; b = 0u; c = 1u;
        oa = o.z; ob = o.x; oc = o.y; da = d.z; db = d.x; dc = d.y;
        na = i32(params.nz);
    }
    let A = axis(a);
    let B = axis(b);
    let C = axis(c);
    var p_lo = 0;
    var p_hi = na - 1;
    if (a == 2u) {
        p_lo = max(p_lo, params.own0);
        p_hi = min(p_hi, params.own1 - 1);
    } else {
        // Only planes where the ray's z lies in this slab's own range.
        let rz = dc / da;
        if (abs(rz) > 1e-9) {
            let pa = oa + (f32(params.own0) - oc) / rz;
            let pb = oa + (f32(params.own1) - oc) / rz;
            // Clamp in float before converting: for a ray almost parallel
            // to the slab, pa and pb can exceed the i32 range, and drivers
            // differ in how they convert that (RADV saturates, so the + 1
            // wrapped and the ray was dropped). The per-sample ownership
            // test below keeps the result exact either way.
            let lim = f32(na);
            p_lo = max(p_lo, i32(clamp(floor(min(pa, pb)) - 1.0, -1.0, lim)));
            p_hi = min(p_hi, i32(clamp(ceil(max(pa, pb)) + 1.0, -1.0, lim)));
        }
    }
    var acc = 0.0;
    for (var p = p_lo; p <= p_hi; p++) {
        let t = (f32(p) - oa) / da;
        let qb = ob + t * db;
        let qc = oc + t * dc;
        let fb = floor(qb);
        let fc = floor(qc);
        let c0 = i32(fc);
        if (a != 2u) {
            // Each sample belongs to the slab holding floor(z).
            if (c0 < params.own0 || c0 >= params.own1) { continue; }
        }
        let wb1 = qb - fb;
        let wc1 = qc - fc;
        // Indices into the uploaded slab; p is always inside it.
        let b0 = i32(fb) - B.first;
        let cl = c0 - C.first;
        let base = (p - A.first) * A.stride;
        for (var i = 0; i < 2; i++) {
            let wb = select(1.0 - wb1, wb1, i == 1);
            let bi = b0 + i;
            if (wb == 0.0 || bi < 0 || bi >= B.size) { continue; }
            for (var j = 0; j < 2; j++) {
                let wc = select(1.0 - wc1, wc1, j == 1);
                let ci = cl + j;
                if (wc == 0.0 || ci < 0 || ci >= C.size) { continue; }
                acc += vol[base + bi * B.stride + ci * C.stride] * wb * wc;
            }
        }
    }
    let scale = vec3<f32>(params.sx, params.sy, params.sz);
    let step = length(d * scale) / abs(da);
    out[(gid.z * params.n_v + gid.y) * params.n_u + gid.x] = acc * step;
}
"""

# Voxel updates one dispatch may do, to stay well under the GPU watchdog of
# some drivers even on slow GPUs.
MAX_UPDATES_PER_DISPATCH = 1 << 29

ADAPTER_TYPES = {'discrete': 'DiscreteGPU', 'integrated': 'IntegratedGPU',
                 'cpu': 'CPU'}


def candidate_adapters(wgpu):
    """The devices to try: discrete GPUs, then integrated ones, then
    software drivers. The environment variable TOMVIZ_WGPU_ADAPTER can
    pick one instead: part of its name, or 'discrete', 'integrated' or
    'cpu'."""
    # OpenGL has no compute shaders
    adapters = [a for a in wgpu.gpu.enumerate_adapters_sync()
                if a.info['backend_type'] != 'OpenGL']
    want = os.environ.get('TOMVIZ_WGPU_ADAPTER', '').strip().lower()
    if want:
        for a in adapters:
            if (ADAPTER_TYPES.get(want) == a.info['adapter_type'] or
                    want in a.info['device'].lower()):
                return [a]
        names = ', '.join(a.info['device'] for a in adapters) or 'none'
        raise RuntimeError(f'no WebGPU device matches TOMVIZ_WGPU_ADAPTER='
                           f'{want!r} (found: {names})')
    if not adapters:
        raise RuntimeError('no WebGPU device found')
    rank = {'DiscreteGPU': 0, 'IntegratedGPU': 1, 'CPU': 3}
    return sorted(adapters,
                  key=lambda a: rank.get(a.info['adapter_type'], 2))


class WebGPUBackprojector:
    """Backprojection on one WebGPU device."""

    def __init__(self, adapter: Any) -> None:
        """adapter: a wgpu.GPUAdapter (wgpu is imported only here, as it
        is optional)."""
        import wgpu
        self.wgpu = wgpu
        limits = adapter.limits
        self.device = adapter.request_device_sync(required_limits={
            'max-storage-buffer-binding-size':
                limits['max-storage-buffer-binding-size'],
            'max-buffer-size': limits['max-buffer-size'],
        })
        limits = self.device.limits
        # Stay well below the limits; some drivers struggle near them.
        self.max_binding = int(min(limits['max-storage-buffer-binding-size'],
                                   limits['max-buffer-size'], 1 << 30)) // 2
        self.max_groups = int(limits['max-compute-workgroups-per-dimension'])
        module = self.device.create_shader_module(code=SHADER)
        self.pipeline = self.device.create_compute_pipeline(
            layout='auto', compute={'module': module, 'entry_point': 'main'})
        # Made and checked when first needed (check_forward), so that a
        # problem with it never keeps backprojection off this device.
        self.forward_pipeline = None
        self._forward_error = None
        # Reading this tiny buffer back waits for all submitted work.
        self._fence = self.device.create_buffer(
            size=4, usage=wgpu.BufferUsage.COPY_SRC)
        info = adapter.info
        self.device_name = f"{info['device']} ({info['backend_type']})"
        kind = ('software, on the CPU' if info['adapter_type'] == 'CPU'
                else info['backend_type'])
        self.description = f"GPU: {info['device']} ({kind})"

    def backproject(self, filtered, geom, vol_geom, threads=None, slab=None,
                    progress=None, should_stop=None):
        """Same arguments and result as backproject_cpu.backproject;
        threads is not used. slab: z slices per pass (default: as many as
        fit in one GPU buffer)."""
        should_stop = should_stop or (lambda: False)
        expected = (geom.n_angles, geom.n_v, geom.n_u)
        if np.shape(filtered) != expected:
            raise ValueError(f'The projections must have shape {expected} '
                             '(angles, detector rows, detector columns), '
                             f'not {np.shape(filtered)}')
        filtered = np.ascontiguousarray(filtered, dtype=np.float32)
        n_angles, n_v, n_u = filtered.shape
        nz, ny, nx = vol_geom.shape
        P = geom.projection_matrices()
        backproject_cpu.check_in_front_of_source(
            P, vol_geom.slab_corners(0, nz))

        plane = ny * nx
        if plane * 4 > self.max_binding:
            raise RuntimeError(f'A single {ny} x {nx} slice is too large '
                               'for this GPU')
        if slab is None:
            slab = max(1, self.max_binding // (4 * plane))
        elif slab < 1:
            raise ValueError('slab must be at least 1')
        slab = min(nz, slab)

        dz, dy, dx = vol_geom.voxel_size
        x0, y0 = vol_geom.x_coords()[0], vol_geom.y_coords()[0]
        z = vol_geom.z_coords()
        vol = np.zeros(vol_geom.shape, dtype=np.float32)
        for s0 in range(0, nz, slab):
            s1 = min(nz, s0 + slab)
            nzs = s1 - s0
            # Voxel (ix, iy, iz) of this slab to world (x, y, z, 1)
            G = np.array([[dx, 0, 0, x0], [0, dy, 0, y0],
                          [0, 0, dz, z[s0]], [0, 0, 0, 1.0]])
            M = P @ G
            # The detector rows each projection of this slab can reach
            h = np.einsum('kij,cj->kci', P, np.concatenate(
                [vol_geom.slab_corners(s0, s1), np.ones((8, 1))], axis=1))
            v = h[:, :, 1] / h[:, :, 2]
            v_lo = np.clip(np.floor(v.min(1)) - 1, 0, n_v).astype(int)
            v_hi = np.clip(np.ceil(v.max(1)) + 2, 0, n_v).astype(int)

            # WebGPU fills new buffers with zeros
            vol_buf = self.device.create_buffer(
                size=nzs * plane * 4, usage=self.wgpu.BufferUsage.STORAGE |
                self.wgpu.BufferUsage.COPY_SRC)
            max_batch = max(1, MAX_UPDATES_PER_DISPATCH // (nzs * plane))
            k = 0
            while k < n_angles:
                if should_stop():
                    return None
                # Grow the batch while its rows fit in one buffer
                r0, r1, k1 = v_lo[k], v_hi[k], k + 1
                while k1 < n_angles and k1 - k < max_batch:
                    nr0, nr1 = min(r0, v_lo[k1]), max(r1, v_hi[k1])
                    if (k1 + 1 - k) * (nr1 - nr0) * n_u * 4 > \
                            self.max_binding:
                        break
                    r0, r1, k1 = nr0, nr1, k1 + 1
                if r1 > r0:
                    self._dispatch(filtered[k:k1, r0:r1], M[k:k1], r0,
                                   vol_buf, nx, ny, nzs, n_u)
                k = k1
                # Wait, so that cancel stays responsive
                self.device.queue.read_buffer(self._fence)
                if progress is not None:
                    progress(s0 + nzs * k / n_angles, nz)
            data = self.device.queue.read_buffer(vol_buf)
            vol[s0:s1] = np.frombuffer(data, dtype=np.float32).reshape(
                nzs, ny, nx)
            vol_buf.destroy()
        return vol

    def _dispatch(self, rows, M, r0, vol_buf, nx, ny, nzs, n_u):
        wgpu = self.wgpu
        n_proj, n_rows, _ = rows.shape
        mats = M.copy()
        # Shift v so that it indexes the uploaded rows: v' = v - r0
        mats[:, 1, :] -= r0 * mats[:, 2, :]
        params = np.array([nx, ny, nzs, n_proj, n_u, n_rows, 0, 0],
                          dtype=np.uint32)
        buffers = [
            self.device.create_buffer_with_data(
                data=np.ascontiguousarray(rows),
                usage=wgpu.BufferUsage.STORAGE),
            self.device.create_buffer_with_data(
                data=np.ascontiguousarray(mats, dtype=np.float32),
                usage=wgpu.BufferUsage.STORAGE),
            vol_buf,
            self.device.create_buffer_with_data(
                data=params, usage=wgpu.BufferUsage.UNIFORM),
        ]
        bind = self.device.create_bind_group(
            layout=self.pipeline.get_bind_group_layout(0),
            entries=[{'binding': i, 'resource': {'buffer': b}}
                     for i, b in enumerate(buffers)])
        encoder = self.device.create_command_encoder()
        compute = encoder.begin_compute_pass()
        compute.set_pipeline(self.pipeline)
        compute.set_bind_group(0, bind)
        compute.dispatch_workgroups(-(-nx // 8), -(-ny // 8), -(-nzs // 4))
        compute.end()
        self.device.queue.submit([encoder.finish()])
        for b in buffers:
            if b is not vol_buf:
                b.destroy()

    def check_forward(self) -> None:
        """Make the forward projection pipeline and compare it with the
        CPU code on a tiny problem, once per device. Raises RuntimeError
        with the reason if it cannot be used, then and on later calls."""
        if self._forward_error is not None:
            raise RuntimeError(self._forward_error)
        if self.forward_pipeline is not None:
            return
        try:
            module = self.device.create_shader_module(code=FORWARD_SHADER)
            self.forward_pipeline = self.device.create_compute_pipeline(
                layout='auto',
                compute={'module': module, 'entry_point': 'main'})
            # Two slabs, and a tall detector close to the source, so that
            # rays run mostly along x, y and z in turn.
            g = ConeGeometry.circular(np.arange(0, 360, 30), 6, 12, 0.5,
                                      0.5, 12, 60)
            vg = VolumeGeometry((8, 7, 6), 0.4)
            v = np.random.default_rng(1).random(vg.shape, dtype=np.float32)
            ref = forward_cpu.forward_project(v, g, vg, threads=1)
            got = self._forward(v, g, vg, slab=4)
            if not np.allclose(got, ref, rtol=1e-4,
                               atol=1e-4 * abs(ref).max()):
                raise RuntimeError(
                    'the GPU gave wrong forward projections in a self-test '
                    f'(largest error {abs(got - ref).max():.3g})')
        except Exception as e:
            self.forward_pipeline = None
            self._forward_error = str(e) or type(e).__name__
            raise RuntimeError(self._forward_error) from e

    def forward_project(
            self, volume: np.ndarray, geom: ConeGeometry,
            vol_geom: VolumeGeometry, threads: int | None = None,
            progress: Callable[[float, int], None] | None = None,
            should_stop: Callable[[], bool] | None = None,
            slab: int | None = None) -> np.ndarray | None:
        """Same arguments and result as forward_cpu.forward_project;
        threads is not used. slab: z slices per pass (default: as many as
        fit in one GPU buffer). Each pass uploads one more slice, for the
        interpolation between slabs."""
        self.check_forward()
        return self._forward(volume, geom, vol_geom, progress, should_stop,
                             slab)

    def _forward(self, volume: np.ndarray, geom: ConeGeometry,
                 vol_geom: VolumeGeometry,
                 progress: Callable[[float, int], None] | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 slab: int | None = None) -> np.ndarray | None:
        wgpu = self.wgpu
        should_stop = should_stop or (lambda: False)
        if np.shape(volume) != vol_geom.shape:
            raise ValueError(f'Volume shape {np.shape(volume)} does not '
                             f'match {vol_geom.shape}')
        vol = np.ascontiguousarray(volume, dtype=np.float32)
        nz, ny, nx = vol.shape
        backproject_cpu.check_in_front_of_source(
            geom.projection_matrices(), vol_geom.slab_corners(0, nz))
        n, n_v, n_u = geom.n_angles, geom.n_v, geom.n_u
        rays, scale = forward_cpu.index_space_rays(geom, vol_geom)
        o0, o_u, o_v, d0, d_u, d_v = rays
        # Start each ray near the volume instead of at the source, in
        # float64, so that float32 keeps its precision when the source is
        # far away in voxels. The lines stay the same, and origins stay
        # linear in the pixel indices.
        mid = (np.array([nx, ny, nz]) - 1) / 2
        cu, cv = (n_u - 1) / 2, (n_v - 1) / 2
        oc = o0 + cu * o_u + cv * o_v
        dc = d0 + cu * d_u + cv * d_v
        t = (np.einsum('ij,ij->i', mid - oc, dc) /
             np.einsum('ij,ij->i', dc, dc))[:, None]
        rays = (o0 + t * d0, o_u + t * d_u, o_v + t * d_v, d0, d_u, d_v)
        rays = np.stack(rays, axis=1)  # (n, 6, 3), padded to vec4
        rays = np.concatenate([rays, np.zeros((n, 6, 1))], axis=2)
        rays = rays.astype(np.float32)

        plane = ny * nx
        per_proj = n_u * n_v
        if 2 * plane * 4 > self.max_binding:
            raise RuntimeError(f'A single {ny} x {nx} slice is too large '
                               'for this GPU')
        if per_proj * 4 > self.max_binding:
            raise RuntimeError('A single projection is too large for this '
                               'GPU')
        if slab is None:
            slab = self.max_binding // (4 * plane) - 1
        elif slab < 1:
            raise ValueError('slab must be at least 1')
        slab = max(1, min(slab, nz, self.max_binding // (4 * plane) - 1))
        # Each ray takes up to max(nx, ny, nz) steps. Per dispatch: whole
        # projections when one fits the watchdog budget, else detector rows.
        steps = per_proj * max(nx, ny, nz)
        batch = max(1, min(n, MAX_UPDATES_PER_DISPATCH // steps,
                           self.max_binding // (4 * per_proj),
                           self.max_groups))
        rows = n_v if steps <= MAX_UPDATES_PER_DISPATCH else max(
            1, MAX_UPDATES_PER_DISPATCH // (n_u * max(nx, ny, nz)))

        out = np.zeros((n, n_v, n_u), dtype=np.float32)
        slabs = range(0, nz, slab)
        done = 0
        for s0 in slabs:
            s1 = min(nz, s0 + slab)
            b1 = min(nz, s1 + 1)
            vol_buf = self.device.create_buffer_with_data(
                data=np.ascontiguousarray(vol[s0:b1]),
                usage=wgpu.BufferUsage.STORAGE)
            # The first slab also owns samples between slice -1 and 0.
            own0 = -1 if s0 == 0 else s0
            try:
                for k0 in range(0, n, batch):
                    if should_stop():
                        return None
                    k1 = min(n, k0 + batch)
                    for v0 in range(0, n_v, rows):
                        v1 = min(n_v, v0 + rows)
                        out[k0:k1, v0:v1] += self._forward_dispatch(
                            vol_buf, rays[k0:k1], (nx, ny, nz), scale,
                            (s0, b1 - s0, own0, s1, v0), n_u, v1 - v0)
                    done += k1 - k0
                    if progress is not None:
                        # In projections, as the CPU code reports them.
                        progress(done / len(slabs), n)
            finally:
                vol_buf.destroy()
        return out

    def _forward_dispatch(self, vol_buf: Any, rays: np.ndarray,
                          shape: tuple[int, int, int], scale: np.ndarray,
                          slab: tuple[int, int, int, int, int], n_u: int,
                          n_v: int) -> np.ndarray:
        """Rows slab[4] to slab[4] + n_v of projections rays."""
        wgpu = self.wgpu
        k = len(rays)
        params = np.zeros(16, dtype=np.uint32)
        params[:6] = [n_u, n_v, k, *shape]
        params[6:11] = np.array(slab, dtype=np.int32).view(np.uint32)
        params[12:15] = np.array(scale, dtype=np.float32).view(np.uint32)
        out_buf = self.device.create_buffer(
            size=k * n_u * n_v * 4,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        buffers = [
            vol_buf,
            self.device.create_buffer_with_data(
                data=np.ascontiguousarray(rays),
                usage=wgpu.BufferUsage.STORAGE),
            out_buf,
            self.device.create_buffer_with_data(
                data=params, usage=wgpu.BufferUsage.UNIFORM),
        ]
        bind = self.device.create_bind_group(
            layout=self.forward_pipeline.get_bind_group_layout(0),
            entries=[{'binding': i, 'resource': {'buffer': b}}
                     for i, b in enumerate(buffers)])
        encoder = self.device.create_command_encoder()
        compute = encoder.begin_compute_pass()
        compute.set_pipeline(self.forward_pipeline)
        compute.set_bind_group(0, bind)
        compute.dispatch_workgroups(-(-n_u // 8), -(-n_v // 8), k)
        compute.end()
        self.device.queue.submit([encoder.finish()])
        data = self.device.queue.read_buffer(out_buf)
        for b in buffers[1:]:
            b.destroy()
        return np.frombuffer(data, dtype=np.float32).reshape(k, n_v, n_u)

    def timing(self):
        """Seconds for a 64^3 backprojection from 90 projections: large
        enough that the order of devices holds for real volumes (measured
        up to 512^3), small enough to take well under a second."""
        from .geometry import ConeGeometry, VolumeGeometry
        g = ConeGeometry.circular(np.arange(0, 360, 4.0), 500, 1000, 1.0,
                                  1.0, 64, 64)
        vg = VolumeGeometry((64, 64, 64), 0.5)
        f = np.ones((g.n_angles, 64, 64), dtype=np.float32)
        start = time.perf_counter()
        self.backproject(f, g, vg)
        return time.perf_counter() - start

    def self_test(self):
        """Backproject a tiny problem and compare with the CPU code, so a
        broken driver is never used for real data."""
        from .geometry import ConeGeometry, VolumeGeometry
        g = ConeGeometry.circular(np.arange(0, 360, 30), 50, 100, 1.0, 1.0,
                                  12, 10, offset_u=0.7)
        vg = VolumeGeometry((6, 7, 8), 0.4)
        f = np.random.default_rng(0).random((g.n_angles, 10, 12),
                                            dtype=np.float32)
        ref = backproject_cpu.backproject(f, g, vg, threads=1)
        got = self.backproject(f, g, vg, slab=4)
        if not np.allclose(got, ref, rtol=1e-4, atol=1e-4 * abs(ref).max()):
            raise RuntimeError('the GPU gave wrong results in a self-test '
                               f'(largest error {abs(got - ref).max():.3g})')


_backprojector = None


def gpu_backprojector():
    """The WebGPU backprojector, made when first needed and kept until
    forget_gpu(). With several devices, each must pass the self-test and
    the fastest at a small backprojection is chosen. Raises RuntimeError
    with the reason if no device works. Failures are not remembered: the
    next reconstruction tries again, in case the GPU was only busy or wgpu
    was installed since. A driver that hangs or crashes while being tried
    can be avoided by naming the device to use in TOMVIZ_WGPU_ADAPTER (see
    candidate_adapters)."""
    global _backprojector
    if _backprojector is None:
        try:
            import wgpu
        except ImportError:
            raise RuntimeError('the wgpu package is not installed')
        try:
            adapters = candidate_adapters(wgpu)
        except Exception as e:
            raise RuntimeError(str(e) or type(e).__name__) from e
        working, failures = [], []
        for adapter in adapters:
            try:
                backprojector = WebGPUBackprojector(adapter)
                backprojector.self_test()
                # The best of two: the first run is up to twice as slow
                seconds = (min(backprojector.timing(), backprojector.timing())
                           if len(adapters) > 1 else 0)
            except Exception as e:
                failures.append(f"{adapter.info['device']}: "
                                f"{str(e) or type(e).__name__}")
                continue
            working.append((seconds, backprojector))
        if not working:
            raise RuntimeError('; '.join(failures))
        seconds, best = min(working, key=lambda w: w[0])
        if len(working) > 1:
            best.description += ', the fastest of ' + ', '.join(
                f'{b.device_name} {1000 * t:.0f} ms' for t, b in working)
        if failures:
            best.description += f" (not used: {'; '.join(failures)})"
        _backprojector = best
    return _backprojector


def forget_gpu():
    """Drop the GPU backprojector, after it failed, so that the next
    reconstruction sets it up again."""
    global _backprojector
    _backprojector = None


def choose_backprojector(backend='auto'):
    """(backproject function, description) for backend 'cpu', 'gpu' or
    'auto'. 'gpu' raises RuntimeError if no GPU can be used; 'auto' then
    falls back to the CPU and says why."""
    if backend not in ('auto', 'cpu', 'gpu'):
        raise ValueError(f"Unknown backend {backend!r}; choose 'auto', "
                         "'cpu' or 'gpu'")
    if backend != 'cpu':
        try:
            gpu = gpu_backprojector()
            return gpu.backproject, gpu.description
        except RuntimeError as e:
            if backend == 'gpu':
                raise RuntimeError(f'No GPU available: {e}') from e
            return backproject_cpu.backproject, f'CPU ({e})'
    return backproject_cpu.backproject, 'CPU'


def choose_forward_projector(
        backend: str = 'auto') -> tuple[Callable[..., Any], str]:
    """(forward_project function, description), as choose_backprojector
    does for backprojection; the two share one GPU device, which must
    also pass check_forward()."""
    if backend not in ('auto', 'cpu', 'gpu'):
        raise ValueError(f"Unknown backend {backend!r}; choose 'auto', "
                         "'cpu' or 'gpu'")
    if backend != 'cpu':
        try:
            gpu = gpu_backprojector()
            gpu.check_forward()
            return gpu.forward_project, gpu.description
        except RuntimeError as e:
            if backend == 'gpu':
                raise RuntimeError(f'No GPU available: {e}') from e
            return forward_cpu.forward_project, f'CPU ({e})'
    return forward_cpu.forward_project, 'CPU'
