"""Wind units, source selection and hold retention in real Home Assistant (STABLE-WIND-3).

Real config entries, coordinators, state machine and service registry.  Wind
changes arrive through the state machine only, as on a live installation (no
manual refresh unless a test moves the clock).  No physical device is involved.
Run with the real-HA suite::

    python -m pytest tests/real_ha --confcutdir=tests/real_ha -q -rs
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest
from freezegun import freeze_time

_wt = importlib.import_module("test_real_ha_wind_threshold")
_NOON, _AWNING, _SHUTTER = _wt._NOON, _wt._AWNING, _wt._SHUTTER
_AW, _RS, _WIND, _UNSET = _wt._AW, _wt._RS, _wt._WIND, _wt._UNSET
_entry, _prepare, _start, _diag = _wt._entry, _wt._prepare, _wt._start, _wt._diag

_WEATHER = "weather.wt"


async def _weather(hass, *, speed=0, gust=None, unit="m/s", state="cloudy", entity=_WEATHER) -> None:
    attributes = {}
    if speed is not None:
        attributes["wind_speed"] = speed
    if gust is not None:
        attributes["wind_gust_speed"] = gust
    if unit is not None:
        attributes["wind_speed_unit"] = unit
    hass.states.async_set(entity, state, attributes)
    await hass.async_block_till_done()


async def _sensor(hass, state, unit="m/s", entity=_WIND) -> None:
    hass.states.async_set(entity, str(state), {} if unit is None else {"unit_of_measurement": unit})
    await hass.async_block_till_done()


def _weather_entry(entry_id="a", **kwargs):
    kwargs.setdefault("wind", None)
    return _entry(entry_id, weather_entity_id=_WEATHER, **kwargs)


async def _refresh(hass, entry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def _retracted(rec, cover=_AWNING) -> bool:
    """The awning was sent to its safe position (0) and to no other position."""
    calls = rec.for_cover(cover)
    return bool(calls) and set(calls) == {0}


# ---------------------------------------------------------------------------
# Weather-entity values in every supported unit (gust and sustained speed)
# ---------------------------------------------------------------------------

# (unit, just below 14 m/s, at/above 14 m/s); Beaufort uses the top of the force range:
# force 6 = 13.85 m/s, force 7 = 17.17 m/s.
_UNIT_CASES = [
    ("m/s", 13.9, 14.0), ("km/h", 50.0, 51.0), ("mph", 31.0, 32.0), ("kn", 27.0, 28.0),
    ("ft/s", 45.0, 47.0), ("Beaufort", 6, 7),
    ("in/s", 551.0, 552.0), ("m/min", 839.0, 840.0), ("mm/s", 13999.0, 14000.0),
]


@pytest.mark.parametrize("unit, below, above", _UNIT_CASES)
async def test_a_weather_gust_is_converted_before_the_wind_rule(hass, unit, below, above) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit=unit)
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=0, gust=below, unit=unit)
        assert rec.calls == []                                   # below the threshold in m/s
        await _weather(hass, speed=0, gust=above, unit=unit)     # state change alone, no refresh
        assert _retracted(rec)
        assert entry.runtime_data.coordinator._last_wind_effective_ms >= 14.0
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert diag.wind_band == "wind" and diag.wind_hold_active is True
    assert diag.wind_sources["weather_gust"] == "measured"


@pytest.mark.parametrize("unit, below, above", _UNIT_CASES)
async def test_a_weather_sustained_speed_is_converted_before_the_wind_rule(
        hass, unit, below, above) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, unit=unit)
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=below, unit=unit)
        assert rec.calls == []
        await _weather(hass, speed=above, unit=unit)
        assert _retracted(rec)
        await _refresh(hass, entry)
        assert _diag(entry).wind_sources["weather_speed"] == "measured"


async def test_a_zone_threshold_below_the_default_uses_the_converted_value(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _weather_entry(threshold=8.0)
        await _start(hass, rec, entry)
        await _weather(hass, speed=0, gust=28.0, unit="km/h")      # 7.78 m/s
        assert rec.calls == []
        await _weather(hass, speed=0, gust=29.0, unit="km/h")      # 8.06 m/s
        assert _retracted(rec)


# ---------------------------------------------------------------------------
# Storm threshold with converted values
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit, wind_value, storm_value", [
    ("km/h", 71.0, 72.0), ("mph", 44.0, 45.0), ("kn", 38.0, 39.0), ("ft/s", 65.0, 66.0),
    ("m/s", 19.9, 20.0), ("Beaufort", 7, 8),
    ("in/s", 787.0, 788.0), ("m/min", 1199.0, 1200.0), ("mm/s", 19999.0, 20000.0),
])
async def test_storm_protection_starts_at_20_ms_in_every_unit(hass, unit, wind_value, storm_value) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit=unit)
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=0, gust=wind_value, unit=unit)
        await _refresh(hass, entry)
        assert _diag(entry).wind_band == "wind"
        assert _diag(entry).storm_hold_active in (False, None)
        await _weather(hass, speed=0, gust=storm_value, unit=unit)
        await _refresh(hass, entry)
        assert _diag(entry).wind_band == "storm" and _diag(entry).storm_hold_active is True
        assert set(rec.for_cover(_AWNING)) == {0}


# ---------------------------------------------------------------------------
# Units that cannot be trusted are not a measurement (and not "calm")
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit", [None, "", "furlongs/h", "ft/min", "cm/s", "in/min", "Bft0"])
async def test_a_weather_unit_that_is_missing_or_unsupported_is_never_read_as_ms(hass, unit) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="m/s")
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=30, gust=40, unit=unit)          # would be a storm as m/s
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert rec.calls == []                                           # not acted on ...
    assert diag.wind_band == "unknown" and diag.wind_effective_ms is None      # ... and not "clear"
    assert diag.wind_sources["weather_speed"] == "invalid_unit"
    assert diag.wind_sources["weather_gust"] == "invalid_unit"
    assert diag.wind_sources["sensor"] == "not_configured"


@pytest.mark.parametrize("value, expected", [
    ("nan", "invalid_value"), ("inf", "invalid_value"), (-5, "invalid_value"), ("abc", "invalid_value"),
    ("unknown", "missing"), ("unavailable", "missing"),
])
async def test_an_invalid_weather_number_is_not_a_measurement(hass, value, expected) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0)
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=value, gust=value, unit="m/s")
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert rec.calls == []
    assert diag.wind_band == "unknown" and diag.wind_effective_ms is None
    assert diag.wind_sources["weather_gust"] == expected


async def test_a_measured_low_wind_is_reported_as_clear_not_as_unknown(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0)
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=10, gust=20, unit="km/h")
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert rec.calls == []
    assert diag.wind_band == "clear" and diag.wind_effective_ms == pytest.approx(5.555556, abs=1e-5)
    assert diag.wind_sources == {
        "sensor": "not_configured", "weather_speed": "measured",
        "gust_sensor": "not_configured", "weather_gust": "measured"}


# ---------------------------------------------------------------------------
# Dedicated wind sensor: unit handling and the compatibility rule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit, state, retracts", [
    ("km/h", "51", True), ("km/h", "50", False), ("mph", "32", True), ("mph", "31", False),
    ("kn", "28", True), ("kn", "27", False), ("ft/s", "47", True), ("ft/s", "45", False),
    ("Beaufort", "7", True), ("Beaufort", "6", False),
    ("m/s", "14", True), ("m/s", "13.9", False),
    (None, "14", True), (None, "13.9", False),             # no unit attribute: read as m/s (documented)
])
async def test_the_dedicated_sensor_unit_is_converted(hass, unit, state, retracts) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, state, unit)
        assert _retracted(rec) is retracts


@pytest.mark.parametrize("unit, state", [
    ("furlongs/h", "30"), ("ft/min", "30"), ("m/s", "nan"), ("m/s", "-4"), ("Beaufort", "13"),
])
async def test_a_dedicated_sensor_with_an_unusable_reading_is_unknown_not_clear(hass, unit, state) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        entry = _entry("a")
        await _start(hass, rec, entry)
        await _sensor(hass, state, unit)
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert rec.calls == []
    assert diag.wind_band == "unknown" and diag.wind_effective_ms is None
    assert diag.wind_sources["sensor"] in ("invalid_unit", "invalid_value")


# ---------------------------------------------------------------------------
# The highest valid value of all sources decides
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sensor_ms, speed_kmh, gust_kmh, effective, band", [
    (16.0, 5.0, 25.0, 16.0, "wind"),        # a low weather gust must not hide the local 16 m/s
    (3.0, 54.0, 10.0, 15.0, "wind"),        # sustained weather speed above sensor and gust
    (3.0, 10.0, 54.0, 15.0, "wind"),        # gust above both
    (3.0, 10.0, 72.0, 20.0, "storm"),       # storm from the gust in km/h
    (21.0, 10.0, 10.0, 21.0, "storm"),      # storm from the sensor, weather low
    (5.0, 10.0, 20.0, 5.5556, "clear"),     # nothing above the threshold: the highest is still low
])
async def test_the_highest_normalized_value_of_all_sources_is_used(
        hass, sensor_ms, speed_kmh, gust_kmh, effective, band) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _weather(hass, speed=speed_kmh, gust=gust_kmh, unit="km/h")
        await _sensor(hass, sensor_ms, "m/s")
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert diag.wind_effective_ms == pytest.approx(effective, abs=1e-3)
    assert diag.wind_band == band
    assert (rec.for_cover(_AWNING) != []) is (band != "clear")


async def test_mixed_units_across_sources_are_compared_in_ms(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="mph")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _sensor(hass, 20, "kn")                              # 10.29 m/s
        await _weather(hass, speed=20, gust=25, unit="mph")        # 8.94 / 11.18 m/s
        await _refresh(hass, entry)
        assert _diag(entry).wind_effective_ms == pytest.approx(25 * 0.44704, abs=1e-5)
        assert rec.calls == []
        await _sensor(hass, 28, "kn")                              # 14.4 m/s: now the sensor is highest
        await _refresh(hass, entry)
        assert _diag(entry).wind_effective_ms == pytest.approx(28 * 1852 / 3600, abs=1e-5)
    assert _retracted(rec)


async def test_an_unusable_dedicated_sensor_does_not_hide_a_valid_weather_value(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _sensor(hass, 30, "furlongs/h")
        await _weather(hass, speed=0, gust=60, unit="km/h")          # 16.7 m/s
        assert _retracted(rec)
        await _refresh(hass, entry)
    assert _diag(entry).wind_sources["sensor"] == "invalid_unit"


# ---------------------------------------------------------------------------
# Existing installations and changed trigger behaviour
# ---------------------------------------------------------------------------

async def test_an_existing_installation_is_not_rewritten_and_km_h_values_trigger_later(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _weather_entry()
        before = dict(entry.data)
        await _start(hass, rec, entry)
        # Before this change a weather entity in km/h was compared unconverted: 30 km/h acted as 30 m/s
        # (storm).  It is 8.3 m/s: nothing happens now, the threshold is still 14 m/s.
        await _weather(hass, speed=20, gust=30, unit="km/h")
        await _refresh(hass, entry)
        assert rec.calls == []
        assert _diag(entry).wind_effective_ms == pytest.approx(30 / 3.6, abs=1e-5)
        assert _diag(entry).wind_threshold_ms == 14.0 and _diag(entry).storm_threshold_ms == 20.0
        await _weather(hass, speed=20, gust=51, unit="km/h")
        assert _retracted(rec)
    assert dict(entry.data) == before and entry.minor_version == 2


# ---------------------------------------------------------------------------
# Several zones and shared covers
# ---------------------------------------------------------------------------

async def test_two_zones_with_different_thresholds_use_the_same_converted_value(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass, "cover.wt_one", "cover.wt_two")
        await _weather(hass, speed=0, gust=0, unit="km/h")
        one = _weather_entry("one", covers=(("cover.wt_one", _AW),), threshold=6.0)
        two = _weather_entry("two", covers=(("cover.wt_two", _AW),), threshold=12.0)
        await _start(hass, rec, one, two)
        await _weather(hass, speed=0, gust=36.0, unit="km/h")        # 10 m/s
        assert rec.for_cover("cover.wt_one") == [0] and rec.for_cover("cover.wt_two") == []
        await _weather(hass, speed=0, gust=44.0, unit="km/h")        # 12.2 m/s
        assert rec.for_cover("cover.wt_two") == [0]
    assert (_diag(one).wind_threshold_ms, _diag(two).wind_threshold_ms) == (6.0, 12.0)


@pytest.mark.parametrize("sender_threshold, other_threshold", [(_UNSET, 8.0), (8.0, _UNSET)])
async def test_a_shared_awning_keeps_the_lowest_threshold_with_converted_values(
        hass, sender_threshold, other_threshold) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        sender = _weather_entry("a_sender", threshold=sender_threshold)
        other = _weather_entry("b_other", threshold=other_threshold)
        await _start(hass, rec, sender, other)
        await _weather(hass, speed=0, gust=28.0, unit="km/h")        # 7.8 m/s
        assert rec.calls == []
        await _weather(hass, speed=0, gust=30.0, unit="km/h")        # 8.3 m/s
        assert rec.for_cover(_AWNING) == [0]                         # one zone acts, once


# ---------------------------------------------------------------------------
# Holds survive uncertain input and release only on a valid low reading
# ---------------------------------------------------------------------------

_LOSSES = [
    ("unavailable", None),
    ("unknown", None),
    ("30", "furlongs/h"),
    ("nan", "m/s"),
]


@pytest.mark.parametrize("lost_state, lost_unit", _LOSSES)
async def test_a_wind_hold_survives_a_lost_dedicated_sensor_even_with_a_low_weather_value(
        hass, lost_state, lost_unit) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3, unit="m/s")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _sensor(hass, 16, "m/s")
        assert _retracted(rec)
        await _sensor(hass, lost_state, lost_unit)                  # the weather entity says "calm"
        for minutes in (6, 15, 45):
            frozen.move_to(_NOON + timedelta(minutes=minutes))
            await _refresh(hass, entry)
            diag = _diag(entry)
            assert diag.wind_hold_active is True and diag.wind_hold_data_missing is True
        # sensor valid again, low: the hold releases after its normal 10 minutes, not before
        await _sensor(hass, 3, "m/s")
        frozen.move_to(_NOON + timedelta(minutes=50))
        await _refresh(hass, entry)
        assert _diag(entry).wind_hold_active is True
        assert _diag(entry).wind_hold_data_missing is False
        frozen.move_to(_NOON + timedelta(minutes=54))
        await _refresh(hass, entry)
        assert _diag(entry).wind_hold_active is True
        # no command left the safe position while the hold lasted
        assert _retracted(rec)
        frozen.move_to(_NOON + timedelta(minutes=56))
        await _refresh(hass, entry)
        assert _diag(entry).wind_hold_active is False


async def test_a_storm_hold_survives_a_lost_dedicated_sensor_and_releases_after_a_valid_reading(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=3, unit="m/s")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _sensor(hass, 25, "m/s")
        await _refresh(hass, entry)
        assert _diag(entry).storm_hold_active is True
        await _sensor(hass, "unavailable", None)
        for minutes in (15, 45):
            frozen.move_to(_NOON + timedelta(minutes=minutes))
            await _refresh(hass, entry)
            assert _diag(entry).storm_hold_active is True
            assert _diag(entry).wind_hold_data_missing is True
        await _sensor(hass, 3, "m/s")
        frozen.move_to(_NOON + timedelta(minutes=46))
        await _refresh(hass, entry)
        assert _diag(entry).storm_hold_active is True
        assert _retracted(rec)
        frozen.move_to(_NOON + timedelta(minutes=57))
        await _refresh(hass, entry)
        assert _diag(entry).storm_hold_active is False


async def test_a_hold_is_kept_while_the_weather_unit_is_lost_and_released_after_it_returns(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _weather_entry()
        await _start(hass, rec, entry)
        await _weather(hass, speed=0, gust=60.0, unit="km/h")        # 16.7 m/s
        assert _retracted(rec)
        await _weather(hass, speed=0, gust=5.0, unit=None)           # unit lost: "5" is NOT 5 m/s
        for minutes in (15, 45):
            frozen.move_to(_NOON + timedelta(minutes=minutes))
            await _refresh(hass, entry)
            diag = _diag(entry)
            assert diag.wind_hold_active is True and diag.wind_hold_data_missing is True
            assert diag.wind_band == "unknown"
        await _weather(hass, speed=0, gust=5.0, unit="km/h")         # valid and low again
        frozen.move_to(_NOON + timedelta(minutes=46))
        await _refresh(hass, entry)
        assert _diag(entry).wind_hold_active is True
        assert _retracted(rec)
        frozen.move_to(_NOON + timedelta(minutes=57))
        await _refresh(hass, entry)
        assert _diag(entry).wind_hold_active is False
        assert _diag(entry).wind_band == "clear"


async def test_a_lost_weather_gust_does_not_pin_a_hold_while_the_sensor_measures(hass) -> None:
    # Only a lost DEDICATED sensor extends a hold; weather entities often omit the gust
    # attribute, so its disappearance alone must not freeze a latch.
    with freeze_time(_NOON, real_asyncio=True) as frozen:
        rec = await _prepare(hass)
        await _weather(hass, speed=2, gust=2, unit="m/s")
        entry = _entry("a", weather_entity_id=_WEATHER)
        await _start(hass, rec, entry)
        await _weather(hass, speed=2, gust=20, unit="m/s")
        assert _retracted(rec)
        await _weather(hass, speed=2, gust=None, unit="m/s")
        await _sensor(hass, 3, "m/s")
        frozen.move_to(_NOON + timedelta(minutes=12))
        await _refresh(hass, entry)
        diag = _diag(entry)
    assert diag.wind_hold_active is False and diag.wind_hold_data_missing is False


async def test_readings_flickering_around_the_threshold_never_reverse_the_awning(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _weather_entry()
        await _start(hass, rec, entry)
        for gust in (51, 50, 51, 49, 52, 50, 55, 40):
            await _weather(hass, speed=0, gust=gust, unit="km/h")
        await _refresh(hass, entry)
    assert rec.for_cover(_AWNING) and set(rec.for_cover(_AWNING)) == {0}
    assert _diag(entry).wind_hold_active is True


# ---------------------------------------------------------------------------
# Other cover types are not touched by a conversion
# ---------------------------------------------------------------------------

async def test_a_roller_shutter_zone_ignores_converted_wind_below_storm(hass) -> None:
    with freeze_time(_NOON, real_asyncio=True):
        rec = await _prepare(hass)
        await _weather(hass, speed=0, gust=0, unit="km/h")
        entry = _weather_entry(covers=((_SHUTTER, _RS),))
        await _start(hass, rec, entry)
        await _weather(hass, speed=0, gust=71.0, unit="km/h")        # 19.7 m/s
        assert rec.calls == []
        await _weather(hass, speed=0, gust=72.0, unit="km/h")        # 20 m/s: storm raises the shutter
        await _refresh(hass, entry)
        assert _diag(entry).storm_hold_active is True
        assert 100 in rec.for_cover(_SHUTTER)
