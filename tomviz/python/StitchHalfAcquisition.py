"""Join a 360 degree half-acquisition (offset rotation axis) scan into an
ordinary 180 degree scan.

To image samples wider than the detector, synchrotrons put the rotation
axis near one edge of the field of view and rotate 360 degrees. For a
parallel beam the projection at theta + 180 is the one at theta mirrored
about the axis, so each pair together covers the whole sample:

    full(theta, t) = p(theta, c + t)        on the detector's side
                   = p(theta + 180, c - t)  on the other side

with t measured from the axis at detector position c. Where both cover
the same t (the overlap next to the axis), they are blended linearly.
The result has the axis at its center and angles from 0 to 180 degrees,
ready for any parallel-beam reconstruction.
"""

import numpy as np

import tomviz.operators


def opposite_pairs(angles):
    """Index pairs (i, j) with angle j 180 degrees after angle i, for the
    first half of the scan."""
    angles = np.asarray(angles, dtype=np.float64).ravel()
    steps = np.diff(np.sort(angles))
    step = np.median(steps[steps > 0]) if np.any(steps > 0) else 1.0
    tolerance = max(0.25 * step, 1e-3)
    pairs = []
    used = set()
    for i in np.argsort(angles):
        if i in used:
            continue
        gap = np.abs((angles - angles[i]) - 180.0)
        j = int(np.argmin(gap))
        if gap[j] <= tolerance and j not in used:
            pairs.append((int(i), j))
            used.update((int(i), j))
    return pairs


def checked_pairs(angles):
    """opposite_pairs, refusing scans whose pairs do not cover 180
    degrees (a 180 degree scan with both ends has one pair)."""
    angles = np.asarray(angles, dtype=np.float64).ravel()
    pairs = opposite_pairs(angles)
    steps = np.diff(np.sort(angles))
    step = np.median(steps[steps > 0]) if np.any(steps > 0) else 1.0
    first = np.sort(angles[[i for i, _ in pairs]])
    if len(first) < 2 or first[-1] - first[0] < 180 - 2 * step:
        raise RuntimeError(
            'Stitching needs a 360 degree scan with projections 180 '
            'degrees apart (with an odd number of projections over 360 '
            'degrees, none are exactly 180 degrees apart)')
    return pairs


MIN_OVERLAP = 16  # pixels the axis finder needs on both projections


def _scores(a, b, candidates):
    """Correlation of a with b mirrored about each candidate axis
    position (in pixels from the detector center), over their overlap."""
    n = len(a)
    x = np.arange(n)
    scores = np.full(len(candidates), -np.inf)
    for k, d in enumerate(candidates):
        mirrored = 2 * ((n - 1) / 2 + d) - x
        ok = (mirrored >= 0) & (mirrored <= n - 1)
        if ok.sum() < MIN_OVERLAP:
            continue
        bm = np.interp(mirrored[ok], x, b)
        aa = a[ok] - a[ok].mean()
        bb = bm - bm.mean()
        norm = np.sqrt((aa ** 2).sum() * (bb ** 2).sum())
        if norm > 0:
            scores[k] = (aa * bb).sum() / norm
    return scores


def find_axis(tilt_series, pairs, max_pairs=12):
    """The axis position (pixels from the detector center) and how well
    the pairs agree there (mean correlation, 1 is perfect). For each
    candidate position, the mirrored second projection of a pair should
    match the first over their overlap; the correlations of up to
    max_pairs pairs are added up. Whole pixels first, then a 1/4 pixel
    grid around the best, refined with a parabola."""
    n = tilt_series.shape[1]
    pick = np.unique(np.linspace(0, len(pairs) - 1,
                                 min(max_pairs, len(pairs))).astype(int))
    profiles = [(np.asarray(tilt_series[:, :, pairs[k][0]],
                            dtype=np.float64).mean(axis=0),
                 np.asarray(tilt_series[:, :, pairs[k][1]],
                            dtype=np.float64).mean(axis=0)) for k in pick]

    def total(candidates):
        return sum(_scores(a, b, candidates) for a, b in profiles)

    coarse = np.arange(-np.floor((n - 1) / 2), np.floor((n - 1) / 2) + 1)
    best = coarse[int(np.argmax(total(coarse)))]
    fine = best + np.arange(-6, 7) * 0.25
    scores = total(fine)
    m = int(np.argmax(scores))
    frac = 0.0
    near = scores[m - 1:m + 2]
    if 0 < m < len(scores) - 1 and np.all(np.isfinite(near)):
        left, mid, right = near
        denom = left - 2 * mid + right
        frac = 0.5 * (left - right) / denom if denom != 0 else 0.0
    return float(fine[m] + frac * 0.25), float(scores[m] / len(profiles))


