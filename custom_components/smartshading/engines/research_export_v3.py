"""Research Export v3 — LE 2.0 / Phase P11.9 (read-only, HA-free, duck-typed).

Privacy-safe, bounded, deterministic research export that answers baseline-vs-
adapted HONESTLY from data that is ALREADY persisted (no new ring, no fabricated
counterfactual, no current snapshot used as history):

  source per material decision = LearningStore decision records, whose
  ProvenanceSummary carries baseline_target_ha vs final_target_ha (adapted) +
  adaptation_sources + dispatch_status (executed), with the linked DecisionOutcome
  (observed) and the exact decision_id (attribution).  Survivorship from the
  persisted adoption terminal history.

Never mutates runtime, never dispatches, never saves, never resolves an outcome.

T21 Phase D4 audit note — what IS and IS NOT shared with support_export.py:
shared: the reason-code registry/collector (reason_codes.py), the
pseudonymization helper (diagnostics_privacy.pseudonymization_metadata),
runtime_mode derivation (models.runtime_mode.derive_authority). NOT shared:
decision_record.py's resolve_target_ha/resolve_active_influences/
resolve_dispatch_action/resolve_target_chain — those operate on the
coordinator's live decision-trace RING record shape (authorities map,
target_chain stages, no_dispatch dict) for a single cycle's explanation.
This module reads persisted LearningStore ProvenanceSummary/DecisionOutcome
objects instead — a different shape answering a different question
(baseline-vs-adapted attribution across history, not "what happened this
cycle"). Building an adapter to force the ring-shaped resolvers onto
ProvenanceSummary data would fabricate fields that were never recorded that
way; deliberately kept separate rather than doing that.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .diagnostics_privacy import (
    DEFAULT_FORBIDDEN_MARKERS,
    MAX_NESTED_DEPTH,
    MAX_STRING_LENGTH,
    NS_ADOPTION,
    NS_DECISION,
    NS_ENTRY,
    NS_WINDOW,
    NS_ZONE,
    Pseudonymizer,
    cap_records,
    contains_forbidden_substring,
    enforce_depth,
    is_json_safe,
    pseudonymization_metadata,
    truncate_strings,
)
from .export_budget import Slot, json_size, meta_reserve, trim_to_cap, water_fill
from ..models.runtime_mode import derive_authority
from ..models.decision_provenance import ProvenanceSummary
from . import reason_codes as rc

RESEARCH_EXPORT_SCHEMA_VERSION: int = 3

# beta.10: raised so the research export projects far more of the persisted
# learning store per zone (the store keeps up to 5000 outcomes / 500 transitions /
# 2000 snapshots per window), giving long-term learning data instead of only a
# recent slice.  cap_records keeps the NEWEST records and reports truncation; the
# all-zones ceiling and the byte cap (MAX_RESEARCH_EXPORT_BYTES) still bound the
# total export size and JSON serialisability.
MAX_RESEARCH_RECORDS_PER_ZONE = 2000
# Bounded ceiling for the aggregated all-zones export (per-zone cap × zones,
# clamped) so a many-zone install stays bounded and JSON-serialisable.
MAX_RESEARCH_RECORDS_ALL_ZONES = 8000
MAX_RESEARCH_WINDOW_SUMMARIES = 60
MAX_RESEARCH_EXPORT_BYTES = 2_000_000
# The aggregated export projects at most this many stored decisions in total
# (newest first, shared fairly between all windows).  Projecting every stored
# decision (up to 5000 per window) cost seconds of event-loop time on large
# installs although only a few hundred records fit into the byte budget; the
# records that are not projected are counted in record_accounting.
MAX_RESEARCH_PROJECTED_TOTAL = 3000
MIN_BUCKET_SAMPLE = 5  # smaller groups → insufficient_sample (no misleading stats)

# Improvement classification (single attributable thermal objective): neutral band.
_IMPROVEMENT_NEUTRAL_TOLERANCE = 0.10  # outcome_score is -1.0..+1.0

# Explicit, documented, deterministic bucket boundaries.
_CONFIDENCE_BUCKETS = ((0.0, 0.5, "low"), (0.5, 0.7, "medium"),
                       (0.7, 0.85, "high"), (0.85, 1.0001, "very_high"))
# Forecast trust buckets (trust score is 0..1).  Below APPLY_MIN a forecast bias
# is treated as "low trust" for the not-applied reason.
_FORECAST_TRUST_BUCKETS = ((0.0, 0.4, "low"), (0.4, 0.7, "medium"),
                           (0.7, 1.0001, "high"))
_FORECAST_TRUST_APPLY_MIN = 0.4
# Authority of the solar value that drove the decision — the explicit separation
# of measured/current vs forecast-bias vs fallback estimate vs no source vs legacy.
_SOLAR_AUTHORITY_BY_SOURCE = {
    "measured_sensor": "measured_current",
    "weather_estimate": "fallback_estimate",
    "unavailable": "no_source",
}
_SEASON_BY_MONTH = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring",
                    5: "spring", 6: "summer", 7: "summer", 8: "summer",
                    9: "autumn", 10: "autumn", 11: "autumn"}


def _iso_s(dt) -> str | None:
    try:
        if dt is None:
            return None
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except Exception:
        return None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _decision_time_context(dt, now) -> dict:
    """F24: UTC weekday/hour/minute + age_days for one decision timestamp.

    Pure day-of-week/time-of-day/age derivation from a timestamp already
    present in the export (decision_timestamp_utc) — exposes no new raw data,
    just makes existing-timestamp patterns (time-of-day, day-of-week, record
    age) analyzable without external post-processing.  UTC only, matching the
    HA-free/no-timezone-plumbing contract of this module (see module docstring).
    """
    out = {"decision_weekday": None, "decision_hour": None,
           "decision_minute": None, "decision_age_days": None}
    try:
        if dt is None:
            return out
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        out["decision_weekday"] = dt.weekday()  # 0=Monday .. 6=Sunday
        out["decision_hour"] = dt.hour
        out["decision_minute"] = dt.minute
        if now is not None:
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            out["decision_age_days"] = round((now.astimezone(timezone.utc) - dt).total_seconds()
                                              / 86400.0, 1)
    except Exception:
        return out
    return out


def _safe(fn, errors, name, default=None):
    try:
        return fn()
    except Exception:
        e = errors.setdefault(name, {"count": 0, "reason_codes": ["section_builder_failed"]})
        e["count"] += 1
        return default if default is not None else {"section_error": True}


def _learning_source_type(sources) -> str:
    s = {str(x) for x in (sources or ())}
    pos = any("position" in x or "target" in x for x in s)
    strat = any("strategy" in x or "threshold" in x or "timing" in x or "tier" in x for x in s)
    if pos and strat:
        return "position_and_strategy"
    if pos:
        return "position_learning"
    if strat:
        return "strategy_learning"
    if any("forecast" in x for x in s):
        return "forecast"
    return "none"


def _zone_runtime_mode(c) -> str:
    """Derived runtime mode of the (first) zone — PUBLIC_SAFE label only."""
    try:
        zid = next(iter(getattr(c, "zones", {}) or {}), None)
        eff = getattr(c, "effective_zone_execution", None)
        cfg = eff(zid) if (eff and zid is not None) else None
        return derive_authority(
            bool(getattr(cfg, "learning_enabled", False)),
            bool(getattr(cfg, "active_control_enabled", False)),
        ).mode.value
    except Exception:
        return "unknown"


def build_research_export_v3(coordinator, *, now=None, integration_version="unknown") -> dict:
    now = now or datetime.now(timezone.utc)
    c = coordinator
    entry_id = getattr(getattr(c, "config_entry", None), "entry_id", None)
    pz = Pseudonymizer(entry_id)
    errors: dict = {}
    try:
        store = getattr(c, "_learning_store", None)
    except Exception:
        store = None
        errors["learning_store"] = {"count": 1, "reason_codes": ["store_access_failed"]}

    # ---- project persisted decisions into research records (honest) ----
    # Exclusion accounting: excluded records must never silently vanish (survivorship
    # bias guard) — every examined decision is counted as eligible or excluded-by-reason.
    accounting = {"examined": 0, "excluded": {}}

    def _records():
        recs = _project_store_records(store, pz, accounting, now=now)
        # deterministic order: by timestamp then decision_ref.
        recs.sort(key=lambda r: (r.get("decision_timestamp_utc") or "", r.get("decision_ref") or ""))
        # F24: stable chronological ordinal — lets a consumer place records in
        # relative sequence even when timestamps coincide or are coarse.
        for _i, _r in enumerate(recs):
            _r["sample_index"] = _i
        return recs

    research_records = _safe(_records, errors, "research_records", default=[])
    capped, rec_trunc = cap_records(research_records if isinstance(research_records, list) else [],
                                    MAX_RESEARCH_RECORDS_PER_ZONE)

    contract: dict = {
        "research_export_schema_version": RESEARCH_EXPORT_SCHEMA_VERSION,
        "generated_at_utc": _iso_s(now),
        "integration_version": integration_version,
        "export_scope": "entry_zone",
        "research_contract": {
            "baseline": "deterministic ProvenanceSummary.baseline_target_ha (no learned delta)",
            "adapted": "ProvenanceSummary.final_target_ha after learned adaptation",
            "executed": "ProvenanceSummary.dispatch_status (actual dispatch outcome)",
            "observed": "linked DecisionOutcome (resolution_status/outcome_score/objectives)",
            "counterfactual": "not_available — no stored counterfactual simulation",
            "attribution": "attributable only when adapted, single learning source, "
                           "no confounder, outcome resolved complete",
        },
        "pseudonymization": _safe(lambda: pseudonymization_metadata(
            stability_scope="config_entry",
            security_note="deterministic pseudonymization, NOT strong anonymization "
                          "against an actor who knows the config entry id"),
            errors, "pseudonymization"),
        "system": _safe(lambda: {
            "entry_ref": pz.ref(NS_ENTRY, entry_id),
            "zone_ref": pz.ref(NS_ZONE, next(iter(getattr(c, "zones", {}) or {}), None)),
            "window_count": len(getattr(c, "windows", {}) or {}),
            "runtime_mode": _zone_runtime_mode(c),
            "rain_sensor_configured": getattr(c, "_rain_sensor_id", None) is not None,
            "contact_sensor_any_configured": any(
                bool(getattr(w, "contact_entity_ids", None))
                for w in (getattr(c, "windows", {}) or {}).values()
            ),
        }, errors, "system"),
        "research_records": capped,
        "aggregations": _safe(lambda: _aggregations(research_records, [c]), errors, "aggregations"),
        "history_metadata": _safe(lambda: _history_metadata(
            research_records if isinstance(research_records, list) else [], len(capped),
            store_scope="persistent_learning_history"), errors, "history_metadata"),
        "development_summary": _safe(
            lambda: _development_summary(
                research_records if isinstance(research_records, list) else [], [c]),
            errors, "development_summary"),
        "adoption_timeline": _safe(lambda: _adoption_timeline([c], pz),
                                   errors, "adoption_timeline"),
        "long_term_summary": _safe(lambda: _long_term_summary([c]),
                                   errors, "long_term_summary"),
        "survivorship": _safe(lambda: _survivorship([c]), errors, "survivorship"),
        "per_window_summaries": _safe(lambda: _per_window(capped, pz), errors,
                                      "per_window_summaries"),
        "record_accounting": {
            "total_decisions_examined": accounting["examined"],
            "eligible_record_count": (len(research_records)
                                      if isinstance(research_records, list) else 0),
            "excluded_record_count": sum(accounting["excluded"].values()),
            "excluded_by_reason": dict(sorted(accounting["excluded"].items())),
            "capped_record_count": len(capped),
            "serialized_record_count": None,  # filled after byte truncation below
            "record_cap": MAX_RESEARCH_RECORDS_PER_ZONE,
        },
        "data_availability": {
            "research_records": ("available" if research_records else "not_available"),
            "counterfactual": "not_available",
            "solar_buckets": "available",  # source authority persisted in summary
            "forecast_buckets": "available",  # forecast trust/delta persisted in summary
            "confidence_buckets": "available_from_adoption_history",
            "reliability_buckets": "not_available",   # not in the persisted summary
            "behavior_mode_buckets": "not_available",  # not in the persisted summary
            "per_decision_confidence": "not_available",  # only adoption snapshots exist
            "per_decision_reliability": "not_available",
            "adoption_timeline": "available_from_adoption_history",
            "long_term_decision_evolution": "available_from_daily_buckets",
        },
        "section_errors": errors,
    }
    # T21 Phase D3: was an unconditional {} — now uses the same shared
    # collector/registry support_export.py uses, so a code present in this
    # export is actually described instead of silently omitted.
    contract["reason_codes"] = rc.collect_reason_codes_from_contract(contract)
    contract = enforce_depth(truncate_strings(contract, max_len=MAX_STRING_LENGTH),
                             max_depth=MAX_NESTED_DEPTH)
    contract = _byte_cap(contract, rec_trunc)
    # serialized_record_count is only known AFTER byte truncation removed records.
    if (isinstance(contract.get("record_accounting"), dict)
            and isinstance(contract.get("research_records"), list)):
        contract["record_accounting"]["serialized_record_count"] = len(
            contract["research_records"])
    if not is_json_safe(contract):
        return {"research_export_schema_version": RESEARCH_EXPORT_SCHEMA_VERSION,
                "generated_at_utc": _iso_s(now),
                "section_errors": {"json_safety": {"count": 1, "reason_codes": ["json_unsafe"]}}}
    return contract


def _history_metadata(eligible_records, serialized_count, *, store_scope,
                      not_projected: int = 0) -> dict:
    """Transparent history span/coverage for an export (privacy-safe — timestamps
    and counts only).  Makes it explicit whether the export is the full persisted
    learning history or a bounded recent sample, and the actual data span."""
    stamps = sorted(r.get("decision_timestamp_utc") for r in eligible_records
                    if r.get("decision_timestamp_utc"))
    total = len(eligible_records)
    return {
        "store_scope": store_scope,
        "oldest_record_utc": stamps[0] if stamps else None,
        "newest_record_utc": stamps[-1] if stamps else None,
        # F24: same values under the period_*_utc naming the task requested —
        # explicit aliases, not a second computation, so they can never drift.
        "period_start_utc": stamps[0] if stamps else None,
        "period_end_utc": stamps[-1] if stamps else None,
        "records_total_available": total,
        "records_not_projected": not_projected,
        "records_exported": serialized_count,
        "truncated": serialized_count < total or not_projected > 0,
        "cap_reason": ("record_cap_or_byte_cap" if serialized_count < total or not_projected > 0
                       else "within_cap"),
        "store_retention_per_window": {
            "decisions": 5000,
            "outcomes": 5000,
            "transitions": 500,
            "overrides": 200,
            "snapshots": 2000,
            "note": "oldest records evicted when capacity is reached; aggregate "
                    "profiles and adoption history are retained separately",
        },
    }


def _collect_window_decisions(store, accounting) -> list:
    """``(window_id, decisions)`` pairs of one learning store.

    Read failures are accounted (so no decision silently vanishes from the
    survivorship count) and never raised.
    """
    out: list = []
    if store is None:
        return out
    try:
        window_ids = list(store.window_ids())
    except Exception:
        # F7: this store's decisions are unaccounted for by the caller-level
        # accounting dict too — bump a dedicated reason so the failure itself
        # is visible instead of silently lowering total_decisions_examined.
        accounting["excluded"]["store_read_error"] = (
            accounting["excluded"].get("store_read_error", 0) + 1)
        return out
    for wid in window_ids:
        try:
            decs = store.get_decisions(wid)
        except Exception:
            # F7: same accounting gap, per-window — the affected window's
            # decisions previously vanished from the survivorship count entirely.
            accounting["excluded"]["window_read_error"] = (
                accounting["excluded"].get("window_read_error", 0) + 1)
            continue
        out.append((wid, list(decs or [])))
    return out


def _newest_decisions(decs, limit: int) -> list:
    """The *limit* newest decisions (by timestamp; ties keep the store's order)."""
    if limit <= 0:
        return []
    try:
        return sorted(decs, key=lambda d: d.decision_timestamp, reverse=True)[:limit]
    except Exception:
        # No usable timestamps: the store hands decisions out newest first.
        return list(decs)[:limit]


def _project_windows(windows, limits, pz, accounting, now=None) -> list:
    """Project the newest ``limit`` decisions of every window into research records.

    ``limits[i]`` is None for "all".  Decisions beyond the limit are still counted
    as examined and excluded-by-reason so the accounting stays complete.
    """
    recs: list = []
    for (wid, decs), limit in zip(windows, limits):
        if limit is not None and limit < len(decs):
            skipped = len(decs) - limit
            accounting["examined"] += skipped
            accounting["excluded"]["projection_limit"] = (
                accounting["excluded"].get("projection_limit", 0) + skipped)
            decs = _newest_decisions(decs, limit)
        for d in decs:
            accounting["examined"] += 1
            # Eligible if it carries EITHER a compact summary (demoted records) OR
            # full provenance (recent records) — reading only `summary` would drop
            # every recent full-provenance decision (the active window of interest).
            if (getattr(d, "summary", None) is None
                    and getattr(d, "provenance", None) is None):
                accounting["excluded"]["no_provenance"] = (
                    accounting["excluded"].get("no_provenance", 0) + 1)
                continue
            r = _project_decision(d, wid, pz, now=now)
            if r is None:
                accounting["excluded"]["not_projectable"] = (
                    accounting["excluded"].get("not_projectable", 0) + 1)
                continue
            recs.append(r)
    return recs


def _project_store_records(store, pz, accounting, now=None) -> list:
    """Project a single learning store's persisted decisions into research records.

    Every examined decision is counted as eligible or excluded-by-reason so no
    record silently vanishes (survivorship-bias guard).
    """
    windows = _collect_window_decisions(store, accounting)
    return _project_windows(windows, [None] * len(windows), pz, accounting, now=now)


def _record_sort_key(r):
    return (r.get("decision_timestamp_utc") or "", r.get("decision_ref") or "")


def _no_zone_research_export(now, integration_version, export_scope="system_all_zones") -> dict:
    return {
        "research_export_schema_version": RESEARCH_EXPORT_SCHEMA_VERSION,
        "generated_at_utc": _iso_s(now),
        "integration_version": integration_version,
        "export_scope": export_scope,
        "overall_status": "no_active_zone",
        "system": {"zone_count": 0, "window_count": 0},
        "research_records": [],
        "record_accounting": {"total_decisions_examined": 0, "eligible_record_count": 0,
                              "zone_count": 0},
        "section_errors": {"zones": {"count": 1,
                                     "reason_codes": ["no_active_zone_coordinator"]}},
    }


def iter_research_export_all_zones(coordinators, *, now=None, integration_version="unknown",
                                   byte_cap: int | None = MAX_RESEARCH_EXPORT_BYTES,
                                   selected_entry_id: str | None = None,
                                   export_scope: str = "system_all_zones"):
    """Generator form of :func:`build_research_export_all_zones`.

    Yields after every zone so an asynchronous caller can hand control back to the
    event loop; the return value is the export.  With ``byte_cap=None`` the export
    is returned assembled but not yet trimmed or sanitised, for a caller that
    shares one byte budget with another payload (see
    :func:`research_history_groups` / :func:`finalize_research_all_zones`).

    ``selected_entry_id`` (the config entry whose diagnostics are downloaded) adds
    ``selected_entry_ref`` / ``selected_zone_ref`` at the top level, taken from the
    matching ``per_zone`` block; without it the export is unchanged.
    ``export_scope`` names what the caller passes in: the diagnostics download
    hands over the coordinator of one zone and states ``entry_zone``.
    """
    now = now or datetime.now(timezone.utc)
    coords = [c for c in (coordinators or []) if c is not None]
    errors: dict = {}
    if not coords:
        empty = _no_zone_research_export(now, integration_version, export_scope)
        if selected_entry_id is not None:
            empty.update({"selected_entry_ref": None, "selected_zone_ref": None})
        return empty
    # Stable shared pseudonymizer seed (first zone entry id → deterministic).
    seed = getattr(getattr(coords[0], "config_entry", None), "entry_id", None)
    pz = Pseudonymizer(seed)
    accounting = {"examined": 0, "excluded": {}}
    zone_windows: list = []
    for c in coords:
        store = getattr(c, "_learning_store", None)
        zone_windows.append(_safe(lambda: _collect_window_decisions(store, accounting),
                                  errors, "research_records", default=[]))
    # Fair, bounded projection: newest decisions first, shared between all windows.
    counts = [len(decs) for wl in zone_windows for _wid, decs in wl]
    flat_limits = water_fill(counts, MAX_RESEARCH_PROJECTED_TOTAL)
    all_records: list = []
    per_zone: list = []
    pos = 0
    for c, wl in zip(coords, zone_windows):
        before = accounting["examined"]
        limits = flat_limits[pos:pos + len(wl)]
        pos += len(wl)
        recs = _safe(lambda: _project_windows(wl, limits, pz, accounting, now=now), errors,
                     "research_records", default=[])
        recs = recs if isinstance(recs, list) else []
        entry_id = getattr(getattr(c, "config_entry", None), "entry_id", None)
        zone_ref = pz.ref(NS_ZONE, next(iter(getattr(c, "zones", {}) or {}), None))
        for r in recs:
            r["zone_ref"] = zone_ref
        all_records.extend(recs)
        per_zone.append({
            "entry_ref": pz.ref(NS_ENTRY, entry_id),
            "zone_ref": zone_ref,
            "window_count": len(getattr(c, "windows", {}) or {}),
            "runtime_mode": _zone_runtime_mode(c),
            "examined": accounting["examined"] - before,
            "eligible": len(recs),
        })
        yield
    selected = {"selected_entry_ref": None, "selected_zone_ref": None}
    for c, block in zip(coords, per_zone):
        if getattr(getattr(c, "config_entry", None), "entry_id", None) == selected_entry_id:
            selected = {"selected_entry_ref": block["entry_ref"],
                        "selected_zone_ref": block["zone_ref"]}
            break
    all_records.sort(key=_record_sort_key)
    # F24: stable chronological ordinal across the aggregated all-zones set.
    for _i, _r in enumerate(all_records):
        _r["sample_index"] = _i
    cap = min(MAX_RESEARCH_RECORDS_ALL_ZONES,
              MAX_RESEARCH_RECORDS_PER_ZONE * len(coords))
    capped, rec_trunc = cap_records(all_records, cap)
    total_windows = sum(len(getattr(c, "windows", {}) or {}) for c in coords)
    not_projected = accounting["excluded"].get("projection_limit", 0)
    contract: dict = {
        "research_export_schema_version": RESEARCH_EXPORT_SCHEMA_VERSION,
        "generated_at_utc": _iso_s(now),
        "integration_version": integration_version,
        "export_scope": export_scope,
        "overall_status": ("degraded" if errors else "ok"),
        # T21 Phase D4: was the vague/undocumented "export" — this export
        # shares ONE Pseudonymizer instance (seeded by the FIRST zone's
        # entry_id) across every zone's refs, unlike support_export.py's
        # all-zones aggregate (each zone gets its own per-zone-seeded
        # Pseudonymizer, "per_zone_config_entry"). Different, genuine
        # semantics — not consolidated, just named honestly.
        "pseudonymization": pseudonymization_metadata(
            stability_scope=("shared_seed_all_zones" if export_scope == "system_all_zones"
                             else "config_entry")),
        "system": {
            "zone_count": len(coords),
            "window_count": total_windows,
            "runtime_modes": sorted({_zone_runtime_mode(c) for c in coords}),
        },
        "per_zone": per_zone,
        "research_records": capped,
        "aggregations": _safe(lambda: _aggregations(all_records, coords), errors, "aggregations"),
        "history_metadata": _safe(lambda: _history_metadata(
            all_records, len(capped), store_scope="persistent_learning_history",
            not_projected=not_projected),
            errors, "history_metadata"),
        "development_summary": _safe(
            lambda: _development_summary(all_records, coords),
            errors, "development_summary"),
        "adoption_timeline": _safe(lambda: _adoption_timeline(coords, pz),
                                   errors, "adoption_timeline"),
        "long_term_summary": _safe(lambda: _long_term_summary(coords),
                                   errors, "long_term_summary"),
        "survivorship": _safe(lambda: _survivorship(coords), errors, "survivorship"),
        "per_window_summaries": _safe(lambda: _per_window(capped, pz), errors,
                                      "per_window_summaries"),
        "record_accounting": {
            "zone_count": len(coords),
            "total_decisions_examined": accounting["examined"],
            "eligible_record_count": len(all_records),
            "excluded_record_count": sum(accounting["excluded"].values()),
            "excluded_by_reason": dict(sorted(accounting["excluded"].items())),
            "capped_record_count": len(capped),
            "serialized_record_count": len(capped),   # refreshed if the byte budget trims further
            "record_cap": cap,
            "projection_limit": {"max_projected_records": MAX_RESEARCH_PROJECTED_TOTAL,
                                 "not_projected_count": not_projected},
            "cap_reason": ("per_zone_cap_times_zones_bounded"
                           if len(all_records) > cap else "within_cap"),
        },
        "data_availability": {
            "research_records": ("available" if all_records else "not_available"),
            "solar_buckets": "available", "forecast_buckets": "available",
            "adoption_timeline": "available_from_adoption_history",
            "long_term_decision_evolution": "available_from_daily_buckets",
        },
        "section_errors": errors,
    }
    if selected_entry_id is not None:
        contract.update(selected)
    if byte_cap is None:
        return contract
    groups, commit = research_history_groups(contract)
    report = trim_to_cap(contract, groups, byte_cap, reserve=meta_reserve(0),
                         sync=commit)
    commit()
    return finalize_research_all_zones(contract, report, now=now)


def build_research_export_all_zones(coordinators, *, now=None,
                                    integration_version="unknown",
                                    byte_cap: int = MAX_RESEARCH_EXPORT_BYTES) -> dict:
    """Aggregate, privacy-safe Research Export across ALL active zone coordinators.

    Collects eligible records from every zone store into one dataset and runs the
    same aggregation logic, so counts, solar/forecast buckets and per-window
    summaries are correct cross-zone sums.  No active zone → an honest no-zone
    section_error (never a misleading healthy empty export).  A single shared
    pseudonymizer keeps refs stable + namespace-separated within the export.

    The byte cap is shared fairly between the zones (every record carries its
    ``zone_ref``); the newest records of each zone are kept.
    """
    gen = iter_research_export_all_zones(coordinators, now=now,
                                         integration_version=integration_version,
                                         byte_cap=byte_cap)
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def research_history_groups(contract) -> tuple:
    """``(groups, commit)`` for the all-zones research records.

    One group per zone (records are partitioned by ``zone_ref``, keeping their
    chronological order).  Trimming works on the partitions; ``commit`` merges
    them back into ``contract["research_records"]`` in the original order.
    """
    recs = contract.get("research_records") if isinstance(contract, dict) else None
    parts: dict = {}
    for r in recs or []:
        parts.setdefault(r.get("zone_ref") if isinstance(r, dict) else None, []).append(r)
    slots = [Slot("research_records", parts[k], oldest_first=True)
             for k in sorted(parts, key=lambda k: (k is None, str(k)))]

    def commit() -> None:
        if isinstance(contract.get("research_records"), list):
            merged = [r for sl in slots for r in sl.records]
            merged.sort(key=_record_sort_key)
            contract["research_records"] = merged

    return [[sl] for sl in slots], commit


def _refresh_research_after_trim(contract: dict) -> None:
    """Make derived sections describe the records that are actually exported."""
    recs = contract.get("research_records")
    if not isinstance(recs, list):
        return
    hm = contract.get("history_metadata")
    if isinstance(hm, dict) and "records_exported" in hm:
        hm["records_exported"] = len(recs)
        total = hm.get("records_total_available", len(recs))
        if len(recs) < total or hm.get("records_not_projected"):
            hm["truncated"] = True
            hm["cap_reason"] = "record_cap_or_byte_cap"
    if isinstance(contract.get("per_window_summaries"), list):
        contract["per_window_summaries"] = _per_window(recs, None)
    acct = contract.get("record_accounting")
    if isinstance(acct, dict):
        acct["serialized_record_count"] = len(recs)


def finalize_research_all_zones(contract: dict, report, *, now=None,
                                budget_scope: str | None = None) -> dict:
    """Write truthful truncation metadata, refresh derived sections, sanitise."""
    now = now or datetime.now(timezone.utc)
    export_scope = contract.get("export_scope", "system_all_zones")
    secs = {}
    for g in getattr(report, "groups", None) or []:
        for name, v in g.sections.items():
            agg = secs.setdefault(name, {"original_count": 0, "final_count": 0, "removed_count": 0})
            for k in agg:
                agg[k] += v[k]
    if report is not None:
        acct = contract.get("record_accounting") if isinstance(contract, dict) else None
        if not secs and isinstance(acct, dict):
            eligible = acct.get("eligible_record_count", 0) or 0
            kept = acct.get("capped_record_count", eligible) or 0
            secs = {"research_records": {"truncated": kept < eligible, "total": eligible,
                                         "kept": kept}}
        _refresh_research_after_trim(contract)
        # Exact size of what is exported, measured after the refresh and before the
        # truncation record (which carries this number) is added.
        final_bytes = json_size(contract)
        trunc = {"applied": report.applied, "original_bytes": report.original_bytes,
                 "final_bytes": final_bytes, "byte_cap": report.byte_cap,
                 "cap_met": final_bytes <= report.byte_cap, "sections": secs}
        if budget_scope:
            trunc["budget_scope"] = budget_scope
        contract["truncation"] = trunc
    else:
        _refresh_research_after_trim(contract)
    contract = enforce_depth(truncate_strings(contract, max_len=MAX_STRING_LENGTH),
                             max_depth=MAX_NESTED_DEPTH)
    if not is_json_safe(contract):
        return {"research_export_schema_version": RESEARCH_EXPORT_SCHEMA_VERSION,
                "generated_at_utc": _iso_s(now), "export_scope": export_scope,
                "section_errors": {"json_safety": {"count": 1, "reason_codes": ["json_unsafe"]}}}
    return contract


def _first_attr(obj, *names):
    """Return the first present, non-None attribute among ``names``."""
    for n in names:
        v = getattr(obj, n, None)
        if v is not None:
            return v
    return None


def _project_decision(d, wid, pz, *, now=None) -> dict | None:
    summary = getattr(d, "summary", None)
    if summary is None:
        # Recent records keep full provenance (summary is only populated when a
        # record is demoted beyond the full-retention window).  Derive the same
        # compact view from provenance so the active window is not excluded.
        prov = getattr(d, "provenance", None)
        if prov is not None:
            try:
                summary = ProvenanceSummary.from_provenance(prov)
            except Exception:
                summary = None
    if summary is None:
        return None
    # The real ProvenanceSummary uses *_requested_target_ha; tolerate the short
    # field names as a fallback so both real and synthetic records are read.
    base = _num(_first_attr(summary, "baseline_requested_target_ha", "baseline_target_ha"))
    adapted = _num(_first_attr(summary, "final_requested_target_ha", "final_target_ha"))
    sources = getattr(summary, "adaptation_sources", frozenset()) or frozenset()
    # Solar source authority + forecast usage (carried in the summary; populated
    # from provenance for recent records, None/legacy for pre-extension data).
    sel_solar = getattr(summary, "selected_solar_source", None)
    solar_quality = getattr(summary, "solar_source_quality", None)
    solar_authority = _solar_authority(sel_solar)
    solar_is_fallback = (sel_solar == "weather_estimate"
                         or solar_quality == "estimated_low")
    fc_trust = _num(getattr(summary, "forecast_trust_score", None))
    fc_delta = _num(getattr(summary, "forecast_modifier_delta_wm2", None))
    forecast_in_sources = any("forecast" in str(s) for s in sources)
    forecast_available = fc_trust is not None or forecast_in_sources
    forecast_applied = forecast_in_sources or (fc_delta is not None and fc_delta != 0)
    if forecast_applied:
        forecast_not_applied_reason = None
    elif not forecast_available:
        forecast_not_applied_reason = "forecast_unavailable"
    elif fc_trust is not None and fc_trust < _FORECAST_TRUST_APPLY_MIN:
        forecast_not_applied_reason = "low_trust"
    else:
        forecast_not_applied_reason = "no_threshold_effect"
    is_adapted = bool(sources) and base is not None and adapted is not None and base != adapted
    outcome = getattr(d, "outcome", None)
    confounders: list = []
    score = None
    resolution = None
    objective = None
    if outcome is not None:
        if getattr(outcome, "override_occurred", False):
            confounders.append("manual_override")
        mo = getattr(outcome, "multi_objective", None)
        if mo is not None:
            # The real model exposes confounded on multi_objective.reliability; keep
            # the flat mo.confounded read for backward-compatible callers/tests.
            _rel = getattr(mo, "reliability", None)
            if getattr(_rel, "confounded", False) or getattr(mo, "confounded", False):
                confounders.append("thermal_confounded")
            # Solar source was a fallback/low quality at decision time → make the
            # measured-vs-fallback difference visible and non-attributable.
            _conf = getattr(mo, "confounders", None)
            if getattr(_conf, "solar_fallback_confounded", False):
                confounders.append("solar_fallback")
        score = _num(getattr(outcome, "outcome_score", None))
        resolution = getattr(outcome, "resolution_status", None)
    src_type = _learning_source_type(sources)
    # Attribution requires exactly ONE primitive learning source.  "position_and_strategy"
    # is multi-source and must never receive single-source credit (P11.9 contract).
    single_source = src_type in ("position_learning", "strategy_learning", "forecast")
    # baseline comparison kept honest: missing base/adapted is "unknown", never
    # silently folded into "baseline unchanged".
    if base is None or adapted is None:
        baseline_comparison = "unknown"
    elif is_adapted:
        baseline_comparison = "adapted"
    else:
        baseline_comparison = "unchanged"
    attributable = bool(
        is_adapted and single_source and not confounders and resolution == "complete")
    # improvement classification — ONLY for attributable, resolved, scored records.
    if attributable and score is not None:
        if score > _IMPROVEMENT_NEUTRAL_TOLERANCE:
            objective = "improved"
        elif score < -_IMPROVEMENT_NEUTRAL_TOLERANCE:
            objective = "degraded"
        else:
            objective = "neutral"
    else:
        objective = "inconclusive"
    if confounders:
        attribution_status = "confounded"
    elif attributable:
        attribution_status = "attributable"
    elif is_adapted and src_type == "position_and_strategy":
        # multiple learning sources contributed — kept in total/adapted counts but
        # never credited to a single source.
        attribution_status = "multi_source"
    else:
        attribution_status = "inconclusive"
    _time_ctx = _decision_time_context(getattr(d, "decision_timestamp", None), now)
    return {
        "decision_ref": pz.ref(NS_DECISION, getattr(d, "decision_id", None)),
        "window_ref": pz.ref(NS_WINDOW, wid),
        "decision_timestamp_utc": _iso_s(getattr(d, "decision_timestamp", None)),
        **_time_ctx,
        "shading_state": getattr(summary, "shading_state", None),
        "baseline_target_ha": base,
        "adapted_target_ha": adapted,
        "is_adapted": is_adapted,
        "baseline_comparison": baseline_comparison,
        "delta_baseline_adapted_ha": (adapted - base) if (is_adapted) else 0,
        "executed_dispatch_status": getattr(summary, "dispatch_status", None),
        "is_recommendation_only": str(getattr(summary, "dispatch_status", None) or "").lower()
            in ("recommendation_only",),
        "learning_source_type": src_type,
        "outcome_status": getattr(d, "outcome_status", None),
        "outcome_resolution_status": resolution,
        "outcome_score": score,
        "confounder_codes": confounders,
        "attribution_status": attribution_status,
        "thermal_objective_classification": objective,
        "season_bucket": _SEASON_BY_MONTH.get(
            getattr(getattr(d, "decision_timestamp", None), "month", 0), "unknown"),
        "lifecycle_bucket": getattr(outcome, "lifecycle_state", None) if outcome else None,
        # Solar source authority + forecast usage (privacy-safe, no raw values).
        "selected_solar_source": sel_solar if sel_solar is not None else "not_recorded",
        "solar_source_quality": solar_quality if solar_quality is not None else "not_recorded",
        "solar_authority": solar_authority,
        "solar_is_fallback": solar_is_fallback,
        "forecast_available": forecast_available,
        "forecast_applied": forecast_applied,
        "forecast_not_applied_reason": forecast_not_applied_reason,
        "forecast_trust_bucket": _trust_bucket(fc_trust),
        "forecast_threshold_delta_wm2": fc_delta,
    }


def _aggregations(records, coords) -> dict:
    # records == ALL eligible projected records across the given coordinator(s),
    # (computed BEFORE the per-record count
    # cap and byte truncation), so aggregations use the full eligible dataset.  The
    # serialized record list is a bounded sample — see record_accounting for the
    # eligible/capped/serialized counts.
    total = len(records)
    adapted = [r for r in records if r.get("is_adapted")]
    unchanged = [r for r in records if r.get("baseline_comparison") == "unchanged"]
    unknown = [r for r in records if r.get("baseline_comparison") == "unknown"]
    multi_source = [r for r in records if r.get("attribution_status") == "multi_source"]
    dispatched_adapted = [r for r in adapted
                          if r.get("executed_dispatch_status") in ("sent", "SENT")]
    with_outcome = [r for r in records if r.get("outcome_status") not in (None, "none", "pending")]
    attributable = [r for r in records if r.get("attribution_status") == "attributable"]
    improved = [r for r in attributable if r.get("thermal_objective_classification") == "improved"]
    neutral = [r for r in attributable if r.get("thermal_objective_classification") == "neutral"]
    degraded = [r for r in attributable if r.get("thermal_objective_classification") == "degraded"]
    inconclusive = [r for r in records if r.get("attribution_status") != "attributable"]
    cb = _confidence_buckets(coords)
    cb["scope"] = "adoption_history_snapshots"  # NOT per-decision confidence
    return {
        "total_eligible_decisions": total,
        "eligible_record_count": total,
        "aggregation_record_count": total,
        "aggregation_scope": "all_eligible_records",
        "baseline_unchanged_count": len(unchanged),
        "baseline_unknown_count": len(unknown),
        "adapted_count": len(adapted),
        "multi_source_count": len(multi_source),
        "adaptation_rate": round(len(adapted) / total, 4) if total else 0.0,
        "dispatched_adapted_count": len(dispatched_adapted),
        "outcomes_observed": len(with_outcome),
        "outcomes_attributable": len(attributable),
        "outcomes_inconclusive": len(inconclusive),
        # better/worse stated ONLY for attributable single-source thermal objective;
        # no global score, multi-source never credited here.
        "thermal_objective": {
            "improved_count": len(improved),
            "neutral_count": len(neutral),
            "degraded_count": len(degraded),
            "sample": len(attributable),
            "sample_status": ("available" if len(attributable) >= MIN_BUCKET_SAMPLE
                              else "insufficient_sample"),
        },
        "by_learning_source": _bucket_counts(records, "learning_source_type"),
        "by_season": _bucket_counts(records, "season_bucket"),
        "season_basis": "northern_hemisphere_calendar",
        "by_lifecycle": _bucket_counts(records, "lifecycle_bucket"),
        "confidence_buckets": cb,
        "solar_forecast": _solar_forecast_aggregations(records),
    }


def _solar_authority(selected_solar_source) -> str:
    if selected_solar_source is None:
        return "legacy_not_recorded"
    return _SOLAR_AUTHORITY_BY_SOURCE.get(selected_solar_source, "unknown")


def _trust_bucket(score) -> str:
    if score is None:
        return "not_recorded"
    for lo, hi, name in _FORECAST_TRUST_BUCKETS:
        if lo <= score < hi:
            return name
    return "unknown"


def _solar_forecast_aggregations(records) -> dict:
    """Privacy-safe solar-source / forecast-usage aggregates over all eligible
    records.  Counts and buckets only — never raw exposure values or entity ids."""
    total = len(records)
    with_outcome = [r for r in records
                    if r.get("outcome_status") not in (None, "none", "pending")]
    fallback = [r for r in records if r.get("solar_is_fallback")]
    fallback_confounded = [r for r in with_outcome
                           if "solar_fallback" in (r.get("confounder_codes") or [])]
    # measured vs fallback vs no_source vs not_recorded (mutually exclusive).
    mvf = {"measured": 0, "fallback": 0, "no_source": 0, "not_recorded": 0}
    for r in records:
        auth = r.get("solar_authority")
        if auth == "measured_current":
            mvf["measured"] += 1
        elif auth == "fallback_estimate":
            mvf["fallback"] += 1
        elif auth == "no_source":
            mvf["no_source"] += 1
        else:
            mvf["not_recorded"] += 1
    # forecast usage
    fc_available = [r for r in records if r.get("forecast_available")]
    fc_applied = [r for r in records if r.get("forecast_applied")]
    not_applied_reasons: dict = {}
    for r in records:
        reason = r.get("forecast_not_applied_reason")
        if reason is not None:
            not_applied_reasons[reason] = not_applied_reasons.get(reason, 0) + 1
    deltas = [r.get("forecast_threshold_delta_wm2") for r in records
              if isinstance(r.get("forecast_threshold_delta_wm2"), (int, float))
              and not isinstance(r.get("forecast_threshold_delta_wm2"), bool)]
    delta_stats = {
        "sample": len(deltas),
        "min_wm2": round(min(deltas), 2) if deltas else None,
        "max_wm2": round(max(deltas), 2) if deltas else None,
        "avg_wm2": round(sum(deltas) / len(deltas), 2) if deltas else None,
        "sample_status": ("available" if len(deltas) >= MIN_BUCKET_SAMPLE
                          else "insufficient_sample"),
    }
    return {
        "by_selected_solar_source": _bucket_counts(records, "selected_solar_source"),
        "by_solar_source_quality": _bucket_counts(records, "solar_source_quality"),
        "by_solar_authority": _bucket_counts(records, "solar_authority"),
        "authority_separation": {
            "measured_current": mvf["measured"],
            "forecast_threshold_bias_only": len(
                [r for r in records if r.get("forecast_applied")
                 and r.get("solar_authority") == "measured_current"]),
            "fallback_estimate": mvf["fallback"],
            "no_source": mvf["no_source"],
            "legacy_not_recorded": mvf["not_recorded"],
        },
        "measured_vs_fallback": {
            **mvf,
            "fallback_rate": round(len(fallback) / total, 4) if total else 0.0,
        },
        "solar_fallback_decisions": {
            "count": len(fallback),
            "share": round(len(fallback) / total, 4) if total else 0.0,
        },
        "solar_fallback_confounded_outcomes": {
            "count": len(fallback_confounded),
            "share": (round(len(fallback_confounded) / len(with_outcome), 4)
                      if with_outcome else 0.0),
            "basis": "resolved_outcomes",
        },
        "forecast_usage": {
            "available_count": len(fc_available),
            "applied_count": len(fc_applied),
            "applied_rate": round(len(fc_applied) / total, 4) if total else 0.0,
            "not_applied_by_reason": dict(sorted(not_applied_reasons.items())),
            "trust_buckets": _bucket_counts(records, "forecast_trust_bucket"),
            "threshold_delta": delta_stats,
        },
    }


def _bucket_counts(records, key) -> dict:
    out: dict = {}
    for r in records:
        b = r.get(key)
        if b is None:
            b = "unknown"
        out[str(b)] = out.get(str(b), 0) + 1
    return dict(sorted(out.items()))


def _development_summary(eligible_records, coords) -> dict:
    """How SmartShading started learning and how it has evolved.

    Answers: how old is the learning data, how many records exist, what
    adoptions are active, what was rolled back/rejected, how confident is
    the system in the current adaptation state.  Derived from the already-
    projected eligible records + coordinator adoption state.

    All values are counts/timestamps only — no raw entity ids or positions.
    """
    stamps = sorted(r.get("decision_timestamp_utc") for r in eligible_records
                    if r.get("decision_timestamp_utc"))
    total = len(eligible_records)
    adapted = sum(1 for r in eligible_records if r.get("is_adapted"))
    dispatched = sum(1 for r in eligible_records
                     if r.get("executed_dispatch_status") in ("sent", "SENT"))
    recommendation_only = sum(1 for r in eligible_records if r.get("is_recommendation_only"))
    resolved = sum(1 for r in eligible_records
                   if r.get("outcome_resolution_status") == "complete")
    improved = sum(1 for r in eligible_records
                   if r.get("thermal_objective_classification") == "improved")

    # Active adoptions (live runtime — may differ from terminal history).
    active_pos = 0
    for c in coords:
        active_pos += len(getattr(c, "_adoptions_active", None) or {})

    # Terminal adoption history (survivorship guard — no bias).
    terminal_pos: dict = {}
    for c in coords:
        for a in getattr(c, "_adoption_history", None) or []:
            st = str(getattr(a, "status", "unknown") or "unknown")
            terminal_pos[st] = terminal_pos.get(st, 0) + 1

    # Learning age from the oldest eligible record.
    learning_age_days: float | None = None
    if stamps:
        try:
            from datetime import datetime, timezone
            oldest = datetime.fromisoformat(stamps[0])
            if oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=timezone.utc)
            delta = datetime.now(timezone.utc) - oldest
            learning_age_days = round(delta.total_seconds() / 86400, 1)
        except Exception:
            pass

    return {
        "oldest_learning_record_utc": stamps[0] if stamps else None,
        "newest_learning_record_utc": stamps[-1] if stamps else None,
        "learning_age_days": learning_age_days,
        "decisions_eligible": total,
        "decisions_adapted": adapted,
        "decisions_dispatched": dispatched,
        "decisions_recommendation_only": recommendation_only,
        "outcomes_resolved": resolved,
        "outcomes_thermal_improved": improved,
        "active_position_adoptions": active_pos,
        "terminal_position_adoptions_by_status": dict(sorted(terminal_pos.items())),
        "store_retention_per_window": {
            "decisions": 5000,
            "outcomes": 5000,
            "transitions": 500,
            "overrides": 200,
            "snapshots": 2000,
            "note": "oldest records evicted when capacity is reached; aggregate "
                    "profiles and adoption history are retained separately",
        },
    }


