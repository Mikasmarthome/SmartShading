"""The Repairs issue for a complete loss of wind measurements in real Home Assistant.

Real config entries, coordinators, issue registry, state machine and service
registry.  Time is moved with freezegun; no physical device is involved.
Run with the real-HA suite::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import importlib
import logging
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import flush_store

from custom_components.smartshading import coordinator as coordinator_module
from custom_components.smartshading.const import DOMAIN

_wu = importlib.import_module("test_real_ha_wind_units")
_NOON, _AWNING, _SHUTTER, _AW, _RS = _wu._NOON, _wu._AWNING, _wu._SHUTTER, _wu._AW, _wu._RS
_WIND, _WEATHER = _wu._WIND, _wu._WEATHER
_entry, _prepare, _start, _diag = _wu._entry, _wu._prepare, _wu._start, _wu._diag
_weather, _sensor, _weather_entry = _wu._weather, _wu._sensor, _wu._weather_entry
_refresh, _retracted = _wu._refresh, _wu._retracted

_PREFIX = "wind_measurement_unavailable_"
_MISSING = "wind_source_missing_"


def _issue(hass, entry_id="a"):
    return ir.async_get(hass).async_get_issue(DOMAIN, _PREFIX + entry_id)


def _missing(hass, entry_id="a"):
    return ir.async_get(hass).async_get_issue(DOMAIN, _MISSING + entry_id)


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
    ("30", "ft/min", {"speed": 30, "gust": 30, "unit": None}, "invalid_unit", "invalid_unit"),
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

    @callback                      # runs in the loop: recorded before the firing call returns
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


# ---------------------------------------------------------------------------
# No source configured at all
# ---------------------------------------------------------------------------

async def test_a_zone_without_any_configured_wind_source_is_told_at_once(hass) -> None:
    changes: list[str] = []

    @callback                      # runs in the loop: recorded before the firing call returns
    def _record(event) -> None:
        if str(event.data.get("issue_id", "")).startswith(_MISSING):
            changes.append(event.data["action"])

    hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, _record)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        issue = _missing(hass)                                    # the first refresh, no delay
        for minutes in (5, 11, 60):
            await _at(hass, frozen, minutes, entry)
        await hass.async_block_till_done()
    assert issue is not None and issue.active is True
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_key == "wind_source_missing"
    assert issue.translation_placeholders == {"zone": "Zone a"}
    assert changes == ["create"]
    assert _wind_issues(hass) == []                               # not also reported as "lost"
    assert rec.calls == []


@pytest.mark.parametrize("source", ["sensor", "weather"])
async def test_configuring_a_source_closes_the_missing_source_issue(hass, source) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        assert _missing(hass) is not None
        key, value = (("wind_speed_sensor_id", _WIND) if source == "sensor"
                      else ("weather_entity_id", _WEATHER))
        hass.config_entries.async_update_entry(entry, data={**entry.data, key: value})
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert _missing(hass) is None


@pytest.mark.parametrize("covers", [((_SHUTTER, _RS),), ((_SHUTTER, _RS), ("cover.wt_two", _RS))])
async def test_a_roller_shutter_zone_without_source_gets_no_issue(hass, covers) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass, *[cover for cover, _ in covers])
        entry = _entry("a", wind=None, covers=covers)
        await _start(hass, rec, entry)
        await _at(hass, frozen, 60, entry)
    assert _missing(hass) is None and _wind_issues(hass) == []


async def test_active_control_decides_about_the_missing_source_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        coordinator = entry.runtime_data.coordinator
        await coordinator.async_set_zone_active_control_enabled("z_a", False)
        await hass.async_block_till_done()
        await _at(hass, frozen, 1, entry)
        assert _missing(hass) is None
        await coordinator.async_set_zone_active_control_enabled("z_a", True)
        await hass.async_block_till_done()
        await _at(hass, frozen, 2, entry)
        assert _missing(hass) is not None


async def test_a_shared_awning_without_source_is_reported_by_its_sender_only(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        sender = _entry("a_sender", wind=None)
        other = _entry("b_other", wind=None)
        await _start(hass, rec, sender, other)
        await _at(hass, frozen, 1, sender, other)
    assert _missing(hass, "a_sender") is not None and _missing(hass, "b_other") is None


@pytest.mark.parametrize("dismiss", [False, True])
async def test_a_restored_missing_source_stub_is_active_again_with_its_identity(
        hass, hass_storage, dismiss) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        if dismiss:
            ir.async_ignore_issue(hass, DOMAIN, _MISSING + "a", True)
        before = _missing(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await _restart_issue_registry(hass, hass_storage, _MISSING)
        assert _missing(hass).active is False
        frozen.move_to(_NOON + timedelta(seconds=5))
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        issue = _missing(hass)
    assert issue.active is True and issue.translation_key == "wind_source_missing"
    assert issue.created == before.created and issue.dismissed_version == before.dismissed_version
    assert (issue.dismissed_version is not None) is dismiss


@pytest.mark.parametrize("action", ["reload", "disable", "remove"])
async def test_the_missing_source_issue_follows_the_entry(hass, action) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        if action == "reload":
            assert await hass.config_entries.async_reload(entry.entry_id)
        elif action == "disable":
            await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        else:
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert (_missing(hass) is not None) is (action == "reload")


async def test_a_failing_missing_source_repair_never_blocks_the_zone(hass, monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "async_sync_wind_source_missing_issue", _boom)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3)
        entry = _entry("a", wind=None)
        await _start(hass, rec, entry)
        await _at(hass, frozen, 5, entry)
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator.last_update_success is True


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


async def _restart_issue_registry(hass, hass_storage, prefix=_PREFIX) -> None:
    """What a Home Assistant restart does to the issue registry: save, then load.

    The registry's own storage code runs; nothing is deleted or faked."""
    registry = ir.async_get(hass)
    await flush_store(registry._store)
    saved = [i for i in hass_storage["repairs.issue_registry"]["data"]["issues"]
             if i["issue_id"].startswith(prefix)]
    assert saved and all(i["is_persistent"] is False for i in saved)
    assert all("translation_key" not in i for i in saved)
    await registry._async_load()


