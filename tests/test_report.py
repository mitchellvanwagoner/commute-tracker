from datetime import date, datetime, timedelta, timezone
from statistics import mean
from urllib.parse import parse_qs, urlparse

import pytest

from commute_tracker.config import Route
from commute_tracker.db import Database
from commute_tracker.report import (
    blend_profiles,
    build_report,
    classify,
    directions_url,
    weekday_curves,
)

TZ = timezone(timedelta(hours=-8))


@pytest.fixture()
def route():
    return Route.from_dict(
        {
            "name": "Morning commute",
            "origin": "1600 Amphitheatre Pkwy, Mountain View, CA",
            "destination": "1 Ferry Building, San Francisco, CA",
            "window_start": "07:00",
            "window_end": "09:00",
            "timezone": "UTC",
        }
    )


@pytest.fixture()
def db(tmp_path):
    return Database(tmp_path / "report.db")


def add_day(db, route, day: date, seconds_list):
    for index, seconds in enumerate(seconds_list):
        db.record_sample(
            route_id=route.id,
            route_name=route.name,
            origin=route.origin,
            destination=route.destination,
            local_dt=datetime(day.year, day.month, day.day, 7, tzinfo=TZ)
            + timedelta(minutes=15 * index),
            duration_seconds=seconds,
            distance_meters=40000,
        )


def seed_baseline(db, route, today, daily_averages):
    """Give each prior weekday a single sample equal to that day's average."""
    for offset, average in enumerate(daily_averages, start=1):
        add_day(db, route, today - timedelta(days=offset), [average])


def test_directions_url_is_a_universal_maps_link():
    url = directions_url("1600 Amphitheatre Pkwy", "1 Ferry Building, SF")
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    assert parsed.netloc == "www.google.com"
    assert parsed.path == "/maps/dir/"
    assert params["api"] == ["1"]
    assert params["origin"] == ["1600 Amphitheatre Pkwy"]
    assert params["destination"] == ["1 Ferry Building, SF"]
    assert params["travelmode"] == ["driving"]


@pytest.mark.parametrize(
    ("z_score", "expected"),
    [
        (2.0, "red"),
        (1.01, "red"),
        (0.5, "yellow"),
        (-0.5, "yellow"),
        (-1.5, "green"),
        (None, "grey"),
    ],
)
def test_classify_maps_z_scores_to_traffic_lights(z_score, expected):
    assert classify(z_score) == expected


def test_a_slow_day_against_a_steady_baseline_is_red(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830, 1770, 1810, 1790, 1820])
    add_day(db, route, today, [2400])

    report = build_report(db, route, today=today)
    assert report.severity == "red"
    assert report.z_score > 1
    assert report.delta_seconds > 0
    assert "slower" in report.title()


def test_a_fast_day_is_green(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830, 1770, 1810, 1790, 1820])
    add_day(db, route, today, [1400])

    report = build_report(db, route, today=today)
    assert report.severity == "green"
    assert "faster" in report.title()


def test_an_ordinary_day_is_yellow(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1900, 1700, 1850, 1750, 1800])
    add_day(db, route, today, [1810])

    report = build_report(db, route, today=today)
    assert report.severity == "yellow"
    assert report.label == "A typical day"


def test_a_noisy_route_needs_a_bigger_slip_to_go_red(db, route):
    """Same average, same day, wider spread: 40 minutes is no longer an alarm.

    The steady-baseline test above calls the identical 2400s day red; here the
    route swings by ten minutes either way as a matter of course, so it does not.
    """
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1100, 2500, 1400, 2200, 1250, 2350])
    add_day(db, route, today, [2400])

    report = build_report(db, route, today=today)
    assert report.baseline_avg_seconds == 1800  # the same mean as the steady route
    assert report.severity == "yellow"


def test_a_short_history_reports_grey_rather_than_guessing(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830])
    add_day(db, route, today, [3600])

    report = build_report(db, route, today=today)
    # Today has data, but nothing trustworthy to judge it against, so the report
    # says so rather than guessing at a severity.
    assert report.severity == "grey"
    assert report.z_score is None
    assert report.baseline_avg_seconds is None
    assert "building a baseline" in report.body()


def test_no_samples_today_is_grey_and_says_so(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830, 1770, 1810, 1790, 1820])

    report = build_report(db, route, today=today)
    assert report.severity == "grey"
    assert report.has_data is False
    assert "no samples today" in report.title()
    assert "No commute samples" in report.body()


