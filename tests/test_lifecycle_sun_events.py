"""Selectable sun events per lifecycle schedule — v1.2.0-beta.1, Beta.1-T2.

Architecture (post architecture-review, before push): night_sun_event /
morning_sun_event are OPTIONAL OVERRIDES on NightDayLifecycleConfig, not a
5th value on NightTrigger/MorningTrigger. NightTrigger/MorningTrigger stay
at their original 4 values (DISABLED/SUN_ELEVATION/FIXED_TIME/BOTH),
unchanged since before this beta. None (default) leaves night_fixed_time/
morning_fixed_time exactly as entered. Set to a SunEvent, it resolves that
astronomical event (via HA's sun.sun `next_rising`/`next_setting`/
`next_dawn`/`next_dusk` attributes) into the SAME night_fixed_time /
morning_fixed_time slot every trigger type already compares against — so
_check_night_trigger(), _check_morning_trigger(), _is_night_carryover(),
and _evaluate_trigger() need zero sun-event-specific branches, and BOTH
(elevation OR time) automatically gets "elevation OR sun event" without a
new enum value.

Coverage:
  SE-01  Default behavior (no sun_event override) is unchanged.
  SE-02  Sunrise override as MORNING trigger (via FIXED_TIME).
  SE-03  Sunset override as NIGHT trigger (via FIXED_TIME).
  SE-04  Dawn override as MORNING trigger.
  SE-05  Dusk override as NIGHT trigger.
  SE-06  Different events selected for night vs. morning simultaneously.
  SE-07  Compatible with active_months (T1).
  SE-08  Compatible with WEEKDAY_WEEKEND schedule_mode (sun events shared,
         not weekday/weekend-specific).
  SE-09  Restart after the event has already happened today (carryover).
  SE-10  Restart before a still-pending future event.
  SE-11  Missing/unavailable sun data does not cause a false trigger.
  SE-12  Storage round-trip: explicit sun events survive serialize/deserialize.
  SE-13  Storage round-trip: pre-beta configs without the new keys default
         correctly (backward compatibility) — and explicit None round-trips too.
  SE-14  const.py: NightTrigger/MorningTrigger enum values are UNCHANGED
         (still exactly 4) — the core architectural claim of this design.
  SE-15  Invalid/unknown stored enum values fall back safely (to None), never raise.
  SE-16  BOTH automatically uses a configured sun_event as its time side —
         the exact limitation the earlier (superseded) design had.
  SE-17  Midnight-boundary event resolution (event just after midnight).
  SE-18  Bug-injection sanity check: prove the resolution mechanism is real,
         not a tautology.
  SE-19  An event after midnight or a missing one, over months of real sun.
  SE-20  A morning whose sunrise or dawn does not occur.
"""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone

import pytest

from custom_components.smartshading.config_entry_data import (
    _lifecycle_config_from_storage,
    to_storage_dict,
    SmartShadingConfigEntryData,
)
from custom_components.smartshading.const import LIFECYCLE_TRIGGER_OPTIONS, SUN_EVENT_OPTIONS
from custom_components.smartshading.engines.lifecycle_engine import (
    LifecycleEngine,
    SunEventTimes,
    _resolve_sun_event_time,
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

_UTC = timezone.utc


def _local(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, 0, tzinfo=_UTC)


def _config(**overrides) -> NightDayLifecycleConfig:
    """FIXED_TIME triggers (the mechanism the sun-event override plugs into)
    with a sun_event override set for both directions by default."""
    defaults = dict(
        id="test",
        night_enabled=True,
        night_trigger=NightTrigger.FIXED_TIME,
        night_sun_event=SunEvent.SUNSET,
        morning_enabled=True,
        morning_trigger=MorningTrigger.FIXED_TIME,
        morning_sun_event=SunEvent.SUNRISE,
    )
    defaults.update(overrides)
    return NightDayLifecycleConfig(**defaults)


# ---------------------------------------------------------------------------
# SE-01 — default behavior unchanged when no override is configured.
# ---------------------------------------------------------------------------

class TestDefaultBehaviorUnchanged:
    def test_fixed_time_config_without_override_ignores_sun_event_times(self):
        """A plain FIXED_TIME config (no sun_event override) must behave
        identically whether or not sun_event_times is supplied."""
        engine = LifecycleEngine()
        cfg = NightDayLifecycleConfig(
            id="t", night_enabled=True, night_trigger=NightTrigger.FIXED_TIME,
            night_fixed_time=time(22, 0), morning_enabled=True,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=time(6, 0),
        )
        now = _local(6, 15, 23, 0)
        sun_times = SunEventTimes(
            next_sunrise=_local(6, 16, 5, 0), next_sunset=_local(6, 15, 6, 0),
            next_dawn=None, next_dusk=None,
        )
        without = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, None)
        with_times = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert without == with_times == LifecycleState.NIGHT

    def test_night_sun_event_default_is_none(self):
        assert NightDayLifecycleConfig(id="x").night_sun_event is None

    def test_morning_sun_event_default_is_none(self):
        assert NightDayLifecycleConfig(id="x").morning_sun_event is None


