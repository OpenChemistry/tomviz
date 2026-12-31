import numpy as np

import tomviz.operators
from tomviz.dataset import Dataset
from tomviz.conebeam import sirt
from tomviz.conebeam.operator_support import (
    build_geometry, build_volume, check_memory,
    projections_from_tilt_series, set_volume, worker_threads)


class ReconConeBeamSIRTOperator(tomviz.operators.CompletableOperator):

    def transform(self, dataset: Dataset, geometry_source: str = 'circular',
                  sod: float = 100.0, sdd: float = 200.0,
                  pixel_size: float = 0.1, offset_u: float = 0.0,
                  offset_v: float = 0.0, clockwise: bool = False,
                  geometry_file: str | None = None, iterations: int = 50,
                  relaxation: float = 1.0, nonnegative: bool = True,
                  update_every: int = 0, volume_size_xy: int = 0,
                  volume_size_axial: int = 0, voxel_size: float = 0.0,
                  max_threads: int = 8,
                  backend: str = 'auto') -> dict[str, Dataset] | None:
        """Cone-beam SIRT reconstruction of a tilt series of projections."""
        projections = projections_from_tilt_series(dataset.active_scalars)
        n_angles, n_v, n_u = projections.shape
        try:
            geom = build_geometry(
                n_angles, n_u, n_v, dataset.tilt_angles, geometry_source,
                sod, sdd, pixel_size, offset_u, offset_v, clockwise,
                geometry_file)
            vol_geom = build_volume(geom, volume_size_xy, volume_size_axial,
                                    voxel_size)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        # The volume, its update and C, then Tomviz's copy: 16 bytes per
        # voxel. The projections, R and the residual: three of the input.
        check_memory(vol_geom, 16, 3 * projections.nbytes)

        self.progress.maximum = 100
        self.progress.value = 0
        child = dataset.create_child_dataset()
        notes = []

        def log(msg: str) -> None:
            notes.append(msg)
            self.progress.message = '; '.join(notes)

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        def iteration(it: int) -> None:
            self.progress.message = '; '.join(
                notes + [f'Iteration {it + 1} of {iterations}'])

        def callback(it: int, x: np.ndarray) -> bool:
            if (update_every > 0 and (it + 1) % update_every == 0 and
                    it + 1 < iterations):
                set_volume(child, x, vol_geom)
                self.progress.data = child
            # Finish: stop early, after this iteration, and keep the
            # volume so far.
            return self.completed

        try:
            vol = sirt(projections, geom, vol_geom, iterations=iterations,
                       relaxation=relaxation, nonnegative=nonnegative,
                       threads=worker_threads(max_threads), backend=backend,
                       progress=progress, should_stop=lambda: self.canceled,
                       callback=callback, log=log, iteration=iteration)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        if vol is None:
            return None
        set_volume(child, vol, vol_geom)
        # A final live update, as the other reconstructions send.
        self.progress.data = child
        return {'reconstruction': child}