def test_baseline_excludes_today(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1800, 1800, 1800, 1800, 1800])
    add_day(db, route, today, [3600])

    report = build_report(db, route, today=today)
    assert report.baseline_avg_seconds == 1800
    assert report.baseline_days == 6
    assert report.avg_seconds == 3600


def test_report_body_lists_today_normal_and_the_delta(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830, 1770, 1810, 1790, 1820])
    add_day(db, route, today, [2100, 2400])

    body = build_report(db, route, today=today).body()
    assert "Today" in body
    assert "Normal" in body
    assert "vs normal" in body


def test_as_dict_carries_the_colour_and_the_maps_link(db, route):
    today = date(2026, 2, 10)
    seed_baseline(db, route, today, [1800, 1830, 1770, 1810, 1790, 1820])
    add_day(db, route, today, [2400])

    payload = build_report(db, route, today=today).as_dict()
    assert payload["color"] == "#d03b3b"
    assert payload["severity"] == "red"
    assert payload["maps_url"].startswith("https://www.google.com/maps/dir/")
    assert payload["label"] == "Busier than normal"


# A window that climbs from 20 to 40 minutes, sampled every 15 minutes from 07:00:
# every day averages 30 minutes, but its first samples are always the fastest.
CLIMB = [1200, 1500, 1800, 2100, 2400]


def seed_climbing_baseline(db, route, today, days=6):
    for offset in range(1, days + 1):
        wobble = 20 * (offset % 3 - 1)
        add_day(db, route, today - timedelta(days=offset), [s + wobble for s in CLIMB])


def test_an_early_morning_running_above_the_usual_curve_is_red(db, route):
    """The morning is still cheap in absolute terms, but dearer than usual for the hour.

    Averaged as-is, the first two samples (27.5 min) sit well under a 30 minute
    baseline and would read green. Against what 07:00 and 07:15 usually cost,
    they run about 22% heavy, and the rest of the curve is projected as such.
    """
    today = date(2026, 2, 10)
    seed_climbing_baseline(db, route, today)
    add_day(db, route, today, [1500, 1800])

    report = build_report(db, route, today=today)
    scale = (1200 * 1500 + 1500 * 1800) / (1200**2 + 1500**2)
    assert report.avg_seconds == 1650
    assert report.in_progress
    assert report.curve_scale == pytest.approx(scale)
    expected = (1500 + 1800 + scale * (1800 + 2100 + 2400)) / 5
    assert report.projected_avg_seconds == pytest.approx(expected, abs=1)
    assert report.severity == "red"
    assert report.title().startswith("\U0001f534 Morning commute: on track for 37 min")
    assert "On track for 36.6 min" in report.body()
    assert "22% above the usual curve" in report.body()


def test_an_early_morning_on_the_usual_curve_is_yellow(db, route):
    today = date(2026, 2, 10)
    seed_climbing_baseline(db, route, today)
    add_day(db, route, today, [1200, 1500])

    report = build_report(db, route, today=today)
    assert report.projected_avg_seconds == pytest.approx(1800, abs=10)
    assert report.severity == "yellow"


def test_a_day_climbing_faster_than_usual_keeps_pulling_away(db, route):
    """1.2x the usual curve: the gap is 4 minutes at 07:00 but 8 by 08:00.

    Scaling the curve, rather than shifting it, is what carries the slope
    forward -- a day climbing more steeply than normal keeps doing so.
    """
    today = date(2026, 2, 10)
    seed_climbing_baseline(db, route, today)
    add_day(db, route, today, [1440, 1800, 2160])

    report = build_report(db, route, today=today)
    assert report.curve_scale == pytest.approx(1.2)
    points = report.projection
    assert [p["measured"] for p in points] == [True, True, True, False, False]
    assert points[3]["seconds"] == pytest.approx(2520)
    assert points[4]["seconds"] == pytest.approx(2880)


def test_a_finished_day_is_scored_on_what_it_actually_measured(db, route):
    today = date(2026, 2, 10)
    seed_climbing_baseline(db, route, today)
    add_day(db, route, today, [1300, 1600, 1900, 2200, 2500])

    report = build_report(db, route, today=today)
    assert not report.in_progress
    assert report.projected_avg_seconds == report.avg_seconds == 1900
    assert "on track" not in report.title()
    assert "On track" not in report.body()


