"""Today's commute, scored against the trailing baseline.

Severity is measured in standard deviations rather than a fixed percentage, so
a route that swings wildly day to day does not cry wolf, while a route that is
normally metronomic flags a smaller absolute slip.

A day still in progress is not scored on its average so far. Traffic builds
through a commute window, so the first few samples are the fastest of the day
and their average would call every morning light. Instead the curve of what each
clock time usually costs is scaled to today's samples so far, and read off at the
times still to come to project the whole day.

"Usual" means usual for that day of the week: a Thursday is projected from, and
judged against, Thursdays. Until there are enough of them to stand alone they
are blended with the recent days of every kind (see :func:`usual_day`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from math import ceil
from statistics import mean, stdev
from urllib.parse import quote_plus

import numpy as np

from .config import Route
from .db import _percentile

MAPS_DIRECTIONS_URL = "https://www.google.com/maps/dir/"

WEEKDAY_NAMES = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}
WEEKDAY_KEYS = tuple(WEEKDAY_NAMES)

# How far back the same-weekday history reaches. The 30-day baseline holds only
# about four of any one weekday, too few to average out a single bad morning.
WEEKDAY_WEEKS = 12

# How many of a weekday it takes to be judged on that weekday alone. Below this
# its share of the blend is n / WEEKDAY_FULL_DAYS, so nothing ever jumps.
WEEKDAY_FULL_DAYS = 6

SEVERITY_LABEL = {
    "red": "Busier than normal",
    "yellow": "A typical day",
    "green": "Lighter than normal",
    "grey": "Not enough history yet",
}

# Hex is what a Slack/Discord-style embed wants; the emoji is what a plain push
# notification can actually show in its title.
SEVERITY_HEX = {"red": "#d03b3b", "yellow": "#fab219", "green": "#0ca30c", "grey": "#898781"}
SEVERITY_EMOJI = {"red": "\U0001f534", "yellow": "\U0001f7e1", "green": "\U0001f7e2", "grey": "⚪"}


def directions_url(origin: str, destination: str) -> str:
    """A cross-platform Google Maps link that opens the app on a phone."""
    return (
        f"{MAPS_DIRECTIONS_URL}?api=1"
        f"&origin={quote_plus(origin)}"
        f"&destination={quote_plus(destination)}"
        f"&travelmode=driving"
    )


def _minutes(seconds: float | None) -> float | None:
    return None if seconds is None else seconds / 60


@dataclass(frozen=True)
class Report:
    """Everything a notification (or the dashboard badge) needs."""

    route_id: str
    route_name: str
    local_date: str
    severity: str
    samples: int
    avg_seconds: float | None
    min_seconds: float | None
    max_seconds: float | None
    baseline_avg_seconds: float | None
    baseline_stdev_seconds: float | None
    baseline_days: int
    z_score: float | None
    maps_url: str
    # The whole window's average as projected from the samples so far; equal to
    # avg_seconds once every sample time has been measured.
    projected_avg_seconds: float | None = None
    # Today over the usual curve: 1.15 is running 15% heavier than normal.
    curve_scale: float | None = None
    # One point per sample time: {"local_time", "seconds", "measured"}.
    projection: tuple[dict, ...] = field(default=())
    # Which weekday "normal" describes, how many of them it was drawn from, and
    # their share of it: 0 is every day alike, 1 is that weekday alone.
    weekday: str | None = None
    weekday_days: int = 0
    weekday_weight: float = 0.0
    # The usual seconds at each clock time, before today's samples scale it.
    usual_profile: dict[str, float] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return SEVERITY_LABEL[self.severity]

    @property
    def color(self) -> str:
        return SEVERITY_HEX[self.severity]

    @property
    def emoji(self) -> str:
        return SEVERITY_EMOJI[self.severity]

    @property
    def in_progress(self) -> bool:
        """Whether some of today's sample times are still to come."""
        return any(not point["measured"] for point in self.projection)

    @property
    def day_avg_seconds(self) -> float | None:
        """The number today is judged on: the projection if there is one."""
        if self.projected_avg_seconds is not None:
            return self.projected_avg_seconds
        return self.avg_seconds

    @property
    def delta_seconds(self) -> float | None:
        """Today's (projected) average minus the baseline average."""
        if self.day_avg_seconds is None or self.baseline_avg_seconds is None:
            return None
        return self.day_avg_seconds - self.baseline_avg_seconds

    @property
    def delta_percent(self) -> float | None:
        if self.delta_seconds is None or not self.baseline_avg_seconds:
            return None
        return 100 * self.delta_seconds / self.baseline_avg_seconds

    @property
    def weekday_name(self) -> str | None:
        """The weekday "normal" is specific to, or None if it is not yet."""
        return WEEKDAY_NAMES.get(self.weekday) if self.weekday_weight > 0 else None

    def _curve_name(self) -> str:
        return f"{self.weekday_name} curve" if self.weekday_name else "curve"

    def _baseline_source(self) -> str:
        every_day = f"the last {self.baseline_days} day{'s' if self.baseline_days != 1 else ''}"
        if not self.weekday_name:
            return f"over {every_day}"
        same = f"{self.weekday_name}{'s' if self.weekday_days != 1 else ''}"
        if self.weekday_weight >= 1:
            return f"over the last {self.weekday_days} {same}"
        return f"from {self.weekday_days} {same} blended with {every_day}"

    @property
    def has_data(self) -> bool:
        return self.samples > 0

    def title(self) -> str:
        """One line, short enough to survive a lock screen."""
        if not self.has_data:
            return f"{self.emoji} {self.route_name}: no samples today"
        avg = _minutes(self.day_avg_seconds)
        lead = "on track for " if self.in_progress else ""
        delta = self.delta_percent
        if delta is None:
            return f"{self.emoji} {self.route_name}: {lead}{avg:.0f} min today"
        direction = "slower" if delta >= 0 else "faster"
        return (
            f"{self.emoji} {self.route_name}: {lead}{avg:.0f} min, "
            f"{abs(delta):.0f}% {direction}"
        )

    def body(self) -> str:
        """The notification body: today's numbers, then what normal looks like."""
        if not self.has_data:
            return (
                f"No commute samples were recorded for {self.local_date}. "
                "Check the dashboard for failed lookups."
            )
        lines = [
            self.label,
            f"Today  avg {_minutes(self.avg_seconds):.1f} min  "
            f"(best {_minutes(self.min_seconds):.1f}, worst {_minutes(self.max_seconds):.1f}) "
            f"from {self.samples} sample{'s' if self.samples != 1 else ''}",
        ]
        if self.in_progress:
            line = f"On track for {_minutes(self.day_avg_seconds):.1f} min over the whole window"
            if self.curve_scale is not None:
                pct = 100 * (self.curve_scale - 1)
                side = "above" if pct >= 0 else "below"
                line += f", running {abs(pct):.0f}% {side} the usual {self._curve_name()}"
            lines.append(line)
        if self.baseline_avg_seconds is not None:
            spread = (
                f" ± {_minutes(self.baseline_stdev_seconds):.1f}"
                if self.baseline_stdev_seconds
                else ""
            )
            lines.append(
                f"Normal {f'{self.weekday_name} ' if self.weekday_name else ''}"
                f"{_minutes(self.baseline_avg_seconds):.1f} min{spread} "
                f"{self._baseline_source()}"
            )
            delta = self.delta_seconds
            sign = "+" if delta >= 0 else "−"
            verb = "is heading for" if self.in_progress else "is"
            lines.append(f"Today {verb} {sign}{abs(_minutes(delta)):.1f} min vs normal")
        else:
            lines.append("Still building a baseline — a few more days of data needed.")
        return "\n".join(lines)

    def as_dict(self) -> dict:
        return {
            "route_id": self.route_id,
            "route_name": self.route_name,
            "local_date": self.local_date,
            "severity": self.severity,
            "label": self.label,
            "color": self.color,
            "samples": self.samples,
            "avg_seconds": self.avg_seconds,
            "min_seconds": self.min_seconds,
            "max_seconds": self.max_seconds,
            "baseline_avg_seconds": self.baseline_avg_seconds,
            "baseline_stdev_seconds": self.baseline_stdev_seconds,
            "baseline_days": self.baseline_days,
            "weekday": self.weekday,
            "weekday_days": self.weekday_days,
            "weekday_weight": self.weekday_weight,
            "z_score": self.z_score,
            "projected_avg_seconds": self.projected_avg_seconds,
            "curve_scale": self.curve_scale,
            "projection": list(self.projection),
            "in_progress": self.in_progress,
            "delta_seconds": self.delta_seconds,
            "delta_percent": self.delta_percent,
            "maps_url": self.maps_url,
            "title": self.title(),
            "body": self.body(),
        }


