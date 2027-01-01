"""A scheduled morning opening happens at its configured time.

Two situations delayed it: a winter morning on which the sun is still below the
night elevation threshold at the scheduled time, and a presence state that
cannot be determined.  Real config entries and coordinators, the real presence
listener and the real shared dispatch; simulated covers and virtual time (see
conftest.py).  Eight zones with sixteen covers unless a test needs fewer.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, time as dt_time, timedelta, timezone

import astral.sun
import pytest
from freezegun import freeze_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_next, get_astral_observer
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartshading.config_entry_data import SmartShadingConfigEntryData, to_storage_dict
from custom_components.smartshading.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_ZONE
from custom_components.smartshading.coordinator import SmartShadingCoordinator
from custom_components.smartshading.engines.learning_persistence import (
    LEARNING_STORAGE_KEY,
    LEARNING_STORE_VERSION,
)
from custom_components.smartshading.evaluators.tier_orchestrator import TierOrchestrator
from custom_components.smartshading.models.comfort import ComfortConfig
from custom_components.smartshading.models.cover_group import CoverGroup, CoverHardwareType
from custom_components.smartshading.models.lifecycle import (
    LifecycleScheduleMode,
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
    SunEvent,
)
from custom_components.smartshading.models.manual_override import OverrideReleaseStrategy
from custom_components.smartshading.models.override_policy import OverridePolicyConfig
from custom_components.smartshading.models.window import WindowBehaviorMode, WindowConfig
from custom_components.smartshading.models.zone import ZoneConfig
from custom_components.smartshading.models.zone_execution_config import ZoneExecutionConfig

P1, P2 = "person.one", "person.two"
WIND = "sensor.test_wind"
CONTACT = "binary_sensor.test_contact"
ABSENCE_POSITION = 30
DELAY_MIN = 15
MONDAY = datetime(2026, 11, 30, tzinfo=timezone.utc)
FRIDAY = datetime(2026, 12, 4, tzinfo=timezone.utc)


def _at(hour: int, minute: int = 0, second: int = 0, *, day: datetime = MONDAY, add: int = 1) -> datetime:
    """``add`` days after ``day``: by default the morning following the first evening."""
    return day.replace(hour=hour, minute=minute, second=second) + timedelta(days=add)


def _lifecycle(**overrides) -> NightDayLifecycleConfig:
    values = {
        "id": "default",
        "schedule_mode": LifecycleScheduleMode.WEEKDAY_WEEKEND,
        "night_enabled": True,
        "night_trigger": NightTrigger.BOTH,
        "night_sun_elevation_deg": -12.0,
        "night_fixed_time": dt_time(22, 0),
        "weekday_night_fixed_time": dt_time(22, 0),
        "weekend_night_fixed_time": dt_time(22, 0),
        "morning_enabled": True,
        "morning_trigger": MorningTrigger.FIXED_TIME,
        "morning_fixed_time": dt_time(6, 35),
        "weekday_morning_fixed_time": dt_time(6, 35),
        "weekend_morning_fixed_time": dt_time(8, 0),
    }
    values.update(overrides)
    return NightDayLifecycleConfig(**values)


def _zones(count: int = 8) -> dict[str, list[str]]:
    return {f"z{i}": [f"cover.z{i}a", f"cover.z{i}b"] for i in range(1, count + 1)}


class MorningMixin:
    """Mixed into the shared ZoneHarness (see the ``morning`` fixture)."""

    def __init__(self, hass, monkeypatch, frozen) -> None:
        super().__init__(hass, monkeypatch, frozen)
        self.layout: dict[str, list[str]] = {}
        self.lifecycle = _lifecycle()
        self.delay_min = DELAY_MIN
        self.override_policy: OverridePolicyConfig | None = None
        self.data_extra: dict[str, dict] = {}
        self.window_extra: dict[str, dict] = {}
        self.hardware: dict[str, CoverHardwareType] = {}
        self.winners: list[tuple[str, str]] = []

    async def add_zone(self, entry_id, windows, shade, rain=None, learning=False):
        zone = ZoneConfig(
            id=entry_id, name=entry_id, absence_position=ABSENCE_POSITION,
            execution=ZoneExecutionConfig(learning_enabled=False, active_control_enabled=True))
        wins, groups = [], []
        for window_id, covers in windows.items():
            wins.append(WindowConfig(
                # West window: the simulated sun never enters its solar sector.
                id=window_id, name=window_id, zone_id=entry_id, azimuth=270.0, floor_level=0,
                cover_group_id=f"cg_{window_id}", **self.window_extra.get(window_id, {})))
            groups.append(CoverGroup(
                id=f"cg_{window_id}", window_id=window_id, cover_ids=list(covers),
                hardware_type=self.hardware.get(entry_id, CoverHardwareType.GENERIC)))
        extra = dict(self.data_extra.get(entry_id, {}))
        if self.override_policy is not None:
            extra["override_policy"] = self.override_policy
        data = SmartShadingConfigEntryData(
            name=entry_id, use_home_location=False, zones=[zone], windows=wins, cover_groups=groups,
            lifecycle_config=self.lifecycle, presence_entity_ids=[P1, P2],
            absence_delay_min=self.delay_min,
            comfort_config=ComfortConfig(heat_protection_enabled=False, glare_protection_enabled=False,
                                         solar_gain_enabled=False),
            **extra)
        entry = MockConfigEntry(
            domain=DOMAIN, data={**to_storage_dict(data), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE},
            entry_id=entry_id)
        entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(entry.entry_id)
        await self.hass.async_block_till_done()
        self.entries[entry_id] = entry
        return entry

    # -- inputs -----------------------------------------------------------------
    def sun(self, elevation: float) -> None:
        self.hass.states.async_set(
            "sun.sun", "above_horizon" if elevation > 0 else "below_horizon",
            {"azimuth": 100.0, "elevation": elevation,
             "next_rising": "2026-12-09T07:00:00+00:00", "next_setting": "2026-12-09T16:00:00+00:00"})

    def persons(self, one: str, two: str) -> None:
        self.hass.states.async_set(P1, one)
        self.hass.states.async_set(P2, two)

    async def idle(self) -> None:
        """Finish whatever a listener started."""
        await self.settle()
        await self.drive()
        await self.settle()

    def move_to(self, when: datetime) -> None:
        self.clock.t += max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        self.frozen.move_to(when)
        self.sim.tick()

    # -- evaluation -------------------------------------------------------------
    def _stop_boundary_timers(self) -> None:
        for entry_id in self.entries:
            self.coord(entry_id).async_teardown_lifecycle_boundary_timer()

    async def cycle(self, when: datetime, elevation: float) -> list[tuple[str, int]]:
        """One evaluation of every zone at ``when``; returns the commands it caused."""
        mark = len(self.clock.calls())
        self.move_to(when)
        self.sun(elevation)
        await self.idle()
        self._stop_boundary_timers()
        await self.drive(self.refresh())
        await self.idle()
        self.finish_travel()
        return self.commands(mark)

    def move_by_hand(self, cover: str, position: int) -> None:
        self.sim.motion.pop(cover, None)
        self.sim.pos[cover] = position
        self.sim.publish(cover)

    def finish_travel(self) -> None:
        """Let every commanded cover arrive."""
        self.clock.t += 60.0
        self.sim.tick()

    def commands(self, mark: int = 0) -> list[tuple[str, int]]:
        return [(cover, target) for _, cover, target in self.clock.calls()[mark:]]

    async def restart(self) -> None:
        for entry_id in tuple(self.entries):
            task = asyncio.ensure_future(
                self.hass.config_entries.async_reload(self.entries[entry_id].entry_id))
            await self.drive([task])
            assert task.result()
        await self.idle()
        self._stop_boundary_timers()

    # -- observation ------------------------------------------------------------
    def covers(self) -> list[str]:
        return [c for covers in self.layout.values() for c in covers]

    def lifecycle_states(self) -> set[LifecycleState]:
        return {self.coord(i)._lifecycle_state for i in self.entries}

    def winners_since(self, mark: int) -> set[str]:
        return {decided_by for _, decided_by in self.winners[mark:]}


def _once_each(commands, covers, target) -> None:
    assert Counter(commands) == Counter((c, target) for c in covers), commands


@pytest.fixture
async def morning(hass, monkeypatch, zone_harness_class):
    with freeze_time(MONDAY.replace(hour=12), real_asyncio=True) as frozen:
        harness_class = type("MorningHarness", (MorningMixin, zone_harness_class), {})
        harness = harness_class(hass, monkeypatch, frozen)
        real_evaluate = TierOrchestrator.evaluate_window

        def recording(self, wdi):
            decision = real_evaluate(self, wdi)
            harness.winners.append((wdi.window_config.id, decision.decided_by))
            return decision

        monkeypatch.setattr(TierOrchestrator, "evaluate_window", recording)
        try:
            yield harness
        finally:
            await harness.cleanup()


async def _boot(h: MorningMixin, *, zones: int = 8, day: datetime = MONDAY) -> MorningMixin:
    """Daytime start with everybody home and every cover open: nothing to do."""
    h.layout = _zones(zones)
    h.persons("home", "home")
    h.frozen.move_to(day.replace(hour=12))
    specs = [(entry_id, {f"{entry_id}_{c[-1]}": [c] for c in covers}, 50, None)
             for entry_id, covers in h.layout.items()]
    await h.drive([asyncio.ensure_future(h.boot(specs))])
    assert await h.cycle(day.replace(hour=12, minute=1), 15.0) == []
    return h


async def _into_the_night(h: MorningMixin, *, day: datetime = MONDAY) -> None:
    commands = await h.cycle(day.replace(hour=22, minute=5), -45.0)
    _once_each(commands, h.covers(), 0)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}


# ---------------------------------------------------------------------------
# A. the scheduled time ends the elevation-based night
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("night_trigger", [NightTrigger.BOTH, NightTrigger.SUN_ELEVATION])
async def test_winter_morning_opens_sixteen_covers_once_at_the_scheduled_time(morning, night_trigger):
    morning.lifecycle = _lifecycle(night_trigger=night_trigger)
    h = await _boot(morning)
    assert len(h.covers()) == 16
    await _into_the_night(h)

    assert await h.cycle(_at(0, 30), -55.0) == []
    assert await h.cycle(_at(6, 34, 59), -13.3) == []
    assert h.lifecycle_states() == {LifecycleState.NIGHT}

    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert h.lifecycle_states() == {LifecycleState.MORNING}
    assert set(h.sim.pos.values()) == {100}

    for when, elevation in ((_at(6, 36), -13.2), (_at(6, 45), -12.1), (_at(6, 49, 25), -11.5),
                            (_at(7, 30), -4.0), (_at(11, 59), 14.0)):
        assert await h.cycle(when, elevation) == [], when
        assert h.lifecycle_states() == {LifecycleState.DAY}


async def test_the_evening_night_starts_again_on_the_same_day(morning):
    h = await _boot(morning, zones=2)
    await _into_the_night(h)
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await h.cycle(_at(12, 30), 14.0) == []
    _once_each(await h.cycle(_at(17, 49), -12.2), h.covers(), 0)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}


async def test_weekend_uses_the_weekend_time(morning):
    h = await _boot(morning, zones=2, day=FRIDAY)
    await _into_the_night(h, day=FRIDAY)
    for when in (_at(6, 35, day=FRIDAY), _at(7, 59, 59, day=FRIDAY)):
        assert await h.cycle(when, -13.0) == [], when
        assert h.lifecycle_states() == {LifecycleState.NIGHT}
    _once_each(await h.cycle(_at(8, 0, day=FRIDAY), -13.0), h.covers(), 100)


async def test_fixed_time_night_still_lasts_until_the_morning_time(morning):
    morning.lifecycle = _lifecycle(night_trigger=NightTrigger.FIXED_TIME)
    h = await _boot(morning, zones=2)
    await _into_the_night(h)
    assert await h.cycle(_at(6, 34, 59), 3.0) == []
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    _once_each(await h.cycle(_at(6, 35), 3.0), h.covers(), 100)


@pytest.mark.parametrize("overrides", [
    {"morning_enabled": False},
    {"morning_trigger": MorningTrigger.SUN_ELEVATION},
], ids=["morning_disabled", "elevation_only_morning"])
async def test_without_a_scheduled_time_the_elevation_night_holds(morning, overrides):
    morning.lifecycle = _lifecycle(**overrides)
    h = await _boot(morning, zones=2)
    await _into_the_night(h)
    for when in (_at(6, 35), _at(6, 40)):
        assert await h.cycle(when, -12.9) == [], when
        assert h.lifecycle_states() == {LifecycleState.NIGHT}


async def test_a_fixed_night_time_that_is_itself_due_keeps_the_night(morning):
    """Unchanged precedence: only the elevation part of the night is ended.  A night
    time that does not lie before the morning time is due from then until midnight."""
    morning.lifecycle = _lifecycle(weekday_night_fixed_time=dt_time(6, 35))
    h = await _boot(morning, zones=2)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    await h.cycle(_at(5, 0), -20.0)
    mark = len(h.clock.calls())
    for when in (_at(6, 35), _at(6, 40)):
        await h.cycle(when, -13.0)
        assert h.lifecycle_states() == {LifecycleState.NIGHT}
    assert 100 not in {t for _, t in h.commands(mark)}
    assert {h.sim.pos[c] for c in h.covers()} == {0}


async def test_a_fixed_night_time_before_the_morning_time_ends_with_that_morning(morning):
    morning.lifecycle = _lifecycle(weekday_night_fixed_time=dt_time(1, 0))
    h = await _boot(morning, zones=2)
    await h.cycle(_at(5, 0), -20.0)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    mark = len(h.clock.calls())
    await h.cycle(_at(6, 35), -13.0)
    assert {t for _, t in h.commands(mark)} == {100}
    for when in (_at(6, 40), _at(14, 0)):
        await h.cycle(when, -13.0 if when.hour == 6 else 10.0)
        assert h.lifecycle_states() == {LifecycleState.DAY}


async def test_inactive_month_has_neither_night_nor_morning(morning):
    morning.lifecycle = _lifecycle(active_months=[1])
    h = await _boot(morning, zones=2)
    for when, elevation in ((_at(22, 5, add=0), -45.0), (_at(6, 35), -13.3), (_at(6, 40), -12.9)):
        assert await h.cycle(when, elevation) == []
        assert h.lifecycle_states() == {LifecycleState.DAY}
    assert "MorningEvaluator" not in h.winners_since(0)
    assert "NightEvaluator" not in h.winners_since(0)


# ---------------------------------------------------------------------------
# Restart around the scheduled time
# ---------------------------------------------------------------------------

async def test_restart_one_minute_before_the_scheduled_time(morning):
    h = await _boot(morning)
    await _into_the_night(h)
    h.move_to(_at(6, 34))
    h.sun(-13.4)
    await h.restart()
    assert await h.cycle(_at(6, 34, 30), -13.35) == []
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await h.cycle(_at(6, 45), -12.1) == []


async def test_restart_after_a_missed_scheduled_time(morning):
    h = await _boot(morning)
    await _into_the_night(h)
    h.move_to(_at(6, 40))
    h.sun(-12.9)
    mark = len(h.clock.calls())
    await h.restart()
    commands = h.commands(mark) + await h.cycle(_at(6, 40, 30), -12.85)
    _once_each(commands, h.covers(), 100)
    for when, elevation in ((_at(6, 45), -12.1), (_at(6, 55), -10.8)):
        assert await h.cycle(when, elevation) == []


# ---------------------------------------------------------------------------
# B. presence: uncertain, confirmed away, confirmed home
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("one,two", [
    ("home", "home"),
    ("home", "unavailable"),
    ("unknown", "unavailable"),
    ("unknown", "unknown"),
    ("unavailable", "unavailable"),
    ("not_home", "unknown"),   # nobody confirmed home, absence delay still running
], ids=["home", "one_home", "unknown_unavailable", "unknown", "unavailable", "away_unknown_in_delay"])
async def test_presence_not_confirmed_away_does_not_delay_the_opening(morning, one, two):
    h = await _boot(morning)
    await _into_the_night(h)
    h.move_to(_at(6, 30))
    h.sun(-13.8)
    h.persons(one, two)
    await h.idle()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await h.cycle(_at(6, 36), -13.2) == []


async def test_confirmed_absence_still_wins_over_the_morning(morning):
    h = await _boot(morning)
    h.persons("not_home", "not_home")
    await h.idle()
    # Away since the evening: the activation delay is long over by the morning.
    mark = len(h.clock.calls())
    await h.cycle(_at(22, 5, add=0), -45.0)
    await h.cycle(_at(22, 30, add=0), -48.0)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    assert {t for _, t in h.commands(mark)} <= {0, ABSENCE_POSITION}

    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), ABSENCE_POSITION)
    for when in (_at(6, 45), _at(7, 30)):
        assert await h.cycle(when, -10.0) == [], when
    assert 100 not in {t for _, t in h.commands(mark)}


async def test_a_tracker_that_is_down_all_night_does_not_make_an_absence(morning):
    """One person away, the other one unknown for longer than the delay: not confirmed away."""
    h = await _boot(morning)
    h.persons("not_home", "unknown")
    await h.idle()
    await h.cycle(_at(22, 5, add=0), -45.0)
    await h.cycle(_at(22, 30, add=0), -48.0)
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await h.cycle(_at(7, 30), -10.0) == []


async def test_presence_recovery_after_the_opening_causes_no_further_commands(morning):
    h = await _boot(morning)
    await _into_the_night(h)
    h.persons("unknown", "unavailable")
    await h.idle()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    mark = len(h.clock.calls())
    for minute, states in ((38, ("home", "unavailable")), (41, ("unknown", "unknown")),
                           (44, ("home", "home"))):
        h.move_to(_at(6, minute))
        h.persons(*states)
        await h.idle()
        assert await h.cycle(_at(6, minute, 30), -12.0) == []
    assert h.commands(mark) == []


async def test_absence_confirmed_after_the_opening_applies_once_after_its_delay(morning):
    h = await _boot(morning)
    await _into_the_night(h)
    h.persons("unknown", "unavailable")
    await h.idle()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    mark = len(h.clock.calls())
    h.move_to(_at(6, 40))
    h.persons("not_home", "not_home")
    await h.idle()
    # Home Assistant evaluates the second person's change up to 10 s later (debounced).
    assert await h.cycle(_at(6, 40, 15), -12.5) == []
    assert await h.cycle(_at(6, 54), -11.0) == []
    assert h.commands(mark) == [], "the activation delay is respected"
    _once_each(await h.cycle(_at(6, 56), -10.5), h.covers(), ABSENCE_POSITION)
    assert await h.cycle(_at(7, 5), -8.0) == []


@pytest.mark.parametrize("states", [("home", "home"), ("unavailable", "unknown")],
                         ids=["arrives_home", "tracker_flap"])
async def test_presence_change_while_the_sixteen_covers_are_opening(morning, states):
    h = await _boot(morning)
    await _into_the_night(h)
    h.persons("unknown", "unavailable")
    await h.idle()
    mark = len(h.clock.calls())
    h.move_to(_at(6, 35))
    h.sun(-13.3)
    h._stop_boundary_timers()
    tasks = h.refresh()
    await h.drive(tasks, until=lambda: len(h.clock.calls()) >= mark + 3)
    assert len(h.clock.calls()) < mark + 16, "the change has to hit a running batch"
    h.persons(*states)
    await h.settle()
    await h.drive(tasks)
    await h.idle()
    for second in (20, 40):
        await h.cycle(_at(6, 36, second), -13.1)
    _once_each(h.commands(mark), h.covers(), 100)


@pytest.mark.parametrize("returns_home", [True, False], ids=["home_again", "still_away"])
async def test_absence_confirmed_before_a_restart_still_protects(morning, returns_home):
    """Away in the afternoon, restart with trackers that never come back: the
    morning stays held until a definitive reading arrives."""
    h = await _boot(morning)
    h.move_to(_at(15, 0, add=0))
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(15, 1, add=0), 4.0)
    await h.cycle(_at(15, 20, add=0), 4.0)
    assert {h.sim.pos[c] for c in h.covers()} == {ABSENCE_POSITION}

    h.persons("unavailable", "unavailable")
    await h.idle()
    await h.restart()
    await h.cycle(_at(22, 5, add=0), -45.0)
    assert {h.sim.pos[c] for c in h.covers()} == {0}

    mark, winners = len(h.clock.calls()), len(h.winners)
    for when in (_at(6, 35), _at(6, 40)):
        assert await h.cycle(when, -13.0) == [], when
    assert "PresenceUncertain:hold" in h.winners_since(winners)

    h.move_to(_at(6, 50))
    h.sun(-11.0)
    h.persons("home", "home") if returns_home else h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(6, 51), -10.9)
    await h.cycle(_at(6, 55), -10.5)
    _once_each(h.commands(mark), h.covers(), 100 if returns_home else ABSENCE_POSITION)


@pytest.mark.parametrize("states,expected", [
    (("unknown", "unavailable"), []),
    (("home", "home"), None),
], ids=["uncertain_holds", "home_control"])
async def test_uncertain_presence_still_holds_the_daytime_fallback(morning, states, expected):
    h = await _boot(morning, zones=2)
    h.persons(*states)
    await h.idle()
    for entry_id in tuple(h.entries):
        assert await h.hass.config_entries.async_unload(entry_id)
    for cover in h.covers():
        h.move_by_hand(cover, 40)
    mark, winners = len(h.clock.calls()), len(h.winners)
    for entry_id in tuple(h.entries):
        assert await h.hass.config_entries.async_setup(entry_id)
    await h.idle()
    for minute in (10, 20, 30, 40):
        await h.cycle(MONDAY.replace(hour=13, minute=minute), 12.0)
    if expected is None:
        _once_each(h.commands(mark), h.covers(), 100)
    else:
        assert h.commands(mark) == expected
        assert {h.sim.pos[c] for c in h.covers()} == {40}
        assert h.winners_since(winners) == {"PresenceUncertain:hold"}


# ---------------------------------------------------------------------------
# Safety, contacts and Manual Override keep priority
# ---------------------------------------------------------------------------

async def test_storm_at_the_scheduled_time_beats_the_morning(morning):
    morning.hardware = {"z1": CoverHardwareType.AWNING}
    morning.data_extra = {"z1": {"wind_speed_sensor_id": WIND}}
    morning.hass.states.async_set(WIND, "3", {"unit_of_measurement": "m/s"})
    h = await _boot(morning, zones=2)
    await _into_the_night(h)
    h.persons("unknown", "unavailable")
    h.move_to(_at(6, 30))
    h.hass.states.async_set(WIND, "25", {"unit_of_measurement": "m/s"})
    await h.idle()
    mark = len(h.winners)
    commands = await h.cycle(_at(6, 35), -13.3)
    commands += await h.cycle(_at(6, 40), -12.9)
    _once_each([c for c in commands if c[0] in h.layout["z2"]], h.layout["z2"], 100)
    assert {t for c, t in commands if c in h.layout["z1"]} <= {0}
    assert {d for w, d in h.winners[mark:] if w.startswith("z1_")} == {"StormEvaluator"}


async def test_manual_override_beats_the_morning(morning):
    morning.override_policy = OverridePolicyConfig(
        release_strategy=OverrideReleaseStrategy.DURATION, duration_min=720, night_duration_min=720)
    h = await _boot(morning, zones=2)
    await _into_the_night(h)
    await h.pass_time(300)
    h.move_by_hand("cover.z1a", 40)
    await h.idle()
    await h.cycle(_at(22, 30, add=0), -48.0)
    assert h.coord("z1")._override_detector.get("z1_a", dt_util.utcnow()) is not None

    commands = await h.cycle(_at(6, 35), -13.3)
    _once_each(commands, [c for c in h.covers() if c != "cover.z1a"], 100)
    assert await h.cycle(_at(6, 45), -12.1) == []
    assert h.sim.pos["cover.z1a"] == 40


async def test_open_contact_blocks_the_night_and_no_late_closing_follows_the_morning(morning):
    """The window stays open all night, so the night never closes this cover.
    Closing the window after the scheduled time must not close the cover now."""
    morning.window_extra = {"z1_a": {"contact_sensor_entity_id": CONTACT,
                                     "night_block_on_window_open": True}}
    morning.hass.states.async_set(CONTACT, "off")
    h = await _boot(morning, zones=1)
    h.hass.states.async_set(CONTACT, "on")
    await h.idle()
    _once_each(await h.cycle(_at(22, 5, add=0), -45.0), ["cover.z1b"], 0)

    _once_each(await h.cycle(_at(6, 35), -13.3), ["cover.z1b"], 100)
    mark = len(h.clock.calls())
    h.move_to(_at(6, 40))
    h.hass.states.async_set(CONTACT, "off")
    await h.idle()
    for when, elevation in ((_at(6, 41), -12.8), (_at(6, 49, 25), -11.5), (_at(7, 0), -9.0)):
        await h.cycle(when, elevation)
    assert h.commands(mark) == []


async def test_contact_closed_before_the_scheduled_time_keeps_the_night_catch_up(morning):
    morning.window_extra = {"z1_a": {"contact_sensor_entity_id": CONTACT,
                                     "night_block_on_window_open": True}}
    morning.hass.states.async_set(CONTACT, "off")
    h = await _boot(morning, zones=1)
    h.hass.states.async_set(CONTACT, "on")
    await h.idle()
    await h.cycle(_at(22, 5, add=0), -45.0)
    mark = len(h.clock.calls())
    h.move_to(_at(6, 0))
    h.sun(-17.0)
    h.hass.states.async_set(CONTACT, "off")
    await h.idle()
    await h.cycle(_at(6, 1), -16.9)
    assert h.commands(mark) == [("cover.z1a", 0)]
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


# ---------------------------------------------------------------------------
# C. a confirmed absence is not undone by trackers that drop out
# ---------------------------------------------------------------------------

async def _confirmed_absence(h: MorningMixin, when: str) -> None:
    """Everybody leaves and the activation delay passes: ``afternoon`` while the windows
    are in the daytime absence state, ``evening`` while they already stand in the night."""
    if when == "afternoon":
        h.move_to(_at(15, 0, add=0))
        h.persons("not_home", "not_home")
        await h.idle()
        await h.cycle(_at(15, 1, add=0), 4.0)
        await h.cycle(_at(15, 20, add=0), 4.0)
        assert {h.sim.pos[c] for c in h.covers()} == {ABSENCE_POSITION}
        await h.cycle(_at(22, 5, add=0), -45.0)
    else:
        await _into_the_night(h)
        h.persons("not_home", "not_home")
        await h.idle()
        await h.cycle(_at(22, 10, add=0), -46.0)
        await h.cycle(_at(22, 40, add=0), -48.0)
    assert h.lifecycle_states() == {LifecycleState.NIGHT}
    assert {h.sim.pos[c] for c in h.covers()} == {0}


@pytest.mark.parametrize("when", ["afternoon", "evening"])
@pytest.mark.parametrize("states", [("unknown", "unavailable"), ("unavailable", "unavailable"),
                                    ("unknown", "unknown")])
async def test_confirmed_absence_then_unknown_does_not_open_in_the_morning(morning, when, states):
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    h.move_to(_at(3, 0))
    h.sun(-60.0)
    h.persons(*states)
    await h.idle()
    mark, winners = len(h.clock.calls()), len(h.winners)
    for at in (_at(6, 34, 59), _at(6, 35), _at(6, 40), _at(7, 30), _at(10, 0)):
        assert await h.cycle(at, -13.0 if at.hour < 7 else 2.0) == [], at
    assert 100 not in {t for _, t in h.commands(mark)}
    assert {h.sim.pos[c] for c in h.covers()} == {0}
    assert "MorningEvaluator" not in h.winners_since(winners)
    assert "PresenceUncertain:hold" in h.winners_since(winners)


async def test_the_window_state_alone_cannot_remember_an_absence_overnight(morning):
    """Why the memory is not read from the per-window state: by the morning the night
    has replaced the absence closure, whether the absence began before or after it."""
    from custom_components.smartshading.state_machine.states import ShadingState

    h = await _boot(morning, zones=2)
    await _confirmed_absence(h, "afternoon")
    states = {s for i in h.entries for s in h.coord(i)._current_states.values()}
    assert states == {ShadingState.NIGHT_CLOSED}


@pytest.mark.parametrize("when", ["afternoon", "evening"])
async def test_confirmed_absence_unknown_then_home_releases_the_hold_once(morning, when):
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    assert await h.cycle(_at(6, 35), -13.0) == []
    mark = len(h.clock.calls())
    h.move_to(_at(6, 50))
    h.sun(-11.0)
    h.persons("home", "unavailable")
    await h.idle()
    await h.cycle(_at(6, 51), -10.9)
    await h.cycle(_at(6, 56), -10.3)
    _once_each(h.commands(mark), h.covers(), 100)
    assert await h.cycle(_at(7, 30), -4.0) == []


@pytest.mark.parametrize("when", ["afternoon", "evening"])
async def test_confirmed_absence_unknown_then_away_again_never_opens(morning, when):
    """The trackers come back reporting the same absence: it simply continues."""
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    assert await h.cycle(_at(6, 35), -13.0) == []
    mark = len(h.clock.calls())
    h.move_to(_at(6, 50))
    h.sun(-11.0)
    h.persons("not_home", "not_home")
    await h.idle()
    for at in (_at(6, 51), _at(6, 56), _at(7, 10), _at(7, 30)):
        await h.cycle(at, -10.0)
    assert 100 not in {t for _, t in h.commands(mark)}
    _once_each(h.commands(mark), h.covers(), ABSENCE_POSITION)


async def test_unknown_without_a_confirmed_absence_still_opens_the_morning(morning):
    """An absence that never completed its activation delay is not a confirmed absence."""
    h = await _boot(morning)
    await _into_the_night(h)
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(22, 10, add=0), -46.0)          # away for five minutes only
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.cycle(_at(22, 30, add=0), -48.0)
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


async def test_a_definitive_home_reading_ends_the_remembered_absence(morning):
    """Back home, away again for a short time, then the trackers drop out: the earlier
    absence is over, so the morning opens."""
    h = await _boot(morning)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(23, 0, add=0))
    h.persons("home", "home")
    await h.idle()
    await h.cycle(_at(23, 5, add=0), -50.0)
    h.persons("unknown", "unavailable")
    await h.idle()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


async def test_remembered_absence_does_not_stop_a_protective_closing(morning):
    """Unknown presence after a confirmed absence holds the opening, never a closing:
    a storm still drives the awning in."""
    morning.hardware = {"z1": CoverHardwareType.AWNING}
    morning.data_extra = {"z1": {"wind_speed_sensor_id": WIND}}
    morning.hass.states.async_set(WIND, "3", {"unit_of_measurement": "m/s"})
    h = await _boot(morning, zones=2)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    h.hass.states.async_set(WIND, "25", {"unit_of_measurement": "m/s"})
    await h.idle()
    mark = len(h.winners)
    await h.cycle(_at(6, 35), -13.3)
    assert {d for w, d in h.winners[mark:] if w.startswith("z1_")} == {"StormEvaluator"}
    assert {d for w, d in h.winners[mark:] if w.startswith("z2_")} == {"PresenceUncertain:hold"}


# ---------------------------------------------------------------------------
# D. a confirmed absence survives a restart (one boolean in the learning snapshot)
# ---------------------------------------------------------------------------

def _learning_store(h: MorningMixin, entry_id: str) -> Store:
    return Store(h.hass, LEARNING_STORE_VERSION, f"{LEARNING_STORAGE_KEY}_{entry_id}")


async def _stored_flags(h: MorningMixin) -> set:
    """The persisted absence flag of every zone (what a crash right now would leave)."""
    return {(await _learning_store(h, e).async_load()).get("absence_resume_pending", "missing")
            for e in h.entries}


async def _take_down(h: MorningMixin) -> None:
    for entry_id in tuple(h.entries):
        assert await h.hass.config_entries.async_unload(entry_id)
    await h.idle()


async def _bring_up(h: MorningMixin) -> None:
    for entry_id in tuple(h.entries):
        assert await h.hass.config_entries.async_setup(entry_id)
    await h.idle()
    h._stop_boundary_timers()


async def _edit_storage(h: MorningMixin, mutate) -> None:
    """Rewrite what the stopped integration left behind, as another version or a damaged file would."""
    for entry_id in tuple(h.entries):
        store = _learning_store(h, entry_id)
        data = await store.async_load()
        mutate(data)
        await store.async_save(data)


async def _into_the_morning_unknown(h: MorningMixin, *, restart_at=None, states=("unknown", "unavailable")):
    """Overnight with trackers that never report: the cycles of the scheduled morning, with
    a restart before them or between them.  Returns (command mark, winner mark)."""
    h.move_to(_at(3, 0))
    h.sun(-60.0)
    h.persons(*states)
    await h.idle()
    marks = (len(h.clock.calls()), len(h.winners))
    restart_time = _at(*restart_at) if restart_at is not None else None
    for at in (_at(6, 34, 59), _at(6, 35), _at(6, 40), _at(7, 30), _at(10, 0)):
        if restart_time is not None and restart_time <= at:
            h.move_to(restart_time)
            await h.restart()
            restart_time = None
        assert await h.cycle(at, -13.0 if at.hour < 7 else 2.0) == [], at
    return marks


@pytest.mark.parametrize("when", ["afternoon", "evening"])
@pytest.mark.parametrize("restart_at", [(3, 0), (6, 20), (6, 40)], ids=["at_3", "before_6_35", "after_6_35"])
@pytest.mark.parametrize("states", [("unknown", "unavailable"), ("unavailable", "unavailable")])
async def test_confirmed_absence_survives_a_restart_in_the_night(morning, when, restart_at, states):
    """The audit's blocker: absence confirmed, the night replaced the window state, Home
    Assistant restarts, the trackers are still unknown at the scheduled morning time."""
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    assert await _stored_flags(h) == {True}, "the confirmed absence is on disk before the restart"
    mark, winners = await _into_the_morning_unknown(h, restart_at=restart_at, states=states)
    assert 100 not in {t for _, t in h.commands(mark)}
    assert h.commands(mark) == []
    assert {h.sim.pos[c] for c in h.covers()} == {0}
    assert "MorningEvaluator" not in h.winners_since(winners)
    assert "PresenceUncertain:hold" in h.winners_since(winners)
    assert all(h.coord(e)._absence_resume_pending for e in h.entries)


@pytest.mark.parametrize("when", ["afternoon", "evening"])
async def test_restart_then_home_releases_the_persisted_absence_once(morning, when):
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    await _into_the_morning_unknown(h, restart_at=(3, 0))
    mark = len(h.clock.calls())
    h.move_to(_at(10, 30))
    h.sun(3.0)
    h.persons("home", "unavailable")
    await h.idle()
    await h.cycle(_at(10, 31), 3.1)
    await h.cycle(_at(10, 40), 3.5)
    _once_each(h.commands(mark), h.covers(), 100)
    assert await h.cycle(_at(11, 30), 6.0) == []
    assert await _stored_flags(h) == {False}, "the release is persisted as well"


@pytest.mark.parametrize("when", ["afternoon", "evening"])
async def test_restart_then_away_again_continues_the_absence(morning, when):
    h = await _boot(morning)
    await _confirmed_absence(h, when)
    await _into_the_morning_unknown(h, restart_at=(3, 0))
    mark = len(h.clock.calls())
    h.move_to(_at(10, 30))
    h.sun(3.0)
    h.persons("not_home", "not_home")
    await h.idle()
    for at in (_at(10, 31), _at(10, 40), _at(11, 30), _at(13, 0)):
        await h.cycle(at, 5.0)
    assert 100 not in {t for _, t in h.commands(mark)}
    _once_each(h.commands(mark), h.covers(), ABSENCE_POSITION)
    assert await _stored_flags(h) == {True}, "the absence is in force again and stays remembered"


@pytest.mark.parametrize("known_all_night", [False, True], ids=["short_absence", "home_all_night"])
async def test_a_restart_without_a_confirmed_absence_does_not_hold_the_morning(morning, known_all_night):
    h = await _boot(morning)
    await _into_the_night(h)
    if not known_all_night:
        h.persons("not_home", "not_home")
        await h.idle()
        await h.cycle(_at(22, 10, add=0), -46.0)             # five minutes: the delay is not over
    h.persons("unknown", "unavailable")
    await h.idle()
    assert await _stored_flags(h) == {False}
    await h.cycle(_at(23, 30, add=0), -50.0)
    await h.restart()
    assert await _stored_flags(h) == {False}
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await h.cycle(_at(6, 45), -12.1) == []


async def test_a_definitive_home_reading_before_the_restart_leaves_nothing_to_remember(morning):
    h = await _boot(morning)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(23, 0, add=0))
    h.persons("home", "home")
    await h.idle()
    await h.cycle(_at(23, 5, add=0), -50.0)
    assert await _stored_flags(h) == {False}
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.restart()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


async def test_the_runtime_path_without_a_restart_is_unchanged(morning):
    """Control: the same evening without a restart holds exactly as before (section C)."""
    h = await _boot(morning)
    await _confirmed_absence(h, "evening")
    mark, winners = await _into_the_morning_unknown(h)
    assert h.commands(mark) == []
    assert "PresenceUncertain:hold" in h.winners_since(winners)


@pytest.mark.parametrize("weekday", ["monday", "friday"])
async def test_the_weekday_and_weekend_morning_times_hold_after_a_restart(morning, weekday):
    """Friday evening -> Saturday morning uses the weekend time (08:00)."""
    day = MONDAY if weekday == "monday" else FRIDAY
    morning_time = (6, 35) if weekday == "monday" else (8, 0)
    h = await _boot(morning, day=day)
    h.move_to(day.replace(hour=15))
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(day.replace(hour=15, minute=1), 4.0)
    await h.cycle(day.replace(hour=15, minute=20), 4.0)
    await h.cycle(day.replace(hour=22, minute=5), -45.0)
    assert {h.sim.pos[c] for c in h.covers()} == {0}
    h.move_to(_at(3, 0, day=day))
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.restart()
    mark = len(h.clock.calls())
    for at in (_at(*morning_time, day=day), _at(morning_time[0] + 1, 0, day=day)):
        assert await h.cycle(at, -13.0) == [], at
    assert h.commands(mark) == [] and {h.sim.pos[c] for c in h.covers()} == {0}
    h.persons("home", "unavailable")
    await h.idle()
    await h.cycle(_at(morning_time[0] + 2, 0, day=day), -10.0)
    await h.cycle(_at(morning_time[0] + 2, 10, day=day), -9.0)
    _once_each(h.commands(mark), h.covers(), 100)


# -- old and damaged payloads, presence switched off or replaced -----------------------

async def _restart_with_storage(h: MorningMixin, mutate) -> None:
    await _take_down(h)
    await _edit_storage(h, mutate)
    await _bring_up(h)


async def test_a_payload_without_the_field_restores_without_a_hold(morning):
    """Written by a version that did not know the field: nothing is remembered, nothing breaks."""
    h = await _boot(morning)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    await _restart_with_storage(h, lambda data: data.pop("absence_resume_pending"))
    assert not any(h.coord(e)._absence_resume_pending for e in h.entries)
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


@pytest.mark.parametrize("damaged", ["true", "false", 1, 0, "", None, [], [True], {"a": True}],
                         ids=["str_true", "str_false", "int_1", "int_0", "empty_str", "null",
                              "list", "list_true", "dict"])
async def test_a_damaged_field_does_not_crash_and_is_not_read_as_no_absence(morning, damaged, caplog):
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    with caplog.at_level("WARNING"):
        await _restart_with_storage(h, lambda data: data.__setitem__("absence_resume_pending", damaged))
    assert any("absence_resume_pending" in r.getMessage() for r in caplog.records)
    assert all(h.coord(e)._absence_resume_pending for e in h.entries)
    for at in (_at(6, 35), _at(7, 30)):
        assert await h.cycle(at, -13.0 if at.hour < 7 else 2.0) == []
    assert {h.sim.pos[c] for c in h.covers()} == {0}
    mark = len(h.clock.calls())
    h.persons("home", "home")
    await h.idle()
    await h.cycle(_at(8, 0), 4.0)
    await h.cycle(_at(8, 10), 4.5)
    _once_each(h.commands(mark), h.covers(), 100)
    assert await _stored_flags(h) == {False}, "a definitive reading repairs the damaged value"


async def test_a_stored_false_is_not_turned_into_a_hold(morning):
    """The value is read, not assumed: a stored False restores as no pending absence."""
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    await _restart_with_storage(h, lambda data: data.__setitem__("absence_resume_pending", False))
    assert not any(h.coord(e)._absence_resume_pending for e in h.entries)
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)


async def test_presence_switched_off_is_not_blocked_by_a_stale_flag(morning):
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    assert await _stored_flags(h) == {True}
    await _take_down(h)
    for entry_id, entry in h.entries.items():
        h.hass.config_entries.async_update_entry(entry, data={**entry.data, "presence_entity_ids": []})
    await _bring_up(h)
    assert not any(h.coord(e)._absence_resume_pending for e in h.entries)
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    _once_each(await h.cycle(_at(6, 35), -13.3), h.covers(), 100)
    assert await _stored_flags(h) == {False}


async def test_presence_trackers_replaced_are_settled_by_a_definitive_reading_of_the_new_ones(morning):
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    await _take_down(h)
    for entry_id, entry in h.entries.items():
        h.hass.config_entries.async_update_entry(
            entry, data={**entry.data, "presence_entity_ids": ["person.three", "person.four"]})
    h.hass.states.async_set("person.three", "unknown")
    h.hass.states.async_set("person.four", "unavailable")
    await _bring_up(h)
    mark = len(h.clock.calls())
    for at in (_at(6, 35), _at(7, 30)):
        assert await h.cycle(at, -13.0 if at.hour < 7 else 2.0) == []
    h.hass.states.async_set("person.three", "home")
    await h.idle()
    await h.cycle(_at(8, 0), 4.0)
    await h.cycle(_at(8, 10), 4.5)
    _once_each(h.commands(mark), h.covers(), 100)


# -- safety and manual override stay in charge after a restart ---------------------------

async def test_storm_still_drives_the_awning_in_after_a_restart_with_a_persisted_absence(morning):
    morning.hardware = {"z1": CoverHardwareType.AWNING}
    morning.data_extra = {"z1": {"wind_speed_sensor_id": WIND}}
    morning.hass.states.async_set(WIND, "3", {"unit_of_measurement": "m/s"})
    h = await _boot(morning, zones=2)
    await _confirmed_absence(h, "evening")
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    commands_before = len(h.clock.calls())
    await h.restart()
    h.hass.states.async_set(WIND, "25", {"unit_of_measurement": "m/s"})
    await h.idle()
    mark = len(h.winners)
    await h.cycle(_at(6, 35), -13.3)
    assert {d for w, d in h.winners[mark:] if w.startswith("z1_")} == {"StormEvaluator"}
    assert {d for w, d in h.winners[mark:] if w.startswith("z2_")} == {"PresenceUncertain:hold"}
    assert 100 not in {t for _, t in h.commands(commands_before)}


async def test_manual_override_is_kept_when_the_persisted_absence_ends(morning):
    morning.override_policy = OverridePolicyConfig(
        release_strategy=OverrideReleaseStrategy.DURATION, duration_min=900, night_duration_min=900)
    h = await _boot(morning, zones=2)
    await _confirmed_absence(h, "evening")
    await h.pass_time(300)
    h.move_by_hand("cover.z1a", 40)
    await h.idle()
    await h.cycle(_at(22, 50, add=0), -48.0)
    assert h.coord("z1")._override_detector.get("z1_a", dt_util.utcnow()) is not None
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.restart()
    mark = len(h.clock.calls())
    assert await h.cycle(_at(6, 35), -13.3) == []
    h.persons("home", "home")
    await h.idle()
    await h.cycle(_at(6, 50), -11.0)
    await h.cycle(_at(6, 58), -10.0)
    _once_each(h.commands(mark), [c for c in h.covers() if c != "cover.z1a"], 100)
    assert h.sim.pos["cover.z1a"] == 40


# -- the flag really reaches the disk, and when ----------------------------------------------

async def test_the_flag_is_on_disk_when_the_arming_cycle_ends(morning):
    """No waiting for a periodic save or for a shutdown: a crash right after the cycle that
    confirmed the absence still leaves the flag on disk."""
    h = await _boot(morning, zones=3)
    assert await _stored_flags(h) == {False}
    h.move_to(_at(15, 0, add=0))
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(15, 1, add=0), 4.0)
    assert await _stored_flags(h) == {False}, "the activation delay is still running"
    await h.cycle(_at(15, 20, add=0), 4.0)
    assert await _stored_flags(h) == {True}


async def test_unreadable_trackers_neither_change_nor_rewrite_the_flag(morning, monkeypatch):
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    saves = []
    real = SmartShadingCoordinator._request_important_save
    monkeypatch.setattr(SmartShadingCoordinator, "_request_important_save",
                        lambda self: (saves.append(1), real(self))[1])
    h.persons("unknown", "unavailable")
    await h.idle()
    saves.clear()
    for at in (_at(23, 30, add=0), _at(3, 0), _at(6, 35), _at(7, 30)):
        await h.cycle(at, -13.0 if at.hour < 7 else 2.0)
    assert saves == [], "no change of the flag, no extra save request"
    assert await _stored_flags(h) == {True}


async def test_home_clears_the_stored_flag_in_its_own_cycle(morning):
    h = await _boot(morning, zones=3)
    await _confirmed_absence(h, "evening")
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.cycle(_at(23, 30, add=0), -50.0)
    assert await _stored_flags(h) == {True}
    h.persons("home", "home")
    await h.idle()
    await h.cycle(_at(23, 40, add=0), -50.0)
    assert await _stored_flags(h) == {False}


def _failing_learning_saves(monkeypatch) -> dict:
    """Learning-store writes raise while ``state['on']`` is set; everything else is untouched."""
    state = {"on": False, "attempts": 0}
    real = Store.async_save

    async def flaky(self, data, *args, **kwargs):
        if state["on"] and str(self.key).startswith(LEARNING_STORAGE_KEY):
            state["attempts"] += 1
            raise OSError("disk full")
        return await real(self, data, *args, **kwargs)

    monkeypatch.setattr(Store, "async_save", flaky)
    return state


async def test_a_failed_write_of_the_flag_is_retried(morning, monkeypatch):
    h = await _boot(morning, zones=3)
    failing = _failing_learning_saves(monkeypatch)
    h.move_to(_at(15, 0, add=0))
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(15, 1, add=0), 4.0)
    failing["on"] = True
    await h.cycle(_at(15, 20, add=0), 4.0)
    assert failing["attempts"] >= 1
    failing["on"] = False
    assert await _stored_flags(h) == {False}, "the write failed: the disk still has the old value"
    assert all(h.coord(e)._learning_dirty for e in h.entries), "and the coordinator knows it is unsaved"
    await h.cycle(_at(15, 25, add=0), 4.0)
    assert await _stored_flags(h) == {True}, "the next opportunity writes it"


async def test_a_crash_right_after_the_arming_cycle_keeps_the_flag(morning, monkeypatch):
    """The stop flush cannot write (disk gone): what the arming cycle saved is what restores."""
    h = await _boot(morning)
    await _confirmed_absence(h, "evening")
    failing = _failing_learning_saves(monkeypatch)
    h.move_to(_at(3, 0))
    h.persons("unknown", "unavailable")
    await h.idle()
    failing["on"] = True
    await h.restart()
    failing["on"] = False
    assert all(h.coord(e)._absence_resume_pending for e in h.entries)
    assert await h.cycle(_at(6, 35), -13.3) == []


async def test_a_write_still_pending_at_shutdown_is_flushed_and_restored(morning, monkeypatch):
    """The flag changed while the disk refused writes; the unload flush writes it."""
    h = await _boot(morning, zones=3)
    failing = _failing_learning_saves(monkeypatch)
    h.move_to(_at(15, 0, add=0))
    h.persons("not_home", "not_home")
    await h.idle()
    await h.cycle(_at(15, 1, add=0), 4.0)
    failing["on"] = True
    await h.cycle(_at(15, 20, add=0), 4.0)
    failing["on"] = False
    assert await _stored_flags(h) == {False}
    h.persons("unknown", "unavailable")
    await h.idle()
    await h.restart()
    assert all(h.coord(e)._absence_resume_pending for e in h.entries)
    assert await _stored_flags(h) == {True}


# ---------------------------------------------------------------------------
# H. the night and the calendar date
# ---------------------------------------------------------------------------

def _real_sun(h: MorningMixin):
    """Publish sun.sun with Home Assistant's own astronomy for its configured place."""
    def publish(_elevation: float) -> None:
        now = dt_util.utcnow()
        observer = get_astral_observer(h.hass)

        def elevation(when: datetime) -> float:
            return round(astral.sun.elevation(observer, when), 2)

        h.hass.states.async_set("sun.sun", "above_horizon", {
            "azimuth": 100.0, "elevation": elevation(now),
            "rising": elevation(now + timedelta(minutes=5)) > elevation(now),
            **{f"next_{name}": get_astral_event_next(h.hass, event, now).isoformat()
               for name, event in (("rising", "sunrise"), ("setting", "sunset"),
                                   ("dawn", "dawn"), ("dusk", "dusk"))}})
    return publish


