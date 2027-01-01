"""Structure morphometry: volume fraction, surface density and
connectivity, as reported for bone, foams, lattices and scaffolds.

- BV/TV: the objects' share of the volume.
- BS: the objects' surface, by marching cubes (summed cell by cell),
  without the faces where the volume cuts them; BS/BV.
- The Euler characteristic chi of the objects (26-connected, with a
  6-connected background), and the objects' contribution delta chi to
  the Euler characteristic of what the volume was cut from (Odgaard and
  Gundersen, Bone 14:173, 1993). Connectivity is 1 - delta chi, and the
  connectivity density Conn.D is that over the volume. These follow
  BoneJ's Connectivity.
"""

import functools

import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset

COLUMNS = ['Total Volume', 'Object Volume', 'Volume Fraction',
           'Object Surface', 'Surface to Volume', 'Euler Characteristic',
           'Euler Contribution', 'Connectivity', 'Connectivity Density']
# Slices at a time for the surface
SLAB = 64


def _any(p: np.ndarray, axes: tuple[int, ...]) -> np.ndarray:
    """Whether any of the cells meeting at each grid element is set: p
    shifted by 0 and 1 along each of axes, ORed."""
    out = p
    for a in axes:
        lo = [slice(None)] * 3
        hi = [slice(None)] * 3
        lo[a] = slice(None, -1)
        hi[a] = slice(1, None)
        out = out[tuple(lo)] | out[tuple(hi)]
    return out


def euler(mask: np.ndarray) -> int:
    """The Euler characteristic of the union of the closed voxels of mask:
    vertices - edges + faces - voxels. That is the foreground's, with
    26-connected objects and a 6-connected background."""
    p = np.pad(np.asarray(mask, dtype=bool), 1)
    voxels = int(np.count_nonzero(p))
    faces = sum(int(np.count_nonzero(_any(p, (a,)))) for a in range(3))
    edges = 0
    for a in range(3):
        across = tuple(b for b in range(3) if b != a)
        edges += int(np.count_nonzero(_any(p, across)))
    vertices = int(np.count_nonzero(_any(p, (0, 1, 2))))
    return vertices - edges + faces - voxels


def edge_correction(mask: np.ndarray) -> float:
    """What BoneJ's Connectivity subtracts from the Euler characteristic
    for the parts of the objects on the faces (chi_2 / 2), edges
    (chi_1 / 4) and corners (chi_0 / 8) of the volume. Each count runs
    over the same voxels as BoneJ's loops, outside voxels being
    background."""
    m = np.asarray(mask, dtype=bool)
    p = np.pad(m, 1)
    w, h, d = m.shape

    def ends(n: int) -> np.ndarray:
        return np.unique([0, n - 1])

    def span(a: int, b: int) -> np.ndarray:
        return np.arange(a, b)

    def count(xr: np.ndarray, yr: np.ndarray, zr: np.ndarray,
              *shifts: tuple[int, int, int]) -> int:
        """Grid places (x, y, z) where any voxel (x + dx, y + dy, z + dz)
        for the shifts is set (default: the voxel itself)."""
        hit = np.zeros((len(xr), len(yr), len(zr)), dtype=bool)
        for dx, dy, dz in shifts or ((0, 0, 0),):
            hit |= p[np.ix_(xr + 1 + dx, yr + 1 + dy, zr + 1 + dz)]
        return int(np.count_nonzero(hit))

    xs, ys, zs = ends(w), ends(h), ends(d)
    f = count(xs, ys, zs)
    # Voxels on the 12 edges of the volume, corners excluded
    stack_edges = (count(span(1, w - 1), ys, zs) +
                   count(xs, span(1, h - 1), zs) +
                   count(xs, ys, span(1, d - 1)))
    # Voxels on the 6 faces, edges excluded
    stack_faces = (count(span(1, w - 1), span(1, h - 1), zs) +
                   count(span(1, w - 1), ys, span(1, d - 1)) +
                   count(xs, span(1, h - 1), span(1, d - 1)))
    # Grid points on the faces next to an object voxel, each once
    a = (count(span(0, w + 1), span(0, h + 1), zs,
               (0, 0, 0), (0, -1, 0), (-1, -1, 0), (-1, 0, 0)) +
         count(xs, span(0, h + 1), span(1, d),
               (0, 0, 0), (0, -1, 0), (0, -1, -1), (0, 0, -1)) +
         count(span(1, w), ys, span(1, d),
               (0, 0, 0), (0, 0, -1), (-1, 0, -1), (-1, 0, 0)))
    # Voxel edges on the faces next to an object voxel, each once
    b = (count(span(0, w + 1), span(0, h + 1), zs, (0, 0, 0), (0, -1, 0)) +
         count(span(0, w + 1), span(0, h + 1), zs, (0, 0, 0), (-1, 0, 0)) +
         count(span(0, w), ys, span(1, d), (0, 0, 0), (0, 0, -1)) +
         count(span(0, w + 1), ys, span(0, d), (0, 0, 0), (-1, 0, 0)) +
         count(xs, span(0, h), span(1, d), (0, 0, 0), (0, 0, -1)) +
         count(xs, span(1, h), span(0, d), (0, 0, 0), (0, -1, 0)))
    # Grid points on the edges of the volume next to an object voxel
    edge_vertices = (count(span(1, w), ys, zs, (0, 0, 0), (-1, 0, 0)) +
                     count(xs, span(1, h), zs, (0, 0, 0), (0, -1, 0)) +
                     count(xs, ys, span(1, d), (0, 0, 0), (0, 0, -1)))
    e = stack_edges + 3 * f
    c = stack_faces + 2 * e - 3 * f
    chi_0 = f
    chi_1 = edge_vertices + f - e
    chi_2 = a - b + c
    return chi_2 / 2 + chi_1 / 4 + chi_0 / 8


