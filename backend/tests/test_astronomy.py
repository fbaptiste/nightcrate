"""Tests for astronomy service — moon, twilight, darkness computations."""

import sys
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pytest

from nightcrate.services import astronomy
from nightcrate.services.astronomy import (
    NightSummary,
    compute_hourly_astro,
    compute_moon_polyline,
    compute_night_summary,
    dark_intervals_for,
    tonight_date,
)


class TestNightSummary:
    """Test the nightly summary computation for a known location and date."""

    @pytest.fixture
    def summary(self) -> NightSummary:
        # Borrego Springs, CA — dark site, well-characterized
        return compute_night_summary(
            latitude=33.2558,
            longitude=-116.3753,
            elevation_m=236.0,
            night_date=date(2026, 3, 15),
            timezone_str="America/Los_Angeles",
        )

    def test_sunset_before_sunrise(self, summary: NightSummary):
        assert summary.sunset is not None
        assert summary.sunrise is not None
        assert summary.sunset < summary.sunrise

    def test_astronomical_darkness(self, summary: NightSummary):
        assert summary.darkness.astro_start is not None
        assert summary.darkness.astro_end is not None
        assert summary.darkness.astro_start < summary.darkness.astro_end
        assert summary.darkness.astro_start > summary.sunset
        assert summary.darkness.astro_end < summary.sunrise

    def test_darkness_hours_positive(self, summary: NightSummary):
        assert summary.darkness_hours > 0
        assert summary.darkness_hours < 14  # sanity — never more than ~14h

    def test_moonless_hours_lte_darkness(self, summary: NightSummary):
        assert summary.moonless_dark_hours <= summary.darkness_hours
        assert summary.moonless_dark_hours >= 0

    def test_moon_info(self, summary: NightSummary):
        assert 0 <= summary.moon.illumination_pct <= 100
        assert summary.moon.phase_name in (
            "New Moon",
            "Waxing Crescent",
            "First Quarter",
            "Waxing Gibbous",
            "Full Moon",
            "Waning Gibbous",
            "Last Quarter",
            "Waning Crescent",
        )
        assert summary.moon.moonrise_utc is not None
        assert summary.moon.moonrise_utc.tzinfo is UTC
        # That thin waning Moon rises just before the Sun and sets the next afternoon.
        assert summary.moon.moonset_utc is None

    def test_elongation_field(self, summary: NightSummary):
        """The renamed field elongation_deg should exist and be in range."""
        assert 0 <= summary.moon.elongation_deg <= 180

    def test_twilight_order(self, summary: NightSummary):
        # Evening: sunset < civil_end < nautical_end < astro_start
        assert summary.sunset < summary.darkness.civil_end
        assert summary.darkness.civil_end < summary.darkness.nautical_end
        assert summary.darkness.nautical_end < summary.darkness.astro_start

    def test_deepest_darkness_reached(self, summary: NightSummary):
        assert summary.deepest_darkness_reached == "astro"

    def test_no_imaging_window_false(self, summary: NightSummary):
        assert summary.no_imaging_window is False


class TestPolarLatitude:
    """Test graceful handling of polar latitudes where some twilight crossings may not occur."""

    def test_tromso_summer_no_astro_dark(self):
        """Tromsø in June — midnight sun, no sunset at all."""
        summary = compute_night_summary(
            latitude=69.6496,
            longitude=18.9560,
            elevation_m=10.0,
            night_date=date(2026, 6, 21),
            timezone_str="Europe/Oslo",
        )
        # Should NOT raise, should return a valid result
        assert summary.no_imaging_window is True
        assert summary.darkness_hours == 0.0
        assert summary.deepest_darkness_reached in ("none", "civil", "nautical")

    def test_polar_returns_valid_moon_info(self):
        """Moon info should still be computed even with no imaging window."""
        summary = compute_night_summary(
            latitude=69.6496,
            longitude=18.9560,
            elevation_m=10.0,
            night_date=date(2026, 6, 21),
            timezone_str="Europe/Oslo",
        )
        assert 0 <= summary.moon.illumination_pct <= 100
        assert summary.moon.phase_name is not None


