"""Real Home Assistant: the zone-local Manual Override and Presence option routes.

A zone that owns its settings (freshly created, converted from an older version, or enabled
again after having been disabled) gets the detection tolerance and the release choice on the
first Manual Override page, reaches all five choices and their detail pages, writes nothing
before the last page and runs what was chosen, also after a reload.  A zone that has not been
converted keeps the gate page.  The form texts are covered by tests/test_zone_option_texts.py.

The second part covers inputs of the zone and window pages (absence position, sun sector, cover
assignment) and what they and the weather entity do in the running zone.

Run with the rest of the real-HA suite (Linux, macOS or WSL)::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.smartshading as ss
from custom_components.smartshading.config_entry_data import (
    SmartShadingConfigEntryData,
    to_storage_dict,
)
from custom_components.smartshading.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_ZONE
from custom_components.smartshading.models.config import ConfigResolver
from custom_components.smartshading.models.cover_group import CoverGroup
from custom_components.smartshading.models.window import WindowConfig
from custom_components.smartshading.models.zone import ZoneConfig

_FIRST_PAGE = {
    "override_detection_tolerance", "override_release_choice", "override_allow_comfort_actions",
    "override_allow_protection_actions", "override_edit_timeouts",
}
_CHOICE_ORDER = ["duration", "fixed_time", "lifecycle", "next_decision", "manual"]

# release choice -> (detail page behind the first page, its input, stored and running strategy)
_CHOICES: dict[str, tuple[str | None, dict[str, Any], str]] = {
    "duration": ("override_duration",
                 {"override_duration_min": 33, "override_night_duration_min": 44}, "duration"),
    "fixed_time": ("override_fixed_time", {"override_fixed_until": "06:30"}, "fixed_time"),
    "lifecycle": (None, {}, "lifecycle"),
    "next_decision": ("override_decision",
                      {"override_decision_filter": "comfort"}, "first_comfort"),
    "manual": (None, {}, "manual"),
}

_OWN_POLICY = {
    "release_strategy": "first_protection", "fixed_until": "09:15:00", "duration_min": 71,
    "night_duration_min": 333, "allow_comfort_actions": True, "allow_protection_actions": False,
    "safety_timeout_enabled": False, "detection_tolerance": 9, "use_system_default": False,
}

_LANGUAGES = sorted(p.stem for p in (Path(ss.__file__).parent / "translations").glob("*.json"))


def _entry(minor: int, policy: dict | None = None, **extra: Any) -> MockConfigEntry:
    zone = ZoneConfig(id="zone_a", name="Zone A")
    window = WindowConfig(id="window_a", name="South", zone_id=zone.id, azimuth=180.0,
                          floor_level=0, cover_group_id="cg_a")
    group = CoverGroup(id="cg_a", window_id=window.id, cover_ids=["cover.test_a"])
    data = {**to_storage_dict(SmartShadingConfigEntryData(
        name="Zone A", use_home_location=False, zones=[zone], windows=[window],
        cover_groups=[group])), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE}
    if policy is not None:
        data["override_policy"] = copy.deepcopy(policy)
    return MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=minor, **extra)


async def _setup(hass, entry: MockConfigEntry) -> MockConfigEntry:
    hass.states.async_set("cover.test_a", "closed", {"current_position": 0})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return entry


async def _start_zone(hass, minor: int, policy: dict | None = None) -> MockConfigEntry:
    """minor=2 is what the config flow creates today; minor=1 is converted at start."""
    entry = await _setup(hass, _entry(minor, policy))
    assert entry.minor_version == 2
    return entry


async def _open(hass, *path: str) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init("a")
    for step in path:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step})
    return result


async def _override_page(hass) -> dict[str, Any]:
    result = await _open(hass, "advanced", "manual_override")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "manual_override"
    return result


def _fields(result) -> set[str]:
    return {str(key) for key in result["data_schema"].schema}


def _key(result, name: str):
    return next(key for key in result["data_schema"].schema if str(key) == name)


def _default(result, name: str):
    return _key(result, name).default()


async def _send(hass, result, user_input: dict[str, Any]) -> dict[str, Any]:
    return await hass.config_entries.options.async_configure(result["flow_id"], user_input)


def _first_page_input(choice: str, tolerance: int = 7, comfort: bool = False,
                      protection: bool = False, timeouts: bool = False) -> dict[str, Any]:
    return {
        "override_detection_tolerance": tolerance, "override_release_choice": choice,
        "override_allow_comfort_actions": comfort, "override_allow_protection_actions": protection,
        "override_edit_timeouts": timeouts,
    }


async def _finish(hass, result) -> None:
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()


def _running(entry) -> dict[str, Any]:
    c = entry.runtime_data.coordinator
    return {
        "strategy": c._override_release_strategy.value, "tolerance": c._override_detection_tolerance,
        "duration": c._override_duration_min, "night": c._override_night_duration_min,
        "safety_timeout": c._override_safety_timeout_enabled,
    }


@pytest.fixture
def writes(hass, monkeypatch):
    """Writes of entry DATA; Home Assistant itself also stores the unchanged options afterwards."""
    log: list[str] = []
    original = hass.config_entries.async_update_entry

    def spy(entry, **kwargs):
        if "data" in kwargs:
            log.append(entry.entry_id)
        return original(entry, **kwargs)

    monkeypatch.setattr(hass.config_entries, "async_update_entry", spy)
    return log


# --- routing ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("minor", [2, 1], ids=["fresh", "converted"])
async def test_the_first_page_holds_tolerance_and_release_choice(hass, minor) -> None:
    await _start_zone(hass, minor)
    result = await _override_page(hass)
    assert _fields(result) == _FIRST_PAGE
    assert [str(k) for k in result["data_schema"].schema][0] == "override_detection_tolerance"
    selector = result["data_schema"].schema[_key(result, "override_release_choice")]
    assert selector.config["options"] == _CHOICE_ORDER
    assert selector.config["translation_key"] == "override_release_choice"
    assert _default(result, "override_detection_tolerance") == 10
    assert _default(result, "override_release_choice") == "lifecycle"


async def test_a_zone_enabled_again_gets_the_same_first_page(hass) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler

    entry = await _setup(hass, _entry(1, disabled_by=ConfigEntryDisabler.USER))
    assert await hass.config_entries.async_set_disabled_by("a", None)
    await hass.async_block_till_done()
    if entry.minor_version != 2:                      # converted by the next start
        ss._prepare_zone_entries(hass)
        assert await hass.config_entries.async_reload("a")
        await hass.async_block_till_done()
    assert entry.minor_version == 2
    assert _fields(await _override_page(hass)) == _FIRST_PAGE


async def test_a_zone_that_is_not_converted_keeps_the_gate_page(hass, monkeypatch) -> None:
    monkeypatch.setattr(ss, "_migrate_zone_entry", lambda hass_, entry: False)
    entry = await _setup(hass, _entry(1, _OWN_POLICY))
    assert entry.minor_version == 1
    result = await _override_page(hass)
    assert _fields(result) == {"override_use_system_default", "override_detection_tolerance"}
    result = await _send(hass, result, {"override_use_system_default": False,
                                        "override_detection_tolerance": 8})
    assert result["step_id"] == "manual_override_custom"
    assert _fields(result) == _FIRST_PAGE - {"override_detection_tolerance"}
    await _finish(hass, await _send(hass, result, {
        "override_release_choice": "manual", "override_allow_comfort_actions": False,
        "override_allow_protection_actions": False, "override_edit_timeouts": False}))
    assert entry.data["override_policy"]["release_strategy"] == "manual"
    assert entry.data["override_policy"]["detection_tolerance"] == 8
    assert entry.minor_version == 1                   # saving options is not a conversion


async def test_a_zone_that_is_not_converted_can_still_defer(hass, monkeypatch) -> None:
    monkeypatch.setattr(ss, "_migrate_zone_entry", lambda hass_, entry: False)
    entry = await _setup(hass, _entry(1, _OWN_POLICY))
    result = await _override_page(hass)
    await _finish(hass, await _send(hass, result, {"override_use_system_default": True,
                                                   "override_detection_tolerance": 6}))
    assert entry.data["override_policy"] == {**_OWN_POLICY, "use_system_default": True,
                                             "detection_tolerance": 6}


@pytest.mark.parametrize("minor", [2, 1], ids=["fresh", "converted"])
async def test_the_presence_gate_of_a_zone_offers_its_own_settings_only(hass, minor) -> None:
    await _start_zone(hass, minor)
    presence = await _open(hass, "presence")
    assert "absence_delay_use_system_default" not in _fields(presence)
    presence = await _send(hass, presence, {"presence_entity_ids": [], "presence_policy": "any_home"})
    assert presence["step_id"] == "presence_custom" and _fields(presence) == {"absence_delay_min"}


# --- the five choices -------------------------------------------------------------------------------

@pytest.mark.parametrize("minor", [2, 1], ids=["fresh", "converted"])
@pytest.mark.parametrize("choice", list(_CHOICES))
async def test_every_release_choice_is_reachable_persisted_and_run(hass, writes, minor, choice) -> None:
    entry = await _start_zone(hass, minor)
    detail_step, detail_input, strategy = _CHOICES[choice]
    writes.clear()

    result = await _send(hass, await _override_page(hass),
                         _first_page_input(choice, comfort=True, protection=True))
    if detail_step is not None:
        assert result["step_id"] == detail_step and writes == []     # nothing saved yet
        result = await _send(hass, result, detail_input)
    await _finish(hass, result)

    assert writes == ["a"]                                           # exactly one save
    policy = entry.data["override_policy"]
    assert policy["release_strategy"] == strategy
    assert policy["use_system_default"] is False and policy["detection_tolerance"] == 7
    assert policy["allow_comfort_actions"] is True and policy["allow_protection_actions"] is True
    assert _running(entry)["strategy"] == strategy and _running(entry)["tolerance"] == 7
    stored = copy.deepcopy(dict(entry.data))
    assert await hass.config_entries.async_reload("a")
    await hass.async_block_till_done()
    ss._prepare_zone_entries(hass)                                   # what a restart runs
    assert dict(entry.data) == stored
    assert _running(entry)["strategy"] == strategy and _running(entry)["tolerance"] == 7


async def test_duration_stores_day_and_night(hass) -> None:
    entry = await _start_zone(hass, 2)
    result = await _send(hass, await _override_page(hass), _first_page_input("duration"))
    assert _fields(result) == {"override_duration_min", "override_night_duration_min"}
    await _finish(hass, await _send(hass, result, _CHOICES["duration"][1]))
    assert (_running(entry)["duration"], _running(entry)["night"]) == (33, 44)


@pytest.mark.parametrize(("filter_", "strategy"), [
    ("any", "first_any_decision"), ("comfort", "first_comfort"), ("protection", "first_protection")])
async def test_the_decision_filter_maps_to_the_stored_strategy(hass, filter_, strategy) -> None:
    entry = await _start_zone(hass, 2)
    result = await _send(hass, await _override_page(hass), _first_page_input("next_decision"))
    await _finish(hass, await _send(hass, result, {"override_decision_filter": filter_}))
    assert entry.data["override_policy"]["release_strategy"] == strategy
    result = await _override_page(hass)
    assert _default(result, "override_release_choice") == "next_decision"
    result = await _send(hass, result, _first_page_input("next_decision"))
    assert _default(result, "override_decision_filter") == filter_


@pytest.mark.parametrize("choice", ["lifecycle", "next_decision", "manual"])
async def test_the_optional_timeout_page(hass, writes, choice) -> None:
    entry = await _start_zone(hass, 2)
    writes.clear()
    result = await _send(hass, await _override_page(hass), _first_page_input(choice, timeouts=True))
    if choice == "next_decision":
        result = await _send(hass, result, {"override_decision_filter": "any"})
    assert result["step_id"] == "override_timeout" and writes == []
    await _finish(hass, await _send(hass, result, {
        "override_safety_timeout_enabled": False, "override_duration_min": 15,
        "override_night_duration_min": 25}))
    assert writes == ["a"]
    assert (_running(entry)["safety_timeout"], _running(entry)["duration"],
            _running(entry)["night"]) == (False, 15, 25)


@pytest.mark.parametrize("choice", ["duration", "fixed_time"])
async def test_choices_with_their_own_deadline_have_no_timeout_page(hass, choice) -> None:
    await _start_zone(hass, 2)
    result = await _send(hass, await _override_page(hass), _first_page_input(choice, timeouts=True))
    detail_step, detail_input, _ = _CHOICES[choice]
    assert result["step_id"] == detail_step
    await _finish(hass, await _send(hass, result, detail_input))


# --- prefill, unrelated values, invalid input, cancel -------------------------------------------------

async def test_the_page_is_prefilled_with_the_stored_policy(hass) -> None:
    await _start_zone(hass, 2, _OWN_POLICY)
    result = await _override_page(hass)
    assert {name: _default(result, name) for name in _FIRST_PAGE} == {
        "override_detection_tolerance": 9, "override_release_choice": "next_decision",
        "override_allow_comfort_actions": True, "override_allow_protection_actions": False,
        "override_edit_timeouts": False}


async def test_changing_the_strategy_keeps_the_values_its_pages_do_not_edit(hass) -> None:
    entry = await _start_zone(hass, 2, _OWN_POLICY)
    await _finish(hass, await _send(hass, await _override_page(hass),
                                    _first_page_input("manual", tolerance=9, comfort=True)))
    assert entry.data["override_policy"] == {**_OWN_POLICY, "release_strategy": "manual"}


@pytest.mark.parametrize("bad", [
    {"override_detection_tolerance": 0}, {"override_detection_tolerance": 100000},
    {"override_release_choice": "sometime"},
], ids=["tolerance-low", "tolerance-high", "choice"])
async def test_invalid_input_is_rejected_and_the_same_page_accepts_the_correction(hass, writes, bad) -> None:
    entry = await _start_zone(hass, 2, _OWN_POLICY)
    before = copy.deepcopy(dict(entry.data))
    writes.clear()
    result = await _override_page(hass)
    with pytest.raises(InvalidData):
        await _send(hass, result, {**_first_page_input("manual"), **bad})
    assert writes == [] and dict(entry.data) == before
    assert any(f["flow_id"] == result["flow_id"] and f["step_id"] == "manual_override"
               for f in hass.config_entries.options.async_progress())
    await _finish(hass, await _send(hass, result, _first_page_input("manual")))
    assert entry.data["override_policy"]["release_strategy"] == "manual"


async def test_an_empty_end_time_keeps_the_page_and_the_first_page_choices(hass, writes) -> None:
    entry = await _start_zone(hass, 2)
    writes.clear()
    result = await _send(hass, await _override_page(hass),
                         _first_page_input("fixed_time", tolerance=4, comfort=True))
    result = await _send(hass, result, {})
    assert result["step_id"] == "override_fixed_time"
    assert result["errors"] == {"base": "override_fixed_until_required"} and writes == []
    await _finish(hass, await _send(hass, result, {"override_fixed_until": "06:30"}))
    policy = entry.data["override_policy"]
    assert (policy["detection_tolerance"], policy["allow_comfort_actions"]) == (4, True)


@pytest.mark.parametrize("choice", ["lifecycle", "duration", "next_decision"])
async def test_leaving_before_the_last_page_changes_nothing(hass, writes, choice) -> None:
    entry = await _start_zone(hass, 2, _OWN_POLICY)
    before, running = copy.deepcopy(dict(entry.data)), _running(entry)
    writes.clear()
    result = await _override_page(hass)
    # lifecycle saves from the first page unless the optional timeout page is asked for
    result = await _send(hass, result, _first_page_input(
        choice, tolerance=3, timeouts=choice == "lifecycle"))
    assert result["type"] is FlowResultType.FORM and result["step_id"] != "manual_override"
    hass.config_entries.options.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert writes == [] and dict(entry.data) == before and _running(entry) == running
    result = await _override_page(hass)                      # a new run starts from what is stored
    assert _default(result, "override_detection_tolerance") == 9
    assert _default(result, "override_release_choice") == "next_decision"


# --- translations as Home Assistant resolves them ------------------------------------------------------

@pytest.mark.parametrize("language", _LANGUAGES)
async def test_home_assistant_resolves_every_text_of_the_first_page(hass, language) -> None:
    await _start_zone(hass, 2)
    result = await _override_page(hass)
    translations = await async_get_translations(hass, language, "options", [DOMAIN])
    source = json.loads((Path(ss.__file__).parent / "translations" / f"{language}.json")
                        .read_text(encoding="utf-8"))["options"]["step"]["manual_override"]
    prefix = f"component.{DOMAIN}.options.step.manual_override"
    assert translations[f"{prefix}.description"] == source["description"]
    for field in _fields(result):
        for block in ("data", "data_description"):
            assert translations[f"{prefix}.{block}.{field}"] == source[block][field], (field, block)
    selectors = await async_get_translations(hass, language, "selector", [DOMAIN])
    for choice in _CHOICE_ORDER:
        assert selectors[f"component.{DOMAIN}.selector.override_release_choice.options.{choice}"]


# --- inputs of the zone and window pages ----------------------------------------------------------------

def _suggested(result, name: str):
    return _key(result, name).description["suggested_value"]


async def _solar_page(hass) -> dict[str, Any]:
    result = await _open(hass, "windows", "edit_window")
    result = await _send(hass, result, {"window_id": "window_a"})
    result = await _send(hass, result, {"next_step_id": "edit_window_solar"})
    assert result["step_id"] == "edit_window_solar"
    return result


def _solar_input(enabled: bool, start: int, end: int) -> dict[str, Any]:
    return {"manual_sun_sector_enabled": enabled, "manual_sun_sector_start_deg": start,
            "manual_sun_sector_end_deg": end, "obstruction_1_enabled": False,
            "obstruction_2_enabled": False, "obstruction_3_enabled": False}


async def test_the_manual_sun_sector_can_be_switched_off(hass) -> None:
    entry = await _start_zone(hass, 2)
    await _finish(hass, await _send(hass, await _solar_page(hass), _solar_input(True, 100, 200)))
    window = entry.runtime_data.coordinator.windows["window_a"]
    assert (window.manual_sun_sector_start_deg, window.manual_sun_sector_end_deg) == (100.0, 200.0)

    result = await _solar_page(hass)
    assert _default(result, "manual_sun_sector_enabled") is True
    # the form still sends the two angles it shows
    await _finish(hass, await _send(hass, result, _solar_input(False, 100, 200)))
    window = entry.runtime_data.coordinator.windows["window_a"]
    assert window.manual_sun_sector_start_deg is None and window.manual_sun_sector_end_deg is None

    result = await _solar_page(hass)
    assert _default(result, "manual_sun_sector_enabled") is False
    assert _default(result, "manual_sun_sector_start_deg") == 120          # from the orientation again
    assert _default(result, "manual_sun_sector_end_deg") == 240


async def _add_window(hass, result, name: str, covers: list[str]) -> dict[str, Any]:
    result = await _send(hass, result, {
        "window_name": name, "floor_level": 0, "compass_direction": "south",
        "window_behavior_mode": "fully_automatic"})
    assert result["step_id"] == "add_window_cover_group"
    return await _send(hass, result, {
        "cover_entities": covers, "cover_hardware_type": "roller_shutter"})


@pytest.mark.parametrize("again", ["cover.test_b", "COVER.Test_B"])
async def test_a_cover_cannot_be_given_to_two_windows_added_together(hass, again) -> None:
    entry = await _start_zone(hass, 2)
    result = await _add_window(hass, await _open(hass, "windows", "add_window"), "B", ["cover.test_b"])
    assert result["step_id"] == "add_window_loop"
    result = await _send(hass, result, {"add_another_window": True})
    result = await _add_window(hass, result, "C", ["cover.test_c", again])
    assert result["step_id"] == "add_window_cover_group"
    assert result["errors"] == {"base": "cover_already_assigned"}
    result = await _send(hass, result, {                                   # the page takes the correction
        "cover_entities": ["cover.test_c"], "cover_hardware_type": "roller_shutter"})
    await _finish(hass, await _send(hass, result, {"add_another_window": False}))
    assert [g["cover_ids"] for g in entry.data["cover_groups"]] == [
        ["cover.test_a"], ["cover.test_b"], ["cover.test_c"]]


async def test_a_stored_double_assignment_still_loads_unchanged(hass) -> None:
    entry = _entry(2)
    data = copy.deepcopy(dict(entry.data))
    data["windows"].append({**data["windows"][0], "id": "window_b", "name": "B", "cover_group_id": "cg_b"})
    data["cover_groups"].append({**data["cover_groups"][0], "id": "cg_b", "window_id": "window_b"})
    entry = MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2)
    await _setup(hass, entry)
    assert set(entry.runtime_data.coordinator.windows) == {"window_a", "window_b"}
    assert entry.data["cover_groups"] == data["cover_groups"]


async def test_clearing_the_absence_position_of_a_zone_restores_the_default(hass) -> None:
    entry = _entry(2)
    data = copy.deepcopy(dict(entry.data))
    data["zones"][0]["absence_position"] = 55
    entry = await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))
    result = await _open(hass, "presence")
    assert _suggested(result, "absence_position") == 55
    # Home Assistant leaves an emptied optional field out of the input
    result = await _send(hass, result, {"presence_entity_ids": [], "presence_policy": "any_home"})
    await _finish(hass, await _send(hass, result, {"absence_delay_min": 30}))
    assert entry.data["zones"][0]["absence_position"] == 10
    assert next(iter(entry.runtime_data.coordinator.zones.values())).absence_position == 10
    assert _suggested(await _open(hass, "presence"), "absence_position") == 10


async def test_a_zone_without_a_stored_absence_position_shows_the_driven_one(hass) -> None:
    """Shown, driven and stored by saving the unchanged page: the same position."""
    data = copy.deepcopy(dict(_entry(2).data))
    data["zones"][0]["absence_position"] = None
    entry = await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))

    def driven() -> int:
        coordinator = entry.runtime_data.coordinator
        zone = next(iter(coordinator.zones.values()))
        window = next(iter(coordinator.windows.values()))
        return ConfigResolver.resolve(
            window, zone, coordinator.global_defaults, "absence_position")

    before = driven()
    result = await _open(hass, "presence")
    assert _suggested(result, "absence_position") == before == 30
    result = await _send(hass, result, {
        "presence_entity_ids": [], "presence_policy": "any_home", "absence_position": before})
    await _finish(hass, await _send(hass, result, {"absence_delay_min": 30}))
    assert driven() == before


# --- what the inputs do in the running zone ---------------------------------------------------------------

SHADE_HA = 50


async def _boot_sun(zones, sector=None, **extra):
    from dataclasses import replace

    zones.zone_extra["ea"] = extra
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, SHADE_HA, None)])
    coordinator = h.coord("ea")
    if sector is not None:
        coordinator.windows["wa"] = replace(
            coordinator.windows["wa"], manual_sun_sector_start_deg=sector[0],
            manual_sun_sector_end_deg=sector[1])
    return h


async def _sun_at(h, azimuth: float, elevation: float) -> list[tuple[str, int]]:
    h.sun_up()
    h.hass.states.async_set("sun.sun", "above_horizon", {
        **h.hass.states.get("sun.sun").attributes, "azimuth": azimuth, "elevation": elevation})
    await h.drive(h.refresh())
    return [c[1:] for c in h.clock.calls()]


@pytest.mark.parametrize(("azimuth", "elevation"), [(115.0, 40.0), (100.0, 20.0), (250.0, 40.0)])
async def test_a_wider_manual_sun_sector_shades_in_the_added_range(zones, azimuth, elevation) -> None:
    h = await _boot_sun(zones, (80.0, 280.0))
    assert await _sun_at(h, azimuth, elevation) == [("cover.a1", SHADE_HA)]


@pytest.mark.parametrize(("sector", "azimuth"), [
    (None, 115.0),                   # automatic sector: 120 to 240 degrees
    ((80.0, 280.0), 70.0),           # outside of the wider sector
    ((150.0, 210.0), 130.0),         # a narrower one still limits
    ((60.0, 300.0), 85.0),           # inside, but behind the plane of the window
])
async def test_the_sun_outside_of_the_sector_or_behind_the_window_does_not_shade(
        zones, sector, azimuth) -> None:
    h = await _boot_sun(zones, sector)
    assert await _sun_at(h, azimuth, 40.0) == []


@pytest.mark.parametrize(("value", "unit", "shaded"), [
    (68.0, "°F", False), (86.0, "°F", True), (20.0, "°C", False), (30.0, "°C", True),
    (30.0, None, True)])
async def test_the_unit_of_the_weather_entity_decides_on_heat_protection(
        zones, value, unit, shaded) -> None:
    from dataclasses import replace

    zones.hass.states.async_set("sensor.solar_test", "139")    # too little for shading by sun alone
    h = await _boot_sun(zones, comfort_off=True, solar_sensor="sensor.solar_test")
    coordinator = h.coord("ea")
    coordinator._weather_entity_id = "weather.test"
    coordinator._comfort_config = replace(coordinator._comfort_config, heat_protection_enabled=True)
    h.hass.states.async_set("weather.test", "sunny", {
        "temperature": value, **({"temperature_unit": unit} if unit else {})})
    assert await _sun_at(h, 180.0, 60.0) == ([("cover.a1", SHADE_HA)] if shaded else [])


# --- covers without a position command, as real Home Assistant cover entities ------------------------------

async def _real_cover(hass, features: int):
    """One real cover entity of the cover component; it records what reaches its motor."""
    from homeassistant.components.cover import CoverEntity, CoverEntityFeature
    from pytest_homeassistant_custom_component.common import setup_test_component_platform

    class _Cover(CoverEntity):
        _attr_name = "Real"
        _attr_should_poll = False
        _attr_supported_features = CoverEntityFeature(features)
        _attr_is_closed = False

        def __init__(self) -> None:
            self.motor: list[Any] = []

        async def async_set_cover_position(self, **kwargs: Any) -> None:
            self.motor.append(kwargs["position"])

        async def async_open_cover(self, **kwargs: Any) -> None:
            self.motor.append("open")

        async def async_close_cover(self, **kwargs: Any) -> None:
            self.motor.append("close")

    cover = _Cover()
    setup_test_component_platform(hass, "cover", [cover])
    assert await async_setup_component(hass, "cover", {"cover": {"platform": "test"}})
    await hass.async_block_till_done()
    return cover


@pytest.mark.parametrize(("features", "moves"), [(11, False), (15, True)])
async def test_only_a_command_the_cover_can_carry_out_is_reported_as_sent(hass, features, moves) -> None:
    from custom_components.smartshading.models.cover_group import CoverHardwareType
    from custom_components.smartshading.models.zone_execution_config import ZoneExecutionConfig

    cover = await _real_cover(hass, features)
    zone = ZoneConfig(id="zone_a", name="Zone A", execution=ZoneExecutionConfig(
        learning_enabled=False, active_control_enabled=True))
    window = WindowConfig(id="window_a", name="South", zone_id=zone.id, azimuth=180.0,
                          floor_level=0, cover_group_id="cg_a")
    group = CoverGroup(id="cg_a", window_id=window.id, cover_ids=[cover.entity_id],
                       hardware_type=CoverHardwareType.AWNING)
    hass.states.async_set("binary_sensor.rain", "on")
    entry = MockConfigEntry(domain=DOMAIN, entry_id="a", minor_version=2, data={
        **to_storage_dict(SmartShadingConfigEntryData(
            name="Zone A", use_home_location=False, zones=[zone], windows=[window],
            cover_groups=[group], rain_sensor_id="binary_sensor.rain")),
        CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    diagnostics = entry.runtime_data.coordinator.data.execution_diagnostics["window_a"]
    assert bool(cover.motor) is moves
    assert diagnostics.is_safety and diagnostics.service_call_sent is moves


# --- choosing covers without a position command ------------------------------------------------------------

def _cover_state(hass, cover: str, state: str = "open", features: int = 11) -> None:
    hass.states.async_set(cover, state, {"supported_features": features})


async def test_a_new_window_does_not_accept_a_cover_without_a_position_command(hass) -> None:
    entry = await _start_zone(hass, 2)
    _cover_state(hass, "cover.test_b")
    result = await _add_window(hass, await _open(hass, "windows", "add_window"), "B", ["cover.test_b"])
    assert result["step_id"] == "add_window_cover_group"
    assert result["errors"] == {"base": "cover_no_position_command"}
    _cover_state(hass, "cover.test_c", features=15)
    result = await _send(hass, result, {
        "cover_entities": ["cover.test_c"], "cover_hardware_type": "roller_shutter"})
    await _finish(hass, await _send(hass, result, {"add_another_window": False}))
    assert [g["cover_ids"] for g in entry.data["cover_groups"]] == [["cover.test_a"], ["cover.test_c"]]


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_a_cover_that_cannot_be_judged_is_accepted(hass, state) -> None:
    await _start_zone(hass, 2)
    _cover_state(hass, "cover.test_b", state)
    result = await _add_window(hass, await _open(hass, "windows", "add_window"), "B", ["cover.test_b"])
    assert result["step_id"] == "add_window_loop"


async def test_a_stored_cover_without_a_position_command_is_kept(hass) -> None:
    entry = await _start_zone(hass, 2)
    _cover_state(hass, "cover.test_a")
    _cover_state(hass, "cover.test_b")
    await hass.config_entries.async_reload("a")
    await hass.async_block_till_done()
    assert set(entry.runtime_data.coordinator.windows) == {"window_a"}

    async def page():
        result = await _open(hass, "windows", "edit_window")
        result = await _send(hass, result, {"window_id": "window_a"})
        return await _send(hass, result, {"next_step_id": "edit_window_basics"})

    def values(covers):
        return {"window_name": "Renamed", "floor_level": 0, "compass_direction": "south",
                "cover_entities": covers, "cover_hardware_type": "roller_shutter"}

    result = await _send(hass, await page(), values(["cover.test_a", "cover.test_b"]))
    assert result["errors"] == {"base": "cover_no_position_command"}
    await _finish(hass, await _send(hass, result, values(["cover.test_a"])))
    assert entry.data["windows"][0]["name"] == "Renamed"
    assert entry.data["cover_groups"][0]["cover_ids"] == ["cover.test_a"]


# --- what learning keeps when the settings change ----------------------------------------------------------

LEVELS = ("light", "normal", "strong")
NEW_HA = 70
WINDOW = "window_a"


def _learned_experiment(level: str, number: int, configured_ha: int = SHADE_HA):
    from datetime import datetime, timedelta, timezone

    from custom_components.smartshading.models.bounded_experiment import (
        EVAL_IMPROVED,
        BoundedExperiment,
        ExperimentEvaluation,
    )

    day = datetime(2026, 8, 1, 12, tzinfo=timezone.utc) + timedelta(days=number)
    return BoundedExperiment(
        experiment_id=f"exp-{level}-{configured_ha}-{number}", source_shadow_id="s", window_id=WINDOW,
        zone_id="z_a", intensity_level=level, context_family="any", created_at=day, updated_at=day,
        completed_at=day, config_generation=1, status="completed",
        baseline_parameter_target_ha=configured_ha,
        experiment_parameter_target_ha=configured_ha - 5,
        expected_final_candidate_target_ha=configured_ha - 5, cumulative_delta_from_config_ha=5,
        evaluation=ExperimentEvaluation(
            experiment_outcome_available=True, decision=EVAL_IMPROVED, confidence=0.9,
            reliability=0.9))


def _adopt(coordinator, configured_ha: int = SHADE_HA) -> None:
    """An adopted adjustment of -5 for every level, with the experiments it rests on."""
    from custom_components.smartshading.models.persistent_adoption import PersistentTargetAdoption

    for level in LEVELS:
        experiments = [_learned_experiment(level, n, configured_ha) for n in range(3)]
        coordinator._experiment_history.extend(experiments)
        ids = tuple(e.experiment_id for e in experiments)
        for e in experiments:
            coordinator._consumed_ledger.record("position", e.experiment_id, e.created_at)
        coordinator._adoptions_active[(WINDOW, level)] = PersistentTargetAdoption(
            adoption_id=f"adoption-{level}", window_id=WINDOW, zone_id="z_a", intensity_level=level,
            context_family="any", configured_target_ha=configured_ha, adopted_delta_ha=-5,
            effective_target_ha=configured_ha - 5, source_experiment_ids=ids,
            consumed_experiment_ids=ids, created_at=experiments[-1].created_at,
            updated_at=experiments[-1].created_at, activated_at=experiments[-1].created_at,
            config_generation=coordinator._thermal_config_generation("z_a"), status="monitoring")


def _prefer(coordinator, position_ha: int = 20) -> None:
    """A position learned from movements by hand, for every level."""
    from datetime import datetime, timezone

    for level in LEVELS:
        for _ in range(3):
            coordinator._target_position_adapter.record_override_signal(
                window_id=WINDOW, overridden_state_str=f"{level}_shade",
                override_position_internal=100 - position_ha, overridden_position_internal=50,
                duration_min=180, now=datetime.now(timezone.utc))


def _adopted(coordinator) -> set[str]:
    return {level for _window, level in coordinator._adoptions_active}


def _preferred(coordinator) -> set[str]:
    learned = coordinator._target_position_adapter._windows.get(WINDOW)
    return {level for level in LEVELS if learned and learned.get_intensity(level).sample_count}


@pytest.fixture
async def learned(zones, monkeypatch):
    """A running zone "a" with Learning Mode and Active Control on, shading at 50 %."""
    from custom_components.smartshading import coordinator as cm

    monkeypatch.setattr(
        cm.SmartShadingCoordinator, "_adoption_context_compatible", lambda *_a, **_k: True)
    return await zones.boot([("a", {WINDOW: ["cover.test_a"]}, SHADE_HA, None)], learning=("a",))


async def _cycle(h):
    await h.drive(h.refresh())
    return h.coord("a")


async def _shaded_at(h) -> int:
    """The position the cover is really sent to once the sun shines on the window."""
    from dataclasses import replace

    coordinator = await _cycle(h)
    h.sun_up()
    coordinator._adaptive_profiles[WINDOW] = replace(
        coordinator._adaptive_profiles.get(WINDOW, _neutral_profile()), confidence_level="high")
    await _cycle(h)
    return h.clock.calls()[-1][2]


def _neutral_profile():
    from custom_components.smartshading import coordinator as cm

    return cm._NEUTRAL_ADAPTIVE_PROFILE


async def _set_zone_positions(hass, light: int, normal: int, strong: int) -> None:
    result = await _open(hass, "behavior")
    await _finish(hass, await _send(hass, result, {
        "light_shade_position": light, "normal_shade_position": normal,
        "strong_shade_position": strong}))


async def _window_page(hass, page: str) -> dict[str, Any]:
    result = await _open(hass, "windows", "edit_window")
    result = await _send(hass, result, {"window_id": WINDOW})
    return await _send(hass, result, {"next_step_id": page})


async def _set_window_positions(hass, **positions: int) -> None:
    result = await _window_page(hass, "edit_window_shading")
    await _finish(hass, await _send(hass, result, {
        "window_behavior_mode": "fully_automatic",
        **{f"{level}_shade_position": value for level, value in positions.items()}}))


async def _set_basics(hass, direction: str = "south", cover: str = "cover.test_a") -> None:
    result = await _window_page(hass, "edit_window_basics")
    await _finish(hass, await _send(hass, result, {
        "window_name": WINDOW, "floor_level": 0, "compass_direction": direction,
        "cover_entities": [cover], "cover_hardware_type": "awning"}))


async def _change_all(hass, page: str) -> None:
    if page == "zone":
        await _set_zone_positions(hass, NEW_HA, NEW_HA, NEW_HA)
    else:
        await _set_window_positions(hass, light=NEW_HA, normal=NEW_HA, strong=NEW_HA)


@pytest.mark.parametrize("page", ["zone", "window"])
@pytest.mark.parametrize("learn", [_adopt, _prefer])
async def test_a_changed_position_replaces_what_was_learned_for_it(learned, page, learn) -> None:
    h = learned
    learn(await _cycle(h))
    await _cycle(h)
    await _change_all(h.hass, page)
    assert await _shaded_at(h) == NEW_HA
    coordinator = h.coord("a")
    assert _adopted(coordinator) == _preferred(coordinator) == set()
    if learn is _adopt:                                       # the history stays
        assert {a.status for a in coordinator._adoption_history} == {"invalidated"}
        assert len(coordinator._adoption_history) == 3
        assert len(coordinator._experiment_history) == 9


@pytest.mark.parametrize(("learn", "position"), [(_adopt, 45), (_prefer, 25)])
async def test_saving_unchanged_settings_keeps_what_was_learned(learned, learn, position) -> None:
    h = learned
    learn(await _cycle(h))
    await _cycle(h)
    learned_levels = (_adopted(h.coord("a")), _preferred(h.coord("a")))
    await _set_zone_positions(h.hass, SHADE_HA, SHADE_HA, SHADE_HA)
    await _cycle(h)
    await _set_window_positions(h.hass)                       # every field left empty
    await _cycle(h)
    await _set_basics(h.hass)
    await _cycle(h)
    # the window now has its own positions, but the same ones
    await _set_window_positions(h.hass, light=SHADE_HA, normal=SHADE_HA, strong=SHADE_HA)
    await _cycle(h)
    await _set_zone_positions(h.hass, 90, 80, 75)             # no longer used by this window
    assert await _shaded_at(h) == position
    assert (_adopted(h.coord("a")), _preferred(h.coord("a"))) == learned_levels


@pytest.mark.parametrize("page", ["zone", "window"])
async def test_only_the_changed_level_is_reset(learned, page) -> None:
    h = learned
    coordinator = await _cycle(h)
    _adopt(coordinator)
    _prefer(coordinator)
    await _cycle(h)
    if page == "zone":
        await _set_zone_positions(h.hass, NEW_HA, SHADE_HA, SHADE_HA)
    else:
        await _set_window_positions(h.hass, light=NEW_HA)
    await _shaded_at(h)
    assert _adopted(h.coord("a")) == _preferred(h.coord("a")) == {"normal", "strong"}


@pytest.mark.parametrize("change", [{"direction": "southwest"}, {"cover": "cover.test_new"}])
async def test_a_new_orientation_or_cover_ends_the_adopted_adjustment(learned, change) -> None:
    h = learned
    _adopt(await _cycle(h))
    await _cycle(h)
    h.hass.states.async_set("cover.test_new", "open", {"supported_features": 15, "current_position": 100})
    await _set_basics(h.hass, **change)
    await _shaded_at(h)
    coordinator = h.coord("a")
    assert _adopted(coordinator) == set()
    # what was tried before the change does not count towards a new adjustment
    assert {e.experiment_id for e in coordinator._experiment_history} <= (
        coordinator._adoption_consumed_ids((WINDOW, "normal")))


async def test_a_renamed_cover_keeps_the_adopted_adjustment(learned) -> None:
    from homeassistant.helpers import entity_registry as er

    h = learned
    registry = er.async_get(h.hass)
    registered = registry.async_get_or_create("cover", "test", "u1", suggested_object_id="registered")
    h.hass.states.async_set(
        registered.entity_id, "open", {"supported_features": 15, "current_position": 100})
    await _set_basics(h.hass, cover=registered.entity_id)
    _adopt(await _cycle(h))
    await _cycle(h)
    registry.async_update_entity(registered.entity_id, new_entity_id="cover.renamed")
    h.hass.states.async_set(
        "cover.renamed", "open", {"supported_features": 15, "current_position": 100})
    await h.hass.async_block_till_done()
    assert await h.hass.config_entries.async_reload("a")
    assert h.entries["a"].data["cover_groups"][0]["cover_ids"] == ["cover.renamed"]
    await _cycle(h)
    assert _adopted(h.coord("a")) == set(LEVELS)


async def _restart_with_v1_2_0_data(h, hass_storage) -> None:
    """Store the learned data, take out what v1.2.0 did not write, start again."""
    assert await h.hass.config_entries.async_unload("a")
    stored = hass_storage["smartshading_learning_a"]["data"]
    for window in stored["target_adaptations"].values():
        for level in window.values():
            level.pop("configured_ha", None)
    for window in stored["config_snapshot"]["windows"].values():
        window.pop("cover_ids", None)
        window.pop("cover_registry_ids", None)
    assert await h.hass.config_entries.async_setup("a")


async def test_the_update_keeps_what_was_learned_and_later_changes_reset_it(
        learned, hass_storage) -> None:
    h = learned
    coordinator = await _cycle(h)
    _adopt(coordinator)
    _prefer(coordinator)
    await _cycle(h)
    await _restart_with_v1_2_0_data(h, hass_storage)
    coordinator = await _cycle(h)
    assert _adopted(coordinator) == _preferred(coordinator) == set(LEVELS)
    await _change_all(h.hass, "zone")
    assert await _shaded_at(h) == NEW_HA
    assert _adopted(h.coord("a")) == _preferred(h.coord("a")) == set()


async def test_the_update_drops_an_adjustment_of_a_position_changed_earlier(
        learned, hass_storage) -> None:
    h = learned
    _adopt(await _cycle(h), configured_ha=30)                 # changed from 30 to 50 in v1.2.0
    await _restart_with_v1_2_0_data(h, hass_storage)
    assert await _shaded_at(h) == SHADE_HA
    assert _adopted(h.coord("a")) == set()


@pytest.mark.parametrize(("old_ha", "adopted"), [(SHADE_HA, {"normal"}), (30, set())])
async def test_only_experiments_at_the_current_position_lead_to_an_adjustment(
        learned, monkeypatch, old_ha, adopted) -> None:
    from types import SimpleNamespace

    from custom_components.smartshading import coordinator as cm

    h = learned
    coordinator = await _cycle(h)
    monkeypatch.setattr(
        cm, "evaluate_adoption_eligibility", lambda _inp: SimpleNamespace(eligible=True))
    coordinator._experiment_history.extend([
        _learned_experiment("normal", 0, old_ha), _learned_experiment("normal", 1, old_ha),
        _learned_experiment("normal", 2)])
    coordinator._maybe_adopt(WINDOW, "normal", "z_a", cm.dt_util.utcnow())
    assert _adopted(coordinator) == adopted


# --- obstruction zones: a zone needs both angles ------------------------------------------------

def _zone_input(number: int = 1, enabled: bool = True, **values: int) -> dict[str, Any]:
    return {**_solar_input(False, 120, 240), f"obstruction_{number}_enabled": enabled,
            **{f"obstruction_{number}_{key}": value for key, value in values.items()}}


@pytest.mark.parametrize("number", [1, 2, 3])
@pytest.mark.parametrize(("enabled", "values"), [
    (True, {"azimuth_start_deg": 100}),
    (True, {"azimuth_end_deg": 140}),
    (True, {"block_until_elevation_deg": 18}),
    (True, {}),
    (False, {"azimuth_start_deg": 100}),
])
async def test_an_incomplete_obstruction_zone_is_rejected(hass, writes, number, enabled, values) -> None:
    await _start_zone(hass, 2)
    writes.clear()
    result = await _send(hass, await _solar_page(hass), _zone_input(number, enabled, **values))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "edit_window_solar"
    assert result["errors"] == {"base": "obstruction_azimuth_required"}
    assert writes == []
    # what was typed is still there
    assert _default(result, f"obstruction_{number}_enabled") is enabled
    for key in ("azimuth_start_deg", "azimuth_end_deg", "block_until_elevation_deg"):
        assert _suggested(result, f"obstruction_{number}_{key}") == values.get(key)


async def test_the_rejected_page_takes_the_completed_zone(hass) -> None:
    entry = await _start_zone(hass, 2)
    result = await _send(hass, await _solar_page(hass), {
        **_zone_input(azimuth_start_deg=100), "manual_sun_sector_enabled": True,
        "manual_sun_sector_start_deg": 130, "manual_sun_sector_end_deg": 220})
    assert _default(result, "manual_sun_sector_enabled") is True
    assert _default(result, "manual_sun_sector_start_deg") == 130
    assert _default(result, "manual_sun_sector_end_deg") == 220
    await _finish(hass, await _send(
        hass, result, _zone_input(azimuth_start_deg=100, azimuth_end_deg=0)))
    zone, = entry.runtime_data.coordinator.windows["window_a"].obstruction_zones
    assert (zone.azimuth_start_deg, zone.azimuth_end_deg, zone.enabled) == (100.0, 0.0, True)


async def test_a_zone_stored_with_a_missing_end_shows_0_and_can_be_corrected_or_removed(hass) -> None:
    """Earlier versions stored 0 for an angle left empty, which cannot be told from an entered 0."""
    data = copy.deepcopy(dict(_entry(2).data))
    data["windows"][0]["obstruction_zones"] = [{
        "azimuth_start_deg": 100.0, "azimuth_end_deg": 0.0, "block_from_elevation_deg": None,
        "block_until_elevation_deg": None, "enabled": True}]
    entry = await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))
    result = await _solar_page(hass)
    assert _suggested(result, "obstruction_1_azimuth_start_deg") == 100
    assert _suggested(result, "obstruction_1_azimuth_end_deg") == 0
    await _finish(hass, await _send(
        hass, result, _zone_input(azimuth_start_deg=100, azimuth_end_deg=140)))
    zone, = entry.runtime_data.coordinator.windows["window_a"].obstruction_zones
    assert zone.azimuth_end_deg == 140.0
    await _finish(hass, await _send(hass, await _solar_page(hass), _solar_input(False, 120, 240)))
    assert entry.runtime_data.coordinator.windows["window_a"].obstruction_zones == []


# --- schedule pages: stored times that are empty or unreadable ----------------------------------

_TIME_KEYS = [f"{day}{phase}_fixed_time" for day in ("", "weekday_", "weekend_")
              for phase in ("night", "morning")]


async def _start_with_times(hass, value, **schedule) -> MockConfigEntry:
    data = copy.deepcopy(dict(_entry(2).data))
    data["lifecycle_config"].update({key: value for key in _TIME_KEYS}, **schedule)
    return await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))


async def _through_the_schedule(hass, trigger: str, mode: str) -> dict[str, str]:
    """Save every schedule page as it is shown.  Returns the times the pages showed."""
    result = await _send(hass, await _open(hass, "lifecycle"), {
        "night_trigger": trigger, "morning_trigger": trigger, "schedule_mode": mode})
    shown: dict[str, str] = {}
    while result["type"] is FlowResultType.FORM:
        page = {str(key): key.default() for key in result["data_schema"].schema}
        shown.update({key: value for key, value in page.items() if key.endswith("_time")})
        result = await _send(hass, result, page)
    await _finish(hass, result)
    return shown


@pytest.mark.parametrize("trigger", ["both", "sun_elevation"])
@pytest.mark.parametrize("mode", ["same_every_day", "weekday_weekend"])
@pytest.mark.parametrize("value", [None, "", "25:99", 7])
async def test_unusable_stored_times_are_replaced_by_the_defaults(hass, value, mode, trigger) -> None:
    entry = await _start_with_times(hass, value)
    shown = await _through_the_schedule(hass, trigger, mode)
    expected = (
        {"night_fixed_time": "22:00:00", "morning_fixed_time": "06:30:00"}
        if mode == "same_every_day" else
        {"weekday_night_fixed_time": "22:00:00", "weekday_morning_fixed_time": "06:30:00",
         "weekend_night_fixed_time": "23:00:00", "weekend_morning_fixed_time": "08:30:00"})
    stored = entry.data["lifecycle_config"]
    assert {key: stored[key] for key in expected} == expected
    assert sorted(shown.values()) == (sorted(expected.values()) if trigger == "both" else [])


async def test_an_entry_without_times_can_save_the_schedule_after_adding_a_window(hass) -> None:
    """The way such an entry gets empty times."""
    data = copy.deepcopy(dict(_entry(2).data))
    for key in _TIME_KEYS:
        data["lifecycle_config"].pop(key, None)
    entry = await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))
    result = await _add_window(hass, await _open(hass, "windows", "add_window"), "B", ["cover.test_b"])
    await _finish(hass, await _send(hass, result, {"add_another_window": False}))
    assert entry.data["lifecycle_config"]["night_fixed_time"] is None
    await _through_the_schedule(hass, "both", "same_every_day")
    assert entry.data["lifecycle_config"]["night_fixed_time"] == "22:00:00"


async def test_the_weekday_times_start_from_a_usable_shared_time(hass) -> None:
    entry = await _start_with_times(hass, "25:99", night_fixed_time="21:15:00")
    shown = await _through_the_schedule(hass, "both", "weekday_weekend")
    assert "21:15:00" in shown.values()
    assert entry.data["lifecycle_config"]["weekday_night_fixed_time"] == "21:15:00"


# --- comfort page: the temperature sensor field of older entries --------------------------------

_COMFORT = {"heat_protection_enabled": True, "glare_protection_enabled": True,
            "solar_gain_enabled": True}


async def _start_with_old_sensor(hass, ids: list[str] | None) -> MockConfigEntry:
    data = copy.deepcopy(dict(_entry(2).data))
    data["indoor_temperature_sensor_id"] = "sensor.old"
    data.pop("indoor_temperature_sensor_ids", None)
    if ids is not None:
        data["indoor_temperature_sensor_ids"] = ids
    return await _setup(hass, MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2))


def _used_sensors(entry) -> list[str]:
    return entry.runtime_data.coordinator._indoor_temperature_sensor_ids


@pytest.mark.parametrize("ids", [None, ["sensor.old"]], ids=["old_field_only", "both_fields"])
async def test_a_removed_old_temperature_sensor_stays_removed(hass, ids) -> None:
    entry = await _start_with_old_sensor(hass, ids)
    result = await _open(hass, "comfort")
    assert _default(result, "indoor_temperature_sensor_ids") == _used_sensors(entry) == ["sensor.old"]
    await _finish(hass, await _send(hass, result, {**_COMFORT, "indoor_temperature_sensor_ids": []}))
    assert _used_sensors(entry) == []

    result = await _open(hass, "comfort")
    assert _default(result, "indoor_temperature_sensor_ids") == []
    await _finish(hass, await _send(hass, result, _COMFORT))               # saved as it is shown
    assert _used_sensors(entry) == []


async def test_a_sensor_removed_before_the_update_is_not_shown_again(hass) -> None:
    entry = await _start_with_old_sensor(hass, [])
    assert _used_sensors(entry) == []
    assert _default(await _open(hass, "comfort"), "indoor_temperature_sensor_ids") == []


async def test_an_old_temperature_sensor_survives_saving_the_page(hass) -> None:
    entry = await _start_with_old_sensor(hass, None)
    await _finish(hass, await _send(hass, await _open(hass, "comfort"), _COMFORT))
    assert _used_sensors(entry) == ["sensor.old"]


# --- a removed window leaves nothing behind -----------------------------------------------------

def _two_windows(**extra: Any) -> MockConfigEntry:
    data = copy.deepcopy(dict(_entry(2).data))
    data["windows"].append({**data["windows"][0], "id": "window_b", "name": "B", "cover_group_id": "cg_b"})
    data["cover_groups"].append({**data["cover_groups"][0], "id": "cg_b", "window_id": "window_b",
                                 "cover_ids": ["cover.test_b"]})
    return MockConfigEntry(domain=DOMAIN, data=data, entry_id="a", minor_version=2, **extra)


def _registered(hass) -> set[str]:
    from homeassistant.helpers import entity_registry as er

    return {row.unique_id for row in er.async_entries_for_config_entry(er.async_get(hass), "a")}


def _learn_by_hand(coordinator, window_id: str) -> None:
    from datetime import datetime, timezone

    for _ in range(3):
        coordinator._target_position_adapter.record_override_signal(
            window_id=window_id, overridden_state_str="normal_shade", override_position_internal=80,
            overridden_position_internal=50, duration_min=180, now=datetime.now(timezone.utc))


def _evidence(window_id: str):
    from datetime import datetime, timezone

    from custom_components.smartshading.models.window_contribution import WindowContributionEvidence

    return WindowContributionEvidence(
        window_id=window_id, zone_id="zone_a", decision_id=None, observation_decision_ids=("d",),
        timestamp=datetime.now(timezone.utc), attribution_quality="window_isolated", event_weight=1.0,
        observation_reliability=0.9, observed_contribution_signal=0.5, effective_exposure=300.0,
        blocked_or_no_exposure=False, context_key="summer|day", config_generation=1)


async def _remove_window_b(hass) -> None:
    result = await _open(hass, "windows", "remove_window")
    result = await _send(hass, result, {"window_id": "window_b"})
    await _finish(hass, await _send(hass, result, {"remove_confirmed": True}))


async def test_a_removed_window_leaves_no_entities_and_no_learned_positions(hass, hass_storage) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = await _setup(hass, _two_windows())
    registry = er.async_get(hass)
    before = _registered(hass)
    removed = {u for u in before if u.startswith("a_window_b_")}
    assert len(removed) == 6
    gone = [registry.async_get_entity_id(domain, DOMAIN, u) for u in removed
            for domain in ("sensor", "binary_sensor") if registry.async_get_entity_id(domain, DOMAIN, u)]
    assert len(gone) == 6
    # another integration's entity that looks alike is not ours to remove
    other = registry.async_get_or_create("sensor", "other", "a_window_b_state", config_entry=entry)
    coordinator = entry.runtime_data.coordinator
    for window_id in ("window_a", "window_b"):
        _learn_by_hand(coordinator, window_id)
        coordinator._contribution_evidence[window_id] = [_evidence(window_id)]
    coordinator._mark_learning_dirty()

    await _remove_window_b(hass)
    assert _registered(hass) - {"a_window_b_state"} == before - removed
    assert registry.async_get(other.entity_id) is not None
    assert [hass.states.get(e) for e in gone] == [None] * 6

    await entry.runtime_data.coordinator.async_refresh()
    coordinator = entry.runtime_data.coordinator
    assert set(coordinator._target_position_adapter._windows) == {"window_a"}
    assert set(coordinator._contribution_evidence) == {"window_a"}
    assert await hass.config_entries.async_unload("a")
    stored = hass_storage["smartshading_learning_a"]["data"]
    assert set(stored["target_adaptations"]) == {"window_a"}


async def test_entities_of_a_window_removed_earlier_are_cleaned_up_at_the_start(hass) -> None:
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entry = _entry(2)
    entry.add_to_hass(hass)
    for domain, key in (("sensor", "state"), ("sensor", "exposure"), ("sensor", "cover_position"),
                        ("sensor", "recommendation"), ("binary_sensor", "window_in_solar_sector"),
                        ("binary_sensor", "override_active")):
        registry.async_get_or_create(domain, DOMAIN, f"a_window_old_{key}", config_entry=entry)
    renamed = registry.async_get_or_create(
        "sensor", DOMAIN, "a_window_a_state", config_entry=entry, suggested_object_id="my_name").entity_id
    hass.states.async_set("cover.test_a", "closed", {"current_position": 0})
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    registered = _registered(hass)
    assert not [u for u in registered if "window_old" in u]
    assert len([u for u in registered if u.startswith("a_window_a_")]) == 6
    assert len([u for u in registered if u.startswith("a_zone_a_")]) == 5     # the zone's own entities
    assert registry.async_get_entity_id("sensor", DOMAIN, "a_window_a_state") == renamed


# --- rejected window pages ----------------------------------------------------------------------

def _shown(result, name: str):
    key = _key(result, name)
    if key.description and "suggested_value" in key.description:
        return key.description["suggested_value"]
    return None if isinstance(key.default, type(vol.UNDEFINED)) else key.default()


_TYPED = {"window_name": "Kitchen", "floor_level": 3, "compass_direction": "custom",
          "absence_position": 35, "window_behavior_mode": "absence_only"}


async def _setup_window_page(hass) -> dict[str, Any]:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {"zone_name": "New"})
    while result["step_id"] != "window":
        result = await flow.async_configure(result["flow_id"], {})
    return result


async def _add_page(hass) -> dict[str, Any]:
    return await _open(hass, "windows", "add_window")


@pytest.mark.parametrize("page", [_setup_window_page, _add_page])
async def test_a_rejected_window_page_keeps_what_was_typed(hass, page) -> None:
    await _start_zone(hass, 2)
    result = await page(hass)
    manager = hass.config_entries.flow if page is _setup_window_page else hass.config_entries.options
    result = await manager.async_configure(result["flow_id"], _TYPED)
    assert result["errors"] == {"base": "invalid_custom_azimuth"}
    assert {name: _shown(result, name) for name in _TYPED} == _TYPED

    result = await manager.async_configure(result["flow_id"], {**_TYPED, "custom_azimuth": 200})
    covers = {"cover_entities": ["cover.test_a"], "cover_hardware_type": "awning"}   # already in use
    result = await manager.async_configure(result["flow_id"], covers)
    assert result["errors"] == {"base": "cover_already_assigned"}
    assert {name: _shown(result, name) for name in covers} == covers


async def _basics_page(hass) -> dict[str, Any]:
    result = await _open(hass, "windows", "edit_window")
    result = await _send(hass, result, {"window_id": "window_a"})
    return await _send(hass, result, {"next_step_id": "edit_window_basics"})


async def test_a_rejected_edit_page_keeps_what_was_typed(hass) -> None:
    await _start_zone(hass, 2)
    typed = {"window_name": "Kitchen", "floor_level": 3, "compass_direction": "custom",
             "cover_entities": ["cover.test_a"], "cover_hardware_type": "awning"}
    result = await _send(hass, await _basics_page(hass), typed)
    assert result["errors"] == {"base": "invalid_custom_azimuth"}
    assert {name: _shown(result, name) for name in typed} == typed
    assert _shown(result, "custom_azimuth") is None

    result = await _open(hass, "windows", "edit_window")
    result = await _send(hass, result, {"window_id": "window_a"})
    result = await _send(hass, result, {"next_step_id": "edit_window_contact"})
    typed = {"night_block_on_window_open": True, "night_lift_on_window_open": True,
             "window_open_night_position": 45}
    result = await _send(hass, result, typed)
    assert result["errors"] == {"contact_sensor_entity_ids": "contact_sensor_required_for_lift"}
    assert {name: _shown(result, name) for name in typed} == typed


@pytest.mark.parametrize("name", ["", "   ", "\t"])
@pytest.mark.parametrize("page", [_setup_window_page, _add_page, _basics_page])
async def test_a_window_needs_a_name(hass, writes, page, name) -> None:
    entry = await _start_zone(hass, 2)
    writes.clear()
    result = await page(hass)
    manager = hass.config_entries.flow if page is _setup_window_page else hass.config_entries.options
    values = {"window_name": name, "floor_level": 0, "compass_direction": "west"}
    if page is _basics_page:
        values.update(cover_entities=["cover.test_a"], cover_hardware_type="awning")
    else:
        values["window_behavior_mode"] = "fully_automatic"
    step = result["step_id"]
    result = await manager.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == step
    assert result["errors"] == {"base": "empty_window_name"}
    assert _shown(result, "compass_direction") == "west" and writes == []
    if page is _basics_page:
        await _finish(hass, await _send(hass, result, {**values, "window_name": "  West  "}))
        assert entry.data["windows"][0]["name"] == "West"


@pytest.mark.parametrize("language", _LANGUAGES)
async def test_the_missing_name_is_explained_in_every_language(hass, language) -> None:
    for category in ("config", "options"):
        texts = await async_get_translations(hass, language, category, [DOMAIN])
        assert texts[f"component.{DOMAIN}.{category}.error.empty_window_name"].strip()