def _in_reykjavik(h: MorningMixin) -> None:
    h.hass.config.latitude, h.hass.config.longitude, h.hass.config.elevation = 64.15, -21.94, 0
    h.sun, add_zone = _real_sun(h), h.add_zone

    async def add_zone_with_real_sun(*args, **kwargs):
        h.sun(0.0)                                         # before the first evaluation
        return await add_zone(*args, **kwargs)

    h.add_zone = add_zone_with_real_sun


async def _follow(h: MorningMixin, start: datetime, days: int) -> list[tuple[str, int]]:
    """A cycle every 30 minutes; returns (time, target) of the commands of the first cover."""
    moves = []
    for step in range(days * 48):
        when = start + timedelta(minutes=30 * step)
        for cover, target in await h.cycle(when, 0.0):
            if cover == h.covers()[0]:
                moves.append((f"{when:%d %H:%M}", target))
    return moves


@pytest.mark.parametrize("event, day, expected", [
    # Reykjavik: the sun sets after midnight around the solstice ...
    (SunEvent.SUNSET, datetime(2027, 6, 21, tzinfo=timezone.utc),
     [("22 00:30", 0), ("22 07:00", 100), ("23 00:30", 0), ("23 07:00", 100)]),
    # ... and there is no dusk for weeks.
    (SunEvent.DUSK, datetime(2027, 6, 21, tzinfo=timezone.utc), []),
], ids=["sunset_after_midnight", "no_dusk"])
async def test_a_night_by_sun_event_in_the_far_north_ends_every_morning(morning, event, day, expected):
    h = morning
    _in_reykjavik(h)
    h.lifecycle = _lifecycle(
        schedule_mode=LifecycleScheduleMode.SAME_EVERY_DAY, night_trigger=NightTrigger.FIXED_TIME,
        night_sun_event=event, morning_fixed_time=dt_time(7, 0))
    await _boot(h, zones=1, day=day)
    assert await _follow(h, day.replace(hour=12, minute=30), 2) == expected


