"""Classify voxels with a random forest trained on a few labeled ones, as
ilastik's pixel classification and Fiji's Trainable Weka Segmentation do.

Each voxel is described by its value and, at a few scales, the smoothed
value, the gradient magnitude, the Laplacian and the three eigenvalues of
the Hessian, so that the classes may differ in texture and shape as well
as in brightness. The forest learns from the labeled voxels of a sparse
label map (0 for unlabeled) and labels every voxel. The features are
computed block by block, with a margin as wide as the filters reach, so
memory stays bounded and the result is the same as for the whole volume.

scikit-learn is needed; it is not otherwise a dependency of Tomviz.
"""

from collections.abc import Callable

import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset

# Gaussian filters reach truncate * sigma voxels (scipy's default)
TRUNCATE = 4.0
# The forest learns from at most this many voxels of each class
MAX_PER_CLASS = 100_000
# Features are computed in cubes of about this many voxels, margins
# included, and at least MIN_EDGE voxels across without them
BLOCK_VOXELS = 1 << 21
MIN_EDGE = 16
# Eigenvalues are computed in float64 in pieces of this many voxels
EIGEN_VOXELS = 1 << 18
MAX_SCALE = 16.0


def scales(largest: float) -> list[float]:
    """1, 2, 4, ... voxels up to largest, and largest itself."""
    out = [1.0]
    while out[-1] * 2 < largest * 0.99:
        out.append(out[-1] * 2)
    if largest > out[-1] * 1.01:
        out.append(float(largest))
    return out


def eigenvalues(xx: np.ndarray, yy: np.ndarray, zz: np.ndarray,
                xy: np.ndarray, xz: np.ndarray, yz: np.ndarray
                ) -> list[np.ndarray]:
    """The eigenvalues of symmetric 3 x 3 matrices, given by their six
    entries, in increasing order: the closed form (Smith, Commun. ACM
    4:168, 1961), in float64, about six times faster than eigvalsh."""
    a, b, c, d, e, f = (np.asarray(m, dtype=np.float64)
                        for m in (xx, yy, zz, xy, xz, yz))
    q = (a + b + c) / 3
    a, b, c = a - q, b - q, c - q
    p = np.sqrt((a * a + b * b + c * c + 2 * (d * d + e * e + f * f)) / 6)
    scale = np.where(p > 0, p, 1.0)
    a, b, c, d, e, f = (m / scale for m in (a, b, c, d, e, f))
    # Half the determinant of (A - q) / p, which lies in [-1, 1]
    r = (a * (b * c - f * f) - d * (d * c - f * e) + e * (d * f - b * e)) / 2
    phi = np.arccos(np.clip(r, -1, 1)) / 3
    high = q + 2 * p * np.cos(phi)
    low = q + 2 * p * np.cos(phi + 2 * np.pi / 3)
    return [m.astype(np.float32) for m in (low, 3 * q - high - low, high)]


def features(volume: np.ndarray, sigmas: list[float], threads: int = 1,
             inner: tuple[slice, ...] | None = None) -> np.ndarray:
    """(..., n) float32 features of the voxels volume[inner] (all of a 3D
    volume by default), C-ordered: each voxel's value and, at each scale,
    the smoothed value, the gradient magnitude, the Laplacian and the
    Hessian's eigenvalues in increasing order. Each feature is copied out
    as soon as it is computed, so a running scale holds about three
    arrays of volume's size. The scales run in up to threads threads
    (scipy's filters release the GIL)."""
    from concurrent.futures import ThreadPoolExecutor

    from scipy import ndimage

    volume = np.asarray(volume, dtype=np.float32)
    if inner is None:
        inner = (slice(None),) * volume.ndim
    core = volume[inner]
    out = np.empty(core.shape + (1 + 6 * len(sigmas),), dtype=np.float32)
    out[..., 0] = core
    rows = out.reshape(-1, out.shape[-1])

    def one(k: int, s: float) -> None:
        column = 1 + 6 * k
        out[..., column] = ndimage.gaussian_filter(
            volume, s, truncate=TRUNCATE)[inner]
        out[..., column + 1] = ndimage.gaussian_gradient_magnitude(
            volume, s, truncate=TRUNCATE)[inner]
        out[..., column + 2] = ndimage.gaussian_laplace(
            volume, s, truncate=TRUNCATE)[inner]
        hessian = []
        for i, j in ((0, 0), (1, 1), (2, 2), (0, 1), (0, 2), (1, 2)):
            order = [0, 0, 0]
            order[i] += 1
            order[j] += 1
            hessian.append(np.ascontiguousarray(ndimage.gaussian_filter(
                volume, s, order=order, truncate=TRUNCATE)[inner]).ravel())
        for start in range(0, len(rows), EIGEN_VOXELS):
            piece = slice(start, start + EIGEN_VOXELS)
            for m, e in enumerate(eigenvalues(*(h[piece] for h in hessian))):
                rows[piece, column + 3 + m] = e

    with ThreadPoolExecutor(max(1, min(threads, len(sigmas)))) as pool:
        list(pool.map(one, range(len(sigmas)), sigmas))
    return out


Block = tuple[tuple[slice, ...], tuple[slice, ...], tuple[slice, ...]]


