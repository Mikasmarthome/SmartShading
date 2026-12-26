"""The Repairs issue for an unusable dedicated wind sensor in real Home Assistant.

Another source still measures the wind.  Real config entries, coordinators,
safety holds, issue registry, state machine and service registry.  Time is moved
with freezegun; no physical device is involved.  Run with the real-HA suite::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import importlib
import logging
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from custom_components.smartshading import coordinator as coordinator_module
from custom_components.smartshading.const import DOMAIN

_wa = importlib.import_module("test_real_ha_wind_availability")
_NOON, _AWNING, _SHUTTER, _AW, _RS = _wa._NOON, _wa._AWNING, _wa._SHUTTER, _wa._AW, _wa._RS
_WIND, _WEATHER = _wa._WIND, _wa._WEATHER
_entry, _prepare, _start, _diag = _wa._entry, _wa._prepare, _wa._start, _wa._diag
_weather, _sensor, _refresh, _retracted = _wa._weather, _wa._sensor, _wa._refresh, _wa._retracted
_at, _issue, _missing, _boom = _wa._at, _wa._issue, _wa._missing, _wa._boom
_restart_issue_registry = _wa._restart_issue_registry

_DEGRADED = "wind_source_degraded_"
_PLAIN, _HOLD = "wind_source_degraded", "wind_source_degraded_hold"


def _degraded(hass, entry_id="a"):
    return ir.async_get(hass).async_get_issue(DOMAIN, _DEGRADED + entry_id)


def _record_changes(hass) -> list[str]:
    changes: list[str] = []

    @callback                      # runs in the loop: recorded before the firing call returns
    def _record(event) -> None:
        if str(event.data.get("issue_id", "")).startswith(_DEGRADED):
            changes.append(event.data["action"])

    hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, _record)
    return changes


async def _running(hass, *, covers=((_AWNING, _AW),), state="cloudy", **kwargs):
    rec = await _prepare(hass)
    await _weather(hass, speed=2, gust=3, state=state)
    entry = _entry("a", covers=covers, weather_entity_id=_WEATHER, **kwargs)
    await _start(hass, rec, entry)
    return rec, entry


async def _lost_sensor_reported(hass, frozen, **kwargs):
    rec, entry = await _running(hass, **kwargs)
    await _sensor(hass, "unavailable", None)
    await _at(hass, frozen, 11, entry)
    assert _degraded(hass).translation_key == _PLAIN
    return rec, entry


async def _held_then_sensor_lost(hass, frozen):
    """The sensor triggers wind protection, then disappears; the weather stays calm."""
    rec, entry = await _running(hass)
    await _sensor(hass, 16)
    assert _retracted(rec)
    await _sensor(hass, "unavailable", None)
    return rec, entry


# ---------------------------------------------------------------------------
# Creation, delay and recovery
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("waited, reported", [(599.999, False), (600.0, True), (600.001, True)])
async def test_the_degraded_sensor_is_due_at_exactly_600_seconds(hass, waited, reported) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _sensor(hass, "unavailable", None)
        assert _degraded(hass) is None
        frozen.move_to(_NOON + timedelta(seconds=waited))
        await _refresh(hass, entry)
        assert (_degraded(hass) is not None) is reported


@pytest.mark.parametrize("state, unit", [
    ("unavailable", None), ("unknown", None), ("30", "furlongs/h"), ("nan", "m/s"), ("-3", "m/s"),
])
async def test_every_unusable_sensor_value_is_a_degraded_source(hass, state, unit) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _sensor(hass, state, unit)
        await _at(hass, frozen, 11, entry)
        issue = _degraded(hass)
    assert issue.active is True and issue.translation_key == _PLAIN
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False and issue.is_persistent is False
    assert issue.translation_placeholders == {"zone": "Zone a", "entities": _WIND}
    assert _issue(hass) is None and _missing(hass) is None
    assert rec.calls == []


async def test_a_lasting_degradation_is_raised_once(hass) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _sensor(hass, "unavailable", None)
        for minutes in (11, 16, 21, 60):
            await _at(hass, frozen, minutes, entry)
            await _sensor(hass, "unknown", None)
            await _sensor(hass, "unavailable", None)
        await hass.async_block_till_done()
    assert changes == ["create"]


async def test_the_returning_sensor_closes_the_issue_and_the_delay_starts_again(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_sensor_reported(hass, frozen)
        await _sensor(hass, 2)                                    # the state change alone
        assert _degraded(hass) is None
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 20, entry)
        assert _degraded(hass) is None
        await _at(hass, frozen, 22, entry)
        assert _degraded(hass) is not None


async def test_a_lost_weather_entity_alone_is_not_a_degraded_sensor(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        hass.states.async_set(_WEATHER, "unavailable")
        await hass.async_block_till_done()
        await _at(hass, frozen, 30, entry)
    assert _degraded(hass) is None and _issue(hass) is None


async def test_an_unusable_gust_sensor_counts_like_the_speed_sensor(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        entry.runtime_data.coordinator._wind_gust_sensor_id = "sensor.wt_gust"
        await _at(hass, frozen, 1, entry)
        await _at(hass, frozen, 12, entry)
        issue = _degraded(hass)
    assert issue.translation_key == _PLAIN
    assert issue.translation_placeholders["entities"] == "sensor.wt_gust"


# ---------------------------------------------------------------------------
# Holds the lost sensor keeps
# ---------------------------------------------------------------------------

async def test_a_hold_kept_only_by_the_lost_sensor_is_said_and_unchanged(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _held_then_sensor_lost(hass, frozen)
        await _at(hass, frozen, 11, entry)
        issue = _degraded(hass)
        assert issue.translation_key == _HOLD
        assert _diag(entry).wind_hold_active is True
        await _at(hass, frozen, 60, entry)
        assert _diag(entry).wind_hold_active is True and _retracted(rec)
        await _sensor(hass, 2)
        assert _degraded(hass) is None
        await _at(hass, frozen, 64, entry)
        assert _diag(entry).wind_hold_active is True              # its own release period
        await _at(hass, frozen, 72, entry)
        assert _diag(entry).wind_hold_active is False


async def test_the_wording_follows_the_evaluated_hold_and_keeps_the_identity(hass) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _weather(hass, speed=2, gust=16)                    # the other source sees the wind
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
        assert _degraded(hass).translation_key == _PLAIN          # not the sensor that keeps it
        assert _diag(entry).wind_hold_active is True
        before = _degraded(hass)
        await _weather(hass, speed=2, gust=3)                     # calm: now only the sensor does
        await _at(hass, frozen, 16, entry)
        after = _degraded(hass)
        await hass.async_block_till_done()
    assert after.translation_key == _HOLD
    assert after.created == before.created and after.active is True
    assert "remove" not in changes and changes.count("create") == 1


# ---------------------------------------------------------------------------
# An escalation of a dismissed warning is made visible, once
# ---------------------------------------------------------------------------

async def _dismissed_plain(hass, frozen):
    """The ordinary warning is open and dismissed while the other source keeps the hold."""
    rec, entry = await _running(hass)
    await _weather(hass, speed=2, gust=16)
    await _sensor(hass, "unavailable", None)
    await _at(hass, frozen, 11, entry)
    assert _degraded(hass).translation_key == _PLAIN
    ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
    assert _degraded(hass).dismissed_version is not None
    return rec, entry


async def _calm_down(hass, frozen, entry, minutes):
    await _weather(hass, speed=2, gust=3)
    await _at(hass, frozen, minutes, entry)


async def test_a_dismissed_ordinary_warning_resurfaces_when_it_escalates(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        before = _degraded(hass)
        await _calm_down(hass, frozen, entry, 16)
        issue = _degraded(hass)
        assert _diag(entry).wind_hold_active is True              # the hold itself is untouched
    assert issue.translation_key == _HOLD and issue.active is True
    assert issue.dismissed_version is None                        # visible again
    assert issue.created == before.created                        # same identity


async def test_an_undismissed_warning_is_never_touched_by_the_escalation(hass) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _weather(hass, speed=2, gust=16)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
        await _calm_down(hass, frozen, entry, 16)
        await hass.async_block_till_done()
    assert _degraded(hass).dismissed_version is None
    assert changes == ["create", "update"]                        # one rewording, nothing else


async def test_repeated_cycles_do_not_resurface_a_dismissed_warning_again(hass) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        await _calm_down(hass, frozen, entry, 16)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)        # the user dismisses it
        dismissed = _degraded(hass).dismissed_version
        count = len(changes)
        for minutes in (17, 21, 26, 40, 90):
            await _at(hass, frozen, minutes, entry)
            assert _degraded(hass).dismissed_version == dismissed
        await hass.async_block_till_done()
    assert len(changes) == count                                  # no registry change at all


async def test_a_dismissed_hold_warning_stays_dismissed_while_the_incident_lasts(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        await _calm_down(hass, frozen, entry, 16)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        dismissed = _degraded(hass).dismissed_version
        await _weather(hass, speed=2, gust=16)                    # the other source takes over again
        await _at(hass, frozen, 21, entry)
        assert _degraded(hass).translation_key == _PLAIN
        await _calm_down(hass, frozen, entry, 26)                 # and the sensor alone again
        issue = _degraded(hass)
    assert issue.translation_key == _HOLD and issue.dismissed_version == dismissed


async def test_a_reload_keeps_a_dismissed_hold_warning_dismissed(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        await _calm_down(hass, frozen, entry, 16)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        dismissed = _degraded(hass).dismissed_version
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await _at(hass, frozen, 17, entry)
        issue = _degraded(hass)
    assert issue.translation_key == _HOLD and issue.dismissed_version == dismissed


async def test_a_restart_does_not_resurface_a_dismissed_warning(hass, hass_storage) -> None:
    # The restored stub knows no wording, so nothing counts as an escalation: the dismissal is respected.
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        before = _degraded(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await _restart_issue_registry(hass, hass_storage, _DEGRADED)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await _calm_down(hass, frozen, entry, 12)
        await _at(hass, frozen, 23, entry)
        issue = _degraded(hass)
    assert issue.active is True and issue.dismissed_version == before.dismissed_version is not None


async def test_recovery_ends_the_incident_and_a_new_one_starts_visible(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _dismissed_plain(hass, frozen)
        await _calm_down(hass, frozen, entry, 16)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        await _sensor(hass, 2)                                    # the sensor is back
        assert _degraded(hass) is None
        await _weather(hass, speed=2, gust=16)
        await _sensor(hass, "unavailable", None)                  # a new incident
        await _at(hass, frozen, 30, entry)
        await _at(hass, frozen, 41, entry)
        issue = _degraded(hass)
        assert issue.translation_key == _PLAIN and issue.dismissed_version is None
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        await _calm_down(hass, frozen, entry, 46)                 # escalates again: visible again
        issue = _degraded(hass)
    assert issue.translation_key == _HOLD and issue.dismissed_version is None


async def test_an_escalation_nobody_had_dismissed_does_not_use_up_the_resurfacing(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        await _weather(hass, speed=2, gust=16)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, entry)
        await _calm_down(hass, frozen, entry, 16)                 # escalates, nothing was dismissed
        assert _degraded(hass).translation_key == _HOLD
        await _weather(hass, speed=2, gust=16)
        await _at(hass, frozen, 21, entry)
        assert _degraded(hass).translation_key == _PLAIN
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        await _calm_down(hass, frozen, entry, 26)
        issue = _degraded(hass)
    assert issue.translation_key == _HOLD and issue.dismissed_version is None


async def test_the_escalation_never_changes_the_hold_or_the_commands(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _dismissed_plain(hass, frozen)
        await _calm_down(hass, frozen, entry, 16)
        assert _diag(entry).wind_hold_active is True
        assert _retracted(rec)                                    # only ever the safe position


async def test_a_roller_shutter_zone_is_told_only_about_a_kept_storm_hold(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass, covers=((_SHUTTER, _RS),), state="lightning")
        assert _diag(entry).storm_hold_active is True
        await _sensor(hass, "unavailable", None)
        await _weather(hass, speed=2, gust=3)
        await _at(hass, frozen, 1, entry)
        await _at(hass, frozen, 9.9, entry)                       # the grace period applies here too
        assert _degraded(hass) is None
        await _at(hass, frozen, 12, entry)
        issue = _degraded(hass)
        assert issue.translation_key == _HOLD and _diag(entry).storm_hold_active is True
        assert _issue(hass) is None and _missing(hass) is None
        await _sensor(hass, 2)
        await _at(hass, frozen, 13, entry)
        assert _degraded(hass) is None


async def test_a_roller_shutter_zone_without_a_hold_gets_nothing(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass, covers=((_SHUTTER, _RS),))
        await _sensor(hass, "unavailable", None)
        for minutes in (1, 11, 60):
            await _at(hass, frozen, minutes, entry)
    assert _degraded(hass) is None and rec.calls == []


async def test_a_kept_storm_hold_without_active_control_is_not_reported(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass, covers=((_SHUTTER, _RS),), state="lightning")
        await _sensor(hass, "unavailable", None)
        await _weather(hass, speed=2, gust=3)
        await _at(hass, frozen, 12, entry)
        assert _degraded(hass) is not None
        await entry.runtime_data.coordinator.async_set_zone_active_control_enabled("z_a", False)
        await hass.async_block_till_done()
        await _at(hass, frozen, 13, entry)
        assert _diag(entry).storm_hold_active is True and _degraded(hass) is None
        await _at(hass, frozen, 40, entry)
        assert _degraded(hass) is None


async def test_a_shared_roller_shutter_with_a_kept_storm_hold_is_reported_once(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3, state="lightning")
        sender = _entry("a_sender", covers=((_SHUTTER, _RS),), weather_entity_id=_WEATHER)
        other = _entry("b_other", covers=((_SHUTTER, _RS),), weather_entity_id=_WEATHER)
        await _start(hass, rec, sender, other)
        await _sensor(hass, "unavailable", None)
        await _weather(hass, speed=2, gust=3)
        await _at(hass, frozen, 1, sender, other)
        await _at(hass, frozen, 12, sender, other)
        assert _diag(other).storm_hold_active is True
    assert _degraded(hass, "a_sender") is not None and _degraded(hass, "b_other") is None


# ---------------------------------------------------------------------------
# Precedence against the complete loss
# ---------------------------------------------------------------------------

async def test_a_complete_loss_replaces_the_degraded_issue_and_back(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_sensor_reported(hass, frozen)
        frozen.move_to(_NOON + timedelta(minutes=12))
        hass.states.async_set(_WEATHER, "unavailable")
        await hass.async_block_till_done()
        await _at(hass, frozen, 21, entry)
        assert _degraded(hass) is not None and _issue(hass) is None      # loss still pending
        await _at(hass, frozen, 22, entry)
        assert _degraded(hass) is None and _issue(hass) is not None      # never both
        await _weather(hass, speed=2, gust=3)
        assert _issue(hass) is None
        await _at(hass, frozen, 23, entry)
        assert _degraded(hass).translation_key == _PLAIN                 # sensor still gone


async def test_a_brief_loss_of_the_other_source_keeps_the_dismissal(hass) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_sensor_reported(hass, frozen)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        dismissed = _degraded(hass).dismissed_version
        hass.states.async_set(_WEATHER, "unavailable")
        await hass.async_block_till_done()
        await _at(hass, frozen, 14, entry)
        await _weather(hass, speed=2, gust=3)
        await _at(hass, frozen, 16, entry)
        issue = _degraded(hass)
        await hass.async_block_till_done()
    assert issue.dismissed_version == dismissed is not None
    assert "remove" not in changes


# ---------------------------------------------------------------------------
# Applicability, ownership, reload, restart, disable, removal
# ---------------------------------------------------------------------------

async def test_active_control_off_removes_the_degraded_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_sensor_reported(hass, frozen)
        await entry.runtime_data.coordinator.async_set_zone_active_control_enabled("z_a", False)
        await hass.async_block_till_done()
        await _at(hass, frozen, 12, entry)
        assert _degraded(hass) is None


async def test_a_shared_awning_has_one_degraded_issue(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3)
        sender = _entry("a_sender", weather_entity_id=_WEATHER)
        other = _entry("b_other", weather_entity_id=_WEATHER)
        await _start(hass, rec, sender, other)
        await _sensor(hass, "unavailable", None)
        await _at(hass, frozen, 11, sender, other)
    assert _degraded(hass, "a_sender") is not None and _degraded(hass, "b_other") is None


@pytest.mark.parametrize("held", [False, True])
async def test_a_reload_keeps_the_degraded_issue_and_its_wording(hass, held) -> None:
    changes = _record_changes(hass)
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        if held:
            _, entry = await _held_then_sensor_lost(hass, frozen)
            await _at(hass, frozen, 11, entry)
        else:
            _, entry = await _lost_sensor_reported(hass, frozen)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        issue = _degraded(hass)
    assert issue.active is True and issue.translation_key == (_HOLD if held else _PLAIN)
    assert changes == ["create"]                                  # no removal, no rewording


@pytest.mark.parametrize("held", [False, True])
async def test_a_restored_degraded_stub_waits_again_and_keeps_its_identity(
        hass, hass_storage, held) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        if held:
            _, entry = await _held_then_sensor_lost(hass, frozen)
            await _at(hass, frozen, 11, entry)
        else:
            _, entry = await _lost_sensor_reported(hass, frozen)
        ir.async_ignore_issue(hass, DOMAIN, _DEGRADED + "a", True)
        before = _degraded(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await _restart_issue_registry(hass, hass_storage, _DEGRADED)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for minutes in (11, 15, 20.99):
            await _at(hass, frozen, minutes, entry)
            stub = _degraded(hass)
            assert stub is not None and stub.active is False, minutes
        await _at(hass, frozen, 21, entry)
        issue = _degraded(hass)
    assert issue.active is True and issue.translation_key == (_HOLD if held else _PLAIN)
    assert issue.created == before.created
    assert issue.dismissed_version == before.dismissed_version is not None


@pytest.mark.parametrize("action", ["disable", "remove"])
async def test_disable_and_remove_take_the_degraded_issue_along(hass, action) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        _, entry = await _lost_sensor_reported(hass, frozen)
        if action == "disable":
            await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        else:
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert _degraded(hass) is None


# ---------------------------------------------------------------------------
# Failures never reach evaluation or safety
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("broken", ["whole_step", "create"])
async def test_a_failing_degraded_repair_never_blocks_safety(
        hass, monkeypatch, caplog, broken) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec, entry = await _running(hass)
        coordinator = entry.runtime_data.coordinator
        if broken == "whole_step":
            monkeypatch.setattr(coordinator_module, "async_sync_wind_degraded_issue", _boom)
        else:
            monkeypatch.setattr(ir, "async_create_issue", _boom)
        with caplog.at_level(logging.DEBUG, logger=coordinator_module.__name__):
            await _sensor(hass, "unavailable", None)              # listener path
            for minutes in (11, 16):
                await _at(hass, frozen, minutes, entry)           # cycle path
                await _sensor(hass, "unknown", None)
                await _sensor(hass, "unavailable", None)
            await _weather(hass, speed=2, gust=16)
            assert _retracted(rec)
            await _at(hass, frozen, 21, entry)
            assert coordinator.last_update_success is True
        warnings = [r for r in caplog.records
                    if r.levelno == logging.WARNING and "wind sensor repair" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info