async def test_the_last_night_of_the_active_months_does_not_open_at_midnight(morning):
    morning.lifecycle = _lifecycle(active_months=[11])
    h = await _boot(morning, zones=2)                      # Monday, 30 November
    await _into_the_night(h)
    for when in (_at(0, 0), _at(0, 5), _at(6, 34)):
        assert await h.cycle(when, -20.0) == [], when
        assert h.lifecycle_states() == {LifecycleState.NIGHT}
    _once_each(await h.cycle(_at(6, 35), -13.0), h.covers(), 100)
    assert await h.cycle(_at(22, 5), -45.0) == []          # December has no night
    assert h.lifecycle_states() == {LifecycleState.DAY}


async def test_the_first_active_month_does_not_close_at_midnight(morning):
    morning.lifecycle = _lifecycle(active_months=[12])
    h = await _boot(morning, zones=2)
    for when in (MONDAY.replace(hour=22, minute=5), _at(0, 0), _at(3, 0), _at(6, 35)):
        assert await h.cycle(when, -20.0) == [], when
    await _into_the_night(h, day=MONDAY + timedelta(days=1))


async def test_the_weekend_night_position_does_not_apply_at_midnight(morning):
    morning.lifecycle = _lifecycle(weekday_night_position=0, weekend_night_position=30)
    h = await _boot(morning, zones=2, day=FRIDAY)
    await _into_the_night(h, day=FRIDAY)
    for when in (_at(0, 0, day=FRIDAY), _at(7, 59, day=FRIDAY)):
        assert await h.cycle(when, -20.0) == [], when
    _once_each(await h.cycle(_at(8, 0, day=FRIDAY), 5.0), h.covers(), 100)
    assert {t for _, t in await h.cycle(_at(22, 5, day=FRIDAY), -45.0)} == {30}