def test_old_sample_times_outside_the_window_are_not_projected(db, route):
    today = date(2026, 2, 10)
    seed_climbing_baseline(db, route, today)
    # A time the route no longer samples (the window ends at 09:00).
    for offset in range(1, 7):
        day = today - timedelta(days=offset)
        db.record_sample(
            route_id=route.id,
            route_name=route.name,
            origin=route.origin,
            destination=route.destination,
            local_dt=datetime(day.year, day.month, day.day, 9, 30, tzinfo=TZ),
            duration_seconds=5000,
            distance_meters=40000,
        )
    add_day(db, route, today, [1200])

    report = build_report(db, route, today=today)
    assert "09:30" not in [p["local_time"] for p in report.projection]


def test_a_sharp_peak_is_projected_at_full_height(db, route):
    """Nine times with one spike, which a smoothed curve would flatten."""
    today = date(2026, 2, 10)
    spike = [1500, 1500, 1500, 1500, 3000, 1500, 1500, 1500, 1500]
    for offset in range(1, 7):
        add_day(db, route, today - timedelta(days=offset), spike)
    add_day(db, route, today, [1650, 1650])

    report = build_report(db, route, today=today)
    assert [p["seconds"] for p in report.projection] == pytest.approx([1.1 * s for s in spike])


# --- Weekday curves -------------------------------------------------------

THURSDAY = date(2026, 2, 12)
LIGHT = [1200, 1260, 1320, 1260, 1200]
HEAVY = [1500, 1800, 2400, 2100, 1800]


