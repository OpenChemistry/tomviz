import numpy as np

import tomviz.operators


def _reference(ds, frame_shape, name):
    """The mean image of a flat or dark field input, as one float32 frame
    of the projections' (x, y) shape. The input is one image, or a stack
    of images along the third axis like the projections."""
    a = ds.active_scalars
    if a is None:
        raise RuntimeError(f'The {name} has no scalars')
    if a.ndim == 3 and a.shape[:2] == tuple(frame_shape):
        a = a.mean(axis=2, dtype=np.float64)
    if a.shape != tuple(frame_shape):
        raise RuntimeError(
            f'The {name} has shape {a.shape}, which does not fit '
            f'projections of {frame_shape[0]} x {frame_shape[1]} pixels')
    return a.astype(np.float32)


class FlatDarkCorrectionOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset, flat, dark, line_integrals=True,
                  min_transmission=1e-6):
        """Flat-field and dark-field correction, optionally with -log."""
        projections = dataset.active_scalars
        if projections is None:
            raise RuntimeError('No scalars found!')
        if projections.ndim != 3:
            raise RuntimeError('Expected a stack of projections')
        if line_integrals and not min_transmission > 0:
            raise RuntimeError('The minimum transmission must be above 0')

        frame_shape = projections.shape[:2]
        flat_image = _reference(flat, frame_shape, 'flat field')
        dark_image = _reference(dark, frame_shape, 'dark field')

        # Pixels where the flat is not above the dark (dead pixels) carry
        # no information: report them as no attenuation instead of inf or
        # nan.
        gain = flat_image - dark_image
        invalid = ~(gain > 0)
        if invalid.mean() > 0.5:
            raise RuntimeError(
                'The flat field is not brighter than the dark field in '
                f'{invalid.mean():.0%} of the pixels; check that the Flat '
                'Field and Dark Field inputs are not swapped')
        inv_gain = np.zeros(frame_shape, dtype=np.float32)
        inv_gain[~invalid] = 1 / gain[~invalid]

        n = projections.shape[2]
        self.progress.maximum = n
        result = np.empty(projections.shape, dtype=np.float32, order='F')
        for i in range(n):
            if self.canceled:
                return
            t = (projections[:, :, i] - dark_image) * inv_gain
            t[invalid] = 1
            if line_integrals:
                # Photon-starved pixels give large finite values, not inf
                np.maximum(t, np.float32(min_transmission), out=t)
                t = -np.log(t)
            result[:, :, i] = t
            self.progress.value = i + 1

        dataset.active_scalars = result
