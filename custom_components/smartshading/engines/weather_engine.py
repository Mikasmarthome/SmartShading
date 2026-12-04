"""Weather evaluation helpers. See ARCHITECTURE.md §5.3.

Pure math/logic (radiation estimate, storm classification, HA weather-state
parsing) — reading a live weather source is done directly in coordinator.py,
which owns the actual HA weather-entity/sensor access.
"""
from __future__ import annotations

import math
from enum import Enum


class WeatherCondition(Enum):
    """ARCHITECTURE.md §3.7."""

    CLEAR = "clear"
    PARTLY_CLOUDY = "partly_cloudy"
    CLOUDY = "cloudy"
    OVERCAST = "overcast"
    RAIN = "rain"
    HEAVY_RAIN = "heavy_rain"
    THUNDERSTORM = "thunderstorm"  # -> STORM_SAFE
    HAIL = "hail"  # -> STORM_SAFE
    SNOW = "snow"
    FOG = "fog"
    WINDY = "windy"
    STORM = "storm"  # -> STORM_SAFE (highest priority)


STORM_CONDITIONS: frozenset[WeatherCondition] = frozenset(
    {WeatherCondition.STORM, WeatherCondition.THUNDERSTORM, WeatherCondition.HAIL}
)

# ---------------------------------------------------------------------------
# HA weather entity state alias map
# ---------------------------------------------------------------------------
# HA weather integrations (DWD, OpenWeatherMap, yr.no, Met.no, …) often use
# state strings that do not match WeatherCondition enum values exactly.
# This map translates those aliases so parse_weather_condition() can
# classify them correctly for storm detection and condition-based logic.
#
# Unmapped states (e.g. "exceptional") fall through to None, which is
# the safe default (no condition-based action taken).
_HA_CONDITION_ALIASES: dict[str, WeatherCondition] = {
    # Clear / sun
    "sunny":          WeatherCondition.CLEAR,
    "clear-night":    WeatherCondition.CLEAR,
    # Partial cloud
    "partlycloudy":   WeatherCondition.PARTLY_CLOUDY,
    # Rain
    "rainy":          WeatherCondition.RAIN,
    "snowy-rainy":    WeatherCondition.RAIN,
    "pouring":        WeatherCondition.HEAVY_RAIN,
    # Thunderstorm (DWD uses "lightning" / "lightning-rainy")
    "lightning":      WeatherCondition.THUNDERSTORM,
    "lightning-rainy": WeatherCondition.THUNDERSTORM,
    # Snow
    "snowy":          WeatherCondition.SNOW,
    # Wind variant
    "windy-variant":  WeatherCondition.WINDY,
    # "exceptional" has no safe classification → not listed here → returns None
}

DEFAULT_SOLAR_CONSTANT_WM2 = 1000.0
DEFAULT_STORM_WIND_THRESHOLD_MS = 20.0

# --- wind speed units -------------------------------------------------------
# Factor to metres per second for every unit Home Assistant allows on a weather
# entity (VALID_UNITS_WIND_SPEED).  Beaufort is a scale, not a factor: see
# beaufort_to_ms().  Aliases keep what earlier versions already accepted
# (kmh, kph, mi/h) and the common spellings of knots.
_WIND_UNIT_FACTORS_MS: dict[str, float] = {
    "m/s": 1.0,
    "km/h": 1.0 / 3.6, "kmh": 1.0 / 3.6, "kph": 1.0 / 3.6,
    "mph": 0.44704, "mi/h": 0.44704,
    "kn": 1852.0 / 3600.0, "kt": 1852.0 / 3600.0, "kts": 1852.0 / 3600.0,
    "knot": 1852.0 / 3600.0, "knots": 1852.0 / 3600.0,
    "ft/s": 0.3048,
    "in/s": 0.0254,
    "m/min": 1.0 / 60.0,
    "mm/s": 0.001,
}
_BEAUFORT_UNITS = frozenset({"beaufort", "bft"})
MAX_BEAUFORT = 12.0

# Wind source status values (diagnostics): a source either delivered a usable
# measurement or it did not, and WHY it did not is never "calm".
WIND_MEASURED = "measured"
WIND_NOT_CONFIGURED = "not_configured"
WIND_MISSING = "missing"
WIND_INVALID_UNIT = "invalid_unit"
WIND_INVALID_VALUE = "invalid_value"


