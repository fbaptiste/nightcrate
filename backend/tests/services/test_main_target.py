"""Which object a solved picture is taken to be of. Catalog sizes, public data."""

import pytest

from nightcrate.services.image_annotation_models import AnnotatedDso
from nightcrate.services.main_target import pick_main_target

WIDTH, HEIGHT, SCALE = 6000, 4000, 2.0  # 200 x 133 arcmin


def _dso(index, name, common, arcmin_from_centre, size):
    return AnnotatedDso(
        id=index,
        primary_designation=name,
        common_name=common,
        obj_type="Neb",
        type_group="nebula",
        ra_deg=0,
        dec_deg=0,
        pixel_x=WIDTH / 2 + arcmin_from_centre * 60 / SCALE,
        pixel_y=HEIGHT / 2,
        maj_axis_arcmin=size,
    )


@pytest.mark.parametrize(
    ("objects", "expected"),
    [
        # A tiny Herbig-Haro object and the large nebula behind are both nearer.
        (
            [
                ("HH 249", None, 1.0, None),
                ("IC 434", None, 5.4, 90.0),
                ("B 33", "Horsehead Nebula", 5.8, 6.0),
                ("NGC 2024", "Flame Nebula", 37.6, 30.0),
            ],
            "B 33",
        ),
        ([("LDN 1366", None, 16.0, None), ("IC 1805", "Heart Nebula", 18.8, 60.0)], "IC 1805"),
        (
            [
                ("M 32", None, 24.7, 7.7),
                ("M 110", None, 36.0, 16.2),
                ("M 31", "Andromeda Galaxy", 0.6, 177.8),
            ],
            "M 31",
        ),
        ([("IC 2710", None, 2.0, None), ("M 65", None, 16.1, 7.6)], "M 65"),
        # Within a group, size outweighs a small difference in distance.
        ([("NGC 1", None, 2.0, 1.0), ("NGC 2", None, 10.0, 100.0)], "NGC 2"),
        # Nothing well known: the nearest still wins.
        ([("LDN 1", None, 30.0, None), ("LDN 2", None, 3.0, None)], "LDN 2"),
        # "M" must be Messier, not any name that starts with it.
        ([("MCG +07-02-013", None, 0.0, 1.5), ("NGC 206", None, 40.0, None)], "NGC 206"),
    ],
)
def test_main_target(objects, expected):
    dsos = [_dso(i, *item) for i, item in enumerate(objects)]
    for order in (dsos, dsos[::-1]):
        assert pick_main_target(order, WIDTH, HEIGHT, SCALE).primary_designation == expected


def test_without_an_image_scale_only_group_and_distance_count():
    dsos = [_dso(1, "NGC 1", None, 9.0, 90.0), _dso(2, "NGC 2", None, 3.0, 1.0)]
    assert pick_main_target(dsos, WIDTH, HEIGHT, None).id == 2


def test_no_objects_no_target():
    assert pick_main_target([], WIDTH, HEIGHT, SCALE) is None
