###############################################################################
# This source file is part of the Tomviz project, https://tomviz.org/.
# It is released under the 3-Clause BSD License, see "LICENSE".
###############################################################################
"""Cone-beam X-ray CT: FDK reconstruction.

Builds on tomviz.projectors for the geometry and backprojection. Depends
only on numpy (and scipy's FFT when available), never on the Tomviz
application.
"""

from .fdk import fdk

__all__ = ['fdk']
