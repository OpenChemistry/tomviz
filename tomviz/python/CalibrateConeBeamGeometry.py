import numpy as np

import tomviz.operators
import tomviz.utils
from tomviz.dataset import Dataset
from tomviz.conebeam.calibration import calibrate
from tomviz.conebeam.operator_support import worker_threads


class CalibrateConeBeamGeometryOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, sod: float = 100.0,
                  sdd: float = 200.0, pixel_size: float = 0.1,
                  offset_u: float = 0.0, offset_v: float = 0.0,
                  tilt: float = 0.0, clockwise: bool = False,
                  fit: str = 'both', offset_range: float = 10.0,
                  tilt_range: float = 3.0, binning: int = 0,
                  max_threads: int = 8,
                  backend: str = 'auto') -> dict | None:
        """Find the detector offset across the axis and the detector tilt
        of a circular cone-beam scan. The data is left unchanged."""
        fits = {'both': ('offset_u', 'tilt'), 'offset_u': ('offset_u',)}
        if fit not in fits:
            raise RuntimeError(f'Unknown fit {fit!r}; choose "both" or '
                               '"offset_u"')
        angles = dataset.tilt_angles
        scalars = dataset.active_scalars
        if scalars is None or scalars.ndim != 3:
            raise RuntimeError('Expected a stack of projections')
        # A view in (angle, v, u) order: calibrate bins it a few
        # projections at a time, so the scan is not copied whole.
        projections = np.moveaxis(scalars, 2, 0)
        if angles is None or len(angles) != len(projections):
            raise RuntimeError('Every projection needs a tilt angle (degrees)')

        self.progress.maximum = 100
        self.progress.value = 0
        notes = []

        def log(msg: str) -> None:
            notes.append(msg)
            self.progress.message = '; '.join(notes)

        def progress(done: int, total: int) -> None:
            self.progress.value = int(round(100 * done / total))

        try:
            res = calibrate(
                projections, angles, sod, sdd, pixel_size, pixel_size,
                offset_u=offset_u, offset_v=offset_v, tilt=tilt,
                clockwise=clockwise, fit=fits[fit],
                offset_range=offset_range, tilt_range=tilt_range,
                binning=binning, threads=worker_threads(max_threads),
                backend=backend, progress=progress,
                should_stop=lambda: self.canceled, log=log)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if res is None:
            return None

        message = (f"Detector offset across the axis: {res['offset_u']:.2f} "
                   f"pixels; detector tilt: {res['tilt']:.3f} degrees. "
                   'Enter these in Cone-Beam FDK.')
        if res['at_edge']:
            message += (' Found at the edge of the search range: widen it '
                        'or start nearer, and run again.')
        print(message)
        self.progress.message = message
        table = np.array([[res['offset_u'], res['tilt']]])
        return {'geometry': tomviz.utils.make_spreadsheet(
            ['Detector Offset Across the Axis (pixels)',
             'Detector Tilt (degrees)'], table)}
