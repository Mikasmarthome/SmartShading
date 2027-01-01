"""SmartShading - local Home Assistant integration for intelligent,
state-based control of shading systems.

Entry type architecture (v1.0 System Entry Separation)
-------------------------------------------------------
SmartShading uses two distinct config entry types:

  ENTRY_TYPE_ZONE   — one entry per zone; owns the zone coordinator, all
                       window/zone sensor entities, and zone switches.
                       Platforms: sensor, binary_sensor, switch.

  ENTRY_TYPE_SYSTEM — LEGACY (being retired).  At most one entry that older
                       versions created automatically; it only carries the global
                       defaults the zones used to inherit.  It has no platform, no
                       entity, no device and no options menu any more.  Nothing
                       creates it, and it is removed automatically as soon as every
                       zone entry is verifiably independent of it
                       (system_retirement_lifecycle.py).  Until then it stays loadable
                       (empty), so a zone that still depends on it keeps working.

Backward compatibility: zone entries created before this change have no
CONF_ENTRY_TYPE in their data — they are treated as ENTRY_TYPE_ZONE entries.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigEntryState,
    OperationNotAllowed,
    UnknownEntry,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .config_entry_data import (
    from_storage_dict,
    resolve_zone_absence_delay_min,
    resolve_zone_override_policy,
)
from .const import (
    CONF_ENTRY_TYPE,
    DATA_GLOBAL_DISPATCH,
    DOMAIN,
    ENTRY_TYPE_SYSTEM,
    ENTRY_TYPE_ZONE,
    ZONE_PLATFORMS,
)
from .cover_control.global_dispatch_throttle import GlobalSerialDispatch
from .cover_ownership_runtime import (
    async_setup_cover_rename_listener,
    async_sync_cover_ownership,
    async_teardown_cover_rename_listener,
)
from .coordinator import SmartShadingCoordinator, SmartShadingRuntimeData
from .entities.base import async_remove_entities_of_removed_windows
from .engines.forecast_orchestrator import async_run_startup_matching
from .engines.forecast_persistence import (
    STORAGE_KEY as FORECAST_STORAGE_KEY,
    STORAGE_VERSION as FORECAST_STORAGE_VERSION,
    ForecastPersistenceAdapter,
)
from .engines.forecast_scheduler import async_setup_forecast_learning
from .engines.learning_persistence import (
    LEARNING_STORAGE_KEY,
    LEARNING_STORE_VERSION,
)
from .models.behavior_config import resolve_wind_threshold_ms
from .cover_ownership_runtime import async_remove_no_position_command_issue
from .wind_availability_runtime import async_remove_wind_availability_issue
from .models.forecast_store import ForecastLearningStore
from .services import (
    async_setup_services,
    async_unload_services_if_no_zone_entries_remain,
)
from .legacy_registry_cleanup import async_remove_legacy_system_registry_rows
from .system_retirement import RetirementAssessment, assess_system_retirement
from .system_retirement_lifecycle import (
    FAILURE_PERSISTENCE,
    FAILURE_UNVERIFIABLE,
    RetirementOps,
    async_retire_system_entry,
    migration_failures,
)
from .zone_settings_migration import (
    ZoneMigrationDeferred,
    ZoneMigrationError,
    ZoneMigrationPersistenceError,
    migrate_zone_entry,
)

_LOGGER = logging.getLogger(__name__)

type SmartShadingConfigEntry = ConfigEntry[SmartShadingRuntimeData]

# SmartShading is configured through config entries only (no YAML).
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


# ---------------------------------------------------------------------------
# Component setup (foundation for the later zone-only migration)
# ---------------------------------------------------------------------------


class SmartShadingPreparationError(Exception):
    """A zone entry could not be prepared at component setup.

    The only failure type the component-level preparation contains; any other
    exception is a genuine error and propagates.
    """


def _prepare_zone_entry(entry: ConfigEntry) -> None:
    """Read-only preparation hook for one zone entry (no migration yet).

    Runs for every zone entry, disabled ones included.  It must not write
    entry data, options or versions; later milestones extend it.  Raises
    SmartShadingPreparationError when the entry cannot be prepared.
    """
    if not isinstance(entry.data, Mapping):
        raise SmartShadingPreparationError(
            f"zone entry {entry.entry_id} has unreadable stored data"
        )


def _migrate_zone_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """PA-2b: materialize the System-derived settings of one zone (see zone_settings_migration).

    True if the entry was written.  A zone that cannot be judged yet (its System
    defaults do not exist) stays unmigrated without an error; a zone whose legacy
    values cannot be verified raises SmartShadingPreparationError and stays exactly
    as it was.  The System entry is only read, never touched.
    """
    failures = migration_failures(hass)
    try:
        written = migrate_zone_entry(hass, entry, _system_entry_data(hass))
    except ZoneMigrationDeferred as err:
        failures.pop(entry.entry_id, None)
        _LOGGER.info("SmartShading: zone entry %s stays unmigrated for now (%s)", entry.entry_id, err)
        return False
    except ZoneMigrationError as err:
        failures[entry.entry_id] = (
            FAILURE_PERSISTENCE if isinstance(err, ZoneMigrationPersistenceError)
            else FAILURE_UNVERIFIABLE)
        raise SmartShadingPreparationError(
            f"zone entry {entry.entry_id} stays unmigrated: {err}") from err
    failures.pop(entry.entry_id, None)
    return written


def _prepare_zone_entries(hass: HomeAssistant) -> list[str]:
    """Prepare and migrate all zone entries; return the ids that went through.

    A SmartShadingPreparationError is contained to the zone concerned (logged,
    the other zones are still prepared and loaded).  Nothing else is caught.
    """
    prepared: list[str] = []
    for zone in _zone_entries(hass):
        try:
            _prepare_zone_entry(zone)
            _migrate_zone_entry(hass, zone)
        except SmartShadingPreparationError as err:
            _LOGGER.warning(
                "SmartShading: zone entry %s was not prepared (%s); continuing",
                zone.entry_id,
                err,
            )
            continue
        prepared.append(zone.entry_id)
    return prepared


def _assess_system_retirement(hass: HomeAssistant) -> RetirementAssessment:
    """PA-2c.1: may the legacy System entry be retired?  Read-only; judges EVERY zone
    entry (disabled ones included) from its stored data, never from its version alone."""
    return assess_system_retirement(_zone_entries(hass), _system_entry_data(hass))


def _retirement_ops() -> RetirementOps:
    return RetirementOps(
        zone_entries=_zone_entries,
        system_entries=_system_entries,
        assess=_assess_system_retirement,
    )


async def _async_retire_system_entry(hass: HomeAssistant) -> str:
    """PA-2c.2: remove the legacy System entry once every zone is verified independent."""
    return await async_retire_system_entry(hass, _retirement_ops())


async def _async_retire_after_zone_setup(hass: HomeAssistant) -> None:
    """Background attempt after a zone was set up (e.g. a blocker was fixed without a restart)."""
    await _async_retire_system_entry(hass)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Component setup: runs once, before any SmartShading entry is set up.

    Prepares every zone entry (also disabled ones, which entry setup never
    reaches) and then retires the legacy System entry when every zone is verified
    independent of it.  Idempotent, so repeated setups cannot duplicate anything,
    and shared runtime state (dispatch, ownership, services) is still created by
    the zone entry setup exactly as before.
    """
    _prepare_zone_entries(hass)
    await _async_cleanup_legacy_exports(hass)
    _cleanup_legacy_system_registry_rows(hass)
    # No entry is set up yet, so the System entry is still unloaded and nothing can run
    # against it while it is judged and (if every zone is independent) removed.
    await _async_retire_system_entry(hass)
    return True


