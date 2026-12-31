"""Pick the likely main target among the objects in a solved picture."""

from __future__ import annotations

import math
import re

from nightcrate.services.image_annotation_models import AnnotatedDso

_MESSIER = re.compile(r"M \d")
_WELL_KNOWN = re.compile(r"(NGC|IC|Sh2|C)[ -]?\d")


def pick_main_target(
    dsos: list[AnnotatedDso], width: int, height: int, scale_arcsec: float | None
) -> AnnotatedDso | None:
    """Prefer well-known objects, then large ones near the centre.

    The nearest object to the centre is often a faint knot or dark cloud inside
    the nebula the picture is of. So Messier and named objects come first, then
    NGC, IC, Sharpless and Caldwell, then everything else. Within a group, being
    as large as the frame outweighs being half way to its corner.
    """
    half_diagonal = math.hypot(width, height) / 2
    short_side_arcmin = min(width, height) * (scale_arcsec or 0.0) / 60

    def rank(dso: AnnotatedDso) -> tuple[int, float, int]:
        name = dso.primary_designation
        if dso.common_name or _MESSIER.match(name):
            group = 0
        elif _WELL_KNOWN.match(name):
            group = 1
        else:
            group = 2
        distance = math.hypot(dso.pixel_x - width / 2, dso.pixel_y - height / 2) / half_diagonal
        size = 0.0
        if short_side_arcmin > 0:
            size = min(1.0, (dso.maj_axis_arcmin or 0.0) / short_side_arcmin)
        return group, distance - 0.5 * size, dso.id

    return min(dsos, key=rank, default=None)
