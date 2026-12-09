"""Learning Store written by v1.1.13 is restored by the current code.

``fixtures/learning_store_v1_1_13.json`` was produced by the real v1.1.13
``serialize_learning_store`` (tag v1.1.13) with three transitions for ``w1``, one
for ``w2``, a current state and an active override.  Two retired sections
(``strategy_experiments``, ``persistent_strategy_adoptions``) were added with a
record each, as an older store with strategy data would carry them.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "learning_store_v1_1_13.json"


class _FakeHAStore:
    _registry: dict = {}

    def __init__(self, hass, version, key):
        self._key = (version, key)
        self._registry.setdefault(self._key, None)

    async def async_load(self):
        return copy.deepcopy(self._registry[self._key])

    async def async_save(self, data):
        self._registry[self._key] = copy.deepcopy(data)


@pytest.fixture(autouse=True)
def _storage_stub():
    mod = types.ModuleType("homeassistant.helpers.storage")
    mod.Store = _FakeHAStore
    sys.modules["homeassistant.helpers.storage"] = mod
    sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    _FakeHAStore._registry = {}
    yield


from custom_components.smartshading.engines.learning_persistence import (  # noqa: E402
    LearningPersistenceAdapter,
    LearningPersistenceConfig,
    LearningStore,
)

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _payload() -> dict:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _adapter(entry_id: str) -> LearningPersistenceAdapter:
    return LearningPersistenceAdapter(
        hass=object(), config=LearningPersistenceConfig(), entry_id=entry_id)


def _seed(entry_id: str, payload) -> None:
    _FakeHAStore._registry[(1, f"smartshading_learning_{entry_id}")] = payload


def _restore(entry_id: str, payload):
    _seed(entry_id, payload)
    adapter, store = _adapter(entry_id), LearningStore()
    asyncio.run(adapter.async_restore(store, _NOW))
    return adapter, store


def test_fixture_is_a_v1_1_13_schema_2_payload():
    data = _payload()
    assert data["version"] == 1 and data["schema_version"] == 2
    assert data["strategy_experiments"] and data["persistent_strategy_adoptions"]


def test_compatible_learned_data_is_retained():
    adapter, store = _restore("e1", _payload())
    assert adapter.fresh_start is False
    assert adapter.migration_dirty is False          # schema 2: nothing to migrate
    assert len(store.get_transitions("w1")) == 3
    assert len(store.get_transitions("w2")) == 1
    extras = adapter.last_restore_extras
    assert extras.current_states == {"w1": "normal_shade"}
    assert extras.active_overrides == [{"window_id": "w1", "position": 30}]
    assert extras.owner_entry_id == "entry-A"


def test_retired_strategy_sections_are_ignored_not_fatal():
    adapter, _store = _restore("e1", _payload())
    extras = adapter.last_restore_extras
    assert not hasattr(extras, "strategy_experiments")
    assert not hasattr(extras, "persistent_strategy_adoptions")


def test_new_sections_default_safely_for_an_old_payload():
    adapter, _store = _restore("e1", _payload())
    extras = adapter.last_restore_extras
    assert extras.assumed_state == {}
    assert extras.cover_stop_holds == {}
    assert extras.morning_last_processed == {}
    assert extras.night_last_started == {}
    assert extras.absence_resume_pending is False


def test_save_and_restore_again_is_idempotent_and_drops_retired_sections():
    adapter, store = _restore("e1", _payload())
    asyncio.run(adapter.async_save(store, {"w1", "w2"}, _NOW))
    first = copy.deepcopy(_FakeHAStore._registry[(1, "smartshading_learning_e1")])
    assert "strategy_experiments" not in first
    assert "persistent_strategy_adoptions" not in first

    adapter2, store2 = _adapter("e1"), LearningStore()
    asyncio.run(adapter2.async_restore(store2, _NOW))
    assert len(store2.get_transitions("w1")) == 3
    asyncio.run(adapter2.async_save(store2, {"w1", "w2"}, _NOW))
    second = _FakeHAStore._registry[(1, "smartshading_learning_e1")]
    assert first["windows"] == second["windows"]


def test_inactive_window_data_is_not_lost_by_a_save():
    adapter, store = _restore("e1", _payload())
    asyncio.run(adapter.async_save(store, {"w1"}, _NOW))
    saved = _FakeHAStore._registry[(1, "smartshading_learning_e1")]
    assert len(saved["windows"]["w1"]["transitions"]) == 3


def test_a_malformed_record_is_skipped_and_the_rest_survives():
    data = _payload()
    data["windows"]["w1"]["transitions"].append({"timestamp": "garbage"})
    data["windows"]["w1"]["transitions"].append("not-a-dict")
    _adapter_, store = _restore("e1", data)
    assert len(store.get_transitions("w1")) == 3
    assert len(store.get_transitions("w2")) == 1


def test_malformed_strategy_section_does_not_break_the_restore():
    data = _payload()
    data["strategy_experiments"] = "broken"
    data["persistent_strategy_adoptions"] = 7
    _adapter_, store = _restore("e1", data)
    assert len(store.get_transitions("w1")) == 3


def test_an_unknown_newer_schema_loads_nothing_and_changes_nothing():
    data = _payload()
    data["schema_version"] = 9
    adapter, store = _restore("e1", data)
    assert store.get_transitions("w1") == []
    assert _FakeHAStore._registry[(1, "smartshading_learning_e1")]["schema_version"] == 9


def test_another_entry_is_never_touched():
    _seed("other", {"version": 1, "schema_version": 2, "windows": {}})
    _restore("e1", _payload())
    assert _FakeHAStore._registry[(1, "smartshading_learning_other")] == {
        "version": 1, "schema_version": 2, "windows": {}}


def test_restore_does_not_write_by_itself():
    seeded = _payload()
    _seed("e1", copy.deepcopy(seeded))
    adapter, store = _adapter("e1"), LearningStore()
    asyncio.run(adapter.async_restore(store, _NOW))
    assert _FakeHAStore._registry[(1, "smartshading_learning_e1")] == seeded