def seed_weeks(db, route, today, weeks, *, heavy="thu"):
    """Mon-Fri for ``weeks`` weeks: one heavy weekday with its own shape, four light."""
    for offset in range(1, 7 * weeks + 1):
        day = today - timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        shape = HEAVY if day.strftime("%a").lower() == heavy else LIGHT
        wobble = 20 * (offset // 7 % 3 - 1)
        add_day(db, route, day, [s + wobble for s in shape])


def test_a_usual_heavy_thursday_is_yellow_and_follows_the_thursday_curve(db, route):
    seed_weeks(db, route, THURSDAY, 12)
    add_day(db, route, THURSDAY, HEAVY[:2])

    report = build_report(db, route, today=THURSDAY)
    assert (report.weekday, report.weekday_days, report.weekday_weight) == ("thu", 12, 1.0)
    assert report.severity == "yellow"
    assert [p["seconds"] for p in report.projection] == pytest.approx(HEAVY, abs=25)
    assert "over the last 12 Thursdays" in report.body()
    assert "the usual Thursday curve" in report.body()


def test_the_same_traffic_on_a_monday_is_red(db, route):
    monday = THURSDAY + timedelta(days=4)
    seed_weeks(db, route, monday, 12)
    add_day(db, route, monday, HEAVY)

    report = build_report(db, route, today=monday)
    assert report.severity == "red"
    assert report.baseline_avg_seconds == pytest.approx(mean(LIGHT), abs=10)


def test_a_thin_weekday_is_blended_by_how_many_there_are(db, route):
    """Three of the six Thursdays it takes: half Thursday, half every day."""
    seed_weeks(db, route, THURSDAY, 3)

    report = build_report(db, route, today=THURSDAY)
    every_day = (4 * mean(LIGHT) + mean(HEAVY)) / 5
    assert report.weekday_weight == pytest.approx(0.5)
    assert report.baseline_avg_seconds == pytest.approx((every_day + mean(HEAVY)) / 2)


def test_weekday_history_stops_at_twelve_weeks(db, route):
    seed_weeks(db, route, THURSDAY, 12)
    add_day(db, route, THURSDAY - timedelta(weeks=13), [9000] * 5)
    assert build_report(db, route, today=THURSDAY).weekday_days == 12


def test_a_once_a_week_route_is_scored_on_its_own_weekday(db, route):
    """Four Thursdays in 30 days is under the minimum; twelve weeks of them is not."""
    for weeks in range(1, 9):
        add_day(db, route, THURSDAY - timedelta(weeks=weeks), [s + weeks for s in HEAVY])
    add_day(db, route, THURSDAY, [s + 5 for s in HEAVY])

    report = build_report(db, route, today=THURSDAY)
    assert report.severity == "yellow"
    assert report.weekday_weight == 1.0


def test_blending_keeps_only_current_times_and_fills_gaps_from_neighbours():
    every_day = {"07:00": 1000.0, "07:15": 1000.0, "07:30": 1000.0}
    weekday = {"07:00": 1200.0, "07:10": 9000.0, "07:30": 1400.0}
    assert blend_profiles(every_day, weekday, 1.0) == pytest.approx(
        {"07:00": 1200, "07:15": 1300, "07:30": 1400}
    )
    assert blend_profiles(every_day, weekday, 0.5)["07:00"] == pytest.approx(1100)
    assert blend_profiles(every_day, {}, 0.0) == every_day


def test_weekday_curves_are_the_ones_the_report_projects_from(db, route):
    seed_weeks(db, route, THURSDAY, 12)
    add_day(db, route, THURSDAY, [1600])

    curves = {c["weekday"]: c for c in weekday_curves(db, route, today=THURSDAY)}
    assert list(curves) == ["mon", "tue", "wed", "thu", "fri"]
    report = build_report(db, route, today=THURSDAY)
    for point, projected in zip(curves["thu"]["points"], report.projection, strict=True):
        assert point["p25_seconds"] <= point["seconds"] <= point["p75_seconds"]
        if not projected["measured"]:
            assert projected["seconds"] == pytest.approx(report.curve_scale * point["seconds"])
    assert max(p["seconds"] for p in curves["mon"]["points"]) < 1400


def test_there_are_no_weekday_curves_without_enough_history(db, route):
    add_day(db, route, THURSDAY - timedelta(days=1), LIGHT)
    assert weekday_curves(db, route, today=THURSDAY) == []


def test_a_weekday_curve_is_the_plain_average_at_each_time(db, route):
    days = [[1500, 3000, 1500], [1600, 3300, 1400], [1400, 3600, 1600]] * 2
    for weeks, seconds in enumerate(days, start=1):
        add_day(db, route, THURSDAY - timedelta(weeks=weeks), seconds)
    points = curves_on(db, route, THURSDAY)["thu"]["points"]
    assert [p["seconds"] for p in points] == pytest.approx([1500, 3300, 1500])
    assert [p["p25_seconds"] for p in points] == pytest.approx([1400, 3000, 1400])


def curves_on(db, route, today):
    return {c["weekday"]: c for c in weekday_curves(db, route, today=today)}


def test_earlier_days_this_week_keep_what_they_measured(db, route):
    seed_weeks(db, route, THURSDAY, 12)
    add_day(db, route, THURSDAY, HEAVY[:2])

    curves = curves_on(db, route, THURSDAY)
    assert {day: c["actual"] and c["actual"]["local_date"] for day, c in curves.items()} == {
        "mon": "2026-02-09",
        "tue": "2026-02-10",
        "wed": "2026-02-11",
        "thu": None,  # today, which the report draws
        "fri": None,  # last Friday belongs to last week
    }
    assert [p["local_time"] for p in curves["mon"]["actual"]["points"]] == [
        "07:00", "07:15", "07:30", "07:45", "08:00",
    ]  # fmt: skip


def test_the_week_lasts_through_sunday_and_resets_on_monday(db, route):
    monday = THURSDAY + timedelta(days=4)
    seed_weeks(db, route, monday, 12)

    sunday = curves_on(db, route, monday - timedelta(days=1))
    assert all(curve["actual"] for curve in sunday.values())
    assert not any(curve["actual"] for curve in curves_on(db, route, monday).values())


def test_an_earlier_day_is_compared_with_the_curve_from_before_it(db, route):
    """A freak Monday must not drag the usual Monday toward itself."""
    monday = THURSDAY - timedelta(days=3)
    seed_weeks(db, route, monday, 12)
    before = curves_on(db, route, monday)["mon"]
    add_day(db, route, monday, [6000] * 5)

    after = curves_on(db, route, THURSDAY)["mon"]
    assert after["points"] == before["points"]
    assert after["weekday_days"] == before["weekday_days"] == 12
    assert [p["seconds"] for p in after["actual"]["points"]] == [6000] * 5


def test_a_first_week_falls_back_to_the_curve_there_is_now(db, route):
    monday = THURSDAY - timedelta(days=3)
    for offset in range(5):
        add_day(db, route, monday + timedelta(days=offset), LIGHT)
    curve = curves_on(db, route, monday + timedelta(days=5))["mon"]
    assert curve["actual"]["local_date"] == monday.isoformat()
