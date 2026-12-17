import tomviz.operators
from tomviz.dataset import Dataset
from tomviz.conebeam import fdk
from tomviz.conebeam.operator_support import (
    build_geometry, build_volume, projections_from_tilt_series, set_volume,
    worker_threads)


class ReconConeBeamFDKOperator(tomviz.operators.CancelableOperator):

    def transform(self, dataset: Dataset, geometry_source: str = 'circular',
                  sod: float = 100.0, sdd: float = 200.0,
                  pixel_size: float = 0.1, offset_u: float = 0.0,
                  offset_v: float = 0.0, tilt: float = 0.0,
                  clockwise: bool = False,
                  geometry_file: str | None = None,
                  filter_name: str = 'ram-lak', short_scan: str = 'auto',
                  volume_size_xy: int = 0, volume_size_axial: int = 0,
                  voxel_size: float = 0.0,
                  max_threads: int = 8,
                  backend: str = 'auto') -> dict[str, Dataset] | None:
        """Cone-beam FDK reconstruction of a tilt series of projections."""
        shorts = {'auto': 'auto', 'on': True, 'off': False,
                  True: True, False: False}
        if short_scan not in shorts:
            raise RuntimeError(f'Unknown short_scan {short_scan!r}; choose '
                               "'auto', 'on' or 'off'")
        projections = projections_from_tilt_series(dataset.active_scalars)
        n_angles, n_v, n_u = projections.shape
        try:
            geom = build_geometry(
                n_angles, n_u, n_v, dataset.tilt_angles, geometry_source,
                sod, sdd, pixel_size, offset_u, offset_v, clockwise,
                geometry_file, tilt)
            vol_geom = build_volume(geom, volume_size_xy, volume_size_axial,
                                    voxel_size)
        except ValueError as e:
            raise RuntimeError(str(e)) from e

        self.progress.maximum = 100
        self.progress.value = 0
        notes = []

        def log(msg: str) -> None:
            notes.append(msg)
            self.progress.message = '; '.join(notes)

        def progress(fraction: float) -> None:
            self.progress.value = int(round(100 * fraction))

        vol = fdk(projections, geom, vol_geom, filter_name=filter_name,
                  short_scan=shorts[short_scan],
                  threads=worker_threads(max_threads), backend=backend,
                  progress=progress,
                  should_stop=lambda: self.canceled, log=log,
                  overwrite=True)
        # Filtered in place: of no further use, and as big as the input
        del projections
        if vol is None:
            return None

        child = dataset.create_child_dataset()
        set_volume(child, vol, vol_geom)
        return {'reconstruction': child}