async def _restarted_with_open_issue(hass, hass_storage, frozen, *, dismiss=False):
    rec, entry = await _lost_and_reported(hass, frozen)
    if dismiss:
        ir.async_ignore_issue(hass, DOMAIN, _PREFIX + "a", True)
    before = _issue(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _restart_issue_registry(hass, hass_storage)
    stub = _issue(hass)
    assert stub is not None and stub.active is False and stub.translation_key is None
    assert await hass.config_entries.async_setup(entry.entry_id)      # 11:00 min: HA is back
    await hass.async_block_till_done()
    return rec, entry, before


@pytest.mark.parametrize("dismiss", [False, True])
async def test_a_restored_inactive_issue_does_not_skip_the_delay(hass, hass_storage, dismiss) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry, before = await _restarted_with_open_issue(hass, hass_storage, frozen, dismiss=dismiss)
        start = timedelta(minutes=11)
        for waited in (0, 1, 300, 599.999):
            frozen.move_to(_NOON + start + timedelta(seconds=waited))
            await _refresh(hass, entry)
            stub = _issue(hass)
            assert stub is not None, waited                       # the stub is not thrown away ...
            assert stub.active is False, waited                   # ... and not open either
            assert stub.dismissed_version == before.dismissed_version
        frozen.move_to(_NOON + start + timedelta(seconds=600))
        await _refresh(hass, entry)
        issue = _issue(hass)
    assert issue.active is True and issue.translation_key == "wind_measurement_unavailable"
    assert issue.created == before.created                        # same issue identity
    assert issue.dismissed_version == before.dismissed_version
    assert (issue.dismissed_version is not None) is dismiss
    assert _wind_issues(hass) == [_PREFIX + "a"]


async def test_a_source_that_recovers_after_a_restart_removes_the_stub(hass, hass_storage) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry, _ = await _restarted_with_open_issue(hass, hass_storage, frozen)
        frozen.move_to(_NOON + timedelta(minutes=13))
        await _sensor(hass, 3)                                    # the state change alone
        assert _wind_issues(hass) == []
        await _sensor(hass, "unavailable", None)                  # a new loss waits in full
        await _at(hass, frozen, 22, entry)
        assert _wind_issues(hass) == []
        await _at(hass, frozen, 23, entry)
        assert _issue(hass).active is True


async def test_a_dismissed_issue_stays_dismissed_over_cycles_and_a_reload(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_and_reported(hass, frozen)
        ir.async_ignore_issue(hass, DOMAIN, _PREFIX + "a", True)
        dismissed = _issue(hass).dismissed_version
        for minutes in (16, 40):
            await _at(hass, frozen, minutes, entry)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        issue = _issue(hass)
    assert issue.active is True and issue.dismissed_version == dismissed is not None


# ---------------------------------------------------------------------------
# The exact boundary of the delay
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("waited, reported", [
    (599.0, False), (599.999, False), (600.0, True), (600.001, True), (620.0, True),
])
async def test_the_issue_is_due_at_exactly_600_seconds(hass, waited, reported) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, "unavailable", None)                  # the loss begins at 12:00:00
        assert entry.runtime_data.coordinator._wind_lost_since == _NOON
        frozen.move_to(_NOON + timedelta(seconds=waited))
        await _refresh(hass, entry)
        assert (_issue(hass) is not None) is reported


# ---------------------------------------------------------------------------
# A failing visibility step never touches evaluation or safety
# ---------------------------------------------------------------------------

def _boom(*args, **kwargs):
    raise RuntimeError("visibility broken")


async def _storm_without_wind_values(hass) -> None:
    """A complete loss of measurements while the weather condition demands storm safety."""
    await _sensor(hass, "unavailable", None)
    await _weather(hass, speed=None, gust=None, state="lightning")


@pytest.mark.parametrize("broken", ["relevance", "create", "whole_step"])
async def test_a_failing_visibility_step_never_blocks_storm_safety(
        hass, monkeypatch, caplog, broken) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3)
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        coordinator = entry.runtime_data.coordinator
        if broken == "relevance":
            monkeypatch.setattr(coordinator, "_relies_on_wind_measurement", _boom)
        elif broken == "create":
            monkeypatch.setattr(ir, "async_create_issue", _boom)
        else:
            monkeypatch.setattr(coordinator_module, "async_sync_wind_availability_issue", _boom)
        changes = coordinator._wind_listener_stats["band_changes"]
        with caplog.at_level(logging.DEBUG, logger=coordinator_module.__name__):
            await _storm_without_wind_values(hass)                # listener path, no manual refresh
            assert _retracted(rec)
            assert coordinator._wind_listener_stats["band_changes"] > changes
            for minutes in (11, 20):
                await _at(hass, frozen, minutes, entry)           # cycle path
                assert coordinator.last_update_success is True
                assert _diag(entry).storm_hold_active is True
        warnings = [r for r in caplog.records
                    if r.levelno == logging.WARNING and "wind measurement repair" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info             # said once, with the traceback


async def test_a_failing_update_of_an_open_issue_never_blocks_the_cycle(hass, monkeypatch) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _lost_and_reported(hass, frozen)
        monkeypatch.setattr(ir, "async_create_issue", _boom)
        await _at(hass, frozen, 20, entry)
        assert entry.runtime_data.coordinator.last_update_success is True
        await _sensor(hass, 16)
        assert _retracted(rec)


async def test_a_failing_delete_never_blocks_safety_and_forgets_the_old_loss(hass, monkeypatch) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _lost_and_reported(hass, frozen)
        coordinator = entry.runtime_data.coordinator
        with monkeypatch.context() as patch:
            patch.setattr(ir, "async_delete_issue", _boom)
            await _sensor(hass, 16)                               # recovery with strong wind
            assert _retracted(rec)
            assert coordinator._wind_lost_since is None
            await _at(hass, frozen, 12, entry)
            assert coordinator.last_update_success is True
        await _sensor(hass, 3)                                    # works again: the issue goes
        assert _wind_issues(hass) == []
        assert coordinator._wind_visibility_failing is False


async def test_a_zone_loads_even_if_the_visibility_step_fails_during_setup(hass, monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "async_sync_wind_availability_issue", _boom)
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)                            # first refresh and listener catch-up
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator._unsub_wind_listener is not None
        await _sensor(hass, 16)
        assert _retracted(rec)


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


async def _lost_reported_then_setup_fails(hass, frozen, monkeypatch):
    _, entry = await _lost_and_reported(hass, frozen)

    async def _fail(*args, **kwargs):
        raise RuntimeError("setup broken")

    monkeypatch.setattr(
        coordinator_module.SmartShadingCoordinator, "async_config_entry_first_refresh", _fail)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    return entry


async def test_removing_a_zone_whose_setup_failed_removes_the_issue(hass, monkeypatch) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        entry = await _lost_reported_then_setup_fails(hass, frozen, monkeypatch)
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert _wind_issues(hass) == []


async def test_known_limit_disabling_a_zone_that_is_not_loaded_leaves_the_issue_until_restart(
        hass, hass_storage, monkeypatch) -> None:
    # Home Assistant calls no integration hook when it disables an entry that is not loaded.
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        entry = await _lost_reported_then_setup_fails(hass, frozen, monkeypatch)
        await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert _issue(hass) is not None and _issue(hass).active is True
        await _restart_issue_registry(hass, hass_storage)
        assert _issue(hass).active is False                        # no longer shown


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