def _cleanup_legacy_system_registry_rows(hass: HomeAssistant) -> None:
    """PA-4: drop the entity/device rows of the retired System platforms (see the module).

    Runs once per start, before the System entry is judged, so rows of a System entry that
    has to stay (and rows left by an interrupted removal) do not linger.  A failure is only
    logged: housekeeping must never break the component setup.
    """
    try:
        async_remove_legacy_system_registry_rows(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("SmartShading: legacy System registry clean-up failed", exc_info=True)


async def _async_cleanup_legacy_exports(hass: HomeAssistant) -> None:
    """Delete expired SmartShading export files that older versions left in /config/www.

    Those files were publicly readable, so retention still matters on installations
    upgraded from such a version.  It used to run from the System entry's setup; it now
    runs once per Home Assistant start from the component setup, whether or not that
    entry still exists.  Failures are logged and never propagate.
    """
    import pathlib

    from .engines.export_retention import cleanup_old_exports

    www_dir = pathlib.Path(hass.config.config_dir) / "www"
    try:
        await hass.async_add_executor_job(cleanup_old_exports, www_dir)
    except Exception:  # noqa: BLE001 - housekeeping must never break the setup
        _LOGGER.warning("SmartShading: startup export retention cleanup failed")


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Safety net for a zone the component-level pass could not migrate.

    Home Assistant calls this only for entries that are being set up and only while
    their minor version is behind; it never advances the version by itself.  A zone
    that still cannot be migrated returns True anyway and loads with its legacy
    settings (its Tier-1 handling must not depend on the migration).  The System
    entry has nothing to migrate and is left untouched.
    """
    if entry.version > 1:
        return False
    if entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE) == ENTRY_TYPE_SYSTEM:
        return True
    try:
        _migrate_zone_entry(hass, entry)
    except SmartShadingPreparationError as err:
        _LOGGER.warning("SmartShading: %s; loading it with its legacy settings", err)
    return True


# ---------------------------------------------------------------------------
# Entry dispatch
# ---------------------------------------------------------------------------


async def async_setup_entry(hass: HomeAssistant, entry: SmartShadingConfigEntry) -> bool:
    """Dispatch to the correct setup path based on entry type."""
    entry_type = entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE)
    if entry_type == ENTRY_TYPE_SYSTEM:
        return await _async_setup_system_entry(hass, entry)
    return await _async_setup_zone_entry(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: SmartShadingConfigEntry) -> bool:
    """Unload a SmartShading config entry."""
    entry_type = entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE)
    if entry_type == ENTRY_TYPE_SYSTEM:
        return True  # the legacy System entry forwards no platform: nothing to unload

    # Zone entry: cancel forecast timers and flush pending learning data.
    if cancel := getattr(entry.runtime_data, "forecast_cancel", None):
        cancel[0]()
        cancel[1]()
    coordinator = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
    if coordinator is not None:
        # T16: shut the coordinator down FIRST, before our own teardown/flush
        # below. DataUpdateCoordinator.async_shutdown() is otherwise only
        # invoked by HA's own entry.async_on_unload machinery AFTER this
        # whole function returns — meaning the coordinator's periodic
        # refresh could still be scheduled (or, if already running, still
        # executing) while we tear down listeners and flush learning data.
        # Calling it explicitly here stops any NEW refresh from being
        # scheduled and unsubscribes the refresh timer immediately.
        # Idempotent (HA calls it again later via the same mechanism; a
        # second call is a no-op). Does not cancel a refresh that is already
        # mid-execution at the exact moment unload starts — that narrower
        # race is a known, documented residual risk (T15/T16 audits).
        await coordinator.async_shutdown()
        # Explicit teardown as a safety net; also called via entry.async_on_unload
        # registered in async_setup_presence_listeners / async_setup_contact_listeners.
        # Idempotent.
        coordinator.async_teardown_presence_listeners()
        coordinator.async_teardown_contact_listeners()
        coordinator.async_teardown_rain_listener()
        coordinator.async_teardown_ownership_listener()
        coordinator.async_teardown_wind_listener()
        coordinator.async_teardown_sun_listener()
        coordinator.async_teardown_solar_sensor_wait()
        coordinator.async_teardown_lifecycle_boundary_timer()
        await coordinator.async_flush_learning()
        await coordinator.async_flush_safety_holds()
    unloaded = await hass.config_entries.async_unload_platforms(entry, ZONE_PLATFORMS)
    if unloaded:
        # A reload keeps an open wind repair (the new coordinator closes or
        # confirms it); a disabled zone no longer protects anything.
        if entry.disabled_by is not None:
            async_remove_wind_availability_issue(hass, entry.entry_id)
            async_remove_no_position_command_issue(hass, entry.entry_id)
        async_unload_services_if_no_zone_entries_remain(hass, entry.entry_id)
        async_teardown_cover_rename_listener(hass, entry.entry_id)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: SmartShadingConfigEntry) -> None:
    """Clean up SmartShading-owned persistent storage on entry removal.

    System entry: no scoped storage — returns immediately.  It never touches
    the other entries, so removing the System entry cannot recurse.
    Zone entry: removes scoped learning and forecast storage files, then — if it
    was the last zone — the System entry, which has no Remove button of its own
    (its source is "system") and would otherwise stay behind for good.
    """
    entry_type = entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE)
    if entry_type == ENTRY_TYPE_SYSTEM:
        return

    # A4: recompute cover ownership without the entry being removed so the
    # remaining owner becomes unique and its repair issue closes.
    async_sync_cover_ownership(hass, exclude_entry_id=entry.entry_id)
    async_remove_wind_availability_issue(hass, entry.entry_id)
    async_remove_no_position_command_issue(hass, entry.entry_id)

    try:
        from homeassistant.helpers.storage import Store  # lazy HA import
        from .engines.safety_hold_persistence import SafetyHoldStore

        await SafetyHoldStore(hass, entry.entry_id).async_remove()
        for version, base_key in (
            (LEARNING_STORE_VERSION, LEARNING_STORAGE_KEY),
            (FORECAST_STORAGE_VERSION, FORECAST_STORAGE_KEY),
        ):
            key = f"{base_key}_{entry.entry_id}"
            try:
                await Store(hass, version, key).async_remove()
            except Exception:
                _LOGGER.warning(
                    "SmartShading: failed to remove storage %s during entry removal", key
                )
    finally:
        # Even if the storage cleanup failed, the last zone must not leave the
        # System entry orphaned.
        await _async_remove_orphaned_system_entry(hass, removed_entry_id=entry.entry_id)
        # Removing the one zone that still depended on the System entry may be what
        # makes the System entry retirable (and clears that zone's Repairs issue).
        try:
            await _async_retire_system_entry(hass)
        except Exception:  # noqa: BLE001 - never break the removal of the zone
            _LOGGER.warning("SmartShading: retiring the System entry failed", exc_info=True)


# ---------------------------------------------------------------------------
# System entry setup
# ---------------------------------------------------------------------------


async def _async_setup_system_entry(
    hass: HomeAssistant, entry: SmartShadingConfigEntry
) -> bool:
    """Set up the legacy SmartShading System entry.

    The entry owns no entity, no device and no platform and has no coordinator; it
    only keeps the stored global defaults that a zone which has not been migrated yet
    still depends on.  Setting it up merely lets Home Assistant treat it as loaded.
    """
    # A System entry with no zone behind it (its last zone was removed by an
    # older version, or the removal was interrupted) cannot be removed by the
    # user.  By the time any entry is set up Home Assistant has loaded every
    # stored entry, so "no zone entry" is genuine here.  The removal waits for
    # this setup to finish (it takes the entry's setup lock), unloads the entry and
    # counts the zones again before it removes it.
    if not _zone_entries(hass):
        hass.async_create_task(_async_remove_orphaned_system_entry(hass))

    return True


# ---------------------------------------------------------------------------
# Zone entry setup
# ---------------------------------------------------------------------------


def _zone_entries(hass: HomeAssistant, exclude_entry_id: str | None = None) -> list[ConfigEntry]:
    """The zone entries that exist, whatever their state (disabled ones count).

    Ignored discovery entries carry no data and are not zones.  Entries created
    before the System-entry separation have no CONF_ENTRY_TYPE: zones.
    """
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != exclude_entry_id
        and e.source != SOURCE_IGNORE
        and e.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ZONE) == ENTRY_TYPE_ZONE
    ]


async def _async_remove_orphaned_system_entry(
    hass: HomeAssistant, removed_entry_id: str | None = None
) -> None:
    """Remove the System entry when no zone entry exists any more.

    The System entry's source is "system", for which Home Assistant offers no
    Remove button, so SmartShading removes it itself once its last zone is gone
    - and when it finds one that was orphaned earlier.  Only the supported
    ConfigEntries API is used; the entry's own removal hook does nothing, so this
    cannot recurse, and nothing here creates an entry.

    Zones are counted at the moment of the decision (the entry being removed is
    no longer listed while Home Assistant calls async_remove_entry; it is
    excluded explicitly anyway).

    Home Assistant's own removal waits for the entry's setup lock, unloads it
    (which suspends) and only then deletes it, so a zone can appear between a
    decision taken beforehand and the deletion.  The System entry is therefore
    unloaded first (after any setup in flight has finished) and the zones are counted
    again without an await before the removal: an entry that is already unloaded
    is deleted without suspending, so nothing can be added between that count and
    the deletion unless another task is queued on the entry's setup lock.  If a
    zone is there after all, the very same entry (id, data, options) is set up
    again and nothing is removed.  Nothing creates a System entry any more, so a
    zone that appeared in that narrow window simply keeps working without one.
    Failures are logged and never propagate: they must not disturb the removal of
    the zone that triggered this.
    """
    try:
        if _zone_entries(hass, removed_entry_id):
            return
        for system in [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SYSTEM
        ]:
            try:
                # async_unload refuses an entry whose setup is still running (it checks
                # the state before it waits for the lock), so wait for that first.
                async with system.setup_lock:
                    pass
                try:
                    await hass.config_entries.async_unload(system.entry_id)
                except OperationNotAllowed:
                    pass                       # not unloadable: removal handles that state
                if _zone_entries(hass) and system.state is ConfigEntryState.NOT_LOADED:
                    # A zone appeared while the System entry was unloading: keep it.
                    await hass.config_entries.async_setup(system.entry_id)
                    continue
                await hass.config_entries.async_remove(system.entry_id)
            except UnknownEntry:
                continue                       # already gone (concurrent removal)
    except Exception:  # noqa: BLE001 - never break the zone removal
        _LOGGER.warning("SmartShading: removing the orphaned System entry failed", exc_info=True)


def _system_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Every legacy System entry that exists (normally one, usually none)."""
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SYSTEM
    ]


