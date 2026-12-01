"""Per-zone Wind Protection threshold: value handling, storage, shared covers, texts.

The behaviour with real config entries, options flow and coordinators is in
tests/real_ha/test_real_ha_wind_threshold.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.smartshading.config_entry_data import (
    SmartShadingConfigEntryData,
    from_storage_dict,
    to_storage_dict,
)
from custom_components.smartshading.engines import cover_ownership as co
from custom_components.smartshading.engines.cover_ownership import (
    ROLE_ACTIVE,
    ROLE_QUARANTINED,
    ROLE_SAFETY_ONLY,
    CoverOwnershipRegistry,
    build_claims,
    classify,
)
from custom_components.smartshading.engines.weather_engine import DEFAULT_STORM_WIND_THRESHOLD_MS
from custom_components.smartshading.models.behavior_config import (
    DEFAULT_WIND_THRESHOLD_MS,
    MAX_WIND_THRESHOLD_MS,
    MIN_WIND_THRESHOLD_MS,
    BehaviorConfig,
    resolve_wind_threshold_ms,
)

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "smartshading"
TEXT_FILES = [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]
COVER = "cover.terrace"


# ---------------------------------------------------------------------------
# Supported range and handling of stored values
# ---------------------------------------------------------------------------

def test_the_range_keeps_the_previous_default_as_the_maximum_below_storm() -> None:
    assert DEFAULT_WIND_THRESHOLD_MS == MAX_WIND_THRESHOLD_MS == 14.0
    assert BehaviorConfig.__dataclass_fields__["wind_threshold_ms"].default == 14.0
    assert 0 < MIN_WIND_THRESHOLD_MS == 3.0 < MAX_WIND_THRESHOLD_MS
    assert MAX_WIND_THRESHOLD_MS < DEFAULT_STORM_WIND_THRESHOLD_MS == 20.0


@pytest.mark.parametrize("stored, expected", [
    (None, 14.0),
    (14.0, 14.0), (14, 14.0), (8, 8.0), (8.5, 8.5), (3.0, 3.0), ("9.5", 9.5),
    # never more than the default
    (14.1, 14.0), (20, 14.0), (1000, 14.0), ("30", 14.0),
    # a number below the range stays protective instead of jumping up to the default
    (2.9, 3.0), (1, 3.0), (0, 3.0),
    # unreadable values read as the default
    (-1, 14.0), ("", 14.0), ("fast", 14.0), (True, 14.0), (False, 14.0), ([8], 14.0),
    ({"value": 8}, 14.0), (float("nan"), 14.0), (float("inf"), 14.0), (float("-inf"), 14.0),
    (10 ** 400, 14.0),
])
def test_stored_values_never_raise_and_never_exceed_the_default(stored, expected) -> None:
    assert resolve_wind_threshold_ms(stored) == expected


# ---------------------------------------------------------------------------
# Typed storage round trip (used when a window is added)
# ---------------------------------------------------------------------------

def _typed(**extra) -> SmartShadingConfigEntryData:
    return SmartShadingConfigEntryData(name="zone", use_home_location=False, **extra)


def test_an_unconfigured_zone_gets_no_new_key() -> None:
    stored = to_storage_dict(_typed())
    assert "wind_threshold_ms" not in stored
    assert "wind_threshold_ms" not in to_storage_dict(from_storage_dict(stored))


@pytest.mark.parametrize("value", [8.0, 14.0, 3.0, "fast", 99])
def test_a_stored_value_survives_the_round_trip_unchanged(value) -> None:
    stored = {**to_storage_dict(_typed()), "wind_threshold_ms": value}
    assert to_storage_dict(from_storage_dict(stored))["wind_threshold_ms"] == value


# ---------------------------------------------------------------------------
# Shared covers
# ---------------------------------------------------------------------------

def _data(hardware="awning", threshold=None):
    data = {
        "zones": [{"id": "z", "name": "Zone", "execution": {"active_control_enabled": True}}],
        "windows": [{"id": "w", "name": "Window", "zone_id": "z", "cover_group_id": "cg",
                     "azimuth": 180.0}],
        "cover_groups": [{"id": "cg", "window_id": "w", "cover_ids": [COVER],
                          "hardware_type": hardware, "sync_mode": "synchronous"}],
    }
    if threshold is not None:
        data["wind_threshold_ms"] = threshold
    return data


def _claims(*datas):
    return build_claims([(f"e{i}", f"Entry {i}", data) for i, data in enumerate(datas, 1)])


@pytest.mark.parametrize("first, second", [(None, None), (None, 14.0), (14.0, 99), (8, "8.0")])
def test_equal_effective_thresholds_stay_an_identical_duplicate(first, second) -> None:
    res = classify(_claims(_data(threshold=first), _data(threshold=second)))
    assert res.covers[COVER].kind == co.KIND_IDENTICAL
    assert res.wind_floor("e1", "w", COVER) is None


@pytest.mark.parametrize("first, second, floor", [(None, 8.0, 8.0), (8.0, None, 8.0), (12.0, 6.0, 6.0)])
def test_different_awning_thresholds_conflict_and_the_lowest_one_applies(first, second, floor) -> None:
    res = classify(_claims(_data(threshold=first), _data(threshold=second)))
    own = res.covers[COVER]
    assert own.kind == co.KIND_CONFLICT and own.aspects == (co.ASPECT_SAFETY,) and own.safety_ok
    assert res.role("e1", "w", COVER) == ROLE_SAFETY_ONLY        # one deterministic Safety sender
    assert res.role("e2", "w", COVER) == ROLE_QUARANTINED
    assert res.wind_floor("e1", "w", COVER) == floor              # ... with the strictest threshold
    assert res.wind_floor("e1", "other", COVER) is None
    assert res.wind_floor("e1", "w", "cover.unrelated") is None


@pytest.mark.parametrize("hardware", ["roller_shutter", "venetian_blind", "exterior_screen", "generic"])
def test_thresholds_do_not_matter_for_covers_without_wind_protection(hardware) -> None:
    res = classify(_claims(_data(hardware, 5.0), _data(hardware, None)))
    assert res.covers[COVER].kind == co.KIND_IDENTICAL
    assert all(claim.wind_threshold_ms is None for claim in res.covers[COVER].claims)


def test_the_safety_sender_is_notified_when_only_the_floor_changes() -> None:
    registry = CoverOwnershipRegistry()
    seen: list[str] = []
    registry.update(_claims(_data(), _data(threshold=10.0)))
    registry.add_listener("e1", lambda: seen.append("e1"))
    registry.update(_claims(_data(), _data(threshold=10.0)))
    assert seen == []
    registry.update(_claims(_data(), _data(threshold=7.0)))      # roles unchanged, floor lower
    assert seen == ["e1"] and registry.wind_floor("e1", "w", COVER) == 7.0
    assert registry.role("e1", "w", COVER) == ROLE_SAFETY_ONLY
    registry.update(_claims(_data()))                              # the other assignment is gone
    assert seen == ["e1", "e1"] and registry.role("e1", "w", COVER) == ROLE_ACTIVE
    assert registry.wind_floor("e1", "w", COVER) is None


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_every_language_labels_the_threshold_with_unit_range_and_scope(path) -> None:
    page = json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["weather"]
    label, help_text = page["data"]["wind_threshold_ms"], page["data_description"]["wind_threshold_ms"]
    assert label and ("m/s" in label or "м/с" in label)
    for fact in ("14", "20", "km/h"):
        assert fact in help_text or fact == "km/h" and "км/" in help_text, (path.name, fact)


def test_the_english_help_names_the_manufacturer_guidance_and_makes_no_certification_claim() -> None:
    page = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["options"]["step"]["weather"]
    help_text = page["data_description"]["wind_threshold_ms"]
    assert "manufacturer's guidance" in help_text and "only be set lower" in help_text
    assert "certif" not in help_text.lower() and "safe limit" not in help_text.lower()