def _confidence_buckets(coords) -> dict:
    out = {name: 0 for _lo, _hi, name in _CONFIDENCE_BUCKETS}
    sample = 0
    for coord in coords:
        for hist_attr in ("_adoption_history",):
            for a in getattr(coord, hist_attr, []) or []:
                cv = _num(getattr(a, "confidence", None))
                if cv is None:
                    continue
                sample += 1
                for lo, hi, name in _CONFIDENCE_BUCKETS:
                    if lo <= cv < hi:
                        out[name] += 1
                        break
    out["sample"] = sample
    out["sample_status"] = "available" if sample >= MIN_BUCKET_SAMPLE else "insufficient_sample"
    return out


def _survivorship(coords) -> dict:
    """Rejected / rolled-back / invalidated / expired adoptions are NOT dropped —
    survivorship-bias guard.  Aggregated across the given coordinator(s)."""
    terminal = {"rolled_back", "rejected", "invalidated", "expired", "reduced"}
    counts: dict = {}
    for coord in coords:
        for hist_attr in ("_adoption_history",):
            for a in getattr(coord, hist_attr, []) or []:
                st = getattr(a, "status", None)
                if st in terminal:
                    counts[st] = counts.get(st, 0) + 1
    return {"terminal_adoption_counts": dict(sorted(counts.items())),
            "note": "rejected/rolled_back/expired adoptions retained (no survivorship bias)"}