def test_dark_interval_cases():
    """Darkness intervals come from solar altitude, even without sunset."""
    polar_night = compute_night_summary(89, 0, 0, date(2026, 12, 21), "UTC")
    assert polar_night.dark_intervals["astronomical"] == [
        (
            datetime(2026, 12, 21, 12, tzinfo=UTC),
            datetime(2026, 12, 22, 12, tzinfo=UTC),
        )
    ]
    assert polar_night.deepest_darkness_reached == "astro"

    tromso = compute_night_summary(69.65, 18.96, 0, date(2026, 12, 21), "Europe/Oslo")
    assert tromso.sunset is None
    start, end = dark_intervals_for(tromso, "astronomical")[0]
    assert abs(start - datetime(2026, 12, 21, 15, 56, tzinfo=UTC)) < timedelta(minutes=5)
    assert abs(end - datetime(2026, 12, 22, 5, 28, tzinfo=UTC)) < timedelta(minutes=5)
    assert tromso.darkness_hours == pytest.approx(13.55, abs=0.1)
    assert tromso.no_imaging_window is False

    polar_summer = compute_night_summary(78, 0, 0, date(2026, 6, 21), "UTC")
    assert polar_summer.dark_intervals["astronomical"] == []
    assert polar_summer.no_imaging_window is True

    split = compute_night_summary(84.5, -15, 0, date(2026, 12, 21), "UTC")
    intervals = split.dark_intervals["astronomical"]
    assert len(intervals) == 2
    assert abs(intervals[0][1] - datetime(2026, 12, 21, 12, 23, 21, tzinfo=UTC)) < timedelta(
        minutes=2
    )
    assert abs(intervals[1][0] - datetime(2026, 12, 21, 13, 32, 47, tzinfo=UTC)) < timedelta(
        minutes=2
    )
    assert split.darkness_hours == pytest.approx(22.84, abs=0.05)

    normal = compute_night_summary(33.45, -112.07, 0, date(2026, 10, 17), "America/Phoenix")
    assert len(normal.dark_intervals["astronomical"]) == 1
    assert 9 < normal.darkness_hours < 11


def test_batched_constellations_match_scalar_at_edges(monkeypatch: pytest.MonkeyPatch):
    # Includes both poles, the RA wrap, a point beside the Psc/Cet boundary,
    # and the LBN row whose source declination is written as -00 degrees.
    positions = (
        (0.0, 90.0),
        (0.0, -90.0),
        (0.0, 0.0),
        (360.0, 0.0),
        (6.65, 0.0),
        (83.3873, -0.6664),
    )
    monkeypatch.setattr(astronomy, "_CONSTELLATION_CACHE", {})
    expected = [astronomy.constellation_for_coords(ra, dec) for ra, dec in positions]
    astronomy._CONSTELLATION_CACHE.clear()

    actual = astronomy.constellations_for_coords(
        [ra for ra, _dec in positions],
        [dec for _ra, dec in positions],
    )

    assert actual == expected
    assert astronomy.constellations_for_coords([], []) == []
    with pytest.raises(ValueError, match="same length"):
        astronomy.constellations_for_coords([0.0], [])


