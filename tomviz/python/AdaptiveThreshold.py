"""Adaptive threshold: compare every voxel with its local background
instead of with one value for the whole volume. In lab CT the same
material often reads darker in the middle of a sample than at its edge
(cupping, from beam hardening), and no single threshold separates it.

The background is a Gaussian-weighted local mean over the sample only:
the air around the sample is found with Otsu's method and left out, so
the surface of the sample does not look brighter than its inside.
"""

from collections.abc import Callable

import numpy as np
import scipy.ndimage

import tomviz.operators
from tomviz.dataset import Dataset

METHODS = ('ratio', 'niblack')
# Voxels at the surface of the sample are partly air, so they read darker
# than the material: for darker objects, this many voxels of skin are
# left out.
SKIN = 2
OBJECTS = ('brighter', 'darker')


AIR = ('auto', 'none')
# Air detection looks at up to this many voxels, evenly spread.
SAMPLE_VOXELS = 1 << 24


def otsu(values: np.ndarray, bins: int = 256) -> float:
    """Otsu's threshold of finite values, the one that maximises the
    variance between the two classes, over the 0.5 to 99.5 percentile
    range so that a few extreme voxels (metal, hot pixels) do not squeeze
    everything else into one bin. The upper edge of the last bin of the
    lower class."""
    lo, hi = np.percentile(values, [0.5, 99.5])
    if not hi > lo:
        lo, hi = float(np.min(values)), float(np.max(values))
    hist, edges = np.histogram(np.clip(values, lo, hi), bins=bins,
                               range=(lo, hi) if hi > lo else None)
    centers = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(hist)
    w1 = w0[-1] - w0
    m0 = np.cumsum(hist * centers)
    with np.errstate(divide='ignore', invalid='ignore'):
        mu0 = m0 / w0
        mu1 = (m0[-1] - m0) / w1
        between = w0 * w1 * (mu0 - mu1) ** 2
    between[~np.isfinite(between)] = -1
    return float(edges[np.argmax(between) + 1])


def adaptive_threshold(
        volume: np.ndarray, method: str = 'ratio',
        objects: str = 'brighter', contrast: float = 0.25, k: float = 1.5,
        radius: float = 10.0, air: str = 'auto', air_level: float = 0.0,
        progress: Callable[[float], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        log: Callable[[str], None] | None = None) -> np.ndarray | None:
    """1 where a voxel stands out from its local background, 0 elsewhere,
    as uint8 of the volume's shape and memory order.

    method 'ratio': brighter than the background by the fraction
    contrast of the background's height above the air level, or darker
    by it. 'niblack': more than k local standard deviations above (or
    below) the local mean. radius: the Gaussian width of the background,
    in voxels; a few times the size of the objects.

    air 'auto': the volume holds air around the sample. Find it (Otsu's
    method, closed holes counted as sample), leave it out of the
    background and the result, and take its median as the air level; for
    darker objects, also leave out a skin of SKIN voxels at the sample's
    surface, where the voxels are partly air. air 'none': the volume lies
    inside the sample, and air_level gives the air's value for 'ratio'
    (0 for attenuation, -1000 for Hounsfield units). log(message) tells
    what was found. NaN is never an object. Returns None if
    should_stop() says True.
    """
    if method not in METHODS:
        raise ValueError(f'Unknown method {method!r}; choose one of '
                         f'{METHODS}')
    if objects not in OBJECTS:
        raise ValueError(f'Unknown objects {objects!r}; choose one of '
                         f'{OBJECTS}')
    if air not in AIR:
        raise ValueError(f'Unknown air {air!r}; choose one of {AIR}')
    if radius <= 0:
        raise ValueError('The background radius must be positive')
    order = ('F' if np.isfortran(volume) else 'C')
    out = np.zeros(np.shape(volume), dtype=np.uint8, order=order)
    # The working copy, with missing values set to 0 and left out.
    v = np.array(volume, dtype=np.float32, order=order)
    finite = np.isfinite(v)
    if not finite.any():
        return out
    v[~finite] = 0

    def step(fraction: float) -> bool:
        if progress is not None:
            progress(fraction)
        return should_stop is not None and should_stop()

    def say(message: str) -> None:
        if log is not None:
            log(message)

    stride = max(1, v.size // SAMPLE_VOXELS)
    some = v.reshape(-1, order='A')[::stride]
    some = some[finite.reshape(-1, order='A')[::stride]]
    sample = finite
    reference = air_level
    if air == 'auto':
        cut = otsu(some)
        below = some[some < cut]
        if below.size == 0 or below.size == some.size:
            return out  # no contrast: nothing stands out
        reference = float(np.median(below))
        fraction = below.size / some.size
        say(f'Air: values below {cut:.4g}, {100 * fraction:.0f} % of the '
            f'volume, level {reference:.4g}')
        if not 0.05 <= fraction <= 0.9:
            say('Warning: that is an unusual amount of air; if the volume '
                'lies inside the sample, set the air to None')
        sample = scipy.ndimage.binary_fill_holes(finite & (v >= cut))
        sample &= finite
    elif method == 'niblack':
        # Only for precision: Niblack does not depend on it.
        reference = float(np.median(some))
    del some
    # Measured from the air level, float32 keeps its precision even for
    # data with large offsets.
    v -= np.float32(reference)
    if step(0.1):
        return None

    smooth = scipy.ndimage.gaussian_filter
    weight = sample.astype(np.float32)
    norm = smooth(weight, radius)
    # Far from the sample: no background, nothing found.
    norm[norm < 1e-6] = np.inf
    if step(0.3):
        return None
    weight *= v
    mean = smooth(weight, radius)
    mean /= norm
    if step(0.6):
        return None
    if method == 'ratio':
        # The background's height above the air, times the contrast
        margin = mean * np.float32(contrast)
        del weight
    else:
        weight *= v
        margin = smooth(weight, radius)
        del weight
        margin /= norm
        margin -= mean * mean
        np.maximum(margin, 0, out=margin)
        np.sqrt(margin, out=margin)
        margin *= np.float32(k)
    del norm
    if step(0.9):
        return None
    if objects == 'brighter':
        mean += margin
        found = v > mean
    else:
        mean -= margin
        found = v < mean
        if air == 'auto':
            # The faces of the volume are not the sample's surface.
            sample = scipy.ndimage.binary_erosion(sample, iterations=SKIN,
                                                  border_value=1)
    found &= sample
    out[...] = found
    step(1.0)
    return out


class AdaptiveThreshold(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, method: str = 'ratio',
                  objects: str = 'brighter', contrast: float = 0.25,
                  k: float = 1.5, radius: float = 10.0, air: str = 'auto',
                  air_level: float = 0.0) -> dict | None:
        """Mark the voxels that stand out from their local background as
        1 in a new label map; see adaptive_threshold."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        self.progress.maximum = 100
        self.progress.value = 0
        self.progress.message = 'Comparing voxels with their background'

        notes: list[str] = []

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        def log(message: str) -> None:
            notes.append(message)
            self.progress.message = '; '.join(notes)

        try:
            labels = adaptive_threshold(
                scalars, method=method, objects=objects, contrast=contrast,
                k=k, radius=radius, air=air, air_level=air_level,
                progress=progress, should_stop=lambda: self.canceled,
                log=log)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if labels is None:
            return None
        label_map = dataset.create_child_dataset()
        label_map.active_scalars = np.asfortranarray(labels)
        return {'label_map': label_map}
