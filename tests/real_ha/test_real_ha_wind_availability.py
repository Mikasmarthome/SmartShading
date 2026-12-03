"""The Repairs issue for a complete loss of wind measurements in real Home Assistant.

Real config entries, coordinators, issue registry, state machine and service
registry.  Time is moved with freezegun; no physical device is involved.
Run with the real-HA suite::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.helpers import issue_registry as ir

from custom_components.smartshading.const import DOMAIN

_wu = importlib.import_module("test_real_ha_wind_units")
_NOON, _AWNING, _SHUTTER, _AW, _RS = _wu._NOON, _wu._AWNING, _wu._SHUTTER, _wu._AW, _wu._RS
_WIND, _WEATHER = _wu._WIND, _wu._WEATHER
_entry, _prepare, _start, _diag = _wu._entry, _wu._prepare, _wu._start, _wu._diag
_weather, _sensor, _weather_entry = _wu._weather, _wu._sensor, _wu._weather_entry
_refresh, _retracted = _wu._refresh, _wu._retracted

_PREFIX = "wind_measurement_unavailable_"


def _issue(hass, entry_id="a"):
    return ir.async_get(hass).async_get_issue(DOMAIN, _PREFIX + entry_id)


def _wind_issues(hass) -> list[str]:
    return sorted(i for d, i in ir.async_get(hass).issues if d == DOMAIN and i.startswith(_PREFIX))


async def _at(hass, frozen, minutes, *entries) -> None:
    frozen.move_to(_NOON + timedelta(minutes=minutes))
    for entry in entries:
        await _refresh(hass, entry)


async def _lose_all(hass) -> None:
    await _sensor(hass, "unavailable", None)
    hass.states.async_set(_WEATHER, "unavailable")
    await hass.async_block_till_done()


async def _both_sources(hass, rec_covers=(), **kwargs):
    await _weather(hass, speed=2, gust=3)
    entry = _entry("a", weather_entity_id=_WEATHER, **kwargs)
    return entry


# ---------------------------------------------------------------------------
# Creation: complete loss only, after the delay
# ---------------------------------------------------------------------------

async def test_a_complete_loss_is_reported_once_it_has_lasted(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = await _both_sources(hass)
        await _start(hass, rec, entry)
        assert _wind_issues(hass) == []
        await _lose_all(hass)
        assert _issue(hass) is None
        await _at(hass, frozen, 9, entry)
        assert _issue(hass) is None
        await _at(hass, frozen, 11, entry)
        issue = _issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_key == "wind_measurement_unavailable"
    assert issue.translation_placeholders == {"zone": "Zone a", "entities": f"{_WIND}, {_WEATHER}"}
    assert rec.calls == []                                      # visibility only: nothing moves


@pytest.mark.parametrize("sensor_state, sensor_unit, weather_kwargs, sensor_status, weather_status", [
    ("unavailable", None, {"speed": None, "gust": None}, "missing", "missing"),
    ("30", "furlongs/h", {"speed": 30, "gust": 30, "unit": "furlongs/h"}, "invalid_unit", "invalid_unit"),
    ("30", "m/min", {"speed": 30, "gust": 30, "unit": None}, "invalid_unit", "invalid_unit"),
    ("nan", "m/s", {"speed": -1, "gust": "inf"}, "invalid_value", "invalid_value"),
    ("broken", "m/s", {"speed": "broken", "gust": "broken"}, "invalid_value", "invalid_value"),
])
async def test_every_kind_of_unusable_input_is_reported_and_told_apart(
        hass, sensor_state, sensor_unit, weather_kwargs, sensor_status, weather_status) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = await _both_sources(hass)
        await _start(hass, rec, entry)
        await _sensor(hass, sensor_state, sensor_unit)
        await _weather(hass, **weather_kwargs)
        await _refresh(hass, entry)
        await _at(hass, frozen, 11, entry)
        diag = _diag(entry)
    assert _issue(hass) is not None
    assert diag.wind_sources["sensor"] == sensor_status
    assert diag.wind_sources["weather_speed"] == weather_status
    assert diag.wind_sources["weather_gust"] == weather_status


async def test_a_sensor_only_zone_and_a_weather_only_zone_are_covered(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass, "cover.wt_one", "cover.wt_two")
        await _weather(hass, speed=2, gust=3)
        one = _entry("one", covers=(("cover.wt_one", _AW),))
        two = _weather_entry("two", covers=(("cover.wt_two", _AW),))
        await _start(hass, rec, one, two)
        await _lose_all(hass)
        await _at(hass, frozen, 11, one, two)
    assert _wind_issues(hass) == [_PREFIX + "one", _PREFIX + "two"]
    assert _issue(hass, "one").translation_placeholders["entities"] == _WIND
    assert _issue(hass, "two").translation_placeholders["entities"] == _WEATHER


# ---------------------------------------------------------------------------
# Partial loss and short loss
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lost", ["sensor", "weather", "gust"])
async def test_a_partial_loss_raises_nothing(hass, lost) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = await _both_sources(hass)
        await _start(hass, rec, entry)
        if lost == "sensor":
            await _sensor(hass, "unavailable", None)
        elif lost == "weather":
            hass.states.async_set(_WEATHER, "unavailable")
        else:
            await _weather(hass, speed=2, gust=None)
        for minutes in (11, 30, 120):
            await _at(hass, frozen, minutes, entry)
    assert _wind_issues(hass) == []


async def test_a_short_loss_stays_quiet_and_the_delay_starts_again(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)
        frozen.move_to(_NOON + timedelta(minutes=8))
        await _sensor(hass, 3)                                   # back before the delay
        frozen.move_to(_NOON + timedelta(minutes=9))
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 15, entry)                       # 6 minutes of the new loss
        assert _wind_issues(hass) == []
        await _at(hass, frozen, 20, entry)
        assert _issue(hass) is not None


# ---------------------------------------------------------------------------
# Recovery and no spam
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("source", ["sensor", "weather"])
async def test_the_issue_closes_on_the_state_change_that_brings_a_value_back(hass, source) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = await _both_sources(hass)
        await _start(hass, rec, entry)
        await _lose_all(hass)
        await _at(hass, frozen, 11, entry)
        assert _issue(hass) is not None
        if source == "sensor":
            await _sensor(hass, 3)                               # no manual refresh
        else:
            await _weather(hass, speed=2, gust=None)
        assert _wind_issues(hass) == []


async def test_a_lasting_loss_creates_the_issue_exactly_once(hass) -> None:
    changes: list[tuple[str, str]] = []

    def _record(event) -> None:
        if str(event.data.get("issue_id", "")).startswith(_PREFIX):
            changes.append((event.data["action"], event.data["issue_id"]))

    hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, _record)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)
        for minutes in (11, 16, 21, 26, 31, 90):
            await _at(hass, frozen, minutes, entry)
            await _sensor(hass, "unknown", None)
            await _sensor(hass, "unavailable", None)
        await hass.async_block_till_done()
    assert changes == [("create", _PREFIX + "a")]


# ---------------------------------------------------------------------------
# Applicability
# ---------------------------------------------------------------------------

async def test_a_zone_without_awning_gets_no_wind_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", covers=((_SHUTTER, _RS),))
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 60, entry)
    assert _wind_issues(hass) == []


async def test_a_mixed_zone_gets_one_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", covers=((_AWNING, _AW), (_SHUTTER, _RS)))
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
    assert _wind_issues(hass) == [_PREFIX + "a"]


async def test_active_control_off_removes_the_issue_and_on_restores_it(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
        assert _issue(hass) is not None
        coordinator = entry.runtime_data.coordinator
        await coordinator.async_set_zone_active_control_enabled("z_a", False)
        await hass.async_block_till_done()
        await _at(hass, frozen, 12, entry)
        assert _wind_issues(hass) == []
        await _at(hass, frozen, 60, entry)
        assert _wind_issues(hass) == []
        await coordinator.async_set_zone_active_control_enabled("z_a", True)
        await hass.async_block_till_done()
        await _at(hass, frozen, 61, entry)
        await _at(hass, frozen, 72, entry)
        assert _issue(hass) is not None


async def test_a_zone_without_any_configured_wind_source_gets_no_issue(hass) -> None:
    # Nothing was lost: there is no configured measurement to watch.
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        await _at(hass, frozen, 60, entry)
    assert _wind_issues(hass) == []


# ---------------------------------------------------------------------------
# Shared and separate covers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("thresholds", [(8.0, 14.0), (14.0, 8.0), (14.0, 14.0)])
async def test_a_shared_awning_is_reported_by_one_zone_only(hass, thresholds) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        sender = _entry("a_sender", threshold=thresholds[0])
        other = _entry("b_other", threshold=thresholds[1])
        await _start(hass, rec, sender, other)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, sender, other)
    assert _wind_issues(hass) == [_PREFIX + "a_sender"]


async def test_two_zones_with_their_own_awnings_are_reported_separately(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass, "cover.wt_one", "cover.wt_two")
        one = _entry("one", covers=(("cover.wt_one", _AW),))
        two = _entry("two", covers=(("cover.wt_two", _AW),))
        await _start(hass, rec, one, two)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, one, two)
    assert _wind_issues(hass) == [_PREFIX + "one", _PREFIX + "two"]


async def test_a_quarantined_cover_is_left_to_its_own_repair(hass) -> None:
    # Contradictory cover types: SmartShading controls the cover not at all and says so itself.
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        one = _entry("a_one")
        two = _entry("b_two", covers=((_AWNING, _RS),))
        await _start(hass, rec, one, two)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, one, two)
        assert ir.async_get(hass).async_get_issue(DOMAIN, "duplicate_cover_cover_wt_awning") is not None
    assert _wind_issues(hass) == []


# ---------------------------------------------------------------------------
# Reload, restart, disable, removal
# ---------------------------------------------------------------------------

async def _lost_and_reported(hass, frozen):
    rec = await _prepare(hass)
    entry = _entry("a")
    await _start(hass, rec, entry)
    await _sensor(hass, "unavailable", None)
    await _at(hass, frozen, 11, entry)
    assert _issue(hass) is not None
    return rec, entry


async def test_a_reload_keeps_an_open_issue_and_closes_it_after_recovery(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert _wind_issues(hass) == [_PREFIX + "a"]             # no gap, no second issue
        await _sensor(hass, 3)
        assert _wind_issues(hass) == []
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert _wind_issues(hass) == []


async def test_an_open_issue_shows_the_present_zone_right_after_a_reload(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        hass.config_entries.async_update_entry(entry, title="Terrace")
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert _issue(hass).translation_placeholders["zone"] == "Terrace"      # no new delay needed


async def test_after_a_restart_the_loss_must_last_again_before_it_is_reported(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        assert await hass.config_entries.async_unload(entry.entry_id)
        ir.async_delete_issue(hass, DOMAIN, _PREFIX + "a")       # a non-persistent issue ends with HA
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert _wind_issues(hass) == []                          # entities may still be starting
        await _at(hass, frozen, 23, entry)
        assert _issue(hass) is not None


async def test_disabling_the_zone_removes_the_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
    assert _wind_issues(hass) == []


async def test_removing_the_zone_removes_the_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert _wind_issues(hass) == []


# ---------------------------------------------------------------------------
# Safety dispatch and holds are not touched
# ---------------------------------------------------------------------------

async def test_the_issue_changes_neither_the_hold_nor_the_commands(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = await _both_sources(hass)
        await _start(hass, rec, entry)
        await _sensor(hass, 16)
        assert _retracted(rec)
        await _lose_all(hass)
        await _at(hass, frozen, 11, entry)
        await _at(hass, frozen, 40, entry)
        assert _issue(hass) is not None
        assert _diag(entry).wind_hold_active is True and _retracted(rec)
        await _sensor(hass, 3)
        assert _wind_issues(hass) == []
        await _at(hass, frozen, 44, entry)
        assert _diag(entry).wind_hold_active is True             # the hold keeps its own period
        assert _retracted(rec)
        await _at(hass, frozen, 52, entry)
        assert _diag(entry).wind_hold_active is False


async def test_a_failing_repairs_registry_never_disturbs_safety(hass, monkeypatch) -> None:
    def _broken(*args, **kwargs):
        raise RuntimeError("repairs unavailable")

    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        monkeypatch.setattr(ir, "async_create_issue", _broken)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
        assert entry.runtime_data.coordinator.last_update_success is True
        await _sensor(hass, 16)
        assert _retracted(rec)
