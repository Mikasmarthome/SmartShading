"""Official HA diagnostics download: embedded support + research export.

Both exports are parts of the Home Assistant diagnostics download of one zone and
contain that zone only.  They share a single hard byte budget, keep their fixed overviews, trim the history lists
fairly across zones (newest first), report truthful truncation metadata, never
repeat the same decision history twice, stay privacy-safe and JSON-safe, never
touch the learning store, and hand control back to the event loop between zones.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.smartshading.engines import embedded_exports as ee
from custom_components.smartshading.engines.export_budget import json_size
from custom_components.smartshading.engines.learning_persistence import (
    LearningPersistenceConfig,
    LearningStore,
    serialize_learning_store,
)
from custom_components.smartshading.engines.research_export_v3 import (
    MAX_RESEARCH_PROJECTED_TOTAL,
    build_research_export_all_zones,
    iter_research_export_all_zones,
    privacy_scan as research_privacy_scan,
)
from custom_components.smartshading.engines.support_export import (
    _history_factor,
    build_support_export_all_zones,
    build_support_export_v3,
    iter_support_export_all_zones,
    privacy_scan as support_privacy_scan,
    zone_history_slots,
)
from custom_components.smartshading.models.decision_provenance import (
    LearningDecisionRecord,
    ProvenanceSummary,
)

_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
_WINDOWS_PER_ZONE = 3
# The engine can also fit several zones into one budget; those tests use this one.
_SHARED_BUDGET = 2_000_000


# ---------------------------------------------------------------------------
# Stub zone with filled decision / dispatch rings and a real learning store
# ---------------------------------------------------------------------------

def _ring_record(z: int, i: int, n: int, pad: int) -> dict:
    return {
        "decision_id": f"decision_secret_{z}_{i}",
        "window_id": f"window_secret_{z}_{i % _WINDOWS_PER_ZONE}",
        "decision_timestamp_utc": _NOW - timedelta(minutes=5 * (n - i)),
        "baseline_state": "normal_shade",
        "resolved_state": "normal_shade",
        "decided_by": "Adaptive",
        "config_generation": 1,
        "candidates": [{"layer": f"layer{k}", "target_ha": 40,
                        "note": f"UNIQ-{z}-{i}-{k}-" + "c" * pad} for k in range(4)],
        "target_chain": {"final_dispatched_target_ha": 40 if i % 2 == 0 else None,
                         "resolved_target_position_ha": 40, "trace": "t" * 120},
        "no_dispatch": {"command_sent": i % 2 == 0,
                        "primary_reason": None if i % 2 == 0 else "guard_action_interval"},
        "authorities": {},
    }


def _dispatch_record(z: int, i: int, n: int) -> dict:
    return {"decision_id": f"decision_secret_{z}_{i}",
            "window_id": f"window_secret_{z}_{i % _WINDOWS_PER_ZONE}",
            "cover_id": f"cover.secret_cover_{z}",
            "at": _NOW - timedelta(minutes=5 * (n - i)),
            "target_ha": 40, "result": "ok", "note": "d" * 150}


def _learning_store(z: int, per_window: int) -> LearningStore:
    store = LearningStore()
    for k in range(_WINDOWS_PER_ZONE):
        for i in range(per_window):
            ts = _NOW - timedelta(minutes=5 * (per_window - i))
            store.record_decision(LearningDecisionRecord(
                decision_id=f"learn_{z}_{k}_{i}",
                decision_timestamp=ts,
                cycle_id=i,
                window_id=f"window_secret_{z}_{k}",
                summary=ProvenanceSummary(
                    decision_id=f"learn_{z}_{k}_{i}", decision_timestamp=ts,
                    baseline_requested_target_ha=50,
                    final_requested_target_ha=40 if i % 3 else 50,
                    adaptation_sources=("position_learning",) if i % 3 else (),
                    net_target_delta_ha=-10 if i % 3 else 0,
                    dispatch_status="dispatched", config_generation=1),
            ))
    return store


class _Coord:
    """Duck-typed zone coordinator: filled rings + learning store."""

    def __init__(self, z: int, *, ring: int = 300, dispatches: int = 200,
                 learning_per_window: int = 400, pad: int = 380):
        self.zones = {f"zone_secret_{z}": object()}
        self.windows = {f"window_secret_{z}_{k}": object() for k in range(_WINDOWS_PER_ZONE)}
        self.cover_groups = {}
        self.config_entry = SimpleNamespace(entry_id=f"entry-secret-{z}")
        self._ring = [_ring_record(z, i, ring, pad) for i in range(ring)]
        self._dispatches = [_dispatch_record(z, i, dispatches) for i in range(dispatches)]
        self._learning_store = _learning_store(z, learning_per_window) if learning_per_window else None
        self._support_critical_events = []
        self._research_daily_buckets = {}
        self._adoption_history = []
        self._strategy_adoption_history = []
        self._adoptions_active = {}
        self._strategy_adoptions_active = {}
        self._pending_outcomes = SimpleNamespace(all_pending=lambda: [])
        self.zone = z

    def decision_trace_snapshot(self):
        if not self._ring:
            return {}
        return {f"zone_secret_{self.zone}": {"records": list(self._ring), "count": len(self._ring)}}

    def dispatch_trace_snapshot(self):
        return {"zones": {f"zone_secret_{self.zone}": {"records": list(self._dispatches)}}}

    def storage_diagnostics(self):
        return {}


def _drain(gen):
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def _assemble(coords):
    support = _drain(iter_support_export_all_zones(
        coords, now=_NOW, integration_version="t", byte_cap=None,
        history_factor=_history_factor(_SHARED_BUDGET, len(coords))))
    research = _drain(iter_research_export_all_zones(coords, now=_NOW, integration_version="t",
                                                     byte_cap=None))
    return support, research


def _fit(coords):
    return _fit_budget(coords, _SHARED_BUDGET)


def _fit_budget(coords, budget):
    support, research = _assemble(coords)
    return ee.fit_embedded_exports(support, research, budget=budget, now=_NOW)


def _without_blocks(support):
    """The support payload without the truncation records written by the trim."""
    s = copy.deepcopy(support)
    s.pop("truncation", None)
    for z in s.get("zones", []):
        z.pop("truncation", None)
    return s


def _heavy(n=4, **kw):
    return [_Coord(z, **kw) for z in range(n)]


# ---------------------------------------------------------------------------
# Shared budget
# ---------------------------------------------------------------------------

class TestSharedBudget:
    def test_support_and_research_together_stay_within_the_budget(self):
        support, research, reports = _fit(_heavy(4))
        total = json_size(support) + json_size(research)
        assert total <= _SHARED_BUDGET
        assert support["truncation"]["applied"] and research["truncation"]["applied"]
        assert support["truncation"]["cap_met"] and research["truncation"]["cap_met"]
        assert support["truncation"]["budget_scope"] == ee.BUDGET_SCOPE

    def test_many_zones_do_not_multiply_the_download(self):
        small = _fit(_heavy(1))
        big = _fit(_heavy(6))
        t_small = json_size(small[0]) + json_size(small[1])
        t_big = json_size(big[0]) + json_size(big[1])
        assert t_small <= _SHARED_BUDGET and t_big <= _SHARED_BUDGET

    def test_standalone_all_zones_builders_cap_the_aggregate_including_the_zones(self):
        coords = _heavy(6)
        support = build_support_export_all_zones(coords, now=_NOW, integration_version="t")
        research = build_research_export_all_zones(coords, now=_NOW, integration_version="t")
        # the aggregate cap used to be a no-op because the history sits below zones[...]
        assert json_size(support) <= 2_000_000
        assert json_size(research) <= 2_000_000
        assert support["truncation"]["applied"] is True
        assert all(z["truncation"]["applied"] for z in support["zones"])

    def test_everything_fits_nothing_is_removed(self):
        coords = _heavy(1, ring=20, dispatches=10, learning_per_window=20)
        support, research, reports = _fit(coords)
        assert not support["truncation"]["applied"] and not research["truncation"]["applied"]
        assert support["truncation"]["original_bytes"] == support["truncation"]["final_bytes"]
        assert len(support["zones"][0]["recent_decisions"]) == 20

    def test_fixed_overviews_survive_the_trim(self):
        coords = _heavy(5)
        untrimmed, _research = _assemble(coords)
        keys_before = [set(z) for z in untrimmed["zones"]]
        support, research, _ = ee.fit_embedded_exports(*_assemble(coords), budget=_SHARED_BUDGET, now=_NOW)
        for z, before in zip(support["zones"], keys_before):
            for key in ("system", "configuration", "health", "current_snapshot", "inputs",
                        "position_learning", "storage", "section_errors",
                        "history_metadata", "pseudonymization"):
                assert key in z, key
            # nothing the builder produced is dropped, whatever sections this version has
            assert before <= set(z), before - set(z)
        assert support["system"]["zone_count"] == 5
        for key in ("per_zone", "aggregations", "record_accounting", "long_term_summary",
                    "development_summary", "adoption_timeline", "survivorship", "history_metadata"):
            assert key in research, key
        assert len(research["per_zone"]) == 5

    def test_budget_below_the_fixed_overhead_is_reported_not_hidden(self):
        support, research = _assemble(_heavy(2))
        support, research, reports = ee.fit_embedded_exports(support, research, budget=2000, now=_NOW)
        assert all(not z["recent_decisions"] for z in support["zones"])
        assert research["research_records"] == []
        assert support["truncation"]["cap_met"] is False
        assert support["system"]["zone_count"] == 2          # overview kept


# ---------------------------------------------------------------------------
# Fairness, newest-first, determinism
# ---------------------------------------------------------------------------

class TestFairSelection:
    def test_newest_records_of_every_zone_survive(self):
        coords = _heavy(3)
        raw_support, raw_research = _assemble(coords)
        before = [[r["decision_timestamp_utc"] for r in z["recent_decisions"]] for z in raw_support["zones"]]
        before_research = sorted(r["decision_timestamp_utc"] for r in raw_research["research_records"])
        support, research, _ = ee.fit_embedded_exports(raw_support, raw_research, budget=_SHARED_BUDGET, now=_NOW)
        for z, ts in zip(support["zones"], before):
            kept = [r["decision_timestamp_utc"] for r in z["recent_decisions"]]
            assert 0 < len(kept) < len(ts)
            assert kept == ts[-len(kept):]                    # a suffix = the newest
        kept_r = sorted(r["decision_timestamp_utc"] for r in research["research_records"])
        assert 0 < len(kept_r) < len(before_research)
        assert kept_r[-1] == before_research[-1]              # the newest record is in

    def test_unequal_zones_a_small_zone_is_not_crowded_out(self):
        coords = [_Coord(0, ring=300, dispatches=200, learning_per_window=400),
                  _Coord(1, ring=6, dispatches=3, learning_per_window=2),
                  _Coord(2, ring=300, dispatches=200, learning_per_window=400)]
        support, research, _ = _fit(coords)
        assert len(support["zones"][1]["recent_decisions"]) == 6          # complete
        assert len(support["zones"][1]["recent_dispatches"]["records"]) == 3
        assert 0 < len(support["zones"][0]["recent_decisions"]) < 300
        zone_refs = {z["zone_ref"] for z in research["per_zone"]}
        by_zone = {}
        for r in research["research_records"]:
            by_zone[r["zone_ref"]] = by_zone.get(r["zone_ref"], 0) + 1
        assert set(by_zone) == zone_refs                                  # every zone present
        small = next(z["zone_ref"] for z in research["per_zone"] if z["eligible"] == 6)
        assert by_zone[small] == 6

    def test_equal_zones_are_treated_equally(self):
        support, research, _ = _fit(_heavy(4))
        counts = [len(z["recent_decisions"]) for z in support["zones"]]
        assert max(counts) - min(counts) <= 1
        per_zone = {}
        for r in research["research_records"]:
            per_zone[r["zone_ref"]] = per_zone.get(r["zone_ref"], 0) + 1
        assert max(per_zone.values()) - min(per_zone.values()) <= 1

    def test_selection_is_deterministic(self):
        outs = []
        for _ in range(2):
            support, research, _ = _fit(_heavy(3))
            outs.append(json.dumps([support, research], sort_keys=True, default=str))
        assert outs[0] == outs[1]


# ---------------------------------------------------------------------------
# Truthful truncation metadata
# ---------------------------------------------------------------------------

class TestTruthfulMetadata:
    def test_support_metadata_matches_what_was_removed(self):
        coords = _heavy(3)
        raw_support, raw_research = _assemble(coords)
        original = json_size(raw_support)
        counts = [len(z["recent_decisions"]) for z in raw_support["zones"]]
        support, _, _ = ee.fit_embedded_exports(raw_support, raw_research, budget=_SHARED_BUDGET, now=_NOW)
        t = support["truncation"]
        assert t["original_bytes"] == original
        assert t["final_bytes"] == json_size(_without_blocks(support))
        assert t["final_bytes"] < t["original_bytes"]
        for z, before in zip(support["zones"], counts):
            kept = len(z["recent_decisions"])
            sec = z["truncation"]["sections"]["recent_decisions"]
            assert sec == {"original_count": before, "final_count": kept,
                           "removed_count": before - kept}
            assert z["truncation"]["applied"] is True
            assert z["history_metadata"]["records_exported"] == kept
            assert z["history_metadata"]["truncated"] is True
            assert z["truncation"]["history_bytes_final"] <= z["truncation"]["history_budget_bytes"]
        assert support["history_metadata"]["records_exported"] == sum(
            len(z["recent_decisions"]) for z in support["zones"])

    def test_research_metadata_matches_what_was_removed(self):
        coords = _heavy(3)
        raw_support, raw_research = _assemble(coords)
        original = json_size(raw_research)
        before = len(raw_research["research_records"])
        _, research, _ = ee.fit_embedded_exports(raw_support, raw_research, budget=_SHARED_BUDGET, now=_NOW)
        kept = len(research["research_records"])
        t = research["truncation"]
        assert t["original_bytes"] == original and t["applied"] is True
        stripped = {k: v for k, v in research.items() if k != "truncation"}
        assert t["final_bytes"] == json_size(stripped)
        assert t["sections"]["research_records"] == {"original_count": before, "final_count": kept,
                                                     "removed_count": before - kept}
        assert research["record_accounting"]["serialized_record_count"] == kept
        assert research["history_metadata"]["records_exported"] == kept
        assert research["history_metadata"]["truncated"] is True
        assert sum(w["decisions"] for w in research["per_window_summaries"]) == kept

    def test_nothing_removed_is_reported_as_not_applied(self):
        support, research, _ = _fit(_heavy(1, ring=10, dispatches=5, learning_per_window=10))
        assert support["truncation"]["applied"] is False
        assert support["zones"][0]["truncation"]["applied"] is False
        assert research["truncation"]["applied"] is False
        assert research["truncation"]["original_bytes"] == research["truncation"]["final_bytes"]

    def test_total_including_the_truncation_records_is_within_the_budget(self):
        support, research, _ = _fit(_heavy(6))
        assert json_size(support) + json_size(research) <= _SHARED_BUDGET

    def test_the_projection_limit_is_accounted_not_silent(self):
        coords = [_Coord(z, ring=20, dispatches=10, learning_per_window=1000) for z in range(2)]
        _, research, _ = _fit(coords)
        acct = research["record_accounting"]
        total = 2 * _WINDOWS_PER_ZONE * 1000
        assert acct["total_decisions_examined"] == total
        assert acct["projection_limit"] == {"max_projected_records": MAX_RESEARCH_PROJECTED_TOTAL,
                                            "not_projected_count": total - MAX_RESEARCH_PROJECTED_TOTAL}
        assert acct["excluded_by_reason"]["projection_limit"] == total - MAX_RESEARCH_PROJECTED_TOTAL
        assert acct["eligible_record_count"] == MAX_RESEARCH_PROJECTED_TOTAL
        assert research["history_metadata"]["records_not_projected"] == total - MAX_RESEARCH_PROJECTED_TOTAL
        assert research["history_metadata"]["truncated"] is True

    def test_projection_limit_keeps_the_newest_decisions_of_every_window(self):
        coords = [_Coord(z, ring=5, dispatches=2, learning_per_window=2000) for z in range(2)]
        research = build_research_export_all_zones(coords, now=_NOW, integration_version="t",
                                                   byte_cap=10 ** 9)
        # 2 zones x 3 windows x 2000 decisions; 3000 are projected -> 500 per window,
        # chosen newest first, and nothing is trimmed afterwards (count cap 4000).
        by_window = {s["window_ref"]: s["decisions"] for s in research["per_window_summaries"]}
        assert sorted(by_window.values()) == [500] * 6
        newest = _NOW - timedelta(minutes=5)
        stamps = [r["decision_timestamp_utc"] for r in research["research_records"]]
        assert max(stamps) == newest.replace(microsecond=0).isoformat()
        oldest_allowed = _NOW - timedelta(minutes=5 * 500)
        assert min(stamps) >= oldest_allowed.replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# One decision history is not embedded twice
# ---------------------------------------------------------------------------

class TestNoDuplicateHistory:
    def test_no_dispatch_section_references_instead_of_repeating_decisions(self):
        support, _, _ = _fit(_heavy(2))
        for z in support["zones"]:
            nd = z["recent_no_dispatches"]
            assert nd["record_shape"] == "compact_reference_to_recent_decisions"
            assert nd["records"], "fixture must contain no-dispatch decisions"
            for r in nd["records"]:
                expected = {"decision_ref", "window_ref", "decision_timestamp_utc",
                            "decision_timestamp_local", "resolved_state", "decided_by",
                            "no_dispatch"}
                if r["decision_ref"] is None:       # A6: decision trimmed away, reference marked
                    expected = expected | {"decision_ref_status"}
                assert set(r) == expected

    def test_a_decision_payload_appears_once_in_the_export(self):
        support, _, _ = _fit(_heavy(2))
        text = json.dumps(support, default=str)
        for z in range(2):
            for i in range(300):
                for k in range(4):
                    # The latest decision of a zone is also carried by current_decisions
                    # (the current state); no other decision may be repeated.
                    allowed = 2 if i == 299 else 1
                    assert text.count(f"UNIQ-{z}-{i}-{k}-") <= allowed

    def test_no_dispatch_records_still_link_to_their_decision(self):
        coords = _heavy(1, ring=40, dispatches=5, learning_per_window=5)
        support, _, _ = _fit(coords)
        z = support["zones"][0]
        decision_refs = {r["decision_ref"] for r in z["recent_decisions"]}
        for r in z["recent_no_dispatches"]["records"]:
            assert r["decision_ref"] in decision_refs
            assert r["no_dispatch"]["command_sent"] is False


class TestA6DecisionRefsNeverDangle:
    """After the FINAL trim every no-dispatch reference resolves or is marked."""

    @staticmethod
    def _check(support):
        for z in support["zones"]:
            present = {r["decision_ref"] for r in z["recent_decisions"]}
            records = z["recent_no_dispatches"]["records"]
            marked = 0
            for r in records:
                if r["decision_ref"] is None:
                    assert r["decision_ref_status"] == "unresolved_trimmed"
                    marked += 1
                else:
                    assert r["decision_ref"] in present, "dangling decision_ref"
                    assert "decision_ref_status" not in r
            assert z["recent_no_dispatches"].get("unresolved_decision_refs", 0) == marked

    def test_tight_budget_leaves_no_dangling_reference(self):
        support, _, _ = _fit_budget(_heavy(2), 60_000)
        self._check(support)
        assert any(r["decision_ref"] is None
                   for z in support["zones"] for r in z["recent_no_dispatches"]["records"]),             "the budget must be tight enough to drop referenced decisions"

    def test_roomy_budget_marks_nothing(self):
        support, _, _ = _fit(_heavy(1, ring=40, dispatches=5, learning_per_window=5))
        self._check(support)
        z = support["zones"][0]
        assert "unresolved_decision_refs" not in z["recent_no_dispatches"]

    def test_marking_does_not_copy_the_decision_back(self):
        support, _, _ = _fit_budget(_heavy(2), 60_000)
        for z in support["zones"]:
            for r in z["recent_no_dispatches"]["records"]:
                assert "candidates" not in r and "target_chain" not in r

    def test_validation_is_idempotent(self):
        from custom_components.smartshading.engines.support_export import _resolve_decision_refs
        support, _, _ = _fit_budget(_heavy(2), 60_000)
        before = json.dumps(support, sort_keys=True, default=str)
        for z in support["zones"]:
            assert _resolve_decision_refs(z) == z["recent_no_dispatches"].get("unresolved_decision_refs", 0)
        assert json.dumps(support, sort_keys=True, default=str) == before


class TestCurrentWindowDecisionRefsNeverDangle:
    """``current_window_decisions`` points into ``recent_decisions`` as well."""

    @staticmethod
    def _quiet_window(ring: int):
        """Window 2 decided once, long ago; the other two filled the list since."""
        coords = _heavy(1, ring=ring, dispatches=5, learning_per_window=5)
        records = coords[0].decision_trace_snapshot()["zone_secret_0"]["records"]
        for i, rec in enumerate(records):
            rec["window_id"] = "window_secret_0_2" if i == 0 else f"window_secret_0_{i % 2}"
        coords[0].decision_trace_snapshot = lambda: {
            "zone_secret_0": {"records": records, "count": len(records)}}
        return coords

    @staticmethod
    def _entries(support):
        zone = support["zones"][0]
        return ({r["decision_ref"] for r in zone["recent_decisions"]},
                next(iter(zone["current_window_decisions"].values())))

    def test_a_trimmed_decision_is_marked(self):
        support, _, _ = _fit_budget(self._quiet_window(300), 60_000)
        present, entries = self._entries(support)
        assert len(entries) == 3
        marked = [e for e in entries if e["decision_ref"] is None]
        assert [e["decision_ref_status"] for e in marked] == ["unresolved_trimmed"]
        assert marked[0]["resolved_state"] == "normal_shade"      # its own content stays
        for e in entries:
            if e not in marked:
                assert e["decision_ref"] in present and "decision_ref_status" not in e

    def test_a_decision_beyond_the_record_limit_is_marked(self):
        support, _, _ = _fit(self._quiet_window(320))
        _, entries = self._entries(support)
        assert [e["decision_ref_status"] for e in entries if e["decision_ref"] is None] == [
            "unresolved_trimmed"]

    def test_the_single_zone_export_marks_it_too(self):
        zone = build_support_export_v3(self._quiet_window(320)[0], now=_NOW)
        _, entries = self._entries({"zones": [zone]})
        assert [e["decision_ref_status"] for e in entries if e["decision_ref"] is None] == [
            "unresolved_trimmed"]

    def test_nothing_is_marked_when_every_decision_is_there(self):
        support, _, _ = _fit(self._quiet_window(40))
        present, entries = self._entries(support)
        assert len(entries) == 3
        assert all(e["decision_ref"] in present and "decision_ref_status" not in e for e in entries)


class TestA6SynchronousSlice:
    """The trim runs on the event loop on a detached payload.  Its work is counted
    in serialisations, not measured in seconds: every history record is
    serialised exactly once and the whole payload at most a fixed number of
    times, however many zones or removal rounds there are."""

    @staticmethod
    def _trim(zones):
        from custom_components.smartshading.engines import export_budget as eb

        support, research = _assemble(_heavy(zones))
        groups = list(ee.support_history_groups(support)) + list(ee.research_history_groups(research)[0])
        records = sum(len(slot.records) for group in groups for slot in group)
        real = eb.json_size
        calls = {"n": 0}

        def counting(obj):
            calls["n"] += 1
            return real(obj)

        eb.json_size = counting
        try:
            _, _, reports = ee.fit_embedded_exports(support, research, budget=_SHARED_BUDGET, now=_NOW)
        finally:
            eb.json_size = real
        return records, calls["n"], reports

    def test_every_record_is_serialised_exactly_once(self):
        for zones in (1, 8):
            records, calls, _ = self._trim(zones)
            assert records > 0
            assert calls == records, (zones, records, calls)

    def test_work_does_not_grow_with_the_number_of_removal_rounds(self):
        from custom_components.smartshading.engines.export_budget import _MAX_TIGHTEN_PASSES

        for zones in (1, 8):
            _, _, reports = self._trim(zones)
            for report in reports:
                assert report.measurements <= 2 + _MAX_TIGHTEN_PASSES, report.measurements

    def test_the_trim_really_removes_records(self):
        _, _, reports = self._trim(8)
        assert any(report.applied for report in reports)


# ---------------------------------------------------------------------------
# JSON safety, privacy, learning store untouched
# ---------------------------------------------------------------------------

class TestSafety:
    def test_json_safe_and_privacy_clean(self):
        support, research, _ = _fit(_heavy(3))
        for payload in (support, research):
            text = json.dumps(payload, allow_nan=False)
            for secret in ("window_secret", "zone_secret", "cover.secret", "entry-secret",
                           "decision_secret", "learn_"):
                assert secret not in text, secret
        assert support_privacy_scan(support) == []
        assert research_privacy_scan(research) == []

    def test_learning_store_is_not_modified(self):
        coords = _heavy(3)
        cfg = LearningPersistenceConfig()

        def snapshot():
            return [json.dumps(serialize_learning_store(c._learning_store, cfg, _NOW),
                               sort_keys=True, default=str) for c in coords]

        counts = [sum(len(c._learning_store.get_decisions(w)) for w in c._learning_store.window_ids())
                  for c in coords]
        before = snapshot()
        _fit(coords)
        build_support_export_all_zones(coords, now=_NOW, integration_version="t")
        build_research_export_all_zones(coords, now=_NOW, integration_version="t")
        assert snapshot() == before
        assert counts == [sum(len(c._learning_store.get_decisions(w))
                              for w in c._learning_store.window_ids()) for c in coords]

    def test_runtime_rings_are_not_modified(self):
        coords = _heavy(2)
        rings = [list(c._ring) for c in coords]
        dispatches = [list(c._dispatches) for c in coords]
        _fit(coords)
        assert [c._ring for c in coords] == rings
        assert [c._dispatches for c in coords] == dispatches

    def test_no_zone_stays_honest(self):
        support, research = _assemble([])
        support, research, _ = ee.fit_embedded_exports(support, research, budget=_SHARED_BUDGET, now=_NOW)
        assert support["overall_status"] == "no_active_zone"
        assert research["overall_status"] == "no_active_zone"


# ---------------------------------------------------------------------------
# The HA hook: cooperative, safe against unload, bounded
# ---------------------------------------------------------------------------

class _Hass:
    def __init__(self, coords):
        entries = [SimpleNamespace(data={}, runtime_data=SimpleNamespace(coordinator=c)) for c in coords]
        self.config_entries = SimpleNamespace(async_entries=lambda domain: entries)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _entry(coord):
    return SimpleNamespace(entry_id=getattr(coord.config_entry, "entry_id", None),
                           runtime_data=SimpleNamespace(coordinator=coord))


def _history_counts(support_zone, research_records) -> dict:
    counts = {slot.name: len(slot.records) for slot in zone_history_slots(support_zone)}
    counts["research_records"] = len(research_records)
    return counts


def _diagnostics_module():
    sys.modules.pop("custom_components.smartshading.diagnostics", None)
    from custom_components.smartshading import diagnostics as diagnostics_mod
    return diagnostics_mod


class TestDiagnosticsHook:
    @pytest.mark.parametrize("zones", [1, 2, 4, 8])
    def test_a_zone_keeps_at_least_the_records_of_its_former_share(self, zones, monkeypatch):
        """All zones used to share 2 MB; the budget of one zone must not hold less."""
        coords = _heavy(zones)
        for c in coords:
            c._research_daily_buckets = {
                (_NOW - timedelta(days=d)).date().isoformat(): {
                    k: 100 for k in ("decisions", "dispatched", "adapted", "recommendation_only",
                                     "command_blocked", "safety", "night", "absence",
                                     "behavior_hold", "presence_hold")}
                for d in range(180)}
        support, research, _ = _fit(coords)
        diag = _diagnostics_module()
        # same clock as the former download: the age of a record is part of its size
        monkeypatch.setattr(diag, "datetime", SimpleNamespace(now=lambda tz: _NOW))
        for i in sorted({0, zones - 1}):
            ref = research["per_zone"][i]["zone_ref"]
            former = _history_counts(support["zones"][i], [
                r for r in research["research_records"] if r["zone_ref"] == ref])
            result = asyncio.run(diag._build_support_and_research_sections(
                _Hass(coords), _entry(coords[i])))
            now = _history_counts(result["support_export"]["zones"][0],
                                  result["research_export"]["research_records"])
            # the comparison only means something while the budget really limits the history
            assert any(result[part]["truncation"]["applied"]
                       for part in ("support_export", "research_export"))
            # one record of tolerance: the two exports differ by a few bytes of metadata, so
            # a record boundary can fall between them
            assert {k: v for k, v in former.items() if now.get(k, 0) < v - 1} == {}, (former, now)
            assert result["research_export"]["long_term_summary"]["bucket_count"] == 180

    @pytest.mark.parametrize("zones, budget", [
        (0, 2_000_000), (1, 2_000_000), (2, 1_055_000), (4, 555_000), (8, 305_000), (20, 305_000)])
    def test_the_budget_follows_the_number_of_active_zones(self, zones, budget):
        from custom_components.smartshading.engines.export_budget import zone_export_budget
        assert zone_export_budget(zones) == budget

    def test_only_active_zones_count(self):
        """Disabled or unloaded zones and a legacy System entry do not shrink the budget."""
        coords = _heavy(2)
        hass = _Hass(coords)
        idle = [SimpleNamespace(data={}, runtime_data=None) for _ in range(6)]
        system = SimpleNamespace(data={"entry_type": "system"},
                                 runtime_data=SimpleNamespace(coordinator=object()))
        entries = [*hass.config_entries.async_entries("smartshading"), *idle, system]
        hass.config_entries = SimpleNamespace(async_entries=lambda domain: entries)
        diag = _diagnostics_module()
        result = asyncio.run(diag._build_support_and_research_sections(hass, _entry(coords[0])))
        total = json_size(result["support_export"]) + json_size(result["research_export"])
        assert 900_000 < total <= 1_055_000

    def test_the_download_of_one_zone_stays_near_a_quarter_megabyte(self):
        diag = _diagnostics_module()
        coords = _heavy(8)
        result = asyncio.run(diag._build_support_and_research_sections(_Hass(coords), _entry(coords[2])))
        compact = len(json.dumps(result, separators=(",", ":")).encode())
        assert 200_000 < compact < 300_000

    def test_download_sections_respect_the_shared_budget(self):
        diag = _diagnostics_module()
        coords = _heavy(5)
        result = asyncio.run(diag._build_support_and_research_sections(_Hass(coords), _entry(coords[0])))
        total = json_size(result["support_export"]) + json_size(result["research_export"])
        assert total <= 455_000
        assert result["support_export"]["truncation"]["applied"] is True

    def test_full_hook_returns_a_bounded_json_safe_payload(self):
        diag = _diagnostics_module()
        coords = _heavy(4)
        entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coords[0]))
        result = asyncio.run(diag.async_get_config_entry_diagnostics(_Hass(coords), entry))
        text = json.dumps(result, indent=2, default=str, allow_nan=False)
        assert "support_export" in result and "research_export" in result
        assert "forecast_learning" in result
        # embedded exports + consolidated overview; indentation adds whitespace only
        assert json_size(result) <= 555_000 + 60_000
        assert len(text) < 6_000_000

    def test_control_returns_to_the_event_loop_between_the_stages(self):
        diag = _diagnostics_module()
        coords = _heavy(1, ring=40, dispatches=10, learning_per_window=30)
        ticks = {"n": 0}

        async def scenario():
            async def ticker():
                while True:
                    ticks["n"] += 1
                    await asyncio.sleep(0)
            t = asyncio.ensure_future(ticker())
            try:
                return await diag._build_support_and_research_sections(_Hass(coords), _entry(coords[0]))
            finally:
                t.cancel()

        result = asyncio.run(scenario())
        assert "support_export" in result
        # one yield after the support build, one after the research build, one before the trim
        assert ticks["n"] >= 3

    def test_unload_while_building_leaves_no_task_and_no_error(self):
        diag = _diagnostics_module()
        coords = _heavy(3, ring=60, dispatches=20, learning_per_window=40)

        async def scenario():
            task = asyncio.ensure_future(
                diag._build_support_and_research_sections(_Hass(coords), _entry(coords[0])))
            await asyncio.sleep(0)                      # let the build reach its first yield
            for c in coords:                            # an unload clears the runtime state
                c._learning_store = None
                c.decision_trace_snapshot = lambda: {}
                c.dispatch_trace_snapshot = lambda: {}
                c.config_entry = None
            result = await task
            leftover = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            return result, leftover

        result, leftover = asyncio.run(scenario())
        assert "support_export" in result and "research_export" in result
        assert "section_errors" not in result or "support_research_export" not in result["section_errors"]
        assert leftover == []

    def test_cancelling_the_download_leaves_no_task_behind(self):
        diag = _diagnostics_module()
        coords = _heavy(3, ring=60, dispatches=20, learning_per_window=40)

        async def scenario():
            task = asyncio.ensure_future(
                diag._build_support_and_research_sections(_Hass(coords), _entry(coords[0])))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

        assert asyncio.run(scenario()) == []

    def test_integration_version_is_still_read_in_the_executor(self):
        diag = _diagnostics_module()
        calls = []

        class _H(_Hass):
            async def async_add_executor_job(self, func, *args):
                calls.append(func)
                return func(*args)

        asyncio.run(diag._build_support_and_research_sections(_H([]), SimpleNamespace(runtime_data=None)))
        from custom_components.smartshading.const import integration_version
        assert integration_version in calls