def beaufort_to_ms(beaufort: float) -> float:
    """Upper-bound wind speed of a Beaufort reading, in m/s.

    A Beaufort number stands for a RANGE of speeds, and Home Assistant itself
    produces it by rounding to the nearest force.  Using the middle of the
    range would under-report a real wind; SmartShading therefore uses the TOP
    of the range: ``0.836 * (B + 0.5) ** 1.5`` (the standard empirical
    relation, applied to the upper edge of force B).  Examples: force 6 ->
    13.8 m/s (below the 14 m/s default wind threshold), force 7 -> 17.2 m/s,
    force 8 -> 20.7 m/s (storm threshold reached), force 12 -> 36.9 m/s.
    """
    return 0.836 * (beaufort + 0.5) ** 1.5


def effective_wind_ms(speed_ms: float | None, gust_ms: float | None) -> float | None:
    """The wind value every safety rule compares: the HIGHEST of the available
    measurements.  A lower gust can never hide a higher sustained wind (and
    the reverse).  None only when there is no usable measurement at all."""
    values = [v for v in (speed_ms, gust_ms) if v is not None]
    return max(values) if values else None


class WindBand(Enum):
    """Coarse wind situation used to decide when a re-evaluation is needed.

    CLEAR   usable reading below the wind threshold (and no storm condition)
    WIND    effective wind >= wind threshold, below the storm threshold
    STORM   storm weather condition, or effective wind >= storm threshold
    UNKNOWN no usable wind reading and no weather condition
    """

    CLEAR = "clear"
    WIND = "wind"
    STORM = "storm"
    UNKNOWN = "unknown"


def classify_wind_band(
    *,
    wind_speed_ms: float | None,
    wind_gust_ms: float | None,
    condition: "WeatherCondition | None",
    wind_threshold_ms: float,
    storm_wind_threshold_ms: float = DEFAULT_STORM_WIND_THRESHOLD_MS,
) -> tuple[WindBand, float | None]:
    """(band, effective wind) with the exact rules StormEvaluator / WindEvaluator
    apply: effective wind is the highest available measurement (effective_wind_ms);
    storm if the condition is a storm condition or effective wind >= storm
    threshold; wind if effective wind >= wind threshold."""
    effective = effective_wind_ms(wind_speed_ms, wind_gust_ms)
    if condition is None and effective is None:
        return WindBand.UNKNOWN, None
    if (condition is not None and condition in STORM_CONDITIONS) or (
        effective is not None and effective >= storm_wind_threshold_ms
    ):
        return WindBand.STORM, effective
    if effective is None:
        return WindBand.UNKNOWN, None
    if effective >= wind_threshold_ms:
        return WindBand.WIND, effective
    return WindBand.CLEAR, effective