def _adoption_timeline(coords, pz) -> dict:
    """Timestamped history of position adoption lifecycle events.

    Reads the already-persisted _adoption_history
    from each coordinator (retained up to 200 entries / 365 days by
    _retain_terminal_history, written on every status change).  This is the only
    source that spans months: raw decision/outcome records rotate out after ~3-5
    days per window; adoption history remains for up to a year.

    The timeline answers over-time questions that raw records cannot:
      - When did SmartShading first commit to a learned adaptation?
      - Did confidence grow, hold, or oscillate?
      - Were there rollbacks, and how many outcomes preceded them?
      - Are manual override rejections decreasing (preference convergence)?
      - Has learning entered stage 2 (deeper adaptation)?

    Privacy: raw window_id / adoption_id / zone_id replaced with pseudonymous refs.
    Positions (adopted_delta_ha) are bucketed, not exact.  No entity ids, no raw
    positions from the configured target.
    """
    def _bucket_delta(d) -> str:
        if d is None:
            return "unknown"
        if d == 0:
            return "none"
        if d == -5:
            return "stage_1"
        if d <= -10:
            return "stage_2"
        return "other"

    entries: list = []
    for coord in coords:
        for hist_attr, atype in (
            ("_adoption_history", "position"),
        ):
            for a in getattr(coord, hist_attr, None) or []:
                wid = getattr(a, "window_id", None)
                aid = getattr(a, "adoption_id", None)
                mon = getattr(a, "monitoring", None)
                entries.append({
                    "adoption_ref": pz.ref(NS_ADOPTION, aid),
                    "window_ref": pz.ref(NS_WINDOW, wid),
                    "adoption_type": atype,
                    "intensity_level": getattr(a, "intensity_level", None),
                    "context_family": getattr(a, "context_family", None),
                    "status": str(getattr(a, "status", None) or "unknown"),
                    "stage": getattr(a, "stage", None),
                    "delta_bucket": _bucket_delta(getattr(a, "adopted_delta_ha", None)),
                    "confidence": (round(float(getattr(a, "confidence", 0) or 0), 3)),
                    "reliability": (round(float(getattr(a, "reliability", 0) or 0), 3)),
                    "suspended": bool(getattr(a, "suspended", False)),
                    "created_at": _iso_s(getattr(a, "created_at", None)),
                    "activated_at": _iso_s(getattr(a, "activated_at", None)),
                    "stage2_activated_at": _iso_s(getattr(a, "stage2_activated_at", None)),
                    "updated_at": _iso_s(getattr(a, "updated_at", None)),
                    "rollback_reason": getattr(a, "rollback_reason", None),
                    "monitoring_summary": {
                        "outcome_count": getattr(mon, "outcome_count", 0) if mon else 0,
                        "improved_count": getattr(mon, "improved_count", 0) if mon else 0,
                        "degraded_count": getattr(mon, "degraded_count", 0) if mon else 0,
                        "inconclusive_count": getattr(mon, "inconclusive_count", 0) if mon else 0,
                        "preference_rejection_count": (
                            getattr(mon, "preference_rejection_count", 0) if mon else 0),
                    } if mon is not None else None,
                })

    # Oldest-first so the timeline reads as evolution over time.
    entries.sort(key=lambda e: e.get("created_at") or "")
    return {
        "adoption_timeline_count": len(entries),
        "retention_note": "adoption records retained up to 365 days / 200 entries; "
                          "older terminal adoptions are pruned",
        "source": "persistent_adoption_history",
        "entries": entries,
    }


