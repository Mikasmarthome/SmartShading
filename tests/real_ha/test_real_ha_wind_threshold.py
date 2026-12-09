"""Per-zone Wind Protection threshold in real Home Assistant.

Real config entries, coordinators, options flow, state machine and service
registry.  Wind changes arrive through the state machine only, as on a live
installation.  Covers never report back unless stated, and no physical device is
involved.  Run with the real-HA suite::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import asyncio

import importlib
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartshading.config_entry_data import (
    SmartShadingConfigEntryData,
    to_storage_dict,
)
from custom_components.smartshading.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_ZONE
from custom_components.smartshading.models.cover_group import CoverGroup, CoverHardwareType
from custom_components.smartshading.models.window import WindowConfig
from custom_components.smartshading.models.zone import ZoneConfig
from custom_components.smartshading.models.zone_execution_config import ZoneExecutionConfig

# Recorder, sun and clock helpers of the A3 wind/storm tests (same directory).
_a3 = importlib.import_module("test_real_ha_a3_wind_storm")
_NOON, _Recorder, _sun = _a3._NOON, _a3._Recorder, _a3._sun

_WIND = "sensor.wt_wind"
_AWNING = "cover.wt_awning"
_SHUTTER = "cover.wt_shutter"
_AW = CoverHardwareType.AWNING
_RS = CoverHardwareType.ROLLER_SHUTTER
_UNSET = object()


def _entry(entry_id, covers=((_AWNING, _AW),), threshold=_UNSET, wind=_WIND, **entry_level):
    zone = ZoneConfig(
        id=f"z_{entry_id}", name=f"Zone {entry_id}",
        execution=ZoneExecutionConfig(learning_enabled=False, active_control_enabled=True),
    )
    windows, groups = [], []
    for index, (cover, hardware) in enumerate(covers):
        window = WindowConfig(id=f"w_{entry_id}_{index}", name=f"Window {index}", zone_id=zone.id,
                              azimuth=180.0, floor_level=0, cover_group_id=f"cg_{entry_id}_{index}")
        windows.append(window)
        groups.append(CoverGroup(id=window.cover_group_id, window_id=window.id, cover_ids=[cover],
                                 hardware_type=hardware))
    data = to_storage_dict(SmartShadingConfigEntryData(
        name=f"Zone {entry_id}", use_home_location=False, zones=[zone], windows=windows,
        cover_groups=groups, wind_speed_sensor_id=wind, **entry_level))
    if threshold is not _UNSET:
        data["wind_threshold_ms"] = threshold
    return MockConfigEntry(domain=DOMAIN, data={**data, CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE},
                           entry_id=entry_id, title=f"Zone {entry_id}", minor_version=2)


def _wind(hass, value, entity=_WIND) -> None:
    hass.states.async_set(entity, str(value), {"unit_of_measurement": "m/s"})


async def _prepare(hass, *covers):
    await hass.config.async_set_time_zone("UTC")
    _sun(hass)
    _wind(hass, 1)
    for cover in covers or (_AWNING, _SHUTTER):
        hass.states.async_set(cover, "open", {"current_position": 100})
    rec = _Recorder(hass, feedback=set(covers or (_AWNING, _SHUTTER)))
    rec.install()
    return rec


async def _start(hass, rec, *entries):
    for entry in entries:
        entry.add_to_hass(hass)
    for entry in entries:
        if entry.state is ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    for entry in entries:
        await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    rec.calls.clear()


def _diag(entry, index=0):
    return entry.runtime_data.coordinator.data.execution_diagnostics[f"w_{entry.entry_id}_{index}"]


async def _change_wind(hass, value, entity=_WIND) -> None:
    _wind(hass, value, entity)                          # no manual refresh
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# A, G, O -- existing and damaged configurations
# ---------------------------------------------------------------------------

async def test_an_existing_zone_keeps_14_and_is_not_rewritten(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        before = dict(entry.data)
        await _start(hass, rec, entry)
        await _change_wind(hass, 13.9)
        assert rec.calls == []
        await _change_wind(hass, 14.0)
        assert rec.for_cover(_AWNING) == [0]
        assert _diag(entry).wind_threshold_ms == 14.0
    assert dict(entry.data) == before and entry.minor_version == 2


@pytest.mark.parametrize("stored, effective", [
    ("fast", 14.0), (None, 14.0), (-5, 14.0), (25, 14.0), ([8], 14.0), (True, 14.0), (1, 3.0), ("8", 8.0),
])
async def test_a_damaged_stored_value_loads_safely_and_stays_stored(hass, stored, effective) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", threshold=stored)
        await _start(hass, rec, entry)
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator._wind_threshold_ms == effective
        await _change_wind(hass, effective - 0.1)
        assert rec.calls == []
        await _change_wind(hass, effective)
        assert rec.for_cover(_AWNING) == [0]
    assert entry.data["wind_threshold_ms"] == stored


# ---------------------------------------------------------------------------
# B, C, D, E -- the configured threshold
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("wind, retracts", [(7.9, False), (8.0, True), (8.1, True), (13.0, True)])
async def test_a_lower_threshold_triggers_exactly_there(hass, wind, retracts) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", threshold=8.0)
        await _start(hass, rec, entry)
        await _change_wind(hass, wind)
        assert rec.for_cover(_AWNING) == ([0] if retracts else [])
        diag = _diag(entry)
    assert diag.wind_threshold_ms == 8.0 and diag.storm_threshold_ms == 20.0
    assert diag.wind_protection_effective is True
    if retracts:
        assert diag.wind_effective_ms == wind and diag.wind_hold_active is True


async def test_the_higher_of_sustained_speed_and_gust_decides(hass) -> None:
    def _weather(gust):
        hass.states.async_set("weather.wt", "cloudy", {
            "wind_gust_speed": gust, "wind_speed": 1, "wind_speed_unit": "m/s"})

    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        _weather(2)
        entry = _entry("a", threshold=8.0, weather_entity_id="weather.wt")
        await _start(hass, rec, entry)
        await _change_wind(hass, 12)                    # sustained above, gust below: sustained counts
        assert rec.for_cover(_AWNING) == [0]
        assert _diag(entry).wind_effective_ms == 12
        rec.calls.clear()
        _wind(hass, 2)
        _weather(9)                                     # gust above, sustained below
        await hass.async_block_till_done()
        assert entry.runtime_data.coordinator._last_wind_effective_ms == 9


# ---------------------------------------------------------------------------
# I, J, L -- scope of the setting
# ---------------------------------------------------------------------------

async def test_a_mixed_zone_protects_the_awning_only(hass) -> None:
    # The evaluation now also carries the shutter's normal plan (STABLE-B1), so
    # the cycle is published a moment after the awning command: wait for it.
    with freeze_time(_NOON, real_asyncio=True, tick=True):
        rec = await _prepare(hass)
        entry = _entry("a", covers=((_AWNING, _AW), (_SHUTTER, _RS)), threshold=5.0)
        await _start(hass, rec, entry)
        await _change_wind(hass, 8)
        assert rec.for_cover(_AWNING) == [0]
        for _ in range(40):
            if _diag(entry, 0).wind_hold_active:
                break
            await asyncio.sleep(0.25)
            await hass.async_block_till_done()
        awning, shutter = _diag(entry, 0), _diag(entry, 1)
    assert awning.wind_protection_effective is True and shutter.wind_protection_effective is False
    # each window reports its own latch, not the one of the window evaluated last
    assert awning.wind_hold_active is True and shutter.wind_hold_active is False
    assert awning.wind_threshold_ms == 5.0


async def test_a_zone_without_awning_is_not_affected_at_all(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", covers=((_SHUTTER, _RS),), threshold=3.0)
        await _start(hass, rec, entry)
        coordinator = entry.runtime_data.coordinator
        generation = coordinator._dispatch_generation
        for value in (4, 9, 13.9):
            await _change_wind(hass, value)
        assert coordinator._wind_listener_stats["refreshes_requested"] == 0
        assert coordinator._dispatch_generation == generation
        assert rec.calls == []


async def test_two_zones_with_different_thresholds_stay_apart(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass, "cover.wt_one", "cover.wt_two")
        one = _entry("one", covers=(("cover.wt_one", _AW),), threshold=6.0)
        two = _entry("two", covers=(("cover.wt_two", _AW),), threshold=12.0)
        await _start(hass, rec, one, two)
        await _change_wind(hass, 8)
        assert rec.for_cover("cover.wt_one") == [0] and rec.for_cover("cover.wt_two") == []
        await _change_wind(hass, 12)
        assert rec.for_cover("cover.wt_two") == [0]
    assert (_diag(one).wind_threshold_ms, _diag(two).wind_threshold_ms) == (6.0, 12.0)


# Safe position in HA terms: an awning retracts to 0, a roller shutter is raised to 100.
@pytest.mark.parametrize("hardware, cover, safe", [(_AW, _AWNING, 0), (_RS, _SHUTTER, 100)])
async def test_storm_protection_still_starts_at_20(hass, hardware, cover, safe) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", covers=((cover, hardware),), threshold=3.0)
        await _start(hass, rec, entry)
        await _change_wind(hass, 19.9)
        assert _diag(entry).storm_hold_active in (False, None)
        await _change_wind(hass, 20.0)
        assert _diag(entry).storm_hold_active is True
        assert safe in rec.for_cover(cover)


# ---------------------------------------------------------------------------
# K -- one awning assigned to two zones
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sender_threshold, other_threshold", [(_UNSET, 8.0), (8.0, _UNSET)])
async def test_a_shared_awning_is_retracted_at_the_lowest_threshold_by_one_zone(
        hass, sender_threshold, other_threshold) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        sender = _entry("a_sender", threshold=sender_threshold)
        other = _entry("b_other", threshold=other_threshold)
        await _start(hass, rec, sender, other)
        assert ir.async_get(hass).async_get_issue(DOMAIN, "duplicate_cover_cover_wt_awning") is not None
        await _change_wind(hass, 7.9)
        assert rec.calls == []
        await _change_wind(hass, 9)
        assert rec.for_cover(_AWNING) == [0]
        assert _diag(sender).wind_threshold_ms == 8.0


async def test_changing_the_other_zone_reaches_the_sender_without_its_reload(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        sender, other = _entry("a_sender"), _entry("b_other", threshold=12.0)
        await _start(hass, rec, sender, other)
        coordinator = sender.runtime_data.coordinator
        await _save_weather(hass, "b_other", wind_threshold_ms=7.0)
        assert sender.runtime_data.coordinator is coordinator
        rec.calls.clear()
        await _change_wind(hass, 7.5)
        assert rec.for_cover(_AWNING) == [0]


async def test_lowering_the_other_zone_below_the_present_wind_acts_at_once(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        sender, other = _entry("a_sender"), _entry("b_other", threshold=12.0)
        await _start(hass, rec, sender, other)
        await _change_wind(hass, 8)
        assert rec.calls == []
        await _save_weather(hass, "b_other", wind_threshold_ms=7.0)   # no wind change afterwards
        await hass.async_block_till_done()
        assert rec.for_cover(_AWNING) == [0]


async def test_a_higher_threshold_in_the_same_zone_still_acts_on_the_state_change(hass) -> None:
    # Only one of the sender's awnings is shared, so the zone has two effective thresholds
    # and the wind is already "above the first" when it crosses the second.
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass, _AWNING, "cover.wt_own")
        sender = _entry("a_sender", covers=((_AWNING, _AW), ("cover.wt_own", _AW)))
        other = _entry("b_other", threshold=8.0)
        await _start(hass, rec, sender, other)
        assert (_diag(sender, 0).wind_threshold_ms, _diag(sender, 1).wind_threshold_ms) == (8.0, 14.0)
        await _change_wind(hass, 9)
        assert rec.for_cover(_AWNING) == [0] and rec.for_cover("cover.wt_own") == []
        coordinator = sender.runtime_data.coordinator
        for value in (10, 12, 13.9):                   # nothing new is crossed: no refresh
            before = coordinator._wind_listener_stats["refreshes_requested"]
            await _change_wind(hass, value)
            assert coordinator._wind_listener_stats["refreshes_requested"] == before
        await _change_wind(hass, 14)
        assert rec.for_cover("cover.wt_own") == [0]


# ---------------------------------------------------------------------------
# F, H -- options flow, reload and restart
# ---------------------------------------------------------------------------

async def _weather_page(hass, entry_id):
    result = await hass.config_entries.options.async_init(entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "weather"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "weather"
    return result


def _offered_default(result):
    for key in result["data_schema"].schema:
        if str(key) == "wind_threshold_ms":
            return key.default()
    raise AssertionError("threshold not offered")


async def _save_weather(hass, entry_id, **values):
    result = await _weather_page(hass, entry_id)
    entry = hass.config_entries.async_get_entry(entry_id)
    sent = {"wind_speed_sensor_id": entry.data["wind_speed_sensor_id"], **values}
    result = await hass.config_entries.options.async_configure(result["flow_id"], sent)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_saving_stores_the_value_and_it_survives_other_saves_reload_and_restart(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        assert _offered_default(await _weather_page(hass, "a")) == 14.0

        await _save_weather(hass, "a", wind_threshold_ms=8.5)
        assert entry.data["wind_threshold_ms"] == 8.5
        assert entry.runtime_data.coordinator._wind_threshold_ms == 8.5
        assert _offered_default(await _weather_page(hass, "a")) == 8.5

        await _save_weather(hass, "a")                       # field not sent: the value is offered back
        assert entry.data["wind_threshold_ms"] == 8.5
        result = await hass.config_entries.options.async_init("a")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "behavior"})
        await hass.config_entries.options.async_configure(result["flow_id"], {
            "light_shade_position": 30, "normal_shade_position": 60, "strong_shade_position": 90})
        await hass.async_block_till_done()
        assert entry.data["wind_threshold_ms"] == 8.5

        from custom_components.smartshading.config_flow import SmartShadingOptionsFlow
        handler = SmartShadingOptionsFlow(entry)             # the structure save (adding windows)
        handler.hass = hass
        handler._add_windows, handler._add_cover_groups = [], []  # noqa: SLF001
        handler._save_structure_and_reload()                  # noqa: SLF001
        await hass.async_block_till_done()
        assert entry.data["wind_threshold_ms"] == 8.5

        assert await hass.config_entries.async_unload("a")    # restart: set up from stored data only
        assert await hass.config_entries.async_setup("a")
        await hass.async_block_till_done()
        await entry.runtime_data.coordinator.async_refresh()
        rec.calls.clear()
        hass.states.async_set(_AWNING, "open", {"current_position": 100})
        await _change_wind(hass, 8.5)
        assert rec.for_cover(_AWNING) == [0]


async def test_keeping_the_default_adds_no_key_and_setting_14_again_is_kept(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _save_weather(hass, "a", wind_threshold_ms=14.0)
        assert "wind_threshold_ms" not in entry.data
        await _save_weather(hass, "a", wind_threshold_ms=9.0)
        await _save_weather(hass, "a", wind_threshold_ms=14.0)
        assert entry.data["wind_threshold_ms"] == 14.0


@pytest.mark.parametrize("value", [0, 2.9, 14.1, 20, -3, "fast", None])
async def test_an_unsupported_input_is_rejected_and_nothing_is_stored(hass, value) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", threshold=9.0)
        await _start(hass, rec, entry)
        result = await _weather_page(hass, "a")
        with pytest.raises(InvalidData) as error:
            await hass.config_entries.options.async_configure(result["flow_id"], {"wind_threshold_ms": value})
        assert "wind_threshold_ms" in str(error.value.schema_errors)
        assert entry.data["wind_threshold_ms"] == 9.0


# ---------------------------------------------------------------------------
# M, N -- holds and precedence with a lowered threshold
# ---------------------------------------------------------------------------

async def test_the_wind_hold_survives_sensor_loss_and_reload(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", threshold=8.0)
        await _start(hass, rec, entry)
        await _change_wind(hass, 9)
        assert _diag(entry).wind_hold_active is True
        await _change_wind(hass, "unavailable")
        frozen.move_to(_NOON + timedelta(minutes=30))
        assert await hass.config_entries.async_reload("a")
        await hass.async_block_till_done()
        await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()
        diag = _diag(entry)
        assert diag.wind_hold_active is True and diag.wind_hold_data_missing is True
        assert set(rec.for_cover(_AWNING)) == {0}


async def test_wind_safety_overrides_a_manual_override_at_the_lowered_threshold(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", threshold=8.0)
        await _start(hass, rec, entry)
        coordinator = entry.runtime_data.coordinator
        frozen.move_to(_NOON + timedelta(minutes=10))
        hass.states.async_set(_AWNING, "open", {"current_position": 40})   # moved by hand
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator._override_detector.get("w_a_0", dt_util.utcnow()) is not None
        rec.calls.clear()
        await _change_wind(hass, 9)
        assert rec.for_cover(_AWNING) == [0]
        assert _diag(entry).wind_hold_active is True
