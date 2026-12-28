"""A due scheduled morning time ends a sun-elevation based night.

Winter case: the sun is still below the night elevation threshold when the
scheduled morning time arrives. From that time until noon the elevation part
of the night trigger no longer counts; a fixed night time still does.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from custom_components.smartshading.engines.lifecycle_engine import (
    LifecycleEngine,
    SunEventTimes,
    check_night_interval_active,
)
from custom_components.smartshading.models.lifecycle import (
    LifecycleScheduleMode,
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
    SunEvent,
)

_BELOW = -14.0  # below the night threshold of -12 degrees
_TUESDAY = datetime(2026, 12, 1, tzinfo=timezone.utc)
_SATURDAY = datetime(2026, 12, 5, tzinfo=timezone.utc)

_ENGINE = LifecycleEngine()


def _at(hour: int, minute: int = 0, second: int = 0, day: datetime = _TUESDAY) -> datetime:
    return day.replace(hour=hour, minute=minute, second=second)


def _config(**overrides) -> NightDayLifecycleConfig:
    values = {
        "id": "test",
        "night_enabled": True,
        "night_trigger": NightTrigger.BOTH,
        "night_sun_elevation_deg": -12.0,
        "night_fixed_time": time(22, 0),
        "morning_enabled": True,
        "morning_trigger": MorningTrigger.FIXED_TIME,
        "morning_fixed_time": time(6, 35),
    }
    values.update(overrides)
    return NightDayLifecycleConfig(**values)


def _state(now, config, previous, elevation=_BELOW, sun_event_times=None):
    return _ENGINE.get_lifecycle_state(now, elevation, config, previous, sun_event_times)


@pytest.mark.parametrize("night_trigger", [NightTrigger.BOTH, NightTrigger.SUN_ELEVATION])
@pytest.mark.parametrize("morning_trigger", [MorningTrigger.FIXED_TIME, MorningTrigger.BOTH])
def test_night_ends_exactly_at_the_scheduled_morning_time(night_trigger, morning_trigger):
    config = _config(night_trigger=night_trigger, morning_trigger=morning_trigger)

    before = _at(6, 34, 59)
    assert _state(before, config, LifecycleState.NIGHT) is LifecycleState.NIGHT
    assert check_night_interval_active(before, _BELOW, config) is True

    due = _at(6, 35)
    assert _state(due, config, LifecycleState.NIGHT) is LifecycleState.MORNING
    assert check_night_interval_active(due, _BELOW, config) is False
    assert _state(_at(6, 36), config, LifecycleState.MORNING) is LifecycleState.DAY
    assert _state(_at(6, 40), config, LifecycleState.DAY) is LifecycleState.DAY


def test_weekday_and_weekend_use_their_own_morning_time():
    config = _config(
        schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
        weekday_morning_fixed_time=time(6, 35),
        weekend_morning_fixed_time=time(8, 0),
        weekday_night_fixed_time=time(22, 0),
        weekend_night_fixed_time=time(23, 0),
    )

    assert _state(_at(6, 35), config, LifecycleState.NIGHT) is LifecycleState.MORNING

    for hour, minute in ((6, 35), (7, 59)):
        saturday = _at(hour, minute, day=_SATURDAY)
        assert _state(saturday, config, LifecycleState.NIGHT) is LifecycleState.NIGHT
        assert check_night_interval_active(saturday, _BELOW, config) is True
    saturday_due = _at(8, 0, day=_SATURDAY)
    assert _state(saturday_due, config, LifecycleState.NIGHT) is LifecycleState.MORNING


@pytest.mark.parametrize(
    "overrides",
    [
        {"morning_enabled": False},
        {"morning_trigger": MorningTrigger.DISABLED},
        {"morning_trigger": MorningTrigger.SUN_ELEVATION},
        {"morning_fixed_time": None},
    ],
    ids=["morning_off", "trigger_disabled", "trigger_sun_only", "no_time"],
)
def test_without_a_scheduled_morning_time_the_elevation_night_is_unchanged(overrides):
    config = _config(**overrides)
    now = _at(6, 40)
    assert _state(now, config, LifecycleState.NIGHT) is LifecycleState.NIGHT
    assert _state(now, config, LifecycleState.DAY) is LifecycleState.NIGHT
    assert check_night_interval_active(now, _BELOW, config) is True


def test_inactive_month_stays_without_night_and_morning():
    config = _config(active_months=[1, 2])
    for hour, previous in ((6, LifecycleState.DAY), (7, LifecycleState.NIGHT)):
        assert _state(_at(hour, 40), config, previous) is LifecycleState.DAY
    assert check_night_interval_active(_at(6, 40), _BELOW, config) is False
    assert _ENGINE.is_morning_trigger_due(_at(6, 40), _BELOW, config) is False


@pytest.mark.parametrize("hour", [22, 23])
def test_fixed_night_time_still_applies_in_the_evening(hour):
    config = _config(night_trigger=NightTrigger.FIXED_TIME)
    assert _state(_at(hour, 30), config, LifecycleState.DAY) is LifecycleState.NIGHT


def test_fixed_night_time_part_is_not_ended_by_the_morning_time():
    """A fixed night time that comes after the morning time and is due keeps the night."""
    config = _config(night_fixed_time=time(6, 38))
    now = _at(6, 40)
    assert _state(now, config, LifecycleState.NIGHT) is LifecycleState.NIGHT
    assert check_night_interval_active(now, _BELOW, config) is True


def test_elevation_night_applies_again_after_noon():
    config = _config()
    for now in (_at(12, 0), _at(17, 49)):
        assert _state(now, config, LifecycleState.DAY) is LifecycleState.NIGHT
        assert check_night_interval_active(now, _BELOW, config) is True


def test_evening_overnight_and_next_morning_sequence():
    """48 hours with a winter sun curve: one night start and one morning per day."""
    config = _config()

    def elevation(now: datetime) -> float:
        minutes = now.hour * 60 + now.minute
        return 15.0 if 8 * 60 <= minutes < 16 * 60 else (
            -3.0 if 7 * 60 <= minutes < 17 * 60 + 49 else -14.0
        )

    now = _at(12, 0)
    state = LifecycleState.DAY
    transitions: list[tuple[int, str, str]] = []
    while now < _at(12, 0) + timedelta(days=2):
        new = _state(now, config, state, elevation(now))
        assert check_night_interval_active(now, elevation(now), config) == (
            new is LifecycleState.NIGHT
        ), now
        if new is not state and new is not LifecycleState.DAY:
            transitions.append((now.day, f"{now:%H:%M}", new.value))
        state, now = new, now + timedelta(minutes=1)

    assert transitions == [
        (1, "17:49", "night"),
        (2, "06:35", "morning"),
        (2, "17:49", "night"),
        (3, "06:35", "morning"),
    ]


def test_restart_before_and_after_the_scheduled_morning_time():
    config = _config()
    assert _state(_at(6, 34), config, LifecycleState.DAY) is LifecycleState.NIGHT
    assert _state(_at(6, 40), config, LifecycleState.DAY) is LifecycleState.DAY
    assert _ENGINE.is_morning_trigger_due(_at(6, 34), _BELOW, config) is False
    assert _ENGINE.is_morning_trigger_due(_at(6, 40), _BELOW, config) is True


@pytest.mark.parametrize("elevation", [None, -3.0, 10.0])
def test_other_elevations_behave_as_before(elevation):
    config = _config()
    assert _state(_at(6, 35), config, LifecycleState.NIGHT, elevation) is LifecycleState.MORNING


def test_morning_sun_event_counts_as_the_scheduled_time():
    config = _config(morning_sun_event=SunEvent.SUNRISE, morning_fixed_time=None)
    pending = SunEventTimes(next_sunrise=_at(8, 10))
    assert _state(_at(6, 40), config, LifecycleState.NIGHT, sun_event_times=pending) is (
        LifecycleState.NIGHT
    )
    # Once today's event has passed, HA reports tomorrow's occurrence.
    passed = SunEventTimes(next_sunrise=_at(8, 11) + timedelta(days=1))
    assert _state(_at(8, 15), config, LifecycleState.NIGHT, sun_event_times=passed) is (
        LifecycleState.MORNING
    )
    unavailable = SunEventTimes()
    assert _state(_at(8, 15), config, LifecycleState.NIGHT, sun_event_times=unavailable) is (
        LifecycleState.NIGHT
    )


def test_clamped_morning_time_is_the_effective_one():
    config = _config(morning_fixed_time=time(5, 0), morning_not_before=time(7, 0))
    assert _state(_at(6, 59), config, LifecycleState.NIGHT) is LifecycleState.NIGHT
    assert _state(_at(7, 0), config, LifecycleState.NIGHT) is LifecycleState.MORNING


# ---------------------------------------------------------------------------
# A fixed night time after midnight: the night ends in the same calendar day.
# ---------------------------------------------------------------------------

_LATE = dict(night_trigger=NightTrigger.FIXED_TIME, night_fixed_time=time(1, 0),
             morning_fixed_time=time(7, 0))


def _run(config, elevations, *, start=_TUESDAY, hours=48, previous=LifecycleState.DAY,
         sun_event_times=None):
    """Every quarter of an hour: {datetime: state}, each state fed into the next call."""
    states = {}
    for step in range(hours * 4):
        now = start + timedelta(minutes=15 * step)
        previous = _state(now, config, previous, elevations(now), sun_event_times)
        states[now] = previous
    return states


def _night_hours(states, day):
    return sorted({n.hour for n, s in states.items()
                   if n.date() == day.date() and s is LifecycleState.NIGHT})


def _winter_sun(now):                                          # above 0 from 8 to 16
    return 15.0 - 3.75 * abs(now.hour + now.minute / 60 - 12)


@pytest.mark.parametrize("night_time, first_hour", [(time(0, 0), 0), (time(1, 0), 1)])
@pytest.mark.parametrize("sun", [_winter_sun, lambda now: None], ids=["sun", "no_sun_data"])
def test_a_night_time_after_midnight_lasts_until_the_morning(night_time, first_hour, sun):
    config = _config(**{**_LATE, "night_fixed_time": night_time})
    states = _run(config, sun)
    for day in (_TUESDAY, _TUESDAY + timedelta(days=1)):
        assert _night_hours(states, day) == list(range(first_hour, 7))
        assert states[day.replace(hour=7)] is LifecycleState.MORNING
    for now, state in states.items():
        assert check_night_interval_active(now, sun(now), config) is (
            state is LifecycleState.NIGHT)


@pytest.mark.parametrize("hour, state", [
    (0, LifecycleState.DAY), (3, LifecycleState.NIGHT), (9, LifecycleState.DAY),
    (15, LifecycleState.DAY), (23, LifecycleState.DAY)])
def test_a_night_time_after_midnight_after_a_restart(hour, state):
    now = _at(hour, 30)
    assert _state(now, _config(**_LATE), LifecycleState.DAY, _winter_sun(now)) is state


def test_a_combined_night_after_midnight_still_starts_by_sun_elevation():
    config = _config(**{**_LATE, "night_trigger": NightTrigger.BOTH})
    states = _run(config, _winter_sun)
    day = _TUESDAY + timedelta(days=1)
    assert _night_hours(states, day) == [0, 1, 2, 3, 4, 5, 6, 19, 20, 21, 22, 23]
    assert states[day.replace(hour=7)] is LifecycleState.MORNING


def test_a_night_after_midnight_ends_with_a_morning_by_sun_elevation():
    config = _config(**{**_LATE, "morning_trigger": MorningTrigger.SUN_ELEVATION,
                        "morning_sun_elevation_deg": 0.0, "morning_fixed_time": None})
    states = _run(config, _winter_sun)
    for day in (_TUESDAY, _TUESDAY + timedelta(days=1)):
        assert _night_hours(states, day) == [1, 2, 3, 4, 5, 6, 7]
        assert states[day.replace(hour=8)] is LifecycleState.MORNING


def test_a_night_after_midnight_without_a_morning_ends_at_sunrise():
    """As a night that starts in the evening does."""
    config = _config(**_LATE, morning_enabled=False)
    for day in (_TUESDAY, _TUESDAY + timedelta(days=1)):
        assert _night_hours(_run(config, _winter_sun), day) == [1, 2, 3, 4, 5, 6, 7]


def test_a_day_sleeper_schedule_ends_at_its_morning_time():
    config = _config(**{**_LATE, "night_fixed_time": time(8, 0), "morning_fixed_time": time(16, 0)})
    states = _run(config, _winter_sun)
    assert _night_hours(states, _TUESDAY) == list(range(8, 16))
    assert _state(_at(13), config, LifecycleState.DAY, 14.0) is LifecycleState.NIGHT


def test_a_weekday_evening_night_carries_over_into_a_weekend_with_a_later_night_time():
    config = _config(
        night_trigger=NightTrigger.FIXED_TIME,
        schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
        weekday_night_fixed_time=time(22, 0), weekday_morning_fixed_time=time(7, 0),
        weekend_night_fixed_time=time(1, 0), weekend_morning_fixed_time=time(9, 0))
    # A restart at 00:30: Friday's night has begun, Saturday's has not begun on Sunday.
    assert _state(_at(0, 30, day=_SATURDAY), config, LifecycleState.DAY) is LifecycleState.NIGHT
    sunday = _SATURDAY + timedelta(days=1)
    assert _state(_at(0, 30, day=sunday), config, LifecycleState.DAY) is LifecycleState.DAY
    states = _run(config, _winter_sun, start=_SATURDAY, previous=LifecycleState.NIGHT)
    assert _night_hours(states, _SATURDAY) == list(range(0, 9))
    assert _night_hours(states, sunday) == list(range(1, 9))


def test_an_evening_night_by_sun_event_is_not_taken_for_one_after_midnight():
    # Once today's sunset has passed, the event resolves to 00:00.
    config = _config(night_trigger=NightTrigger.FIXED_TIME, night_fixed_time=None,
                     night_sun_event=SunEvent.SUNSET, morning_fixed_time=time(7, 0))
    after_sunset = SunEventTimes(next_sunset=_at(16, 0, day=_TUESDAY + timedelta(days=1)))
    assert _state(_at(20), config, LifecycleState.DAY, -20.0, after_sunset) is LifecycleState.NIGHT


def test_a_morning_by_sun_event_ends_a_night_after_midnight():
    config = _config(**{**_LATE, "morning_sun_event": SunEvent.DAWN, "morning_fixed_time": None})
    before = SunEventTimes(next_dawn=_at(7, 20))
    after = SunEventTimes(next_dawn=_at(7, 21, day=_TUESDAY + timedelta(days=1)))
    assert _state(_at(7), config, LifecycleState.DAY, -8.0, before) is LifecycleState.NIGHT
    assert _state(_at(7, 30), config, LifecycleState.NIGHT, -5.0, after) is LifecycleState.MORNING
    for hour in (8, 13, 22):
        assert _state(_at(hour), config, LifecycleState.DAY, 5.0, after) is LifecycleState.DAY


@pytest.mark.parametrize("no_morning", [
    {"morning_enabled": False}, {"morning_trigger": MorningTrigger.DISABLED}],
    ids=["morning_off", "trigger_disabled"])
@pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
@pytest.mark.parametrize("sun", [_winter_sun, lambda now: None], ids=["sun", "no_sun_data"])
def test_an_evening_night_without_a_morning_does_not_alternate(no_morning, night_trigger, sun):
    """It used to change between day and night in every cycle after midnight."""
    config = _config(night_trigger=night_trigger, night_sun_elevation_deg=-28.0,
                     morning_fixed_time=None, **no_morning)
    states = _run(config, sun, start=_at(12))
    seen = list(states.values())
    end = 8 if sun is _winter_sun else 12
    # Two days from noon to noon; the second night ends at 8, or only after the run.
    assert sum(a is not b for a, b in zip(seen, seen[1:])) == (4 if end == 8 else 3)
    assert _night_hours(states, _TUESDAY + timedelta(days=1)) == [*range(0, end), 22, 23]


def test_an_evening_night_by_sun_event_without_a_morning_does_not_alternate():
    config = _config(night_trigger=NightTrigger.FIXED_TIME, night_fixed_time=None,
                     night_sun_event=SunEvent.SUNSET, morning_fixed_time=None, morning_enabled=False)
    times = SunEventTimes(next_sunset=_at(16, day=_TUESDAY + timedelta(days=1)), rising=True)
    previous = LifecycleState.NIGHT
    for hour in range(0, 12):
        now = _at(hour, day=_TUESDAY + timedelta(days=1))
        previous = _state(now, config, previous, _winter_sun(now), times)
        assert previous is (LifecycleState.NIGHT if hour < 8 else LifecycleState.DAY), hour