def _long_term_summary(coords) -> dict:
    """Aggregate daily decision-count buckets across all zone coordinators.

    Each coordinator accumulates per-day counters in _research_daily_buckets
    (keyed by ISO date string).  This function aggregates across zones to give
    a cross-zone view of how decision activity has evolved over months.
    """
    all_buckets: dict = {}
    zone_count = 0
    for coord in coords:
        raw = getattr(coord, "_research_daily_buckets", {}) or {}
        if raw:
            zone_count += 1
        for date_key, bucket in raw.items():
            if not isinstance(date_key, str) or not isinstance(bucket, dict):
                continue
            dest = all_buckets.setdefault(date_key, {})
            for k, v in bucket.items():
                dest[k] = dest.get(k, 0) + (v if isinstance(v, (int, float)) else 0)

    if not all_buckets:
        return {
            "available": False,
            "note": "no daily buckets yet; accumulates from the next decision cycle",
            "bucket_count": 0,
            "zone_count": zone_count,
            "buckets": [],
        }

    sorted_dates = sorted(all_buckets)
    buckets_out = [{"date": d, **all_buckets[d]} for d in sorted_dates]
    return {
        "available": True,
        "bucket_count": len(buckets_out),
        "zone_count": zone_count,
        "date_range": {"from": sorted_dates[0], "to": sorted_dates[-1]},
        "retention_note": "daily buckets retained up to 365 days / 365 entries per zone",
        "source": "research_daily_buckets",
        "buckets": buckets_out,
    }


