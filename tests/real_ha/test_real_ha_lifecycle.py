"""Entry lifecycle in real Home Assistant: setup, unload, reload, services.

Real config entries, coordinator and service registry (no stubs).  Covers what
the scenario files do not: the entry reaches ``loaded`` and unloads cleanly,
the domain service exists exactly while a zone entry is loaded, a reload builds
a fresh coordinator and leaves the old one without any runtime authority, and
repeated setup / reload / unload cycles never accumulate listeners or tasks.

Run it with the rest of the real-HA suite (Linux, macOS or WSL -- Home
Assistant's runner imports the POSIX-only ``fcntl``)::

    python -m pip install -r tests/real_ha/requirements-real-ha.txt
    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs

``--confcutdir`` keeps the stub-based ``tests/conftest.py`` out of this tree.
"""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.smartshading import services as svc
from custom_components.smartshading.config_entry_data import (
    SmartShadingConfigEntryData,
    to_storage_dict,
)
from custom_components.smartshading.const import (
    CONF_ENTRY_TYPE,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE_ZONE,
)
from custom_components.smartshading.coordinator import SmartShadingCoordinator
from custom_components.smartshading.engines import forecast_scheduler
from custom_components.smartshading.models.cover_group import CoverGroup
from custom_components.smartshading.models.lifecycle import (
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
    SunEvent,
)
from custom_components.smartshading.models.window import WindowConfig
from custom_components.smartshading.models.zone import ZoneConfig


def _zone_entry_data(suffix: str = "") -> dict:
    # `suffix` keeps zone/window/cover_group/cover ids unique across
    # multiple entries created in the same test -- reusing identical ids
    # across two real ConfigEntries causes real entity-registry unique_id
    # collisions (HA auto-suffixes conflicting entities with "_2"), which
    # is a real-world misconfiguration, not what these multi-entry tests
    # are meant to exercise.
    zone = ZoneConfig(id=f"zone1{suffix}", name="Living Room")
    window = WindowConfig(
        id=f"window1{suffix}", name="South Window", zone_id=f"zone1{suffix}",
        azimuth=180.0, floor_level=0, cover_group_id=f"cg1{suffix}",
    )
    cover_group = CoverGroup(
        id=f"cg1{suffix}", window_id=f"window1{suffix}",
        cover_ids=[f"cover.test_cover{suffix}"],
    )
    data = SmartShadingConfigEntryData(
        name="Test Zone", use_home_location=False,
        zones=[zone], windows=[window], cover_groups=[cover_group],
    )
    return to_storage_dict(data)


def _make_entry(entry_id: str, suffix: str = "") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={**_zone_entry_data(suffix), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE},
        entry_id=entry_id,
    )


