"""An absence that is in force survives a restart through the existing learning snapshot.

The coordinator's absence-resume flag (an absence in force that no definitive presence
reading has settled) is one optional boolean in the learning payload: written by the
single snapshot builder, validated strictly on restore, never a second source of truth.
Stub layer: the real serializer, the real restore parser, the real coordinator snapshot
builder and the real adapter on a fake-backed Store.  The restart behaviour itself is
proven against Home Assistant in tests/real_ha/test_real_ha_morning_schedule_eligibility.py.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sys
import types
from datetime import datetime, time as _time, timezone
from pathlib import Path
from typing import Any

import pytest


def _stub(name: str, **attrs: Any) -> types.ModuleType:
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


_HA_STUBS = {
    "homeassistant": _stub("homeassistant"),
    "homeassistant.components": _stub("homeassistant.components"),
    "homeassistant.components.cover": _stub(
        "homeassistant.components.cover",
        CoverEntityFeature=type("CEF", (), {"SET_POSITION": 1, "SET_TILT_POSITION": 2, "OPEN": 4, "CLOSE": 8, "STOP": 16}),
    ),
    "homeassistant.config_entries": _stub("homeassistant.config_entries", ConfigEntry=object),
    "homeassistant.core": _stub(
        "homeassistant.core", HomeAssistant=object, Event=object, callback=lambda fn: fn,
    ),
    "homeassistant.helpers": _stub("homeassistant.helpers"),
    "homeassistant.helpers.entity_registry": _stub("homeassistant.helpers.entity_registry", async_get=lambda *a, **k: None),
    "homeassistant.helpers.event": _stub(
        "homeassistant.helpers.event",
        async_track_state_change_event=lambda hass, entity_id, action: (lambda: None),
        async_track_point_in_time=lambda *a, **k: (lambda: None),
        async_call_later=lambda hass, delay, action: (lambda: None),
    ),
    "homeassistant.util": _stub("homeassistant.util"),
}
for _name, _mod in _HA_STUBS.items():
    sys.modules.setdefault(_name, _mod)

sys.modules["homeassistant.util.dt"] = _stub(
    "homeassistant.util.dt",
    utcnow=lambda: datetime.now(timezone.utc),
    now=lambda: datetime.now(timezone.utc),
    as_utc=lambda dt: dt.astimezone(timezone.utc),
    as_local=lambda dt: dt,
    DEFAULT_TIME_ZONE=timezone.utc,
)


class _CoordBase:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, config_entry=None, name=None, update_interval=None):
        self.hass = hass


sys.modules.setdefault("homeassistant.helpers.update_coordinator", _stub(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=_CoordBase,
    CoordinatorEntity=type("CE", (), {"__class_getitem__": classmethod(lambda cls, x: cls), "__init__": lambda self, c: None}),
))


class _ControllableStore:
    """Keyed storage that persists across construct/discard, with a failure switch."""

    _registry: dict[tuple[int, str], dict | None] = {}
    fail_next_save: bool = False

    def __init__(self, hass, version, key) -> None:
        self._key = (version, key)
        self._registry.setdefault(self._key, None)

    async def async_load(self):
        return self._registry[self._key]

    async def async_save(self, data: dict) -> None:
        if _ControllableStore.fail_next_save:
            _ControllableStore.fail_next_save = False
            raise OSError("simulated real Store.async_save() failure")
        self._registry[self._key] = data


def _install_storage_stub() -> None:
    sys.modules["homeassistant.helpers.storage"] = _stub(
        "homeassistant.helpers.storage", Store=_ControllableStore)


_install_storage_stub()


@pytest.fixture(autouse=True)
def _reinstall_storage_stub():
    _install_storage_stub()
    _ControllableStore._registry.clear()
    _ControllableStore.fail_next_save = False
    yield


sys.modules.pop("custom_components.smartshading.coordinator", None)
from custom_components.smartshading.coordinator import SmartShadingCoordinator  # noqa: E402
from custom_components.smartshading.engines import learning_persistence as lp  # noqa: E402
from custom_components.smartshading.engines.learning_store import LearningStore  # noqa: E402
from custom_components.smartshading.models.lifecycle import (  # noqa: E402
    MorningTrigger, NightDayLifecycleConfig, NightTrigger,
)

NOW = datetime(2026, 12, 1, 23, 0, 0, tzinfo=timezone.utc)
COORDINATOR_SOURCE = (
    Path(__file__).resolve().parents[1] / "custom_components" / "smartshading" / "coordinator.py"
).read_text(encoding="utf-8")


def _make_coord() -> SmartShadingCoordinator:
    hass = types.SimpleNamespace(data={})
    entry = types.SimpleNamespace(entry_id="e1", options={}, data={}, async_on_unload=lambda cb: None)
    lifecycle_config = NightDayLifecycleConfig(
        id="default",
        night_trigger=NightTrigger.FIXED_TIME, night_fixed_time=_time(22, 0), night_position=0,
        morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=_time(6, 30), morning_position=70,
    )
    coord = SmartShadingCoordinator(hass, entry, lifecycle_config=lifecycle_config)
    coord.windows = {}
    coord.zones = {}
    coord.cover_groups = {}
    coord._startup_cycles_remaining = 0
    return coord


def _payload(**kwargs) -> dict:
    return lp.serialize_learning_store(
        LearningStore(), lp.LearningPersistenceConfig(), NOW, **kwargs)


def _restore(data: dict) -> lp.RestoreExtras:
    return lp.deserialize_into_learning_store(
        data, LearningStore(), lp.LearningPersistenceConfig(), NOW)


# ---------------------------------------------------------------------------
# The payload: one optional boolean
# ---------------------------------------------------------------------------

class TestSerialization:
    @pytest.mark.parametrize("flag", [True, False])
    def test_round_trip(self, flag):
        assert _restore(_payload(absence_resume_pending=flag)).absence_resume_pending is flag

    def test_the_key_is_always_written_as_a_boolean(self):
        assert _payload()["absence_resume_pending"] is False
        assert _payload(absence_resume_pending=True)["absence_resume_pending"] is True

    @pytest.mark.parametrize("not_a_bool", ["true", 1, [True], {"a": 1}])
    def test_only_a_real_true_is_written_as_true(self, not_a_bool):
        assert _payload(absence_resume_pending=not_a_bool)["absence_resume_pending"] is False

    def test_the_payload_stays_json_safe(self):
        import json

        assert json.loads(json.dumps(_payload(absence_resume_pending=True)))["absence_resume_pending"] is True


class TestRestoreIsStrict:
    def test_a_payload_written_before_the_field_existed_restores_as_not_pending(self):
        data = _payload(absence_resume_pending=True)
        del data["absence_resume_pending"]
        assert _restore(data).absence_resume_pending is False

    @pytest.mark.parametrize("value,expected", [(True, True), (False, False)])
    def test_real_booleans_are_taken_as_they_are(self, value, expected):
        data = _payload()
        data["absence_resume_pending"] = value
        assert _restore(data).absence_resume_pending is expected

    @pytest.mark.parametrize("corrupt", ["true", "false", "", "0", 0, 1, 2, 1.0, None, [], [True], {}, {"a": 1}])
    def test_a_corrupt_value_does_not_crash_and_is_not_read_as_verified_safe(self, corrupt, caplog):
        data = _payload()
        data["absence_resume_pending"] = corrupt
        with caplog.at_level(logging.WARNING):
            extras = _restore(data)
        assert extras.absence_resume_pending is True, "no bool() coercion: corrupt is not 'no absence'"
        assert any("absence_resume_pending" in r.getMessage() for r in caplog.records)

    def test_a_corrupt_value_leaves_the_rest_of_the_payload_alone(self):
        data = _payload()
        data["absence_resume_pending"] = "garbage"
        data["current_states"] = {"w1": "night_closed"}
        assert _restore(data).current_states == {"w1": "night_closed"}


# ---------------------------------------------------------------------------
# The coordinator's single snapshot builder and the adapter
# ---------------------------------------------------------------------------

class TestSnapshotAndAdapter:
    @pytest.mark.parametrize("flag", [True, False])
    def test_the_snapshot_builder_carries_the_flag(self, flag):
        coord = _make_coord()
        coord._absence_resume_pending = flag
        assert coord._build_save_kwargs()["absence_resume_pending"] is flag

    def test_the_adapter_signature_accepts_what_the_builder_produces(self):
        coord = _make_coord()
        accepted = set(inspect.signature(coord._learning_persistence.async_save).parameters)
        assert set(coord._build_save_kwargs()) <= accepted

    def test_a_saved_flag_is_what_a_new_coordinator_restores(self):
        async def run():
            coord = _make_coord()
            coord._absence_resume_pending = True
            coord._mark_learning_dirty()
            assert await coord._save_learning_snapshot(NOW) is True
            coord2 = _make_coord()
            await coord2._learning_persistence.async_restore(coord2._learning_store, NOW)
            return coord2._learning_persistence.last_restore_extras.absence_resume_pending

        assert asyncio.run(run()) is True

    def test_a_cleared_flag_is_what_a_new_coordinator_restores(self):
        async def run():
            coord = _make_coord()
            coord._absence_resume_pending = True
            coord._mark_learning_dirty()
            await coord._save_learning_snapshot(NOW)
            coord._absence_resume_pending = False
            coord._mark_learning_dirty()
            await coord._save_learning_snapshot(NOW)
            coord2 = _make_coord()
            await coord2._learning_persistence.async_restore(coord2._learning_store, NOW)
            return coord2._learning_persistence.last_restore_extras.absence_resume_pending

        assert asyncio.run(run()) is False

    def test_a_failed_save_keeps_the_flag_dirty_and_the_retry_persists_it(self):
        async def run():
            coord = _make_coord()
            coord._absence_resume_pending = True
            coord._mark_learning_dirty()
            _ControllableStore.fail_next_save = True
            assert await coord._save_learning_snapshot(NOW) is False
            assert coord._learning_dirty is True
            assert await coord._save_learning_snapshot(NOW) is True
            coord2 = _make_coord()
            await coord2._learning_persistence.async_restore(coord2._learning_store, NOW)
            return coord2._learning_persistence.last_restore_extras.absence_resume_pending

        assert asyncio.run(run()) is True

    def test_the_final_flush_writes_the_flag_even_when_nothing_else_was_dirty(self):
        async def run():
            coord = _make_coord()
            coord._absence_resume_pending = True
            await coord.async_flush_learning()
            coord2 = _make_coord()
            await coord2._learning_persistence.async_restore(coord2._learning_store, NOW)
            return coord2._learning_persistence.last_restore_extras.absence_resume_pending

        assert asyncio.run(run()) is True


# ---------------------------------------------------------------------------
# Wiring contracts of the parts only a running Home Assistant executes
# ---------------------------------------------------------------------------

class TestCoordinatorWiring:
    def _restore_block(self) -> str:
        start = COORDINATOR_SOURCE.index('getattr(_extras, "absence_resume_pending", False)')
        return COORDINATOR_SOURCE[start - 200:start + 400]

    def test_the_restore_takes_only_a_real_true_and_only_with_presence_configured(self):
        block = self._restore_block()
        assert 'getattr(_extras, "absence_resume_pending", False) is True' in block
        assert "self._presence_entity_ids" in block
        assert "self._absence_resume_pending = True" in block

    def test_the_restore_sits_in_the_branch_that_keeps_the_payload(self):
        """A payload of a foreign owner is rejected as a whole; its flag must not survive."""
        reject = COORDINATOR_SOURCE.index("stored payload owner mismatch")
        keep = COORDINATOR_SOURCE.index("FAIL-CLOSED ledger restore")
        restore = COORDINATOR_SOURCE.index('getattr(_extras, "absence_resume_pending", False)')
        assert reject < keep < restore

    def test_the_restore_never_clears_a_flag_another_source_armed(self):
        block = self._restore_block()
        assert "self._absence_resume_pending = False" not in block

    def test_a_net_change_requests_a_save_in_the_cycle(self):
        cycle = COORDINATOR_SOURCE.index("_resume_pending_before = self._absence_resume_pending")
        window = COORDINATOR_SOURCE[cycle:cycle + 2600]
        assert "if self._absence_resume_pending is not _resume_pending_before:" in window
        assert window.index("is not _resume_pending_before") > window.index("if absence_active:")
        assert "self._request_important_save()" in window

    def test_the_flag_has_exactly_one_persistence_key(self):
        assert len(re.findall(r'"absence_resume_pending": self\._absence_resume_pending', COORDINATOR_SOURCE)) == 1
        assert len(re.findall(r'_extras, "absence_resume_pending"', COORDINATOR_SOURCE)) == 1
