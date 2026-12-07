"""Texts and source boundaries of the wind measurement repair.

The behaviour with a real issue registry is in
tests/real_ha/test_real_ha_wind_availability.py.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "smartshading"
TEXT_FILES = [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]
RUNTIME = (ROOT / "wind_availability_runtime.py").read_text(encoding="utf-8")
KEY = "wind_measurement_unavailable"


def test_there_are_25_text_files() -> None:
    assert len(TEXT_FILES) == 25


@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_every_language_has_the_issue_with_its_placeholders(path) -> None:
    issue = json.loads(path.read_text(encoding="utf-8"))["issues"][KEY]
    assert issue["title"].strip() and "{" not in issue["title"]
    assert issue["description"].count("{zone}") == 1
    assert issue["description"].count("{entities}") == 1
    assert issue["description"].replace("{zone}", "").replace("{entities}", "").count("{") == 0
    assert "SmartShading" in issue["description"]


@pytest.mark.parametrize("path", TEXT_FILES[1:], ids=lambda p: p.name)
def test_no_language_is_left_in_english(path) -> None:
    english = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["issues"][KEY]["description"]
    text = json.loads(path.read_text(encoding="utf-8"))["issues"][KEY]["description"]
    assert (text == english) is (path.stem == "en")


def test_the_english_text_makes_no_safety_promise() -> None:
    text = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["issues"][KEY]["description"]
    assert "cannot guarantee the safety of your hardware" in text
    assert "should not be your only wind protection" in text
    assert "strong wind may not retract them" in text
    # No promise that an earlier protection lasts: a storm hold that rests on the
    # weather condition alone can end while the wind speed is unknown.
    assert "kept until" not in text
    assert "Do not rely on an earlier protective state" in text
    assert "can end while the wind is unknown" in text


# The sentence that claimed an active protection lasts until a measurement returns.
_FORMER_HOLD_PROMISES = (
    "is kept until", "се запазва, докато", "es manté fins", "zůstane, dokud", "bevares, indtil",
    "bleibt bestehen, bis", "διατηρείται έως", "se mantiene hasta", "säilyy, kunnes", "est maintenue jusqu",
    "megmarad, amíg", "viene mantenuta finché", "beholdes til", "blijft bestaan tot", "pozostaje do powrotu",
    "mantém-se até", "se păstrează până", "сохраняется, пока", "zostane, kým", "ostane, dokler",
    "behålls tills", "gelene kadar korunur", "зберігається, доки", "保持到测量值恢复",
)


@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_no_language_promises_that_a_protection_lasts(path) -> None:
    text = json.loads(path.read_text(encoding="utf-8"))["issues"][KEY]["description"]
    assert not [phrase for phrase in _FORMER_HOLD_PROMISES if phrase in text]


@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_every_language_explains_the_missing_source(path) -> None:
    issue = json.loads(path.read_text(encoding="utf-8"))["issues"]["wind_source_missing"]
    assert issue["title"].strip() and "{" not in issue["title"]
    assert issue["description"].count("{zone}") == 1 and issue["description"].count("{") == 1
    assert "SmartShading" in issue["description"]
    english = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["issues"]["wind_source_missing"]
    assert (issue == english) is (path.stem in ("en", "strings"))


@pytest.mark.parametrize("key", ["wind_source_degraded", "wind_source_degraded_hold"])
@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_every_language_explains_the_degraded_sensor(path, key) -> None:
    issue = json.loads(path.read_text(encoding="utf-8"))["issues"][key]
    assert issue["title"].strip() and "{" not in issue["title"]
    assert issue["description"].count("{zone}") == 1
    assert issue["description"].count("{entities}") == 1 and issue["description"].count("{") == 2
    assert "SmartShading" in issue["description"]
    english = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["issues"][key]
    assert (issue["description"] == english["description"]) is (path.stem in ("en", "strings"))


def test_the_english_degraded_texts_say_what_still_works_and_what_is_kept() -> None:
    issues = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))["issues"]
    plain, hold = issues["wind_source_degraded"], issues["wind_source_degraded_hold"]
    assert plain["title"] != hold["title"]
    for issue in (plain, hold):
        description = issue["description"]
        assert "other wind data it can still read" in description
        assert "cannot guarantee the safety of your hardware" in description
        assert "should not be your only wind protection" in description
        assert "still available" not in description and "remains available" not in description
    assert "If no other wind data is available either" in plain["description"]
    assert "cannot end while this sensor delivers no usable value" in hold["description"]
    assert "cannot end" not in plain["description"]


@pytest.mark.parametrize("path", TEXT_FILES, ids=lambda p: p.name)
def test_the_wind_sensor_label_and_help_no_longer_demand_ms(path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    labels = {data[flow]["step"]["weather"]["data"]["wind_speed_sensor_id"] for flow in ("config", "options")}
    assert len(labels) == 1
    label = labels.pop()
    assert "(m/s)" not in label and "(м/с)" not in label and "（m/s）" not in label
    help_text = data["options"]["step"]["weather"]["data_description"]["wind_threshold_ms"]
    for unit in ("km/h", "mph", "kn", "ft/s", "in/s", "m/min", "mm/s"):
        assert unit in help_text or (unit == "km/h" and "км/год" in help_text) \
            or (unit == "km/h" and "км/ч" in help_text)
    for flow in ("config", "options"):
        description = data[flow]["step"]["weather"]["description"]
        assert "m/s" in description or "м/с" in description


def test_the_english_weather_step_explains_conversion_and_the_highest_value() -> None:
    data = json.loads(TEXT_FILES[0].read_text(encoding="utf-8"))
    for flow in ("config", "options"):
        description = data[flow]["step"]["weather"]["description"]
        assert "Wind is the exception" in description
        assert "converted to m/s automatically" in description or "converted to m/s" in description
        assert "highest valid value counts" in description
    assert "converted automatically" in data["config"]["step"]["weather"]["data"]["wind_speed_sensor_id"]


def test_the_repair_takes_no_part_in_decisions_holds_or_dispatch() -> None:
    imported = {
        node.module or "" for node in ast.walk(ast.parse(RUNTIME)) if isinstance(node, ast.ImportFrom)
    }
    assert imported <= {"__future__", "datetime", "typing", "const", "homeassistant.helpers",
                        "homeassistant.core"}
    assert "is_persistent=False" in RUNTIME and "Store(" not in RUNTIME
