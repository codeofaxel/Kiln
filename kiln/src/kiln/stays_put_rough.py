"""A rough look at whether a part is tall and thin, for when nobody could ask.

Whether a part stays put on the plate while it prints is answered by Kiln's
servers (:mod:`kiln._pro_stands_bridge`).  When that answer cannot be had
(this computer is offline, Kiln is signed out, the servers did not answer),
this module looks at the part's outer size alone and says one of two things:
it is tall and thin, or nothing.  It never says a part stays put.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: A part more than this many times taller than the shorter side of its
#: footprint is called tall and thin.
TALL_FOR_ITS_FOOTPRINT = 5.0

__all__ = ["TALL_FOR_ITS_FOOTPRINT", "looks_tall_and_thin"]


def looks_tall_and_thin(model_path: str) -> bool | None:
    """Whether the part at *model_path* is tall and thin by its outer size.

    ``None`` when the file cannot be read or has no size to speak of: no
    look was had.  ``False`` is not an all-clear, only nothing to flag.
    Never raises.
    """
    try:
        from kiln.mesh_frame import load_mesh

        bounds = load_mesh(str(model_path), force="mesh").bounds
        across_x, across_y, tall = (float(bounds[1][i] - bounds[0][i]) for i in range(3))
    except Exception:  # noqa: BLE001 -- an unreadable file is no look, never a traceback
        logger.debug("rough look: the file was not read", exc_info=True)
        return None
    footprint = min(across_x, across_y)
    if not (footprint > 0 and tall > 0):
        return None
    return tall > TALL_FOR_ITS_FOOTPRINT * footprint
