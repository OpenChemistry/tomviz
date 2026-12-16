"""Single-distance phase retrieval (Paganin et al., J. Microsc. 206, 33,
2002) for propagation-based phase-contrast projections.

For one material with a known ratio delta/beta at propagation distance z,
the projected attenuation is

    mu t = -ln( F^-1[ F[I / I0] / (1 + z (delta / mu) |k|^2) ] )

with mu = 4 pi beta / lambda, so z delta / mu = z (delta / beta) lambda /
(4 pi), and k the angular spatial frequency. TomoPy's retrieve_phase
applies a filter of the same form, but over the ordinary frequency
f = k / (2 pi) and with z lambda / (4 pi alpha) in place of z delta / mu:
with its alpha = beta / delta, the coefficient of f^2 is (2 pi)^2 times
smaller than here (much less smoothing). Its alpha = (beta / delta) /
(2 pi)^2 gives this filter, apart from TomoPy's frequency grid, which is
offset by half a bin (checked against TomoPy 1.15.3).

For a cone beam (a point source), the same holds with the effective
propagation distance R1 R2 / (R1 + R2), source to sample R1 and sample
to detector R2, and the pixel size at the sample (Fresnel scaling
theorem).
"""

import numpy as np

import tomviz.operators

HC_KEV_M = 1.23984198e-9  # h c in keV m: lambda = HC_KEV_M / E


def paganin_alpha(distance_m, energy_kev, delta_beta):
    """z delta / mu in m^2."""
    wavelength = HC_KEV_M / energy_kev
    return distance_m * delta_beta * wavelength / (4 * np.pi)


def paganin_filter(shape, pixel_m, alpha):
    """1 / (1 + alpha |k|^2) on an rfft2 grid of the given (padded)
    shape."""
    ky = 2 * np.pi * np.fft.fftfreq(shape[0], d=pixel_m)
    kx = 2 * np.pi * np.fft.rfftfreq(shape[1], d=pixel_m)
    return 1.0 / (1.0 + alpha * (ky[:, None] ** 2 + kx[None, :] ** 2))


# Transmission is clipped to at least this before the log. The filter
# keeps positive input positive, so only non-positive input reaches it.
MIN_TRANSMISSION = 1e-6


def padded_shape(shape, pixel_m, alpha):
    """At least twice the image, and wide enough for the filter's kernel,
    which decays over sqrt(alpha) / pixel pixels."""
    import scipy.fft
    margin = int(np.ceil(12 * np.sqrt(alpha) / pixel_m))
    return tuple(scipy.fft.next_fast_len(max(2 * n, n + margin))
                 for n in shape)


def retrieve(transmission, pixel_m, alpha, pad=True, workers=-1,
             filt=None):
    """Filtered transmission of one image (rows, columns). The image is
    edge-padded (see padded_shape) so the periodic FFT does not mix
    opposite borders. filt, from paganin_filter for the padded shape,
    may be passed to reuse it."""
    import scipy.fft
    img = np.asarray(transmission, dtype=np.float64)
    r, c = img.shape
    if pad:
        pr, pc = padded_shape(img.shape, pixel_m, alpha)
        top, left = (pr - r) // 2, (pc - c) // 2
        img = np.pad(img, ((top, pr - r - top), (left, pc - c - left)),
                     mode='edge')
    else:
        top = left = 0
    if filt is None:
        filt = paganin_filter(img.shape, pixel_m, alpha)
    spectrum = scipy.fft.rfft2(img, workers=workers)
    spectrum *= filt
    out = scipy.fft.irfft2(spectrum, s=img.shape, workers=workers)
    return out[top:top + r, left:left + c]


class PhaseRetrievalPaganinOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset, input_type='transmission', pixel_size=1.0,
                  distance=0.1, energy=20.0, delta_beta=1000.0,
                  output_type='line_integrals'):
        """Paganin phase retrieval of every projection of a tilt series.

        pixel_size in micrometers (at the sample), distance (the
        effective propagation distance, see above) in meters, energy in
        keV."""
        data = dataset.active_scalars
        if data is None:
            raise RuntimeError('No scalars found!')
        if data.ndim != 3:
            raise RuntimeError('Expected a stack of projections')
        if pixel_size <= 0 or distance < 0 or energy <= 0 or \
                delta_beta <= 0:
            raise RuntimeError('Pixel size, energy and delta/beta must be '
                               'positive, the distance not negative')
        kinds = ('transmission', 'line_integrals')
        if input_type not in kinds or output_type not in kinds:
            raise RuntimeError('Input and output must each be '
                               "'transmission' or 'line_integrals'")
        alpha = paganin_alpha(distance, energy, delta_beta)
        pixel_m = pixel_size * 1e-6
        filt = paganin_filter(padded_shape(data.shape[:2], pixel_m, alpha),
                              pixel_m, alpha)

        n = data.shape[2]
        out = np.empty(data.shape, dtype=np.float32, order='F')
        self.progress.maximum = n
        for i in range(n):
            if self.canceled:
                return
            frame = np.asarray(data[:, :, i], dtype=np.float64)
            if not np.isfinite(frame).all():
                raise RuntimeError(
                    f'Projection {i} contains NaN or infinite values, '
                    'which the filter would spread over the whole '
                    'projection; fix or remove those pixels first')
            if input_type == 'line_integrals':
                frame = np.exp(-frame)
            filtered = retrieve(frame, pixel_m, alpha, filt=filt)
            if output_type == 'line_integrals':
                filtered = -np.log(np.maximum(filtered, MIN_TRANSMISSION))
            out[:, :, i] = filtered
            self.progress.value = i + 1
        dataset.active_scalars = out