def stitch(tilt_series, angles, axis_offset, pairs=None, progress=None):
    """The 180 degree tilt series (rows, 2R + 1, n/2) and its angles, for
    an axis axis_offset pixels from the detector center. The output's
    axis is at its center column R. A fractional offset resamples both
    halves with linear interpolation. progress(k) is called after each
    pair; returning True stops, and stitch returns None."""
    angles = np.asarray(angles, dtype=np.float64).ravel()
    if pairs is None:
        pairs = checked_pairs(angles)
    rows, n, _ = tilt_series.shape
    half = (n - 1) / 2
    if abs(axis_offset) < 1:
        raise RuntimeError('The axis is at the detector center: this is not '
                           'a half-acquisition scan')
    if abs(axis_offset) > half - 1:
        raise RuntimeError(
            f'The axis must be on the detector: at most {half - 1:.1f} '
            'pixels from its center, so that the two projections of a pair '
            'overlap')
    c = half + axis_offset
    # Axis right of center: the detector sees t from -c to n - 1 - c, the
    # mirrored partner the rest. Left of center: the other way round.
    right = axis_offset > 0
    reach = c if right else (n - 1 - c)          # far side, own detector
    near = (n - 1 - c) if right else c           # overlap half-width
    radius = int(np.floor(reach))
    t = np.arange(-radius, radius + 1, dtype=np.float64)
    sign = 1.0 if right else -1.0
    # Weight of the first projection: 1 on its own side, falling linearly
    # to 0 across the overlap (-near < t < near, where both projections
    # see the sample), 0 beyond it on the partner's side.
    w = np.clip((near - sign * t) / (2 * near), 0.0, 1.0)

    def sampler(pos):
        """Linear interpolation weights for positions pos on n pixels,
        zero outside."""
        ok = (pos >= 0) & (pos <= n - 1)
        i0 = np.clip(np.floor(pos).astype(int), 0, n - 2)
        f = np.where(ok, pos - i0, 0.0)
        return i0, f, ok

    i_own, f_own, ok_own = sampler(c + t)
    i_oth, f_oth, ok_oth = sampler(c - t)
    w_own = np.where(ok_own, w, 0.0)
    w_oth = np.where(ok_oth, 1 - w, 0.0)

    out = np.zeros((rows, len(t), len(pairs)), dtype=np.float32, order='F')
    for k, (i, j) in enumerate(pairs):
        p = np.asarray(tilt_series[:, :, i], dtype=np.float64)
        q = np.asarray(tilt_series[:, :, j], dtype=np.float64)
        own = p[:, i_own] * (1 - f_own) + p[:, i_own + 1] * f_own
        other = q[:, i_oth] * (1 - f_oth) + q[:, i_oth + 1] * f_oth
        out[:, :, k] = own * w_own + other * w_oth
        if progress is not None and progress(k + 1):
            return None
    return out, angles[[i for i, _ in pairs]]


class StitchHalfAcquisitionOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset, axis_offset=0.0):
        """axis_offset: where the rotation axis projects, in pixels from
        the detector center (positive: toward higher y); 0 finds it.
        Every array of the dataset is stitched with the same axis."""
        data = dataset.active_scalars
        angles = dataset.tilt_angles
        if data is None or data.ndim != 3:
            raise RuntimeError('Expected a tilt series')
        if angles is None or len(angles) != data.shape[2]:
            raise RuntimeError('Every projection needs a tilt angle')
        pairs = checked_pairs(angles)
        print(f'{len(pairs)} pairs of projections 180 degrees apart; '
              f'{len(angles) - 2 * len(pairs)} projections left unpaired')
        names = dataset.scalars_names
        self.progress.maximum = len(pairs) * len(names)
        if axis_offset == 0:
            self.progress.message = 'Finding the rotation axis'
            axis_offset, agreement = find_axis(data, pairs)
            print(f'Rotation axis found {axis_offset:.2f} pixels from the '
                  f'detector center (agreement {agreement:.3f}; 1 is '
                  'perfect)')
            if agreement < 0.9:
                print('Warning: the projections 180 degrees apart agree '
                      'poorly about this axis; check it, or enter it')
        self.progress.message = 'Joining opposite projections'
        results = {}
        for m, name in enumerate(names):
            def progress(k, m=m):
                self.progress.value = m * len(pairs) + k
                return self.canceled
            result = stitch(dataset.scalars(name), angles, axis_offset,
                            pairs, progress)
            if result is None:
                return
            results[name], new_angles = result
        for name, array in results.items():
            dataset.set_scalars(name, array)
        dataset.tilt_angles = new_angles