class WeatherEngine:
    """Evaluates the configured weather source (ARCHITECTURE.md §5.3)."""

    @staticmethod
    def calculate_effective_radiation(
        sun_elevation_deg: float,
        cloud_cover_pct: float,
        solar_constant_wm2: float = DEFAULT_SOLAR_CONSTANT_WM2,
    ) -> float:
        """Fallback radiation estimate when no dedicated sensor exists
        (ARCHITECTURE.md §5.3, "Solarstrahlung-Berechnung")."""
        if sun_elevation_deg <= 0.0:
            return 0.0
        cloud_factor = max(0.0, min(1.0, cloud_cover_pct / 100.0)) * 0.85
        return solar_constant_wm2 * math.sin(math.radians(sun_elevation_deg)) * (1.0 - cloud_factor)

    @staticmethod
    def is_storm_condition(
        condition: WeatherCondition,
        wind_gust_ms: float,
        storm_wind_threshold_ms: float = DEFAULT_STORM_WIND_THRESHOLD_MS,
    ) -> bool:
        """ARCHITECTURE.md §4.6 STORM_SAFE entry conditions (weather part)."""
        return condition in STORM_CONDITIONS or wind_gust_ms >= storm_wind_threshold_ms

    @staticmethod
    def parse_weather_condition(raw: str | None) -> WeatherCondition | None:
        """Parse a raw HA weather entity state string into a WeatherCondition.

        Tries the canonical WeatherCondition enum value first, then falls back
        to _HA_CONDITION_ALIASES for provider-specific strings (DWD, OWM, …).
        Never raises: unrecognised or None values become None (fail-safe).
        """
        if raw is None:
            return None
        normalized = raw.strip().lower()
        try:
            return WeatherCondition(normalized)
        except ValueError:
            return _HA_CONDITION_ALIASES.get(normalized)

    @staticmethod
    def parse_numeric_state(raw_value: object) -> float | None:
        """Best-effort parse of a HA entity state/attribute into a float.

        Returns None for `None`, "unknown", "unavailable", empty strings,
        or anything else that cannot be converted - never raises. Used to
        read optional weather/solar sensors (ARCHITECTURE.md §5.3
        "Multi-tier sensor fallback") without crashing the update cycle
        when a sensor is misconfigured or temporarily unavailable.
        """
        if raw_value is None:
            return None
        if isinstance(raw_value, (int, float)):
            return float(raw_value)
        text = str(raw_value).strip().lower()
        if text in ("", "unknown", "unavailable", "none"):
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def normalize_temperature_c(value: float, unit: object) -> float:
        """Normalize an already-parsed numeric temperature reading to °C.

        F20: a dedicated sensor's `unit_of_measurement` reflects whatever unit
        it is CURRENTLY reporting in (e.g. °F on a US-locale Home Assistant
        instance) — Home Assistant does not silently normalize this for a
        custom integration reading `state.state` directly. Only Fahrenheit is
        converted; a missing/unrecognized unit is trusted as already °C,
        matching the behavior every existing (mostly °C) installation already
        relies on — this must never regress a working setup that has no
        `unit_of_measurement` set at all.
        """
        if isinstance(unit, str) and unit.strip().lower() in ("°f", "f", "fahrenheit"):
            return (value - 32.0) * 5.0 / 9.0
        return value

    @staticmethod
    def normalize_wind_speed_ms(
        value: float, unit: object, *, implicit_ms: bool = False,
    ) -> tuple[float | None, str]:
        """Normalize an already-parsed numeric wind-speed reading to m/s.

        Returns ``(value_ms, status)``; ``value_ms`` is None unless status is
        WIND_MEASURED.  Supported units: m/s, km/h, mph, knots, ft/s, in/s,
        m/min, mm/s and Beaufort (upper bound, see beaufort_to_ms; 0..12 only).

        * An explicit unit that is not supported is WIND_INVALID_UNIT: it is
          never assumed to be m/s.
        * A missing/empty unit is read as m/s only when ``implicit_ms`` is
          True.  That is the documented compatibility behaviour for a
          DEDICATED wind sensor (every existing installation relies on it); a
          weather entity always states its unit, so there a missing unit is
          WIND_INVALID_UNIT.
        * NaN, infinity and negative speeds (and Beaufort outside 0..12) are
          WIND_INVALID_VALUE.
        """
        unit_key = unit.strip().lower() if isinstance(unit, str) else None
        if unit_key:
            factor = _WIND_UNIT_FACTORS_MS.get(unit_key)
            beaufort = unit_key in _BEAUFORT_UNITS
            if factor is None and not beaufort:
                return None, WIND_INVALID_UNIT
        elif unit is not None and not isinstance(unit, str):
            return None, WIND_INVALID_UNIT
        elif implicit_ms:
            factor, beaufort = 1.0, False
        else:
            return None, WIND_INVALID_UNIT
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None, WIND_INVALID_VALUE
        if not math.isfinite(number) or number < 0.0:
            return None, WIND_INVALID_VALUE
        if beaufort:
            if number > MAX_BEAUFORT:
                return None, WIND_INVALID_VALUE
            return round(beaufort_to_ms(number), 6), WIND_MEASURED
        result = number * factor
        if not math.isfinite(result):
            return None, WIND_INVALID_VALUE
        # Six decimals (one micrometre per second) keep a reading that is exactly
        # on a threshold (72 km/h = 20 m/s) from falling a rounding error short.
        return round(result, 6), WIND_MEASURED

    #: Illuminance units (lux family) that must never be silently treated as
    #: solar irradiance (W/m²) — visually similar "brightness" sensors are a
    #: realistic misconfiguration, and there is no safe automatic lux→W/m²
    #: estimate (see engines/solar_source.py FB_UNIT_MISMATCH).
    _NON_SOLAR_IRRADIANCE_UNITS = frozenset({"lx", "lux", "klx", "klux"})

    @staticmethod
    def is_plausible_solar_unit(unit: object) -> bool:
        """False only for a unit clearly NOT solar irradiance (lux family).

        True for "w/m²", "w/m2", or a missing/unrecognized unit — deliberately
        permissive by default so an existing sensor with no explicit
        `unit_of_measurement` (the common case today) keeps working exactly
        as before. This is a unit-family sanity check, not a conversion.
        """
        if isinstance(unit, str) and unit.strip().lower() in WeatherEngine._NON_SOLAR_IRRADIANCE_UNITS:
            return False
        return True