# ---------------------------------------------------------------------------
# SE-02..SE-05 — each event type fires its respective trigger via the override.
# ---------------------------------------------------------------------------

class TestEventTypesFireCorrectly:
    def test_sunrise_override_as_morning_trigger(self):
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.DISABLED,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_sun_event=SunEvent.SUNRISE,
        )
        now = _local(6, 15, 7, 0)
        sun_times = SunEventTimes(next_sunrise=_local(6, 16, 5, 30))  # already passed today
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.NIGHT, sun_times)
        assert state is LifecycleState.MORNING

    def test_sunset_override_as_night_trigger(self):
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.SUNSET,
            morning_trigger=MorningTrigger.DISABLED,
        )
        now = _local(6, 15, 22, 0)
        sun_times = SunEventTimes(next_sunset=_local(6, 16, 21, 30))  # already passed today
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT

    def test_dawn_override_as_morning_trigger(self):
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.DISABLED,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_sun_event=SunEvent.DAWN,
        )
        now = _local(6, 15, 5, 30)
        sun_times = SunEventTimes(next_dawn=_local(6, 16, 4, 45))  # already passed today
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.NIGHT, sun_times)
        assert state is LifecycleState.MORNING

    def test_dusk_override_as_night_trigger(self):
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.DUSK,
            morning_trigger=MorningTrigger.DISABLED,
        )
        now = _local(6, 15, 22, 30)
        sun_times = SunEventTimes(next_dusk=_local(6, 16, 22, 0))  # already passed today
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT


# ---------------------------------------------------------------------------
# SE-06 — independent selection for night and morning.
# ---------------------------------------------------------------------------

class TestIndependentNightMorningEvents:
    def test_night_dusk_morning_sunrise(self):
        engine = LifecycleEngine()
        cfg = _config(night_sun_event=SunEvent.DUSK, morning_sun_event=SunEvent.SUNRISE)
        # Evening: dusk already passed -> NIGHT.
        evening = _local(9, 20, 20, 0)
        sun_times_evening = SunEventTimes(
            next_dusk=_local(9, 21, 19, 30), next_sunrise=_local(9, 21, 7, 0),
        )
        assert engine.get_lifecycle_state(
            evening, None, cfg, LifecycleState.DAY, sun_times_evening
        ) is LifecycleState.NIGHT

        # Morning: sunrise already passed -> MORNING.
        morning = _local(9, 21, 7, 30)
        sun_times_morning = SunEventTimes(
            next_dusk=_local(9, 21, 19, 25), next_sunrise=_local(9, 22, 7, 2),
        )
        assert engine.get_lifecycle_state(
            morning, None, cfg, LifecycleState.NIGHT, sun_times_morning
        ) is LifecycleState.MORNING


# ---------------------------------------------------------------------------
# SE-07 — compatible with active_months (T1).
# ---------------------------------------------------------------------------

