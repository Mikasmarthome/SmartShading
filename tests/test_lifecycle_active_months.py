"""Active months per lifecycle schedule — v1.2.0-beta.1, Beta.1-T1.

Lets a night/morning schedule be restricted to a subset of calendar
months (e.g. September through March for a winter schedule), following the
same additive pattern as LifecycleScheduleMode (weekday/weekend): a single
NightDayLifecycleConfig field, resolved once per cycle, with no zone/window
plumbing and no revival of the unused lifecycle_config_id mechanism.

Coverage:
  AM-01  Default (active_months=None) behaves exactly like before — regression.
  AM-02  Current month included → night trigger fires normally.
  AM-03  Current month excluded → night trigger does not fire, state stays DAY.
  AM-04  Year boundary: Sep-Mar list includes December and January correctly.
  AM-05  Year boundary: Sep-Mar list excludes a mid-list-boundary month (April).
  AM-06  check_night_interval_active() is also gated by active_months.
  AM-07  Bootstrap carryover is not created for an inactive month.
  AM-08  A NIGHT state carried into a newly-inactive month ends with its
         morning; a NIGHT of an inactive month releases to DAY.
  AM-09  Weekday/Weekend schedule_mode combined with active_months still
         resolves the correct weekday/weekend profile when the month is active.
  AM-10  Storage round-trip: missing "active_months" key (pre-beta configs)
         deserializes to None (unrestricted) — backward compatibility.
  AM-11  Storage round-trip: an explicit month list survives serialize/deserialize.
  AM-12  A running night keeps the plan it started with until the morning.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from custom_components.smartshading.config_entry_data import (
    _lifecycle_config_from_storage,
    to_storage_dict,
    SmartShadingConfigEntryData,
)
from custom_components.smartshading.engines.lifecycle_engine import (
    LifecycleEngine,
    check_night_interval_active,
)
from custom_components.smartshading.models.lifecycle import (
    LifecycleScheduleMode,
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
)

_UTC = timezone.utc


def _local(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, 0, tzinfo=_UTC)


def _config(active_months: list[int] | None = None, **overrides) -> NightDayLifecycleConfig:
    defaults = dict(
        id="test",
        night_enabled=True,
        night_trigger=NightTrigger.FIXED_TIME,
        night_fixed_time=time(22, 0),
        morning_enabled=True,
        morning_trigger=MorningTrigger.FIXED_TIME,
        morning_fixed_time=time(6, 0),
        active_months=active_months,
    )
    defaults.update(overrides)
    return NightDayLifecycleConfig(**defaults)


# ---------------------------------------------------------------------------
# AM-01 — Default behaves exactly like before.
# ---------------------------------------------------------------------------

class TestDefaultUnrestricted:
    def test_active_months_default_is_none(self):
        assert NightDayLifecycleConfig(id="x").active_months is None

    def test_none_active_months_fires_night_in_any_month(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=None)
        for month in (1, 6, 12):
            state = engine.get_lifecycle_state(
                _local(month, 15, 23, 0), None, cfg, LifecycleState.DAY,
            )
            assert state is LifecycleState.NIGHT, month


# ---------------------------------------------------------------------------
# AM-02 / AM-03 — active_months gates night trigger.
# ---------------------------------------------------------------------------

class TestActiveMonthGating:
    def test_current_month_included_fires_normally(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        state = engine.get_lifecycle_state(
            _local(12, 15, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.NIGHT

    def test_current_month_excluded_never_fires(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        state = engine.get_lifecycle_state(
            _local(6, 15, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.DAY


# ---------------------------------------------------------------------------
# AM-04 / AM-05 — year boundary correctness.
# ---------------------------------------------------------------------------

class TestYearBoundary:
    def test_december_and_january_both_active_for_winter_rule(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        dec_state = engine.get_lifecycle_state(
            _local(12, 31, 23, 0), None, cfg, LifecycleState.DAY,
        )
        jan_state = engine.get_lifecycle_state(
            _local(1, 1, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert dec_state is LifecycleState.NIGHT
        assert jan_state is LifecycleState.NIGHT

    def test_april_excluded_from_winter_rule(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        state = engine.get_lifecycle_state(
            _local(4, 1, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.DAY

    def test_summer_rule_apr_aug_active_in_july(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[4, 5, 6, 7, 8])
        state = engine.get_lifecycle_state(
            _local(7, 15, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.NIGHT

    def test_summer_rule_apr_aug_inactive_in_december(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[4, 5, 6, 7, 8])
        state = engine.get_lifecycle_state(
            _local(12, 15, 23, 0), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.DAY


# ---------------------------------------------------------------------------
# AM-06 — check_night_interval_active() gated too.
# ---------------------------------------------------------------------------

class TestCheckNightIntervalActive:
    def test_active_month_returns_true(self):
        cfg = _config(active_months=[12])
        assert check_night_interval_active(_local(12, 15, 23, 0), None, cfg) is True

    def test_inactive_month_returns_false(self):
        cfg = _config(active_months=[12])
        assert check_night_interval_active(_local(6, 15, 23, 0), None, cfg) is False


# ---------------------------------------------------------------------------
# AM-07 — bootstrap carryover suppressed for an inactive month.
# ---------------------------------------------------------------------------

class TestCarryoverGating:
    def test_no_carryover_bootstrap_in_inactive_month(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[12])
        # After-midnight, before-morning window that would normally bootstrap
        # NIGHT via carryover detection — but June is not in active_months.
        state = engine.get_lifecycle_state(
            _local(6, 15, 0, 15), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.DAY

    def test_carryover_bootstrap_still_works_in_active_month(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[12])
        state = engine.get_lifecycle_state(
            _local(12, 15, 0, 15), None, cfg, LifecycleState.DAY,
        )
        assert state is LifecycleState.NIGHT


# ---------------------------------------------------------------------------
# AM-08 — NIGHT carried into a newly-inactive month ends with its morning.
# ---------------------------------------------------------------------------

class TestReleaseOnMonthRollover:
    def test_night_lasts_until_its_morning_when_month_becomes_inactive(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[12])
        # Entered on Dec 31, now it is January: the running night keeps its plan.
        assert engine.get_lifecycle_state(
            _local(1, 1, 3, 0), None, cfg, LifecycleState.NIGHT,
        ) is LifecycleState.NIGHT
        assert engine.get_lifecycle_state(
            _local(1, 1, 6, 0), None, cfg, LifecycleState.NIGHT,
        ) is LifecycleState.MORNING

    def test_night_of_an_inactive_month_releases_to_day(self):
        # For example after the months were changed: NIGHT must not persist.
        state = LifecycleEngine().get_lifecycle_state(
            _local(1, 2, 3, 0), None, _config(active_months=[12]), LifecycleState.NIGHT,
        )
        assert state is LifecycleState.DAY


# ---------------------------------------------------------------------------
# AM-09 — combines cleanly with WEEKDAY_WEEKEND schedule_mode.
# ---------------------------------------------------------------------------

class TestCombinedWithWeekdayWeekend:
    def test_weekend_profile_still_used_when_month_active(self):
        engine = LifecycleEngine()
        # 2026-12-19 is a Saturday.
        cfg = _config(
            active_months=[12],
            schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
            weekend_night_fixed_time=time(23, 0),
        )
        profile = engine.active_profile(_local(12, 19, 12, 0), cfg)
        assert profile.night_fixed_time == time(23, 0)

    def test_weekday_weekend_schedule_still_unaffected_when_no_active_months(self):
        engine = LifecycleEngine()
        cfg = _config(
            active_months=None,
            schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
            weekend_night_fixed_time=time(23, 0),
        )
        profile = engine.active_profile(_local(12, 19, 12, 0), cfg)
        assert profile.night_fixed_time == time(23, 0)


# ---------------------------------------------------------------------------
# AM-10 / AM-11 — storage round-trip / backward compatibility.
# ---------------------------------------------------------------------------

class TestStorageRoundTrip:
    def test_missing_key_defaults_to_none(self):
        raw = {"id": "default", "night_enabled": True}  # pre-beta config, no key
        cfg = _lifecycle_config_from_storage(raw)
        assert cfg.active_months is None

    def test_explicit_list_survives_round_trip(self):
        data = SmartShadingConfigEntryData(
            name="Test",
            use_home_location=True,
            lifecycle_config=NightDayLifecycleConfig(
                id="default", active_months=[9, 10, 11, 12, 1, 2, 3],
            ),
        )
        stored = to_storage_dict(data)
        restored = _lifecycle_config_from_storage(stored["lifecycle_config"])
        assert restored.active_months == [9, 10, 11, 12, 1, 2, 3]

    def test_none_survives_round_trip(self):
        data = SmartShadingConfigEntryData(
            name="Test",
            use_home_location=True,
            lifecycle_config=NightDayLifecycleConfig(id="default", active_months=None),
        )
        stored = to_storage_dict(data)
        restored = _lifecycle_config_from_storage(stored["lifecycle_config"])
        assert restored.active_months is None


# ---------------------------------------------------------------------------
# AM-12 — a running night keeps the plan it started with until the morning.
# ---------------------------------------------------------------------------

_FRIDAY = datetime(2026, 6, 26, tzinfo=_UTC)
_SUNDAY = _FRIDAY + timedelta(days=2)


def _below(now: datetime) -> float:
    return 30.0 if 5 <= now.hour < 21 else -10.0


def _walk(cfg, start: datetime, hours: int, sun=_below):
    """Every quarter of an hour: [(time, state, night position while it is night)]."""
    engine, state, seen = LifecycleEngine(), LifecycleState.DAY, []
    for step in range(hours * 4):
        now = start + timedelta(minutes=15 * step)
        state = engine.get_lifecycle_state(now, sun(now), cfg, state)
        night = state is LifecycleState.NIGHT
        seen.append((now, state, engine.active_profile(now, cfg).night_position if night else None))
    return seen


def _changes(seen):
    """(day, HH:MM, state, night position) of every change after the first entry."""
    return [(b[0].day, f"{b[0]:%H:%M}", b[1].value, b[2])
            for a, b in zip(seen, seen[1:]) if a[1:] != b[1:] and b[1] is not LifecycleState.DAY]


class TestRunningNightKeepsItsPlan:
    @pytest.mark.parametrize("trigger", [
        NightTrigger.FIXED_TIME, NightTrigger.BOTH, NightTrigger.SUN_ELEVATION])
    def test_the_last_night_of_the_active_months_ends_in_the_morning(self, trigger):
        cfg = _config(active_months=[6], night_trigger=trigger, night_sun_elevation_deg=-6.0)
        changes = _changes(_walk(cfg, datetime(2026, 6, 30, 12, tzinfo=_UTC), 48))
        start = "22:00" if trigger is NightTrigger.FIXED_TIME else "21:00"
        assert changes == [(30, start, "night", 0), (1, "06:00", "morning", None)]

    @pytest.mark.parametrize("trigger", [
        NightTrigger.FIXED_TIME, NightTrigger.BOTH, NightTrigger.SUN_ELEVATION])
    def test_the_first_active_month_starts_with_its_first_evening(self, trigger):
        cfg = _config(active_months=[6], night_trigger=trigger, night_sun_elevation_deg=-6.0)
        changes = _changes(_walk(cfg, datetime(2026, 5, 31, 12, tzinfo=_UTC), 48))
        assert [c[:3] for c in changes] == [
            (1, "22:00" if trigger is NightTrigger.FIXED_TIME else "21:00", "night"),
            (2, "06:00", "morning")]

    def test_a_restart_in_the_last_night_and_its_morning(self):
        cfg = _config(active_months=[6])
        engine = LifecycleEngine()
        at_three = datetime(2026, 7, 1, 3, tzinfo=_UTC)
        assert engine.get_lifecycle_state(at_three, -10.0, cfg) is LifecycleState.NIGHT
        assert check_night_interval_active(at_three, -10.0, cfg) is True
        assert engine.is_morning_trigger_due(at_three.replace(hour=8), 20.0, cfg) is True
        assert engine.is_morning_trigger_due(at_three.replace(day=2, hour=8), 20.0, cfg) is False

    def test_a_night_whose_morning_never_comes_ends_at_noon_of_the_inactive_month(self):
        cfg = _config(active_months=[6], morning_trigger=MorningTrigger.SUN_ELEVATION,
                      morning_sun_elevation_deg=50.0)
        engine = LifecycleEngine()
        for hour, expected in ((11, LifecycleState.NIGHT), (12, LifecycleState.DAY)):
            assert engine.get_lifecycle_state(
                datetime(2026, 7, 1, hour, tzinfo=_UTC), 30.0, cfg, LifecycleState.NIGHT) is expected

    @pytest.mark.parametrize("trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    def test_the_night_position_changes_with_the_evening_not_at_midnight(self, trigger):
        cfg = _config(night_trigger=trigger, night_sun_elevation_deg=-15.0,
                      schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
                      weekday_night_position=0, weekend_night_position=30,
                      weekday_night_fixed_time=time(22, 0), weekend_night_fixed_time=time(23, 0),
                      weekday_morning_fixed_time=time(6, 0), weekend_morning_fixed_time=time(9, 0))
        assert _changes(_walk(cfg, _FRIDAY.replace(hour=12), 96)) == [
            (26, "22:00", "night", 0), (27, "09:00", "morning", None),
            (27, "23:00", "night", 30), (28, "09:00", "morning", None),
            (28, "23:00", "night", 30), (29, "06:00", "morning", None),
            (29, "22:00", "night", 0), (30, "06:00", "morning", None)]

    def test_a_morning_after_noon_still_ends_the_night_with_its_plan(self):
        cfg = _config(active_months=[6], schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
                      morning_fixed_time=time(13, 0), weekday_night_position=0,
                      weekend_night_position=30)
        assert _changes(_walk(cfg, _FRIDAY.replace(hour=20), 24)) == [
            (26, "22:00", "night", 0), (27, "13:00", "morning", None)]
        assert _changes(_walk(cfg, datetime(2026, 6, 30, 20, tzinfo=_UTC), 24)) == [
            (30, "22:00", "night", 0), (1, "13:00", "morning", None)]

    @pytest.mark.parametrize("weekday, weekend, start, expected", [
        # Sunday's night time is after midnight, Monday's in the evening.
        (time(22, 0), time(1, 0), _SUNDAY, [(29, "01:00", "night", 30), (29, "06:00", "morning", None),
                                            (29, "22:00", "night", 0)]),
        # Friday's night time is after midnight, Saturday's in the evening.
        (time(1, 0), time(22, 0), _FRIDAY, [(27, "01:00", "night", 0), (27, "06:00", "morning", None),
                                            (27, "22:00", "night", 30)]),
        # Both after midnight: the night belongs to the day it starts on, as before.
        (time(1, 0), time(2, 0), _FRIDAY, [(27, "02:00", "night", 30), (27, "06:00", "morning", None)]),
    ], ids=["sunday_to_monday", "friday_to_saturday", "both_after_midnight"])
    def test_a_night_after_midnight_never_starts_at_midnight(self, weekday, weekend, start, expected):
        cfg = _config(schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
                      weekday_night_position=0, weekend_night_position=30,
                      weekday_night_fixed_time=weekday, weekend_night_fixed_time=weekend)
        assert _changes(_walk(cfg, start.replace(hour=12), 36)) == expected

    def test_a_weekend_without_a_day_sleeper_night_stays_open_after_its_morning(self):
        """Friday's leftover night time of 08:00 must not outlast Saturday's morning."""
        cfg = _config(schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
                      weekday_night_fixed_time=time(8, 0), weekday_morning_fixed_time=time(16, 0),
                      weekend_night_fixed_time=time(22, 0), weekend_morning_fixed_time=time(7, 0))
        assert _changes(_walk(cfg, _FRIDAY.replace(hour=18), 30)) == [(27, "22:00", "night", 0)]

    def test_the_diagnostics_name_the_plan_of_the_running_night(self):
        cfg = _config(active_months=[6], schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND)
        engine = LifecycleEngine()
        saturday = _FRIDAY + timedelta(days=1, hours=1)
        assert engine.schedule_diagnostics(saturday, cfg, LifecycleState.NIGHT).source == "weekday"
        assert engine.schedule_diagnostics(saturday, cfg).source == "weekend"
        july = datetime(2026, 7, 1, 1, tzinfo=_UTC)
        assert engine.schedule_diagnostics(july, cfg, LifecycleState.NIGHT).month_active is True
        assert engine.schedule_diagnostics(july, cfg).month_active is False
