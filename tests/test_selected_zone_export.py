"""The diagnostics download of a zone contains that zone only.

Both exports state ``selected_entry_ref`` and ``selected_zone_ref`` - the
pseudonymized references of the downloaded zone.  The all-zones builders can still
aggregate several zones; the download hands them the coordinator of its own entry.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.smartshading.engines import embedded_exports as ee
from custom_components.smartshading.engines.research_export_v3 import (
    iter_research_export_all_zones,
)
from custom_components.smartshading.engines.support_export import (
    iter_support_export_all_zones,
)

_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)


class _Coord:
    def __init__(self, z: int):
        self.zones = {f"zone_secret_{z}": object()}
        self.windows = {f"window_secret_{z}_{k}": object() for k in range(2)}
        self.cover_groups = {}
        self.config_entry = SimpleNamespace(entry_id=f"entry-secret-{z}")
        self._ring = []
        self._dispatches = []
        self._learning_store = None
        self._support_critical_events = []
        self._research_daily_buckets = {}
        self._adoption_history = []
        self._strategy_adoption_history = []
        self._adoptions_active = {}
        self._strategy_adoptions_active = {}
        self._pending_outcomes = SimpleNamespace(all_pending=lambda: [])
        self.zone = z

    def decision_trace_snapshot(self):
        return {}

    def dispatch_trace_snapshot(self):
        return {"zones": {}}

    def storage_diagnostics(self):
        return {}


def _drain(gen):
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def _support(coords, **kw):
    return _drain(iter_support_export_all_zones(
        coords, now=_NOW, integration_version="t", byte_cap=None,
        history_factor=ee.support_history_factor(len(coords)), **kw))


def _research(coords, **kw):
    return _drain(iter_research_export_all_zones(
        coords, now=_NOW, integration_version="t", byte_cap=None, **kw))


def _zone_block(support, index):
    return support["zones"][index]["system"]


def _diag():
    sys.modules.pop("custom_components.smartshading.diagnostics", None)
    from custom_components.smartshading import diagnostics
    return diagnostics


class _Hass:
    def __init__(self, coords):
        entries = [SimpleNamespace(data={}, runtime_data=SimpleNamespace(coordinator=c))
                   for c in coords]
        self.config_entries = SimpleNamespace(async_entries=lambda domain: entries)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _download(coords, entry_id):
    own = next((c for c in coords if c.config_entry.entry_id == entry_id), None)
    entry = SimpleNamespace(entry_id=entry_id, runtime_data=SimpleNamespace(coordinator=own))
    return asyncio.run(_diag().async_get_config_entry_diagnostics(_Hass(coords), entry))


# ---------------------------------------------------------------------------
# Single zone
# ---------------------------------------------------------------------------

def test_single_zone_support_export_names_its_zone():
    coords = [_Coord(0)]
    support = _support(coords, selected_entry_id="entry-secret-0")
    system = _zone_block(support, 0)
    assert support["selected_entry_ref"] == system["entry_ref"]
    assert support["selected_zone_ref"] == system["zone_ref"]
    assert support["selected_entry_ref"] and support["selected_zone_ref"]


def test_single_zone_research_export_names_its_zone():
    coords = [_Coord(0)]
    research = _research(coords, selected_entry_id="entry-secret-0")
    block = research["per_zone"][0]
    assert research["selected_entry_ref"] == block["entry_ref"]
    assert research["selected_zone_ref"] == block["zone_ref"]


# ---------------------------------------------------------------------------
# Several zones
# ---------------------------------------------------------------------------

def test_every_zone_selects_exactly_its_own_block():
    coords = [_Coord(z) for z in range(4)]
    seen = set()
    for z in range(4):
        support = _support(coords, selected_entry_id=f"entry-secret-{z}")
        research = _research(coords, selected_entry_id=f"entry-secret-{z}")
        system = _zone_block(support, z)
        assert support["selected_entry_ref"] == system["entry_ref"]
        assert support["selected_zone_ref"] == system["zone_ref"]
        assert research["selected_entry_ref"] == research["per_zone"][z]["entry_ref"]
        assert research["selected_zone_ref"] == research["per_zone"][z]["zone_ref"]
        seen.add(support["selected_zone_ref"])
        # no other zone carries the selected reference
        others = [_zone_block(support, i)["zone_ref"] for i in range(4) if i != z]
        assert support["selected_zone_ref"] not in others
    assert len(seen) == 4


def test_the_all_zones_builders_still_aggregate_every_zone():
    coords = [_Coord(z) for z in range(3)]
    support = _support(coords, selected_entry_id="entry-secret-1")
    research = _research(coords, selected_entry_id="entry-secret-1")
    assert support["export_scope"] == "system_all_zones"
    assert research["export_scope"] == "system_all_zones"
    assert len(support["zones"]) == 3 and support["system"]["zone_count"] == 3
    assert len(research["per_zone"]) == 3 and research["system"]["zone_count"] == 3


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

def test_the_references_are_deterministic():
    coords = [_Coord(z) for z in range(3)]
    first = _support(coords, selected_entry_id="entry-secret-2")
    second = _support([_Coord(z) for z in range(3)], selected_entry_id="entry-secret-2")
    assert first["selected_entry_ref"] == second["selected_entry_ref"]
    assert first["selected_zone_ref"] == second["selected_zone_ref"]
    r1 = _research(coords, selected_entry_id="entry-secret-2")
    r2 = _research([_Coord(z) for z in range(3)], selected_entry_id="entry-secret-2")
    assert r1["selected_zone_ref"] == r2["selected_zone_ref"]
    assert r1["selected_entry_ref"] == r2["selected_entry_ref"]


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------

def test_no_raw_identifier_appears_in_the_selected_references():
    coords = [_Coord(z) for z in range(3)]
    support = _support(coords, selected_entry_id="entry-secret-1")
    research = _research(coords, selected_entry_id="entry-secret-1")
    for payload in (support, research):
        for key in ("selected_entry_ref", "selected_zone_ref"):
            assert "secret" not in payload[key]
            assert payload[key] != "entry-secret-1" and payload[key] != "zone_secret_1"
        text = json.dumps(payload, default=str)
        assert "entry-secret" not in text and "zone_secret" not in text
        assert "window_secret" not in text


def test_the_download_contains_no_raw_ids_with_a_selection():
    coords = [_Coord(z) for z in range(2)]
    result = _download(coords, "entry-secret-1")
    text = json.dumps(result, default=str)
    assert "entry-secret" not in text and "zone_secret" not in text


# ---------------------------------------------------------------------------
# Backward compatibility and the entry that is not a zone
# ---------------------------------------------------------------------------

def test_without_a_selection_the_exports_are_unchanged():
    coords = [_Coord(z) for z in range(2)]
    support = _support(coords)
    research = _research(coords)
    for payload in (support, research):
        assert "selected_entry_ref" not in payload
        assert "selected_zone_ref" not in payload
    with_selection = _support([_Coord(z) for z in range(2)], selected_entry_id="entry-secret-0")
    for key in set(support) - {"history_metadata"}:
        assert with_selection[key] == support[key], key


def test_an_entry_that_is_not_an_exported_zone_selects_nothing():
    coords = [_Coord(z) for z in range(2)]
    support = _support(coords, selected_entry_id="the-system-entry")
    research = _research(coords, selected_entry_id="the-system-entry")
    assert support["selected_entry_ref"] is None and support["selected_zone_ref"] is None
    assert research["selected_entry_ref"] is None and research["selected_zone_ref"] is None
    assert len(support["zones"]) == 2


def test_no_active_zone_states_no_selection():
    support = _support([], selected_entry_id="entry-secret-0")
    research = _research([], selected_entry_id="entry-secret-0")
    assert support["overall_status"] == "no_active_zone"
    assert support["selected_zone_ref"] is None
    assert research["selected_zone_ref"] is None


# ---------------------------------------------------------------------------
# The Home Assistant hook
# ---------------------------------------------------------------------------

def test_the_download_of_a_zone_entry_names_that_zone_in_both_exports():
    coords = [_Coord(z) for z in range(3)]
    result = _download(coords, "entry-secret-1")
    support, research = result["support_export"], result["research_export"]
    assert support["selected_zone_ref"] == _zone_block(support, 0)["zone_ref"]
    assert support["selected_entry_ref"] == _zone_block(support, 0)["entry_ref"]
    assert research["selected_zone_ref"] == research["per_zone"][0]["zone_ref"]
    assert research["selected_entry_ref"] == research["per_zone"][0]["entry_ref"]


def test_the_download_of_a_zone_contains_no_other_zone():
    coords = [_Coord(z) for z in range(3)]
    for c in coords:
        c._research_daily_buckets = {f"2026-06-0{c.zone + 1}": {"decisions": 5}}
    for z in range(3):
        result = _download(coords, f"entry-secret-{z}")
        support, research = result["support_export"], result["research_export"]
        assert support["export_scope"] == research["export_scope"] == "entry_zone"
        assert len(support["zones"]) == len(research["per_zone"]) == 1
        assert support["system"]["zone_count"] == research["system"]["zone_count"] == 1
        assert support["system"]["total_window_count"] == research["system"]["window_count"] == 2
        assert len(support["history_metadata"]["per_zone"]) == 1
        # the daily history is the zone's own, not a sum over all zones
        assert [b["date"] for b in research["long_term_summary"]["buckets"]] == [f"2026-06-0{z + 1}"]
        assert research["record_accounting"]["zone_count"] == 1
        assert research["pseudonymization"]["stability_scope"] == "config_entry"
        own = _support([coords[z]], selected_entry_id=f"entry-secret-{z}")
        assert support["selected_zone_ref"] == own["selected_zone_ref"]


def test_the_download_does_not_depend_on_the_other_zones():
    alone = _download([_Coord(1)], "entry-secret-1")
    among = _download([_Coord(z) for z in range(3)], "entry-secret-1")
    for part in ("support_export", "research_export"):
        for key in ("selected_entry_ref", "selected_zone_ref", "system"):
            assert alone[part][key] == among[part][key]


def test_the_download_of_another_entry_names_another_zone():
    coords = [_Coord(z) for z in range(3)]
    one = _download(coords, "entry-secret-0")["support_export"]
    two = _download(coords, "entry-secret-2")["support_export"]
    assert one["selected_zone_ref"] != two["selected_zone_ref"]
    assert _zone_block(one, 0)["zone_ref"] != _zone_block(two, 0)["zone_ref"]


def test_an_entry_without_a_live_zone_contains_no_zone_data():
    # a disabled or unloaded zone and a legacy System entry have no coordinator
    result = _download([_Coord(z) for z in range(2)], "the-system-entry")
    for part in ("support_export", "research_export"):
        assert result[part]["selected_zone_ref"] is None
        assert result[part]["overall_status"] == "no_active_zone"
        assert result[part]["export_scope"] == "entry_zone"
    assert result["support_export"]["zones"] == []
    assert result["research_export"]["research_records"] == []