@pytest.mark.parametrize("latest, expected", [(None, "06:30"), (dt_time(8, 0), "08:00")])
async def test_a_morning_by_dawn_does_not_come_at_midnight_without_a_dawn(morning, latest, expected):
    h = morning
    _in_reykjavik(h)
    h.lifecycle = _lifecycle(
        schedule_mode=LifecycleScheduleMode.SAME_EVERY_DAY, night_trigger=NightTrigger.FIXED_TIME,
        morning_sun_event=SunEvent.DAWN, morning_fixed_time=dt_time(6, 30), morning_not_after=latest)
    day = datetime(2027, 6, 21, tzinfo=timezone.utc)
    await _boot(h, zones=1, day=day)
    assert await _follow(h, day.replace(hour=12, minute=30), 1) == [
        ("21 22:00", 0), (f"22 {expected}", 100)]


@pytest.mark.parametrize("no_morning", [
    {"morning_enabled": False}, {"morning_trigger": MorningTrigger.DISABLED}],
    ids=["morning_off", "trigger_disabled"])
async def test_a_night_without_a_morning_keeps_a_manual_override(morning, no_morning):
    """The change back to day at midnight ended it, and the cover left its position."""
    morning.lifecycle = _lifecycle(night_trigger=NightTrigger.FIXED_TIME, **no_morning)
    morning.override_policy = OverridePolicyConfig(
        release_strategy=OverrideReleaseStrategy.LIFECYCLE, duration_min=720, night_duration_min=720)
    h = await _boot(morning, zones=1)
    await _into_the_night(h)
    await h.pass_time(300)
    h.move_by_hand("cover.z1a", 40)
    await h.idle()
    await h.cycle(_at(22, 30, add=0), -48.0)
    detector = h.coord("z1")._override_detector
    assert detector.get("z1_a", dt_util.utcnow()) is not None
    seen = []
    for minute in range(0, 60, 5):
        commands = await h.cycle(_at(0, minute), -50.0)
        seen.append((minute, commands, detector.get("z1_a", dt_util.utcnow()) is not None,
                     h.lifecycle_states() == {LifecycleState.NIGHT}))
    assert seen == [(minute, [], True, True) for minute in range(0, 60, 5)]