def classify(z_score: float | None, threshold: float = 1.0) -> str:
    """Map a z-score to a traffic-light severity."""
    if z_score is None:
        return "grey"
    if z_score > threshold:
        return "red"
    if z_score < -threshold:
        return "green"
    return "yellow"


def _clock_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")[:2]
    return int(hours) * 60 + int(minutes)


def _mean_by_time(rows) -> dict[str, float]:
    grouped: dict[str, list[int]] = {}
    for row in rows:
        grouped.setdefault(row["local_time"], []).append(row["duration_seconds"])
    return {key: mean(values) for key, values in grouped.items()}


@dataclass(frozen=True)
class Projection:
    avg_seconds: float
    # Today's samples over the usual curve at the same times: 1.15 is a day
    # running 15% heavier than normal.
    scale: float
    points: tuple[dict, ...]


def project_day(profile: dict[str, float], today: dict[str, float]) -> Projection | None:
    """Project today's whole-window average from the samples taken so far.

    ``profile`` is the usual duration at each clock time; ``today`` is what each
    clock time measured today. The profile is scaled by the single factor that
    best matches today's samples (least squares through the origin), and read
    off at the times still to come.

    The profile is used as averaged, not smoothed. A low-degree polynomial
    flattens a short, sharp peak, which costs the projection far more than the
    noise it removes from an average over several days.

    Scaling rather than shifting is what carries the rate of change: a day at
    1.2x the usual curve is also climbing 1.2x as steeply, so a morning that is
    getting worse faster than normal projects a gap that keeps widening --
    exactly as far as the usual curve climbs, and no further.

    Returns None when no measured time has a usual value to compare against.
    """
    pairs = [(profile[key], seconds) for key, seconds in today.items() if key in profile]
    denominator = sum(usual * usual for usual, _ in pairs)
    if not pairs or denominator <= 0:
        return None
    scale = sum(usual * seconds for usual, seconds in pairs) / denominator

    points = []
    for key in sorted(set(profile) | set(today), key=_clock_minutes):
        if key in today:
            points.append({"local_time": key, "seconds": today[key], "measured": True})
        else:
            projected = max(0.0, scale * profile[key])
            points.append({"local_time": key, "seconds": projected, "measured": False})
    return Projection(
        avg_seconds=mean(point["seconds"] for point in points),
        scale=scale,
        points=tuple(points),
    )


