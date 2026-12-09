"""SmartShading Diagnostics — Phase 9F13a.

Provides async_get_config_entry_diagnostics (HA standard hook) and the
pure-Python helper build_forecast_diagnostics that assembles the Forecast
Learning section of the diagnostics payload.

Design invariants
-----------------
  build_forecast_diagnostics NEVER raises.  Any failure produces a partial
  fallback dict so that the HA diagnostics download always succeeds.

  The output is privacy-first:
    - no raw ForecastSnapshot / RealitySnapshot / ForecastRecord data
    - no entity IDs
    - no individual snapshot IDs
    - no individual measurement timestamps
  Only aggregated trust metrics and counts are exposed.

  Trust computation is on-demand (called here, not cached or persisted).
  The ForecastTrustSummary is recomputed each time diagnostics are requested.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_ZONE

if TYPE_CHECKING:
    from .coordinator import SmartShadingRuntimeData

from .engines.forecast_trust_engine import (
    compute_forecast_trust,
    compute_forecast_trust_summary,
)
from .models.forecast_learning import (
    ForecastTrustInput,
    ForecastTrustSummary,
    ForecastVariable,
)
from .models.forecast_store import ForecastLearningStore

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Private serialization helpers (privacy-first — no raw record data)
# ---------------------------------------------------------------------------

def _serialize_bucket(br: Any) -> dict:
    return {
        "horizon_bucket":   br.horizon_bucket.value,
        "sample_count":     br.sample_count,
        "n_effective":      round(br.n_effective, 2),
        "distinct_days":    br.distinct_days,
        "trust_ready":      br.trust_ready,
        "mae":              round(br.mae, 4) if br.mae is not None else None,
        "mbe":              round(br.mbe, 4) if br.mbe is not None else None,
        "trust_score":      round(br.trust_score, 4) if br.trust_score is not None else None,
        "bias_direction":   br.bias_direction.value if br.bias_direction is not None else None,
        "outlier_count":    br.outlier_count,
        "data_error_count": br.data_error_count,
    }


def _serialize_variable_result(r: Any) -> dict:
    return {
        "variable":              r.variable.value,
        "aggregated_trust_score": r.aggregated_trust_score,
        "any_bucket_ready":      r.any_bucket_ready,
        "buckets":               [_serialize_bucket(br) for br in r.bucket_results],
    }


def _serialize_trust_summary(summary: ForecastTrustSummary) -> dict:
    return {
        "overall_trust_score": summary.overall_trust_score,
        "overall_quality":     summary.overall_quality,
        "variables_ready":     [v.value for v in summary.variables_ready],
        "results":             [_serialize_variable_result(r) for r in summary.results],
    }


# ---------------------------------------------------------------------------
# Trust computation (private — patchable in tests)
# ---------------------------------------------------------------------------

def _compute_trust_for_store(store: ForecastLearningStore) -> ForecastTrustSummary | None:
    """Compute ForecastTrustSummary from *store*.

    Returns None when the store has no ForecastRecords.
    May raise — the caller wraps this in a try/except.
    """
    records = list(store.forecast_records.values())
    if not records:
        return None
    now = datetime.now(timezone.utc)
    results = tuple(
        compute_forecast_trust(
            ForecastTrustInput(
                records=[r for r in records if r.variable is var],
                variable=var,
            ),
            computed_at_utc=now,
        )
        for var in ForecastVariable
    )
    return compute_forecast_trust_summary(results, computed_at_utc=now)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_FALLBACK: dict = {
    "active":                    False,
    "store_available":           False,
    "forecast_snapshots_count":  0,
    "reality_snapshots_count":   0,
    "forecast_records_count":    0,
    "unmatched_snapshots_count": 0,
    "trust_computed":            False,
    "trust_summary":             None,
    "save_failures":             0,
}


def build_forecast_diagnostics(runtime_data: Any) -> dict:
    """Assemble the Forecast Learning section of the SmartShading diagnostics.

    Parameters
    ----------
    runtime_data:
        Duck-typed ConfigEntry.runtime_data.  Expected attributes:
          .forecast_store    ForecastLearningStore | None
          .forecast_cancel   tuple[Callable, Callable] | None
          .forecast_adapter  ForecastPersistenceAdapter | None
        Missing attributes silently produce the safe fallback values.

    Returns
    -------
    dict
        Always a valid dict.  Never raises.  Keys:
          active                    bool
          store_available           bool
          forecast_snapshots_count  int
          reality_snapshots_count   int
          forecast_records_count    int
          unmatched_snapshots_count int
          trust_computed            bool
          trust_summary             dict | None
          save_failures             int  (F7-follow-up)
    """
    try:
        store   = getattr(runtime_data, "forecast_store",   None)
        cancel  = getattr(runtime_data, "forecast_cancel",  None)
        adapter = getattr(runtime_data, "forecast_adapter", None)

        active          = cancel is not None
        store_available = store is not None
        save_failures   = getattr(adapter, "save_failures", 0)

        if not store_available:
            return {**_FALLBACK, "active": active, "save_failures": save_failures}

        forecast_snapshots_count  = len(store.forecast_snapshots)
        reality_snapshots_count   = len(store.reality_snapshots)
        forecast_records_count    = len(store.forecast_records)
        unmatched_snapshots_count = len(store.get_unmatched_snapshots())

        trust_computed    = False
        trust_summary_out = None

        if forecast_records_count > 0:
            try:
                summary = _compute_trust_for_store(store)
                if summary is not None:
                    trust_summary_out = _serialize_trust_summary(summary)
                    trust_computed = True
            except Exception:
                _LOGGER.warning(
                    "SmartShading: Forecast Trust computation failed during diagnostics "
                    "— trust_summary omitted"
                )

        return {
            "active":                    active,
            "store_available":           store_available,
            "forecast_snapshots_count":  forecast_snapshots_count,
            "reality_snapshots_count":   reality_snapshots_count,
            "forecast_records_count":    forecast_records_count,
            "unmatched_snapshots_count": unmatched_snapshots_count,
            "trust_computed":            trust_computed,
            "trust_summary":             trust_summary_out,
            "save_failures":             save_failures,
        }

    except Exception:
        _LOGGER.warning(
            "SmartShading: build_forecast_diagnostics raised unexpectedly "
            "— returning fallback"
        )
        return dict(_FALLBACK)


# ---------------------------------------------------------------------------
# HA entry point
# ---------------------------------------------------------------------------

def _build_consolidated(runtime_data: Any, version: str = "unknown") -> dict:
    """P11 consolidated PUBLIC_SAFE diagnostics; never raises.

    ``version`` is the canonical integration version, resolved by the async
    caller in the executor (it reads manifest.json from disk)."""
    try:
        from .engines.diagnostics_builder import build_consolidated_diagnostics
        coordinator = getattr(runtime_data, "coordinator", None) or runtime_data
        if coordinator is None:
            return {"section_errors": {"no_coordinator": 1}}
        return build_consolidated_diagnostics(coordinator, integration_version=version)
    except Exception:
        _LOGGER.warning("SmartShading: consolidated diagnostics failed — partial")
        return {"section_errors": {"builder": 1}}


async def _drain(gen):
    """Run a cooperative export generator, giving control back to the event loop
    after every step (one zone, one stage).  Each step is a short synchronous
    slice, so Home Assistant stays responsive while the export is assembled.

    Nothing is spawned in the background, so an unload or reload that happens
    while the download is being built leaves no task behind.
    """
    try:
        while True:
            try:
                next(gen)
            except StopIteration as done:
                return done.value
            await asyncio.sleep(0)
    finally:
        gen.close()


def _active_zone_coordinators(hass: HomeAssistant) -> list:
    """Return the live coordinators of ALL active SmartShading zone entries.

    The Support/Research sections aggregate every zone (a real install has many
    zones/windows), never just the first.  Skips the legacy System entry and any
    zone entry without a live coordinator.
    """
    coords: list = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE) != ENTRY_TYPE_ZONE:
            continue
        coordinator = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
        if coordinator is not None:
            coords.append(coordinator)
    return coords


async def _build_support_and_research_sections(
    hass: HomeAssistant, selected_entry_id: str | None = None
) -> dict:
    """Aggregate the Support/Research Export payloads for the official HA
    diagnostics download — the only place they are exposed.  They used to be
    written to an unauthenticated public file by /config/www export buttons, later
    pointed at this download by buttons of the legacy System entry; both are gone.
    Reuses the existing, already privacy-safe builders
    (no entity IDs, no room/window names, no device IDs — see
    build_support_export_all_zones's and build_research_export_all_zones's own
    docstrings); this is additive aggregation for the standard HA diagnostics
    download, never a second export mechanism.

    Both payloads share one hard byte budget (see engines/embedded_exports.py):
    the fixed overviews are kept, the history lists are trimmed fairly across
    the zones with the newest records preferred.  The work is cooperative — it
    yields to the event loop between zones — so a large installation cannot
    block Home Assistant.

    integration_version() reads manifest.json from disk — run in the
    executor so this genuinely async HA hook never blocks the event loop
    on synchronous file I/O.

    ``selected_entry_id`` is the config entry whose diagnostics are downloaded; both
    exports then state ``selected_entry_ref`` / ``selected_zone_ref`` (pseudonymized,
    ``None`` for the System entry) so the selected zone is identifiable among all
    zones.  The exports still cover every zone.

    Never raises: any failure degrades to a section_error, exactly like
    every other section in this module.
    """
    try:
        from .const import integration_version
        from .engines.embedded_exports import fit_embedded_exports, support_history_factor
        from .engines.research_export_v3 import iter_research_export_all_zones
        from .engines.support_export import iter_support_export_all_zones

        now = datetime.now(timezone.utc)
        coordinators = _active_zone_coordinators(hass)
        version = await hass.async_add_executor_job(integration_version)
        support = await _drain(iter_support_export_all_zones(
            coordinators, now=now, integration_version=version, byte_cap=None,
            history_factor=support_history_factor(len(coordinators)),
            selected_entry_id=selected_entry_id,
        ))
        research = await _drain(iter_research_export_all_zones(
            coordinators, now=now, integration_version=version, byte_cap=None,
            selected_entry_id=selected_entry_id,
        ))
        await asyncio.sleep(0)
        support, research, _reports = fit_embedded_exports(support, research, now=now)
        return {"support_export": support, "research_export": research}
    except Exception:
        _LOGGER.warning(
            "SmartShading: support/research export diagnostics failed — partial"
        )
        return {"section_errors": {"support_research_export": 1}}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict:
    """Return SmartShading diagnostics for a config entry (HA standard hook).

    P11: consolidated PUBLIC_SAFE contract (system/learning/execution/storage/
    validation/health) plus the existing forecast section.  Read-only; counts and
    status only; no raw ids, no exact historical timestamps.

    Also includes the aggregated Support/Research Export sections (previously
    only reachable by pressing a button that wrote an unauthenticated file to
    /config/www — see _build_support_and_research_sections's own docstring),
    on every entry (system or zone) so the data is available regardless of
    which SmartShading entry's diagnostics a user downloads."""
    runtime_data = getattr(entry, "runtime_data", None)
    try:
        from .const import integration_version
        version = await hass.async_add_executor_job(integration_version)
    except Exception:
        version = "unknown"
    return {
        **_build_consolidated(runtime_data, version),
        "forecast_learning": build_forecast_diagnostics(runtime_data),
        **await _build_support_and_research_sections(
            hass, getattr(entry, "entry_id", None)
        ),
    }