# ---------------------------------------------------------------------------
# A window that is switched to another behavior mode during the night
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode, expected", [
    (WindowBehaviorMode.ABSENCE_ONLY, []),
    (WindowBehaviorMode.ABSENCE_AND_SCHEDULE, [("cover.z1a", 100), ("cover.z1b", 100)]),
])
async def test_only_a_mode_with_a_schedule_is_released_in_the_morning(morning, mode, expected):
    """The night position is almost open: the position recovery, which opens a cover that is
    clearly closed in both modes, stays out of it."""
    morning.lifecycle = _lifecycle(
        night_position=85, weekday_night_position=85, weekend_night_position=85)
    h = await _boot(morning, zones=1)
    _once_each(await h.cycle(_at(22, 5, add=0), -45.0), h.covers(), 85)
    windows = h.coord("z1").windows
    for window_id, window in list(windows.items()):
        windows[window_id] = replace(window, behavior_mode=mode)

    assert await h.cycle(_at(3, 0), -60.0) == []
    sent = []
    for at in (_at(6, 35), _at(6, 40), _at(7, 30), _at(10, 0)):
        sent += await h.cycle(at, -13.0 if at.hour < 7 else 2.0)
    assert sorted(sent) == expected


# ---------------------------------------------------------------------------
# A cover without a position command in the window
# ---------------------------------------------------------------------------

async def test_a_cover_without_a_position_command_does_not_repeat_the_morning(morning):
    h = morning
    h.layout = {"z1": ["cover.z1a", "cover.z1b"]}
    h.persons("home", "home")
    h.frozen.move_to(MONDAY.replace(hour=12))
    await h.drive([asyncio.ensure_future(h.boot([("z1", {"w": h.layout["z1"]}, 50, None)]))])
    h.sim.covers.remove("cover.z1b")
    h.hass.states.async_set("cover.z1b", "open", {"supported_features": 11})
    assert await h.cycle(MONDAY.replace(hour=12, minute=1), 15.0) == []
    assert await h.cycle(MONDAY.replace(hour=22, minute=5), -45.0) == [("cover.z1a", 0)]
    assert await h.cycle(_at(6, 35), -13.3) == [("cover.z1a", 100)]
    h.move_by_hand("cover.z1a", 40)
    for minute in (36, 40, 50):
        assert await h.cycle(_at(6, minute), -11.0) == [], "the morning is over"
