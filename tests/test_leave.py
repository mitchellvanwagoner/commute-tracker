"""When to leave: reading it off a curve, and pushing it at the time that was set."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import httpx
import pytest

from commute_tracker.config import Route, Settings
from commute_tracker.notify import Notifier, NtfyNotifier
from commute_tracker.report import departures, latest_departure
from commute_tracker.routes import RouteStore
from commute_tracker.tracker import CommuteTracker

SPEC = {
    "name": "Commute",
    "origin": "A St",
    "destination": "B Ave",
    "window_start": "07:00",
    "window_end": "08:00",
    "interval_minutes": 30,
    "days": "mon,tue,wed,thu,fri",
    "timezone": "UTC",
    "arrive_by": "08:10",
    "leave_notify_at": "07:05",
}
MONDAY = date(2026, 2, 9)


def leaving(arrive_by, curve, **spec):
    route = Route.from_dict({**SPEC, "arrive_by": arrive_by, **spec})
    return latest_departure(route, {key: 60 * value for key, value in curve.items()})


@pytest.mark.parametrize(
    ("arrive_by", "leave", "drive", "outside"),
    [
        ("07:20", "07:00", 30, "before"),
        ("07:30", "07:00", 30, None),
        ("07:50", "07:15", 35, None),
        ("08:10", "07:30", 40, None),
        ("08:30", "08:00", 30, None),
        ("08:31", "08:00", 30, "after"),
    ],
)
def test_the_departure_is_read_off_the_curve(arrive_by, leave, drive, outside):
    found = leaving(arrive_by, {"07:00": 30, "07:30": 40, "08:00": 30})
    assert (found.leave, found.outside) == (leave, outside)
    assert found.drive_minutes == pytest.approx(drive)


def test_the_latest_of_several_departures_wins():
    found = leaving("07:45", {"07:00": 30, "07:10": 60, "07:20": 20, "07:30": 30})
    assert found.leave_minutes == pytest.approx(7 * 60 + 22.5)
    # Rounded apart, so leaving at 07:22 for 23 minutes still adds up to 07:45.
    assert (found.leave, found.drive_whole_minutes) == ("07:22", 23)


def test_an_arrival_after_midnight():
    window = {"window_start": "23:00", "window_end": "23:30"}
    assert leaving("00:15", {"23:00": 60, "23:30": 60}, **window).leave == "23:15"


def test_times_outside_the_window_are_ignored():
    assert leaving("12:00", {"07:00": 30, "08:00": 30, "20:00": 30}).outside == "after"


class Recorder(Notifier):
    name = "recorder"

    def __init__(self):
        self.sent = []

    async def send(self, report, client):
        self.sent.append(report)


def at(clock, day=MONDAY):
    return datetime.fromisoformat(f"{day.isoformat()}T{clock}").replace(tzinfo=UTC)


def sample(tracker, clock, minutes, day=MONDAY):
    tracker.db.record_sample(
        route_id="commute",
        route_name="Commute",
        origin="A St",
        destination="B Ave",
        local_dt=at(clock, day),
        duration_seconds=60 * minutes,
    )


@pytest.fixture()
def tracker(tmp_path):
    """Two weeks of flat 40-minute drives: leave at 07:30 to arrive by 08:10."""
    path = tmp_path / "routes.yml"
    RouteStore(path).create(SPEC)
    settings = Settings(api_key="k", db_path=tmp_path / "l.db", routes_file=path)
    tracker = CommuteTracker(settings, notifiers=[Recorder()])
    for back in range(1, 15):
        day = MONDAY - timedelta(days=back)
        if day.weekday() < 5:
            for clock in ("07:00", "07:30", "08:00"):
                sample(tracker, clock, 40, day)
    return tracker


async def push(tracker, clock="07:05", **changes):
    """Send the push at one minute; returns its title and body."""
    route = replace(tracker.routes[0], **changes)
    assert await tracker.send_leave_notice(route, at(clock)) == {"recorder": "sent"}
    notice = tracker.notifiers[0].sent[-1]
    return notice.title(), notice.body()


async def test_before_any_sample_it_gives_the_usual_time(tracker):
    title, body = await push(tracker)
    assert title == "Leave by 07:30: Commute"
    assert "Leave by 07:30 to arrive by 08:10. The drive is about 40 min." in body
    assert "usual curve" in body


async def test_a_slow_morning_gives_an_earlier_time(tracker):
    sample(tracker, "07:00", 50)  # and so projected all morning
    title, body = await push(tracker)
    assert title == "Leave by 07:20: Commute"
    assert "Busier than normal" in body


async def test_it_is_sent_even_when_the_time_is_outside_the_window_or_past(tracker):
    title, _ = await push(tracker, arrive_by=time(7, 10))
    assert title == "Leave before 07:00: Commute"
    title, _ = await push(tracker, arrive_by=time(11, 0))
    assert title == "Leave after 08:00: Commute"
    _, body = await push(tracker, "07:31")
    assert "already passed" in body


async def test_it_is_sent_even_without_history(tracker):
    tracker.db.delete_samples("commute")
    title, body = await push(tracker)
    assert title == "Commute: no leave time yet"
    assert "Not enough history" in body


async def test_it_is_not_sent_quietly_before_the_first_sample(tracker):
    await push(tracker)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await NtfyNotifier(topic="t").send(tracker.notifiers[0].sent[0], client)
    assert requests[0]["priority"] == 3
    assert requests[0]["title"] == "Leave by 07:30: Commute"


def test_the_dashboard_uses_today_for_today_and_the_usual_curve_elsewhere(tracker):
    sample(tracker, "07:00", 50)
    route = tracker.routes[0]
    report = tracker.report_for(route, today=MONDAY)
    points = [{"local_time": key, "seconds": 2400} for key in ("07:00", "07:30", "08:00")]
    curves = [{"weekday": day, "points": points} for day in ("mon", "tue")]
    found = departures(route, report, curves, [])
    assert {key: (d["leave"], d["source"]) for key, d in found.items()} == {
        "mon": ("07:20", "projected"),
        "tue": ("07:30", "usual"),
        "all": ("07:20", "projected"),
    }


def test_it_is_scheduled_at_the_set_time_whatever_the_traffic(tracker):
    sample(tracker, "07:00", 80)
    tracker.schedule()
    trigger = tracker.scheduler.get_job("commute:leave").trigger
    assert trigger.get_next_fire_time(None, at("00:00")) == at("07:05:10")
    tuesday = MONDAY + timedelta(days=1)
    assert trigger.get_next_fire_time(None, at("07:06")) == at("07:05:10", tuesday)

    tracker.unschedule_route("commute")
    assert tracker.scheduler.get_jobs() == []


@pytest.mark.parametrize("missing", ["arrive_by", "leave_notify_at"])
def test_it_needs_both_times_to_be_scheduled(tracker, missing):
    tracker.store.update("commute", {missing: None})
    tracker.schedule()
    assert tracker.scheduler.get_job("commute:leave") is None
