"""STABLE-DIAG: corrections found by two real RC.2 diagnostic downloads."""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.smartshading.engines.diagnostics_builder import (
    build_consolidated_diagnostics,
)
from custom_components.smartshading.engines.support_export import (
    build_support_export_v3,
)

_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)


def _manifest_version() -> str:
    from pathlib import Path
    mf = Path(__file__).resolve().parent.parent / "custom_components" / "smartshading" / "manifest.json"
    return json.loads(mf.read_text(encoding="utf-8"))["version"]


# -- DIAG-A: learning authority summary --------------------------------------
class _LearningCoord:
    """Just enough coordinator for the consolidated diagnostics."""

    def __init__(self):
        self.windows = {
            "w1": SimpleNamespace(zone_id="z1"), "w2": SimpleNamespace(zone_id="z1"),
        }
        self._cycle_adoption_applied = {"w1": True}

    def effective_zone_execution(self, _zone_id):
        return SimpleNamespace(learning_enabled=True, active_control_enabled=True)


def test_learning_authority_summary_builds_without_section_error():
    out = build_consolidated_diagnostics(_LearningCoord())
    summary = out["learning_authority_summary"]
    assert "section_error" not in summary
    assert "learning_authority" not in (out.get("section_errors") or {})
    assert summary["windows"] == 2
    assert summary["windows_learning_on"] == 2
    assert summary["windows_active_control_on"] == 2
    assert summary["position_adoption_applied"] == 1
    assert "strategy_adoption_applied" not in summary   # retired concept


# -- DIAG-B: outer integration version ---------------------------------------
def test_outer_diagnostics_report_the_canonical_integration_version():
    sys.modules.pop("custom_components.smartshading.diagnostics", None)
    from custom_components.smartshading import diagnostics

    class _Hass:
        config_entries = SimpleNamespace(async_entries=lambda domain: [])

        async def async_add_executor_job(self, func, *args):
            return func(*args)

    entry = SimpleNamespace(entry_id="e1", runtime_data=SimpleNamespace(coordinator=_LearningCoord()))
    data = asyncio.run(diagnostics.async_get_config_entry_diagnostics(_Hass(), entry))
    assert data["integration_version"] == _manifest_version()
    assert data["integration_version"] != "unknown"


# -- DIAG-C: current decisions of a multi-window zone ------------------------
class _Coord:
    def __init__(self, records):
        self._support_critical_events = []
        self._research_daily_buckets = {}
        self._records = records
        self.zones = {"z1": object()}
        self.windows = {r["window_id"]: object() for r in records}
        self.cover_groups = {}
        self.config_entry = SimpleNamespace(entry_id="eid1")
        self._adoption_history = []
        self._strategy_adoption_history = []
        self._adoptions_active = {}
        self._pending_outcomes = SimpleNamespace(all_pending=lambda: [])

    def decision_trace_snapshot(self):
        return {"z1": {"records": self._records, "count": len(self._records)}}

    def get_decisions(self, _wid):
        return []

    def get_transitions(self, _wid):
        return []

    def get_overrides(self, _wid):
        return []


def _rec(wid, n, target):
    return {
        "decision_id": f"{wid}-{n}", "window_id": wid,
        "decision_timestamp_utc": _NOW.isoformat(),
        "resolved_state": "normal_shade", "decided_by": "Adaptive",
        "no_dispatch": {"command_sent": True, "primary_reason": None},
        "target_chain": {"recommendation_position_ha": 0.4,
                         "resolved_target_position_ha": target,
                         "final_dispatched_target_ha": target},
        "authorities": {"safety_authority": {"active": False}},
    }


def test_every_window_keeps_its_latest_current_decision():
    records = [_rec("wa", 1, 0.1), _rec("wb", 1, 0.2), _rec("wc", 1, 0.3),
               _rec("wd", 1, 0.4), _rec("wa", 2, 0.5)]
    export = build_support_export_v3(_Coord(records), now=_NOW)
    # existing schema unchanged: one latest record per zone
    assert len(export["current_decisions"]) == 1
    per_window = next(iter(export["current_window_decisions"].values()))
    assert len(per_window) == 4
    assert len({d["window_ref"] for d in per_window}) == 4
    wa = [d for d in per_window if d["resolved_target_ha"] == 0.5]
    assert len(wa) == 1                      # the newer record of "wa" wins
    blob = json.dumps(export["current_window_decisions"])
    assert '"wa' not in blob and '"wd' not in blob and "wa-2" not in blob   # pseudonymized