def blocks(shape: tuple[int, ...], sigmas: list[float]) -> list[Block]:
    """Cubes covering a volume of shape, each of about BLOCK_VOXELS
    voxels with its margin (as wide as the filters reach) unless the
    margin is wide:
    (the cube with its margin; the cube; the cube within the first)."""
    margin = int(TRUNCATE * max(sigmas) + 0.5)
    # Cores at least twice the margin, so no block costs more than 8
    # times its core; within that, about BLOCK_VOXELS with the margin
    edge = max(MIN_EDGE, 2 * margin,
               round(BLOCK_VOXELS ** (1 / 3)) - 2 * margin)
    ranges = []
    for n in shape:
        axis = []
        for start in range(0, n, edge):
            stop = min(start + edge, n)
            lo, hi = max(start - margin, 0), min(stop + margin, n)
            axis.append((slice(lo, hi), slice(start, stop),
                         slice(start - lo, stop - lo)))
        ranges.append(axis)
    return [tuple(zip(*parts)) for parts in
            ((a, b, c) for c in ranges[2] for b in ranges[1]
             for a in ranges[0])]


def classify(volume: np.ndarray, labels: np.ndarray,
             largest_scale: float = 4.0, trees: int = 100,
             threads: int = 8,
             should_stop: Callable[[], bool] | None = None,
             progress: Callable[[float], None] | None = None
             ) -> np.ndarray | None:
    """A label map of volume's shape, every voxel given one of the
    classes (nonzero values) of labels, a sparse label map in which 0 is
    unlabeled. None if stopped."""
    try:
        from sklearn.ensemble import RandomForestClassifier
    except ImportError:
        raise ValueError('Classify Voxels needs scikit-learn; install it '
                         'into the Python environment Tomviz uses (pip '
                         'install scikit-learn, or conda install '
                         'scikit-learn)') from None
    if volume.ndim != 3:
        raise ValueError('The volume must be 3D')
    if labels.shape != volume.shape:
        raise ValueError(f'The labels are {labels.shape} voxels but the '
                         f'volume is {volume.shape}')
    if not np.isfinite(largest_scale) or not 1 <= largest_scale <= \
            MAX_SCALE:
        raise ValueError(f'The largest scale must be 1 to {MAX_SCALE:g} '
                         'voxels')
    if not np.issubdtype(labels.dtype, np.integer):
        if not (np.isfinite(labels).all() and
                (labels == np.round(labels)).all()):
            raise ValueError('The labels must be whole numbers')
    classes = np.unique(labels[labels != 0])
    if len(classes) < 2:
        raise ValueError('Label voxels of at least two classes (any '
                         'nonzero values; 0 is unlabeled, so a mask has '
                         'only one)')
    if classes.min() < 0 or classes.max() >= 2 ** 32:
        raise ValueError('The labels must be 0 to 4294967295')
    if not np.issubdtype(volume.dtype, np.integer) and \
            not np.isfinite(volume).all():
        raise ValueError('The volume holds NaN or infinite values; '
                         'replace them first')
    sigmas = scales(largest_scale)
    parts = blocks(volume.shape, sigmas)
    steps = 2 * len(parts) + 1

    def stopped(done: int) -> bool:
        if progress is not None:
            progress(done / steps)
        return should_stop is not None and should_stop()

    # Training voxels: at most MAX_PER_CLASS of each class, picked at
    # random over the whole volume, and put in one order (x fastest), so
    # that the forest does not depend on the blocks
    rng = np.random.default_rng(0)
    chosen = np.zeros(volume.shape, dtype=bool, order='F')
    for c in classes:
        at = np.flatnonzero((labels == c).ravel(order='F'))
        if len(at) > MAX_PER_CLASS:
            at = rng.choice(at, MAX_PER_CLASS, replace=False)
        chosen.ravel(order='K')[at] = True
    nx, ny = volume.shape[:2]
    x, y, key = [], [], []
    for k, (wide, here, inner) in enumerate(parts):
        mine = chosen[here]
        if mine.any():
            f = features(volume[wide], sigmas, threads, inner)
            i, j, z = np.nonzero(mine)
            x.append(f[i, j, z])
            y.append(labels[here][i, j, z])
            key.append(i + here[0].start + nx * (
                j + here[1].start + ny * (z + here[2].start)))
        if stopped(k + 1):
            return None
    order = np.argsort(np.concatenate(key))
    x = np.concatenate(x)[order]
    y = np.concatenate(y)[order]
    del chosen, key, order
    forest = RandomForestClassifier(n_estimators=trees, n_jobs=threads,
                                    random_state=0)
    forest.fit(x, y)
    del x, y
    if stopped(len(parts) + 1):
        return None

    top = int(classes.max())
    dtype = np.uint8 if top < 256 else np.uint16 if top < 65536 else \
        np.uint32
    out = np.zeros(volume.shape, dtype=dtype, order='F')
    for k, (wide, here, inner) in enumerate(parts):
        f = features(volume[wide], sigmas, threads, inner)
        out[here] = forest.predict(
            f.reshape(-1, f.shape[-1])).reshape(f.shape[:-1])
        if stopped(len(parts) + 2 + k):
            return None
    return out


class ClassifyVoxels(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, labels: Dataset | None = None,
                  largest_scale: float = 4.0, trees: int = 100,
                  max_threads: int = 8) -> dict | None:
        """Label every voxel with a random forest trained on a few
        labeled ones."""
        volume = dataset.active_scalars
        if volume is None:
            raise RuntimeError('No data array found!')
        if labels is None or labels.active_scalars is None:
            raise RuntimeError('Choose the dataset with the training labels')
        self.progress.maximum = 100
        self.progress.value = 0
        self.progress.message = 'Training on the labeled voxels'

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))
            if fraction > 0.5:
                self.progress.message = 'Labeling every voxel'

        try:
            out = classify(volume, labels.active_scalars, largest_scale,
                           trees, max(1, int(max_threads)),
                           should_stop=lambda: self.canceled,
                           progress=progress)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if out is None:
            return None
        label_map = dataset.create_child_dataset()
        label_map.active_scalars = out
        return {'label_map': label_map}
