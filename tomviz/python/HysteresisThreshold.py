"""Hysteresis threshold: two thresholds and connectivity.

Voxels past the strong threshold are object for certain. Voxels past
only the weak threshold are object when they connect, through other
such voxels, to a strong one; the rest are background. This keeps the
faint parts of objects without the noise that a single low threshold
lets in (Canny, IEEE TPAMI 8(6):679, 1986).
"""

import numpy as np
from scipy import ndimage

import tomviz.operators
from tomviz.dataset import Dataset

# Neighbours that connect: through faces, faces and edges, or all 26
CONNECTIVITY = {'faces': 1, 'edges': 2, 'corners': 3}


def hysteresis(volume: np.ndarray, weak: float, strong: float,
               brighter: bool = True, connectivity: int = 1) -> np.ndarray:
    """A boolean mask: the voxels at or past weak (above it for brighter
    objects, below it for darker ones) that connect to a voxel at or past
    strong. connectivity: 1, 2 or 3, as in
    scipy.ndimage.generate_binary_structure. NaN is background."""
    if np.isnan(weak) or np.isnan(strong):
        raise ValueError('The thresholds must be numbers')
    if brighter and strong < weak or not brighter and strong > weak:
        side = 'above' if brighter else 'below'
        raise ValueError(f'The strong threshold must be at or {side} the '
                         'weak one')
    # Work in C order, as ndimage.label's output is: the transpose of a
    # Fortran-ordered volume, which gives the same result transposed
    flip = volume.flags.f_contiguous and not volume.flags.c_contiguous
    if flip:
        volume = volume.T
    with np.errstate(invalid='ignore'):
        candidates = volume >= weak if brighter else volume <= weak
    structure = ndimage.generate_binary_structure(3, connectivity)
    labels, count = ndimage.label(candidates, structure=structure)
    del candidates
    with np.errstate(invalid='ignore'):
        seeds = volume >= strong if brighter else volume <= strong
    # A seed is always a candidate, so the background (0) stays unmarked
    keep = np.zeros(count + 1, dtype=bool)
    keep[labels[seeds]] = True
    mask = keep[labels]
    return mask.T if flip else mask


class HysteresisThreshold(tomviz.operators.Operator):

    def transform(self, dataset: Dataset, weak_threshold: float = 40.0,
                  strong_threshold: float = 100.0, objects: str = 'brighter',
                  connectivity: str = 'faces') -> dict:
        """Mark the voxels past the strong threshold, and those past the
        weak threshold that connect to them, as 1 in a new child label
        map."""
        scalars = dataset.active_scalars
        if scalars is None:
            raise RuntimeError('No scalars found!')
        if objects not in ('brighter', 'darker'):
            raise RuntimeError(f"Unknown objects {objects!r}; choose "
                               "'brighter' or 'darker'")
        if connectivity not in CONNECTIVITY:
            raise RuntimeError(f'Unknown connectivity {connectivity!r}; '
                               f"choose {', '.join(CONNECTIVITY)}")
        if scalars.ndim != 3:
            raise RuntimeError('The volume must be 3D')
        try:
            mask = hysteresis(scalars, weak_threshold, strong_threshold,
                              objects == 'brighter',
                              CONNECTIVITY[connectivity])
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        label_map = dataset.create_child_dataset()
        label_map.active_scalars = np.asfortranarray(mask, dtype=np.uint8)
        return {'label_map': label_map}