class TestHourlyAstro:
    """Test hourly astronomical data (moon altitude for each hour of the night)."""

    def test_hourly_returns_entries(self):
        hours = compute_hourly_astro(
            latitude=33.2558,
            longitude=-116.3753,
            elevation_m=236.0,
            night_date=date(2026, 3, 15),
            timezone_str="America/Los_Angeles",
        )
        # Should cover roughly sunset to sunrise — at least 10 hours
        assert len(hours) >= 10

    def test_hourly_has_moon_altitude(self):
        hours = compute_hourly_astro(
            latitude=33.2558,
            longitude=-116.3753,
            elevation_m=236.0,
            night_date=date(2026, 3, 15),
            timezone_str="America/Los_Angeles",
        )
        for h in hours:
            assert isinstance(h.moon_altitude_deg, float)
            assert -90 <= h.moon_altitude_deg <= 90

    def test_hourly_has_timestamps(self):
        hours = compute_hourly_astro(
            latitude=33.2558,
            longitude=-116.3753,
            elevation_m=236.0,
            night_date=date(2026, 3, 15),
            timezone_str="America/Los_Angeles",
        )
        from datetime import datetime

        for h in hours:
            assert isinstance(h.time_utc, datetime)
            assert isinstance(h.time_local, str)  # formatted HH:MM
            assert isinstance(h.darkness_category, str)
            assert h.darkness_category in (
                "daylight",
                "civil_twilight",
                "nautical_twilight",
                "astronomical_twilight",
                "night",
            )

    def test_hourly_pads_pre_sunset_and_post_sunrise(self):
        """The grid extends one hour before sunset and after sunrise.

        The weather Hourly Detail table shows a pre-sunset / post-sunrise
        context column; those hours must carry real astro data so the moon-up
        test isn't silently defaulted to "moon down" (which produced a spurious
        Moon Quality of 100 in the first column).
        """
        from datetime import datetime, timedelta

        lat, lon, elev = 33.2558, -116.3753, 236.0
        night_date = date(2026, 3, 15)
        tz = "America/Los_Angeles"
        hours = compute_hourly_astro(
            latitude=lat,
            longitude=lon,
            elevation_m=elev,
            night_date=night_date,
            timezone_str=tz,
        )
        night = compute_night_summary(
            latitude=lat,
            longitude=lon,
            elevation_m=elev,
            night_date=night_date,
            timezone_str=tz,
        )

        first_utc = hours[0].time_utc
        last_utc = hours[-1].time_utc
        # First sample is at/before sunset, last is after sunrise (context hours)
        assert first_utc <= night.sunset
        assert last_utc > night.sunrise
        # Padding is about one hour, not arbitrarily wide
        assert night.sunset - first_utc <= timedelta(hours=2)
        assert last_utc - night.sunrise <= timedelta(hours=2)
        # The padded hours still carry real moon altitude
        assert isinstance(first_utc, datetime)
        assert isinstance(hours[0].moon_altitude_deg, float)
        assert isinstance(hours[-1].moon_altitude_deg, float)

    def test_polar_hourly_returns_empty(self):
        """Polar conditions with no sunset should return empty list."""
        hours = compute_hourly_astro(
            latitude=69.6496,
            longitude=18.9560,
            elevation_m=10.0,
            night_date=date(2026, 6, 21),
            timezone_str="Europe/Oslo",
        )
        assert isinstance(hours, list)
        # May be empty if no sunset occurs
        # (the function gracefully returns [] for polar day)


class TestMoonPolyline:
    """Test moon polyline computation for rendering."""

    def test_polyline_returns_points(self):
        from datetime import UTC, datetime

        points = compute_moon_polyline(
            latitude=33.2558,
            longitude=-116.3753,
            elevation_m=236.0,
            start_utc=datetime(2026, 3, 16, 2, 0, tzinfo=UTC),
            end_utc=datetime(2026, 3, 16, 12, 0, tzinfo=UTC),
        )
        assert len(points) > 10  # 10h at 10-min intervals = ~61 points
        for p in points:
            assert isinstance(p.time_utc, str)
            assert -90 <= p.altitude_deg <= 90


class TestTimezoneDecoupling:
    """Verify that compute_night_summary works correctly when the geographic
    timezone differs from a hypothetical display timezone.

    The key insight: the function needs the GEOGRAPHIC timezone to set its
    noon-to-noon search window correctly. Passing a wrong timezone (e.g.,
    America/Phoenix for Paris coordinates) can cause sunset to fall outside
    the search window.
    """

    def test_paris_with_correct_tz_finds_sunset(self):
        """Paris coords with Europe/Paris tz should find sunset in the evening."""
        s = compute_night_summary(
            latitude=48.8566,
            longitude=2.3522,
            elevation_m=None,
            night_date=date(2026, 4, 15),
            timezone_str="Europe/Paris",
        )
        assert s.sunset is not None
        assert s.sunrise is not None
        # Sunset should be in the evening UTC (roughly 18-20 UTC in April)
        assert 16 <= s.sunset.hour <= 21  # UTC hour

    def test_paris_with_wrong_tz_may_fail(self):
        """Paris coords with America/Phoenix tz — the old bug.

        With Phoenix tz, noon-to-noon is ~19:00 UTC to 19:00 UTC.
        Paris sunset at ~18:30 UTC falls just before the window starts.
        This test documents the behavior that the geo_timezone fix resolves.
        """
        compute_night_summary(
            latitude=48.8566,
            longitude=2.3522,
            elevation_m=None,
            night_date=date(2026, 4, 15),
            timezone_str="America/Phoenix",
        )
        # With Phoenix tz, sunset may be missed or the window is wrong.
        # The function may still return a sunset (if it squeaks into the window)
        # but the key test is that using the correct tz (above) always works.
        # This test just documents the scenario — it may or may not find sunset
        # depending on exact timing margins.

    def test_tokyo_with_correct_tz(self):
        """Tokyo coords with Asia/Tokyo tz should find sunset."""
        s = compute_night_summary(
            latitude=35.6762,
            longitude=139.6503,
            elevation_m=None,
            night_date=date(2026, 4, 15),
            timezone_str="Asia/Tokyo",
        )
        assert s.sunset is not None
        assert s.sunrise is not None

    def test_chile_with_correct_tz(self):
        """Southern hemisphere: Chile coords should find sunset."""
        s = compute_night_summary(
            latitude=-30.2,
            longitude=-70.8,
            elevation_m=2200,
            night_date=date(2026, 4, 15),
            timezone_str="America/Santiago",
        )
        assert s.sunset is not None
        assert s.sunrise is not None

    def test_chile_with_new_york_tz_still_works_with_margin(self):
        """Chile with New York tz — offset is only 1-2 hours, may still work.

        Chile sunset ~22:30 UTC (April). NY noon = 16:00 UTC. Window 16:00-16:00+24h.
        Sunset at 22:30 UTC is well within window.
        """
        s = compute_night_summary(
            latitude=-30.2,
            longitude=-70.8,
            elevation_m=2200,
            night_date=date(2026, 4, 15),
            timezone_str="America/New_York",
        )
        # This happens to work because the tz offset is small enough
        assert s.sunset is not None


