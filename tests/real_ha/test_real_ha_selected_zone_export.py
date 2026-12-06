"""The official diagnostics download names the selected zone (real Home Assistant).

Real config entries, coordinators and the real ``async_get_config_entry_diagnostics``
hook: the exports always cover every zone, and ``selected_entry_ref`` /
``selected_zone_ref`` identify the zone of the downloaded entry inside them.
"""
from __future__ import annotations

import json

from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartshading.config_entry_data import (
    SmartShadingConfigEntryData,
    to_storage_dict,
)
from custom_components.smartshading.const import (
    CONF_ENTRY_TYPE,
    DOMAIN,
    ENTRY_TYPE_SYSTEM,
    ENTRY_TYPE_ZONE,
)
from custom_components.smartshading.diagnostics import async_get_config_entry_diagnostics
from custom_components.smartshading.models.cover_group import CoverGroup
from custom_components.smartshading.models.window import WindowConfig
from custom_components.smartshading.models.zone import ZoneConfig

_IDS = ("diagsel_one", "diagsel_two", "diagsel_three")


def _zone(entry_id: str) -> MockConfigEntry:
    zone = ZoneConfig(id=f"zone_{entry_id}", name=f"Zone {entry_id}")
    window = WindowConfig(id=f"window_{entry_id}", name="South", zone_id=zone.id, azimuth=180.0,
                          floor_level=0, cover_group_id=f"cg_{entry_id}")
    group = CoverGroup(id=f"cg_{entry_id}", window_id=window.id, cover_ids=[f"cover.test_{entry_id}"])
    data = {
        **to_storage_dict(SmartShadingConfigEntryData(
            name=f"Zone {entry_id}", use_home_location=False,
            zones=[zone], windows=[window], cover_groups=[group])),
        CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE,
    }
    return MockConfigEntry(domain=DOMAIN, data=data, entry_id=entry_id)


def _system() -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM}, source="system",
                           entry_id="diagsel_system", title="SmartShading System")


async def _start(hass, *entries: MockConfigEntry) -> None:
    for entry in entries:
        if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ZONE:
            hass.states.async_set(f"cover.test_{entry.entry_id}", "closed", {"current_position": 0})
        entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


def _zone_system_block(payload: dict, index: int) -> dict:
    return payload["support_export"]["zones"][index]["system"]


def _index_of_ref(payload: dict, zone_ref: str) -> int:
    refs = [z["system"]["zone_ref"] for z in payload["support_export"]["zones"]]
    assert refs.count(zone_ref) == 1
    return refs.index(zone_ref)


class TestSingleZone:
    async def test_the_only_zone_is_named_in_both_exports(self, hass) -> None:
        entry = _zone(_IDS[0])
        await _start(hass, entry)
        payload = await async_get_config_entry_diagnostics(hass, entry)
        support, research = payload["support_export"], payload["research_export"]
        assert len(support["zones"]) == 1
        assert support["selected_zone_ref"] == _zone_system_block(payload, 0)["zone_ref"]
        assert support["selected_entry_ref"] == _zone_system_block(payload, 0)["entry_ref"]
        assert research["selected_zone_ref"] == research["per_zone"][0]["zone_ref"]
        assert research["selected_entry_ref"] == research["per_zone"][0]["entry_ref"]


class TestSeveralZones:
    async def test_every_downloaded_entry_selects_its_own_zone(self, hass) -> None:
        entries = [_zone(i) for i in _IDS]
        await _start(hass, *entries)
        selected = {}
        for entry in entries:
            payload = await async_get_config_entry_diagnostics(hass, entry)
            support, research = payload["support_export"], payload["research_export"]
            assert len(support["zones"]) == 3 and len(research["per_zone"]) == 3
            assert support["export_scope"] == research["export_scope"] == "system_all_zones"
            index = _index_of_ref(payload, support["selected_zone_ref"])
            assert support["selected_entry_ref"] == _zone_system_block(payload, index)["entry_ref"]
            # the research block of the same zone carries the research export's own references
            r_index = [b["zone_ref"] for b in research["per_zone"]].index(research["selected_zone_ref"])
            assert research["selected_entry_ref"] == research["per_zone"][r_index]["entry_ref"]
            assert r_index == index
            selected[entry.entry_id] = support["selected_zone_ref"]
        assert len(set(selected.values())) == 3

    async def test_the_selected_zone_is_the_one_of_the_downloaded_entry(self, hass) -> None:
        entries = [_zone(i) for i in _IDS]
        await _start(hass, *entries)
        payloads = {e.entry_id: await async_get_config_entry_diagnostics(hass, e) for e in entries}
        # the same zone has the same pseudonym whichever entry is downloaded
        for entry in entries:
            own = payloads[entry.entry_id]["support_export"]["selected_zone_ref"]
            for other in entries:
                refs = [z["system"]["zone_ref"] for z in payloads[other.entry_id]["support_export"]["zones"]]
                assert own in refs

    async def test_the_system_entry_selects_no_zone_and_the_download_still_covers_all(self, hass) -> None:
        zones = [_zone(i) for i in _IDS]
        system = _system()
        await _start(hass, system, *zones)
        payload = await async_get_config_entry_diagnostics(hass, system)
        assert payload["support_export"]["selected_zone_ref"] is None
        assert payload["research_export"]["selected_zone_ref"] is None
        assert len(payload["support_export"]["zones"]) == 3


class TestDeterminismAndPrivacy:
    async def test_the_references_do_not_change_between_downloads(self, hass) -> None:
        entries = [_zone(i) for i in _IDS]
        await _start(hass, *entries)
        first = await async_get_config_entry_diagnostics(hass, entries[1])
        second = await async_get_config_entry_diagnostics(hass, entries[1])
        for part in ("support_export", "research_export"):
            assert first[part]["selected_zone_ref"] == second[part]["selected_zone_ref"]
            assert first[part]["selected_entry_ref"] == second[part]["selected_entry_ref"]

    async def test_the_references_survive_a_reload(self, hass) -> None:
        entries = [_zone(i) for i in _IDS]
        await _start(hass, *entries)
        before = await async_get_config_entry_diagnostics(hass, entries[2])
        assert await hass.config_entries.async_reload(entries[2].entry_id)
        await hass.async_block_till_done()
        after = await async_get_config_entry_diagnostics(hass, entries[2])
        assert before["support_export"]["selected_zone_ref"] == after["support_export"]["selected_zone_ref"]
        assert before["support_export"]["selected_entry_ref"] == after["support_export"]["selected_entry_ref"]

    async def test_no_raw_identifier_reaches_the_download(self, hass) -> None:
        entries = [_zone(i) for i in _IDS]
        await _start(hass, *entries)
        text = json.dumps(await async_get_config_entry_diagnostics(hass, entries[0]), default=str)
        for raw in (*_IDS, "zone_diagsel", "window_diagsel", "cg_diagsel", "cover.test_diagsel"):
            assert raw not in text, raw
