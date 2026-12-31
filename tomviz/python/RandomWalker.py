"""Random walker segmentation from two thresholds.

Voxels past the object threshold seed the object, and voxels past the
background threshold seed the background. Each voxel in between takes
the label whose seeds a random walker starting there most probably
reaches first, where a step between neighbours is less likely the more
their values differ (Grady, IEEE TPAMI 28(11):1768, 2006). The
probabilities solve a linear system, the graph Laplacian with the seeds
held fixed, here by conjugate gradients without building the matrix,
on several threads.

The edge weights are those of scikit-image's random_walker:
exp(-beta g^2 / (10 sigma)) + 1e-10, with g the difference between
neighbours over their distance and sigma the standard deviation of the
data, after the data are scaled to the range 0 to 1. The operator first
clips the data to the two thresholds, so that beta means the same in any
units and outliers do not weaken it.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Callable
import os

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# The probabilities are solved to this relative residual
TOLERANCE = 1e-4
# Added to every weight, as in scikit-image, so that no voxel is cut off
EPSILON = 1e-10


class NotConverged(RuntimeError):
    pass


def weights(volume: np.ndarray, beta: float,
            spacing: tuple[float, float, float] = (1.0, 1.0, 1.0)
            ) -> list[np.ndarray]:
    """float32 weights of the bonds to the next voxel along each axis
    (one shorter along that axis). volume must be finite, and scaled to
    0 to 1."""
    scale = -beta / (10 * float(volume.std(dtype=np.float64)) or 1.0)
    out = []
    for a in range(3):
        g = np.diff(volume, axis=a).astype(np.float32)
        g *= g
        g *= np.float32(scale / spacing[a] ** 2)
        np.exp(g, out=g)
        g += np.float32(EPSILON)
        out.append(g)
    return out


def random_walker(volume: np.ndarray, background: np.ndarray,
                  objects: np.ndarray, beta: float = 130.0,
                  spacing: tuple[float, float, float] = (1.0, 1.0, 1.0),
                  threads: int = 1, max_iterations: int | None = None,
                  progress: Callable[[float], None] | None = None,
                  should_stop: Callable[[], bool] | None = None
                  ) -> np.ndarray | None:
    """The probability (float32) that a random walker from each voxel
    first reaches an object seed rather than a background seed. volume:
    3D, finite; background, objects: boolean masks of the seeds, which
    must not overlap. None if stopped; NotConverged if max_iterations
    (default 10000 plus 20 times the longest side) are not enough."""
    if volume.ndim != 3:
        raise ValueError('The volume must be 3D')
    if (background & objects).any():
        raise ValueError('A voxel cannot seed both labels')
    if not objects.any():
        return np.zeros(volume.shape, np.float32)
    if not background.any():
        return np.ones(volume.shape, np.float32)
    # Work in C order along axis 0, in slabs; the transpose of a Fortran
    # array is one, with the spacing reversed
    flip = volume.flags.f_contiguous and not volume.flags.c_contiguous
    if flip:
        volume, background, objects = volume.T, background.T, objects.T
        spacing = spacing[::-1]
    low, high = float(volume.min()), float(volume.max())
    scaled = (volume - np.float32(low)) * np.float32(
        1 / (high - low) if high > low else 1.0)
    w = weights(scaled.astype(np.float32, copy=False), beta, spacing)
    del scaled
    n = volume.shape[0]
    free = ~(background | objects)
    if max_iterations is None:
        max_iterations = 10000 + 20 * max(volume.shape)

    def neighbours(x: np.ndarray, y: np.ndarray, a: int, b: int) -> None:
        """y = the weighted sum of each voxel's neighbours in x, on slices
        a to b."""
        part = np.zeros((b - a,) + x.shape[1:], np.float64)
        w1, w2 = w[1][a:b], w[2][a:b]
        part[:, :-1] += w1 * x[a:b, 1:]
        part[:, 1:] += w1 * x[a:b, :-1]
        part[:, :, :-1] += w2 * x[a:b, :, 1:]
        part[:, :, 1:] += w2 * x[a:b, :, :-1]
        # Along axis 0, reading one slice beyond the slab
        up = min(b, n - 1)
        part[:up - a] += w[0][a:up] * x[a + 1:up + 1]
        low = max(a, 1)
        part[low - a:] += w[0][low - 1:b - 1] * x[low - 1:b - 1]
        y[a:b] = part

    # float64: in float32, 1 + 1e-10 is 1, and the floor of the weights
    # would be lost
    degree = np.zeros(volume.shape, np.float64)
    for a, g in enumerate(w):
        here = [slice(None)] * 3
        here[a] = slice(None, -1)
        there = [slice(None)] * 3
        there[a] = slice(1, None)
        degree[tuple(here)] += g
        degree[tuple(there)] += g
    # Jacobi preconditioner, 0 on the seeds so that they stay fixed
    inverse = np.divide(1, degree, out=np.zeros(volume.shape, np.float32),
                        where=free, dtype=np.float32)

    cuts = np.linspace(0, n, min(4 * threads, n) + 1).astype(int)
    slabs = [(a, b) for a, b in zip(cuts[:-1], cuts[1:]) if b > a]
    x = np.zeros(volume.shape, np.float64)
    r = np.empty_like(x)
    q = np.empty_like(x)
    # The preconditioned residual shares q's memory: in each slab, q is
    # used up before z is written there
    z = q
    d = np.empty_like(x)

    def apply(a: int, b: int) -> None:
        """q = A d on slices a to b, 0 on the seeds."""
        neighbours(d, q, a, b)
        np.subtract(degree[a:b] * d[a:b], q[a:b], out=q[a:b])
        q[a:b] *= free[a:b]

    with ThreadPoolExecutor(threads) as pool:
        def each(f: Callable[[int, int], object]) -> list:
            return list(pool.map(lambda s: f(*s), slabs))

        def dot(u: np.ndarray, v: np.ndarray) -> float:
            # einsum, not vdot: vdot calls BLAS, which starts threads of
            # its own inside these
            return sum(each(lambda a, b: float(
                np.einsum('ijk,ijk->', u[a:b], v[a:b]))))

        def start(a: int, b: int) -> None:
            # From x = 0 on the free voxels: r is the pull of the object
            # seeds
            neighbours(objects, r, a, b)
            r[a:b] *= free[a:b]
            np.multiply(inverse[a:b], r[a:b], out=z[a:b])
            d[a:b] = z[a:b]

        each(start)
        rz = dot(r, z)
        norm = np.sqrt(dot(r, r))
        first = None
        iteration = 0
        # No free voxel next to an object seed: all 0 already
        while norm > 0:
            residual = np.sqrt(dot(r, r)) / norm
            if residual < TOLERANCE:
                break
            if iteration >= max_iterations:
                raise NotConverged(
                    f'The random walker did not converge in '
                    f'{max_iterations} iterations (residual {residual:.1e}); '
                    'a smaller beta helps')
            if iteration % 10 == 0:
                if should_stop is not None and should_stop():
                    return None
                if progress is not None:
                    first = first or residual
                    progress(min(1.0, max(0.0, np.log(first / residual) /
                                          np.log(first / TOLERANCE))))
            each(apply)
            alpha = rz / dot(d, q)

            def step(a: int, b: int) -> None:
                x[a:b] += alpha * d[a:b]
                r[a:b] -= alpha * q[a:b]
                np.multiply(inverse[a:b], r[a:b], out=z[a:b])

            each(step)
            rz, previous = dot(r, z), rz
            beta_ = rz / previous
            each(lambda a, b: np.add(z[a:b], beta_ * d[a:b], out=d[a:b]))
            iteration += 1

    x += objects
    out = x.astype(np.float32)
    return out.T if flip else out


class RandomWalker(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, objects: str = 'brighter',
                  background_threshold: float = 40.0,
                  object_threshold: float = 100.0, beta: float = 30.0,
                  max_threads: int = 8) -> dict | None:
        """Seed the background and the objects by two thresholds, and
        label the voxels in between by random walker."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if scalars.ndim != 3:
            raise RuntimeError('The volume must be 3D')
        if objects not in ('brighter', 'darker'):
            raise RuntimeError(f"Unknown objects {objects!r}; choose "
                               "'brighter' or 'darker'")
        brighter = objects == 'brighter'
        if np.isnan(background_threshold) or np.isnan(object_threshold) or \
                (object_threshold <= background_threshold if brighter else
                 object_threshold >= background_threshold):
            side = 'above' if brighter else 'below'
            raise RuntimeError(f'The object threshold must be {side} the '
                               'background threshold')
        if beta <= 0:
            raise RuntimeError('Beta must be positive')
        self.progress.maximum = 100
        self.progress.value = 0
        self.progress.message = 'Random walker'

        # Clipped to the thresholds: past them, a voxel is a seed anyway,
        # and beta then means the same in any units, whatever the outliers
        # (the weights scale the data between its minimum and maximum)
        low, high = sorted((background_threshold, object_threshold))
        volume = np.clip(scalars.astype(np.float32, order='K'), low, high)
        # Not a number: background
        np.copyto(volume, np.float32(background_threshold),
                  where=np.isnan(volume))
        if brighter:
            seeds = (volume <= background_threshold,
                     volume >= object_threshold)
        else:
            seeds = (volume >= background_threshold,
                     volume <= object_threshold)
        for seed, kind in zip(seeds, ('background', 'object')):
            if not seed.any():
                raise RuntimeError(f'No voxel is at or past the {kind} '
                                   'threshold')
        spacing = dataset.spacing
        spacing = (1.0, 1.0, 1.0) if spacing is None else \
            tuple(float(s) for s in spacing)

        def progress(fraction: float) -> None:
            self.progress.value = int(round(99 * fraction))

        threads = max(1, min(max_threads, os.cpu_count() or 1))
        try:
            probability = random_walker(
                volume, seeds[0], seeds[1], beta, spacing, threads,
                progress=progress, should_stop=lambda: self.canceled)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if probability is None:
            return None
        child = dataset.create_child_dataset()
        child.active_scalars = np.asfortranarray(probability > 0.5,
                                                 dtype=np.uint8)
        self.progress.value = 100
        return {'label_map': child}