def _system_entry_data(hass: HomeAssistant) -> dict[str, Any] | None:
    """Return the SmartShading System entry's ConfigEntry.data, or None if
    it doesn't exist yet (T21 Phase C2 — global defaults source)."""
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SYSTEM:
            return e.data
    return None


async def _async_setup_zone_entry(
    hass: HomeAssistant, entry: SmartShadingConfigEntry
) -> bool:
    """Set up a SmartShading zone entry.

    Parses zone/window/cover-group config, starts the coordinator, sets up
    forecast learning, and registers zone/window entities.  Nothing here creates a
    System entry any more; after setup the legacy one is retired if it can be.
    """
    entry_data = from_storage_dict(entry.data)
    _system_raw = _system_entry_data(hass)
    _effective_override_policy = resolve_zone_override_policy(entry.data, _system_raw)
    zones = {zone.id: zone for zone in entry_data.zones}
    windows = {window.id: window for window in entry_data.windows}
    cover_groups = {cover_group.id: cover_group for cover_group in entry_data.cover_groups}

    # ------------------------------------------------------------------
    # Forecast Learning setup — must not abort async_setup_entry.
    # ------------------------------------------------------------------
    try:
        from .engines.forecast_persistence import compute_provider_fingerprint
        _fl_fp = compute_provider_fingerprint(
            forecast_entity=entry_data.weather_entity_id,
            solar_entity=entry_data.solar_radiation_sensor_id,
            owner=entry.entry_id)
        _fl_zone = entry_data.zones[0].id if getattr(entry_data, "zones", None) else None
        _fl_adapter = ForecastPersistenceAdapter.create(
            hass, entry.entry_id, owner_zone_id=_fl_zone, provider_fingerprint=_fl_fp)
        _fl_store   = await _fl_adapter.async_restore()
        # Write an initial schema-valid storage file on first setup so that
        # smartshading_forecast_learning_<id> appears in /config/.storage/
        # immediately rather than waiting for the first collection cycle.
        if _fl_adapter.fresh_start:
            await _fl_adapter.async_save(_fl_store)
        await async_run_startup_matching(_fl_store, _fl_adapter)
        _fl_cancel  = await async_setup_forecast_learning(
            hass,
            entry,
            _fl_store,
            _fl_adapter,
            forecast_entity_id=entry_data.weather_entity_id,
            temp_entity_id=entry_data.outdoor_temperature_sensor_id,
            cloud_entity_id=entry_data.cloud_cover_sensor_id,
            solar_entity_id=entry_data.solar_radiation_sensor_id,
        )
        # Home Assistant does not unload an entry whose setup fails further down, it
        # only runs these callbacks.  Cancelling twice (see async_unload_entry) is harmless.
        for _fl_cancel_one in _fl_cancel or ():
            entry.async_on_unload(_fl_cancel_one)
    except Exception:
        _LOGGER.error(
            "SmartShading: Forecast Learning setup failed — continuing without it"
        )
        _fl_store   = ForecastLearningStore.empty()
        _fl_adapter = None
        _fl_cancel  = None

    # ------------------------------------------------------------------
    # Integration-wide shared state in hass.data[DOMAIN]
    # ------------------------------------------------------------------
    # GlobalSerialDispatch: shared across all zone coordinators so cover
    # service calls from different zones are serialised globally.  Created on
    # the first zone entry setup; subsequent zone entries reuse the same instance.
    hass.data.setdefault(DOMAIN, {})
    if DATA_GLOBAL_DISPATCH not in hass.data[DOMAIN]:
        hass.data[DOMAIN][DATA_GLOBAL_DISPATCH] = GlobalSerialDispatch()
    serial_dispatch: GlobalSerialDispatch = hass.data[DOMAIN][DATA_GLOBAL_DISPATCH]

    # A4: which window may command which cover.  Computed from the stored
    # config of ALL zone entries (never from setup order) before this entry's
    # coordinator exists, so it starts with the correct roles.
    _cover_ownership = async_sync_cover_ownership(hass)
    # A6: follow a cover that is renamed in the entity registry.
    async_setup_cover_rename_listener(hass)

    # Services (v1.2.0-beta.1, T10.1): registered once regardless of how many
    # zone entries exist — async_setup_services() itself is guarded by
    # hass.services.has_service().
    async_setup_services(hass)

    # ------------------------------------------------------------------
    # Coordinator setup
    # ------------------------------------------------------------------
    # T21 Phase C3: absence_delay_min may defer to the System entry's global
    # default — same resolve_zone_*(zone_raw, system_raw) pattern as
    # resolve_zone_override_policy() above.
    _effective_absence_delay_min = resolve_zone_absence_delay_min(entry.data, _system_raw)
    coordinator = SmartShadingCoordinator(
        hass,
        entry,
        windows=windows,
        zones=zones,
        cover_groups=cover_groups,
        shade_position_defaults=entry_data.shade_position_defaults,
        weather_entity_id=entry_data.weather_entity_id,
        solar_radiation_sensor_id=entry_data.solar_radiation_sensor_id,
        outdoor_temperature_sensor_id=entry_data.outdoor_temperature_sensor_id,
        cloud_cover_sensor_id=entry_data.cloud_cover_sensor_id,
        wind_speed_sensor_id=entry_data.wind_speed_sensor_id,
        rain_sensor_id=entry_data.rain_sensor_id,
        wind_threshold_ms=resolve_wind_threshold_ms(entry_data.wind_threshold_ms),
        lifecycle_config=entry_data.lifecycle_config,
        presence_entity_ids=entry_data.presence_entity_ids,
        absence_delay_min=_effective_absence_delay_min,
        presence_policy=entry_data.presence_policy,
        indoor_temperature_sensor_ids=entry_data.indoor_temperature_sensor_ids,
        comfort_config=entry_data.comfort_config,
        global_serial_dispatch=serial_dispatch,
        cover_ownership=_cover_ownership,
        # Resolved through resolve_zone_override_policy() above, not
        # entry_data.override_policy directly — a zone may defer to the System
        # entry's global default (see config_entry_data.py's resolver
        # docstring for the exact precedence rules).
        override_duration_min=_effective_override_policy.duration_min,
        override_night_duration_min=_effective_override_policy.night_duration_min,
        override_detection_tolerance=_effective_override_policy.detection_tolerance,
        override_release_strategy=_effective_override_policy.release_strategy,
        override_safety_timeout_enabled=_effective_override_policy.safety_timeout_enabled,
        override_fixed_until=_effective_override_policy.fixed_until,
        override_allow_comfort_actions=_effective_override_policy.allow_comfort_actions,
        override_allow_protection_actions=_effective_override_policy.allow_protection_actions,
    )
    # Inject the ForecastLearningStore so the ForecastStrategyModifier can access
    # trust data and current forecast snapshots starting from the first cycle.
    coordinator.set_forecast_store(_fl_store)

    await coordinator.async_config_entry_first_refresh()

    # Register immediate state-change listeners for presence entities so that
    # an away→home transition triggers all affected zones at once rather than
    # waiting up to 5 minutes for the next polling cycle.
    coordinator.async_setup_presence_listeners(entry)

    # Likewise for window contacts: opening/closing a window at night must drive
    # Option A (block/catch-up) and Option B (ventilation/return) promptly rather
    # than waiting for the next periodic cycle.
    coordinator.async_setup_contact_listeners(entry)

    # Rain start/stop must be evaluated promptly (and an old, not yet sent normal
    # plan of this zone invalidated) instead of waiting for the next periodic cycle.
    coordinator.async_setup_rain_listener(entry)

    # A cover ownership change (another entry gained/lost a claim) invalidates
    # this zone's plans for the affected covers and triggers a fresh evaluation.
    coordinator.async_setup_ownership_listener(entry)

    # Wind / storm band changes must be evaluated promptly (and an old normal
    # plan of this zone invalidated) instead of waiting for the next periodic cycle.
    coordinator.async_setup_wind_listener(entry)

    # sun.sun becoming usable/unusable must re-evaluate at once: Tier-1 Safety
    # keeps acting without sun data, and the return of valid sun data starts a
    # fresh evaluation instead of waiting for the next periodic cycle.
    coordinator.async_setup_sun_listener(entry)

    # The first solar sensor value after a start (or the end of the wait for it)
    # is evaluated at once instead of on the next periodic cycle.
    coordinator.async_setup_solar_sensor_wait(entry)

    # Time-based lifecycle boundaries (night start / morning release) must fire at
    # the configured minute, not up to a full periodic cycle later: schedule a
    # point-in-time timer at the next boundary.
    coordinator.async_setup_lifecycle_boundary_timer(entry)

    entry.runtime_data = SmartShadingRuntimeData(
        coordinator=coordinator,
        windows=coordinator.windows,
        zones=coordinator.zones,
        cover_groups=coordinator.cover_groups,
        covers={},
        global_defaults=coordinator.global_defaults,
        shade_position_defaults=coordinator.shade_position_defaults,
        assumed_state_manager=coordinator.assumed_state_manager,
        learning_store=coordinator.learning_store,
        forecast_store=_fl_store,
        forecast_adapter=_fl_adapter,
        forecast_cancel=_fl_cancel,
        target_position_adapter=coordinator.target_position_adapter,
    )

    async_remove_entities_of_removed_windows(
        hass, entry.entry_id, set(windows), set(zones))
    await hass.config_entries.async_forward_entry_setups(entry, ZONE_PLATFORMS)
    # A zone that just became independent (a blocker fixed without a restart) may make
    # the legacy System entry retirable; a no-op when it is gone or still needed.
    # A plain task, not an entry-bound background task: an entry unload must never cancel
    # a retirement half way through its removal.
    hass.async_create_task(
        _async_retire_after_zone_setup(hass), "smartshading_retire_system_entry")
    return True
