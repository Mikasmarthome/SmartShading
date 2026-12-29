"""T17 — forecast_scheduler.py startup-task tracking.

Prior to T17, async_setup_forecast_learning() fired its two immediate
first-run callbacks via a bare hass.async_create_task(...) — untracked by
anything: not entry-scoped (so HA's own entry-unload machinery never saw
it), and not coordinator-tracked either. It could keep running past
unload/removal.

T17 fix: the two startup tasks are now created via a background-task
factory tied to the config entry (entry.async_create_background_task in
production, injectable via _create_background_task for tests), and the two
returned cancel callables also cancel the corresponding startup task.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.smartshading.engines import forecast_scheduler
from custom_components.smartshading.engines.forecast_ha_adapter import async_fetch_forecast_entries
from custom_components.smartshading.models.forecast_store import ForecastLearningStore


def _make_hass() -> MagicMock:
    hass = MagicMock()
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=None)
    return hass


class TestStartupTasksAreEntryTrackedNotBareHassTask:
    def test_startup_tasks_use_injected_background_task_factory_not_bare_hass_task(self):
        hass = _make_hass()
        entry = MagicMock()
        store = ForecastLearningStore.empty()
        adapter = MagicMock()
        created = []

        def _fake_create_bg_task(coro, name):
            created.append(name)
            return asyncio.ensure_future(coro)

        async def scenario():
            def _fake_track_interval(hass, cb, interval):
                return lambda: None

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock())
                mp.setattr(forecast_scheduler, "async_collect_reality_cycle", AsyncMock())
                result = await forecast_scheduler.async_setup_forecast_learning(
                    hass, entry, store, adapter,
                    forecast_entity_id="weather.home",
                    temp_entity_id=None, cloud_entity_id=None, solar_entity_id=None,
                    _track_interval=_fake_track_interval,
                    _create_background_task=_fake_create_bg_task,
                )
            # hass.async_create_task must NEVER be called directly by this module.
            hass.async_create_task.assert_not_called()
            assert created == [
                "smartshading_forecast_startup", "smartshading_forecast_reality_startup",
            ]
            return result

        result = asyncio.run(scenario())
        assert result is not None

    def test_production_default_ties_startup_tasks_to_the_entry(self):
        """Without injection (production path), the factory must go through
        entry.async_create_background_task — not a bare hass call."""
        hass = _make_hass()
        entry = MagicMock()
        entry.async_create_background_task = MagicMock(
            side_effect=lambda hass, coro, name: asyncio.ensure_future(coro))
        store = ForecastLearningStore.empty()
        adapter = MagicMock()

        async def scenario():
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock())
                mp.setattr(forecast_scheduler, "async_collect_reality_cycle", AsyncMock())
                def _fake_track_interval(hass, cb, interval):
                    return lambda: None
                await forecast_scheduler.async_setup_forecast_learning(
                    hass, entry, store, adapter,
                    forecast_entity_id="weather.home",
                    temp_entity_id=None, cloud_entity_id=None, solar_entity_id=None,
                    _track_interval=_fake_track_interval,
                )
            assert entry.async_create_background_task.call_count == 2
            hass.async_create_task.assert_not_called()

        asyncio.run(scenario())

    def test_cancel_callables_also_cancel_the_startup_task(self):
        hass = _make_hass()
        entry = MagicMock()
        store = ForecastLearningStore.empty()
        adapter = MagicMock()
        tasks = []

        def _fake_create_bg_task(coro, name):
            t = asyncio.ensure_future(coro)
            tasks.append(t)
            return t

        async def scenario():
            def _fake_track_interval(hass, cb, interval):
                return lambda: None

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock())
                mp.setattr(forecast_scheduler, "async_collect_reality_cycle", AsyncMock())
                cancel_forecast, cancel_reality = await forecast_scheduler.async_setup_forecast_learning(
                    hass, entry, store, adapter,
                    forecast_entity_id="weather.home",
                    temp_entity_id=None, cloud_entity_id=None, solar_entity_id=None,
                    _track_interval=_fake_track_interval,
                    _create_background_task=_fake_create_bg_task,
                )
            assert len(tasks) == 2
            cancel_forecast()
            cancel_reality()
            await asyncio.gather(*tasks, return_exceptions=True)
            assert all(t.cancelled() or t.done() for t in tasks)

        asyncio.run(scenario())

    def test_inactive_forecast_learning_creates_no_tasks(self):
        hass = _make_hass()
        entry = MagicMock()
        store = ForecastLearningStore.empty()
        adapter = MagicMock()

        result = asyncio.run(forecast_scheduler.async_setup_forecast_learning(
            hass, entry, store, adapter,
            forecast_entity_id=None,  # inactive
            temp_entity_id=None, cloud_entity_id=None, solar_entity_id=None,
        ))

        assert result is None
        hass.async_create_task.assert_not_called()
        entry.async_create_background_task.assert_not_called()


class TestTemperaturesAreCollectedInCelsius:
    """Forecast and measurement are compared in °C, whatever unit they arrive in."""

    @staticmethod
    def _hass(**states):
        hass = _make_hass()
        by_id = {eid.replace("__", "."): SimpleNamespace(state=state, attributes=attrs)
                 for eid, (state, attrs) in states.items()}
        hass.states.get = MagicMock(side_effect=by_id.get)
        return hass

    @pytest.mark.parametrize("unit, raw, expected", [
        ("°F", 68, 20.0), ("°C", 20, 20.0), (None, 20, 20.0),
    ])
    def test_forecast_of_the_weather_entity(self, unit, raw, expected):
        attrs = {} if unit is None else {"temperature_unit": unit}
        hass = self._hass(weather__home=("sunny", attrs))
        hass.services.async_call = AsyncMock(return_value={"weather.home": {"forecast": [
            {"datetime": "2026-06-15T13:00:00+00:00", "temperature": raw, "cloud_coverage": 40},
            {"datetime": "2026-06-15T14:00:00+00:00", "cloud_coverage": 50}]}})
        entries = asyncio.run(async_fetch_forecast_entries(
            hass, "weather.home", datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)))
        assert entries[0].temperature == pytest.approx(expected)
        assert entries[0].cloud_coverage == 40
        assert entries[1].temperature is None

    @pytest.mark.parametrize("unit, raw, expected", [
        ("°F", "68", 20.0), ("°C", "20", 20.0), (None, "20", 20.0), ("°F", "unavailable", None),
    ])
    def test_measured_outdoor_temperature(self, unit, raw, expected):
        attrs = {} if unit is None else {"unit_of_measurement": unit}
        hass = self._hass(sensor__outdoor=(raw, attrs),
                          sensor__cloud=("68", {"unit_of_measurement": "%"}))
        collected = AsyncMock()

        async def scenario():
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(forecast_scheduler, "async_collect_forecast_cycle", AsyncMock())
                mp.setattr(forecast_scheduler, "async_collect_reality_cycle", collected)
                tasks = []
                await forecast_scheduler.async_setup_forecast_learning(
                    hass, MagicMock(), ForecastLearningStore.empty(), MagicMock(),
                    forecast_entity_id="weather.home", temp_entity_id="sensor.outdoor",
                    cloud_entity_id="sensor.cloud", solar_entity_id=None,
                    _track_interval=lambda *_a: (lambda: None),
                    _create_background_task=lambda coro, _name: tasks.append(
                        asyncio.ensure_future(coro)) or tasks[-1])
                await asyncio.gather(*tasks)

        asyncio.run(scenario())
        got = collected.await_args.kwargs
        assert got["temperature"] == (None if expected is None else pytest.approx(expected))
        assert got["cloud_coverage"] == 68.0
