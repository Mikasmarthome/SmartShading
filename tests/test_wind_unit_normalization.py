"""Wind speed normalization to m/s and the highest-measurement rule (STABLE-WIND-3).

Pure functions only; the behaviour with real weather entities, sensors, holds and
covers is in tests/real_ha/test_real_ha_wind_units.py.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from custom_components.smartshading.engines.weather_engine import (
    DEFAULT_STORM_WIND_THRESHOLD_MS,
    MAX_BEAUFORT,
    WIND_INVALID_UNIT,
    WIND_INVALID_VALUE,
    WIND_MEASURED,
    WeatherCondition,
    WeatherEngine,
    WindBand,
    beaufort_to_ms,
    classify_wind_band,
    effective_wind_ms,
)
from custom_components.smartshading.models.behavior_config import DEFAULT_WIND_THRESHOLD_MS

norm = WeatherEngine.normalize_wind_speed_ms
ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Conversions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, unit, expected", [
    (10, "m/s", 10.0),
    (36, "km/h", 10.0), (36, "kmh", 10.0), (36, "kph", 10.0), (36, "KM/H", 10.0), (36, " km/h ", 10.0),
    (22.369362920544, "mph", 10.0), (10, "mi/h", 4.4704),
    (10, "kn", 5.144444), (10, "kt", 5.144444), (10, "knots", 5.144444), (10, "Knots", 5.144444),
    (10, "ft/s", 3.048), (10, "FT/S", 3.048),
    (0, "km/h", 0.0), (0, "m/s", 0.0),
])
def test_every_supported_unit_converts_to_ms(value, unit, expected) -> None:
    result, status = norm(float(value), unit)
    assert status == WIND_MEASURED
    assert result == pytest.approx(expected, abs=1e-5)


@pytest.mark.parametrize("value, unit, threshold", [
    # exactly on a threshold in the unit the weather entity delivers: must reach it
    (50.4, "km/h", DEFAULT_WIND_THRESHOLD_MS), (72, "km/h", DEFAULT_STORM_WIND_THRESHOLD_MS),
    (14 / 0.44704, "mph", 14.0), (20 / 0.44704, "mph", 20.0),
    (14 / (1852 / 3600), "kn", 14.0), (20 / (1852 / 3600), "kn", 20.0),
    (14 / 0.3048, "ft/s", 14.0), (20 / 0.3048, "ft/s", 20.0),
    (14, "m/s", 14.0), (20, "m/s", 20.0),
])
def test_a_reading_exactly_on_a_threshold_reaches_it(value, unit, threshold) -> None:
    result, status = norm(float(value), unit)
    assert status == WIND_MEASURED and result >= threshold


@pytest.mark.parametrize("value, unit, threshold", [
    (50.3, "km/h", 14.0), (71.9, "km/h", 20.0), (31.0, "mph", 14.0), (27.0, "kn", 14.0),
    (45.0, "ft/s", 14.0),
])
def test_a_reading_just_below_a_threshold_stays_below(value, unit, threshold) -> None:
    assert norm(value, unit)[0] < threshold


# ---------------------------------------------------------------------------
# in/s, m/min and mm/s around the 3, 14 and 20 m/s thresholds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit, value, expected", [
    ("in/s", 100.0, 2.54), ("m/min", 60.0, 1.0), ("mm/s", 1000.0, 1.0),
    ("IN/S", 100.0, 2.54), (" m/min ", 90.0, 1.5), ("mm/s", 0.0, 0.0),
    ("m/min", 100.0, 1.666667),                          # six decimals, like every unit
])
def test_the_additional_units_are_converted(unit, value, expected) -> None:
    assert norm(value, unit) == (expected, WIND_MEASURED)
    assert norm(value, unit, implicit_ms=True) == (expected, WIND_MEASURED)


@pytest.mark.parametrize("unit, below, at_or_above, threshold", [
    ("in/s", 118.11, 118.12, 3.0), ("in/s", 551.18, 551.19, 14.0), ("in/s", 787.40, 787.41, 20.0),
    ("m/min", 179.99, 180.0, 3.0), ("m/min", 839.99, 840.0, 14.0), ("m/min", 1199.99, 1200.0, 20.0),
    ("mm/s", 2999.99, 3000.0, 3.0), ("mm/s", 13999.99, 14000.0, 14.0), ("mm/s", 19999.99, 20000.0, 20.0),
])
def test_the_additional_units_cross_the_thresholds_exactly(unit, below, at_or_above, threshold) -> None:
    assert norm(below, unit)[0] < threshold <= norm(at_or_above, unit)[0]


@pytest.mark.parametrize("unit", ["in/s", "m/min", "mm/s"])
@pytest.mark.parametrize("value", [-1.0, float("nan"), float("inf")])
def test_the_additional_units_validate_like_the_others(unit, value) -> None:
    assert norm(value, unit) == (None, WIND_INVALID_VALUE)


# ---------------------------------------------------------------------------
# Beaufort: documented upper-bound convention
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("force, expected", [
    (0, 0.2958), (3, 5.474), (5, 10.78), (6, 13.85), (7, 17.17), (8, 20.72), (9, 24.4), (12, 36.9),
])
def test_beaufort_is_the_top_of_its_range(force, expected) -> None:
    result, status = norm(float(force), "Beaufort")
    assert status == WIND_MEASURED
    assert result == pytest.approx(expected, rel=0.01)
    assert result == pytest.approx(0.836 * (force + 0.5) ** 1.5, abs=1e-5)
    assert beaufort_to_ms(force) == pytest.approx(0.836 * (force + 0.5) ** 1.5)


def test_beaufort_boundaries_against_the_default_thresholds() -> None:
    assert norm(6.0, "Beaufort")[0] < DEFAULT_WIND_THRESHOLD_MS          # 13.85: below the wind default
    assert norm(7.0, "Beaufort")[0] >= DEFAULT_WIND_THRESHOLD_MS         # 17.17: wind protection
    assert norm(7.0, "Beaufort")[0] < DEFAULT_STORM_WIND_THRESHOLD_MS
    assert norm(8.0, "Beaufort")[0] >= DEFAULT_STORM_WIND_THRESHOLD_MS   # 20.72: storm protection
    # a lowered zone threshold (3..14) is reached from force 2/3 upwards, never later than the default
    assert norm(1.0, "bft")[0] < 3.0 <= norm(2.0, "bft")[0]


def test_beaufort_is_monotonic_and_covers_its_range() -> None:
    values = [norm(float(f), "Beaufort")[0] for f in range(0, int(MAX_BEAUFORT) + 1)]
    assert values == sorted(values) and len(set(values)) == len(values)


@pytest.mark.parametrize("force", [-1, -0.1, 12.1, 13, 99, 1000])
def test_beaufort_outside_zero_to_twelve_is_invalid(force) -> None:
    assert norm(float(force), "Beaufort") == (None, WIND_INVALID_VALUE)


# ---------------------------------------------------------------------------
# Units that are missing, empty or not supported
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit", ["furlongs/fortnight", "ft/min", "cm/s", "in/min", "°C", "%", "ms", "bf0"])
@pytest.mark.parametrize("implicit", [False, True])
def test_an_explicit_unsupported_unit_is_never_assumed_to_be_ms(unit, implicit) -> None:
    assert norm(30.0, unit, implicit_ms=implicit) == (None, WIND_INVALID_UNIT)


@pytest.mark.parametrize("unit", [None, "", "   "])
def test_a_missing_unit_on_a_weather_entity_is_invalid(unit) -> None:
    assert norm(30.0, unit) == (None, WIND_INVALID_UNIT)
    assert norm(30.0, unit, implicit_ms=False) == (None, WIND_INVALID_UNIT)


@pytest.mark.parametrize("unit", [None, "", "   "])
def test_a_dedicated_sensor_without_unit_stays_ms_for_compatibility(unit) -> None:
    assert norm(30.0, unit, implicit_ms=True) == (30.0, WIND_MEASURED)


@pytest.mark.parametrize("unit", [5, 1.5, ["m/s"], {"unit": "m/s"}, True])
def test_a_non_text_unit_is_invalid_even_for_a_sensor(unit) -> None:
    assert norm(30.0, unit, implicit_ms=True) == (None, WIND_INVALID_UNIT)


# ---------------------------------------------------------------------------
# Invalid numbers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -0.1, -5.0, 1e308 * 10])
@pytest.mark.parametrize("unit", ["m/s", "km/h", "mph", "kn", "ft/s", "Beaufort"])
def test_invalid_numbers_are_never_a_measurement(value, unit) -> None:
    result, status = norm(value, unit)
    assert result is None and status == WIND_INVALID_VALUE


@pytest.mark.parametrize("unit", ["km/h", "mph", "kn", "ft/s", "m/s"])
def test_an_overflowing_conversion_is_invalid(unit) -> None:
    result, status = norm(1.7e308, unit)
    assert (result is None) == (status != WIND_MEASURED)
    assert result is None or math.isfinite(result)


def test_the_result_is_always_a_finite_non_negative_number_or_none() -> None:
    for unit in ("m/s", "km/h", "mph", "kn", "ft/s", "Beaufort", "x", None, ""):
        for value in (0.0, 0.001, 1.0, 12.0, 14.0, 20.0, 99.0, 1e6, float("nan"), float("inf"), -1.0):
            for implicit in (False, True):
                result, status = norm(value, unit, implicit_ms=implicit)
                assert (result is None) == (status != WIND_MEASURED)
                assert result is None or (math.isfinite(result) and result >= 0.0)


# ---------------------------------------------------------------------------
# The highest valid measurement decides
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("speed, gust, expected", [
    (None, None, None), (5.0, None, 5.0), (None, 7.0, 7.0),
    (5.0, 7.0, 7.0), (7.0, 5.0, 7.0), (12.0, 8.0, 12.0), (0.0, 0.0, 0.0), (0.0, None, 0.0),
])
def test_the_effective_wind_is_the_highest_available_value(speed, gust, expected) -> None:
    assert effective_wind_ms(speed, gust) == expected


def _band(speed=None, gust=None, condition=None, threshold=14.0):
    return classify_wind_band(wind_speed_ms=speed, wind_gust_ms=gust, condition=condition,
                              wind_threshold_ms=threshold)


def test_a_lower_gust_never_hides_a_higher_sustained_wind_in_the_band() -> None:
    assert _band(speed=16.0, gust=6.9) == (WindBand.WIND, 16.0)
    assert _band(speed=25.0, gust=6.9) == (WindBand.STORM, 25.0)
    assert _band(speed=6.0, gust=21.0) == (WindBand.STORM, 21.0)
    assert _band(speed=6.0, gust=7.0) == (WindBand.CLEAR, 7.0)


def test_unknown_is_not_clear() -> None:
    assert _band() == (WindBand.UNKNOWN, None)
    assert _band(condition=WeatherCondition.CLOUDY) == (WindBand.UNKNOWN, None)
    assert _band(condition=WeatherCondition.STORM)[0] is WindBand.STORM
    assert _band(speed=0.0) == (WindBand.CLEAR, 0.0)


def test_the_band_uses_the_zone_threshold() -> None:
    assert _band(speed=8.0, threshold=8.0)[0] is WindBand.WIND
    assert _band(speed=7.9, threshold=8.0)[0] is WindBand.CLEAR


# ---------------------------------------------------------------------------
# Texts and documentation
# ---------------------------------------------------------------------------

TEXT_FILES = [ROOT / "custom_components/smartshading/strings.json",
              *sorted((ROOT / "custom_components/smartshading/translations").glob("*.json"))]


@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_the_help_text_no_longer_says_that_weather_values_are_unconverted(path) -> None:
    text = json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["weather"][
        "data_description"]["wind_threshold_ms"]
    for fact in ("14", "20", "ft/s", "Beaufort" if "Beaufort" in text else "Бофорт" if "Бофорт" in text
                 else "Μποφόρ" if "Μποφόρ" in text else "蒲福"):
        assert fact in text, (path.name, fact)
    assert "kn" in text and "mph" in text
    assert text.count("m/s") + text.count("м/с") >= 2


def test_the_english_help_names_the_highest_value_rule_and_the_ignored_unit() -> None:
    text = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["options"]["step"]["weather"][
        "data_description"]["wind_threshold_ms"]
    assert "highest" in text and "without a supported unit is ignored" in text
    assert "compared as delivered" not in text and "gust reading is used before" not in text
