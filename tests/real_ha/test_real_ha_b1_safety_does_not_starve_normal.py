"""STABLE-B1 in real Home Assistant: a persistent safety protection of one cover
must not hold back the normal control of the other covers of the zone.

One zone with an awning and a roller shutter.  Wind at 16 m/s keeps the awning
retracted (wind protection acts on awnings only in a default installation).  At
night the roller shutter must still be closed by the normal night control, in
the same evaluation and in the evaluations that follow.
"""
from __future__ import annotations

from datetime import datetime, timezone

from freezegun import freeze_time
from homeassistant.core import HomeAssistant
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

_NIGHT = datetime(2026, 8, 11, 23, 30, 0, tzinfo=timezone.utc)
_AWNING, _ROLLER = "cover.b1_awning", "cover.b1_roller"


def _entry() -> MockConfigEntry:
    zone = ZoneConfig(
        id="z_b1", name="z_b1",
        execution=ZoneExecutionConfig(learning_enabled=False, active_control_enabled=True),
    )
    windows, groups = [], []
    for wid, cover, hw in (("w_aw", _AWNING, CoverHardwareType.AWNING),
                           ("w_ro", _ROLLER, CoverHardwareType.ROLLER_SHUTTER)):
        windows.append(WindowConfig(id=wid, name=wid, zone_id="z_b1", azimuth=180.0,
                                    floor_level=0, cover_group_id=f"cg_{wid}"))
        groups.append(CoverGroup(id=f"cg_{wid}", window_id=wid, cover_ids=[cover],
                                 hardware_type=hw))
    data = SmartShadingConfigEntryData(
        name="B1", use_home_location=False, zones=[zone], windows=windows,
        cover_groups=groups, wind_speed_sensor_id="sensor.b1_wind",
    )
    return MockConfigEntry(
        domain=DOMAIN, data={**to_storage_dict(data), CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE},
        entry_id="b1")


class _Recorder:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass, self.calls = hass, []

    def install(self) -> None:
        async def _set_position(call) -> None:
            ent, pos = call.data["entity_id"], call.data["position"]
            self.calls.append((ent, pos))
            self.hass.states.async_set(
                ent, "open" if pos > 0 else "closed", {"current_position": pos})

        async def _noop(call) -> None:
            return None

        self.hass.services.async_register("cover", "set_cover_position", _set_position)
        self.hass.services.async_register("cover", "set_cover_tilt_position", _noop)

    def for_cover(self, cover: str) -> list[int]:
        return [p for e, p in self.calls if e == cover]


def _night_sky(hass) -> None:
    hass.states.async_set("sun.sun", "below_horizon", {
        "azimuth": 0.0, "elevation": -30.0,
        "next_rising": "2026-08-12T05:00:00+00:00",
        "next_setting": "2026-08-12T19:00:00+00:00",
    })


def _wind(hass, value) -> None:
    hass.states.async_set("sensor.b1_wind", str(value), {"unit_of_measurement": "m/s"})


async def _setup(hass: HomeAssistant):
    await hass.config.async_set_time_zone("UTC")
    _night_sky(hass)
    _wind(hass, 16)       # the protection is already active in the first evaluation
    hass.states.async_set(_AWNING, "open", {"current_position": 100})
    hass.states.async_set(_ROLLER, "open", {"current_position": 100})
    rec = _Recorder(hass)
    rec.install()
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    return entry, coordinator, rec


class TestWindProtectionDoesNotStarveTheNightClosing:
    async def test_roller_closes_at_night_while_the_awning_is_held_in(self, hass) -> None:
        with freeze_time(_NIGHT, real_asyncio=True, tick=True):
            _, coordinator, rec = await _setup(hass)
            for _ in range(3):
                await coordinator.async_refresh()
                await hass.async_block_till_done()
        assert rec.for_cover(_AWNING)[:1] == [0]           # protection first, never extended
        assert set(rec.for_cover(_AWNING)) <= {0}
        assert 0 in rec.for_cover(_ROLLER)                  # night closing was not starved