def _per_window(records, pz) -> list:
    by_window: dict = {}
    for r in records:
        wref = r.get("window_ref")
        s = by_window.setdefault(wref, {"window_ref": wref, "decisions": 0, "adapted": 0,
                                        "attributable": 0})
        s["decisions"] += 1
        if r.get("is_adapted"):
            s["adapted"] += 1
        if r.get("attribution_status") == "attributable":
            s["attributable"] += 1
    out = sorted(by_window.values(), key=lambda x: x["window_ref"] or "")
    return out[:MAX_RESEARCH_WINDOW_SUMMARIES]


def _byte_cap(contract: dict, rec_trunc: dict, cap: int = MAX_RESEARCH_EXPORT_BYTES) -> dict:
    """Fit one research export into *cap* bytes, dropping the oldest records first.

    Same selection rule as before (oldest record first) but computed from
    per-record sizes instead of re-serialising after every removal; see
    :mod:`export_budget`.
    """
    recs = contract.get("research_records")
    slots = [Slot("research_records", recs, oldest_first=True)] if isinstance(recs, list) and recs else []
    report = trim_to_cap(contract, [slots], cap, reserve=meta_reserve(0))
    sections = report.groups[0].sections if report.applied else {"research_records": rec_trunc}
    final_bytes = report.final_bytes
    if report.applied:
        _refresh_research_after_trim(contract)
        final_bytes = json_size(contract)   # exact: after the refresh, before the truncation record
    contract["truncation"] = {"applied": report.applied, "original_bytes": report.original_bytes,
                              "final_bytes": final_bytes, "byte_cap": cap,
                              "sections": sections}
    return contract


def _bytes(obj) -> int:
    return json_size(obj)


def privacy_scan(export: dict) -> list:
    blob = json.dumps(export, default=str)
    found = [m for m in DEFAULT_FORBIDDEN_MARKERS if m in blob.lower()]
    if contains_forbidden_substring(export, DEFAULT_FORBIDDEN_MARKERS):
        found.append("nested_forbidden")
    return found
