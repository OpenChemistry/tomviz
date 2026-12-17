###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Tomography geometry and projectors for reconstruction operators.

Cone-beam geometry, voxel-driven backprojection and ray-driven forward
projection, in numpy. The operators that use it run in the Tomviz
application (they declare externalCompatible: false); no existing
operator imports it.

Depends only on numpy, so it can be used and tested without the
application. Backprojection can also run on a GPU through the optional
wgpu package (see webgpu); without it everything runs on the CPU.
"""

from .geometry import ConeGeometry, VolumeGeometry

__all__ = ['ConeGeometry', 'VolumeGeometry']
