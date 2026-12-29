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