class TestCompatibleWithActiveMonths:
    def test_sun_event_override_respects_inactive_month(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        now = _local(6, 15, 23, 0)  # June — not in active_months
        sun_times = SunEventTimes(next_sunset=_local(6, 16, 21, 30))
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.DAY

    def test_sun_event_override_fires_in_active_month(self):
        engine = LifecycleEngine()
        cfg = _config(active_months=[9, 10, 11, 12, 1, 2, 3])
        now = _local(12, 15, 20, 0)  # December — in active_months
        sun_times = SunEventTimes(next_sunset=_local(12, 16, 16, 30))
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT


# ---------------------------------------------------------------------------
# SE-08 — compatible with WEEKDAY_WEEKEND (sun events are shared, not split).
# ---------------------------------------------------------------------------

class TestCompatibleWithWeekdayWeekend:
    def test_sun_event_resolves_identically_on_weekday_and_weekend(self):
        engine = LifecycleEngine()
        cfg = _config(schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND)
        # 2026-09-19 is a Saturday (weekend), 2026-09-18 is a Friday (weekday).
        # Each next_sunset is dated to match its own "now" (still pending
        # today), matching HA's actual next_* invariant.
        weekend_sun_times = SunEventTimes(next_sunset=_local(9, 19, 19, 30))
        weekday_sun_times = SunEventTimes(next_sunset=_local(9, 18, 19, 32))
        weekend_profile = engine.active_profile(_local(9, 19, 12, 0), cfg, weekend_sun_times)
        weekday_profile = engine.active_profile(_local(9, 18, 12, 0), cfg, weekday_sun_times)
        # Same resolution mechanism regardless of weekday/weekend branch —
        # both correctly pick up their own day's still-pending sunset time.
        assert weekend_profile.night_fixed_time == time(19, 30)
        assert weekday_profile.night_fixed_time == time(19, 32)


# ---------------------------------------------------------------------------
# SE-09 / SE-10 — restart around an event.
# ---------------------------------------------------------------------------

class TestRestartAroundEvent:
    def test_restart_after_event_already_passed_bootstraps_night(self):
        """Fresh restart (previous=DAY) shortly after sunset already fired —
        must bootstrap NIGHT via the carryover path, not wait until tomorrow."""
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.SUNSET,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=time(6, 30),
            morning_sun_event=None,
        )
        now = _local(6, 16, 0, 20)  # post-midnight, before morning
        sun_times = SunEventTimes(next_sunset=_local(6, 16, 21, 40))  # already tonight's next -> passed
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT

    def test_restart_before_future_event_stays_day(self):
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.SUNSET,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=time(6, 30),
            morning_sun_event=None,
        )
        now = _local(6, 15, 18, 0)  # before tonight's sunset
        sun_times = SunEventTimes(next_sunset=_local(6, 15, 21, 40))  # still pending today
        state = engine.get_lifecycle_state(now, None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.DAY


# ---------------------------------------------------------------------------
# SE-11 — missing sun data never causes a false trigger.
# ---------------------------------------------------------------------------

class TestMissingSunDataFailsSafe:
    def test_sun_event_times_none_never_fires(self):
        engine = LifecycleEngine()
        cfg = _config()
        state = engine.get_lifecycle_state(_local(6, 15, 23, 0), None, cfg, LifecycleState.DAY, None)
        assert state is LifecycleState.DAY

    def test_specific_field_none_never_fires(self):
        engine = LifecycleEngine()
        cfg = _config(night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.DUSK)
        sun_times = SunEventTimes(next_dusk=None)  # dusk unavailable this cycle
        state = engine.get_lifecycle_state(_local(6, 15, 23, 0), None, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.DAY

    def test_resolve_sun_event_time_none_input_returns_none(self):
        assert _resolve_sun_event_time(_local(6, 15, 12, 0), None) is None

    def test_check_night_interval_active_with_missing_data(self):
        cfg = _config(night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.SUNSET)
        assert check_night_interval_active(_local(6, 15, 23, 0), None, cfg, None) is False


# ---------------------------------------------------------------------------
# SE-12 / SE-13 — storage round-trip.
# ---------------------------------------------------------------------------

class TestStorageRoundTrip:
    def test_explicit_sun_events_survive_round_trip(self):
        data = SmartShadingConfigEntryData(
            name="Test", use_home_location=True,
            lifecycle_config=NightDayLifecycleConfig(
                id="default", night_sun_event=SunEvent.DUSK, morning_sun_event=SunEvent.DAWN,
            ),
        )
        stored = to_storage_dict(data)
        restored = _lifecycle_config_from_storage(stored["lifecycle_config"])
        assert restored.night_sun_event is SunEvent.DUSK
        assert restored.morning_sun_event is SunEvent.DAWN

    def test_explicit_none_survives_round_trip(self):
        data = SmartShadingConfigEntryData(
            name="Test", use_home_location=True,
            lifecycle_config=NightDayLifecycleConfig(
                id="default", night_sun_event=None, morning_sun_event=None,
            ),
        )
        stored = to_storage_dict(data)
        assert stored["lifecycle_config"]["night_sun_event"] is None
        assert stored["lifecycle_config"]["morning_sun_event"] is None
        restored = _lifecycle_config_from_storage(stored["lifecycle_config"])
        assert restored.night_sun_event is None
        assert restored.morning_sun_event is None

    def test_missing_keys_default_to_none(self):
        raw = {"id": "default", "night_enabled": True}  # pre-beta config, no keys at all
        cfg = _lifecycle_config_from_storage(raw)
        assert cfg.night_sun_event is None
        assert cfg.morning_sun_event is None


# ---------------------------------------------------------------------------
# SE-14 — NightTrigger/MorningTrigger enum values are UNCHANGED.
# ---------------------------------------------------------------------------

class TestTriggerEnumUnchanged:
    def test_night_trigger_still_has_exactly_four_values(self):
        assert {t.value for t in NightTrigger} == {"disabled", "sun_elevation", "fixed_time", "both"}

    def test_morning_trigger_still_has_exactly_four_values(self):
        assert {t.value for t in MorningTrigger} == {"disabled", "sun_elevation", "fixed_time", "both"}

    def test_lifecycle_trigger_options_unchanged_at_four(self):
        assert set(LIFECYCLE_TRIGGER_OPTIONS) == {"disabled", "fixed_time", "sun_elevation", "both"}

    def test_sun_event_options_are_exactly_the_four_events(self):
        assert set(SUN_EVENT_OPTIONS) == {"sunrise", "sunset", "dawn", "dusk"}

    def test_sun_event_options_values_match_enum(self):
        assert set(SUN_EVENT_OPTIONS) == {e.value for e in SunEvent}


# ---------------------------------------------------------------------------
# SE-15 — invalid stored enum values fall back safely (to None).
# ---------------------------------------------------------------------------

class TestInvalidStoredValues:
    def test_unknown_night_sun_event_falls_back_to_none(self):
        raw = {"id": "default", "night_sun_event": "solar_noon_bogus"}
        cfg = _lifecycle_config_from_storage(raw)
        assert cfg.night_sun_event is None

    def test_unknown_morning_sun_event_falls_back_to_none(self):
        raw = {"id": "default", "morning_sun_event": "not_a_real_event"}
        cfg = _lifecycle_config_from_storage(raw)
        assert cfg.morning_sun_event is None

    def test_unknown_value_never_raises(self):
        # Whole-storage smoke: garbage in every enum-ish field must not raise.
        raw = {
            "id": "default",
            "night_trigger": "garbage",
            "morning_trigger": "garbage",
            "schedule_mode": "garbage",
            "night_sun_event": "garbage",
            "morning_sun_event": "garbage",
        }
        cfg = _lifecycle_config_from_storage(raw)
        assert cfg.night_sun_event is None
        assert cfg.morning_sun_event is None


# ---------------------------------------------------------------------------
# SE-16 — BOTH automatically uses a configured sun_event override.
#
# This is the architectural upgrade over the superseded SUN_EVENT-as-
# trigger-value design (which structurally COULD NOT express "elevation OR
# sun event" without a 6th enum value — see engines/lifecycle_engine.py
# module docstring "Sun events"). Under the override design, BOTH just
# reads whatever night_fixed_time _active_profile() resolved, exactly like
# FIXED_TIME does, with zero extra code.
# ---------------------------------------------------------------------------

class TestBothTriggerUsesSunEventOverride:
    def test_both_fires_via_sun_event_when_elevation_not_yet_met(self):
        engine = LifecycleEngine()
        cfg = NightDayLifecycleConfig(
            id="t", night_enabled=True, night_trigger=NightTrigger.BOTH,
            night_sun_elevation_deg=-10.0,  # strict — elevation not yet met
            night_fixed_time=None,
            night_sun_event=SunEvent.DUSK,  # BOTH now uses this automatically
            morning_enabled=True, morning_trigger=MorningTrigger.DISABLED,
        )
        now = _local(6, 15, 22, 0)
        sun_times = SunEventTimes(next_dusk=_local(6, 16, 21, 40))  # already passed today
        # Elevation well above -10° (not met), but dusk (-6°) already passed.
        state = engine.get_lifecycle_state(now, -6.5, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT

    def test_both_still_fires_via_elevation_when_sun_event_not_yet_passed(self):
        """The reverse: elevation condition met, sun event still pending —
        BOTH's OR-semantics still work in the other direction too."""
        engine = LifecycleEngine()
        cfg = NightDayLifecycleConfig(
            id="t", night_enabled=True, night_trigger=NightTrigger.BOTH,
            night_sun_elevation_deg=-2.0,  # lenient — easily met
            night_fixed_time=None,
            night_sun_event=SunEvent.DUSK,
            morning_enabled=True, morning_trigger=MorningTrigger.DISABLED,
        )
        now = _local(6, 15, 20, 0)
        sun_times = SunEventTimes(next_dusk=_local(6, 15, 21, 40))  # still pending tonight
        state = engine.get_lifecycle_state(now, -5.0, cfg, LifecycleState.DAY, sun_times)
        assert state is LifecycleState.NIGHT  # via elevation, not the (still-pending) sun event


# ---------------------------------------------------------------------------
# SE-17 — midnight-boundary event resolution.
# ---------------------------------------------------------------------------

class TestMidnightBoundary:
    def test_event_shortly_after_midnight_resolves_correctly(self):
        """A dusk event that happens to fall just after midnight (extreme
        latitude edge case) belongs to the evening before it."""
        engine = LifecycleEngine()
        cfg = _config(
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.DUSK,
            morning_trigger=MorningTrigger.DISABLED, morning_sun_event=None,
        )
        # A concrete (non-None) elevation is supplied so the carryover check's
        # None-elevation fail-safe (which conservatively assumes carryover
        # for ANY configured night trigger when elevation is unknown — a
        # pre-existing, deliberate behavior shared with FIXED_TIME, not
        # specific to sun events) does not mask the new-trigger check this
        # test targets. The values are those around a real dusk (-6°).
        # Just before the (very late) dusk on 2026-06-16.
        before = _local(6, 16, 0, 5)
        sun_times_before = SunEventTimes(next_dusk=_local(6, 16, 0, 10))
        assert engine.get_lifecycle_state(
            before, -5.8, cfg, LifecycleState.DAY, sun_times_before
        ) is LifecycleState.DAY

        # Just after — next_dusk has rolled over to tomorrow.
        after = _local(6, 16, 0, 15)
        sun_times_after = SunEventTimes(next_dusk=_local(6, 17, 0, 9))
        assert engine.get_lifecycle_state(
            after, -6.1, cfg, LifecycleState.DAY, sun_times_after
        ) is LifecycleState.NIGHT


# ---------------------------------------------------------------------------
# SE-18 — bug-injection sanity check.
# ---------------------------------------------------------------------------

class TestSanityCheck:
    def test_resolution_is_real_not_tautological(self):
        """Prove the sun-event resolution mechanism actually drives the
        result: swapping which event is configured must change the outcome
        for an otherwise-identical scenario. Dawn always precedes sunrise
        chronologically, so a "now" between the two gives a coherent
        real-world case where one has fired and the other hasn't yet."""
        engine = LifecycleEngine()
        now = _local(6, 15, 6, 15)  # between dawn (~06:00) and sunrise (~06:35)
        sun_times = SunEventTimes(
            next_sunrise=_local(6, 15, 6, 35),  # still pending today
            next_dawn=_local(6, 16, 5, 58),     # already passed today -> rolled to tomorrow
        )
        cfg_sunrise = _config(
            night_trigger=NightTrigger.DISABLED,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_sun_event=SunEvent.SUNRISE,
        )
        cfg_dawn = _config(
            night_trigger=NightTrigger.DISABLED,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_sun_event=SunEvent.DAWN,
        )
        state_sunrise = engine.get_lifecycle_state(now, None, cfg_sunrise, LifecycleState.NIGHT, sun_times)
        state_dawn = engine.get_lifecycle_state(now, None, cfg_dawn, LifecycleState.NIGHT, sun_times)
        assert state_sunrise is LifecycleState.NIGHT    # sunrise still pending -> no transition
        assert state_dawn is LifecycleState.MORNING     # dawn already passed -> releases
        assert state_sunrise != state_dawn


# ---------------------------------------------------------------------------
# SE-19 — the event of an evening can come after midnight or not at all.
#
# Several months with a computed sun: declination and equation of time give the
# elevation and, from it, the same `next_*` attributes that sun.sun reports.
# ---------------------------------------------------------------------------

_ALTITUDE = {SunEvent.SUNSET: -0.833, SunEvent.DUSK: -6.0}
_REYKJAVIK = (64.15, -21.94, 0)   # solar midnight about 01:28
_OSLO = (59.91, 10.75, 2)         # about 01:17 (summer time)
_TROMSO = (69.65, 18.96, 2)       # about 00:45 (summer time)
_BERLIN = (52.52, 13.40, 2)


def _sun_angles(when: datetime) -> tuple[float, float]:
    """Declination in radians and equation of time in minutes."""
    utc = when.astimezone(timezone.utc)
    g = 2 * math.pi / 365 * (utc.timetuple().tm_yday - 1 + (utc.hour - 12) / 24)
    eq_time = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                        - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    return decl, eq_time


class _Sky:
    def __init__(self, place) -> None:
        latitude, self.longitude, offset = place
        self.latitude = math.radians(latitude)
        self.tz = timezone(timedelta(hours=offset))

    def elevation(self, when: datetime) -> float:
        decl, eq_time = _sun_angles(when)
        utc = when.astimezone(timezone.utc)
        solar_minutes = utc.hour * 60 + utc.minute + utc.second / 60 + eq_time + 4 * self.longitude
        hour_angle = math.radians(solar_minutes / 4 - 180)
        true = math.degrees(math.asin(
            math.sin(self.latitude) * math.sin(decl)
            + math.cos(self.latitude) * math.cos(decl) * math.cos(hour_angle)))
        # sun.sun includes the refraction at the horizon: about -0.37 at sunset.
        return true + 0.46 if true > -1.0 else true

    def settings(
        self, altitude: float, first: datetime, days: int, direction: int = 1,
    ) -> list[datetime]:
        """Every time the sun sinks (or, with -1, rises) through `altitude`; none on a
        day it does not."""
        found = []
        for day in range(days):
            noon = first.astimezone(timezone.utc).replace(hour=12) + timedelta(days=day)
            decl, eq_time = _sun_angles(noon + timedelta(hours=11 * direction - self.longitude / 15))
            cos_h = ((math.sin(math.radians(altitude)) - math.sin(self.latitude) * math.sin(decl))
                     / (math.cos(self.latitude) * math.cos(decl)))
            if abs(cos_h) <= 1:
                minutes = direction * 4 * math.degrees(math.acos(cos_h)) - 4 * self.longitude - eq_time
                found.append((noon + timedelta(minutes=minutes)).astimezone(self.tz))
        return found


def _simulate(place, event, first: tuple[int, int], days: int, **overrides):
    """Run the engine every five minutes from noon: {evening: [night start, night end]}."""
    sky = _Sky(place)
    engine = LifecycleEngine()
    cfg = _config(night_sun_event=event, morning_sun_event=None, morning_fixed_time=time(7, 0),
                  **overrides)
    start = datetime(2026, *first, 12, tzinfo=sky.tz)
    events = sky.settings(_ALTITUDE[event], start - timedelta(days=1), days + 200)
    attribute = {SunEvent.SUNSET: "next_sunset", SunEvent.DUSK: "next_dusk"}[event]
    state, nights = LifecycleState.DAY, {}
    for step in range(days * 288):
        now = start + timedelta(minutes=5 * step)
        elevation = sky.elevation(now)
        times = SunEventTimes(
            rising=sky.elevation(now + timedelta(minutes=1)) > elevation,
            **{attribute: next(e for e in events if e > now)})
        new = engine.get_lifecycle_state(now, elevation, cfg, state, times)
        evening = (now - timedelta(hours=12)).date()
        if new is LifecycleState.NIGHT and state is not LifecycleState.NIGHT:
            assert evening not in nights, f"second night start at {now}"
            nights[evening] = [now, None]
        elif new is not LifecycleState.NIGHT and state is LifecycleState.NIGHT:
            nights[evening][1] = now
        state = new
    by_evening = {(e - timedelta(hours=12)).date(): e for e in events}
    evenings = [(start + timedelta(days=d)).date() for d in range(days)]
    return nights, {e: by_evening[e] for e in evenings if e in by_evening}, evenings


class TestEventAfterMidnightOrMissing:
    @pytest.mark.parametrize("place, event, first, days", [
        (_REYKJAVIK, SunEvent.SUNSET, (6, 1), 45),   # up to 00:03 around the solstice
        (_REYKJAVIK, SunEvent.DUSK, (5, 1), 110),    # after midnight, then none until late July
        (_OSLO, SunEvent.DUSK, (5, 20), 70),         # after midnight around the solstice
        (_TROMSO, SunEvent.SUNSET, (5, 1), 110),     # midnight sun
        (_BERLIN, SunEvent.DUSK, (6, 1), 30),        # always before midnight
    ], ids=["reykjavik_sunset", "reykjavik_dusk", "oslo_dusk", "tromso_sunset", "berlin_dusk"])
    def test_every_night_starts_with_its_event_and_ends_in_the_morning(
            self, place, event, first, days):
        nights, events, evenings = _simulate(place, event, first, days)
        for evening, at in events.items():
            begin, end = nights[evening]
            assert timedelta(0) <= begin - at <= timedelta(minutes=5), evening
            assert (end.hour, end.minute) == (7, 0), evening
        # No event, no night. Only the evening right next to one with an event may count
        # as a night: the sun misses the event by a hair there.
        without = set(nights) - set(events)
        assert len(without) <= 2
        for evening in without:
            assert {evening - timedelta(days=1), evening + timedelta(days=1)} & set(events), evening
            assert nights[evening][0].hour < 7

    def test_the_simulation_covers_events_after_midnight_and_missing_ones(self):
        sky_dusk = _simulate(_REYKJAVIK, SunEvent.DUSK, (5, 1), 110)[1:]
        assert len(sky_dusk[0]) < len(sky_dusk[1]) - 40
        assert any(e.hour < 2 for e in sky_dusk[0].values())
        assert len(_simulate(_TROMSO, SunEvent.SUNSET, (5, 1), 110)[1]) < 60

    @pytest.mark.parametrize("not_before, not_after, expected", [
        (time(21, 0), time(23, 30), (23, 30)),
        (None, time(23, 30), (23, 30)),
        (None, time(0, 30), (0, 30)),
    ])
    def test_the_latest_time_starts_a_night_without_an_event(self, not_before, not_after, expected):
        nights, events, evenings = _simulate(
            _TROMSO, SunEvent.SUNSET, (6, 10), 14,
            night_not_before=not_before, night_not_after=not_after)
        assert events == {}
        assert [(n[0].hour, n[0].minute) for _, n in sorted(nights.items())] == [expected] * 14

    def test_the_earliest_time_alone_does_not_start_a_night(self):
        nights, _, _ = _simulate(_TROMSO, SunEvent.SUNSET, (6, 10), 14, night_not_before=time(21, 0))
        assert nights == {}

    def test_the_earliest_time_delays_an_event_after_midnight_only_within_the_same_night(self):
        nights, events, _ = _simulate(
            _REYKJAVIK, SunEvent.SUNSET, (6, 18), 5, night_not_before=time(21, 0))
        for evening, at in events.items():
            assert timedelta(0) <= nights[evening][0] - at <= timedelta(minutes=5)

    def test_a_restart_before_and_after_an_event_after_midnight(self):
        cfg = _config(night_sun_event=SunEvent.DUSK, morning_sun_event=None,
                      morning_fixed_time=time(7, 0))
        engine = LifecycleEngine()
        pending = SunEventTimes(next_dusk=_local(6, 16, 0, 20), rising=False)
        passed = SunEventTimes(next_dusk=_local(6, 17, 0, 21), rising=False)
        later = passed._replace(rising=True)
        for now, elevation, times, expected in (
            (_local(6, 16, 0, 5), -5.8, pending, LifecycleState.DAY),
            (_local(6, 16, 0, 25), -6.1, passed, LifecycleState.NIGHT),
            (_local(6, 16, 3, 30), -3.0, later, LifecycleState.NIGHT),
            (_local(6, 16, 7, 30), 20.0, later, LifecycleState.DAY),
            (_local(6, 16, 15, 0), 40.0, later, LifecycleState.DAY),
            (_local(6, 16, 23, 30), -4.0, passed, LifecycleState.DAY),
        ):
            assert engine.get_lifecycle_state(
                now, elevation, cfg, LifecycleState.DAY, times) is expected, now
            assert check_night_interval_active(now, elevation, cfg, times) is (
                expected is LifecycleState.NIGHT), now

    def test_a_night_after_midnight_without_a_morning_ends_at_sunrise(self):
        cfg = _config(night_sun_event=SunEvent.DUSK, morning_enabled=False)
        times = SunEventTimes(next_dusk=_local(6, 17, 0, 21), rising=True)
        engine = LifecycleEngine()
        for previous in (LifecycleState.DAY, LifecycleState.NIGHT):
            assert engine.get_lifecycle_state(
                _local(6, 16, 2, 0), -3.0, cfg, previous, times) is LifecycleState.NIGHT
            assert engine.get_lifecycle_state(
                _local(6, 16, 4, 0), 1.0, cfg, previous, times) is LifecycleState.DAY

    def test_polar_night_starts_at_noon_and_ends_in_the_morning(self):
        """The sun has not risen: its last setting still counts, but the morning opens."""
        cfg = _config(night_sun_event=SunEvent.SUNSET, morning_sun_event=None,
                      morning_fixed_time=time(7, 0))
        times = SunEventTimes(next_sunset=_local(12, 31, 12, 30).replace(year=2027))
        engine = LifecycleEngine()
        for hour, previous, expected in (
            (6, LifecycleState.NIGHT, LifecycleState.NIGHT),
            (7, LifecycleState.NIGHT, LifecycleState.MORNING),
            (9, LifecycleState.DAY, LifecycleState.DAY),
            (12, LifecycleState.DAY, LifecycleState.NIGHT),
        ):
            assert engine.get_lifecycle_state(
                _local(12, 15, hour), -5.0, cfg, previous, times) is expected, hour


# ---------------------------------------------------------------------------
# SE-20 — a morning whose sunrise or dawn does not occur.
# ---------------------------------------------------------------------------

def _mornings(place, event, first: tuple[int, int], days: int, **overrides):
    """Night at 22:00, every five minutes: ({date: morning}, {date: event})."""
    sky = _Sky(place)
    engine = LifecycleEngine()
    cfg = _config(**{**dict(night_sun_event=None, night_fixed_time=time(22, 0),
                            morning_sun_event=event, morning_fixed_time=time(6, 30)), **overrides})
    start = datetime(2026, *first, 12, tzinfo=sky.tz)
    altitude, attribute = {SunEvent.SUNRISE: (-0.833, "next_sunrise"),
                           SunEvent.DAWN: (-6.0, "next_dawn")}[event]
    events = sky.settings(altitude, start - timedelta(days=1), days + 200, direction=-1)
    state, mornings = LifecycleState.DAY, {}
    for step in range(days * 288):
        now = start + timedelta(minutes=5 * step)
        elevation = sky.elevation(now)
        times = SunEventTimes(
            rising=sky.elevation(now + timedelta(minutes=1)) > elevation,
            **{attribute: next(e for e in events if e > now)})
        state = engine.get_lifecycle_state(now, elevation, cfg, state, times)
        if state is LifecycleState.MORNING:
            assert now.date() not in mornings, now
            mornings[now.date()] = now
    return mornings, {e.date(): e for e in events if start < e < now}


class TestMissingMorningEvent:
    @pytest.mark.parametrize("place, event, first, days", [
        (_REYKJAVIK, SunEvent.DAWN, (5, 1), 110),      # white nights
        (_TROMSO, SunEvent.SUNRISE, (5, 1), 110),      # midnight sun
        (_TROMSO, SunEvent.SUNRISE, (11, 10), 90),     # polar night
        (_BERLIN, SunEvent.DAWN, (6, 1), 30),          # always there
    ], ids=["white_nights", "midnight_sun", "polar_night", "berlin"])
    def test_the_configured_time_replaces_a_missing_event(self, place, event, first, days):
        mornings, events = _mornings(place, event, first, days)
        assert len(mornings) == days
        odd = []
        for day, at in mornings.items():
            if day in events and timedelta(0) <= at - events[day] <= timedelta(minutes=5):
                continue
            if day in events or (at.hour, at.minute) != (6, 30):
                odd.append(day)
        # Only right next to a gap: the last event looks like a missing one, and the
        # day before the first one looks like a day with an event.
        assert len(odd) <= 2
        for day in odd:
            neighbours = {day - timedelta(days=1), day + timedelta(days=1)}
            assert neighbours & set(events) and not neighbours <= set(events), day
        assert not [at for at in mornings.values() if (at.hour, at.minute) == (0, 0)]

    @pytest.mark.parametrize("overrides, expected", [
        (dict(morning_not_after=time(8, 0)), (8, 0)),
        (dict(morning_not_before=time(5, 0), morning_not_after=time(8, 0)), (8, 0)),
        (dict(morning_not_before=time(7, 15)), (7, 15)),
        (dict(morning_not_before=time(5, 0)), (6, 30)),
        (dict(morning_fixed_time=None), (6, 30)),
    ])
    def test_the_limits_apply_without_an_event(self, overrides, expected):
        mornings, events = _mornings(_TROMSO, SunEvent.SUNRISE, (6, 10), 5, **overrides)
        assert events == {}
        assert [(at.hour, at.minute) for at in mornings.values()] == [expected] * 5

    def test_the_weekend_uses_its_own_configured_time(self):
        mornings, _ = _mornings(
            _TROMSO, SunEvent.SUNRISE, (6, 11), 4,      # Friday to Monday
            schedule_mode=LifecycleScheduleMode.WEEKDAY_WEEKEND,
            weekday_night_fixed_time=time(22, 0), weekend_night_fixed_time=time(22, 0),
            weekday_morning_fixed_time=time(6, 0), weekend_morning_fixed_time=time(9, 0))
        assert [at.hour for at in mornings.values()] == [6, 9, 9, 6]

    def test_missing_sun_data_still_causes_no_morning(self):
        cfg = _config(night_sun_event=None, night_fixed_time=time(22, 0),
                      morning_fixed_time=time(6, 30))
        for times in (None, SunEventTimes()):
            assert LifecycleEngine().get_lifecycle_state(
                _local(6, 16, 9, 0), None, cfg, LifecycleState.NIGHT, times) is LifecycleState.NIGHT