class TestRealEntrySetupAndTeardown:
    async def test_real_config_entry_setup_succeeds(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_setup_1")
        entry.add_to_hass(hass)

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state.value == "loaded"

    async def test_real_coordinator_and_first_refresh(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_setup_2")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data.coordinator
        assert coordinator is not None
        assert "window1" in coordinator.windows
        # The real DataUpdateCoordinator first refresh already ran inside
        # async_config_entry_first_refresh() during setup.
        assert coordinator.data is not None

    async def test_listeners_are_registered_after_setup(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_setup_3")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data.coordinator
        # No presence/contact entities configured in this minimal fixture,
        # so the lists exist (real attributes, not AttributeError) but are
        # legitimately empty -- proves the real setup path ran far enough
        # to reach listener registration, not that specific listeners fired.
        assert isinstance(coordinator._unsub_presence_listeners, list)
        assert isinstance(coordinator._unsub_contact_listeners, list)

    async def test_service_is_registered_after_setup(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_setup_4")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(DOMAIN, svc.SERVICE_CLEAR_MANUAL_OVERRIDE)

    async def test_real_unload_succeeds_and_removes_service_when_last_entry(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_unload_1")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state.value == "not_loaded"
        # Real listener cleanup: the lists the coordinator itself clears in
        # async_teardown_presence_listeners()/async_teardown_contact_listeners()
        # (called from async_unload_entry) are empty after unload.
        assert coordinator._unsub_presence_listeners == []
        assert coordinator._unsub_contact_listeners == []
        # Real service removal: no other zone entry remains loaded.
        assert not hass.services.has_service(DOMAIN, svc.SERVICE_CLEAR_MANUAL_OVERRIDE)

    async def test_service_survives_unload_while_another_zone_entry_still_loaded(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        hass.states.async_set("cover.test_coverB", "closed", {"current_position": 0})
        entry_a = _make_entry("entry_multi_a")
        entry_b = _make_entry("entry_multi_b", suffix="B")
        entry_a.add_to_hass(hass)
        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()
        # Real, observed HA behavior (not a smartshading-specific quirk):
        # once the "smartshading" base component itself is set up (as a
        # side effect of entry_a's setup), HA's own bootstrap picks up and
        # auto-loads any other already-added, not-yet-loaded entry of the
        # same domain -- entry_b is frequently already ConfigEntryState.
        # LOADED by this point. Only call async_setup() explicitly if it
        # is not.
        if entry_b.state.value == "not_loaded":
            assert await hass.config_entries.async_setup(entry_b.entry_id)
            await hass.async_block_till_done()
        assert entry_b.state.value == "loaded"

        assert await hass.config_entries.async_unload(entry_a.entry_id)
        await hass.async_block_till_done()

        assert entry_a.state.value == "not_loaded"
        assert entry_b.state.value == "loaded"
        assert hass.services.has_service(DOMAIN, svc.SERVICE_CLEAR_MANUAL_OVERRIDE)

    async def test_no_service_calls_succeed_after_full_unload(self, hass) -> None:
        from homeassistant.exceptions import ServiceNotFound

        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_unload_2")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(ServiceNotFound):
            await hass.services.async_call(
                DOMAIN, svc.SERVICE_CLEAR_MANUAL_OVERRIDE, {}, blocking=True,
            )


class TestRealReload:
    async def test_reload_creates_exactly_one_fresh_coordinator_instance(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_reload_1")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        first_coordinator = entry.runtime_data.coordinator

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state.value == "loaded"
        second_coordinator = entry.runtime_data.coordinator
        assert second_coordinator is not None
        assert second_coordinator is not first_coordinator
        assert "window1" in second_coordinator.windows

    async def test_old_coordinator_instance_has_no_active_runtime_authority_after_reload(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_reload_2")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        first_coordinator = entry.runtime_data.coordinator

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        # async_shutdown() was called on the OLD coordinator during unload
        # (see __init__.py's async_unload_entry) -- its listeners are torn
        # down and it is no longer the one entry.runtime_data references.
        assert entry.runtime_data.coordinator is not first_coordinator
        assert first_coordinator._unsub_presence_listeners == []
        assert first_coordinator._unsub_contact_listeners == []

    async def test_repeated_reload_does_not_duplicate_service_registration(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry("entry_reload_3")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        for _ in range(3):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.state.value == "loaded"
        assert hass.services.has_service(DOMAIN, svc.SERVICE_CLEAR_MANUAL_OVERRIDE)
        assert DOMAIN in hass.data


def _entry_with_all_listeners(entry_id: str) -> MockConfigEntry:
    zone = ZoneConfig(id="zoneL", name="Living Room")
    window = WindowConfig(
        id="windowL", name="South Window", zone_id="zoneL", azimuth=180.0, floor_level=0,
        cover_group_id="cgL", contact_sensor_entity_id="binary_sensor.contact_l",
    )
    cover_group = CoverGroup(id="cgL", window_id="windowL", cover_ids=["cover.test_coverL"])
    data = SmartShadingConfigEntryData(
        name="Listener Zone", use_home_location=False,
        zones=[zone], windows=[window], cover_groups=[cover_group],
        presence_entity_ids=["person.listener_l"],
        rain_sensor_id="binary_sensor.rain_l",
    )
    return MockConfigEntry(
        domain=DOMAIN, data={**to_storage_dict(data), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE},
        entry_id=entry_id,
    )


class TestSetupReloadUnloadSetupCycle:
    async def test_repeated_cycles_never_accumulate_listeners_or_tasks(self, hass) -> None:
        hass.states.async_set("cover.test_coverL", "closed", {"current_position": 0})
        hass.states.async_set("binary_sensor.contact_l", "off")
        hass.states.async_set("binary_sensor.rain_l", "off")
        hass.states.async_set("person.listener_l", "home")
        entry = _entry_with_all_listeners("entry_cycle")
        entry.add_to_hass(hass)

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        baseline = entry.runtime_data.coordinator.lifecycle_diagnostics()["listeners_active"]
        assert baseline["presence"] == 1 and baseline["contact"] == 1 and baseline["rain"] == 1

        for _ in range(3):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            diag = entry.runtime_data.coordinator.lifecycle_diagnostics()
            assert diag["listeners_active"] == baseline
            assert diag["background_tasks"] == 0 and diag["running_cycles"] == 0

        old = entry.runtime_data.coordinator
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        gone = old.lifecycle_diagnostics()
        assert gone["unloading"] is True
        assert all(count == 0 for count in gone["listeners_active"].values())
        assert gone["background_tasks"] == 0 and gone["running_cycles"] == 0

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        again = entry.runtime_data.coordinator
        assert again is not old
        assert again.lifecycle_diagnostics()["listeners_active"] == baseline


class TestPeriodicRefreshStopsWithTheCoordinator:
    """Home Assistant's DataUpdateCoordinator keeps its own refresh timer for as long as
    an entity listens.  The integration's ``async_shutdown`` must stop it through the
    base class: unloading the platforms removes the entities (and with them the timer)
    only later, after the learning data was flushed.

    Observed through behaviour, with no private Home Assistant attribute: the timer is
    fired by moving the clock, and the coordinator's update method is counted.  The
    update method is replaced by a mock that returns the current data, so a refresh that
    wrongly runs has no side effect on covers.  Each test first proves, with the same
    clock move, that the timer is alive - otherwise "no refresh" would prove nothing.
    """

    @staticmethod
    def _move_the_clock_past_one_interval(hass) -> None:
        async_fire_time_changed(hass, dt_util.utcnow() + DEFAULT_UPDATE_INTERVAL + timedelta(seconds=30))

    async def _loaded_zone(self, hass, entry_id: str):
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        entry = _make_entry(entry_id)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        update = AsyncMock(return_value=coordinator.data)
        return entry, coordinator, update

    async def test_the_timer_is_alive_while_the_coordinator_runs(self, hass) -> None:
        entry, coordinator, update = await self._loaded_zone(hass, "entry_timer_alive")
        with patch.object(coordinator, "_async_update_data", update):
            self._move_the_clock_past_one_interval(hass)
            await hass.async_block_till_done()
            assert update.await_count == 1, "the scheduled refresh ran"

            self._move_the_clock_past_one_interval(hass)
            await hass.async_block_till_done()
            assert update.await_count == 2, "and it rescheduled itself"

    async def test_shutting_the_coordinator_down_cancels_the_timer_and_ignores_new_runs(self, hass) -> None:
        entry, coordinator, update = await self._loaded_zone(hass, "entry_timer_shutdown")
        with patch.object(coordinator, "_async_update_data", update):
            self._move_the_clock_past_one_interval(hass)
            await hass.async_block_till_done()
            assert update.await_count == 1, "control: the timer is alive before the shutdown"

            await coordinator.async_shutdown()

            self._move_the_clock_past_one_interval(hass)
            await hass.async_block_till_done()
            await coordinator.async_refresh()
            await coordinator.async_request_refresh()
            await hass.async_block_till_done()
            assert update.await_count == 1, "no scheduled and no requested refresh runs after the shutdown"

    async def test_unloading_stops_the_timer_before_the_learning_data_is_flushed(self, hass) -> None:
        """While the unload flushes, the entities still listen: only the shutdown of the
        coordinator itself keeps the timer from running another refresh in that window."""
        entry, coordinator, update = await self._loaded_zone(hass, "entry_timer_unload")
        real_flush = coordinator.async_flush_learning
        counts: dict[str, int] = {}

        async def flush_after_trying_to_refresh() -> None:
            self._move_the_clock_past_one_interval(hass)
            counts["during_flush"] = update.await_count
            await real_flush()

        with patch.object(coordinator, "_async_update_data", update):
            self._move_the_clock_past_one_interval(hass)
            await hass.async_block_till_done()
            assert update.await_count == 1, "control: the timer is alive before the unload"

            with patch.object(coordinator, "async_flush_learning", flush_after_trying_to_refresh):
                assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

        assert counts == {"during_flush": 1}, "no refresh was started while the unload was flushing"
        assert update.await_count == 1


class TestFailedSetupLeavesNoForecastTimers:
    """A setup that fails after Forecast Learning has started is not unloaded by Home
    Assistant, and every retry starts its own timers."""

    @pytest.mark.parametrize("fail_at", ["first_refresh", "platforms"])
    async def test_the_timers_end_with_the_failed_setup(self, hass, fail_at) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        data = {**_zone_entry_data(), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE,
                "weather_entity_id": "weather.home"}
        entry = MockConfigEntry(domain=DOMAIN, data=data, entry_id=f"entry_fail_{fail_at}")
        entry.add_to_hass(hass)
        broken = (
            patch.object(SmartShadingCoordinator, "async_config_entry_first_refresh",
                         AsyncMock(side_effect=ConfigEntryNotReady("not yet")))
            if fail_at == "first_refresh" else
            patch.object(hass.config_entries, "async_forward_entry_setups",
                         AsyncMock(side_effect=RuntimeError("platform")))
        )
        with (
            patch.object(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock()) as forecast,
            patch.object(forecast_scheduler, "async_collect_reality_cycle", AsyncMock()) as reality,
        ):
            with broken:
                assert not await hass.config_entries.async_setup(entry.entry_id)
                await hass.async_block_till_done(wait_background_tasks=True)
            if entry.state.value == "setup_retry":
                assert await hass.config_entries.async_unload(entry.entry_id)   # no further try
            forecast.reset_mock()
            reality.reset_mock()

            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2))
            await hass.async_block_till_done(wait_background_tasks=True)

        assert (forecast.await_count, reality.await_count) == (0, 0)

    async def test_the_timers_run_after_a_successful_setup_and_end_with_the_unload(self, hass) -> None:
        hass.states.async_set("cover.test_cover", "closed", {"current_position": 0})
        data = {**_zone_entry_data(), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE,
                "weather_entity_id": "weather.home"}
        entry = MockConfigEntry(domain=DOMAIN, data=data, entry_id="entry_forecast_ok")
        entry.add_to_hass(hass)
        with (
            patch.object(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock()) as forecast,
            patch.object(forecast_scheduler, "async_collect_reality_cycle", AsyncMock()),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            forecast.reset_mock()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=2))
            await hass.async_block_till_done(wait_background_tasks=True)
            assert forecast.await_count == 1

            assert await hass.config_entries.async_unload(entry.entry_id)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=5))
            await hass.async_block_till_done(wait_background_tasks=True)
            assert forecast.await_count == 1


class TestSunEventBoundary:
    """A night or morning by sun event starts at the event, not up to 5 minutes later."""

    _SUNSET = datetime(2026, 6, 30, 19, 41, 27, 512000, tzinfo=timezone.utc)

    def _sun(self, hass, elevation: float, sunset: datetime) -> None:
        hass.states.async_set("sun.sun", "above_horizon", {
            "azimuth": 300.0, "elevation": elevation, "rising": False,
            "next_dawn": (self._SUNSET + timedelta(hours=8)).isoformat(),
            "next_rising": (self._SUNSET + timedelta(hours=9)).isoformat(),
            "next_setting": sunset.isoformat(),
            "next_dusk": (self._SUNSET + timedelta(minutes=40)).isoformat()})

    def _entry(self, hass) -> MockConfigEntry:
        zone = ZoneConfig(id="zone1", name="Living Room")
        window = WindowConfig(id="window1", name="South Window", zone_id="zone1",
                              azimuth=180.0, floor_level=0, cover_group_id="cg1")
        group = CoverGroup(id="cg1", window_id="window1", cover_ids=["cover.test_cover"])
        lifecycle = NightDayLifecycleConfig(
            id="default", night_enabled=True, morning_enabled=True,
            night_trigger=NightTrigger.FIXED_TIME, night_sun_event=SunEvent.SUNSET,
            night_fixed_time=dt_time(22, 0),
            morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=dt_time(7, 0))
        data = to_storage_dict(SmartShadingConfigEntryData(
            name="Test Zone", use_home_location=False, zones=[zone], windows=[window],
            cover_groups=[group], lifecycle_config=lifecycle))
        entry = MockConfigEntry(
            domain=DOMAIN, data={**data, CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE}, entry_id="entry_sunset")
        entry.add_to_hass(hass)
        return entry

    @pytest.mark.parametrize("sun_first", [True, False],
                             ids=["sun_already_updated", "sun_not_yet_updated"])
    async def test_the_night_starts_at_sunset(self, hass, sun_first) -> None:
        await hass.config.async_set_time_zone("UTC")
        hass.states.async_set("cover.test_cover", "open", {"current_position": 100})
        with freeze_time(self._SUNSET - timedelta(minutes=2), real_asyncio=True) as frozen:
            self._sun(hass, 0.2, self._SUNSET)
            entry = self._entry(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data.coordinator
            assert coordinator._lifecycle_state is LifecycleState.DAY

            frozen.move_to(self._SUNSET + timedelta(seconds=1))
            if sun_first:
                self._sun(hass, -0.83, self._SUNSET + timedelta(days=1))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done(wait_background_tasks=True)
            assert coordinator._lifecycle_state is LifecycleState.NIGHT

    async def test_the_boundary_follows_the_sun_and_ends_with_the_unload(self, hass) -> None:
        """The event of the next day is only known once sun.sun reports it."""
        await hass.config.async_set_time_zone("UTC")
        hass.states.async_set("cover.test_cover", "open", {"current_position": 100})
        with freeze_time(self._SUNSET - timedelta(hours=2), real_asyncio=True):
            self._sun(hass, 20.0, self._SUNSET)
            entry = self._entry(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data.coordinator
            assert coordinator._next_lifecycle_boundary_utc == self._SUNSET

            later = self._SUNSET + timedelta(minutes=1)
            self._sun(hass, 20.0, later)
            await coordinator.async_refresh()
            assert coordinator._next_lifecycle_boundary_utc == later

            assert await hass.config_entries.async_unload(entry.entry_id)
            assert coordinator._next_lifecycle_boundary_utc is None
            assert coordinator._unsub_lifecycle_boundary is None