def _in_window(route: Route, hhmm: str) -> bool:
    hours, minutes = (int(part) for part in hhmm.split(":")[:2])
    return route.window_start <= time(hours, minutes) <= route.window_end


@dataclass(frozen=True)
class UsualDay:
    """What one weekday normally looks like on a route."""

    weekday: str
    avg_seconds: float
    stdev_seconds: float
    # Days behind the every-day half of the blend, and behind the weekday half.
    days: int
    weekday_days: int
    # The weekday's share of the blend, 0 to 1.
    weight: float
    # Usual duration at each clock time, and the quartiles around it.
    profile: dict[str, float]
    p25: dict[str, float]
    p75: dict[str, float]


def _blend(every_day: float, weekday: float, weight: float) -> float:
    return (1 - weight) * every_day + weight * weekday


def blend_profiles(
    every_day: dict[str, float], weekday: dict[str, float], weight: float
) -> dict[str, float]:
    """Lean the every-day profile toward one weekday's by ``weight``.

    The weekday is applied as a ratio to the every-day value, which at a time
    both have measured is a plain weighted average. At a time the weekday has
    not measured (the schedule changed, a lookup failed) the ratio is taken from
    its neighbours, so the curve does not drop back to every-day traffic for one
    point in the middle of a heavy Thursday.

    Only the every-day times are kept: the weekday history reaches back further,
    and may hold times from a schedule the route no longer follows.
    """
    if not every_day:
        return dict(weekday)
    shared = sorted((key for key in weekday if every_day.get(key)), key=_clock_minutes)
    if not shared or weight <= 0:
        return dict(every_day)
    keys = list(every_day)
    ratios = np.interp(
        [_clock_minutes(key) for key in keys],
        [_clock_minutes(key) for key in shared],
        [weekday[key] / every_day[key] for key in shared],
    )
    return {
        key: every_day[key] * _blend(1.0, float(ratio), weight)
        for key, ratio in zip(keys, ratios, strict=True)
    }