@functools.lru_cache(maxsize=8)
def _areas(spacing: tuple[float, float, float]) -> np.ndarray:
    """The marching cubes surface in one cell, for each of the 256 ways
    its 8 corners can be set: bit 4 i + 2 j + k for corner (i, j, k). On
    binary data each cell's triangles depend on its corners alone."""
    from skimage import measure

    table = np.zeros(256)
    corners = np.arange(8)
    for case in range(1, 255):
        cell = ((case >> corners) & 1).astype(np.float32).reshape(2, 2, 2)
        verts, faces, _, _ = measure.marching_cubes(cell, 0.5,
                                                    spacing=spacing)
        table[case] = measure.mesh_surface_area(verts, faces)
    return table


def surface(mask: np.ndarray,
            spacing: tuple[float, float, float] = (1.0, 1.0, 1.0)) -> float:
    """The area of the marching cubes surface of mask at 0.5, without the
    faces where the volume cuts the objects: the area of each cell's case,
    summed, in slabs along the last axis that share one slice."""
    m = np.asarray(mask, dtype=bool)
    if min(m.shape) < 2:
        return 0.0
    table = _areas(tuple(float(s) for s in spacing))
    n = m.shape[2]
    area = 0.0
    for z0 in range(0, n - 1, SLAB):
        block = m[:, :, z0:min(n, z0 + SLAB + 1)].view(np.uint8)
        cells = tuple(s - 1 for s in block.shape)
        case = np.zeros(cells, dtype=np.uint8)
        for i in (0, 1):
            for j in (0, 1):
                for k in (0, 1):
                    corner = block[i:i + cells[0], j:j + cells[1],
                                   k:k + cells[2]]
                    case |= corner << np.uint8(4 * i + 2 * j + k)
        area += float(np.bincount(case.ravel(), minlength=256) @ table)
    return area


def morphometry(mask: np.ndarray,
                spacing: tuple[float, float, float] = (1.0, 1.0, 1.0)
                ) -> dict[str, float]:
    """The table's values for mask (axes x, y, z), in the units of
    spacing. With no object voxels the connectivity is NaN."""
    voxel = float(np.prod(spacing))
    total = mask.size * voxel
    volume = float(np.count_nonzero(mask)) * voxel
    area = surface(mask, spacing)
    chi = euler(mask)
    delta = chi - edge_correction(mask)
    connectivity = 1 - delta if volume else np.nan
    return dict(zip(COLUMNS, [
        total, volume, volume / total if total else np.nan, area,
        area / volume if volume else np.nan, float(chi), delta,
        connectivity, connectivity / total if total else np.nan]))


class StructureMorphometry(tomviz.operators.Operator):

    def transform(self, dataset: Dataset, threshold: float = 0.5,
                  phase: str = 'above') -> dict:
        """Measure the volume fraction, surface and connectivity of one
        phase."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if scalars.ndim != 3 or min(scalars.shape) < 2:
            raise RuntimeError('The volume must be 3D, at least 2 voxels '
                               'along each axis')
        if phase not in ('above', 'below'):
            raise RuntimeError(f"Unknown phase {phase!r}; choose 'above' or "
                               "'below'")
        # NaN is in neither phase
        with np.errstate(invalid='ignore'):
            mask = scalars >= threshold if phase == 'above' else \
                scalars < threshold
        spacing = dataset.spacing
        spacing = (1.0, 1.0, 1.0) if spacing is None else \
            tuple(float(s) for s in spacing)
        values = morphometry(mask, spacing)
        table = np.array([[values[c] for c in COLUMNS]])
        return {'morphometry': tomviz.utils.make_spreadsheet(COLUMNS, table)}
