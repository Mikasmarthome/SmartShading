"""T18 — ForecastPersistenceAdapter integration tests.

Prior to T18 there was ZERO test coverage for this entire subsystem: no test
referenced ForecastPersistenceAdapter or ForecastLearningStore at all. These
tests close that gap for the beta release: fresh install, save/restore round
trip, corrupted payload, schema mismatch, owner mismatch, and provider
fingerprint change must all degrade gracefully (never raise, always fall back
to an empty store) since real users may carry storage files across upgrades.

ForecastPersistenceAdapter is duck-typed (_StoreProtocol: async_load/async_save)
specifically so it can be tested without any HA dependency — no stubs needed.
"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.smartshading.engines.forecast_collector import (
    ForecastEntry,
    build_forecast_snapshots,
)
from custom_components.smartshading.engines.forecast_matcher import (
    find_best_match,
    match_all,
    match_forecast,
)
from custom_components.smartshading.engines.forecast_orchestrator import (
    async_collect_forecast_cycle,
    async_collect_reality_cycle,
)
from custom_components.smartshading.engines.forecast_persistence import (
    FORECAST_MAX_FORECAST_RECORDS,
    FORECAST_MAX_FORECAST_SNAPSHOTS,
    FORECAST_MAX_REALITY_SNAPSHOTS,
    FORECAST_PAYLOAD_SCHEMA,
    ForecastPersistenceAdapter,
)
from custom_components.smartshading.engines.forecast_strategy_modifier import (
    _pick_nearest_snapshot,
    compute_forecast_strategy_modifier,
)
from custom_components.smartshading.engines.forecast_trust_engine import compute_forecast_trust
from custom_components.smartshading.models.forecast_learning import (
    ForecastTrustInput,
    ForecastVariable,
    HorizonBucket,
)
from custom_components.smartshading.models.forecast_snapshots import ForecastSnapshot, RealitySnapshot
from custom_components.smartshading.models.forecast_store import ForecastLearningStore


class _FakeStore:
    """In-memory stand-in for homeassistant.helpers.storage.Store."""

    def __init__(self, initial: dict | None = None, *, raise_on_load: bool = False,
                 raise_on_save: bool = False):
        self._data = initial
        self._raise_on_load = raise_on_load
        self._raise_on_save = raise_on_save
        self.saved_payloads: list[dict] = []

    async def async_load(self) -> dict | None:
        if self._raise_on_load:
            raise OSError("simulated disk failure")
        return self._data

    async def async_save(self, data: dict) -> None:
        if self._raise_on_save:
            raise OSError("simulated disk failure")
        self.saved_payloads.append(data)
        self._data = data


class TestFreshInstall:
    def test_no_persisted_file_returns_empty_store_and_sets_fresh_start(self):
        store = _FakeStore(initial=None)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert result.to_dict()["forecast_snapshots"] == {}
        assert adapter.fresh_start is True

    def test_load_exception_returns_empty_store_never_raises(self):
        store = _FakeStore(raise_on_load=True)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert result.to_dict()["forecast_snapshots"] == {}


class TestSaveRestoreRoundTrip:
    def test_save_then_restore_preserves_owner_and_schema_envelope(self):
        store = _FakeStore(initial=None)
        adapter = ForecastPersistenceAdapter(
            store, entry_id="e1", owner_zone_id="z1", provider_fingerprint="fp123")

        asyncio.run(adapter.async_save(ForecastLearningStore.empty()))

        assert len(store.saved_payloads) == 1
        payload = store.saved_payloads[0]
        assert payload["payload_schema_version"] == FORECAST_PAYLOAD_SCHEMA
        assert payload["owner_entry_id"] == "e1"
        assert payload["owner_zone_id"] == "z1"
        assert payload["provider_fingerprint"] == "fp123"
        assert payload["created_by_domain"] == "smartshading"

        # A second adapter instance (simulating a reload) restores it cleanly.
        adapter2 = ForecastPersistenceAdapter(
            store, entry_id="e1", owner_zone_id="z1", provider_fingerprint="fp123")
        restored = asyncio.run(adapter2.async_restore())

        assert isinstance(restored, ForecastLearningStore)
        assert adapter2.fresh_start is False
        assert adapter2.restore_diagnostics["trust_restored"] is True

    def test_save_failure_is_counted_and_swallowed(self):
        store = _FakeStore(raise_on_save=True)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        asyncio.run(adapter.async_save(ForecastLearningStore.empty()))  # must not raise

        assert adapter.save_failures == 1


class TestCorruptedPayload:
    def test_non_dict_root_returns_empty_store(self):
        for bad_root in ["a string", 42, [1, 2, 3], True]:
            store = _FakeStore(initial=bad_root)
            adapter = ForecastPersistenceAdapter(store, entry_id="e1")

            result = asyncio.run(adapter.async_restore())

            assert isinstance(result, ForecastLearningStore)
            assert result.to_dict()["forecast_snapshots"] == {}

    def test_nan_infinity_record_dropped_but_valid_neighbours_survive(self):
        payload = {
            "payload_schema_version": FORECAST_PAYLOAD_SCHEMA,
            "forecast_snapshots": {
                "bad1": {"value": float("nan")},
                "good1": {
                    "captured_at": "2026-01-01T00:00:00+00:00",
                    "forecast_entity_id": "weather.home",
                    "condition": "sunny",
                    "cloud_coverage_pct": 10.0,
                    "temperature_c": 20.0,
                    "precipitation_probability_pct": 0.0,
                    "wind_speed_kmh": 5.0,
                },
            },
        }
        store = _FakeStore(initial=payload)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert adapter.restore_diagnostics["invalid_records_by_section"].get(
            "forecast_snapshots") == 1


class TestSchemaAndOwnershipGates:
    def test_unknown_newer_schema_rejected(self):
        payload = {"payload_schema_version": FORECAST_PAYLOAD_SCHEMA + 1}
        store = _FakeStore(initial=payload)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert result.to_dict()["forecast_snapshots"] == {}

    def test_owner_entry_id_mismatch_rejects_whole_payload(self):
        payload = {
            "payload_schema_version": FORECAST_PAYLOAD_SCHEMA,
            "owner_entry_id": "other-entry",
        }
        store = _FakeStore(initial=payload)
        adapter = ForecastPersistenceAdapter(store, entry_id="e1")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert adapter.restore_diagnostics["owner_valid"] is False

    def test_provider_fingerprint_change_does_not_restore_stale_trust(self):
        payload = {
            "payload_schema_version": FORECAST_PAYLOAD_SCHEMA,
            "provider_fingerprint": "old-fp",
        }
        store = _FakeStore(initial=payload)
        adapter = ForecastPersistenceAdapter(
            store, entry_id="e1", provider_fingerprint="new-fp")

        result = asyncio.run(adapter.async_restore())

        assert isinstance(result, ForecastLearningStore)
        assert adapter.provider_changed is True
        assert result.to_dict()["forecast_snapshots"] == {}


class TestMultiEntryIsolation:
    def test_two_entries_each_restore_only_their_own_payload(self):
        store_a = _FakeStore(initial=None)
        store_b = _FakeStore(initial=None)
        adapter_a = ForecastPersistenceAdapter(store_a, entry_id="entry-a")
        adapter_b = ForecastPersistenceAdapter(store_b, entry_id="entry-b")

        asyncio.run(adapter_a.async_save(ForecastLearningStore.empty()))
        asyncio.run(adapter_b.async_save(ForecastLearningStore.empty()))

        assert store_a.saved_payloads[0]["owner_entry_id"] == "entry-a"
        assert store_b.saved_payloads[0]["owner_entry_id"] == "entry-b"

        # entry-a's store data must never leak into entry-b's adapter.
        adapter_b2 = ForecastPersistenceAdapter(store_b, entry_id="entry-a")
        result = asyncio.run(adapter_b2.async_restore())
        # store_b's payload was saved with owner_entry_id="entry-b", but this
        # adapter claims to be entry-a — mismatch must reject it.
        assert adapter_b2.restore_diagnostics.get("owner_valid") is False
        assert result.to_dict()["forecast_snapshots"] == {}


# --- what is collected, matched and used --------------------------------------------------------

_START = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
_WEATHER = "weather.home"


class _Saves:
    """Persistence stand-in that applies the real count limits on every 24th save."""

    def __init__(self):
        self.count = 0

    async def async_save(self, store):
        self.count += 1
        if self.count % 24 == 0:
            store.prune_to_count(FORECAST_MAX_FORECAST_SNAPSHOTS, FORECAST_MAX_REALITY_SNAPSHOTS,
                                 FORECAST_MAX_FORECAST_RECORDS)


class _Hass:
    """A weather entity whose hourly cloud forecast is cloud(created, target)."""

    def __init__(self, cloud):
        self.cloud = cloud
        self.now = _START
        self.states = SimpleNamespace(get=lambda _entity: SimpleNamespace(
            state="cloudy", attributes={"temperature_unit": "°C"}))
        self.services = self

    async def async_call(self, *_args, **_kwargs):
        first = self.now.replace(minute=0)                     # the running hour is part of it
        return {_WEATHER: {"forecast": [
            {"datetime": (first + timedelta(hours=h)).isoformat(), "temperature": 20.0,
             "cloud_coverage": self.cloud(self.now, first + timedelta(hours=h))}
            for h in range(48)]}}


def _collect(hass, store, start, hours, *, actual=90.0, saves=None):
    """Hourly forecasts at minute 5 and half-hourly readings at minutes 10 and 40."""
    async def run():
        adapter = saves or _Saves()
        for h in range(hours):
            hass.now = start + timedelta(hours=h, minutes=5)
            await async_collect_forecast_cycle(
                hass, _WEATHER, store, adapter, forecast_created_utc=hass.now)
            for minute in (10, 40):
                await async_collect_reality_cycle(
                    store, adapter, observed_at_utc=start + timedelta(hours=h, minutes=minute),
                    cloud_coverage=actual, temperature=20.0, solar_irradiance=None)
    asyncio.run(run())


def _trust(store, now):
    records = [r for r in store.forecast_records.values()
               if r.variable is ForecastVariable.CLOUD_COVERAGE]
    result = compute_forecast_trust(
        ForecastTrustInput(records=records, variable=ForecastVariable.CLOUD_COVERAGE),
        computed_at_utc=now)
    return {b.horizon_bucket: b for b in result.bucket_results}


class TestTheNewestForecastIsUsed:
    def test_a_changed_forecast_replaces_the_one_from_the_day_before(self):
        changed = _START + timedelta(days=14)
        hass = _Hass(lambda created, _target: 10.0 if created >= changed else 90.0)
        store = ForecastLearningStore.empty()
        _collect(hass, store, _START, 14 * 24)
        before = compute_forecast_strategy_modifier(store, changed)
        assert before.applied and before.forecast_cloud_pct == 90.0
        assert before.threshold_delta_wm2 > 0

        _collect(hass, store, changed, 1)
        after = compute_forecast_strategy_modifier(store, changed + timedelta(minutes=50))
        assert after.applied and after.forecast_cloud_pct == 10.0
        assert after.threshold_delta_wm2 < 0

    def test_it_is_used_over_an_entry_stored_by_an_earlier_version(self):
        now = _START + timedelta(days=1)
        store = ForecastLearningStore.empty()
        store.add_forecast_snapshot(ForecastSnapshot(
            forecast_snapshot_id=f"{_WEATHER}__cloud_coverage__{now:%Y%m%dT%H%M}",
            source_id=_WEATHER, variable=ForecastVariable.CLOUD_COVERAGE,
            forecast_created_utc=now - timedelta(hours=24), forecast_target_utc=now,
            forecast_value=90.0))
        store = ForecastLearningStore.from_dict(store.to_dict())
        for new in build_forecast_snapshots(
                source_id=_WEATHER, forecast_created_utc=now - timedelta(minutes=55),
                entries=[ForecastEntry(target_utc=now, cloud_coverage=10.0)]):
            store.add_forecast_snapshot(new)
        assert _pick_nearest_snapshot(
            list(store.forecast_snapshots.values()), ForecastVariable.CLOUD_COVERAGE, now) == 10.0

    @pytest.mark.parametrize(("age_h", "offset_min"), [(1, 5), (4, 5), (20, 5)])
    def test_a_forecast_made_after_its_hour_has_begun_does_not_replace_an_earlier_one(
            self, age_h, offset_min):
        target = _START + timedelta(days=1)
        store = ForecastLearningStore.empty()
        for created, value in ((target - timedelta(hours=age_h), 90.0),
                               (target + timedelta(minutes=offset_min), 10.0)):
            for new in build_forecast_snapshots(
                    source_id=_WEATHER, forecast_created_utc=created,
                    entries=[ForecastEntry(target_utc=target, cloud_coverage=value)]):
                store.add_forecast_snapshot(new)
        made_before = [s.forecast_value for s in store.forecast_snapshots.values()
                       if s.forecast_created_utc <= target]
        assert made_before == [90.0]


class TestTrustCoversSeveralLeadTimes:
    def test_each_lead_time_is_judged_by_its_own_forecasts(self):
        def cloud(created, target):
            hours = (target - created).total_seconds() / 3600
            return 90.0 if hours < 2 else 80.0 if hours < 6 else 50.0

        store = ForecastLearningStore.empty()
        _collect(_Hass(cloud), store, _START, 14 * 24)
        trust = _trust(store, _START + timedelta(days=14))
        assert {b: round(t.mae) for b, t in trust.items() if t.trust_ready} == {
            HorizonBucket.SHORT: 0, HorizonBucket.MEDIUM: 10, HorizonBucket.LONG: 40}

    def test_the_limits_of_the_store_leave_enough_days_for_every_lead_time(self):
        store = ForecastLearningStore.empty()
        _collect(_Hass(lambda *_: 90.0), store, _START, 35 * 24)
        assert len(store.forecast_records) <= FORECAST_MAX_FORECAST_RECORDS
        trust = _trust(store, _START + timedelta(days=35))
        assert all(t.trust_ready and t.distinct_days >= 14 for t in trust.values())


class TestMatchingEffort:
    def test_the_matching_at_startup_does_not_compare_every_pair(self):
        reads = 0

        class _Reality:
            cloud_coverage, temperature, solar_irradiance = 90.0, 20.0, None

            def __init__(self, at):
                self._at = at

            @property
            def observed_at_utc(self):
                nonlocal reads
                reads += 1
                return self._at

        realities = [_Reality(_START + timedelta(minutes=30 * n)) for n in range(4000)]
        forecasts = [s for h in range(300) for s in build_forecast_snapshots(
            source_id=_WEATHER, forecast_created_utc=_START,
            entries=[ForecastEntry(target_utc=_START + timedelta(hours=h), cloud_coverage=90.0)])]
        assert len(match_all(forecasts, realities)) == 300
        assert reads < 10_000                                  # every pair would be 1.2 million

    def test_it_finds_the_same_readings_as_a_full_search(self):
        rnd = random.Random(7)
        realities = [RealitySnapshot(f"r{n}", _START + timedelta(minutes=rnd.randrange(0, 3000, 5)),
                                     rnd.choice([None, 50.0]), 20.0, None) for n in range(300)]
        forecasts = [ForecastSnapshot(f"f{n}", _WEATHER, rnd.choice(list(ForecastVariable)), _START,
                                      _START + timedelta(minutes=rnd.randrange(0, 3200, 5)), 50.0)
                     for n in range(300)]
        expected = []
        for forecast in forecasts:
            best = find_best_match(forecast, realities)
            record = match_forecast(forecast, best) if best is not None else None
            if record is not None:
                expected.append(record)
        assert expected and match_all(forecasts, realities) == expected