def _by_time(samples: list[dict]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for row in samples:
        grouped.setdefault(row["local_time"], []).append(row["duration_seconds"])
    return {key: sorted(values) for key, values in grouped.items()}


def _daily_averages(samples: list[dict]) -> list[float]:
    grouped: dict[str, list[int]] = {}
    for row in samples:
        grouped.setdefault(row["local_date"], []).append(row["duration_seconds"])
    return [mean(values) for values in grouped.values()]


def _load_history(db, route: Route, today: date, baseline_days: int) -> list[dict]:
    """Samples before ``today``, as far back as either half of the blend looks.

    Only times still inside the window: an old schedule's sample times are not
    part of today's day, and must be neither projected into it nor averaged
    into what it is judged against.
    """
    # A week more than is needed for today: weekday_curves also asks what was
    # usual as of each earlier day this week.
    reach = max(baseline_days, 7 * WEEKDAY_WEEKS) + 7
    rows = db.samples(
        route.id,
        since=(today - timedelta(days=reach)).isoformat(),
        until=(today - timedelta(days=1)).isoformat(),
        # No cap. Rows come oldest first, so one would drop the newest days.
        limit=-1,
    )
    return [row for row in rows if _in_window(route, row["local_time"])]


def usual_day(
    history: list[dict],
    weekday: str,
    *,
    today: date,
    baseline_days: int = 30,
    min_baseline_days: int = 5,
) -> UsualDay | None:
    """What ``weekday`` normally looks like, from the days before ``today``.

    Blends two views of the history: every day in the last ``baseline_days``,
    and this weekday alone over the last WEEKDAY_WEEKS weeks. The weekday's
    share grows with each one recorded until it stands alone, so a new route
    gets a usable curve in its first week and a weekday-specific one later.

    Returns None while neither view has ``min_baseline_days`` days in it.
    """
    history = [row for row in history if row["local_date"] < today.isoformat()]
    every_since = (today - timedelta(days=baseline_days)).isoformat()
    same_since = (today - timedelta(weeks=WEEKDAY_WEEKS)).isoformat()
    every = [row for row in history if row["local_date"] >= every_since]
    same = [
        row for row in history if row["local_date"] >= same_since and row["weekday"] == weekday
    ]
    every_averages = _daily_averages(every)
    same_averages = _daily_averages(same)
    if max(len(every_averages), len(same_averages)) < max(1, min_baseline_days):
        return None

    weight = min(1.0, len(same_averages) / WEEKDAY_FULL_DAYS) if every_averages else 1.0
    if not every_averages:
        avg = mean(same_averages)
    elif not same_averages:
        avg = mean(every_averages)
    else:
        avg = _blend(mean(every_averages), mean(same_averages), weight)

    # One day has no spread of its own, so it borrows the other view's.
    variances = [stdev(a) ** 2 if len(a) > 1 else None for a in (every_averages, same_averages)]
    every_var, same_var = variances
    if every_var is None or same_var is None:
        variance = every_var if every_var is not None else (same_var or 0.0)
    else:
        variance = _blend(every_var, same_var, weight)

    every_times, same_times = _by_time(every), _by_time(same)

    def blended(stat) -> dict[str, float]:
        return blend_profiles(
            {key: stat(values) for key, values in every_times.items()},
            {key: stat(values) for key, values in same_times.items()},
            weight,
        )

    return UsualDay(
        weekday=weekday,
        avg_seconds=avg,
        stdev_seconds=variance**0.5,
        days=len(every_averages),
        weekday_days=len(same_averages),
        weight=weight,
        profile=blended(mean),
        p25=blended(lambda values: _percentile(values, 0.25)),
        p75=blended(lambda values: _percentile(values, 0.75)),
    )


def weekday_curves(
    db,
    route: Route,
    *,
    today: date | None = None,
    baseline_days: int = 30,
    min_baseline_days: int = 5,
) -> list[dict]:
    """The usual curve for each weekday the route has, Monday first.

    The same curves :func:`build_report` projects from, for the dashboard to
    draw. A weekday without enough history to have a curve is left out.

    A weekday already past this week (weeks start on Monday) also carries what
    it measured, as ``actual``, and its curve is the one from before that day:
    a bad Monday is compared with the Mondays it followed, not with an average
    it has since been mixed into.
    """
    today = today or datetime.now(route.tzinfo).date()
    history = _load_history(db, route, today, baseline_days)
    present = set(route.days) | {row["weekday"] for row in history}
    monday = today - timedelta(days=today.weekday())
    curves = []
    for weekday in WEEKDAY_KEYS:
        if weekday not in present:
            continue
        day = monday + timedelta(days=WEEKDAY_KEYS.index(weekday))
        actual = {}
        if day < today:
            day_iso = day.isoformat()
            actual = _mean_by_time(row for row in history if row["local_date"] == day_iso)

        def as_of(when: date, weekday: str = weekday) -> UsualDay | None:
            return usual_day(
                history,
                weekday,
                today=when,
                baseline_days=baseline_days,
                min_baseline_days=min_baseline_days,
            )

        usual = as_of(day) if actual else as_of(today)
        # Too little history back then, or a schedule that changed that day:
        # today's curve covers the times that one is missing.
        if actual and (usual is None or not set(actual) <= set(usual.profile)):
            usual = as_of(today)
        if usual is None:
            continue
        curves.append(
            {
                "weekday": weekday,
                "days": usual.days,
                "weekday_days": usual.weekday_days,
                "weight": usual.weight,
                "points": [
                    {
                        "local_time": key,
                        "seconds": usual.profile[key],
                        "p25_seconds": usual.p25[key],
                        "p75_seconds": usual.p75[key],
                    }
                    for key in sorted(usual.profile, key=_clock_minutes)
                ],
                "actual": {
                    "local_date": day.isoformat(),
                    "points": [
                        {"local_time": key, "seconds": actual[key]}
                        for key in sorted(actual, key=_clock_minutes)
                    ],
                }
                if actual
                else None,
            }
        )
    return curves


def build_report(
    db,
    route: Route,
    *,
    today: date | None = None,
    baseline_days: int = 30,
    min_baseline_days: int = 5,
    threshold: float = 1.0,
) -> Report:
    """Score ``today`` for ``route`` against what its weekday usually costs.

    The baseline is built from *daily averages* rather than individual samples,
    so a day with more samples than usual does not dominate it. Today is scored
    on its projected whole-window average (see :func:`project_day`), which
    becomes its actual average once the window is over.
    """
    today = today or datetime.now(route.tzinfo).date()
    today_iso = today.isoformat()
    weekday = WEEKDAY_KEYS[today.weekday()]

    # Explicit date bounds rather than a "last N days" filter: the report must
    # describe the day it is asked about, not the day the query happens to run.
    today_row = next(iter(db.daily_stats(route.id, since=today_iso, until=today_iso)), None)
    history = _load_history(db, route, today, baseline_days)
    usual = usual_day(
        history,
        weekday,
        today=today,
        baseline_days=baseline_days,
        min_baseline_days=min_baseline_days,
    )

    projection = None
    if today_row and usual:
        measured = _mean_by_time(db.samples(route.id, since=today_iso, until=today_iso))
        projection = project_day(usual.profile, measured)

    z_score = None
    if today_row and usual:
        day_avg = projection.avg_seconds if projection else today_row["avg_seconds"]
        difference = day_avg - usual.avg_seconds
        if usual.stdev_seconds:
            z_score = difference / usual.stdev_seconds
        elif abs(difference) < 1e-6:
            # Blending leaves rounding dust, which is not movement.
            z_score = 0.0
        else:
            # A perfectly steady baseline: any movement at all is the signal.
            z_score = (threshold + 1) * (1 if difference > 0 else -1)

    return Report(
        route_id=route.id,
        route_name=route.name,
        local_date=today_iso,
        severity=classify(z_score, threshold) if today_row else "grey",
        samples=today_row["samples"] if today_row else 0,
        avg_seconds=today_row["avg_seconds"] if today_row else None,
        min_seconds=today_row["min_seconds"] if today_row else None,
        max_seconds=today_row["max_seconds"] if today_row else None,
        baseline_avg_seconds=usual.avg_seconds if usual else None,
        baseline_stdev_seconds=usual.stdev_seconds if usual else None,
        baseline_days=usual.days if usual else 0,
        z_score=z_score,
        maps_url=directions_url(route.origin, route.destination),
        projected_avg_seconds=projection.avg_seconds if projection else None,
        curve_scale=projection.scale if projection else None,
        projection=projection.points if projection else (),
        weekday=weekday,
        weekday_days=usual.weekday_days if usual else 0,
        weekday_weight=usual.weight if usual else 0.0,
        usual_profile=usual.profile if usual else {},
    )


def clock_text(minutes: float) -> str:
    """``07:42`` for minutes past midnight, rounded down: early beats late."""
    whole = int(minutes + 1e-6) % (24 * 60)
    return f"{whole // 60:02d}:{whole % 60:02d}"


@dataclass(frozen=True)
class Departure:
    """When to leave to arrive on time, read off one curve."""

    arrive_by: time
    # Minutes past midnight, and minutes on the road.
    leave_minutes: float
    drive_minutes: float
    # "before" or "after" when the real answer is off that end of the curve. The
    # departure is then the curve's own first or last time, not a guess past it.
    outside: str | None
    # "usual", "projected" (today, some of it still to come) or "measured".
    source: str = "usual"

    @property
    def leave(self) -> str:
        return clock_text(self.leave_minutes)

    @property
    def drive_whole_minutes(self) -> int:
        """Rounded up, as the departure is rounded down, so the two add up."""
        return ceil(self.drive_minutes - 1e-6)

    def as_dict(self) -> dict:
        return {
            "leave": self.leave,
            "leave_minutes": self.leave_minutes,
            "drive_minutes": self.drive_minutes,
            "drive_whole_minutes": self.drive_whole_minutes,
            "outside": self.outside,
            "source": self.source,
        }


def latest_departure(
    route: Route, curve: dict[str, float], *, source: str = "usual"
) -> Departure | None:
    """The latest departure on ``curve`` that still makes ``route.arrive_by``.

    ``curve`` is the drive in seconds at each clock time; leaving between two of
    them takes a drive between theirs. Only times inside the window count, or a
    stray sample taken in the evening would stretch the curve out to it.

    Returns None with no arrival time set, or no curve to read.
    """
    stops = [
        (_clock_minutes(key), curve[key] / 60)
        for key in sorted(curve, key=_clock_minutes)
        if _in_window(route, key)
    ]
    if route.arrive_by is None or not stops:
        return None
    target = route.arrive_by.hour * 60 + route.arrive_by.minute
    last_arrival = sum(stops[-1])
    # A late window can arrive after midnight.
    if target < stops[0][0] and target + 24 * 60 <= last_arrival:
        target += 24 * 60

    def departure(leave: float, drive: float, outside: str | None = None) -> Departure:
        return Departure(route.arrive_by, leave, drive, outside, source)

    if target >= last_arrival:
        return departure(*stops[-1], "after" if target > last_arrival else None)
    # From the end, because traffic clearing quickly can give one arrival time
    # to several departures, and the latest is the one worth knowing.
    for (leave, drive), (next_leave, next_drive) in reversed(list(pairwise(stops))):
        arrive, next_arrive = leave + drive, next_leave + next_drive
        if arrive <= target:
            share = (target - arrive) / (next_arrive - arrive)
            exact = leave + share * (next_leave - leave)
            return departure(exact, target - exact)
    return departure(*stops[0], "before")


def today_curve(report: Report) -> tuple[dict[str, float], str]:
    """The best prediction of today's drives in seconds, and what it came from.

    The line the dashboard draws: today's measurements, then the projection. A
    time missed earlier today is bridged by its neighbours, not projected.
    """
    points = report.projection
    measured = [i for i, point in enumerate(points) if point["measured"]]
    if not measured:
        return report.usual_profile, "usual"
    curve = {
        point["local_time"]: point["seconds"]
        for i, point in enumerate(points)
        if point["measured"] or i > measured[-1]
    }
    return curve, "projected" if measured[-1] < len(points) - 1 else "measured"


def today_departure(route: Route, report: Report) -> Departure | None:
    curve, source = today_curve(report)
    return latest_departure(route, curve, source=source)


def departures(
    route: Route, report: Report, curves: list[dict], time_of_day: list[dict]
) -> dict[str, dict]:
    """When to leave on each curve the dashboard can show, by weekday or ``all``."""
    found = {
        curve["weekday"]: latest_departure(
            route, {point["local_time"]: point["seconds"] for point in curve["points"]}
        )
        for curve in curves
    }
    today = today_departure(route, report)
    if report.weekday in found:
        found[report.weekday] = today
    if today and today.source != "usual":
        found["all"] = today
    else:
        found["all"] = latest_departure(
            route, {row["local_time"]: row["avg_seconds"] for row in time_of_day}
        )
    return {key: departure.as_dict() for key, departure in found.items() if departure}


@dataclass(frozen=True)
class LeaveNotice:
    """The push that says when to leave today. Delivered like a :class:`Report`."""

    report: Report
    arrive_by: time
    # None while there is too little history to predict from.
    departure: Departure | None
    # When it is being sent, in minutes past midnight.
    now_minutes: int

    @property
    def route_id(self) -> str:
        return self.report.route_id

    @property
    def severity(self) -> str:
        return self.report.severity

    @property
    def maps_url(self) -> str:
        return self.report.maps_url

    def _when(self) -> str:
        return f"{self.departure.outside or 'by'} {self.departure.leave}"

    def title(self) -> str:
        if self.departure is None:
            return f"{self.report.route_name}: no leave time yet"
        return f"Leave {self._when()}: {self.report.route_name}"

    def body(self) -> str:
        departure = self.departure
        target = self.arrive_by.strftime("%H:%M")
        if departure is None:
            return f"Not enough history yet to predict when to leave to arrive by {target}."
        lines = [f"Leave {self._when()} to arrive by {target}."]
        if departure.outside:
            end = "start" if departure.outside == "before" else "end"
            lines[0] += f" That is the {end} of the tracked times, so this is as close as it gets."
        else:
            lines[0] += f" The drive is about {departure.drive_whole_minutes} min."
            if int(departure.leave_minutes + 1e-6) < self.now_minutes:
                lines.append("That time has already passed.")
        if departure.source == "usual":
            lines.append("Based on the usual curve; no samples yet today.")
        else:
            lines.append(f"{self.report.label}, based on today's samples.")
        return "\n".join(lines)


def leave_notice(route: Route, report: Report, now: datetime) -> LeaveNotice:
    """Today's best time to leave, as known at ``now`` in the route's timezone."""
    return LeaveNotice(
        report=report,
        arrive_by=route.arrive_by,
        departure=today_departure(route, report),
        now_minutes=now.hour * 60 + now.minute,
    )
