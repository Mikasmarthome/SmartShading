"""Night/Day Lifecycle Engine. See ARCHITECTURE.md §5.6.

No Home Assistant dependency - takes the current time and sun elevation
as plain inputs (already read by the coordinator every cycle for
exposure purposes), exactly like SunEngine/ExposureEngine.

Also hosts PresenceDebouncer (pure absence-delay logic).

Schedule mode
-------------
When NightDayLifecycleConfig.schedule_mode is WEEKDAY_WEEKEND the engine
selects between weekday and weekend fixed-time and position fields based on
the local weekday of `now`.  Monday–Friday (weekday() 0–4) use the weekday
profile; Saturday–Sunday (weekday() 5–6) use the weekend profile.

The active profile affects:
  - night fixed_time threshold  (weekday vs weekend)
  - morning fixed_time threshold
  - night_position / morning_position used in coordinator shading target

Sun-elevation thresholds are shared across both profiles because elevation
is a physical property of the sky, not a social schedule.

Active months
-------------
NightDayLifecycleConfig.active_months (v1.2.0-beta.1), when set, restricts
night/morning trigger evaluation to the listed calendar months (1-12).
None (default) is unrestricted — every month, unchanged from prior versions.
Outside the active months the schedule behaves as if night_enabled and
morning_enabled were both False for that cycle: no new NIGHT is entered.
The night of the last active evening still ends with its morning (see "Plan
of a running night"); if that morning has not come by noon, it releases to DAY
instead of waiting for a trigger that may never fire.

Plan of a running night
-----------------------
A night keeps the plan it started with until its morning: active month, night
time and night position are those of the evening before (_night_plan_day()), so
a new month or the change between weekday and weekend moves nothing at midnight.
Morning time and position are those of the calendar day the morning falls on.

Sun events (v1.2.0-beta.1)
---------------------------
NightDayLifecycleConfig.night_sun_event / morning_sun_event (v1.2.0-beta.1)
is an OVERRIDE, not a 5th trigger type: None (default) leaves
night_fixed_time/morning_fixed_time exactly as entered — pre-beta behavior,
byte-for-byte. Set to a SunEvent.{SUNRISE,SUNSET,DAWN,DUSK}, it resolves
that event (via the coordinator-supplied SunEventTimes — HA's sun.sun
`next_rising`/`next_setting`/`next_dawn`/`next_dusk` attributes, already
converted to local time) directly into the SAME night_fixed_time /
morning_fixed_time slot every trigger type already compares against.

This is a deliberate architectural choice over adding a SUN_EVENT trigger
value: NightTrigger/MorningTrigger stay at their original 4 values
(DISABLED/SUN_ELEVATION/FIXED_TIME/BOTH) — _check_night_trigger(),
_check_morning_trigger(), _is_night_carryover(), and _evaluate_trigger()
need ZERO sun-event-specific branches, because a resolved sun event is
indistinguishable from a resolved fixed time by the time those functions
see it. It also means BOTH (elevation OR time) automatically gets "elevation
OR sun event" for free — a trigger-value-based design would need a 5th/6th
enum value to express that combination; this override-based design doesn't,
by construction. Sun events are shared across weekday/weekend profiles for
the same reason sun-elevation thresholds are: a physical property of the
sky, not a social schedule.

A sunset or dusk as night event belongs to an evening, not to a calendar day:
in summer it can come after midnight or not at all. _sun_night_start() decides
these; the resolved time of day described next applies to the other events.

A morning by sunrise or dawn must come every day, or the covers would stay closed
for weeks. On a day without the event (_morning_event_missing()) the latest morning
time applies, or the configured morning time if there is none.

_resolve_sun_event_time() recovers "did today's occurrence of this event
already happen" from HA's `next_*` attribute (which always points to the
NEXT/future occurrence — once today's has passed, it points to tomorrow's
instead) via a simple date comparison, with no extra per-cycle state:
  - next_event.date() == now.date():  event still pending today, use its
    time as-is.
  - next_event.date() != now.date():  today's occurrence already fired
    earlier today (that's why "next" now points elsewhere) -> return
    time.min (00:00) so _time_threshold_met() reports it as met for the
    rest of the day, exactly like an already-passed FIXED_TIME.
  - next_event is None (sun.sun unavailable/missing attribute): resolves
    to None -> _time_threshold_met() returns False -> fail-safe, the
    trigger never fires from absent data, same philosophy as
    SUN_ELEVATION's absent-evidence handling.

The evaluation always uses the LOCAL date embedded in `now`.  The coordinator
passes a HA-localised datetime for this reason.  Do NOT convert to UTC here.

Schedule clamp (v1.2.0-beta.1, T3)
-----------------------------------
NightDayLifecycleConfig.night_not_before/night_not_after and
morning_not_before/morning_not_after optionally bound the FINAL resolved
night/morning trigger time — whichever of night_fixed_time or a resolved
night_sun_event produced it (see "Sun events" above; the clamp does not
care which one it is). clamp_time() is applied inside _active_profile() as
the very last step, after sun-event resolution, on the already-selected
weekday/weekend-or-shared profile. _evaluate_trigger() needs no clamp-aware
branch, for exactly the same reason it needs no sun-event branch: by the
time it runs, profile.night_fixed_time/morning_fixed_time already IS the
final clamped value, indistinguishable from an unclamped fixed time. BOTH
therefore automatically compares against the clamped time on its time side,
with zero extra code.

clamp_time(resolved_time, not_before, not_after) semantics:
  - resolved_time is None (no fixed_time, no sun event, or absent sun data)
    -> None. A missing base value never produces a synthetic clamp result.
  - both bounds None -> resolved_time unchanged.
  - only not_before set -> max(resolved_time, not_before).
  - only not_after set -> min(resolved_time, not_after).
  - both set, not_before <= not_after -> resolved_time clamped into
    [not_before, not_after]. not_before == not_after is allowed and
    collapses the trigger to that single fixed time every cycle.
  - both set, not_before > not_after (an invalid window that should never
    reach here — the OptionsFlow validates and refuses to store one, see
    config_flow.py) -> resolved_time returned UNCLAMPED. This is a
    deliberate fail-safe for corrupted/hand-edited storage: silently picking
    one bound over the other would guess at user intent, and clamping to an
    empty range would produce no reachable trigger time at all. "No clamp"
    is the only outcome that cannot itself introduce a new bug.

Scheduled morning time
----------------------
In winter the sun can still be below the night elevation threshold when the
scheduled morning time arrives. From that time until noon the elevation part
of the night trigger (SUN_ELEVATION and BOTH) no longer counts, so the night
ends as scheduled instead of waiting for the sun. This applies only when
morning is enabled with a time part (FIXED_TIME or BOTH). A fixed night time
(or night sun event) still counts, and after noon the elevation part applies
again for the coming evening.

Night carryover after restart
-----------------------------
When HA restarts between midnight and the morning trigger time, the previous
lifecycle state context is lost. get_lifecycle_state() is called with
previous=DAY (the default). For a FIXED_TIME night trigger of, say, 21:00,
the check `now.time() >= 21:00` fails at 00:15 (00:15 < 21:00), so the
engine would incorrectly return DAY instead of NIGHT.

_is_night_carryover() detects this "after midnight, before morning" window
by checking that:
  - we are in the AM period (before noon, ruling out afternoon restarts)
  - the morning trigger has not yet fired, neither by time nor by sun
    elevation (which may be configured below the horizon)
  - for FIXED_TIME triggers: sun elevation is below the horizon (< 0°)
  - for SUN_ELEVATION triggers: elevation is still below the night threshold
  - for BOTH triggers: either elevation condition is met

This is used inside get_lifecycle_state() when previous=DAY to bootstrap
the correct NIGHT state after a restart.

`morning_done` tells the engine that today's morning has already happened. A
morning by sun elevation can precede the fixed morning time; without sun data
the time alone would then read as a carried-over night again.

Night time after midnight
-------------------------
A fixed night time such as 01:00 lies before the morning of the same calendar
day. "The clock is past the night time" then stays true until midnight, so the
time part must end with that morning (_night_time_met()). There is also nothing
to carry over before that time. With weekday/weekend schedules the plan of the
evening before decides (see "Plan of a running night").
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import NamedTuple

from ..models.lifecycle import (
    LifecycleScheduleMode,
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
    SunEvent,
)

# Fallback time used when a morning time is None but the trigger expects one.
_DEFAULT_MORNING_TIME = time(6, 30)

# Sun elevation below which we treat night as carrying over after a restart.
# Using 0° (horizon) rather than the configured threshold: more conservative
# and universal across trigger types.
_CARRYOVER_SUN_ELEVATION_DEG: float = 0.0


def _time_threshold_met(now: datetime, fixed_time: time | None) -> bool:
    """True once the local wall-clock time has reached `fixed_time`.
    `fixed_time` unset (None) -> never met, never raises."""
    if fixed_time is None:
        return False
    return now.time() >= fixed_time


def _scheduled_morning_time_reached(
    now: datetime, config: NightDayLifecycleConfig, profile: _ScheduleProfile
) -> bool:
    """True from today's scheduled morning time until noon.

    Only a morning trigger with a time part (FIXED_TIME or BOTH) has a
    scheduled time. profile.morning_fixed_time is already the resolved value
    (weekday/weekend, sun event, clamp). See "Scheduled morning time" in the
    module docstring.
    """
    return (
        config.morning_enabled
        and config.morning_trigger in (MorningTrigger.FIXED_TIME, MorningTrigger.BOTH)
        and now.time() < time(12, 0)
        and _time_threshold_met(now, profile.morning_fixed_time)
    )


def _night_starts_after_midnight(
    config: NightDayLifecycleConfig, profile: _ScheduleProfile
) -> bool:
    """True when the fixed night time lies before noon and before the morning of that day.

    An evening night time keeps its precedence over any morning time. Sun events are
    left out: a passed event resolves to 00:00, which says nothing about the time of
    day it happened.
    """
    if (
        profile.night_fixed_time is None
        or profile.night_fixed_time >= time(12, 0)
        or config.night_sun_event is not None
    ):
        return False
    if (
        config.morning_enabled
        and config.morning_trigger in (MorningTrigger.FIXED_TIME, MorningTrigger.BOTH)
        and config.morning_sun_event is None
        and profile.morning_fixed_time is not None
    ):
        return profile.night_fixed_time < profile.morning_fixed_time
    return True


class SunEventTimes(NamedTuple):
    """HA's sun.sun `next_*` attributes, already converted to local time by
    the coordinator (this module stays HA-independent — see module
    docstring). Any field may be None (sun.sun unavailable, or the specific
    attribute missing) — resolution then fails safe (see
    _resolve_sun_event_time)."""

    next_sunrise: datetime | None = None
    next_sunset: datetime | None = None
    next_dawn: datetime | None = None
    next_dusk: datetime | None = None
    # sun.sun `rising`: False from solar noon to solar midnight, None = unknown.
    rising: bool | None = None


def _resolve_sun_event_time(now: datetime, next_event_local: datetime | None) -> time | None:
    """Resolve a HA sun.sun `next_*` attribute to today's local trigger time.

    See "Sun events" in the module docstring for the full reasoning. None
    passes through unresolved (fail-safe — the trigger never fires from
    absent data).
    """
    if next_event_local is None:
        return None
    if next_event_local.date() != now.date():
        return time.min  # already happened earlier today -> met for the rest of the day
    return next_event_local.time()


def _morning_event_missing(
    now: datetime, event: SunEvent, sun_event_times: SunEventTimes | None
) -> bool:
    """True when today has no sunrise or dawn (white nights, midnight sun, polar night).

    sun.sun reports the next occurrence only. One after tomorrow means that today has
    none. One tomorrow normally means that today's has passed; that cannot be so long
    before the same time of day, or while the sun still sinks towards solar midnight.
    """
    if sun_event_times is None or event not in (SunEvent.SUNRISE, SunEvent.DAWN):
        return False
    upcoming = (
        sun_event_times.next_sunrise if event is SunEvent.SUNRISE else sun_event_times.next_dawn
    )
    if upcoming is None or upcoming.date() <= now.date():
        return False
    if upcoming.date() > (now + timedelta(days=1)).date():
        return True
    # The time of the event shifts by less than an hour from one day to the next.
    return now < upcoming - timedelta(days=1, hours=1) or (
        sun_event_times.rising is False and now.time() < time(6, 0)
    )


def _resolve_configured_sun_event_time(
    now: datetime,
    event: SunEvent | None,
    sun_event_times: SunEventTimes | None,
) -> time | None:
    """Resolve whichever SunEvent night_sun_event/morning_sun_event is set
    to. `event` is None whenever no override is configured — the caller
    (_active_profile) only invokes this when config.night_sun_event /
    morning_sun_event is not None, but the None-safety here is kept
    explicit rather than relying on that caller discipline."""
    if event is None or sun_event_times is None:
        return None
    next_event_local = {
        SunEvent.SUNRISE: sun_event_times.next_sunrise,
        SunEvent.SUNSET: sun_event_times.next_sunset,
        SunEvent.DAWN: sun_event_times.next_dawn,
        SunEvent.DUSK: sun_event_times.next_dusk,
    }[event]
    return _resolve_sun_event_time(now, next_event_local)


def clamp_time(resolved_time: time | None, not_before: time | None, not_after: time | None) -> time | None:
    """Clamp an already-resolved trigger time into an optional [not_before,
    not_after] window. See "Schedule clamp" in the module docstring for the
    full semantics and the not_before > not_after fail-safe rationale."""
    if resolved_time is None:
        return None
    if not_before is not None and not_after is not None and not_before > not_after:
        return resolved_time
    if not_before is not None and resolved_time < not_before:
        resolved_time = not_before
    if not_after is not None and resolved_time > not_after:
        resolved_time = not_after
    return resolved_time


class _ScheduleProfile(NamedTuple):
    """Active fixed-time and position values for the current cycle."""

    night_fixed_time: time | None
    night_position: int
    morning_fixed_time: time | None
    morning_position: int
    # Decided on the schedule of the day the night time comes from.
    night_after_midnight: bool = False


class ScheduleDiagnostics(NamedTuple):
    """Diagnostics-only view of which schedule source and month-gate applied
    this cycle (B3-010 Diagnostics-Nachweis). Never used for control —
    _active_profile()/get_lifecycle_state() already derive the same facts
    internally; this exposes them read-only for decision-trace/export."""

    source: str  # "same_every_day" | "weekday" | "weekend"
    month_active: bool


def _is_weekend(now: datetime) -> bool:
    """Return True for Saturday (5) and Sunday (6) in local time."""
    return now.weekday() >= 5


def _is_month_active(now: datetime, config: NightDayLifecycleConfig) -> bool:
    """True when the schedule is active in `now`'s calendar month.

    config.active_months is None -> unrestricted, always True (default,
    matches pre-v1.2.0-beta.1 behavior for every existing config).
    """
    if config.active_months is None:
        return True
    return now.month in config.active_months


def _last_night_day(now: datetime, config: NightDayLifecycleConfig) -> datetime:
    """The day whose plan applies to the night that ends on `now`'s calendar day.

    That is the day before. Only a night that starts by a fixed time after midnight,
    on both days, belongs to the day it starts on.
    """
    yesterday = now - timedelta(days=1)
    if (
        config.night_trigger is NightTrigger.FIXED_TIME
        and _day_profile(now, config).night_after_midnight
        and _day_profile(yesterday, config).night_after_midnight
    ):
        return now
    return yesterday


def _night_plan_day(now: datetime, config: NightDayLifecycleConfig) -> datetime:
    """The day whose plan applies to a night at `now`: the last night's until noon,
    or until a scheduled morning time after noon. See "Plan of a running night"."""
    morning_time = _day_profile(now, config).morning_fixed_time
    morning_ahead = (
        config.morning_enabled
        and config.morning_trigger in (MorningTrigger.FIXED_TIME, MorningTrigger.BOTH)
        and morning_time is not None
        and now.time() < morning_time
    )
    return _last_night_day(now, config) if now.time() < time(12, 0) or morning_ahead else now


def _active_profile(
    now: datetime,
    config: NightDayLifecycleConfig,
    sun_event_times: SunEventTimes | None = None,
) -> _ScheduleProfile:
    """Return the night/morning times and positions active for this cycle: the morning
    of today, the night of the evening it started on (see "Plan of a running night")."""
    today = _day_profile(now, config, sun_event_times)
    plan_day = _night_plan_day(now, config)
    if plan_day == now:
        return today
    evening = _day_profile(plan_day, config, sun_event_times, now=now)
    return today._replace(
        night_fixed_time=evening.night_fixed_time,
        night_position=evening.night_position,
        night_after_midnight=evening.night_after_midnight,
    )


def _day_profile(
    day: datetime,
    config: NightDayLifecycleConfig,
    sun_event_times: SunEventTimes | None = None,
    *,
    now: datetime | None = None,
) -> _ScheduleProfile:
    """Return the schedule of `day`; sun events are resolved relative to `now`.

    SAME_EVERY_DAY: use the shared fields every day.
    WEEKDAY_WEEKEND: select weekday or weekend fields based on local day of week.

    The fixed_time fields for weekday/weekend fall back to the shared
    night_fixed_time / morning_fixed_time when not explicitly set (None).
    This ensures a sensible default for zones upgraded from SAME_EVERY_DAY
    without explicitly configuring both weekday and weekend values.

    night_sun_event / morning_sun_event (v1.2.0-beta.1), when set, override
    night_fixed_time / morning_fixed_time with the resolved event time as a
    final step below, regardless of which branch selected the profile —
    sun events are shared across weekday/weekend, not part of the
    weekday/weekend split itself.
    """
    now = day if now is None else now
    if config.schedule_mode is LifecycleScheduleMode.WEEKDAY_WEEKEND and _is_weekend(day):
        profile = _ScheduleProfile(
            night_fixed_time=(
                config.weekend_night_fixed_time
                if config.weekend_night_fixed_time is not None
                else config.night_fixed_time
            ),
            night_position=config.weekend_night_position,
            morning_fixed_time=(
                config.weekend_morning_fixed_time
                if config.weekend_morning_fixed_time is not None
                else config.morning_fixed_time
            ),
            morning_position=config.weekend_morning_position,
        )
    elif config.schedule_mode is LifecycleScheduleMode.WEEKDAY_WEEKEND:
        # Weekday profile
        profile = _ScheduleProfile(
            night_fixed_time=(
                config.weekday_night_fixed_time
                if config.weekday_night_fixed_time is not None
                else config.night_fixed_time
            ),
            night_position=config.weekday_night_position,
            morning_fixed_time=(
                config.weekday_morning_fixed_time
                if config.weekday_morning_fixed_time is not None
                else config.morning_fixed_time
            ),
            morning_position=config.weekday_morning_position,
        )
    else:
        # SAME_EVERY_DAY
        profile = _ScheduleProfile(
            night_fixed_time=config.night_fixed_time,
            night_position=config.night_position,
            morning_fixed_time=config.morning_fixed_time,
            morning_position=config.morning_position,
        )

    if config.night_sun_event is not None:
        profile = profile._replace(
            night_fixed_time=_resolve_configured_sun_event_time(
                now, config.night_sun_event, sun_event_times
            )
        )
    if config.morning_sun_event is not None and _morning_event_missing(
        now, config.morning_sun_event, sun_event_times
    ):
        # See "Sun events": the latest time, otherwise the configured morning time.
        profile = profile._replace(
            morning_fixed_time=(
                config.morning_not_after or profile.morning_fixed_time or _DEFAULT_MORNING_TIME
            )
        )
    elif config.morning_sun_event is not None:
        profile = profile._replace(
            morning_fixed_time=_resolve_configured_sun_event_time(
                now, config.morning_sun_event, sun_event_times
            )
        )

    # Schedule clamp (v1.2.0-beta.1, T3): applied last, on the fully resolved
    # time regardless of whether it came from a fixed_time or a sun_event
    # override above. See "Schedule clamp" in the module docstring.
    profile = profile._replace(
        night_fixed_time=clamp_time(
            profile.night_fixed_time, config.night_not_before, config.night_not_after
        ),
        morning_fixed_time=clamp_time(
            profile.morning_fixed_time, config.morning_not_before, config.morning_not_after
        ),
    )
    return profile._replace(night_after_midnight=_night_starts_after_midnight(config, profile))


# Just above the elevation sun.sun reports at the event (-0.37 and -6.0 degrees, lower
# for a site above sea level): below it the event has passed.
_SUN_NIGHT_EVENT_ELEVATION_DEG = {SunEvent.SUNSET: -0.3, SunEvent.DUSK: -5.95}


def _sun_night_start(
    now: datetime,
    sun_elevation_deg: float | None,
    config: NightDayLifecycleConfig,
    sun_event_times: SunEventTimes | None,
) -> datetime | None:
    """When the night of the current evening starts by sunset or dusk.

    An evening runs from noon to noon, so an event after midnight still belongs to
    it. sun.sun reports the next occurrence only. One beyond this evening means that
    this evening's has passed, or that there is none (midnight sun, white nights, or
    a sun that did not rise); the sun elevation tells the two apart. Without an
    event the evening has no start of its own, only a configured latest time.
    None without sun data.
    """
    if sun_event_times is None:
        return None
    event = config.night_sun_event
    upcoming = (
        sun_event_times.next_sunset if event is SunEvent.SUNSET else sun_event_times.next_dusk
    )
    if upcoming is None:
        return None
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    if now < noon:
        noon -= timedelta(days=1)
    next_noon = noon + timedelta(days=1)
    midnight = next_noon.replace(hour=0)

    if upcoming < next_noon:
        start = upcoming
    elif (
        sun_elevation_deg is None
        or sun_elevation_deg < _SUN_NIGHT_EVENT_ELEVATION_DEG[event]
        # Twilight before sunrise: this evening's dusk is over, unless the sun still sinks
        # or the next evening has no dusk either.
        or (
            now >= midnight
            and sun_elevation_deg < 0.0
            and sun_event_times.rising is not False
            and upcoming < next_noon + timedelta(days=1)
        )
    ):
        start = min(upcoming - timedelta(days=1), now)
    else:
        start = next_noon

    earliest, latest = config.night_not_before, config.night_not_after
    if earliest is not None and latest is not None and earliest > latest:
        return start  # invalid window: no clamp, as in clamp_time()

    def in_this_evening(limit: time) -> datetime:
        return (noon if limit >= time(12, 0) else midnight).replace(
            hour=limit.hour, minute=limit.minute, second=limit.second)

    # An earliest time after midnight does not hold back an event before midnight.
    if earliest is not None and (earliest >= time(12, 0) or start >= midnight):
        start = max(start, in_this_evening(earliest))
    if latest is not None:
        start = min(start, in_this_evening(latest))
    return start


def _morning_elevation_met(
    now: datetime,
    sun_elevation_deg: float | None,
    config: NightDayLifecycleConfig,
    sun_event_times: SunEventTimes | None,
) -> bool:
    """True when the sun has reached the morning elevation.

    With a threshold below the horizon the sun can still be above it after
    midnight while it is setting (solar midnight is later, up to two hours with
    daylight saving time). That is the evening before, not the morning.
    """
    if sun_elevation_deg is None or sun_elevation_deg < config.morning_sun_elevation_deg:
        return False
    still_setting = sun_event_times is not None and sun_event_times.rising is False
    return not (still_setting and sun_elevation_deg < 0.0 and now.time() < time(12, 0))


def _night_time_met(
    now: datetime,
    sun_elevation_deg: float | None,
    config: NightDayLifecycleConfig,
    profile: _ScheduleProfile,
    sun_event_times: SunEventTimes | None,
    morning_done: bool,
) -> bool:
    """True while the fixed night time holds the night.

    An evening night time holds until midnight (the carryover takes over then). One
    after midnight holds until the morning of the same day; without a morning until
    sunrise, like the carryover. See "Night time after midnight" in the module
    docstring.
    """
    if config.night_sun_event in _SUN_NIGHT_EVENT_ELEVATION_DEG:
        start = _sun_night_start(now, sun_elevation_deg, config, sun_event_times)
        if start is None or now < start:
            return False
        if now.time() >= time(12, 0):
            return True
        if start.date() != now.date():
            return False  # the carryover's case
    else:
        if not _time_threshold_met(now, profile.night_fixed_time):
            return False
        if not profile.night_after_midnight:
            return True
    if morning_done:
        return False
    if not config.morning_enabled or config.morning_trigger is MorningTrigger.DISABLED:
        return now.time() < time(12, 0) and (
            sun_elevation_deg is None or sun_elevation_deg < _CARRYOVER_SUN_ELEVATION_DEG)
    if config.morning_trigger is MorningTrigger.SUN_ELEVATION and now.time() >= time(12, 0):
        return False  # the evening sun is no sign that the morning is still to come
    return not LifecycleEngine._check_morning_trigger(
        now, sun_elevation_deg, config, profile, sun_event_times)


def _is_night_carryover(
    now: datetime,
    sun_elevation_deg: float | None,
    config: NightDayLifecycleConfig,
    profile: _ScheduleProfile,
    sun_event_times: SunEventTimes | None = None,
    morning_done: bool = False,
) -> bool:
    """True when we appear to be in the continuation of a night that started on the previous day.

    This addresses the HA-restart bootstrap problem: when the coordinator
    starts fresh (previous_lifecycle_state=DAY) after midnight but before
    the morning trigger time, the standard FIXED_TIME check `now.time() >=
    night_fixed_time` fails (e.g. 00:15 < 21:00) and night is never detected.

    Conditions for a carryover:
    - We are in the AM period (before 12:00 noon) — rules out afternoon/evening.
    - The morning trigger has not yet fired.
    - Night is configured (trigger not DISABLED).
    - For SUN_ELEVATION trigger: elevation is still at or below the night threshold.
      None elevation → cannot confirm → returns False (preserve existing state).
    - For FIXED_TIME trigger: evaluated on time alone; no elevation needed when
      None. When elevation is available it is used as a cross-check (< 0°).
    - For BOTH: elevation condition requires data; FIXED_TIME part still valid.
    """
    if now.time() >= time(12, 0):
        return False  # PM — definitely not a carryover from last night

    if morning_done:
        return False

    if _time_threshold_met(now, profile.morning_fixed_time):
        return False  # Morning has already fired this day

    if (
        config.morning_enabled
        and config.morning_trigger in (MorningTrigger.SUN_ELEVATION, MorningTrigger.BOTH)
        and _morning_elevation_met(now, sun_elevation_deg, config, sun_event_times)
    ):
        return False  # Morning has already fired by elevation, possibly below the horizon

    if config.night_trigger is NightTrigger.DISABLED:
        return False

    if config.night_trigger is NightTrigger.SUN_ELEVATION:
        # Cannot confirm SUN_ELEVATION carryover without elevation data.
        if sun_elevation_deg is None:
            return False
        return sun_elevation_deg <= config.night_sun_elevation_deg

    if config.night_trigger is NightTrigger.BOTH:
        # Elevation part requires data; FIXED_TIME part is handled below.
        if sun_elevation_deg is not None and sun_elevation_deg <= config.night_sun_elevation_deg:
            return True

    # FIXED_TIME (or BOTH without elevation match): FIXED_TIME is evaluated on
    # time alone — no elevation cross-check is required when data is absent.
    # When elevation is available, require sun below the horizon (< 0°) as a
    # cross-check to prevent false positives in unusual config combinations.
    if config.night_sun_event in _SUN_NIGHT_EVENT_ELEVATION_DEG:
        start = _sun_night_start(now, sun_elevation_deg, config, sun_event_times)
        if start is None or now < start or start.date() == now.date():
            return False
    elif profile.night_fixed_time is None or profile.night_after_midnight:
        return False  # a night time after midnight begins at its own time
    if sun_elevation_deg is None:
        return True  # FIXED_TIME: before noon, morning not fired → carryover confirmed
    return sun_elevation_deg < _CARRYOVER_SUN_ELEVATION_DEG


def check_night_interval_active(
    now: datetime,
    sun_elevation_deg: float | None,
    config: NightDayLifecycleConfig,
    sun_event_times: SunEventTimes | None = None,
    morning_done: bool = False,
) -> bool:
    """Return True when the configured night interval is currently active.

    Computed independently of any cached lifecycle_state so it cannot be
    defeated by stale post-restart state or window-behavior-mode overrides
    (e.g. ABSENCE_ONLY forces lifecycle_state=DAY in the evaluator WDI).

    Uses the same trigger and carryover logic as LifecycleEngine without
    relying on a cached previous state: previous=DAY triggers the carryover
    path for the after-midnight, before-morning window.

    When sun_elevation_deg is None, absent-evidence semantics apply:
    - FIXED_TIME triggers evaluate on time alone (no elevation needed).
    - SUN_ELEVATION-only triggers return False — no new elevation-based state
      is created from absent data.
    - BOTH triggers use only the FIXED_TIME part when elevation is absent.
    None is passed through; the trigger functions handle it per type.

    sun_event_times (v1.2.0-beta.1) is only consulted when
    config.night_sun_event is set; omitting it (default None) preserves
    prior behavior for every config without a sun-event override.
    """
    if not config.night_enabled or not _is_month_active(_night_plan_day(now, config), config):
        return False
    profile = _active_profile(now, config, sun_event_times)
    if LifecycleEngine._check_night_trigger(
        now, sun_elevation_deg, config, profile, sun_event_times, morning_done
    ):
        return True
    return _is_night_carryover(
        now, sun_elevation_deg, config, profile, sun_event_times, morning_done)


class LifecycleEngine:
    """ARCHITECTURE.md §5.6. Pure, single-call evaluation - no internal
    clock, no background timers. The caller (Coordinator) is responsible
    for passing the previous LifecycleState so MORNING can be reported as
    the one-cycle transition event it is documented to be (ARCHITECTURE.md
    §4.1: "kein echter Zustand, aber Tracking"), rather than a state with
    duration.

    The engine exposes active_profile() so the coordinator can read the
    current night_position / morning_position without re-deriving the schedule.
    """

    def get_lifecycle_state(
        self,
        now: datetime,
        sun_elevation_deg: float | None,
        config: NightDayLifecycleConfig,
        previous_lifecycle_state: LifecycleState = LifecycleState.DAY,
        sun_event_times: SunEventTimes | None = None,
        morning_done: bool = False,
    ) -> LifecycleState:
        profile = _active_profile(now, config, sun_event_times)
        month_active = _is_month_active(_night_plan_day(now, config), config)
        is_night = (
            config.night_enabled
            and month_active
            and self._check_night_trigger(
                now, sun_elevation_deg, config, profile, sun_event_times, morning_done)
        )
        if is_night:
            return LifecycleState.NIGHT

        # Bootstrap carryover: when starting fresh (previous=DAY) after a restart
        # during the night continuation period (after midnight, before morning),
        # the FIXED_TIME trigger doesn't re-fire (00:15 < 21:00). Detect the
        # carryover so night is correctly maintained after a restart. Without a
        # morning it also holds a running night, which would otherwise end at
        # midnight and be bootstrapped again one cycle later, over and over.
        no_morning = (
            not config.morning_enabled or config.morning_trigger is MorningTrigger.DISABLED
        )
        if (
            config.night_enabled
            and month_active
            and (previous_lifecycle_state is LifecycleState.DAY or no_morning)
            and _is_night_carryover(
                now, sun_elevation_deg, config, profile, sun_event_times, morning_done)
        ):
            return LifecycleState.NIGHT

        if previous_lifecycle_state is LifecycleState.NIGHT:
            # When morning trigger is disabled, skip the MORNING transition event
            # and go directly to DAY so we don't get stuck in NIGHT indefinitely.
            if no_morning:
                return LifecycleState.DAY
            if self.is_morning_trigger_due(now, sun_elevation_deg, config, sun_event_times):
                return LifecycleState.MORNING
            # Out of the active months the night does not wait for a later morning.
            return LifecycleState.NIGHT if month_active else LifecycleState.DAY

        return LifecycleState.DAY

    def active_profile(
        self,
        now: datetime,
        config: NightDayLifecycleConfig,
        sun_event_times: SunEventTimes | None = None,
    ) -> _ScheduleProfile:
        """Return the schedule profile active for the current local datetime."""
        return _active_profile(now, config, sun_event_times)

    def sun_event_boundaries(
        self,
        now: datetime,
        sun_elevation_deg: float | None,
        config: NightDayLifecycleConfig,
        sun_event_times: SunEventTimes,
    ) -> list[tuple[datetime, str]]:
        """Upcoming (time, reason) of a night or morning that starts by a sun event.

        Only what is known at `now`: sun.sun reports the next occurrence, so the one
        after that shows up once this one has passed. Earliest and latest times are
        applied exactly as in the evaluation. Empty without sun data.
        """
        profile = _active_profile(now, config, sun_event_times)

        def today_at(at: time | None) -> datetime | None:
            return None if at is None else now.replace(
                hour=at.hour, minute=at.minute, second=at.second, microsecond=at.microsecond)

        candidates: list[tuple[datetime | None, str]] = []
        if config.night_enabled and config.night_sun_event is not None and (
            config.night_trigger in (NightTrigger.FIXED_TIME, NightTrigger.BOTH)
        ):
            candidates.append((
                _sun_night_start(now, sun_elevation_deg, config, sun_event_times)
                if config.night_sun_event in _SUN_NIGHT_EVENT_ELEVATION_DEG
                else today_at(profile.night_fixed_time), "night_start"))
        if config.morning_enabled and config.morning_sun_event is not None and (
            config.morning_trigger in (MorningTrigger.FIXED_TIME, MorningTrigger.BOTH)
        ):
            candidates.append((today_at(profile.morning_fixed_time), "morning_release"))
        return [(when, reason) for when, reason in candidates if when is not None and when > now]

    def is_morning_trigger_due(
        self,
        now: datetime,
        sun_elevation_deg: float | None,
        config: NightDayLifecycleConfig,
        sun_event_times: SunEventTimes | None = None,
    ) -> bool:
        """B3-010 R12: True when today's configured morning trigger has
        already fired as of `now`, using the EXACT SAME trigger semantics
        get_lifecycle_state() itself uses for the real NIGHT->MORNING
        transition -- Fixed Time, Sun Elevation, BOTH (existing OR
        semantics), a configured sun-event override, and the resolved
        Weekday/Weekend/same-every-day profile (all handled identically by
        _active_profile()/_check_morning_trigger(), reused here verbatim,
        never re-implemented).

        This is deliberately NOT the same question get_lifecycle_state()
        answers (that also depends on previous_lifecycle_state, to report
        MORNING only as the one-cycle transition event) -- this method
        answers the narrower, stateless question "is today's trigger due
        RIGHT NOW", which is exactly what a missed-event check needs: it
        must never fire before the real trigger would have, regardless of
        what state the coordinator happened to start in.

        False when the month of the night that this morning ends is not
        active or morning is disabled/DISABLED-triggered -- deferring to
        _check_morning_trigger()'s own DISABLED handling and the month gate,
        so there is exactly ONE place (this module) that knows when Morning
        is due.
        """
        if not config.morning_enabled or not _is_month_active(_last_night_day(now, config), config):
            return False
        profile = _active_profile(now, config, sun_event_times)
        return self._check_morning_trigger(
            now, sun_elevation_deg, config, profile, sun_event_times)

    def schedule_diagnostics(
        self, now: datetime, config: NightDayLifecycleConfig,
        lifecycle_state: LifecycleState = LifecycleState.DAY,
    ) -> ScheduleDiagnostics:
        """Return which schedule source (same_every_day/weekday/weekend) and
        month-gate applied for `now` — read-only, mirrors the exact selection
        _active_profile() already makes internally (B3-010 Diagnostics-Nachweis).
        A night reports the plan it started with, a morning the month of its night."""
        night = lifecycle_state is LifecycleState.NIGHT
        morning = lifecycle_state is LifecycleState.MORNING
        plan_day = _night_plan_day(now, config) if night else now
        month_day = _last_night_day(now, config) if morning else plan_day
        source = (
            ("weekend" if _is_weekend(plan_day) else "weekday")
            if config.schedule_mode is LifecycleScheduleMode.WEEKDAY_WEEKEND
            else "same_every_day"
        )
        return ScheduleDiagnostics(
            source=source, month_active=_is_month_active(month_day, config))

    @staticmethod
    def _check_night_trigger(
        now: datetime,
        sun_elevation_deg: float | None,
        config: NightDayLifecycleConfig,
        profile: _ScheduleProfile,
        sun_event_times: SunEventTimes | None = None,
        morning_done: bool = False,
    ) -> bool:
        elevation_met = (
            False if sun_elevation_deg is None
            else sun_elevation_deg <= config.night_sun_elevation_deg
        )
        # A due scheduled morning time ends the elevation-based night. The
        # fixed night time part is deliberately left untouched.
        if elevation_met and _scheduled_morning_time_reached(now, config, profile):
            elevation_met = False
        time_met = _night_time_met(
            now, sun_elevation_deg, config, profile, sun_event_times, morning_done)
        return _evaluate_trigger(config.night_trigger, elevation_met, time_met)

    @staticmethod
    def _check_morning_trigger(
        now: datetime,
        sun_elevation_deg: float | None,
        config: NightDayLifecycleConfig,
        profile: _ScheduleProfile,
        sun_event_times: SunEventTimes | None = None,
    ) -> bool:
        elevation_met = _morning_elevation_met(
            now, sun_elevation_deg, config, sun_event_times)
        time_met = _time_threshold_met(now, profile.morning_fixed_time)
        return _evaluate_trigger(config.morning_trigger, elevation_met, time_met)


def _evaluate_trigger(trigger: NightTrigger | MorningTrigger, elevation_met: bool, time_met: bool) -> bool:
    """ARCHITECTURE.md §5.6 trigger semantics:
    DISABLED -> never fires, SUN_ELEVATION -> elevation only,
    FIXED_TIME -> time only, BOTH -> either condition (OR).

    Unchanged since before v1.2.0-beta.1 — a configured sun-event override
    (night_sun_event/morning_sun_event) is resolved into `time_met` upstream
    by _active_profile() before this function ever runs, so FIXED_TIME and
    BOTH transparently pick up a resolved sun event the exact same way they
    already pick up a resolved fixed time. No branch here needs to know
    whether time_met came from a fixed_time or a sun event."""
    if trigger is NightTrigger.DISABLED or trigger is MorningTrigger.DISABLED:
        return False
    if trigger is NightTrigger.SUN_ELEVATION or trigger is MorningTrigger.SUN_ELEVATION:
        return elevation_met
    if trigger is NightTrigger.FIXED_TIME or trigger is MorningTrigger.FIXED_TIME:
        return time_met
    return elevation_met or time_met  # BOTH


class PresenceDebouncer:
    """Aufgabe 3: pure absence-delay logic. The Coordinator reads raw
    presence from `person.*` entities (Home-Assistant-dependent, lives in
    coordinator.py) and feeds the resulting boolean in here each cycle -
    this class itself never touches Home Assistant.

    One instance per integration (presence is house-wide in this version,
    not per-window) - holds the single timestamp needed to debounce
    `absence_delay_min`.
    """

    def __init__(self) -> None:
        self._absent_since: datetime | None = None

    @property
    def absent_since(self) -> datetime | None:
        """When the current absence started to count (``None`` while present).

        Read-only: the coordinator derives the activation deadline from it
        (``absent_since + absence_delay_min``) instead of keeping a second copy."""
        return self._absent_since

    def resume_absence(self, now: datetime, absence_delay_min: int) -> None:
        """Continue an absence that was already active before this debouncer
        existed (Home Assistant restart / integration reload).

        The debouncer is runtime-only, so after a restart it would start the
        activation delay again although the household never came back.  The
        caller - which knows from the persisted window states that absence
        protection was in force - backdates the start by one full delay, so the
        absence counts as active from the very next ``is_absence_active()``.
        An absence the debouncer is already tracking is left untouched.
        """
        if self._absent_since is None:
            self._absent_since = now - timedelta(minutes=absence_delay_min)

    def is_absence_active(self, present: bool, now: datetime, absence_delay_min: int) -> bool:
        if present:
            self._absent_since = None
            return False
        if self._absent_since is None:
            self._absent_since = now
        elapsed_min = (now - self._absent_since).total_seconds() / 60.0
        return elapsed_min >= absence_delay_min