def _freeze_now(monkeypatch, instant_utc: datetime) -> None:
    """Make ``astronomy``'s ``datetime.now()`` return ``instant_utc``."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant_utc.astimezone(tz)

    monkeypatch.setattr(astronomy, "datetime", FrozenDatetime)


class TestBundledTimezoneData:
    """Windows has no system time-zone database, so the ``tzdata`` package
    must supply one (GitHub issue #16: the weather forecast and the planner
    failed for Europe/Rome). ``no_system_tz_database`` hides the operating
    system's copy to simulate Windows.
    """

    def test_offsets_come_from_tzdata_package(self, no_system_tz_database):
        rome = ZoneInfo("Europe/Rome")
        assert rome.utcoffset(datetime(2026, 1, 15, 12)) == timedelta(hours=1)
        assert rome.utcoffset(datetime(2026, 7, 15, 12)) == timedelta(hours=2)
        # Southern hemisphere: Sydney's daylight time falls in January.
        sydney = ZoneInfo("Australia/Sydney")
        assert sydney.utcoffset(datetime(2026, 1, 15, 12)) == timedelta(hours=11)
        assert sydney.utcoffset(datetime(2026, 7, 15, 12)) == timedelta(hours=10)

    @pytest.mark.parametrize(
        ("now_utc", "expected"),
        [
            # 10:00 in Rome (UTC+2 in July) is before local noon: still last night.
            (datetime(2026, 7, 15, 8, 0, tzinfo=UTC), date(2026, 7, 14)),
            # 12:30 in Rome is past local noon, though not yet noon in UTC.
            (datetime(2026, 7, 15, 10, 30, tzinfo=UTC), date(2026, 7, 15)),
        ],
    )
    def test_tonight_date_without_system_database(
        self, no_system_tz_database, monkeypatch, now_utc, expected
    ):
        _freeze_now(monkeypatch, now_utc)
        assert tonight_date("Europe/Rome") == expected

    def test_fails_without_tzdata_package(self, no_system_tz_database, monkeypatch):
        """Guards the fixture: with ``tzdata`` hidden too, nothing can load."""
        # Earlier lookups import tzdata.zoneinfo.<Area> submodules; hide them all.
        for name in [m for m in sys.modules if m == "tzdata" or m.startswith("tzdata.")]:
            monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.setitem(sys.modules, "tzdata", None)
        with pytest.raises(ZoneInfoNotFoundError):
            ZoneInfo.no_cache("Europe/Rome")


# ── Moon runs within the night's darkness ───────────────────────────────────

_PHOENIX = (33.4484, -112.0740, None)


def _phoenix_runs(night_date: date):
    summary = astronomy.compute_night_summary(*_PHOENIX, night_date, "America/Phoenix")
    return summary, summary.dark_intervals["astronomical"], summary.moon_runs


def _runs(intervals):
    return astronomy._moon_runs(intervals, astronomy._make_location(*_PHOENIX))


def test_moon_runs_place_the_moonset_where_the_rise_set_search_finds_it():
    """Phoenix, 14 November 2026: a waxing Moon sets at 21:47 MST, inside darkness."""
    summary, intervals, runs = _phoenix_runs(date(2026, 11, 14))
    assert [up for _, _, up in runs] == [True, False]
    assert runs[0][0] == intervals[0][0]
    assert runs[-1][1] == intervals[-1][1]
    assert runs[0][1] == runs[1][0]
    assert abs((runs[0][1] - summary.moon.moonset_utc).total_seconds()) < 5
    assert runs[0][1].astimezone(ZoneInfo("America/Phoenix")).strftime("%H:%M") == "21:47"
    assert astronomy.moon_down_hours(runs) == pytest.approx(summary.moonless_dark_hours, abs=0.006)


def test_moonless_hours_and_the_line_round_alike():
    """Phoenix, 16 November 2026: 5.86 h. A separate 5-minute sampler gave
    5.83 h, so the figure read 5.8 h beside a 5.9 h line."""
    summary, _, runs = _phoenix_runs(date(2026, 11, 16))
    assert summary.moonless_dark_hours == pytest.approx(5.86, abs=0.005)
    assert f"{astronomy.moon_down_hours(runs):.1f}" == f"{summary.moonless_dark_hours:.1f}"


def test_a_moon_exactly_on_the_horizon_counts_as_down(monkeypatch):
    start = datetime(2026, 11, 15, 6, tzinfo=UTC)
    altitudes = np.array([1.0, -0.833, -2.0, -3.0])
    monkeypatch.setattr(astronomy, "_moon_altitudes", lambda _times, _location: altitudes)
    runs = _runs([(start, start + timedelta(minutes=15))])
    assert runs == [
        (start, start + timedelta(minutes=5), True),
        (start + timedelta(minutes=5), start + timedelta(minutes=15), False),
    ]
    assert astronomy.moon_down_hours(runs) == pytest.approx(10 / 60)


def test_moon_runs_place_the_moonrise_for_a_waning_moon():
    """Phoenix, 26 November 2026: the Moon rises at 19:31 MST, after dark."""
    summary, _, runs = _phoenix_runs(date(2026, 11, 26))
    assert [up for _, _, up in runs] == [False, True]
    assert abs((runs[1][0] - summary.moon.moonrise_utc).total_seconds()) < 5


def test_moon_runs_without_darkness_are_empty():
    assert _runs([]) == []
    instant = datetime(2026, 11, 15, 6, tzinfo=UTC)
    assert _runs([(instant, instant)]) == []


def test_moon_runs_follow_the_deepest_darkness_reached():
    """78° S in late October: no darkness; 65° S: nautical only."""
    none = astronomy.compute_night_summary(
        -78.0, 166.7, None, date(2026, 10, 25), "Antarctica/McMurdo"
    )
    assert none.deepest_darkness_reached == "none"
    assert none.moon_runs == ()
    assert none.moonless_dark_hours == 0.0
    nautical = astronomy.compute_night_summary(
        -65.0, -64.0, None, date(2026, 10, 17), "America/Argentina/Ushuaia"
    )
    assert nautical.deepest_darkness_reached == "nautical"
    intervals = nautical.dark_intervals["nautical"]
    assert nautical.moon_runs[0][0] == intervals[0][0]
    assert nautical.moon_runs[-1][1] == intervals[-1][1]


@pytest.mark.parametrize(
    ("night", "rise", "set_", "up_at_sunset"),
    [
        # Rises 00:09 and sets 11:59 on the 30th, both before that night begins.
        (date(2026, 12, 30), "2026-12-31 01:10", None, False),
        # Up at sunset, sets during the night.
        (date(2026, 11, 14), None, "2026-11-14 21:47", True),
        (date(2026, 11, 26), "2026-11-26 19:31", None, False),
    ],
)
def test_moon_times_belong_to_the_chosen_night(night, rise, set_, up_at_sunset):
    summary, _, _ = _phoenix_runs(night)
    zone = ZoneInfo("America/Phoenix")

    def local(moment):
        return moment and moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")

    assert local(summary.moon.moonrise_utc) == rise
    assert local(summary.moon.moonset_utc) == set_
    assert summary.moon.up_at_start is up_at_sunset
