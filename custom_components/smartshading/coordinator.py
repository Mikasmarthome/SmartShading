"""DataUpdateCoordinator for SmartShading.

Drives the Tier 1-5 evaluation pipeline per window and per cycle:
  Tier 1 — Safety Guards           (StormEvaluator, WindEvaluator, RainEvaluator)
  Tier 2 — Manual Override         (ManualOverrideEvaluator + OverrideDetector)
  Tier 3 — Lifecycle Phase Gate    (NightEvaluator)
  Tier 4 — Protection Floors       (AbsenceEvaluator, HeatEvaluator, GlareEvaluator)
  Tier 5 — Comfort Pipeline        (SolarEvaluator)
  StateGuard — hysteresis          (bypasses_guard + StateGuard.is_locked)

build_window_decision_input() is the single config resolution boundary
(INV-18). No cover commands are sent in this phase; read-only output via
entities/sensor.py and entities/binary_sensor.py.
"""
from __future__ import annotations

import asyncio
import logging
import time
# `from datetime import ..., time, ...` below shadows the `time` MODULE
# (imported above) with `datetime.time` at module scope: a bare
# `time.monotonic()` raises AttributeError in this file.  Use `_monotonic()`.
_monotonic = time.monotonic
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .engines.forecast_persistence import ForecastPersistenceAdapter
    from .models.forecast_store import ForecastLearningStore

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .capability_detector import CapabilityDetector
from .const import DEFAULT_UPDATE_INTERVAL, DOMAIN
from .cover_control.assumed_state_manager import (
    AssumedPositionState,
    AssumedStateManager,
    confidence_level,
)
from .cover_control.cover_capabilities import (
    CoverCapability,
    accepts_tilt_command,
    lacks_position_command,
)
from .engines.comfort_engine import ComfortEngine
from .engines.exposure_engine import ExposureEngine
from .engines.solar_source import (
    SOURCE_MEASURED,
    classify_solar_source,
)
from .engines.learning_persistence import (
    LearningPersistenceAdapter,
    LearningPersistenceConfig,
    PAYLOAD_SCHEMA_V2,
    PERSISTENCE_INTERVAL_MINUTES,
)
from .engines.learning_store import LearningStore, SNAPSHOT_CYCLE_INTERVAL
from .models.multi_objective_outcome import (
    MOVE_CAUSE_ABSENCE,
    MOVE_CAUSE_COMFORT,
    MOVE_CAUSE_LIFECYCLE,
    MOVE_CAUSE_MANUAL,
    MOVE_CAUSE_NONE,
    MOVE_CAUSE_SAFETY,
)
from .engines.outcome_resolution import (
    MovementObservation,
    OutcomeResolutionInput,
    OutcomeResolutionTrigger,
    resolve_outcome,
)
from .engines.contact_engine import (
    ContactStatus as _ContactStatus,
    aggregate_contact_readings as _aggregate_contact_readings,
    build_contact_reading as _build_contact_reading,
    normalize_contact_state as _normalize_contact_state,
)
from .engines.night_contact_hold import (
    NightContactAction as _NightContactAction,
    NightContactHold as _NightContactHold,
)
from .engines.comfort_movement_hold import (
    COMFORT_MOVEMENT_MIN_HOLD_MINUTES,
    ComfortMovementHold as _ComfortMovementHold,
)
from .engines.pending_outcome_queue import PendingOutcomeQueue
from .models.pending_outcome import PendingOutcome
from .engines import morning_reconciliation as _morning_reconciliation_module
from .engines.morning_reconciliation import MorningOccurrence
from .engines.lifecycle_engine import (
    LifecycleEngine,
    PresenceDebouncer,
    SunEventTimes,
    check_night_interval_active,
)
from .engines.lifecycle_guard import lifecycle_should_break_override, should_allow_lifecycle_release
from .engines.heat_hysteresis import resolve_heat_needed
from .engines.presence_engine import classify_presence_state, evaluate_presence_policy
from .models.presence import PresencePolicy, PresenceReading
from .models.learning import OverrideRecord, StateTransitionRecord, WindowCycleSnapshot
from .engines.override_detector import OverrideDetector
from .engines.override_release import compute_expiry, resolve_candidate_release
from .engines.observability_evaluator import (
    HYSTERESIS_THRESHOLDS,
    CoverPositionObservation,
    WindowObservation,
    build_next_action,
    build_reason,
    compute_learning_diagnostics,
)
from .engines.sun_engine import SunEngine, SunPosition
from .engines.weather_engine import (
    DEFAULT_STORM_WIND_THRESHOLD_MS,
    WIND_INVALID_VALUE,
    WIND_MEASURED,
    WIND_MISSING,
    WIND_NOT_CONFIGURED,
    WeatherCondition,
    WeatherEngine,
    WindBand,
    classify_wind_band,
    effective_wind_ms,
)
from .models.behavior_config import DEFAULT_WIND_THRESHOLD_MS
from .cover_ownership_runtime import NoPositionCommandIssue
from .wind_availability_runtime import (
    async_sync_wind_availability_issue,
    async_sync_wind_degraded_issue,
    async_sync_wind_source_missing_issue,
)
from .models.comfort import ComfortConfig
from .models.config import ConfigResolver, GlobalDefaults, ShadePositionDefaults
from .models.cover_group import CoverGroup, CoverHardwareType, default_hardware_settings
from .models.lifecycle import (
    LifecycleState,
    MorningTrigger,
    NightDayLifecycleConfig,
    NightTrigger,
)
from .models.window import WindowBehaviorMode, WindowConfig
from .models.zone import ZoneConfig
from .models.zone_execution_config import ZoneExecutionConfig
from .evaluators.tier_orchestrator import TierOrchestrator
from .models.manual_override import OverrideReleaseStrategy
from .models.window_decision import WindowDecision
from .models.window_decision_input import build_window_decision_input
from .state_machine.guards import StateGuard, StateGuardConfig
from .state_machine.states import DecisionCategory, SAFETY_SHADING_STATES, ShadingState
from .state_machine.transitions import bypasses_guard
import uuid

from .engines.adaptation_application import AdaptationTrace, apply_adaptive_profile
from .engines.config_fingerprint import ConfigGenerationTracker, compute_config_fingerprint
from .engines.decision_materiality import is_material_learning_decision
from .engines.zone_temperature import aggregate_zone_temperature, source_reliability_factor
from .engines.thermal_response_engine import (
    context_key as thermal_context_key,
    recompute_model,
    select_observation_window,
)
from .models.thermal_response import ThermalResponseModel, ThermalResponseObservation
from .engines.thermal_attribution import resolve_thermal_attribution_source
from .engines.window_attribution import WindowEventFacts, classify_window_attribution
from .engines.window_contribution_engine import (
    WindowPriorFacts,
    compute_geometric_solar_prior,
    derive_eligibility,
    recompute_contribution_models,
)
from .models.window_contribution import (
    ATTR_WINDOW_ISOLATED,
    WindowContributionEvidence,
    WindowContributionModel,
    event_weight_for,
)
from .engines.shadow_eligibility import ShadowEligibilityInput, evaluate_shadow_eligibility
from .engines.shadow_engine import (
    CandidateReasonInput,
    compute_candidate_reason,
    compute_shadow_candidate,
    evaluate_supported_status,
)
from .models.shadow_proposal import ShadowEvaluation, ShadowProposal, STATUS_SUPPORTED
from .engines.experiment_eligibility import (
    ExperimentEligibilityInput,
    evaluate_experiment_eligibility,
)
from .engines.experiment_engine import (
    CausalSameCycleInput,
    P8AdoptionInput,
    derive_p8_adoption_eligible,
    evaluate_experiment_causal,
    is_cooldown_active,
    reconcile_restored_experiments,
    revalidate_experiment_candidate,
)
from .engines.staged_experiment import (
    enforce_monotonic_spacing,
    evaluate_stage_escalation,
)
from .models.bounded_experiment import (
    EVAL_DEGRADED,
    EVAL_IMPROVED,
    EVAL_NO_DEGRADATION,
    EVAL_PREFERENCE_REJECTED,
    EXPERIMENT_HISTORY_PER_WINDOW,
    EXPERIMENT_MATERIALITY_HA,
    STATUS_ABORTED,
    STATUS_ACCEPTED_FOR_P8,
    STATUS_ACTIVATED,
    STATUS_ARMED,
    STATUS_COMPLETED,
    STATUS_INTERRUPTED_PARTIAL,
    STATUS_OBSERVING,
    STATUS_REJECTED,
    BoundedExperiment,
)
from .engines.adoption_eligibility import (
    AdoptionEligibilityInput,
    evaluate_adoption_eligibility,
)
from .engines.adoption_engine import (
    ExperimentEvidence,
    ExperimentNeedInput,
    MonitoringActionInput,
    classify_monitoring_outcome,
    evaluate_adoption_evidence,
    evaluate_confirmation,
    evaluate_experiment_need,
    evaluate_monitoring_action,
    is_cooldown_active as _adoption_cooldown_active,
    reconcile_restored_adoptions,
    rollback_cooldown_until,
    update_monitoring,
)
from .models.persistent_adoption import (
    ACTION_FULL_ROLLBACK,
    ACTION_INVALIDATE,
    ACTION_REDUCE_ONE_STEP,
    ACTION_TEMPORARY_SUSPEND,
    ADOPTION_HISTORY_PER_WINDOW,
    ADOPTION_MATERIALITY_HA,
    ADOPTION_STEP_HA,
    S2_STABILITY_DAYS,
    STATUS_ADOPTED as ADOPT_STATUS_ADOPTED,
    STATUS_CONFIRMED as ADOPT_STATUS_CONFIRMED,
    STATUS_INVALIDATED as ADOPT_STATUS_INVALIDATED,
    STATUS_MONITORING as ADOPT_STATUS_MONITORING,
    STATUS_REDUCED as ADOPT_STATUS_REDUCED,
    STATUS_ROLLED_BACK as ADOPT_STATUS_ROLLED_BACK,
    AdoptionMonitoringState,
    PersistentTargetAdoption,
)
from .models.decision_provenance import (
    AdaptationDecision,
    AdaptationStep,
    BaselineDecision,
    DecisionCandidate,
    DecisionContext,
    DecisionProvenance,
    DispatchProvenance,
    LearningDecisionRecord,
    ModelEligibility,
    ResolvedDecision,
    SOURCE_ADAPTIVE_HEAT,
    SOURCE_ADAPTIVE_SOLAR,
    SOURCE_FORECAST_MODIFIER,
    SOURCE_MANUAL_PREFERENCE,
)
from .engines.forecast_strategy_modifier import (
    ForecastStrategyModifier,
    compute_forecast_strategy_modifier,
)
from .engines.solar_threshold_resolver import resolve_solar_thresholds
from .engines.tier_order_resolver import project_tier_order
from .engines.strategy_resolver import StrategyResolverInput, resolve_strategy
from .engines.thermal_insufficiency import (
    InsufficiencyInput,
    classify_thermal_insufficiency,
)
from .models.shading_strategy import ForecastLoadFeatures
from .models.consumed_ledger import (
    TYPE_POSITION as _LEDGER_POSITION,
    TYPE_STRATEGY as _LEDGER_STRATEGY,
    ConsumedExperimentLedger,
    LedgerIntegrity,
)
from .engines.reference_validator import validate_adoptions as _validate_adoptions
from .models.shadow_tombstone import (
    KIND_POSITION as _TOMB_POSITION,
    KIND_STRATEGY as _TOMB_STRATEGY,
    TOMBSTONE_AGE_CAP_DAYS as _TOMB_AGE_DAYS,
    ShadowTombstone,
)
from .engines.config_invalidation import (
    classify_config_change as _classify_config_change,
    CHANGE_BEHAVIOR_MODE_AWAY as _CI_CHANGE_MODE_AWAY,
    CHANGE_COVER_REPLACEMENT as _CI_CHANGE_COVER,
    CHANGE_ORIENTATION as _CI_CHANGE_ORIENTATION,
    CHANGE_FEEDBACK_CAPABILITY_LOSS as _CI_CHANGE_FEEDBACK_LOSS,
    ACTION_SUSPEND as _CI_SUSPEND,
    ACTION_INVALIDATE as _CI_INVALIDATE,
    SCOPE_POSITION as _CI_SCOPE_POSITION,
)
from .engines.config_diff import (
    diff_config_snapshots as _diff_config_snapshots,
    CHANGE_WINDOW_REMOVAL as _CI_CHANGE_WINDOW_REMOVAL,
)
from .engines.safety_hold import (
    HARDWARE_RAIN_SAFE_POSITIONS as _HARDWARE_RAIN_SAFE_POSITIONS,
    HARDWARE_SAFE_POSITIONS as _HARDWARE_SAFE_POSITIONS,
    RAIN_HOLD_S as _RAIN_HOLD_S,
    SafetyHold as _SafetyHold,
    WIND_HOLD_S as _WIND_HOLD_S,
    STORM_HOLD_S as _STORM_HOLD_S,
)
from .engines.safety_hold_persistence import (
    KIND_RAIN as _HOLD_KIND_RAIN,
    KIND_STORM as _HOLD_KIND_STORM,
    KIND_WIND as _HOLD_KIND_WIND,
    SafetyHoldStore as _SafetyHoldStore,
    holds_signature as _holds_signature,
    parse_holds as _parse_holds,
    serialize_holds as _serialize_holds,
)
from .engines.rain_engine import (
    RainSourceType as _RainSourceType,
    RainStatus as _RainStatus,
    build_rain_sensor_reading as _build_rain_sensor_reading,
)
from .engines.sun_sector import azimuth_in_sector
from .engines.adaptation_layer import AdaptationInput, AdaptiveProfile, compute_adaptive_profile
from .engines.confidence_engine import (
    ConfidenceInput,
    compute_confidence,
    compute_sample_maturity_confidence,
)
from .engines.target_position_adapter import TargetPositionAdapter
from .engines.learning_signal_aggregator import LearningAggregateInput, aggregate_learning_signals
from .engines.override_learning import OverrideLearningInput, compute_override_learning
from .engines.similarity_pipeline import compute_similarity_result
from .engines.situation_joiner import SituationRecord, build_situations
from .engines.solar_impact_learning import SolarImpactInput, compute_solar_impact
from .cover_control.command_filter import (
    BLOCKED_COMFORT_POSITION_HOLD,
    BLOCKED_COVER_UNAVAILABLE,
    BLOCKED_FALLBACK_RELEASE_PENDING,
    BLOCKED_MANUAL_OVERRIDE,
    BLOCKED_NO_TARGET_POSITION,
    BLOCKED_SAME_POSITION,
    CommandFilter,
    CommandFilterResult,
    ExecutionCapability,
    ExecutionMode,
)
from .cover_control.cover_entity_snapshot import CoverEntitySnapshot, build_cover_entity_snapshot
from .cover_control.execution_plan import build_execution_plan
from .cover_control.execution_result import (
    ExecutionStatus,
    build_blocked_result,
    build_execution_plan_result,
    build_not_attempted_result,
)
from .cover_control.coordinator_dispatch_adapter import (
    build_cycle_dispatch_plan,
    build_dispatch_plan_item,
    classify_cover_intent,
)
from .engines.dispatch_classification import DispatchTargetClass
from .cover_control.dispatch_completion import (
    DEFAULT_POSITION_TOLERANCE as _COMPLETION_POSITION_TOLERANCE,
    MAX_TRAVEL_WAIT_S,
    estimate_travel_duration_s,
    AnyOfSignals,
    CompletionStatus,
    wait_for_travel_completion,
)
from .cover_control.dispatch_plan_executor import (
    INTERMEDIATE_POST_COMPLETION_PAUSE_S,
    CompletionOutcome,
    DispatchOutcome,
    DispatchPlanExecutor,
    ExecutionValidation,
    ValidationAction,
)
from .cover_control.dispatch_completion import _sleep_or_abort
from .engines.cover_ownership import (
    ROLE_ACTIVE as _OWN_ACTIVE,
    ROLE_DEDUPLICATED as _OWN_DEDUPLICATED,
    ROLE_QUARANTINED as _OWN_QUARANTINED,
    ROLE_SAFETY_ONLY as _OWN_SAFETY_ONLY,
    CoverOwnershipRegistry,
    normalize_cover_id as _normalize_cover_id,
)
from .cover_control.global_dispatch_throttle import GlobalSerialDispatch
from .cover_control.ha_service_adapter import dispatch_cover_intent
from .cover_control.position_semantics import (
    clamp_position,
    positions_within_tolerance,
    to_ha_position,
    to_internal_position,
)
from .cover_control.daytime_min_open import (
    DAYTIME_CLAMP_EXEMPT_STATES,
    apply_daytime_min_open,
)
from .cover_control.anti_heat_buildup import (
    ANTI_HEAT_BUILDUP_EXEMPT_STATES,
    ANTI_HEAT_BUILDUP_MIN_EXPOSURE_WM2,
    apply_anti_heat_buildup,
)
from .cover_control.tilt_calculation import calculate_simple_tilt_target
from .cover_control.shading_group_harmonizer import (
    HarmonizationResult,
    ShadingGroupCandidate,
    compute_harmonization,
)
from .models.execution_diagnostics import WindowExecutionDiagnostics
from .const import (
    DEFAULT_WINDOW_OPEN_NIGHT_POSITION_HA as _DEFAULT_VENT_POS_HA,
    DOMAIN,
    MEASURED_SOLAR_UNDERREPRESENTATION_MAX_WM2,
    MEASURED_SOLAR_UNDERREPRESENTATION_MIN_ELEVATION_DEG,
)

_LOGGER = logging.getLogger(__name__)

# States that never produce a PendingOutcome (safety tier + user action).
_NO_OUTCOME_STATES: frozenset[ShadingState] = frozenset({
    ShadingState.STORM_SAFE,
    ShadingState.WIND_SAFE,
    ShadingState.RAIN_SAFE,       # Safety state: transition not a thermal learning signal
    ShadingState.MANUAL_OVERRIDE,
})

# Minutes after a state decision before the outcome observation window closes.
# No config parameter exists yet — constant mirrors DecisionOutcome default.
# P4: this remains the cold-start / low-confidence / no-temperature fallback;
# a confident per-zone ThermalResponseModel may select a different window
# (bounded by hard caps) at pending creation.
_OUTCOME_OBSERVATION_DELAY_MIN: int = 30

# P4 — per-zone thermal observation/store caps.
_THERMAL_OBS_CAP_PER_ZONE: int = 300
_THERMAL_SAMPLE_CAP: int = 6

# Returned by _run_learning_pipeline when the store has no data or an error occurs.
# All factors are 1.0 (neutral — no adjustment), learning is inactive.
_NEUTRAL_ADAPTIVE_PROFILE = AdaptiveProfile(
    learning_active=False,
    confidence_level="very_low",
    heat_sensitivity_factor=1.0,
    exposure_sensitivity_factor=1.0,
    solar_escalation_factor=1.0,
    adaptation_strength=0.0,
)

# minimum_state_duration defaults.
_DEFAULT_MINIMUM_STATE_DURATION = {
    ShadingState.LIGHT_SHADE: timedelta(minutes=10),
    ShadingState.NORMAL_SHADE: timedelta(minutes=10),
    ShadingState.STRONG_SHADE: timedelta(minutes=10),
}

# Startup Grace Period (Step 9G5): number of coordinator cycles after HA
# restart during which cover dispatch is suppressed.  Gives HA time to
# hydrate all entity states before SmartShading can move a cover.
# Safety exceptions (STORM_SAFE/WIND_SAFE/RAIN_SAFE) bypass this.
STARTUP_GRACE_CYCLES: int = 1

# How long after the start the weather estimate may not start glare shading while
# the configured solar sensor has not delivered a value yet.  The startup grace
# above ends after one cycle, whether or not that sensor has reported.
SOLAR_SENSOR_STARTUP_WAIT_S: float = 120.0

# P10 completion: important learning events trigger a coalesced near-immediate
# save after this delay (multiple events within the window collapse into one).
IMPORTANT_SAVE_DELAY_SECONDS: int = 3

# P11: bounded, EPHEMERAL (never persisted) dispatch-trace ring per zone, used only
# for read-only diagnostics/support export.  Not part of any control authority.
DISPATCH_TRACE_MAX_RECORDS_PER_ZONE: int = 500
# P11 Increment 2: bounded ephemeral decision-trace ring per zone + retarget window.
# beta.10: raised from 200 so an overnight field test (e.g. a Night-Contact
# Option B sequence run late in the evening) is still in the runtime-recent ring
# when the support export is created the next morning.  At ~1 decision / 5 min per
# window this covers roughly 15 h for a two-window zone; the ring stays bounded
# and ephemeral (reset on restart, never persisted).  The support export already
# reports the covered window via history_metadata (oldest/newest/truncated).
DECISION_TRACE_MAX_RECORDS_PER_ZONE: int = 720
RETARGET_TRACE_WINDOW_SECONDS: int = 300


@dataclass(frozen=True)
class _WeatherInputs:
    """One cycle's worth of optional weather/solar readings (2026-06-16
    weather-input round) - shared across all windows, since there is one
    weather source for the whole house."""

    outdoor_temperature: float | None
    solar_radiation: float | None
    solar_radiation_age_s: float | None             # seconds since the solar sensor last updated
    solar_radiation_unit: str | None = None          # F20: sensor's unit_of_measurement, if any
    cloud_cover: float | None = None
    # Wind in m/s.  wind_speed is the highest valid SUSTAINED measurement (the
    # dedicated wind sensor and the weather entity's wind speed), wind_gust the
    # highest valid GUST measurement; the safety rules compare the higher of
    # the two (effective_wind_ms).  A source that has no usable value (missing,
    # unsupported unit, invalid number) contributes nothing.
    wind_speed: float | None = None
    wind_gust: float | None = None
    # Per source: why it has a value or not (WIND_* constants).  Keys: "sensor"
    # (dedicated wind sensor), "weather_speed", "gust_sensor", "weather_gust".
    wind_source_status: dict[str, str] = field(default_factory=dict)
    weather_condition: str | None = None             # raw HA state string (for WindowObservation)
    weather_condition_enum: WeatherCondition | None = None  # Step 7: parsed enum for Tier 1 evaluators


@dataclass
class SmartShadingData:
    """Per-cycle result of SmartShadingCoordinator._async_update_data()."""

    window_results: dict[str, WindowObservation] = field(default_factory=dict)
    adaptive_profiles: dict[str, AdaptiveProfile] = field(default_factory=dict)
    adaptation_traces: dict[str, AdaptationTrace] = field(default_factory=dict)
    execution_diagnostics: dict[str, WindowExecutionDiagnostics] = field(default_factory=dict)
    updated_at: datetime = field(default_factory=dt_util.utcnow)


@dataclass
class SmartShadingRuntimeData:
    """Stored on ConfigEntry.runtime_data.

    `comfort_profiles` / `lifecycle_configs` / `learning_store` /
    `state_history` / `explanation_log` from the original design are
    intentionally not included yet - they depend on the Comfort Engine,
    Lifecycle Engine and Learning Engine, all out of scope for this phase.
    """

    coordinator: SmartShadingCoordinator
    windows: dict[str, WindowConfig]
    zones: dict[str, ZoneConfig]
    cover_groups: dict[str, CoverGroup]
    covers: dict[str, CoverCapability]
    global_defaults: GlobalDefaults
    shade_position_defaults: ShadePositionDefaults
    assumed_state_manager: AssumedStateManager
    # Learning Store — read-only public reference for global export.
    # Always present; coordinator initialises it unconditionally.
    learning_store: LearningStore
    # Forecast Learning (9F12k-7) — all three may be None when FL is inactive
    # or when setup failed; runtime code must not assume they are non-None.
    forecast_store: ForecastLearningStore
    forecast_adapter: ForecastPersistenceAdapter | None
    forecast_cancel: tuple[Callable[[], None], Callable[[], None]] | None
    # Step 6: per-window, per-intensity learned target position adapter.
    target_position_adapter: TargetPositionAdapter


@dataclass
class _WindowComputeState:
    """Per-window state collected in the first (synchronous) loop pass.

    Carries everything needed for ShadingGroup harmonization and the
    subsequent async dispatch pass.  Built after CommandFilter runs;
    consumed by _async_update_data's second loop.
    """

    window: WindowConfig
    zone: ZoneConfig
    obs_enabled: bool
    active_control_enabled: bool
    new_state: ShadingState
    exec_entity_id: str | None
    exec_cap: CoverCapability | None
    exec_snapshot: CoverEntitySnapshot | None
    exec_mode: ExecutionMode
    is_safety: bool
    exec_target_internal: int | None
    exec_filter_result: CommandFilterResult | None
    tier_decided_by: str | None
    # post-tick override state — matches what CommandFilter uses this cycle.
    is_override_active: bool
    cover_available: bool | None
    # v1.1.1: the evaluator's own shading_state for THIS cycle's tier_decision,
    # distinct from new_state (which may be held at the PRIOR state by
    # StateGuard.is_locked() for hysteresis/outcome bookkeeping while a command
    # for the new decision still dispatches under the separate, weaker
    # minimum_action_interval check). Lets the support-event trace report the
    # state that was actually acted on instead of a stale held label.
    tier_decided_state: ShadingState | None = None
    # Daytime Minimum Open Position (Step 9G10f-b): clamp tracking.
    daytime_min_open_applied: bool = False
    pre_daytime_min_target_position_ha: int | None = None
    # Anti-Heat-Buildup (Step 9G10f-c): clamp tracking.
    anti_heat_buildup_applied: bool = False
    pre_anti_heat_buildup_target_position_ha: int | None = None
    # Combined floor for ShadingGroup harmonization (Steps 9G10f-b/c):
    # max(daytime_min_floor, ahb_floor) prevents the group from forcing
    # any window below its hardware-derived minimum open position.
    min_position_floor_ha: int = 0
    # Solar-sector gate (Step 7): windows outside their azimuth tolerance window
    # are excluded from harmonization — they must not be pulled into shade by
    # another window whose sun IS within sector.
    in_solar_sector: bool = True
    # Rain protection of THIS window (diagnostics): active or held, and the dry time
    # left before release (None while it still rains or nothing is held).
    rain_safe_active: bool = False
    rain_release_remaining_s: float | None = None
    # A1: True when this window was evaluated in sun-less safety mode (sun.sun
    # unusable, Tier-1 active or latched).  Diagnostics only.
    sunless_safety: bool = False
    # v1.1.1: diagnostic-only — measured solar sensor may be locally shaded /
    # unrepresentative for this window this cycle. Never affects shading.
    measured_solar_may_be_locally_shaded: bool = False
    # Comfort Movement Stability Hold (v1.1.1) diagnostics — None when no
    # comfort dispatch has ever been recorded for this window.
    comfort_hold_last_dispatch_age_min: float | None = None
    comfort_hold_remaining_min: float | None = None
    # F31a: raw ComfortMovementHold / F29 exit-debounce state, for support-export
    # diagnostics beyond the derived ages/minutes above.
    comfort_hold_last_decided_by: str | None = None
    comfort_hold_last_target_ha: int | None = None
    comfort_hold_pending_fallback_open_release_count: int | None = None
    comfort_hold_fallback_release_allowed: bool | None = None
    # The fallback open follows from the sun having left the window's solar sector
    # (not from fluctuating exposure).  Reused by the check right before the send.
    comfort_hold_confirmed_exit: bool = False
    # Heat protection hysteresis diagnostics (v1.2.0-beta.1, T9).
    heat_hysteresis_active: bool = False
    heat_hysteresis_reason: str | None = None
    heat_outdoor_entry_c: float | None = None
    heat_outdoor_exit_c: float | None = None
    heat_indoor_entry_c: float | None = None
    heat_indoor_exit_c: float | None = None
    heat_outdoor_temp_c: float | None = None
    heat_indoor_temp_c: float | None = None
    # Manual Override diagnostics (v1.1.3): daytime-vs-night duration scope.
    manual_override_scope: str | None = None
    manual_override_expires_at: "datetime | None" = None
    manual_override_remaining_min: float | None = None
    manual_override_release_reason: str | None = None
    # F31a: internal-convention position the active override is holding
    # (converted to HA convention at WindowExecutionDiagnostics construction,
    # once invert_position/exec_cap is known).
    manual_override_position_internal: int | None = None
    # T10: which release strategy governs the active override, and when it
    # started — support/diagnostics need both to explain "why is this
    # override still active / what is it waiting for" without code reading.
    manual_override_release_strategy: str | None = None
    manual_override_started_at: "datetime | None" = None
    # v1.1.5 position-based self-healing recovery open (ABSENCE_ONLY / A&S).
    behavior_mode_recovery_open: bool = False
    # Authoritative solar source this cycle (engines/solar_source.py) — carried
    # from the loop-local _solar_sel for diagnostics/support-export visibility.
    # None when the no-sun fast path skipped solar classification this cycle.
    selected_solar_source: str | None = None
    solar_source_quality: str | None = None
    measured_solar_wm2: float | None = None
    estimated_solar_wm2: float | None = None
    solar_cloud_applied: bool | None = None
    solar_fallback_reason: str | None = None
    # Night Hard Hold: True when the hard-hold gate overrode the tier decision
    # to keep the cover at night_position instead of dispatching an OPEN command.
    night_hard_hold_applied: bool = False
    # Night contact hold diagnostics (v1.1.0).
    contact_sensor_configured: bool = False
    contact_sensor_count: int = 0
    contact_open_count: int = 0
    contact_status_value: str | None = None
    contact_is_stale: bool = False
    night_contact_blocked: bool = False
    night_contact_catch_up_pending: bool = False
    night_contact_catch_up_done: bool = False
    night_vent_active: bool = False
    night_contact_state_label: str | None = None
    # True when a contact-driven night-contact move bypassed the minimum action
    # interval this cycle (Option B immediate reaction) — read-only diagnostics.
    min_interval_bypassed: bool = False
    # The bypass is the first command after an absence, judged per cover (see
    # SmartShadingCoordinator._absence_release_covers).
    absence_release: bool = False
    # Tilt target (Steps 9G10f-d/e): None for non-tilt covers and non-shading states.
    # Set by calculate_simple_tilt_target(); gated by exec_cap.supports_tilt
    # and tilt_control_enabled; only VENETIAN_BLIND covers produce a value.
    target_tilt_ha: int | None = None
    # Override-reference diagnostics (Step 9G5c-diag): captured in the
    # non-safety path alongside override tick(). Defaults apply for the
    # safety path (tick not called) and the no-sun fast-path.
    override_ref_source: str | None = None
    prev_observation_was_available: bool = False
    last_commanded_was_available: bool = False
    # True when observed_internal was non-None this cycle — meaning a valid
    # cover position was stored in _prev_observed_internal for the next cycle.
    current_observation_available: bool = False

    # --- P2 Decision Provenance inputs (captured in pass 1) ---
    # Deterministic baseline decision (no learning), in internal convention.
    baseline_state: ShadingState | None = None
    baseline_target_internal: int | None = None
    baseline_decided_by: str | None = None
    # Applied adaptation provenance inputs.
    adapt_trace: object | None = None
    forecast_modifier: object | None = None
    any_pos_adapted: bool = False
    normal_cfg_ha_for_prov: int | None = None
    normal_eff_ha_for_prov: int | None = None
    adapt_confidence_level: str | None = None
    adapt_strength: float = 0.0
    # Decision context inputs.
    config_fingerprint: str = ""
    config_generation: int = 0
    lifecycle_state_value: str = "day"
    absence_active_at_decision: bool = False
    manual_override_active_at_decision: bool = False
    # B3-010: read-only morning-decision facts, threaded into
    # _record_decision_trace()'s lifecycle_authority block. All fields stay
    # None unless MorningEvaluator actually produced a candidate THIS cycle
    # (lifecycle_state is MORNING and morning_position is configured, not
    # masked out by ABSENCE_ONLY/DISABLED_AUTOMATIC — see
    # _apply_window_behavior_mode()) — never merely "morning_position is
    # configured", which could be true on a DAY/NIGHT cycle Morning never
    # competes in.
    morning_effective_position_ha: int | None = None
    morning_schedule_source: str | None = None
    morning_month_active: bool | None = None
    morning_effective_trigger_time: str | None = None
    morning_superseded_by: str | None = None
    # P2 — decision_id shared with the cycle's PendingOutcome (authoritative link).
    decision_id: str | None = None


# A1 diagnostics: appended to a window's degraded_input_codes when Tier-1 Safety
# (Storm/Wind/Rain) is active or latched while sun.sun is unusable -- i.e. the
# window is deliberately acting on safety alone ("sun_unavailable" is already
# in the same tuple for the cycle).
_SAFETY_WITHOUT_SUN_CODE = "safety_active_without_sun"

# A5/A6: how long a cover whose completion wait timed out is waited on by travel-time
# estimate instead of by its (apparently unreliable) reported state.
_COMPLETION_DOWNGRADE_S = 30 * 60.0
# How long after SmartShading's own command to a window's observed cover a position
# between where it stood and the commanded target is read as that command's own
# (still unreported or in-flight) travel instead of a manual move.  Added to the
# estimated travel time; the window is bounded, never open-ended.
_OWN_MOTION_MARGIN_S = 60.0
# After that window the reference (where the cover stood, where it was sent) is kept for
# judging only: the first looks of the regular cycle that follow may still recognise a
# cover that stands still between the two as stopped on its way -- travel plus margin
# have then run out, so it is no longer a delayed report.  Two poll intervals: the first
# regular look after the window lies at most one interval away, the second one is the
# spare for a late or skipped cycle.  Past it the reference is dropped unused: an old
# start/target pair is no evidence for a position the cover shows much later.
_OWN_MOTION_JUDGE_GRACE_S = 2 * DEFAULT_UPDATE_INTERVAL.total_seconds()


@dataclass(frozen=True)
class _HoldsBefore:
    """The hold times as they were before a command was recorded (copies)."""
    recorded_at: datetime
    window: _ComfortMovementHold | None     # None: the window's own was not touched
    cover: _ComfortMovementHold | None      # None: the cover had none of its own


@dataclass(eq=False)
class _SentCommand:
    """The last command sent to a cover, for the case that its call fails later."""
    window_id: str
    entity_id: str
    decided_by: str | None
    start_internal: int | None
    target_internal: int | None
    target_ha: int | None = None
    #: A cover without a position command: its tilt is the whole command.
    tilt_only: bool = False
    #: Why the command as a whole failed.  A tilt that fails after the position was
    #: accepted is kept apart: the cover drives.
    error: str | None = None
    tilt_error: str | None = None
    position_failed: bool = False
    holds_before: _HoldsBefore | None = None
    #: True once the evaluation that sent it has recorded it (see _settle_sent_commands).
    recorded: bool = False


@dataclass(frozen=True)
class _CoverStopHold:
    """A cover that was stopped on its way to SmartShading's own target and is not
    driven again by the automation until the hold ends.  The hold belongs to this one
    cover (never to its window or group) and is kept in memory only."""
    window_id: str
    position_internal: int
    started_at: datetime
    expires_at: datetime


# A6: how long unload waits for a running update cycle to end on its own before
# the cycle is cancelled (a cycle normally ends within a poll interval).
_SHUTDOWN_CYCLE_GRACE_S = 10.0

# Suppressed-hold decisions: the orchestrator/mode-gate produced a result that
# sent NO cover command (target_position=None), so the state machine must stay at
# current_state — recording a transition or outcome would desync state from the
# unmoved cover.  PresenceUncertain:hold carries shading_state=OPEN, so excluding
# it here is what keeps an ABSENCE_CLOSED window from silently flipping to OPEN on
# a transient uncertain cycle and then failing to release after returning home.
_NO_DISPATCH_HOLD_DECIDERS = frozenset({
    "BehaviorMode:hold", "PresenceUncertain:hold", "SunUnavailable:hold",
    "SolarSensorPending:hold",
})

# Holds during which a cover moved by hand is still recognised as a manual
# override.  They have no target to compare with, so the reference is the position
# in which the cover was last seen standing still.
_OVERRIDE_DETECTING_HOLDS = frozenset({"PresenceUncertain:hold", "SolarSensorPending:hold"})

# B3-010 R9: a winning decider supersedes a pending Morning Reconciliation
# occurrence based on the EXISTING DecisionCategory authority (state_machine/
# states.py) -- NEVER a numeric "is the target more shaded" comparison. The
# prior R8 approach compared target_position magnitudes, which is fachlich
# falsch: a genuine protective need can legitimately require a NUMERICALLY
# SMALLER (less shaded) target than Morning's own (e.g. Storm/Wind safety
# deliberately opening covers fully, internal target 0), or a smaller-but-
# still-stronger protection floor (e.g. Heat protection at internal 75 vs.
# Morning's own 90 -- 75 is still the genuinely correct, stronger-protection
# target even though it is numerically less shaded). Whichever tier/category
# won arbitration is definitionally the correct answer for that cycle,
# independent of movement direction.
#
# DecisionCategory.SAFETY (Tier 1: Storm/Wind/Rain) and
# DecisionCategory.PROTECTION (Tier 4: Absence/Heat/Glare) are unambiguous:
# any decider tagged with either category represents a real protective win.
#
# DecisionCategory.COMFORT is deliberately ambiguous by design (states.py's
# own docstring): both SolarEvaluator's real Tier-5 comfort-protection AND
# the plain "nothing else applies" TierOrchestrator:fallback OPEN share it.
# Category alone cannot distinguish them -- decided_by does: only
# decided_by == "SolarEvaluator" counts as a protective win; the bare
# fallback never does.
#
# DecisionCategory.HOLD (PresenceUncertain:hold / BehaviorMode:hold, see
# _NO_DISPATCH_HOLD_DECIDERS above) and DecisionCategory.LIFECYCLE (Night)
# are never treated as a protective supersession here -- a HOLD sent no
# command at all (technical/neutral, occurrence stays `pending`), and a
# LIFECYCLE win other than MorningEvaluator itself cannot occur while the
# occurrence is being re-proposed in the first place (re-proposing is
# already gated on lifecycle_state is DAY; NightEvaluator only ever wins
# during NIGHT).
_MORNING_RECONCILIATION_PROTECTIVE_CATEGORIES = frozenset({
    DecisionCategory.SAFETY, DecisionCategory.PROTECTION,
})


def _resolve_morning_occurrence_after_dispatch(
    occ: MorningOccurrence, *, results: list, expected_cover_ids: list[str], now: datetime,
) -> MorningOccurrence:
    """B3-010 R12: resolve a still-pending Morning occurrence from THIS
    cycle's real, individual per-cover ExecutionResults for the window,
    validated against the window's real, expected cover-ID set -- never
    from the window-wide any_sent/any_failed aggregate alone (that
    aggregate would mark a window `dispatched` even when only SOME of its
    covers actually received a command), and never from a vacuous "empty
    results list = all succeeded" reading (R11 bug: ExecutionPlanResult's
    own semantics already document that an empty `results` means the plan
    had no cover entities at all -- every aggregate is False, `all_blocked`
    deliberately requires a non-empty set -- so an empty set here must
    never read as success).

    Requires:
      - `expected_cover_ids` non-empty. Empty (removed window / empty cover
        group) -> invalidate() (reason "empty_cover_group") -- a genuinely
        non-executable occurrence, explicitly never `dispatched`.
      - every id in `expected_cover_ids` maps to EXACTLY ONE result for
        that same entity_id. Missing (no result), or more than one
        (duplicate/ambiguous) -> that cover counts as unresolved, the
        occurrence stays `pending`. R13: a result for an entity_id NOT in
        `expected_cover_ids` (a correlation anomaly -- structurally should
        never happen, since `results` is built from THIS window's own
        per-cycle dispatch loop and `expected_cover_ids` from THIS same
        window's cover group, but never silently trusted) also blocks
        resolution -- the occurrence stays `pending` rather than silently
        ignoring an unexplained extra result; no additional match within
        the same plan is ever silently discarded.
      - BLOCKED_MANUAL_OVERRIDE on a result for one of THIS window's own
        expected_cover_ids -> invalidate() (a changed fact, matches the
        arbitration-level override handling elsewhere) -- checked BEFORE
        the per-cover matching, so a real override block for this window
        always wins immediately, without waiting for every expected cover
        to resolve. R14 item 4 correction: a BLOCKED_MANUAL_OVERRIDE result
        for a cover OUTSIDE expected_cover_ids is a foreign result like any
        other (see the foreign-result rule below) and must NOT invalidate
        this window's occurrence -- an override active on some unrelated
        cover/window is not a changed fact about THIS window at all; only a
        result correctly correlated to this window's own cover group may
        ever invalidate it.
      - a resolved cover's status is SENT/SUCCEEDED, OR BLOCKED with
        blocked_reason BLOCKED_SAME_POSITION (the cover is already at the
        target -- CommandFilter's existing, legitimate no-op path, a
        fachlich COMPLETED outcome, never a technical non-execution;
        BLOCKED_NO_TARGET_POSITION and every other blocked_reason is
        explicitly NOT an already-reached target) -> counts toward
        mark_dispatched().
      - every expected cover resolved this way -> mark_dispatched().
        Anything else (FAILED, unavailable, StateGuard/CommandFilter
        blocks other than same-position, NOT_ATTEMPTED, SKIPPED, missing,
        duplicate) for at least one expected cover -> occurrence stays
        `pending` unchanged, eligible for retry on a later real runtime
        cycle (see module docstring -- no time-window bound).

    Pure function (no coordinator/hass access) so the resolution logic is
    directly unit-testable without driving the full _async_update_data()
    cycle -- see test_morning_occurrence_dispatch_resolution.py.
    """
    if occ.status != "pending":
        return occ
    # R14 item 4: scoped to THIS window's own expected_cover_ids -- a
    # BLOCKED_MANUAL_OVERRIDE result for a cover outside this window's
    # cover group is a foreign result (see the general foreign-result rule
    # below) and must never invalidate an occurrence it has no correlation
    # to. expected_cover_ids itself is already the window/plan/cycle-scoped
    # set the caller resolves fresh from THIS window's real cover group
    # every cycle (see coordinator.py's own call site) -- no separate
    # window-state flag needed for this correlation.
    saw_override_block = any(
        r.status is ExecutionStatus.BLOCKED and r.blocked_reason == BLOCKED_MANUAL_OVERRIDE
        and r.entity_id in expected_cover_ids
        for r in results
    )
    if saw_override_block:
        return _morning_reconciliation_module.invalidate(
            occ, now=now, reason="manual_override_blocked_dispatch",
        )
    if not expected_cover_ids:
        return _morning_reconciliation_module.invalidate(
            occ, now=now, reason="empty_cover_group",
        )
    results_by_entity: dict[str, list] = {}
    for r in results:
        results_by_entity.setdefault(r.entity_id, []).append(r)
    if set(results_by_entity.keys()) - set(expected_cover_ids):
        return occ  # unexplained result for a cover outside this window's group -- stays pending
    for cover_id in expected_cover_ids:
        matches = results_by_entity.get(cover_id, [])
        if len(matches) != 1:
            return occ  # missing or ambiguous/duplicate result -- stays pending
        r = matches[0]
        resolved = (
            r.status in (ExecutionStatus.SENT, ExecutionStatus.SUCCEEDED)
            or (r.status is ExecutionStatus.BLOCKED and r.blocked_reason == BLOCKED_SAME_POSITION)
        )
        if not resolved:
            return occ
    return _morning_reconciliation_module.mark_dispatched(occ, now=now)


def _hold_state_for_no_dispatch(
    decided_by: str,
    proposed_state: ShadingState,
    current_state: ShadingState,
) -> ShadingState:
    """Return the state the machine should hold for a no-dispatch hold decision.

    A suppressed hold (see _NO_DISPATCH_HOLD_DECIDERS) sent no command, so the
    state machine must stay at current_state; every other decision keeps its
    proposed_state.  Pure function so the rule is unit-testable.
    """
    if decided_by in _NO_DISPATCH_HOLD_DECIDERS:
        return current_state
    return proposed_state


def _mode_dispatch_allowed(
    behavior_mode: WindowBehaviorMode,
    shading_state: ShadingState,
    *,
    is_absence_release: bool,
    is_lifecycle_release: bool,
    is_position_recovery: bool = False,
) -> bool:
    """Whether a non-FULLY_AUTOMATIC mode may dispatch this decision's command.

    Pure function so the per-mode allowlist is unit-testable.  FULLY_AUTOMATIC is
    unrestricted.  Safety and manual override always pass.  ABSENCE_ONLY /
    ABSENCE_AND_SCHEDULE may close for absence and release on return.
    ABSENCE_AND_SCHEDULE keeps the night schedule active, so it must also allow
    NIGHT_CLOSED *and* NIGHT_VENT (night-contact Option B ventilation and its
    return to night position) — otherwise a window opened at night would never
    vent.  is_position_recovery is the v1.1.5 position-based self-healing OPEN
    (see _is_position_recovery_release) — a strictly one-directional retract for
    a cover stuck physically down after a current_state desync.  Everything else
    is suppressed (held) by the caller.
    """
    if behavior_mode is WindowBehaviorMode.FULLY_AUTOMATIC:
        return True
    return (
        shading_state in SAFETY_SHADING_STATES
        or shading_state is ShadingState.MANUAL_OVERRIDE
        or (
            behavior_mode in (
                WindowBehaviorMode.ABSENCE_ONLY,
                WindowBehaviorMode.ABSENCE_AND_SCHEDULE,
            )
            and shading_state is ShadingState.ABSENCE_CLOSED
        )
        or (
            behavior_mode is WindowBehaviorMode.ABSENCE_AND_SCHEDULE
            and shading_state in (ShadingState.NIGHT_CLOSED, ShadingState.NIGHT_VENT)
        )
        or is_absence_release
        or is_lifecycle_release
        or is_position_recovery
    )


#: A cover is "clearly below open" for position-recovery purposes when its
#: observed HA position is at least this many points below fully-open (HA
#: convention, 100 = open).  Deliberately far larger than the CommandFilter
#: same-position tolerance (3 internal units) so recovery never fights a small
#: deviation of an essentially-open cover; the real field-stuck cases (terrace
#: at 0, bathroom at 30) sit far below this margin, while a cover already at/
#: near open (>= 80) is treated as open and left untouched.
_RECOVERY_MIN_BELOW_OPEN_HA: int = 20

#: The fully-open cover position in HA convention (0 = closed, 100 = open).
_OPEN_POSITION_HA: int = 100


def _is_position_recovery_release(
    *,
    behavior_mode: WindowBehaviorMode,
    proposed_is_open: bool,
    proposed_target_position_ha: int | None = None,
    actual_position_ha: int | None,
    cover_available: bool,
    active_control_enabled: bool,
    lifecycle_is_night: bool,
    is_safety: bool,
    safety_hold_active: bool,
    active_override_present: bool,
    night_contact_blocking: bool,
    absence_active: bool,
    open_position_ha: int = _OPEN_POSITION_HA,
    min_below_open_ha: int = _RECOVERY_MIN_BELOW_OPEN_HA,
) -> bool:
    """Position-based self-healing release for ABSENCE_ONLY / ABSENCE_AND_SCHEDULE.

    Field motivation (v1.1.5): a window whose internal current_state has desynced
    from the physical position — e.g. an ABSENCE_CLOSED that was lost across a
    restart / a v1.1.3->v1.1.4 upgrade (v1.1.3 did not persist current_states),
    or an external/manual close SmartShading never recorded — can get stuck
    physically DOWN indefinitely.  The absence-/lifecycle-release gates require
    current_state == ABSENCE_CLOSED / NIGHT_CLOSED, plain OPEN is not itself an
    allowed dispatch for these modes, so BehaviorMode:hold blocks with
    no_target_position every cycle and nothing brings the cover back up.

    This is a narrow, strictly ONE-DIRECTIONAL safety net: it may allow exactly
    one controlled OPEN (retract) dispatch — never a close, and never any
    solar/heat/glare shading for ABSENCE_ONLY — when ALL of these hold:
      - the window is ABSENCE_ONLY or ABSENCE_AND_SCHEDULE,
      - the tier baseline itself proposes OPEN (no absence/shading wanted now),
      - active control is enabled (a real dispatch would be sent),
      - the cover is available with a real observed position,
      - that observed position is clearly below open (>= min_below_open_ha
        below open_position_ha),
      - it is not the real NIGHT lifecycle phase,
      - no Safety and no rain/storm/wind hold is active,
      - no Manual Override is active,
      - Night Contact is not blocking,
      - absence is not currently active (presence is back / no away-close due).

    Because it only ever dispatches OPEN, it cannot introduce shading; because
    the raised cover then matches an OPEN internal state, subsequent cycles are
    same-position no-ops — so it fires at most once per desync and never loops.
    Pure function so every guard is unit-testable in isolation.

    B3-010 correction: `proposed_is_open` alone (shading_state is OPEN) used
    to be a reliable proxy for "the tier baseline wants fully open", because
    the only two OPEN-shaped candidates in the whole pipeline were the
    hardcoded fallback (target 0) and — once configured — night_position's
    own OPEN counterpart, which did not exist yet. Now that a configured
    partial morning_position also carries shading_state=OPEN
    (evaluators/morning_evaluator.py), that proxy alone is no longer
    sufficient: e.g. a window physically stuck at 75 HA with a
    morning_position of 70 HA configured would otherwise pass every other
    guard and get dispatched to 70 HA — a CLOSE, not the exclusively-OPEN
    retract this function's own contract promises. proposed_target_position_ha
    (the tier decision's actual HA target, when known) is therefore also
    required to be strictly more open than the observed position; omitting
    it (None, e.g. an older/unrelated call site) preserves the prior
    behavior exactly, since the check is only applied when a target is
    supplied.
    """
    if behavior_mode not in (
        WindowBehaviorMode.ABSENCE_ONLY,
        WindowBehaviorMode.ABSENCE_AND_SCHEDULE,
    ):
        return False
    if not proposed_is_open:
        return False
    if not active_control_enabled:
        return False
    if is_safety or safety_hold_active:
        return False
    if active_override_present:
        return False
    if night_contact_blocking:
        return False
    if lifecycle_is_night:
        return False
    if absence_active:
        return False
    if not cover_available or actual_position_ha is None:
        return False
    # "Clearly below open": the observed position must sit at least
    # min_below_open_ha below the fully-open position.  A cover already at/near
    # open does not qualify (no fighting minor deviations).
    if actual_position_ha >= open_position_ha - min_below_open_ha:
        return False
    # The proposed target (when known) must itself actually be an opening
    # move relative to the observed position — never a close disguised as
    # OPEN by a configured partial morning_position (B3-010).
    if proposed_target_position_ha is not None and proposed_target_position_ha <= actual_position_ha:
        return False
    return True


# Night-contact dispatch decisions that a real, fresh window open/close produced.
_NIGHT_CONTACT_DISPATCH_DECIDERS = frozenset({
    "NightContactVent", "NightContactReturnToNight", "NightContactCatchUp",
})


def _night_contact_bypasses_action_interval(
    decided_by: str,
    behavior_mode: WindowBehaviorMode,
    *,
    contact_valid_and_fresh: bool,
) -> bool:
    """Whether a contact-driven night-contact move may bypass the per-window
    minimum action interval.

    Night-contact Option B (vent on open, return to night on close, and the
    catch-up night move) is driven by a real, user-caused window transition, so it
    should react at once instead of waiting out a cooldown left by a prior cover
    command — otherwise a quick open→close→open sequence feels broken.  Pure
    function so the exact, narrow conditions are unit-testable.

    Only the night-contact dispatch decisions qualify, only in the modes where the
    night schedule/contact applies (FULLY_AUTOMATIC / ABSENCE_AND_SCHEDULE), and
    only on a valid, fresh contact reading.  It does NOT relax same_position
    (compared elsewhere), safety, or any solar/heat/glare/lifecycle decision — those
    keep the normal action interval.
    """
    if decided_by not in _NIGHT_CONTACT_DISPATCH_DECIDERS:
        return False
    if behavior_mode not in (
        WindowBehaviorMode.FULLY_AUTOMATIC,
        WindowBehaviorMode.ABSENCE_AND_SCHEDULE,
    ):
        return False
    return contact_valid_and_fresh


def _measured_solar_may_be_locally_shaded(
    *,
    is_in_solar_sector: bool,
    sun_elevation_deg: float | None,
    solar_source: str,
    measured_solar_wm2: float | None,
    rain_status: _RainStatus,
) -> bool:
    """Diagnostic-only: True when a locally-shaded/unrepresentative measured
    solar sensor is plausible for this window this cycle (v1.1.1 field fix).

    Narrow, safe gate — ALL of:
      - the window is geometrically in its solar sector,
      - the sun is high enough for direct sun to be geometrically plausible,
      - the authoritative source this cycle is the MEASURED sensor (not the
        weather/cloud estimate — a low estimate is legitimate cloud, not a
        sensor placement issue),
      - the measured value is unusually low despite the above,
      - it is not currently raining (rain is a legitimate cause of low
        measured solar, not a sensor placement issue).

    Never drives any shading decision — measured solar remains authoritative
    for exposure and thresholds exactly as before. Pure function so the exact
    gate is unit-testable in isolation.
    """
    if not is_in_solar_sector:
        return False
    if (
        sun_elevation_deg is None
        or sun_elevation_deg < MEASURED_SOLAR_UNDERREPRESENTATION_MIN_ELEVATION_DEG
    ):
        return False
    if solar_source != "sensor":
        return False
    if (
        measured_solar_wm2 is None
        or measured_solar_wm2 >= MEASURED_SOLAR_UNDERREPRESENTATION_MAX_WM2
    ):
        return False
    if rain_status is _RainStatus.RAINING:
        return False
    return True


def _sun_position_from_state(sun_state: Any) -> SunPosition | None:
    """SunPosition of a HA ``sun.sun`` state, or None when it is not usable.

    "Usable" means a numeric azimuth AND elevation attribute.  A missing
    entity, an ``unknown``/``unavailable`` state (HA drops the attributes) and
    garbage values all give None.  Single definition shared by the update cycle
    and the sun listener, so both always agree on what "sun data is usable"
    means.
    """
    if sun_state is None:
        return None
    try:
        return SunPosition(
            azimuth=float(sun_state.attributes["azimuth"]),
            elevation=float(sun_state.attributes["elevation"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _read_local_datetime_attr(sun_state: Any, attr_name: str) -> datetime | None:
    """Read one HA sun.sun `next_*` attribute and convert it to local time.

    Never raises: a missing entity/attribute, an unparsable string, or an
    unexpected type all resolve to None — lifecycle_engine's SUN_EVENT
    resolution treats None as absent evidence and fails safe (the trigger
    never fires from missing data), matching sun_elevation_deg's existing
    None handling above.

    HA's own sun platform stores these as real datetime objects, but a
    string is also accepted (matches how test/other integrations may
    populate hass.states) via dt_util.parse_datetime().
    """
    if sun_state is None:
        return None
    value = sun_state.attributes.get(attr_name)
    if value is None:
        return None
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    if not isinstance(value, datetime):
        return None
    return dt_util.as_local(value)


def _sun_event_times_from_state(sun_state: Any) -> SunEventTimes:
    """The `next_*` events of HA's sun.sun entity in local time.

    Converted once, here at the HA boundary, so lifecycle_engine itself stays
    HA-independent.  A missing, unavailable or malformed attribute is None; the
    engine then fails safe, as with a missing sun elevation.
    """
    return SunEventTimes(
        next_sunrise=_read_local_datetime_attr(sun_state, "next_rising"),
        next_sunset=_read_local_datetime_attr(sun_state, "next_setting"),
        next_dawn=_read_local_datetime_attr(sun_state, "next_dawn"),
        next_dusk=_read_local_datetime_attr(sun_state, "next_dusk"),
        rising=sun_state.attributes.get("rising") if sun_state is not None else None,
    )


def _apply_window_behavior_mode(
    wdi: WindowDecisionInput,
    behavior_mode: WindowBehaviorMode,
) -> WindowDecisionInput:
    """Apply per-window behavior-mode masking to a WindowDecisionInput.

    Pure function (P2 extraction).  Safety (Tier 1) is never suppressed here —
    masking only disables heat/solar/glare/absence/lifecycle per the mode.
    The deterministic baseline pass and the adapted pass both route through
    this helper so the baseline reflects the same mode restrictions.

    B3-010: ABSENCE_ONLY and DISABLED_AUTOMATIC force lifecycle_state=DAY
    below, which alone already keeps these two modes free of any lifecycle/
    morning control — NightEvaluator only reacts to NIGHT and
    MorningEvaluator only reacts to the one-cycle MORNING transition (see
    evaluators/morning_evaluator.py), never DAY. effective_behavior.
    morning_position is ALSO explicitly nulled here regardless — the same
    masking pattern already used for heat/glare/absence above — so a real
    NIGHT->MORNING transition that happens to land on a window already in
    one of these restricted modes still cannot receive a morning_position
    candidate (belt-and-braces: MorningEvaluator would never fire for these
    modes' forced DAY state anyway, but morning_position could still reach
    it during the genuine MORNING cycle itself before this forcing applies).
    ABSENCE_AND_SCHEDULE keeps the real night/morning lifecycle active
    (unchanged, pre-existing), so morning_position is deliberately NOT
    masked there.
    """
    if behavior_mode is WindowBehaviorMode.ABSENCE_ONLY:
        return replace(
            wdi,
            lifecycle_state=LifecycleState.DAY,
            effective_behavior=replace(
                wdi.effective_behavior,
                heat_outdoor_threshold_c=None,
                heat_indoor_threshold_c=None,
                solar_gain_suppresses_shading=True,
                glare_protection_enabled=False,
                morning_position=None,
            ),
        )
    if behavior_mode is WindowBehaviorMode.ABSENCE_AND_SCHEDULE:
        return replace(
            wdi,
            effective_behavior=replace(
                wdi.effective_behavior,
                heat_outdoor_threshold_c=None,
                heat_indoor_threshold_c=None,
                solar_gain_suppresses_shading=True,
                glare_protection_enabled=False,
            ),
        )
    if behavior_mode is WindowBehaviorMode.DISABLED_AUTOMATIC:
        return replace(
            wdi,
            lifecycle_state=LifecycleState.DAY,
            effective_behavior=replace(
                wdi.effective_behavior,
                heat_outdoor_threshold_c=None,
                heat_indoor_threshold_c=None,
                solar_gain_suppresses_shading=True,
                glare_protection_enabled=False,
                absence_position=None,
                morning_position=None,
            ),
        )
    return wdi


def _dispatch_order_key(
    *,
    is_safety: bool,
    zone_id: str,
    window_id: str,
    zone_order: dict[str, int],
    window_order_in_zone: dict[str, int],
) -> tuple[int, int, int]:
    """Sort key for zone-ordered dispatch batching (F18).

    Purely a visual/RF-batching sequencing aid for the Pass 2 dispatch loop —
    it never changes the global serial dispatch or the minimum inter-dispatch
    interval, both of which still apply to every command regardless of order.

    Safety commands always sort first (key (0, 0, 0)), so this reordering can
    only ever move a safety dispatch EARLIER in the cycle relative to today's
    plain config-insertion order, never later. Non-safety commands sort by
    stable zone order, then by stable window-within-zone order, so a group
    dispatch reads as "all of zone A, then all of zone B" instead of an
    interleaved order. Pure function so the ordering rule is unit-testable.
    """
    if is_safety:
        return (0, 0, 0)
    zone_idx = zone_order.get(zone_id, len(zone_order))
    window_idx = window_order_in_zone.get(window_id, 0)
    return (1, zone_idx, window_idx)


def _build_zone_dispatch_order(
    zones: dict[str, object],
    windows: dict[str, "WindowConfig"],
) -> tuple[dict[str, int], dict[str, int]]:
    """Build the stable (zone_order, window_order_in_zone) maps _dispatch_order_key
    needs, reusing the same zone/window config order already used for entity
    setup (see entities/sensor.py's per-zone loop) rather than inventing a new
    ordering concept."""
    zone_order = {zone_id: idx for idx, zone_id in enumerate(zones.keys())}
    window_order_in_zone: dict[str, int] = {}
    zone_window_counters: dict[str, int] = {}
    for window_id, window in windows.items():
        zid = window.zone_id
        idx = zone_window_counters.get(zid, 0)
        window_order_in_zone[window_id] = idx
        zone_window_counters[zid] = idx + 1
    return zone_order, window_order_in_zone


def _cycle_has_executable_safety_intent(ordered_window_states) -> bool:
    """T22 Phase 5c: True when at least one window in this cycle is both
    Tier-1-classified as safety (`s.is_safety`) AND its own already-computed
    Pass-1 `CommandFilterResult.allowed` is True.

    Pure function of already-computed Pass-1 data — no new Safety-Decision-
    Engine, no CommandFilter re-evaluation, no target recomputation. Used
    to decide whether THIS coordinator cycle should skip building its own
    new comfort DispatchPlan (see _async_update_data()'s call site and
    _preempt_active_comfort_plan()) so an executable safety intent is never
    made to wait behind this same cycle's own comfort dispatch.

    ordered_window_states: the same `[(window_id, _WindowComputeState), ...]`
    list already built by Pass 1 before this function's only call site."""
    return any(
        s.is_safety and s.exec_filter_result is not None and s.exec_filter_result.allowed
        for _, s in ordered_window_states
    )


def _comfort_states_unaffected_by_safety(ordered_window_states, cover_ids_for):
    """STABLE-B1: the normal-control windows of a cycle that carries an
    executable safety intent and whose covers safety does not touch.

    A window is left out when it is a safety window itself, or when it shares a
    physical cover with any safety window (same normalized entity id) -- a
    normal command must never meet a safety target on the same cover.  Windows
    kept here dispatch through the normal plan after the safety commands.  Pure
    function of already-computed Pass-1 data; ``cover_ids_for(window,
    is_safety)`` is the coordinator's ownership-aware cover lookup."""
    safety_covers: set[str] = set()
    for _, st in ordered_window_states:
        if st.is_safety:
            for cover in cover_ids_for(st.window, True):
                safety_covers.add(_normalize_cover_id(cover))
            if st.exec_entity_id:
                safety_covers.add(_normalize_cover_id(st.exec_entity_id))
    kept = []
    for window_id, st in ordered_window_states:
        if st.is_safety:
            continue
        covers = {_normalize_cover_id(c) for c in cover_ids_for(st.window, False)}
        if st.exec_entity_id:
            covers.add(_normalize_cover_id(st.exec_entity_id))
        if covers & safety_covers:
            continue
        kept.append((window_id, st))
    return kept


_HOLD_REASONS = {
    "BehaviorMode:hold": "behavior_mode_hold",
    "PresenceUncertain:hold": "presence_uncertain",
}


def _no_dispatch_reason(s, dispatch_prov, exec_result=None) -> str:
    """Why no command was sent for this window (codes of engines/reason_codes.py).

    The command filter only sees a missing target for the two holds below, and a
    startup suppression never reaches the dispatch: both are named here, so that
    diagnostics do not report them as a general block.  Diagnostics only."""
    filt = getattr(s, "exec_filter_result", None)
    if not getattr(s, "active_control_enabled", False):
        return "active_control_off"
    if filt is not None and not getattr(filt, "allowed", True):
        reason = getattr(filt, "blocked_reason", None) or "command_filter_suppressed"
        if reason == "no_target_position":
            return _HOLD_REASONS.get(getattr(s, "tier_decided_by", None), reason)
        return reason
    filter_reason = getattr(dispatch_prov, "dispatch_filter_reason", None)
    if not getattr(dispatch_prov, "dispatch_attempted", False):
        if filter_reason == "startup_grace_active":
            return "startup_grace"
        # A comfort item deferred by a safety cycle is not an ordinary no-op cycle.
        if getattr(exec_result, "reason", None) == "safety_preempted":
            return "safety_preempted"
        return "dispatch_not_required"
    return filter_reason or "not_recorded"


def _held_back_reason(plan_result) -> str | None:
    """Why nothing was sent although the command filter allowed it: the reason of the
    last checks right before the send.  None when something was sent or failed, or when
    the covers needed no command.  Diagnostics only."""
    if plan_result is None or plan_result.any_sent or plan_result.any_failed:
        return None
    return next(
        (r.reason for r in plan_result.results
         if r.status is ExecutionStatus.NOT_ATTEMPTED and r.reason
         and r.reason != "already_at_target" and not r.reason.startswith("no_movement")),
        None)


def _harmonized_filter_for_dispatch(exec_filter_result, harm, exec_cap):
    """Return the harmonization-adjusted CommandFilterResult to dispatch
    from, or the unmodified exec_filter_result when this window's target was
    not changed by harmonization. Pure — no side effects.

    Shared by the comfort pre-pass and the Pass-2 per-window loop so both
    compute the harmonized target from one place.
    """
    if harm.harmonized and exec_filter_result is not None and exec_cap is not None:
        # Convert back to internal so AssumedStateManager.update() receives
        # the correct position after dispatch.
        harm_internal = to_internal_position(
            harm.final_target_position_ha,  # type: ignore[arg-type]
            invert=exec_cap.invert_position,
        )
        return replace(
            exec_filter_result,
            target_position_ha=harm.final_target_position_ha,
            target_position_internal=harm_internal,
        )
    return exec_filter_result


_SHADE_STATES = frozenset({
    ShadingState.LIGHT_SHADE, ShadingState.NORMAL_SHADE, ShadingState.STRONG_SHADE,
})


class SmartShadingCoordinator(DataUpdateCoordinator[SmartShadingData]):
    """One coordinator per zone - see module docstring."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        windows: dict[str, WindowConfig] | None = None,
        zones: dict[str, ZoneConfig] | None = None,
        cover_groups: dict[str, CoverGroup] | None = None,
        global_defaults: GlobalDefaults | None = None,
        shade_position_defaults: ShadePositionDefaults | None = None,
        weather_entity_id: str | None = None,
        solar_radiation_sensor_id: str | None = None,
        outdoor_temperature_sensor_id: str | None = None,
        cloud_cover_sensor_id: str | None = None,
        wind_speed_sensor_id: str | None = None,
        wind_gust_sensor_id: str | None = None,
        rain_sensor_id: str | None = None,
        storm_protection_enabled: bool = True,
        wind_protection_enabled: bool | None = None,
        wind_threshold_ms: float = DEFAULT_WIND_THRESHOLD_MS,
        override_duration_min: int = 120,
        override_night_duration_min: int = 720,
        override_detection_tolerance: int = 10,
        override_release_strategy: OverrideReleaseStrategy = OverrideReleaseStrategy.LIFECYCLE,
        override_safety_timeout_enabled: bool = True,
        override_fixed_until: time | None = None,
        override_allow_comfort_actions: bool = False,
        override_allow_protection_actions: bool = False,
        lifecycle_config: NightDayLifecycleConfig | None = None,
        presence_entity_ids: list[str] | None = None,
        absence_delay_min: int = 30,
        presence_policy: PresencePolicy = PresencePolicy.ANY_HOME,
        indoor_temperature_sensor_ids: list[str] | None = None,
        comfort_config: ComfortConfig | None = None,
        global_serial_dispatch: GlobalSerialDispatch | None = None,
        cover_ownership: CoverOwnershipRegistry | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=DEFAULT_UPDATE_INTERVAL,
        )

        self.windows: dict[str, WindowConfig] = windows or {}
        self.zones: dict[str, ZoneConfig] = zones or {}
        self.cover_groups: dict[str, CoverGroup] = cover_groups or {}
        self.global_defaults: GlobalDefaults = global_defaults or GlobalDefaults()
        self.shade_position_defaults: ShadePositionDefaults = (
            shade_position_defaults or ShadePositionDefaults()
        )

        # Optional weather/solar sensors (2026-06-16 weather-input round).
        # All may be None - every read below tolerates that, plus a missing
        # or unavailable/unknown entity, without ever raising.
        self._weather_entity_id = weather_entity_id
        self._solar_radiation_sensor_id = solar_radiation_sensor_id
        self._outdoor_temperature_sensor_id = outdoor_temperature_sensor_id
        self._cloud_cover_sensor_id = cloud_cover_sensor_id
        self._wind_speed_sensor_id = wind_speed_sensor_id
        self._wind_gust_sensor_id = wind_gust_sensor_id
        self._rain_sensor_id = rain_sensor_id
        self._storm_protection_enabled = storm_protection_enabled
        # None = resolve per window from the hardware-type default (the same
        # table rain protection uses); an explicit bool overrides it for the
        # whole coordinator.  See _window_wind_enabled().
        self._wind_protection_enabled = wind_protection_enabled
        self._wind_threshold_ms = wind_threshold_ms
        # v1.1.3: daytime manual override now holds for a fixed duration
        # (default 120 min) instead of lasting until the next lifecycle
        # transition. Night override still holds until Morning — see the
        # scope computation at the OverrideDetector.tick() call site.
        # override_night_duration_min is a generous safety-net cap only
        # (the real night release is the Morning lifecycle transition via
        # lifecycle_should_break_override()), not a target duration.
        self._override_duration_min = override_duration_min
        self._override_night_duration_min = override_night_duration_min
        self._override_detection_tolerance = override_detection_tolerance
        # v1.2.0-beta.1, T10: release_strategy replaces T7's separate
        # duration_mode + break_on_lifecycle pair — LIFECYCLE reproduces the
        # T7 default (break_on_lifecycle=True) exactly. safety_timeout_enabled
        # controls whether override_duration_min/_night_duration_min above
        # also apply as a defensive maximum for LIFECYCLE / FIRST_COMFORT /
        # FIRST_PROTECTION / FIRST_ANY_DECISION / MANUAL — see
        # engines/override_release.py.
        self._override_release_strategy = override_release_strategy
        self._override_safety_timeout_enabled = override_safety_timeout_enabled
        self._override_fixed_until = override_fixed_until
        self._override_allow_comfort_actions = override_allow_comfort_actions
        self._override_allow_protection_actions = override_allow_protection_actions

        self.sun_engine = SunEngine()
        self.exposure_engine = ExposureEngine()
        self.weather_engine = WeatherEngine()

        # Capability Detection / Position Awareness (2026-06-16). Owned
        # here (not __init__.py) so SmartShadingRuntimeData can simply
        # reference coordinator.assumed_state_manager - same "coordinator
        # owns it, runtime_data just points at it" pattern already used
        # for windows/zones/cover_groups.
        self._capability_detector = CapabilityDetector()
        self._cover_capabilities: dict[str, CoverCapability] = {}
        self.assumed_state_manager = AssumedStateManager()

        self._current_states: dict[str, ShadingState] = {}
        self._override_detector = OverrideDetector()

        # Phase 9C/9D: learning collection + persistence.
        # LearningStore capacities are persistence-aligned (not the smaller defaults)
        # so the ring buffers can hold the full retention window between restarts.
        self._learning_store = LearningStore(
            transitions_capacity=5000,
            overrides_capacity=1000,
            snapshots_capacity=2000,
            outcomes_capacity=5000,
        )
        # Phase 9D: persistence adapter — wraps hass.storage.Store.
        # HA import deferred inside LearningPersistenceAdapter.__init__; safe here.
        self._learning_persistence = LearningPersistenceAdapter(
            hass, LearningPersistenceConfig(), config_entry.entry_id
        )
        self._learning_restored: bool = False
        # Forecast Learning Store reference — injected via set_forecast_store()
        # after the coordinator is constructed (the store is set up separately in
        # async_setup_entry and passed in before the first refresh cycle).
        # None = no forecast data available; modifier computation is skipped.
        self._forecast_learning_store: object | None = None
        # Timestamp of the last periodic learning persistence save.
        # None until the first save occurs.  Used for the elapsed-time check:
        # SmartShading persists pending learning changes at least hourly and
        # on important learning events (override signals, outcome resolution).
        self._persistence_last_save_at: datetime | None = None
        # Set True on important learning events (override signals, outcome resolution)
        # so a save is triggered at the end of that cycle instead of waiting for
        # the next hourly interval.
        # P10: dirty-generation counter (not a single bool) so a save can only
        # clear exactly the generation it snapshotted — mutations during an active
        # save remain dirty for the next save.  _learning_dirty is a read-only
        # property derived from these.
        self._dirty_generation: int = 0
        self._saved_generation: int = 0
        self._save_failures: int = 0
        self._restore_failures: int = 0
        # Optional thermal-finalization failures (best-effort learning step).
        # Counter + privacy-safe reason (exception class name only — never the
        # message/traceback) so a silent finalize failure is observable in
        # diagnostics without leaking internals or crashing the cycle.
        self._thermal_finalize_failures: int = 0
        self._thermal_finalize_last_reason: str | None = None
        # P10: structured, privacy-safe per-section restore reason counters.
        self._restore_diagnostics: dict = {}
        self._save_lock = asyncio.Lock()
        # P10 completion: coalescing near-immediate save scheduler handle.
        self._pending_save_unsub = None
        # R2 (Beta-2 corrective phase): handle to the fired callback's OWN
        # in-flight Task, valid for the callback's entire execution (not just
        # while merely scheduled) -- see _on_important_save_due().
        self._pending_save_task: asyncio.Task | None = None
        # P10: once unloading, no NEW important-save callbacks are scheduled.
        # T17: also gates _create_tracked_background_task() below — once set,
        # no new event-triggered refresh task (presence/contact/lifecycle
        # boundary) is created, closing the same "new work after shutdown
        # started" gap for those tasks that it already closed for saves.
        self._unloading: bool = False
        # T17: event-triggered background refresh tasks (presence/contact/
        # lifecycle-boundary), tracked per-coordinator-instance so they are
        # inherently entry-isolated (each zone entry owns exactly one
        # coordinator). Populated by _create_tracked_background_task(),
        # drained by async_shutdown() so an in-flight refresh cannot keep
        # running concurrently with our own unload teardown/flush — see
        # async_shutdown() docstring for the race this closes.
        self._background_tasks: set[asyncio.Task] = set()
        # P11: ephemeral (RAM-only, never persisted) dispatch-trace ring per zone +
        # small incremental per-cover state for retarget diagnostics.  Read-only.
        self._dispatch_trace: dict[str, deque] = {}
        self._cover_dispatch_state: dict[str, dict] = {}
        # P11 Increment 2: ephemeral (RAM-only) decision-trace ring per zone.
        self._decision_trace: dict[str, deque] = {}
        # P4c: persisted support critical events + daily research accumulation buckets.
        self._support_critical_events: list = []
        self._research_daily_buckets: dict = {}
        # Step 6: per-window, per-intensity learned target position adapter.
        self._target_position_adapter = TargetPositionAdapter()
        # Entity id -> registry id of the covers (see _cover_registry_id).
        self._cover_registry_ids: dict[str, str] = {}
        # Phase 9F4b-3: pending outcome queue.  P2: now persisted (restart-safe)
        # with an interruption gate applied on restore.
        self._pending_outcomes = PendingOutcomeQueue()
        # P2 Decision Provenance — per-window last persisted decision summary
        # (materiality dedup), config-fingerprint generation tracker, and a
        # monotonic per-cycle counter for grouping windows decided together.
        self._last_decision_summaries: dict[str, object] = {}
        self._config_generation_tracker = ConfigGenerationTracker()
        self._cycle_counter: int = 0
        # P2.6 — (window_id, decision_timestamp) keys of pending observations that
        # survived a restart with an interruption; their resolved outcome is
        # downgraded to interrupted_partial (never complete).
        self._interrupted_decision_keys: set[tuple[str, datetime]] = set()
        # P3 — deterministic movement counters per active observation window and a
        # rolling comfort-target history (HA) for oscillation detection.
        self._movement_acc: dict[str, dict] = {}
        self._recent_comfort_targets: dict[str, list[int]] = {}
        # P4 — per-zone thermal response model + bounded observations + open
        # observation accumulator + sparse sample buffer.  Keyed by zone_id
        # (== this entry's single zone).  Nothing is shared between config entries.
        self._thermal_models: dict[str, ThermalResponseModel] = {}
        self._thermal_observations: dict[str, list[ThermalResponseObservation]] = {}
        self._thermal_open: dict[str, dict] = {}          # zone_id → open observation context
        self._thermal_prev_zone_temp: dict[str, float] = {}
        self._thermal_sampled_cycle: dict[str, int] = {}  # sample once per zone per cycle
        self._thermal_last_obs_cycle: dict[str, int] = {} # multi-window dedupe per cycle
        # P5 — per-window relative contribution models + bounded evidence (per
        # window).  Keyed by window_id; each config entry (= zone) is independent.
        self._contribution_models: dict[str, WindowContributionModel] = {}
        self._contribution_evidence: dict[str, list[WindowContributionEvidence]] = {}
        # P6 — shadow proposals (analysis only; never applied).  Active proposals
        # keyed by (window_id, intensity, context_family); bounded terminal history.
        self._shadow_active: dict[tuple, object] = {}
        self._shadow_history: list[object] = []
        # P10: compact, restart-safe shadow provenance tombstones (no full time
        # series) keyed by (kind, shadow_id); bounded by age + count, referenced
        # ones protected from pruning.  Restore never creates runtime authority.
        self._shadow_tombstones: dict[tuple, ShadowTombstone] = {}
        # P7 — bounded experiments.  At most ONE active experiment per zone.
        self._experiments_active: dict[str, BoundedExperiment] = {}   # zone_id → experiment
        self._experiment_history: list[BoundedExperiment] = []
        self._experiment_zone_last_activation: dict[str, datetime] = {}
        # Per-cycle injection context (window_id → dict), reset each cycle.
        self._cycle_experiment: dict[str, dict] = {}
        # P8 — persistent target adoptions.  At most ONE active adoption per
        # (window_id, intensity_level); bounded terminal history.
        self._adoptions_active: dict[tuple, PersistentTargetAdoption] = {}
        self._adoption_history: list[PersistentTargetAdoption] = []
        # Per-cycle record of which adoptions were applied (window → {intensity:
        # (adoption_id, control_applied)}), used by monitoring + provenance.
        self._cycle_adoption_applied: dict[str, dict] = {}
        # P9A — per-cycle solar-threshold resolution, tier-order projection and
        # strategy candidate, for provenance + diagnostics (observe/recommend).
        self._cycle_solar_resolution: dict[str, object] = {}
        # P11.3 closure: read-only per-window solar-transformation + entry-threshold
        # provenance snapshot (already-computed values; one entry per window).
        self._cycle_solar_provenance: dict[str, dict] = {}
        # This cycle's house-wide forecast strategy modifier (read-only diagnostics).
        self._cycle_forecast_modifier: object | None = None
        self._cycle_tier_order: dict[str, object] = {}
        self._strategy_candidates: dict[str, object] = {}
        # P9A — latest thermal-insufficiency cause per window (diagnostics only).
        self._last_thermal_cause: dict[str, tuple] = {}
        # P10 — permanent bounded consumed-experiment ledger (position + strategy).
        self._consumed_ledger = ConsumedExperimentLedger()
        # P10 acceptance fix: per-namespace ledger integrity (fail-closed).  An
        # unsafe namespace blocks new + suspends restored adaptive authority for
        # that namespace; consumed evidence is never released by corruption.
        self._ledger_integrity = LedgerIntegrity()
        # Per-window override state from the previous cycle — used to detect
        # natural expiry ("expired") and renewal ("renewed") events.
        self._prev_overrides: dict[str, object] = {}
        # T10.1: window_id -> release reason for an override cleared OUTSIDE
        # the normal per-cycle loop (async_clear_manual_override(), called
        # on-demand from a service). Consumed by the very next cycle so its
        # manual_override_release_reason diagnostic and Learning record show
        # the real cause instead of being misattributed as a natural
        # "timeout" — see the per-window loop below, right after
        # self._override_detector.get().
        self._explicit_override_clear_reasons: dict[str, str] = {}
        # Per-window cycle counter for periodic snapshot scheduling.
        self._snapshot_counters: dict[str, int] = {}
        self.guard = StateGuard(
            StateGuardConfig(
                minimum_state_duration=dict(_DEFAULT_MINIMUM_STATE_DURATION),
                hysteresis=dict(HYSTERESIS_THRESHOLDS),
            )
        )
        self._tier_orchestrator = TierOrchestrator()

        # Comfort Engine (2026-06-17). Both fields are optional - old
        # ConfigEntries without comfort keys get the documented defaults,
        # same backward-compatibility pattern as the weather inputs above.
        self._indoor_temperature_sensor_ids: list[str] = indoor_temperature_sensor_ids or []
        self._comfort_config: ComfortConfig = comfort_config or ComfortConfig()

        # Lifecycle Engine (2026-06-16). `lifecycle_config`/`presence_entity_ids`
        # are not collected by the Config Flow yet (deferred, see final
        # report) - sensible hardcoded defaults for now, same approach
        # already used for ShadePositionDefaults.
        self.lifecycle_engine = LifecycleEngine()
        self._lifecycle_config: NightDayLifecycleConfig = lifecycle_config or NightDayLifecycleConfig(
            id="default"
        )
        self._lifecycle_state: LifecycleState = LifecycleState.DAY
        self._presence_entity_ids: list[str] = presence_entity_ids or []
        self._absence_delay_min: int = absence_delay_min
        # Presence evaluation policy (v1.2.0-beta.1, T5): governs ONLY how
        # _read_presence() aggregates presence_entity_ids into one boolean
        # for the debouncer below — PresenceDebouncer itself stays
        # policy-unaware, doing time-based debouncing only (see
        # engines/presence_engine.py module docstring for the separation).
        self._presence_policy: PresencePolicy = presence_policy
        self._presence_debouncer = PresenceDebouncer()
        # Latest cycle's presence reading.  Diagnostics, plus ONE decision
        # input: the F29 absence-release exception needs a definitive PRESENT
        # (see the should_delay_fallback_open call).  Everything else is driven
        # by _read_presence()'s return value and the debouncer's own state.
        self._cycle_presence_reading: PresenceReading | None = None
        self._cycle_absence_active: bool | None = None
        # Per presence entity the last readable answer since the start: "home" or
        # "away" ("indeterminate": an absence was confirmed without one).  Runtime
        # only; see _away_person_unreadable().
        self._last_known_presence: dict[str, str] = {}
        # True while an absence that was in force has not been settled by a
        # definitive presence reading.  Armed by a restore that brought back at
        # least one window in ABSENCE_CLOSED, and by every cycle in which the
        # absence is confirmed (the debouncer delay has passed).  A definitive
        # reading settles it (AWAY: the runtime-only debouncer continues the
        # absence instead of starting its activation delay over, and a still
        # confirmed absence arms it again; HOME: the absence is over).
        # Persisted as one boolean in the learning snapshot (see
        # _build_save_kwargs) and restored only while presence is configured, so
        # a restart - also one during the night, when no window stands in
        # ABSENCE_CLOSED - does not forget it.  Only a definitive reading
        # settles it; there is no timeout.
        self._absence_resume_pending: bool = False
        # Unsubscribe callbacks for presence state change listeners.
        # Populated by async_setup_presence_listeners(); cleared by teardown.
        self._unsub_presence_listeners: list[Callable[[], None]] = []
        # Unsubscribe callbacks for window-contact state change listeners.
        # Populated by async_setup_contact_listeners(); cleared by teardown.
        self._unsub_contact_listeners: list[Callable[[], None]] = []
        # Rain-sensor state listener (single subscription) and the normalized
        # rain status the last coordinator cycle evaluated.
        self._unsub_rain_listener: Callable[[], None] | None = None
        self._last_rain_status: _RainStatus | None = None
        # Wind / storm listener (A3): one subscription over every entity that
        # feeds the wind reading, the band the last evaluation saw, and counters
        # for diagnostics.
        self._unsub_wind_listener: Callable[[], None] | None = None
        # Cover ownership (A4): which of this coordinator's windows may command
        # which cover.  None (stub/unit setups) means every cover is active.
        self._cover_ownership: CoverOwnershipRegistry | None = cover_ownership
        self._unsub_ownership_listener: Callable[[], None] | None = None
        # A5: covers whose completion wait timed out (monotonic time of the timeout).
        # Their feedback is not trusted for _COMPLETION_DOWNGRADE_S; the travel-time
        # estimate is used instead, so a cover that never reports back cannot block
        # every later sequence.
        self._completion_downgraded: dict[str, float] = {}
        # A6: where a silent cover stood when it was last commanded (HA position).
        # A cover that is still there did not answer; that is not a manual move.
        self._silent_cover_baseline: dict[str, int] = {}
        # Own commands whose travel may not be reported yet, per observed cover
        # (normalized id): (position before, commanded target, both internal; monotonic
        # end of the bounded window).  Instance state: gone with unload/reload.
        self._own_motion: dict[str, tuple[int, int, float]] = {}
        #: Start and target of the absence move a cover was called back from, while the
        #: newer entry in _own_motion lasts.
        self._own_motion_turned: dict[str, tuple[int, int]] = {}
        # Last command sent per cover, and per cover whose last command failed after it was
        # sent: (position before, target, both internal; monotonic end of the time in which
        # it may drive all the same).  Both by normalized id, gone with unload/reload.
        self._sent_commands: dict[str, _SentCommand] = {}
        self._failed_commands: dict[str, tuple[int, int, float]] = {}
        # Covers (normalized id) recognised as stopped on the way to our own target, other
        # than the window's first cover (that one is the window override's business).
        # Instance state like the override: gone with unload/reload.
        self._cover_stop_holds: dict[str, _CoverStopHold] = {}
        # Where a cover stood in the live reading taken right before its command (consumed
        # when the sent command is recorded above).
        self._send_start_internal: dict[str, int] = {}
        self._completion_recovery_stats: dict[str, int] = {"downgraded": 0, "recovered": 0, "retried": 0}
        # A6: update cycles currently running (so unload can wait for them) and
        # the lifecycle counters surfaced in the diagnostics.
        self._active_cycle_tasks: set[asyncio.Task] = set()
        # A6: the release holds survive a restart (see engines/safety_hold_persistence).
        self._safety_hold_store = _SafetyHoldStore(hass, config_entry.entry_id if config_entry is not None else "none")
        self._safety_holds_restored = False
        self._safety_hold_signature: str | None = None
        self._safety_hold_stats: dict[str, Any] = {"payload_found": False, "restored": 0, "saves": 0}
        # A6: how re-evaluations were requested.  "immediate" = evaluated now
        # (a rise into Safety or into a protective lock), "debounced" = through
        # the coordinator's debouncer, "coalesced" = an immediate request that
        # joined the immediate refresh already running (one follow-up run).
        self._refresh_stats: dict[str, Any] = {
            "immediate": 0, "debounced": 0, "coalesced": 0, "last_immediate_trigger": None,
        }
        self._urgent_refresh_task: asyncio.Task | None = None
        self._urgent_refresh_pending = False
        self._lifecycle_stats: dict[str, Any] = {
            "shutdowns": 0,
            "cycles_waited": 0,
            "cycles_hard_cancelled": 0,
            "dispatches_blocked_unloading": 0,
            "last_shutdown_reason": None,
        }
        self._ownership_stats: dict[str, Any] = {
            "plan_invalidations": 0, "last_generation": None, "commands_blocked": 0,
        }
        self._last_wind_band: WindBand | None = None
        self._last_wind_crossed = 0  # distinct window thresholds the wind is at or above
        self._last_wind_effective_ms: float | None = None
        self._last_wind_sources: dict[str, str] = {}
        # In memory only: since when no wind source has delivered a usable value.
        self._wind_lost_since: datetime | None = None
        self._wind_visibility_failing = False
        self._no_position_issue = NoPositionCommandIssue(config_entry.entry_id)
        # In memory only: since when an unusable dedicated wind sensor has mattered.
        self._wind_degraded_since: datetime | None = None
        self._wind_degraded_failing = False
        # In memory only: the dismissed warning was already made visible again
        # during this incident (an escalation resurfaces it at most once).
        self._wind_degraded_escalated = False
        self._wind_listener_stats: dict[str, Any] = {
            "events": 0, "band_changes": 0, "refreshes_requested": 0,
            "plan_invalidations": 0, "last_band": None, "last_trigger": None,
        }
        # sun.sun state listener (single subscription) and whether the last
        # coordinator cycle had usable sun data.  A change of usability is what
        # the listener turns into an immediate re-evaluation (A1).
        self._unsub_sun_listener: Callable[[], None] | None = None
        self._last_sun_usable: bool | None = None
        # Single point-in-time timer for the next lifecycle boundary with a known time
        # (night start / morning release, by fixed time or sun event).  Managed by the lifecycle-boundary
        # scheduler so those time-based moves fire promptly, not at the next
        # periodic cycle.  Diagnostic fields record the scheduled/last boundary.
        self._unsub_lifecycle_boundary: Callable[[], None] | None = None
        self._lifecycle_boundary_timer_on = False
        # DT-2: one point-in-time timer for the absence activation deadline
        # (``absent_since + absence_delay_min``).  It only asks for an evaluation
        # at that moment; the decision and every command stay in the normal cycle.
        self._unsub_absence_deadline: Callable[[], None] | None = None
        self._absence_deadline_utc: datetime | None = None
        self._absence_deadline_stats: dict[str, Any] = {
            "armed": 0, "cancelled": 0, "fired": 0,
            "last_armed_utc": None, "last_cancelled_utc": None, "last_fired_utc": None,
        }
        self._next_lifecycle_boundary_utc: datetime | None = None
        self._next_lifecycle_boundary_reason: str | None = None
        self._last_lifecycle_boundary_refresh_utc: datetime | None = None
        # Presence dispatch generation (v1.0.4 stale-intent guard).
        # Incremented by each _on_presence_change callback; checked inside the
        # dispatch lock to cancel non-safety intents computed before a newer
        # presence event invalidated the batch.
        # T15: NOT the same counter as self._config_generation_tracker (a
        # separate, persisted, per-window fingerprint-based counter that
        # gates thermal/contribution/adoption invalidation). This one is a
        # plain runtime-only int, reset to 0 on every restart/reload, used
        # only by the two dispatch-time staleness checks in the Pass-2 loop.
        self._dispatch_generation: int = 0
        # Covers an absence was in force for that have not been sent anywhere since.
        self._absence_release_covers: set[str] = set()
        # Cover -> position (HA) its running protection was last sent to.
        self._protection_sent: dict[str, int | None] = {}
        # T22 Phase 4b: cancellation signal for the currently-running
        # DispatchPlanExecutor comfort dispatch (if any). Set on coordinator
        # unload so an in-flight executor stops promptly instead of racing
        # shutdown. Recreated fresh at the start of each pre-pass call — a
        # stale set Event from a finished plan is never reused for the next
        # one. Cross-cycle safety-preemption (a concurrently-running
        # coordinator cycle's safety dispatch interrupting THIS cycle's
        # comfort completion wait) is a known, not-yet-wired limitation of
        # Phase 4b — see the Phase 4b closing report.
        self._active_dispatch_cancellation: asyncio.Event | None = None
        # T22 Phase 5b: the currently-running comfort DispatchPlanExecutor
        # task (see _run_comfort_dispatch_for_cycle()). At most one may be
        # active per coordinator; a new cycle
        # signals + awaits this one before starting its own.
        self._active_comfort_dispatch_task: asyncio.Task | None = None
        # T22 Phase 4b: per-cycle throttle-timing diagnostics for comfort
        # items dispatched via the new DispatchPlanExecutor pre-pass, keyed
        # by cover_entity_id — consumed once by the main loop's
        # _dispatch_context() call for that cycle, then overwritten next
        # cycle.
        self._last_sequential_throttle_by_entity: dict[str, dict] = {}
        # Completion reason of the last comfort plan (package/group level):
        # executor status, abort reason and per-item status/reason counts.
        self._last_plan_completion: dict = {}
        # Zone-package coordination (the one gate lives in GlobalSerialDispatch):
        # none | waiting | active.  Counts and primitive facts only.
        self._package_state: str = "none"
        self._package_stats: dict = {
            "granted": 0, "aborted": 0, "superseded": 0, "withdrawn": 0,
            "refused_after_grant": 0, "normal_bypass_refused": 0,
        }
        self._last_package: dict = {}
        # Learning Loop Closure (9F15): per-window AdaptiveProfile cache.
        # Updated each sun-path cycle; carries the last computed profile for
        # windows that hit the no-sun path.
        self._adaptive_profiles: dict[str, AdaptiveProfile] = {}
        # Adaptation Application (9F17): per-window AdaptationTrace cache.
        # Populated in the sun path alongside the WDI adaptation call.
        self._adaptation_traces: dict[str, AdaptationTrace] = {}
        # Startup Grace Period (9G5): suppress dispatch for the first
        # STARTUP_GRACE_CYCLES cycles after HA restart.  Prevents unexpected
        # cover movement while entity states hydrate.  Safety is exempt.
        self._startup_cycles_remaining: int = STARTUP_GRACE_CYCLES
        # Cleared for good by the first solar sensor value or after
        # SOLAR_SENSOR_STARTUP_WAIT_S (see _update_solar_sensor_startup_wait).
        self._solar_first_value_pending: bool = True
        self._solar_wait_started_mono: float = _monotonic()
        # Sensor listener and time limit that end that wait with an evaluation.
        self._unsub_solar_sensor_wait: list[Callable[[], None]] = []
        # Per-window previous-cycle observed position (internal convention).
        # Used by the override-tick own-command guard when _last_commanded=None:
        # comparing observed against the PREVIOUS cycle's observed position
        # detects real user movement (delta > 0) without falsely triggering
        # on a cover that is legitimately at a non-target position at restart.
        self._prev_observed_internal: dict[str, int | None] = {}
        # Per window: the position its observed cover last stood still at (internal),
        # the override reference of _OVERRIDE_DETECTING_HOLDS.  A position read in the
        # middle of a travel is no reference: the travel may be our own.
        self._last_still_internal: dict[str, int] = {}
        # Serial dispatch (Step 10): shared asyncio.Lock + throttle across ALL
        # zone coordinators so cover commands from different zones are serialised.
        # When a GlobalSerialDispatch is provided (normal production path via
        # hass.data[DOMAIN]), we use its shared lock and throttle.  If None
        # (test fallback), we create a per-coordinator lock + throttle — still
        # sequential within this zone, but not across zones.
        if global_serial_dispatch is not None:
            self._serial_dispatch: GlobalSerialDispatch = global_serial_dispatch
        else:
            self._serial_dispatch = GlobalSerialDispatch()

        # Keep a reference to the (now-deprecated) per-coordinator throttle name
        # so that callers/tests that reference _global_dispatch_throttle still
        # resolve to the throttle object inside the serial dispatch.
        self._global_dispatch_throttle = self._serial_dispatch

        # Zone control overrides (Step 9G11): zone switch entities write here;
        # effective_zone_execution() reads them with fallback to zone.execution.
        # Populated from config_entry.options["zone_controls"] so values survive restart.
        self._zone_execution_overrides: dict[str, ZoneExecutionConfig] = {}

        # Wind/Storm release-hysteresis holds (Part 3 — Wind Debounce).
        # After the safety evaluator fires, the latch persists for _*_HOLD_S
        # seconds even if wind drops between scan cycles.  Per-window because
        # wind thresholds can differ (though in practice they share one sensor).
        self._wind_holds: dict[str, _SafetyHold] = {}
        self._storm_holds: dict[str, _SafetyHold] = {}
        self._rain_holds: dict[str, _SafetyHold] = {}
        # Heat protection release hysteresis (v1.2.0-beta.1, T9): per-window
        # "was heat needed on the prior cycle" latch — see
        # engines/heat_hysteresis.py. In-memory only, like the holds above;
        # resets to False (not active) on HA restart/reload, same limitation
        # as the wind/storm/rain holds.
        self._heat_active: dict[str, bool] = {}
        self._night_contact_holds: dict[str, _NightContactHold] = {}
        # Comfort Movement Stability Hold (v1.1.1): per-window tracker of the
        # last confirmed dispatch, used to throttle rapid comfort-tier
        # (Solar/Heat/Glare) re-targets. See engines/comfort_movement_hold.py.
        self._comfort_movement_holds: dict[str, _ComfortMovementHold] = {}
        # Per normalized cover id: the last command sent to this cover in a cycle in
        # which the command to another cover of its window failed.  Such a cycle does
        # not start the window-wide hold and cooldown (they would also stop the failed
        # cover), so they are kept for the covers that did get their command.
        self._cover_movement_holds: dict[str, _ComfortMovementHold] = {}
        # B3-010 Morning occurrence tracking: per-window pending/dispatched/
        # superseded/invalidated status for the current-day MORNING
        # occurrence (see engines/morning_reconciliation.py). RAM-only for
        # THIS process -- self._morning_last_processed (below) is the
        # persisted cross-restart/-reload marker that resolves the
        # ambiguity a bare in-memory dict cannot: "was today's Morning
        # already fachlich handled before this process started". See
        # engines/lifecycle_engine.py's is_morning_trigger_due() for the
        # trigger-due determination reused by the missed-event check below.
        self._morning_reconciliation: dict[str, MorningOccurrence] = {}
        # R12: per-window "have we already performed the missed-Morning-
        # event check this coordinator-instance lifetime" marker -- a
        # dedicated, honestly-named flag, NOT a reuse of
        # _startup_cycles_remaining (which carries no fachlich meaning
        # about Morning). Checked and set exactly once per window per
        # instance, regardless of outcome.
        self._morning_missed_event_checked: set[str] = set()
        # R12: the minimal persisted marker -- window_id -> the last LOCAL
        # date this window's Morning occurrence reached a terminal state
        # (dispatched/superseded/invalidated). Restored from the learning
        # snapshot in _restore_learning_snapshot() below (robust to
        # missing/old/corrupted entries -- see that method). Written ONLY
        # via _set_morning_occurrence() (single write-path). Deliberately
        # NOT a stored travel target, NOT per-cover state, NOT a resumed
        # runtime authority -- purely "was today already handled, yes/no"
        # per window, so a reload/restart never creates a second Morning
        # authority for a day already resolved, while a marker from a
        # PRIOR day never blocks today's real, freshly-evaluated Morning.
        self._morning_last_processed: dict[str, date] = {}
        # Local date of the last morning this run has seen (see _morning_done).
        self._morning_seen_on: date | None = None
        # R14 item 2: the minimal additional persisted marker
        # missed_transition_proven needs -- window_id -> the last LOCAL
        # date this window was genuinely observed in LifecycleState.NIGHT
        # (written every cycle self._lifecycle_state is NIGHT, for every
        # window not excluded from lifecycle control -- see the per-window
        # write site, mirroring _morning_last_processed's own persistence
        # pattern exactly: same restore-filtered-to-today logic, same
        # additive LearningPersistenceAdapter payload). This is the real,
        # minimal fachlich evidence a missed-Morning catch-up requires
        # beyond "the trigger time has passed" (is_morning_trigger_due()
        # alone): proof THIS window's own Night phase genuinely happened
        # TODAY, not merely that today's clock already passed the
        # configured trigger. A fresh install, a newly added window, or a
        # window newly switched into lifecycle control today has NO entry
        # here for today -- and therefore gets no blind catch-up, even
        # though the trigger time may already be due (see
        # is_missed_transition_proven() usage in the missed-event check
        # below).
        self._night_last_started: dict[str, date] = {}

        _zone_controls_raw = config_entry.options.get("zone_controls", {})
        # Defensive: a corrupted/old options blob may store None or a non-dict
        # here (or per-zone non-dict entries).  Never crash setup on stored
        # data — fall back to the safe defaults (observation on, control off).
        if isinstance(_zone_controls_raw, dict):
            for _zone_id, _ctrl in _zone_controls_raw.items():
                if not isinstance(_ctrl, dict):
                    continue
                self._zone_execution_overrides[_zone_id] = ZoneExecutionConfig(
                    # Two-control UX: learning_enabled is the merged learning
                    # master.  Tolerate a legacy observation_enabled key.
                    learning_enabled=_ctrl.get(
                        "learning_enabled", _ctrl.get("observation_enabled", True)),
                    active_control_enabled=_ctrl.get("active_control_enabled", False),
                )

    @property
    def _debug_logging_enabled(self) -> bool:
        """Return True when this module's logger emits DEBUG records.

        The verbose per-cycle diagnostics follow the standard Home Assistant logger
        configuration (``logger:`` in configuration.yaml or the ``logger.set_level``
        action for ``custom_components.smartshading``); there is no separate
        integration switch.  The check only avoids building debug payloads that
        would be discarded.
        """
        return _LOGGER.isEnabledFor(logging.DEBUG)

    @property
    def learning_store(self) -> LearningStore:
        """Public read access to the in-memory LearningStore for this zone entry.

        Used by the global learning export (button entity) to collect per-entry
        data without accessing private attributes.
        """
        return self._learning_store

    @property
    def target_position_adapter(self) -> TargetPositionAdapter:
        """Public read access to the TargetPositionAdapter for this zone entry.

        Used by the recommendation sensor for diagnostic attributes and by
        the global learning export for aggregate target adaptation summaries.
        """
        return self._target_position_adapter

    def set_forecast_store(self, store: object) -> None:
        """Inject the ForecastLearningStore after coordinator construction.

        Called by async_setup_entry after the store is restored from
        persistence.  Must be called before async_config_entry_first_refresh()
        to make the forecast modifier available on the first update cycle.
        """
        self._forecast_learning_store = store

    @property
    def _learning_dirty(self) -> bool:
        """True when in-memory learning data has unsaved changes (P10 dirty-gen)."""
        return self._dirty_generation != self._saved_generation

    def _mark_learning_dirty(self) -> None:
        """Record an unsaved learning change (P10: monotonic dirty generation)."""
        self._dirty_generation += 1

    def _build_save_kwargs(self) -> dict:
        """THE single authoritative complete learning snapshot used by EVERY save
        path (periodic, important-event, reload/unload/shutdown flush).  No save
        path may omit a section — this prevents the P0 flush data-loss where empty
        defaults overwrote populated P3–P9B sections.

        Built synchronously (no await) so the snapshot is a consistent reference
        graph; the actual I/O happens afterwards under the save lock."""
        return {
            "target_adapter": self._target_position_adapter,
            "pending_outcomes": self._pending_outcomes.all_pending(),
            "config_generations": self._config_generation_tracker.to_storage_dict(),
            "thermal_models": self._thermal_models_storage(),
            "thermal_observations": self._thermal_observations_storage(),
            "window_contribution_models": self._contribution_models_storage(),
            "window_contribution_evidence": self._contribution_evidence_storage(),
            "shadow_proposals": self._shadow_proposals_storage(),
            "bounded_experiments": self._experiments_storage(),
            "persistent_adoptions": self._adoptions_storage(),
            "consumed_experiment_ledger": self._consumed_ledger.to_dict(),
            "shadow_tombstones": [t.to_dict() for t in self._shadow_tombstones.values()],
            # Restart-safe active manual overrides (so a manual movement is not
            # re-asserted after restart/reload).  Bounded by per-override expiry.
            "active_overrides": self._override_detector.active_overrides_snapshot(
                dt_util.utcnow()),
            # Restart-safe stop holds of a group's further covers (bounded by expiry).
            "cover_stop_holds": self._cover_stop_holds_snapshot(dt_util.utcnow()),
            # Restart-safe per-window shading state — see restore site for why
            # (absence-release recovery after HA restart/reload).
            "current_states": {
                wid: st for wid, st in self._current_states.items() if wid in self.windows
            },
            # T16: restart-safe AssumedStateManager records — see restore
            # site for why (confidence/uncertainty/drift continuity across
            # restart/reload for covers without reliable position feedback).
            "assumed_state": {
                cid: self.assumed_state_manager.export_for_restore(cid)
                for cid in self.assumed_state_manager.known_cover_ids()
            },
            "config_snapshot": self._build_config_snapshot(),
            "owner_zone_id": next(iter(self.zones.keys()), None),
            "support_critical_events": list(self._support_critical_events),
            "research_daily_buckets": dict(self._research_daily_buckets),
            # B3-010 R12: minimal restart/reload-safe Morning marker --
            # window_id -> ISO date string of the last local date that
            # window's Morning occurrence reached a terminal state. See
            # self._morning_last_processed's own docstring in __init__.
            "morning_last_processed": {
                wid: d.isoformat() for wid, d in self._morning_last_processed.items()
                if wid in self.windows
            },
            # R14 item 2: the minimal additional evidence marker
            # missed_transition_proven needs -- see self._night_last_started's
            # own docstring in __init__.
            "night_last_started": {
                wid: d.isoformat() for wid, d in self._night_last_started.items()
                if wid in self.windows
            },
            # An absence in force that no definitive presence reading has settled
            # yet.  The per-window state cannot carry it through the night (the
            # night replaces ABSENCE_CLOSED), and the debouncer is runtime-only,
            # so without this a restart overnight forgets the absence.
            "absence_resume_pending": self._absence_resume_pending,
        }

    def _build_config_snapshot(self) -> dict:
        """P10: normalised config snapshot (stable internal window/zone ids only,
        never display names).  Persisted with the learning store so the next
        restore can diff previous vs current config and route real changes through
        the typed invalidation matrix — not a bare config_generation bump."""
        zone_indoor = sorted(self._indoor_temperature_sensor_ids)
        zones = {
            zid: {
                "indoor": list(zone_indoor),
                "solar": self._solar_radiation_sensor_id,
                "forecast": self._weather_entity_id,
            }
            for zid in self.zones
        }
        windows = {}
        for wid, w in self.windows.items():
            group = self.cover_groups.get(getattr(w, "cover_group_id", None))
            cover_ids = sorted(group.cover_ids) if group is not None else []
            windows[wid] = {
                "zone_id": getattr(w, "zone_id", ""),
                "azimuth": getattr(w, "azimuth", None),
                "sun_sector": [
                    getattr(w, "manual_sun_sector_start_deg", None),
                    getattr(w, "manual_sun_sector_end_deg", None),
                ],
                "obstruction": repr(getattr(w, "obstruction_zones", []) or []),
                "cover_group": getattr(w, "cover_group_id", None),
                "cover_ids": cover_ids,
                "cover_registry_ids": sorted(map(self._cover_registry_id, cover_ids)),
                "positions": [
                    getattr(w, "light_shade_position", None),
                    getattr(w, "normal_shade_position", None),
                    getattr(w, "strong_shade_position", None),
                ],
                "behavior_mode": str(getattr(w, "behavior_mode", None)),
                "feedback_capable": getattr(w, "reliable_feedback_capable", None),
            }
        return {"zones": zones, "windows": windows}

    def _cover_registry_id(self, cover_id: str) -> str:
        """The registry id of a cover, its entity id when it is not registered.

        Kept once found: after a rename the last save still uses the old entity id,
        which the registry no longer knows."""
        known = self._cover_registry_ids.get(cover_id)
        if known is None:
            registry = er.async_get(self.hass)
            entry = registry.async_get(cover_id) if registry is not None else None
            if entry is None:
                return cover_id
            known = self._cover_registry_ids[cover_id] = entry.id
        return known

    async def _save_learning_snapshot(self, now: datetime) -> bool:
        """Serialize+persist the COMPLETE snapshot under the save lock.

        Captures the dirty generation BEFORE building the snapshot; on success
        advances saved_generation to exactly that captured value so any mutation
        that happened during the save stays dirty.  A failed save never advances
        saved_generation (dirty is preserved).  Returns True on success."""
        async with self._save_lock:
            captured_gen = self._dirty_generation
            windows = set(self.windows.keys())
            # P10: bound the tombstone collection (referenced ones protected) just
            # before snapshotting so the serialized set is always within caps.
            self._prune_shadow_tombstones(now)
            kwargs = self._build_save_kwargs()
            ok = await self._learning_persistence.async_save(
                self._learning_store, windows, now, **kwargs)
            if not ok:
                self._save_failures += 1
                _LOGGER.warning("Learning: snapshot save failed (dirty preserved)")
                return False
            self._persistence_last_save_at = now
            # Only the captured generation is confirmed saved; mutations during the
            # save (higher dirty_generation) remain dirty for the next save.
            if self._saved_generation < captured_gen:
                self._saved_generation = captured_gen
            return True

    def _retain_terminal_history(self, history: list, *, max_count: int = 200,
                                 age_days: int = 365) -> list:
        """P10 retention for terminal history lists: drop records older than
        age_days (by updated_at/created_at), keep the newest max_count.  Active
        records are NOT stored here (they live in the *_active maps) so this never
        prunes active authority."""
        now = dt_util.utcnow()
        cutoff = now - timedelta(days=age_days)
        kept = [
            h for h in history
            if (getattr(h, "updated_at", None) or getattr(h, "created_at", None) or now) >= cutoff
        ]
        return kept[-max_count:]

    def _request_important_save(self) -> None:
        """Mark dirty and schedule ONE coalesced near-immediate save.

        Multiple important events within the delay window collapse into a single
        save (a pending handle suppresses re-scheduling).  Safe no-op when the HA
        event loop helper is unavailable (e.g. headless tests).

        Scheduling itself is unchanged (still the cheap async_call_later timer,
        not an eagerly-created task/coroutine) so this remains a no-op-safe call
        in every existing test fixture. The R2 fix lives entirely in
        _on_important_save_due(): once the timer actually fires, that callback's
        own in-flight Task is registered into self._background_tasks for its
        FULL execution (not just while merely scheduled), so a save already
        running when shutdown starts is cancelled/awaited by the exact same
        generic loop async_shutdown() already uses for the T17 listener tasks —
        instead of running on as an invisible HA-core background job."""
        self._mark_learning_dirty()
        if self._unloading:
            return  # unloading: never schedule a new callback (final flush handles it)
        if self._pending_save_unsub is not None:
            return  # already scheduled within this window → coalesce
        try:
            self._pending_save_unsub = async_call_later(
                self.hass, IMPORTANT_SAVE_DELAY_SECONDS, self._on_important_save_due)
        except Exception:
            self._pending_save_unsub = None

    async def _on_important_save_due(self, _now=None) -> None:
        self._pending_save_unsub = None
        if self._unloading:
            # Fired after unloading already began: async_flush_learning() is
            # the authoritative final save from this point on; do not race it
            # with a second concurrent save attempt.
            return
        # R2: make this callback's own Task visible to the coordinator for its
        # entire execution, exactly like the T17-tracked listener tasks —
        # asyncio.current_task() is the standard public API for "the Task I am
        # currently running in", not a private HA-core internal.
        task = asyncio.current_task()
        if task is not None:
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            self._pending_save_task = task
        try:
            await self._save_learning_snapshot(dt_util.utcnow())
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning("Learning: scheduled important save failed (non-fatal)")
        finally:
            if self._pending_save_task is task:
                self._pending_save_task = None

    async def _cancel_pending_save(self) -> None:
        if self._pending_save_unsub is not None:
            try:
                self._pending_save_unsub()
            except Exception:
                pass
            self._pending_save_unsub = None
        # R2: the timer may have already fired — cancel and AWAIT its Task so
        # no important-save can still be running once this returns (closes the
        # window between async_shutdown()'s own tracked-task loop and this
        # call, and guarantees no save races entry removal afterward).
        task = self._pending_save_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug(
                    "SmartShading: pending important-save task raised during cancellation",
                    exc_info=True,
                )
        self._pending_save_task = None

    async def async_flush_learning(self) -> None:
        """Flush pending learning data immediately using the COMPLETE snapshot.

        Called by async_unload_entry / shutdown.  Cancels any pending coalesced
        save first, then writes the complete snapshot, so reload/unload/shutdown
        can never lose data or orphan a save task.  Re-flushes (bounded) when a
        mutation bumps dirty_generation mid-save.  Swallows errors so unload is
        never blocked."""
        self._unloading = True
        await self._cancel_pending_save()
        for _attempt in range(3):
            try:
                await self._save_learning_snapshot(dt_util.utcnow())
            except Exception:
                # F7-follow-up: a raised exception must not defeat the intended
                # 3-attempt shutdown-flush guarantee — continue to the next
                # attempt (bounded by range(3)) instead of aborting after 1.
                _LOGGER.warning(
                    "Learning: flush attempt %d/3 failed (non-fatal)", _attempt + 1)
                continue
            if not self._learning_dirty:
                break  # saved_generation == dirty_generation → nothing left

    def lifecycle_diagnostics(self) -> dict:
        """Counts only (A6): listeners, tasks, waits, safety-hold recovery,
        completion downgrade and refresh paths.  No entity ids, no payloads."""
        now = _monotonic()
        downgrades = [
            max(0.0, _COMPLETION_DOWNGRADE_S - (now - since))
            for since in self._completion_downgraded.values()
        ]
        return {
            "unloading": self._unloading,
            "listeners_active": {
                "presence": len(self._unsub_presence_listeners),
                "contact": len(self._unsub_contact_listeners),
                "rain": int(self._unsub_rain_listener is not None),
                "wind": int(self._unsub_wind_listener is not None),
                "sun": int(self._unsub_sun_listener is not None),
                "ownership": int(self._unsub_ownership_listener is not None),
            },
            "background_tasks": len(self._background_tasks),
            "running_cycles": len(self._active_cycle_tasks),
            "packages": self.package_diagnostics(),
            "last_plan_completion": {
                **{k: v for k, v in self._last_plan_completion.items() if k != "items"},
                "items": dict(self._last_plan_completion.get("items", {})),
            },
            "lifecycle": dict(self._lifecycle_stats),
            "refresh_paths": dict(self._refresh_stats),
            "safety_holds": {
                **{k: v for k, v in self._safety_hold_stats.items() if not isinstance(v, dict)},
                # The maps keep one tracker per evaluated window; only active ones count.
                "latched": {
                    kind: sum(1 for hold in holds.values() if hold.is_held)
                    for kind, holds in self._safety_hold_maps().items()
                },
            },
            "completion_feedback": {
                **self._completion_recovery_stats,
                "downgraded_now": len(downgrades),
                "max_remaining_s": round(max(downgrades), 1) if downgrades else 0.0,
                "downgrade_window_s": _COMPLETION_DOWNGRADE_S,
            },
        }

    def package_diagnostics(self) -> dict:
        """Zone-package coordination: primitives only (no ids, no payloads)."""
        packages = self._serial_dispatch.packages
        waiting = packages.waiting_position(self.config_entry.entry_id, self)
        return {
            "this_zone": (
                "active" if packages.holds(self.config_entry.entry_id, self)
                else ("waiting" if waiting is not None else "idle")),
            "this_zone_queue_place": waiting,
            "package_state": self._package_state,
            "stats": dict(self._package_stats),
            "last": dict(self._last_package),
            "global": packages.stats(),
            "pacing": self._serial_dispatch.pacing.stats(_monotonic()),
        }

    def storage_diagnostics(self) -> dict:
        """Privacy-safe storage status from CACHED metadata only (no re-serialize,
        no raw IDs/payloads)."""
        counts = {
            "thermal_models": len(self._thermal_models),
            "contribution_models": len(self._contribution_models),
            "shadow_active": len(self._shadow_active),
            "shadow_history": len(self._shadow_history),
            "position_experiments_active": len(self._experiments_active),
            "position_experiment_history": len(self._experiment_history),
            "position_adoptions_active": len(self._adoptions_active),
            "position_adoption_history": len(self._adoption_history),
            "consumed_ledger_position": len(self._consumed_ledger.consumed_ids(_LEDGER_POSITION)),
            "consumed_ledger_strategy": len(self._consumed_ledger.consumed_ids(_LEDGER_STRATEGY)),
            "shadow_tombstones_position": sum(
                1 for k in self._shadow_tombstones if k[0] == _TOMB_POSITION),
            "shadow_tombstones_strategy": sum(
                1 for k in self._shadow_tombstones if k[0] == _TOMB_STRATEGY),
        }
        return {
            "learning_store_schema_version": PAYLOAD_SCHEMA_V2,
            "learning_store_record_counts": counts,
            "learning_store_dirty": self._learning_dirty,
            "learning_store_dirty_generation": self._dirty_generation,
            "learning_store_saved_generation": self._saved_generation,
            "learning_store_last_save_at": (
                self._persistence_last_save_at.isoformat()
                if self._persistence_last_save_at is not None else None),
            "learning_store_save_failures": self._save_failures,
            "learning_store_restore_failures": self._restore_failures,
            "learning_thermal_finalize_failures": self._thermal_finalize_failures,
            "learning_thermal_finalize_last_reason": self._thermal_finalize_last_reason,
            "learning_restore": self._restore_diagnostics,
        }

    # ------------------------------------------------------------------
    # T17: task-handle tracking for event-triggered background refreshes
    # ------------------------------------------------------------------

    def _create_tracked_background_task(
        self, entry: ConfigEntry, coro, name: str
    ) -> None:
        """Create an event-triggered refresh task, tracked for shutdown cancellation.

        Used by the presence/contact/lifecycle-boundary listener callbacks
        below instead of calling entry.async_create_background_task directly.
        Two differences from the bare call:

        1. Refuses to schedule new work once self._unloading is set (shutdown
           already started) — the un-awaited coroutine is closed explicitly to
           avoid a "coroutine was never awaited" warning, matching the same
           guard _request_important_save() already applies to saves.
        2. The returned task is kept in self._background_tasks so
           async_shutdown() can cancel and await it directly, rather than
           relying on HA's own entry-level background-task bookkeeping, which
           only cancels/awaits these tasks AFTER our async_unload_entry has
           already returned (see async_shutdown() docstring).

        Still uses entry.async_create_background_task under the hood — this
        does not duplicate HA's task tracking, it only keeps a second,
        short-lived reference to the same real Task object for our own
        synchronous shutdown ordering.
        """
        if self._unloading:
            coro.close()
            return None
        task = entry.async_create_background_task(self.hass, coro, name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _request_refresh(
        self, entry: ConfigEntry, name: str, *, urgent: bool = False, trigger: str | None = None,
    ) -> None:
        """Ask for a fresh evaluation (A6: one rule for every listener).

        ``urgent`` is for a rise into Safety or into a protective lock: it runs
        ``async_refresh()`` now instead of waiting behind the debouncer's
        cooldown.  Callers invalidate the old plan (generation bump +
        cancellation) synchronously BEFORE calling this, so no old plan can run
        between the event and the fresh evaluation.  Urgent requests never
        stack: while one is running, further ones only mark a single follow-up
        run, so a flapping sensor costs at most one extra evaluation.  Everything
        else (a release, a comfort input) stays debounced."""
        if self._unloading:
            return
        stats = self._refresh_stats
        if not urgent:
            stats["debounced"] += 1
            if self._package_state == "waiting" and self._active_dispatch_cancellation is not None:
                # The plan waiting for its turn was computed from older inputs and
                # would hold the refresh lock the new evaluation needs: it is
                # dropped (not replayed) and the fresh evaluation queues anew.
                self._active_dispatch_cancellation.set()
            self._create_tracked_background_task(entry, self.async_request_refresh(), name)
            return
        stats["immediate"] += 1
        stats["last_immediate_trigger"] = trigger or name
        running = self._urgent_refresh_task
        if running is not None and not running.done():
            self._urgent_refresh_pending = True
            stats["coalesced"] += 1
            return
        self._urgent_refresh_pending = False
        self._urgent_refresh_task = self._create_tracked_background_task(
            entry, self._run_urgent_refresh(self.async_refresh()), name)

    async def _run_urgent_refresh(self, first) -> None:
        """Await the first immediate refresh, then at most one follow-up run for
        everything that was requested meanwhile (the evaluation may have read its
        inputs before those events)."""
        await first
        while self._urgent_refresh_pending and not self._unloading:
            self._urgent_refresh_pending = False
            await self.async_refresh()

    async def _async_wait_for_running_cycles(self) -> None:
        """Wait (bounded) for update cycles that are still running, then cancel them.

        Unload must not return while a cycle can still send a command: the
        cycle sees ``_unloading`` / the cancellation signal and ends at its next
        check; a cycle stuck in a service call is cancelled after the grace
        period instead of hanging the unload."""
        current = asyncio.current_task()
        cycles = [t for t in self._active_cycle_tasks if t is not current and not t.done()]
        if not cycles:
            return
        self._lifecycle_stats["cycles_waited"] += len(cycles)
        _done, pending = await asyncio.wait(cycles, timeout=_SHUTDOWN_CYCLE_GRACE_S)
        for task in pending:
            task.cancel()
        if pending:
            self._lifecycle_stats["cycles_hard_cancelled"] += len(pending)
            await asyncio.gather(*pending, return_exceptions=True)

    async def async_shutdown(self) -> None:
        """Extend base shutdown: block new background tasks, cancel in-flight ones.

        Base DataUpdateCoordinator.async_shutdown() (called via super() below)
        unsubscribes the periodic-refresh timer and the debouncer's pending
        timer, but does not touch a refresh already past its own internal
        shutdown-flag check, nor any of our event-triggered background tasks
        (presence/contact/lifecycle-boundary refresh — see
        _create_tracked_background_task()). Those are additionally created via
        entry.async_create_background_task, which HA only cancels/awaits
        AFTER __init__.py's async_unload_entry has already returned — meaning
        without this override, one of those refreshes could still be
        executing while async_unload_entry tears down listeners and flushes
        learning data below it.

        Setting self._unloading = True FIRST (before anything else) ensures no
        NEW such task can be created from this point on, even by a listener
        callback that is still subscribed until async_teardown_*() runs.
        Cancelling and awaiting every already-tracked task then closes the
        remaining window for tasks that were already in flight.

        Idempotent: HA also invokes this via entry.async_on_unload after our
        own async_unload_entry returns; a second call is a no-op (empty task
        set, _unloading already True, base class's own methods are themselves
        idempotent).

        Residual, deliberately NOT closed here: HA-core's own internal
        periodic-refresh background task (created inside
        DataUpdateCoordinator's private interval-timer wrapper) is not
        reachable from integration code without relying on HA-core internals
        — attempting to cancel it directly would be disproportionately risky
        for a private implementation detail. The flag set below still
        prevents it from *starting* new work past this point; only a refresh
        already mid-execution at the exact moment shutdown begins remains a
        narrow, accepted residual race, unchanged from the T16 audit.
        """
        self._unloading = True
        self._cancel_absence_deadline_timer()
        self._own_motion.clear()
        self._lifecycle_stats["shutdowns"] += 1
        self._lifecycle_stats["last_shutdown_reason"] = "unload"
        # T22 Phase 4b/5b: signal any in-flight comfort DispatchPlanExecutor
        # run to stop promptly rather than racing shutdown, then actually
        # wait for it to finish winding down (cooperatively — the signal
        # above plus its own generation check is what stops it, never a
        # hard Task.cancel() here) so no comfort dispatch task outlives
        # this coordinator.
        if self._active_dispatch_cancellation is not None:
            self._active_dispatch_cancellation.set()
        active_comfort_task = self._active_comfort_dispatch_task
        if active_comfort_task is not None and not active_comfort_task.done():
            try:
                await active_comfort_task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug(
                    "SmartShading: active comfort dispatch task raised during shutdown",
                    exc_info=True,
                )
        await self._async_wait_for_running_cycles()
        # This instance's waiting package tickets go with it; a successor of the
        # same zone keeps its own.
        self._serial_dispatch.packages.discard_owner(self)
        await super().async_shutdown()
        tasks = list(self._background_tasks)
        self._lifecycle_stats["background_tasks_cancelled"] = (
            self._lifecycle_stats.get("background_tasks_cancelled", 0) + len(tasks))
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug(
                    "SmartShading: background task raised during shutdown cancellation",
                    exc_info=True,
                )
        self._background_tasks.clear()

    # ------------------------------------------------------------------
    # Presence listener fan-out
    # ------------------------------------------------------------------

    def async_setup_presence_listeners(self, entry: ConfigEntry) -> None:
        """Register immediate-refresh listeners for all configured presence entities.

        When any presence entity changes state, an immediate coordinator refresh
        is requested rather than waiting for the next 5-minute polling cycle.
        This ensures that a global away→home transition causes all affected zone
        coordinators to recalculate within the same event-handling window.

        Per-zone isolation: each coordinator subscribes only to its own presence
        entities, so zones with different presence sensors react independently.

        unknown/unavailable are handled safely by _read_presence() which treats
        all-unavailable as "present" (safe default, never triggers absence).

        Idempotency: teardown cancels all listeners and clears the list, so
        reload/unload can never leave stale subscriptions.
        """
        self.async_teardown_presence_listeners()
        if not self._presence_entity_ids:
            return

        @callback
        def _on_presence_change(event: Event) -> None:
            new_state = event.data.get("new_state")
            old_state = event.data.get("old_state")
            # Entity removed or added with no prior state — not a meaningful change.
            if new_state is None or old_state is None:
                return
            # Deduplicate: skip if state value is identical (e.g. duplicate events).
            if new_state.state == old_state.state:
                return
            # Noted here and not only once per evaluation: a tracker may report
            # "home" and drop out before the next one.
            self._note_presence_state(event.data.get("entity_id"), new_state.state)
            # Increment before scheduling so any intents currently waiting
            # for the dispatch lock see the updated generation and self-cancel.
            self._dispatch_generation += 1
            # Event-Triggered Comfort Preemption: signal the SAME, already-
            # existing cross-cycle cancellation (T22 Phase 5b/5c) synchronously
            # here, at the only point in time this callback can actually reach
            # a still-running comfort dispatch. async_request_refresh() alone
            # cannot: HA's DataUpdateCoordinator serialises all refreshes
            # through a single Debouncer execute_lock, so a refresh requested
            # while one is already in flight is deferred behind a cooldown
            # timer (default 10s) and is silently dropped if that timer fires
            # while the lock is still held (verified against the real
            # homeassistant.helpers.debounce.Debouncer) — i.e. without this,
            # a presence/contact-driven re-evaluation can be lost outright,
            # not just delayed. Setting cancellation here lets any active
            # comfort completion-wait/pacing sleep end promptly, releasing
            # the lock in time for the refresh below to actually run.
            if self._active_dispatch_cancellation is not None:
                self._active_dispatch_cancellation.set()
            # T15: tied to the config entry (not a bare hass task) so HA
            # cancels it automatically on unload — a plain hass.async_create_task
            # here would be untracked and could keep running after unload.
            # T17: also coordinator-tracked so async_shutdown() can cancel and
            # await it synchronously, closing the race documented there.
            self._request_refresh(entry, "smartshading_presence_refresh")

        for entity_id in self._presence_entity_ids:
            unsub = async_track_state_change_event(
                self.hass, entity_id, _on_presence_change
            )
            self._unsub_presence_listeners.append(unsub)

        # Register teardown so listeners are always cleaned up on entry unload,
        # even if async_unload_entry is not called in the normal sequence.
        entry.async_on_unload(self.async_teardown_presence_listeners)

    def async_teardown_presence_listeners(self) -> None:
        """Cancel all presence state change listeners.

        Called by entry.async_on_unload() registered in async_setup_presence_listeners()
        and explicitly in async_unload_entry() as a safety net.  Idempotent:
        safe to call multiple times.
        """
        for unsub in self._unsub_presence_listeners:
            unsub()
        self._unsub_presence_listeners.clear()

    def async_setup_contact_listeners(self, entry: ConfigEntry) -> None:
        """Register immediate-refresh listeners for every configured window contact.

        A window contact opening or closing at night must be acted on promptly —
        Option A block / catch-up and Option B ventilation / return-to-night are
        event-driven, not something to wait up to 5 minutes for.  Any contact
        state change therefore requests an immediate coordinator refresh.

        The refresh only RE-EVALUATES; every gate is unchanged (night-phase gate,
        NightContactHold, CommandFilter, safety, global dispatch serialisation),
        so daytime shading and safety are unaffected and a contact never blocks
        anything by itself — it merely triggers a fresh decision.  Covers both
        the multi-contact list and the legacy single-contact key via
        WindowConfig.contact_entity_ids; per-coordinator isolation means a zone
        only subscribes to its own windows' contacts.  Idempotent via teardown,
        so reload/restart re-registers cleanly.
        """
        self.async_teardown_contact_listeners()
        contact_ids: list[str] = []
        for window in self.windows.values():
            for eid in window.contact_entity_ids:
                if eid and eid not in contact_ids:
                    contact_ids.append(eid)
        if not contact_ids:
            return

        @callback
        def _on_contact_change(event: Event) -> None:
            new_state = event.data.get("new_state")
            old_state = event.data.get("old_state")
            # Entity added/removed with no prior state — not a meaningful change.
            if new_state is None or old_state is None:
                return
            # Deduplicate: ignore attribute-only updates with an unchanged state.
            if new_state.state == old_state.state:
                return
            # Bump generation so any intents waiting on the dispatch lock see the
            # newer generation and self-cancel, then re-evaluate immediately.
            self._dispatch_generation += 1
            # Event-Triggered Comfort Preemption: see the matching comment in
            # _on_presence_change for the full rationale (Debouncer execute_lock
            # can silently drop this refresh — including a newly-arising
            # Contact-Safety decision — unless the active comfort dispatch, if
            # any, is signalled to end promptly right here).
            if self._active_dispatch_cancellation is not None:
                self._active_dispatch_cancellation.set()
            # T15: tied to the config entry so HA cancels it on unload.
            # T17: also coordinator-tracked (see async_shutdown()).
            # A window/door that has just been opened is a protective lock (it
            # must stop a cover from closing onto it): evaluate at once.  Closing
            # or an unknown reading only releases / re-evaluates: debounced.
            opened = (
                _normalize_contact_state(new_state.state) is _ContactStatus.OPEN
                and _normalize_contact_state(old_state.state) is not _ContactStatus.OPEN
            )
            self._request_refresh(
                entry, "smartshading_contact_refresh", urgent=opened,
                trigger=f"contact_opened:{event.data.get('entity_id')}" if opened else None)

        for entity_id in contact_ids:
            unsub = async_track_state_change_event(
                self.hass, entity_id, _on_contact_change
            )
            self._unsub_contact_listeners.append(unsub)

        entry.async_on_unload(self.async_teardown_contact_listeners)

    def async_teardown_contact_listeners(self) -> None:
        """Cancel all window-contact state change listeners.  Idempotent."""
        for unsub in self._unsub_contact_listeners:
            unsub()
        self._unsub_contact_listeners.clear()

    # ------------------------------------------------------------------
    # Rain-sensor state listener
    # ------------------------------------------------------------------

    def _rain_source_type(self) -> _RainSourceType:
        """Source type of the configured rain entity (auto-detected from its domain)."""
        if self._rain_sensor_id is None:
            return _RainSourceType.NONE
        if self._rain_sensor_id.startswith("binary_sensor."):
            return _RainSourceType.BINARY_SENSOR
        return _RainSourceType.NUMERIC_RATE

    def _rain_status_of_state(self, hass_state: Any) -> _RainStatus:
        """Normalized rain status of a HA state object (None -> UNKNOWN).

        Uses the same production normalization as the update cycle
        (build_rain_sensor_reading), so the listener and the RainEvaluator can
        never disagree about what counts as raining/dry/unknown.
        """
        return _build_rain_sensor_reading(
            entity_id=self._rain_sensor_id,
            hass_state=hass_state.state if hass_state is not None else None,
            source_type=self._rain_source_type(),
            read_at_utc=None,
            now_utc=None,
        ).status

    def _window_rain_config(self, window: WindowConfig) -> tuple[bool, int, int]:
        """Per-window rain settings: (enabled, safe position INTERNAL, release delay min).

        rain_protection_enabled: window override -> hardware-type default.
        rain_safe_position_ha: window override (HA convention) is converted to
        internal here, exactly once; the hardware table is already internal and
        an unresolved hardware type falls back to retracted (100 = HA 0), never
        to extended.  rain_release_delay_min: window override -> global default.
        Single definition for the normal evaluation path and the no-sun Tier-1
        path, so both always agree.
        """
        cover_group = self.cover_groups.get(window.cover_group_id)
        hardware_type = (
            cover_group.hardware_type if cover_group is not None else CoverHardwareType.GENERIC
        )
        enabled = (
            window.rain_protection_enabled
            if window.rain_protection_enabled is not None
            else default_hardware_settings(hardware_type).get("rain_protection_enabled", False)
        )
        safe_internal = (
            to_internal_position(window.rain_safe_position_ha)
            if window.rain_safe_position_ha is not None
            else _HARDWARE_RAIN_SAFE_POSITIONS.get(hardware_type, 100)
        )
        delay_min = (
            window.rain_release_delay_min
            if window.rain_release_delay_min is not None
            else self.global_defaults.rain_release_delay_min
        )
        # A4: the Safety sender of a conflicting cover protects it if ANY of the
        # conflicting assignments enabled rain protection.
        if (
            not enabled and self._cover_ownership is not None
            and cover_group is not None and cover_group.cover_ids
            and self._cover_ownership.rain_union(
                self.config_entry.entry_id, window.id, cover_group.cover_ids[0])
        ):
            enabled = True
        return enabled, safe_internal, delay_min

    # ------------------------------------------------------------------
    # Cover ownership (A4)
    # ------------------------------------------------------------------

    def _feedback_trusted(self, cover_id: str, has_reliable_feedback: bool) -> bool:
        """Whether a completion wait may watch this cover's reported state."""
        if not has_reliable_feedback:
            return False
        since = self._completion_downgraded.get(cover_id)
        if since is None:
            return True
        if _monotonic() - since >= _COMPLETION_DOWNGRADE_S:
            # Probation over: the cover's own feedback is tried again.  A cover
            # that is still silent times out once more (bounded) and is
            # downgraded again; one that answers is simply trusted again.
            self._completion_downgraded.pop(cover_id, None)
            self._silent_cover_baseline.pop(cover_id, None)
            self._completion_recovery_stats["retried"] += 1
            return True
        return False

    def _cover_reports_travel(self, cover_id: str | None) -> bool:
        """True while Home Assistant reports the cover as opening or closing."""
        state = self.hass.states.get(cover_id) if cover_id is not None else None
        return state is not None and state.state in ("opening", "closing")

    def _remember_position_without_sun(
        self, window_id: str, window: WindowConfig, cover_position: CoverPositionObservation,
    ) -> None:
        """Keep the first position a cover stands still at while sun data is missing.

        Such a window is not evaluated, so there is no override detection either.
        This position is the reference for the first evaluation with sun data: a cover
        moved by hand in between is then recognised before a command is sent.  A
        reference from an earlier evaluation is never replaced."""
        group = self.cover_groups.get(window.cover_group_id)
        cover_id = group.cover_ids[0] if group and group.cover_ids else None
        if (
            cover_position.best_known_position is None
            or self._prev_observed_internal.get(window_id) is not None
            or self._cover_reports_travel(cover_id)
        ):
            return
        position = 100 - cover_position.best_known_position
        self._prev_observed_internal[window_id] = position
        self._last_still_internal[window_id] = position
        self._override_detector.complete_warmup(window_id)

    def _morning_done(self, today: date) -> bool:
        """True when today's morning has happened, in this run or before a reload.

        The lifecycle engine must not read the time until the fixed morning time as a
        carried-over night again when sun data goes missing after a morning by sun
        elevation: that change would end a manual override."""
        return self._morning_seen_on == today or today in self._morning_last_processed.values()

    def _morning_cover_missing(
        self, window: WindowConfig, cover_ids: list[str], results: list, now: datetime,
    ) -> bool:
        """True when a cover of the window failed or is unavailable at this command."""
        if any(r.status is ExecutionStatus.FAILED for r in results):
            return True
        snapshots = (
            self._build_cover_entity_snapshot_for_window(window, now, cover_id)[2]
            for cover_id in cover_ids
        )
        return any(snap is not None and not snap.available for snap in snapshots)

    def _morning_already_handled(
        self, window_id: str, current_state: ShadingState, today: date,
    ) -> bool:
        """True when today's morning opening is done and no night closed the window since.

        A morning that starts by sun elevation before its fixed time can be followed by a
        second change to morning: without sun data the fixed time alone reads as night
        again.  The persisted marker decides, so this also holds after a reload.  A window
        that a night really closed again (NIGHT_CLOSED) still gets its opening."""
        return (
            self._morning_last_processed.get(window_id) == today
            and current_state is not ShadingState.NIGHT_CLOSED
        )

    def _remember_morning_without_sun(
        self, window_id: str, window: WindowConfig, local_now: datetime,
        sun_event_times: SunEventTimes | None,
    ) -> None:
        """Keep today's morning opening pending when the change to morning happens while
        sun data is missing.

        Such a window is not evaluated, and the change is seen in one cycle only.  The
        pending occurrence is proposed again by the first evaluation with sun data, where
        protection, absence and a manual override take precedence as usual."""
        if (
            self._lifecycle_state is not LifecycleState.MORNING
            or not self._lifecycle_config.morning_enabled
            or window.behavior_mode in (
                WindowBehaviorMode.ABSENCE_ONLY, WindowBehaviorMode.DISABLED_AUTOMATIC)
            or _morning_reconciliation_module.is_current_occurrence(
                self._morning_reconciliation.get(window_id), today=local_now.date())
            or self._morning_already_handled(
                window_id, self._current_states.get(window_id, ShadingState.OPEN),
                local_now.date())
        ):
            return
        morning_position_ha = self.lifecycle_engine.active_profile(
            local_now, self._lifecycle_config, sun_event_times).morning_position
        if morning_position_ha is None:
            return
        self._set_morning_occurrence(window_id, _morning_reconciliation_module.start_occurrence(
            window_id=window_id, occurrence_date=local_now.date(),
            target_position_internal=to_internal_position(morning_position_ha, invert=False),
            now=local_now))

    def _silent_cover_unchanged(self, cover_id: str | None, observed_internal: int | None) -> bool:
        """True when ``cover_id`` timed out recently and still stands where it
        stood when it was commanded (internal convention in, HA baseline stored)."""
        if cover_id is None or observed_internal is None:
            return False
        if cover_id not in self._completion_downgraded:
            return False
        baseline_ha = self._silent_cover_baseline.get(cover_id)
        if baseline_ha is None:
            return False
        return abs(observed_internal - (100 - baseline_ha)) <= self._override_detection_tolerance

    def _record_own_motion(
        self, window_id: str, entity_id: str, target_internal: int, cap,
        *, travel_ended: bool, absence_release: bool = False,
    ) -> None:
        """Remember that SmartShading just commanded the window's observed (first)
        cover: where it stood in this cycle's evaluation, where it was sent, and how
        long that travel can plausibly stay unreported.  A travel whose end was seen
        or estimated within the plan leaves nothing to remember: what the cover
        reports afterwards is judged against the target alone."""
        key = _normalize_cover_id(entity_id)
        # A cover called back from an absence move that may still be running: what it
        # reports late, or while it turns round, can lie on that earlier way.
        self._own_motion_turned.pop(key, None)
        turned_from = (
            self._own_motion[key][:2]
            if absence_release and self._heads_elsewhere(entity_id, target_internal) else None)
        # Where THIS cover stood: the fresh reading taken right before it was sent;
        # for a command that did not pass a live validation (Safety), the window's
        # evaluation reading, which is only valid for the window's first cover.
        start = self._send_start_internal.pop(key, None)
        if start is None:
            group = self.cover_groups.get(self._window_cover_group_id(window_id))
            if group is not None and group.cover_ids and key == _normalize_cover_id(group.cover_ids[0]):
                start = self._prev_observed_internal.get(window_id)
        if travel_ended or start is None:
            self._own_motion.pop(key, None)
            return
        estimate = estimate_travel_duration_s(
            start_position_ha=100 - start, target_position_ha=100 - target_internal,
            travel_time_open_s=cap.travel_time_open_s, travel_time_close_s=cap.travel_time_close_s)
        self._own_motion[key] = (start, target_internal, _monotonic() + estimate + _OWN_MOTION_MARGIN_S)
        if turned_from is not None:
            self._own_motion_turned[key] = turned_from

    async def _send_command(self, window_id: str, intent, now: datetime):
        """Send one command and keep what is needed if its call fails later."""
        window = self.windows.get(window_id)
        snapshot = (
            self._build_cover_entity_snapshot_for_window(window, now, intent.cover_entity_id)[2]
            if window is not None else None)
        start = None
        if snapshot is not None:
            start = snapshot.current_position_internal
            if start is None:
                start = snapshot.assumed_position_internal
        command = _SentCommand(
            window_id, intent.cover_entity_id, intent.decided_by, start,
            intent.target_position_internal, intent.target_position_ha)
        result = await dispatch_cover_intent(
            self.hass, intent, now_utc=now,
            on_late_failure=lambda service, error: self._command_failed_late(
                command, service, error))
        if result.status is ExecutionStatus.SENT:
            key = _normalize_cover_id(intent.cover_entity_id)
            self._sent_commands[key] = command
            self._failed_commands.pop(key, None)
            command.tilt_only = result.target_position_ha is None
            if result.tilt_error is not None:
                _LOGGER.warning(
                    "SmartShading: position sent, but the tilt failed: entity=%s error=%s",
                    intent.cover_entity_id, result.tilt_error)
        return result

    def _command_failed_late(self, command: _SentCommand, service: str, error: str) -> None:
        if service == "set_cover_position":
            command.error, command.position_failed = error, True
        else:
            command.tilt_error = error
            if command.tilt_only:
                command.error = error
        if command.recorded and not self._unloading and self.data is not None:
            self._take_back_failed_command(command, self.data.execution_diagnostics)

    def _settle_sent_commands(self, diagnostics: dict[str, WindowExecutionDiagnostics]) -> None:
        """End of an evaluation: its commands are recorded.  One that failed while the
        evaluation was still running is taken back now, a later failure at once."""
        for command in list(self._sent_commands.values()):
            if not command.recorded:
                command.recorded = True
                if command.error is not None or command.tilt_error is not None:
                    self._take_back_failed_command(command, diagnostics)

    def _take_back_failed_command(
        self, command: _SentCommand, diagnostics: dict[str, WindowExecutionDiagnostics],
    ) -> None:
        """A sent command failed: show it, and let the next evaluation send it again.

        Only for the last command of the cover; a newer one stands.  The cover may drive
        all the same (the integration only got no answer), see _failed_command_explains.
        If only the tilt failed, that is shown and the position stands."""
        key = _normalize_cover_id(command.entity_id)
        if self._sent_commands.get(key) is not command:
            return
        diag = diagnostics.get(command.window_id)
        if (
            diag is not None and command.tilt_error is not None
            and diag.cover_entity_id == command.entity_id
        ):
            diag = diagnostics[command.window_id] = replace(
                diag, tilt_command_sent=False, tilt_command_failed=True,
                tilt_error=command.tilt_error)
        if command.error is None:
            return
        if diag is not None:
            others = any(
                other.window_id == command.window_id and other.error is None
                for other in self._sent_commands.values())
            diagnostics[command.window_id] = replace(
                diag, service_call_failed=True, execution_error=command.error,
                service_call_sent=diag.service_call_sent and others,
                safety_result_failed=diag.safety_result_failed or diag.is_safety,
                last_command_status=(
                    ExecutionStatus.FAILED.value if diag.cover_entity_id == command.entity_id
                    else diag.last_command_status))
        if not command.position_failed or command.target_internal is None:
            return
        self._restore_holds_before(command)
        # Not sent to its protective position after all: the next try is a first one.
        self._protection_sent.pop(command.entity_id, None)
        start, target = command.start_internal, command.target_internal
        self.assumed_state_manager.command_failed(command.entity_id, start)
        if start is not None:
            cap = self._get_or_detect_capability(command.entity_id)
            estimate = estimate_travel_duration_s(
                start_position_ha=100 - start, target_position_ha=100 - target,
                travel_time_open_s=cap.travel_time_open_s,
                travel_time_close_s=cap.travel_time_close_s)
            self._failed_commands[key] = (
                start, target, _monotonic() + estimate + _OWN_MOTION_MARGIN_S)
        morning = self._morning_reconciliation.get(command.window_id)
        if (
            command.decided_by == "MorningEvaluator" and morning is not None
            and morning.status == "dispatched" and morning.created_at is not None
            and dt_util.utcnow() - morning.created_at
            < timedelta(minutes=COMFORT_MOVEMENT_MIN_HOLD_MINUTES)
        ):
            # The same limited retry a morning command gets that fails at once.
            self._morning_reconciliation[command.window_id] = replace(
                morning, status="pending", dispatch_attempted=False)

    def _restore_holds_before(self, command: _SentCommand) -> None:
        """Undo the hold time a failed command started, as if it had been refused at once:
        an earlier hold goes on, and the other covers of the window keep theirs.  The
        cooldown between two commands stays."""
        before, command.holds_before = command.holds_before, None
        if before is None:
            return
        window_hold = self._comfort_movement_holds.get(command.window_id)
        if (
            before.window is not None and window_hold is not None
            and window_hold.last_dispatch_at == before.recorded_at
        ):
            for key, other in self._sent_commands.items():
                if (
                    other is not command and other.error is None
                    and other.window_id == command.window_id
                    and other.holds_before is not None
                    and other.holds_before.recorded_at == before.recorded_at
                ):
                    self._cover_movement_holds[key] = replace(
                        window_hold, last_target_ha=other.target_ha)
            self._comfort_movement_holds[command.window_id] = replace(
                window_hold,
                last_decided_by=before.window.last_decided_by,
                last_target_ha=before.window.last_target_ha,
                last_dispatch_at=before.window.last_dispatch_at,
                moved_by_hand=window_hold.moved_by_hand or before.window.moved_by_hand)
        key = _normalize_cover_id(command.entity_id)
        if before.cover is not None:
            self._cover_movement_holds[key] = before.cover
        else:
            self._cover_movement_holds.pop(key, None)

    def _failed_command_explains(self, cover_id: str | None, observed_internal: int | None) -> bool:
        """True while the position of a cover whose last command failed after it was sent
        is not a movement by hand: it stands where it stood, or it drove towards the target
        all the same.  The first look after the time for that is over keeps the position
        found then; from there on any other position is a movement by hand again."""
        if cover_id is None or observed_internal is None:
            return False
        key = _normalize_cover_id(cover_id)
        entry = self._failed_commands.get(key)
        if entry is None:
            return False
        start, target, until = entry
        tolerance = self._override_detection_tolerance
        if not min(start, target) - tolerance <= observed_internal <= max(start, target) + tolerance:
            return False
        if _monotonic() > until and not self._cover_reports_travel(cover_id):
            self._failed_commands[key] = (observed_internal, observed_internal, float("inf"))
        return True

    def _heads_elsewhere(self, cover_id: str, target_internal: int | None) -> bool:
        """True while the last command may still move this cover to another position than
        ``target_internal``: where it stands now says nothing about where it ends up."""
        entry = self._own_motion.get(_normalize_cover_id(cover_id))
        return (
            entry is not None and target_internal is not None and _monotonic() <= entry[2]
            and not positions_within_tolerance(
                entry[1], target_internal, ExecutionCapability().position_tolerance)
        )

    def _window_cover_group_id(self, window_id: str) -> str | None:
        window = self.windows.get(window_id)
        return window.cover_group_id if window is not None else None

    def _own_motion_stopped_halfway(self, cover_id: str | None, snapshot) -> bool:
        """True when the cover SmartShading commanded (inside the bounded window) now
        stands still clearly between where it started and where it was sent.

        A cover that has not reported yet still stands where it started, or reports
        opening/closing; one that arrived is at the target.  A cover with reliable
        position feedback that reports a stationary state at a position clearly short of
        both was stopped on its way -- by a person, or by anything else that is not
        SmartShading -- and what it reports is not the command's own travel.  Covers
        without reliable position feedback give no such signal (their position is a
        calculation, not a measurement), so nothing is concluded for them."""
        if cover_id is None or snapshot is None or not snapshot.available:
            return False
        if not snapshot.has_position_feedback or snapshot.is_moving:
            return False
        observed = snapshot.current_position_internal
        key = _normalize_cover_id(cover_id)
        entry = self._own_motion.get(key)
        if observed is None or entry is None or key in self._failed_commands:
            return False                    # a failed command explains the stop itself
        start, target, until = entry
        tolerance = self._override_detection_tolerance
        return (
            _monotonic() <= until + _OWN_MOTION_JUDGE_GRACE_S
            and abs(observed - start) > tolerance
            and abs(observed - target) > tolerance
            and min(start, target) <= observed <= max(start, target)
        )

    def _own_motion_explains(
        self, cover_id: str | None, observed_internal: int | None, snapshot=None,
    ) -> bool:
        """True while ``observed_internal`` lies between where the cover stood when
        SmartShading last commanded it and that command's target (within the override
        tolerance), inside the bounded window, and the cover was not stopped on the
        way.  A position outside that span, any position once the window is over and a
        stop short of the target are not explained by the own command."""
        if cover_id is None or observed_internal is None:
            return False
        key = _normalize_cover_id(cover_id)
        entry = self._own_motion.get(key)
        if entry is None:
            return False
        start, target, until = entry
        tolerance = self._override_detection_tolerance
        turned_from = self._own_motion_turned.get(key, ())
        if abs(observed_internal - target) <= tolerance and not turned_from:
            self._own_motion.pop(key, None)
            return False
        if _monotonic() > until:
            # The explanation ends with the window; the reference itself lives on for the
            # judgment of _judge_own_motion (a stop recognised late).
            return False
        if self._own_motion_stopped_halfway(cover_id, snapshot):
            return False
        span = (start, target, *turned_from)
        return min(span) - tolerance <= observed_internal <= max(span) + tolerance

    def _judge_own_motion(self, window_id: str, cover_id: str | None, snapshot) -> bool:
        """Judge the own-command reference of ``cover_id`` against what the cover reports.

        True when the cover is recognised as stopped on its way (see
        _own_motion_stopped_halfway): the reference is consumed and, for a cover other
        than the window's first, turned into a hold for that cover.  Anything else
        leaves the reference alone while the window runs; once the window is over it is
        dropped at the first look at a settled cover and, at the latest, after the judge
        grace -- a position seen long after the command is not read against an old pair.
        What tells a late report from a stop: until travel plus margin are over a cover
        may still be reporting nothing new (it stands at its start), moving, or arriving;
        afterwards a cover with reliable feedback that stands still strictly between
        start and target did not carry the command out to the end."""
        if cover_id is None:
            return False
        key = _normalize_cover_id(cover_id)
        entry = self._own_motion.get(key)
        if entry is None:
            return False
        until = entry[2]
        if self._own_motion_stopped_halfway(cover_id, snapshot):
            self._own_motion.pop(key, None)
            self._hold_stopped_cover(window_id, key, snapshot)
            return True
        settled = snapshot is not None and snapshot.available and not snapshot.is_moving
        now_mono = _monotonic()
        if now_mono > until + _OWN_MOTION_JUDGE_GRACE_S or (now_mono > until and settled):
            self._own_motion.pop(key, None)
        return False

    def _scan_own_motion(self, window: WindowConfig, now: datetime) -> None:
        """Every regular look: judge the references of all covers of the window's group,
        so a stop is recognised by the cover itself, not only when a command to it
        happens to be planned."""
        if self._window_ownership_inactive(window) or not self._own_motion:
            return
        group = self.cover_groups.get(window.cover_group_id)
        if group is None:
            return
        for cover_id in group.cover_ids:
            if _normalize_cover_id(cover_id) not in self._own_motion:
                continue
            snapshot = self._build_cover_entity_snapshot_for_window(window, now, cover_id)[2]
            self._judge_own_motion(window.id, cover_id, snapshot)

    def _hold_stopped_cover(self, window_id: str, key: str, snapshot) -> None:
        """Hold a cover recognised as stopped, other than the window's first cover.

        Duration and release follow the override rule the zone is configured with: the
        window override is created for the first cover only and ends by the configured
        release strategy; this hold is for the group's other covers.  It ends by
        expiry (``fixed_time``: the configured clock time; every other strategy: the
        override duration of the current scope -- it has no policy decision of its own to
        wait for, so it never outlives that duration), by the same explicit releases
        (lifecycle transition of the LIFECYCLE strategy, the clear service, Active
        Control switched on), or when this zone no longer commands the cover.  A Safety
        command does not end it."""
        group = self.cover_groups.get(self._window_cover_group_id(window_id))
        if group is None or not group.cover_ids or key == _normalize_cover_id(group.cover_ids[0]):
            return
        observed = snapshot.current_position_internal if snapshot is not None else None
        if observed is None:
            return
        now = dt_util.utcnow()
        night = self._lifecycle_state is LifecycleState.NIGHT
        duration_min = self._override_night_duration_min if night else self._override_duration_min
        if self._override_release_strategy is OverrideReleaseStrategy.FIXED_TIME:
            expires_at = compute_expiry(
                strategy=self._override_release_strategy, now=now, now_local=dt_util.as_local(now),
                duration_min=duration_min, fixed_until=self._override_fixed_until,
                safety_timeout_enabled=self._override_safety_timeout_enabled)
        else:
            expires_at = now + timedelta(minutes=duration_min)
        self._cover_stop_holds[key] = _CoverStopHold(window_id, observed, now, expires_at)
        self._request_important_save()

    def _cover_stop_hold_active(self, cover_id: str | None, now: datetime) -> bool:
        if cover_id is None:
            return False
        key = _normalize_cover_id(cover_id)
        hold = self._cover_stop_holds.get(key)
        if hold is None:
            return False
        if now >= hold.expires_at:
            del self._cover_stop_holds[key]
            return False
        return True

    def _release_cover_stop_holds(self, window_id: str) -> int:
        """End the stop holds of a window's covers (explicit release); returns how many."""
        keys = [k for k, hold in self._cover_stop_holds.items() if hold.window_id == window_id]
        for key in keys:
            del self._cover_stop_holds[key]
        if keys:
            self._request_important_save()
        return len(keys)

    def _release_stop_holds_by_policy(
        self, window_id: str, category: DecisionCategory, now: datetime,
    ) -> None:
        """The decision the zone's release strategy waits for (FIRST_COMFORT,
        FIRST_PROTECTION, FIRST_ANY_DECISION -- the same resolve_candidate_release()
        the window override's policy uses) ends the stop holds of this window's further
        covers too.  Only holds of this window, and only holds that already existed when
        this cycle began: a hold recognised in this very cycle is not released by the
        decision that is being made now, just as an override created by this cycle's
        tick() is first met by the next decision."""
        if not self._cover_stop_holds or not resolve_candidate_release(
            strategy=self._override_release_strategy, category=category,
        ):
            return
        keys = [
            k for k, hold in self._cover_stop_holds.items()
            if hold.window_id == window_id and hold.started_at < now
        ]
        for key in keys:
            del self._cover_stop_holds[key]
        if keys:
            self._request_important_save()

    def _cover_stop_holds_snapshot(self, now: datetime) -> dict[str, dict[str, Any]]:
        """The minimum a restart needs: which cover, in which window, and until when."""
        return {
            key: {
                "window_id": hold.window_id,
                "position": hold.position_internal,
                "started_at": hold.started_at.isoformat(),
                "expires_at": hold.expires_at.isoformat(),
            }
            for key, hold in self._cover_stop_holds.items()
            if now < hold.expires_at and hold.window_id in self.windows
        }

    def _restore_cover_stop_holds(self, raw: dict, now: datetime) -> None:
        """Bring the holds back that were active before the restart (first cycle, before
        any dispatch).  Nothing is replayed.  An entry is skipped individually when it is
        malformed, expired, or no longer describes a further cover of that window's group
        that this zone commands (renamed, removed, moved to the first place, other owner)."""
        for key, entry in raw.items():
            try:
                window_id = str(entry["window_id"])
                started_at = datetime.fromisoformat(entry["started_at"])
                expires_at = datetime.fromisoformat(entry["expires_at"])
                position = int(entry["position"])
            except (KeyError, TypeError, ValueError):
                continue
            if started_at.tzinfo is None or expires_at.tzinfo is None or now >= expires_at:
                continue
            window = self.windows.get(window_id)
            group = self.cover_groups.get(window.cover_group_id) if window is not None else None
            if group is None:
                continue
            further = [_normalize_cover_id(c) for c in group.cover_ids[1:]]
            if key not in further or self._cover_role(window_id, key) != _OWN_ACTIVE:
                continue
            self._cover_stop_holds[key] = _CoverStopHold(window_id, position, started_at, expires_at)

    def _forget_covers_not_commanded_here(self) -> None:
        """This zone lost the claim on a cover: what it knows about that cover's own
        travel and stop is no longer its to act on."""
        for window_id, window in self.windows.items():
            group = self.cover_groups.get(window.cover_group_id)
            for cover_id in (group.cover_ids if group is not None else ()):
                if self._cover_role(window_id, cover_id) != _OWN_ACTIVE:
                    key = _normalize_cover_id(cover_id)
                    self._own_motion.pop(key, None)
                    if self._cover_stop_holds.pop(key, None) is not None:
                        self._request_important_save()

    def _recover_completion_feedback(self, entity_id: str, target_ha: int, invert: bool) -> bool:
        """After an estimate-based wait: if the cover now reports the target again,
        its feedback works and the downgrade ends."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        snap = build_cover_entity_snapshot(
            entity_id="_completion_recovery_check", state=state.state,
            attributes=state.attributes, invert=invert, has_reliable_position_feedback=True)
        if (
            snap.available and snap.current_position_ha is not None
            and abs(snap.current_position_ha - target_ha) <= _COMPLETION_POSITION_TOLERANCE
        ):
            self._completion_downgraded.pop(entity_id, None)
            self._silent_cover_baseline.pop(entity_id, None)
            self._completion_recovery_stats["recovered"] += 1
            return True
        return False

    def async_invalidate_for_cover_identity_change(self, old_id: str, new_id: str) -> int:
        """A cover of this zone was renamed: plans built under the old identity
        end now (waiting ones are dropped, the running one is signalled), and
        what was remembered about the old id is forgotten.  Returns 1 when this
        coordinator commands the cover, else 0."""
        known = any(
            old_id in {str(c).strip().lower() for c in group.cover_ids}
            for group in self.cover_groups.values()
        )
        if not known:
            return 0
        self._dispatch_generation += 1
        if self._active_dispatch_cancellation is not None:
            self._active_dispatch_cancellation.set()
        self._completion_downgraded.pop(old_id, None)
        self._silent_cover_baseline.pop(old_id, None)
        self._own_motion.pop(_normalize_cover_id(old_id), None)
        self._cover_stop_holds.pop(_normalize_cover_id(old_id), None)
        self._lifecycle_stats["cover_renames"] = self._lifecycle_stats.get("cover_renames", 0) + 1
        return 1

    def _cover_role(self, window_id: str, cover_id: str) -> str:
        if self._cover_ownership is None:
            return _OWN_ACTIVE
        return self._cover_ownership.role(
            self.config_entry.entry_id, window_id, _normalize_cover_id(cover_id))

    def _ownership_allows(self, window_id: str, cover_id: str, is_safety: bool) -> bool:
        """May this window send a command to this cover right now?

        ACTIVE always; SAFETY_ONLY (deterministic Safety sender of a conflicting
        cover) only for Safety; DEDUPLICATED and QUARANTINED never."""
        role = self._cover_role(window_id, cover_id)
        if role == _OWN_ACTIVE:
            return True
        return role == _OWN_SAFETY_ONLY and is_safety

    def _dispatchable_cover_ids(self, window: WindowConfig, is_safety: bool) -> list[str]:
        """The window's covers this window may command: a cover listed twice is
        commanded once, and covers owned by someone else (or quarantined) and
        covers without a position command are left out entirely, so no intent and
        no service call exists for them."""
        return [
            cover for cover in self._owned_cover_ids(window, is_safety)
            if self._takes_commands(window, cover, is_safety)
        ]

    def _takes_commands(self, window: WindowConfig, cover_id: str, is_safety: bool) -> bool:
        """False for a cover Home Assistant would refuse to set to a position.

        A venetian blind that can only be tilted still gets its tilt targets; there
        are none for Safety."""
        state = self.hass.states.get(cover_id)
        if not lacks_position_command(state):
            return True
        group = self.cover_groups.get(window.cover_group_id)
        return (
            not is_safety and group is not None
            and group.hardware_type is CoverHardwareType.VENETIAN_BLIND
            and accepts_tilt_command(state)
        )

    def _owned_cover_ids(self, window: WindowConfig, is_safety: bool) -> list[str]:
        group = self.cover_groups.get(window.cover_group_id)
        if group is None:
            return []
        seen: set[str] = set()
        out: list[str] = []
        for cover in group.cover_ids:
            norm = _normalize_cover_id(cover)
            if norm in seen:
                continue
            seen.add(norm)
            if self._ownership_allows(window.id, cover, is_safety):
                out.append(cover)
        return out

    def _group_member_off_target(
        self, window: WindowConfig, target_internal: int | None, now: datetime,
    ) -> bool:
        """True when a cover of the window OTHER than its first one is available,
        reports a live position and stands outside the tolerance of the target.

        The whole-window evaluation reads the first cover only, so "the window is
        already at its target" would otherwise hide a sibling that is not."""
        if target_internal is None:
            return False
        tolerance = ExecutionCapability().position_tolerance
        first = self.cover_groups[window.cover_group_id].cover_ids[:1]
        for cover in self._dispatchable_cover_ids(window, False):
            if cover in first:
                continue
            _, _, snap = self._build_cover_entity_snapshot_for_window(window, now, cover)
            if snap is None or not snap.available or snap.current_position_internal is None:
                continue
            if not positions_within_tolerance(
                target_internal, snap.current_position_internal, tolerance,
            ):
                return True
        return False

    def _cover_can_be_commanded(
        self, window: WindowConfig, cover_id: str, is_safety: bool, now: datetime,
    ) -> bool:
        """True when a command to this cover of the window can be delivered right now.

        A cover that reports "unknown" (common without position feedback) still
        receives the Safety commands of its window, but no normal ones."""
        _, _, snap = self._build_cover_entity_snapshot_for_window(window, now, cover_id)
        return snap is not None and (
            snap.available or (is_safety and snap.state == "unknown"))

    async def _let_first_protection_pass(self, dispatch_gen: int) -> None:
        """Wait for a free slot WITHOUT holding the global admission.

        For a repeated Safety command: the cover has already been sent to this
        position, so the first protective command of another zone's cover goes
        ahead.  The repeat is only sent later, never dropped.  A newer event of this
        zone ends the waiting: its evaluation can only start after this one."""
        serial = self._serial_dispatch
        while not self._unloading and self._dispatch_generation == dispatch_gen:
            async with serial.admit(safety=True):
                wait = serial.time_until_next_allowed().total_seconds()
            if wait <= 0:
                return
            await asyncio.sleep(wait)

    def _window_ownership_info(self, window: WindowConfig) -> tuple[str, str, int, tuple[str, ...]]:
        """(role, kind, owner_count, differing aspects) of the window's primary cover."""
        group = self.cover_groups.get(window.cover_group_id)
        if self._cover_ownership is None or group is None or not group.cover_ids:
            return _OWN_ACTIVE, "unique", 1, ()
        cover = group.cover_ids[0]
        own = self._cover_ownership.result.covers.get(_normalize_cover_id(cover))
        role = self._cover_role(window.id, cover)
        if own is None:
            return role, "unique", 1, ()
        return role, own.kind, len(own.parties), tuple(own.aspects)

    def _window_ownership_inactive(self, window: WindowConfig) -> bool:
        """True when the window's primary (observed) cover is deduplicated or
        quarantined: another party's commands move it, so override detection and
        learning for this window would read them as manual interference."""
        group = self.cover_groups.get(window.cover_group_id)
        if group is None or not group.cover_ids:
            return False
        return self._cover_role(window.id, group.cover_ids[0]) in (
            _OWN_DEDUPLICATED, _OWN_QUARANTINED)

    def async_setup_ownership_listener(self, entry: ConfigEntry) -> None:
        """Invalidate plans and re-evaluate when this entry's cover roles change
        (another entry gained or lost a claim, or a conflict was resolved).
        Idempotent; removed on unload."""
        self.async_teardown_ownership_listener()
        if self._cover_ownership is None:
            return

        def _on_ownership_changed() -> None:
            self._ownership_stats["plan_invalidations"] += 1
            self._ownership_stats["last_generation"] = self._cover_ownership.generation
            # Plans (waiting or running, normal or Safety) built under the old
            # roles are dropped: nothing of them is replayed, and the fresh
            # evaluation recomputes under the new roles.
            self._forget_covers_not_commanded_here()
            self._dispatch_generation += 1
            if self._active_dispatch_cancellation is not None:
                self._active_dispatch_cancellation.set()
            self._request_refresh(entry, "smartshading_ownership_refresh")

        self._unsub_ownership_listener = self._cover_ownership.add_listener(
            entry.entry_id, _on_ownership_changed)
        entry.async_on_unload(self.async_teardown_ownership_listener)

    def async_teardown_ownership_listener(self) -> None:
        """Remove the ownership listener.  Idempotent."""
        unsub, self._unsub_ownership_listener = self._unsub_ownership_listener, None
        if unsub is not None:
            unsub()

    def _window_wind_enabled(self, window: WindowConfig) -> bool:
        """Effective Wind protection (WIND_SAFE) for one window.

        An explicit coordinator-wide setting wins; otherwise the hardware-type
        default applies (awning on, the others off), exactly like rain protection.
        Storm protection is independent of this and always on.  Single definition
        for the normal evaluation path and the no-sun Tier-1 path.
        """
        if self._wind_protection_enabled is not None:
            return self._wind_protection_enabled
        cover_group = self.cover_groups.get(window.cover_group_id)
        hardware_type = (
            cover_group.hardware_type if cover_group is not None else CoverHardwareType.GENERIC
        )
        return bool(default_hardware_settings(hardware_type).get("wind_protection_enabled", False))

    def _window_wind_threshold_ms(self, window: WindowConfig) -> float:
        """Effective Wind Protection threshold for one window: the zone's own,
        or lower when one of its covers is also assigned elsewhere with a lower
        one (the single Safety sender must not drop the stricter assignment)."""
        threshold = self._wind_threshold_ms
        cover_group = self.cover_groups.get(window.cover_group_id)
        if self._cover_ownership is None or cover_group is None:
            return threshold
        for cover in cover_group.cover_ids:
            floor = self._cover_ownership.wind_floor(
                self.config_entry.entry_id, window.id, cover)
            if floor is not None:
                threshold = min(threshold, floor)
        return threshold

    def _wind_band_threshold_ms(self) -> float:
        """Threshold of the zone-wide wind band: the lowest one of the windows
        that have wind protection.  A zone without any such window keeps the
        default, so its band (and the refreshes it triggers) does not depend on
        a configured threshold."""
        return min(
            (self._window_wind_threshold_ms(window) for window in self.windows.values()
             if self._window_wind_enabled(window)),
            default=DEFAULT_WIND_THRESHOLD_MS,
        )

    def _wind_thresholds_crossed(self, effective_ms: float | None) -> int:
        """How many distinct window thresholds the wind is at or above.  Normally
        a zone has one; a shared cover can give some windows a lower one, and
        then reaching the higher one changes no band although it must still act."""
        if effective_ms is None:
            return 0
        return len({
            threshold for threshold in (
                self._window_wind_threshold_ms(window) for window in self.windows.values()
                if self._window_wind_enabled(window))
            if effective_ms >= threshold
        })

    def _sunless_tier1_relevant(
        self,
        window: WindowConfig,
        window_id: str,
        zone: ZoneConfig,
        *,
        weather_inputs: Any,
        rain_status: _RainStatus,
        absence_active: bool,
        current_state: ShadingState,
    ) -> bool:
        """Whether this window needs Tier-1 evaluation although sun data is unusable.

        True when a Storm/Wind/Rain release hold of this window is still latched
        (so the safety state must keep being maintained and eventually released
        by the normal hold logic), or when a Tier-1 guard fires right now.  Uses
        the same WindowDecisionInput builder and TierOrchestrator.evaluate_tier1
        as the normal path, with no exposure / sun input at all.  Pure with
        respect to coordinator state (the holds are only read).
        """
        for holds in (self._storm_holds, self._wind_holds, self._rain_holds):
            hold = holds.get(window_id)
            if hold is not None and hold.is_held:
                return True

        rain_enabled, rain_safe_internal, rain_delay_min = self._window_rain_config(window)
        probe = build_window_decision_input(
            window=window,
            zone=zone,
            global_defaults=self.global_defaults,
            shade_position_defaults=self.shade_position_defaults,
            lifecycle_config=self._lifecycle_config,
            lifecycle_state=self._lifecycle_state,
            absence_active=absence_active,
            current_shading_state=current_state,
            outdoor_temp_c=None,
            indoor_temp_c=None,
            exposure=None,
            is_in_solar_sector=False,
            comfort_config=self._comfort_config,
            wind_speed_ms=weather_inputs.wind_speed,
            wind_gust_ms=weather_inputs.wind_gust,
            weather_condition=weather_inputs.weather_condition_enum,
            storm_protection_enabled=self._storm_protection_enabled,
            wind_protection_enabled=self._window_wind_enabled(window),
            wind_threshold_ms=self._window_wind_threshold_ms(window),
            rain_status=rain_status,
            rain_protection_enabled=rain_enabled,
            rain_safe_position=rain_safe_internal,
            rain_release_delay_min=rain_delay_min,
        )
        return self._tier_orchestrator.evaluate_tier1(probe) is not None

    def async_setup_sun_listener(self, entry: ConfigEntry) -> None:
        """Re-evaluate immediately when sun.sun becomes usable or unusable.

        sun.sun changes every minute (azimuth/elevation attributes), so this
        reacts ONLY to a change of USABILITY (numeric azimuth + elevation
        present, see _sun_position_from_state), never to the regular updates:

          * usable -> unusable: bump the dispatch generation and signal a
            running comfort dispatch, so a normal plan that was computed with
            sun data cannot keep executing while the sun is gone; then refresh,
            which evaluates Tier-1 Safety without the sun at once.
          * unusable -> usable: request a refresh so the normal pipeline runs a
            completely fresh evaluation right away (every cycle recomputes from
            current inputs; nothing from before the outage is replayed -- the
            only plan that could have survived, an in-flight one, was
            invalidated at the first transition above).

        Idempotent: a repeated setup first cancels the previous subscription;
        teardown is also registered with entry.async_on_unload.
        """
        self.async_teardown_sun_listener()

        def _request_sun_refresh(sun_lost: bool) -> None:
            if sun_lost:
                self._dispatch_generation += 1
                if self._active_dispatch_cancellation is not None:
                    self._active_dispatch_cancellation.set()
            self._request_refresh(entry, "smartshading_sun_refresh")

        @callback
        def _on_sun_change(event: Event) -> None:
            was_usable = _sun_position_from_state(event.data.get("old_state")) is not None
            is_usable = _sun_position_from_state(event.data.get("new_state")) is not None
            if was_usable is is_usable:
                return
            _request_sun_refresh(sun_lost=was_usable and not is_usable)

        self._unsub_sun_listener = async_track_state_change_event(
            self.hass, "sun.sun", _on_sun_change
        )
        entry.async_on_unload(self.async_teardown_sun_listener)

        # Catch-up: a usability change that happened after the first refresh read
        # sun.sun but before this subscription existed would otherwise wait for
        # the next periodic cycle.
        now_usable = _sun_position_from_state(self.hass.states.get("sun.sun")) is not None
        if self._last_sun_usable is not None and now_usable is not self._last_sun_usable:
            _request_sun_refresh(sun_lost=self._last_sun_usable and not now_usable)

    def async_teardown_sun_listener(self) -> None:
        """Cancel the sun.sun state listener.  Idempotent."""
        unsub, self._unsub_sun_listener = self._unsub_sun_listener, None
        if unsub is not None:
            unsub()

    def _relies_on_wind_measurement(self) -> bool:
        """Does this zone move at least one cover on the awning wind rule?

        A window counts when wind protection applies to it, the zone's Active
        Control is on, and the window may send Safety commands to one of its
        covers.  So a cover assigned several times is reported by its one
        sender only, and a quarantined cover (reported by its own repair) not
        at all."""
        return any(
            self._window_wind_enabled(window) and self._window_may_move_for_safety(window)
            for window in self.windows.values()
        )

    def _window_may_move_for_safety(self, window: WindowConfig) -> bool:
        """Active Control is on and the window may send Safety commands to a cover."""
        if window.zone_id not in self.zones:
            return False
        if not self.effective_zone_execution(window.zone_id).active_control_enabled:
            return False
        return bool(self._dispatchable_cover_ids(window, True))

    def _sync_wind_degraded(self, weather_inputs: Any, held_windows: set[str] | None) -> None:
        """Make an unusable dedicated wind sensor visible while other wind data
        remains (Repairs only, isolated like _sync_wind_availability).

        ``held_windows``: the windows whose wind or storm hold the cycle has just
        found to be kept only because the dedicated sensor has no value.  None
        from a caller that has not evaluated the holds."""
        try:
            status = weather_inputs.wind_source_status
            unusable: list[str] = []
            for entity, key in ((self._wind_speed_sensor_id, "sensor"),
                                (self._wind_gust_sensor_id, "gust_sensor")):
                if (entity is not None and entity not in unusable
                        and status.get(key) not in (None, WIND_MEASURED)):
                    unusable.append(entity)
            relies = bool(unusable) and self._relies_on_wind_measurement()
            hold_blocked = None if held_windows is None else any(
                self._window_may_move_for_safety(self.windows[window_id])
                for window_id in held_windows
            )
            now = dt_util.utcnow()
            if unusable and (relies or hold_blocked):
                self._wind_degraded_since = self._wind_degraded_since or now
            elif not unusable or hold_blocked is not None:
                self._wind_degraded_since = None
                self._wind_degraded_escalated = False
            escalated = async_sync_wind_degraded_issue(
                self.hass, self.config_entry.entry_id,
                zone_name=self.config_entry.title, unusable=unusable,
                since=self._wind_degraded_since, now=now, relies=relies,
                measured=(weather_inputs.wind_speed is not None
                          or weather_inputs.wind_gust is not None),
                hold_blocked=hold_blocked,
                may_resurface=not self._wind_degraded_escalated,
            )
            self._wind_degraded_escalated = self._wind_degraded_escalated or escalated
        except Exception:  # visibility only: must never disturb safety
            log = _LOGGER.debug if self._wind_degraded_failing else _LOGGER.warning
            self._wind_degraded_failing = True
            log("SmartShading: could not update the wind sensor repair (non-fatal)",
                exc_info=True)
        else:
            if held_windows is not None:
                self._wind_degraded_failing = False

    def _sync_wind_availability(self, weather_inputs: Any) -> None:
        """Make missing wind measurements visible (Repairs only).

        Runs inside the evaluation cycle and the wind listener, but is no part of
        either: any error in it is logged (once until it works again) and never
        reaches the wind evaluation, the band processing or a dispatch."""
        try:
            entities: list[str] = []
            for candidate in (self._wind_speed_sensor_id, self._wind_gust_sensor_id,
                              self._weather_entity_id):
                if candidate is not None and candidate not in entities:
                    entities.append(candidate)
            relies = self._relies_on_wind_measurement()
            lost = (
                relies
                and bool(entities)
                and weather_inputs.wind_speed is None
                and weather_inputs.wind_gust is None
            )
            async_sync_wind_source_missing_issue(
                self.hass, self.config_entry.entry_id,
                zone_name=self.config_entry.title, missing=relies and not entities,
            )
            now = dt_util.utcnow()
            # Kept up to date before the registry is touched, so a registry error
            # on recovery cannot leave an old loss behind.
            self._wind_lost_since = (self._wind_lost_since or now) if lost else None
            async_sync_wind_availability_issue(
                self.hass, self.config_entry.entry_id,
                zone_name=self.config_entry.title, entities=entities,
                lost_since=self._wind_lost_since, now=now,
            )
        except Exception:  # visibility only: must never disturb safety
            log = _LOGGER.debug if self._wind_visibility_failing else _LOGGER.warning
            self._wind_visibility_failing = True
            log("SmartShading: could not update the wind measurement repair (non-fatal)",
                exc_info=True)
        else:
            self._wind_visibility_failing = False

    def _sync_no_position_issue(self) -> None:
        """Name the covers of this zone that cannot be moved (Repairs only, isolated
        like _sync_wind_availability).  Only covers the zone is supposed to move."""
        try:
            covers: list[str] = []
            for window in self.windows.values():
                if (
                    window.zone_id in self.zones
                    and self.effective_zone_execution(window.zone_id).active_control_enabled
                ):
                    covers += [
                        c for c in self._owned_cover_ids(window, True) if c not in covers]
            self._no_position_issue.sync(
                self.hass, zone_name=self.config_entry.title, covers=covers,
                now=dt_util.utcnow())
        except Exception:  # visibility only: must never disturb safety
            _LOGGER.debug(
                "SmartShading: could not update the cover repair (non-fatal)", exc_info=True)

    def _wind_band_of_inputs(self, weather_inputs: Any) -> tuple[WindBand, float | None]:
        return classify_wind_band(
            wind_speed_ms=weather_inputs.wind_speed,
            wind_gust_ms=weather_inputs.wind_gust,
            condition=weather_inputs.weather_condition_enum,
            wind_threshold_ms=self._wind_band_threshold_ms(),
            storm_wind_threshold_ms=DEFAULT_STORM_WIND_THRESHOLD_MS,
        )

    def async_setup_wind_listener(self, entry: ConfigEntry) -> None:
        """Re-evaluate immediately when the wind situation changes band.

        Watches every entity that feeds the wind reading (the wind sensor, a gust
        sensor if one is set, and the weather entity whose attributes and storm
        condition are the fallback).  Storm uses the same sensor with a higher
        threshold, so one listener covers both.  Only a change of the BAND
        (clear / wind / storm / unknown, computed with the exact rules the
        evaluators use) matters; wobbling inside a band, or a clear<->unknown
        flip, produces no refresh.

          * into a higher band (clear/unknown -> wind/storm, wind -> storm): bump
            the dispatch generation and signal the running comfort plan, so older
            normal plans of THIS coordinator cancel themselves, then refresh
            immediately (bypassing the debouncer cooldown).
            Other zones' plans end when the resulting Safety request enters the
            global admission (A2 safety epoch).
          * leaving wind/storm (to a lower band or to unknown): refresh so the
            release hold and the data-missing hold are evaluated promptly; the
            plan stays valid (the hold keeps the safety state).

        Non-urgent refreshes (leaving a band) go through the coordinator's
        debouncer, which coalesces bursts; urgent ones occur only on a real band
        increase, so they cannot flood.
        Missing, unavailable or non-numeric readings normalize to "no value"
        (never a trigger by themselves; the release holds keep an active safety
        state through them).  Idempotent: a repeated setup first removes the
        previous subscription; teardown is also registered with
        entry.async_on_unload.  Catch-up: a dangerous band that already exists at
        setup, but that the last evaluation did not see, is handled at once.
        """
        self.async_teardown_wind_listener()
        entity_ids = []
        for candidate in (self._wind_speed_sensor_id, self._wind_gust_sensor_id,
                          self._weather_entity_id):
            if candidate is not None and candidate not in entity_ids:
                entity_ids.append(candidate)
        if not entity_ids:
            return

        stats = self._wind_listener_stats

        def _request_wind_refresh(trigger: str, raised: bool) -> None:
            stats["last_trigger"] = trigger
            if raised:
                stats["plan_invalidations"] += 1
                self._dispatch_generation += 1
                if self._active_dispatch_cancellation is not None:
                    self._active_dispatch_cancellation.set()
            stats["refreshes_requested"] += 1
            # Entering a dangerous band is urgent: it is evaluated now instead
            # of sitting behind the debouncer's 10 s cooldown (which can also
            # drop a request while a refresh is in flight).  Leaving a band is
            # not urgent and uses the debouncer.
            self._request_refresh(
                entry,
                "smartshading_wind_refresh_now" if raised else "smartshading_wind_refresh",
                urgent=raised, trigger=trigger if raised else None)

        def _evaluate_band(trigger: str) -> None:
            _inputs = self._read_weather_inputs()
            new_band, effective = self._wind_band_of_inputs(_inputs)
            self._last_wind_sources = dict(_inputs.wind_source_status)
            # On every state change, so a returning measurement closes the
            # repair at once (clear <-> unknown requests no refresh).
            self._sync_wind_availability(_inputs)
            self._sync_wind_degraded(_inputs, None)
            old_band = self._last_wind_band
            self._last_wind_effective_ms = effective
            stats["last_band"] = new_band.value
            crossed = self._wind_thresholds_crossed(effective)
            previously_crossed, self._last_wind_crossed = self._last_wind_crossed, crossed
            if new_band is old_band:
                if new_band is WindBand.WIND and crossed > previously_crossed:
                    _request_wind_refresh(trigger, raised=True)
                return
            self._last_wind_band = new_band
            stats["band_changes"] += 1
            dangerous = (WindBand.WIND, WindBand.STORM)
            rank = {WindBand.UNKNOWN: 0, WindBand.CLEAR: 0, WindBand.WIND: 1, WindBand.STORM: 2}
            old_rank = rank.get(old_band, 0)
            if rank[new_band] > old_rank:
                _request_wind_refresh(trigger, raised=True)
            elif old_band in dangerous or new_band in dangerous:
                _request_wind_refresh(trigger, raised=False)
            # clear <-> unknown without an active band: nothing to do.

        @callback
        def _on_wind_change(event: Event) -> None:
            stats["events"] += 1
            _evaluate_band(f"state_change:{event.data.get('entity_id')}")

        self._unsub_wind_listener = async_track_state_change_event(
            self.hass, entity_ids, _on_wind_change
        )
        entry.async_on_unload(self.async_teardown_wind_listener)

        # Catch-up (see docstring): the band the first refresh evaluated is
        # remembered in _last_wind_band; a differing, dangerous band right now
        # was missed between that read and this subscription.
        _evaluate_band("setup_catch_up")

    def async_teardown_wind_listener(self) -> None:
        """Cancel the wind/storm state listener.  Idempotent."""
        unsub, self._unsub_wind_listener = self._unsub_wind_listener, None
        if unsub is not None:
            unsub()

    def async_setup_rain_listener(self, entry: ConfigEntry) -> None:
        """Re-evaluate immediately when the configured rain entity changes status.

        Without this, a rain start is only seen on the next periodic cycle (up to
        ~5 minutes), and a not-yet-sent normal plan computed before the rain
        started could still extend a cover.  The listener reacts only to a real
        change of the NORMALIZED rain status (a numeric sensor wobbling inside
        RAINING produces no refresh):

          * any -> RAINING: bump the dispatch generation first, so intents of an
            older normal plan of THIS coordinator that are still waiting for the
            global dispatch slot cancel themselves (safety intents are exempt),
            then request a refresh through the normal debouncer.
          * RAINING -> anything else: request a refresh so the release hold /
            dry cooldown is evaluated promptly.  No generation bump: nothing in
            the old plan is invalidated by rain ending (RAIN_SAFE keeps its
            hold), so already-planned commands stay valid.
          * DRY <-> UNKNOWN: neither triggers the evaluator, nothing to do.

        This invalidates the old plan of the same coordinator only.  It does not
        remove intents that other zones already queued in the global dispatch
        lock (plain FIFO); the rain command waits behind them like wind/storm.

        Active Control off still yields recommendation-only: the refresh runs
        the normal pipeline and CommandFilter sends nothing.  A missing,
        unavailable or invalid entity normalizes to UNKNOWN (fail-safe: never a
        trigger).  Idempotent: a repeated setup first cancels the previous
        subscription, and teardown (also registered with entry.async_on_unload)
        removes it.
        """
        self.async_teardown_rain_listener()
        entity_id = self._rain_sensor_id
        if entity_id is None:
            return

        def _request_rain_refresh(raining_started: bool) -> None:
            if raining_started:
                # Old, not yet sent normal plans of this coordinator are
                # invalidated; a comfort dispatch that is still running is
                # signalled right here (see _on_presence_change for why the
                # refresh below cannot reach it on its own).
                self._dispatch_generation += 1
                if self._active_dispatch_cancellation is not None:
                    self._active_dispatch_cancellation.set()
            # Rain starting is a rise into Safety: evaluated now.  Rain ending
            # only starts the release hold: debounced.
            self._request_refresh(
                entry, "smartshading_rain_refresh", urgent=raining_started,
                trigger="rain_started" if raining_started else None)

        @callback
        def _on_rain_change(event: Event) -> None:
            old_status = self._rain_status_of_state(event.data.get("old_state"))
            new_status = self._rain_status_of_state(event.data.get("new_state"))
            if new_status is old_status:
                return
            if new_status is _RainStatus.RAINING:
                _request_rain_refresh(True)
            elif old_status is _RainStatus.RAINING:
                _request_rain_refresh(False)

        self._unsub_rain_listener = async_track_state_change_event(
            self.hass, entity_id, _on_rain_change
        )
        entry.async_on_unload(self.async_teardown_rain_listener)

        # Catch-up: rain that started after the first refresh read the sensor but
        # before this subscription existed would otherwise wait for the next poll.
        if (
            self._rain_status_of_state(self.hass.states.get(entity_id)) is _RainStatus.RAINING
            and self._last_rain_status is not _RainStatus.RAINING
        ):
            _request_rain_refresh(True)

    def async_teardown_rain_listener(self) -> None:
        """Cancel the rain-sensor state listener.  Idempotent."""
        unsub, self._unsub_rain_listener = self._unsub_rain_listener, None
        if unsub is not None:
            unsub()

    def async_setup_solar_sensor_wait(self, entry: ConfigEntry) -> None:
        """Evaluate as soon as the wait for the first solar sensor value ends.

        Glare (and a morning opening it could reverse) waits after a start, see
        _update_solar_sensor_startup_wait().  The first value, or the time limit,
        ends the wait and requests one normal evaluation instead of leaving it to
        the next periodic cycle.  Nothing is armed when no wait is running.
        Idempotent; teardown is also registered with entry.async_on_unload."""
        self.async_teardown_solar_sensor_wait()
        sensor_id = self._solar_radiation_sensor_id
        if sensor_id is None or not self._solar_first_value_pending:
            return

        @callback
        def _end_wait(_now: datetime | None = None) -> None:
            self.async_teardown_solar_sensor_wait()
            self._solar_first_value_pending = False
            self._request_refresh(entry, "smartshading_solar_sensor_wait")

        @callback
        def _on_solar_change(_event: Event) -> None:
            if self._read_value(sensor_id, None) is not None:
                _end_wait()

        # Catch-up: a value that arrived between the first refresh and this call.
        if self._read_value(sensor_id, None) is not None:
            _end_wait()
            return
        elapsed = _monotonic() - self._solar_wait_started_mono
        self._unsub_solar_sensor_wait = [
            async_track_state_change_event(self.hass, sensor_id, _on_solar_change),
            async_call_later(self.hass, max(0.0, SOLAR_SENSOR_STARTUP_WAIT_S - elapsed), _end_wait),
        ]
        entry.async_on_unload(self.async_teardown_solar_sensor_wait)

    def async_teardown_solar_sensor_wait(self) -> None:
        """Cancel the solar sensor listener and its time limit.  Idempotent."""
        unsubs, self._unsub_solar_sensor_wait = self._unsub_solar_sensor_wait, []
        for unsub in unsubs:
            unsub()

    # ------------------------------------------------------------------
    # Lifecycle schedule-boundary immediate refresh (v1.1.0-beta.7)
    # ------------------------------------------------------------------

    def _next_lifecycle_boundary(
        self, now_local: datetime
    ) -> tuple[datetime, str] | None:
        """Soonest upcoming lifecycle boundary with a known time, or None.

        Considers night start and morning release whenever their trigger uses a
        time (FIXED_TIME or BOTH): the configured one, or the sun event that
        replaces it, as sun.sun reports it now.  Sun-elevation-only triggers have
        no clock boundary (the periodic cycle covers them).  Looks ahead up to
        8 local days so weekday/weekend profiles are honoured.
        """
        config = self._lifecycle_config
        night_time_based = config.night_enabled and config.night_trigger in (
            NightTrigger.FIXED_TIME, NightTrigger.BOTH)
        morning_time_based = config.morning_enabled and config.morning_trigger in (
            MorningTrigger.FIXED_TIME, MorningTrigger.BOTH)
        if not night_time_based and not morning_time_based:
            return None
        best: tuple[datetime, str] | None = None
        if config.night_sun_event is not None or config.morning_sun_event is not None:
            sun_state = self.hass.states.get("sun.sun")
            sun_position = _sun_position_from_state(sun_state)
            best = min(self.lifecycle_engine.sun_event_boundaries(
                now_local, sun_position.elevation if sun_position is not None else None,
                config, _sun_event_times_from_state(sun_state)), default=None)
            # The event replaces the configured time.
            night_time_based = night_time_based and config.night_sun_event is None
            morning_time_based = morning_time_based and config.morning_sun_event is None
        for day_offset in range(0, 8):
            day = now_local + timedelta(days=day_offset)
            # The night plan changes with the evening, not with the date: ask late for
            # the day's own night, and early for one after midnight that the evening
            # before still has to start.
            profile = self.lifecycle_engine.active_profile(
                day.replace(hour=23, minute=59), config)
            early = self.lifecycle_engine.active_profile(day.replace(hour=0, minute=0), config)
            for fixed_time, reason, enabled in (
                (profile.night_fixed_time, "night_start", night_time_based),
                (early.night_fixed_time if early.night_after_midnight else None,
                 "night_start", night_time_based),
                (profile.morning_fixed_time, "morning_release", morning_time_based),
            ):
                if not enabled or fixed_time is None:
                    continue
                candidate = day.replace(
                    hour=fixed_time.hour, minute=fixed_time.minute,
                    second=fixed_time.second, microsecond=0)
                if candidate > now_local and (best is None or candidate < best[0]):
                    best = (candidate, reason)
        return best

    def async_setup_lifecycle_boundary_timer(self, entry: ConfigEntry) -> None:
        """Register the lifecycle-boundary timer and its one-time teardown.

        Night start and morning release are time-based core functions: they must
        fire at (practically) the configured minute, not up to one periodic cycle
        (5 min) later.  A single point-in-time timer is scheduled at the next
        boundary (a fixed time or a sun event); on firing it requests an immediate
        refresh and reschedules the following boundary.  The refresh only RE-EVALUATES — the
        lifecycle engine, NightContactHold, CommandFilter, safety and the global
        dispatch serialisation are unchanged.  Per-coordinator (per-zone), so
        zones with different times are independent; the dispatch stays globally
        serialised.  Re-registered on reload/options change via entry setup.
        """
        entry.async_on_unload(self.async_teardown_lifecycle_boundary_timer)
        self._lifecycle_boundary_timer_on = True
        self._schedule_next_lifecycle_boundary()

    def _follow_sun_event_boundary(self, now_local: datetime) -> None:
        """Schedule the boundary again when it depends on a sun event.

        sun.sun only knows the next occurrence, and its time shifts from day to day,
        so every evaluation reads it afresh.  Nothing before the setup of the timer or
        after its teardown."""
        config = self._lifecycle_config
        if self._lifecycle_boundary_timer_on and (
            config.night_sun_event is not None or config.morning_sun_event is not None
        ):
            self._schedule_next_lifecycle_boundary(now_local)

    def _schedule_next_lifecycle_boundary(self, now_local: datetime | None = None) -> None:
        """Cancel any pending boundary timer and schedule the next one."""
        if self._unsub_lifecycle_boundary is not None:
            self._unsub_lifecycle_boundary()
            self._unsub_lifecycle_boundary = None
        self._next_lifecycle_boundary_utc = None
        self._next_lifecycle_boundary_reason = None
        try:
            nxt = self._next_lifecycle_boundary(
                dt_util.now() if now_local is None else now_local)
        except Exception:  # never let scheduling break the coordinator
            _LOGGER.warning("SmartShading: lifecycle boundary computation failed",
                            exc_info=True)
            return
        if nxt is None:
            return
        when_local, reason = nxt
        self._next_lifecycle_boundary_utc = dt_util.as_utc(when_local)
        self._next_lifecycle_boundary_reason = reason

        # Lazy HA import (matches forecast_scheduler): keeps the module-level
        # import surface unchanged so importing the coordinator never requires
        # this helper to be stubbed.
        from homeassistant.helpers.event import async_track_point_in_time

        @callback
        def _on_boundary(_fire_time: datetime) -> None:
            self._unsub_lifecycle_boundary = None
            self._last_lifecycle_boundary_refresh_utc = dt_util.utcnow()
            # Bump generation so any stale queued intent self-cancels, refresh now.
            self._dispatch_generation += 1
            # Lifecycle-Boundary Preemption: see the matching comment in
            # _on_presence_change (coordinator.py) for the full rationale —
            # signal the SAME, already-existing cross-cycle cancellation here,
            # at the only point this callback can actually reach a still-
            # running comfort dispatch, so the boundary's own documented
            # "practically at the configured minute" guarantee is not
            # silently degraded to the periodic (up to 5 min) fallback by
            # the Debouncer's execute_lock dropping a deferred refresh.
            if self._active_dispatch_cancellation is not None:
                self._active_dispatch_cancellation.set()
            # T15: tied to the config entry so HA cancels it on unload.
            # T17: also coordinator-tracked (see async_shutdown()).
            self._create_tracked_background_task(
                self.config_entry, self.async_request_refresh(),
                "smartshading_lifecycle_boundary_refresh",
            )
            # Schedule the following boundary (exceptions must not break the chain).
            try:
                self._schedule_next_lifecycle_boundary()
            except Exception:
                _LOGGER.warning(
                    "SmartShading: rescheduling lifecycle boundary failed",
                    exc_info=True)

        self._unsub_lifecycle_boundary = async_track_point_in_time(
            self.hass, _on_boundary, self._next_lifecycle_boundary_utc)

    # ------------------------------------------------------------------
    # DT-2: exact absence activation deadline
    # ------------------------------------------------------------------

    def _sync_absence_deadline_timer(self, absence_active: bool) -> None:
        """Keep exactly one timer on the pending absence deadline, or none.

        Called once per evaluation with the debouncer's verdict.  While an absence is
        counting but not yet active, a single point-in-time timer sits on
        ``absent_since + absence_delay_min`` and, when it fires, only requests a normal
        evaluation (the same path as a presence change, no generation bump, no
        cancellation of running work, no direct command).  Present, already active,
        undeterminable (the debouncer was reset) or unloading: no timer.  An unchanged
        deadline keeps its timer, so repeated evaluations never stack timers."""
        since = self._presence_debouncer.absent_since
        if self._unloading or absence_active or since is None:
            self._cancel_absence_deadline_timer()
            return
        deadline = dt_util.as_utc(since + timedelta(minutes=self._absence_delay_min))
        if self._unsub_absence_deadline is not None and self._absence_deadline_utc == deadline:
            return
        self._cancel_absence_deadline_timer()
        try:  # never let scheduling break an evaluation (same rule as the lifecycle boundary)
            self._arm_absence_deadline_timer(deadline)
        except Exception:
            _LOGGER.warning("SmartShading: arming the absence deadline timer failed", exc_info=True)

    def _arm_absence_deadline_timer(self, deadline: datetime) -> None:
        from homeassistant.helpers.event import async_track_point_in_time

        token = deadline

        @callback
        def _on_deadline(_fire_time: datetime) -> None:
            # A callback that outlived its timer (cancelled or replaced) does nothing.
            if self._absence_deadline_utc != token or self._unsub_absence_deadline is None:
                return
            self._unsub_absence_deadline = None
            self._absence_deadline_utc = None
            stats = self._absence_deadline_stats
            stats["fired"] += 1
            stats["last_fired_utc"] = dt_util.utcnow()
            self._request_refresh(self.config_entry, "smartshading_absence_deadline")

        self._absence_deadline_utc = deadline
        self._unsub_absence_deadline = async_track_point_in_time(self.hass, _on_deadline, deadline)
        self._absence_deadline_stats["armed"] += 1
        self._absence_deadline_stats["last_armed_utc"] = dt_util.utcnow()

    def _cancel_absence_deadline_timer(self) -> None:
        """Cancel the absence-deadline timer.  Idempotent."""
        if self._unsub_absence_deadline is None:
            return
        self._unsub_absence_deadline()
        self._unsub_absence_deadline = None
        self._absence_deadline_utc = None
        self._absence_deadline_stats["cancelled"] += 1
        self._absence_deadline_stats["last_cancelled_utc"] = dt_util.utcnow()

    def async_teardown_lifecycle_boundary_timer(self) -> None:
        """Cancel the pending lifecycle-boundary timer.  Idempotent."""
        self._lifecycle_boundary_timer_on = False
        if self._unsub_lifecycle_boundary is not None:
            self._unsub_lifecycle_boundary()
            self._unsub_lifecycle_boundary = None
        self._next_lifecycle_boundary_utc = None
        self._next_lifecycle_boundary_reason = None

    # ------------------------------------------------------------------
    # Zone execution config API (Step 9G11)
    # ------------------------------------------------------------------

    def effective_zone_execution(self, zone_id: str) -> ZoneExecutionConfig:
        """Return the current (possibly switch-overridden) ZoneExecutionConfig.

        Priority: runtime switch override > zone.execution from config.
        """
        override = self._zone_execution_overrides.get(zone_id)
        if override is not None:
            return override
        zone = self.zones.get(zone_id)
        if zone is not None:
            return zone.execution
        return ZoneExecutionConfig()

    async def async_set_zone_learning_enabled(
        self, zone_id: str, enabled: bool
    ) -> None:
        """Toggle Learning Mode (learning_enabled) for a zone; persist + refresh.

        When turned OFF, any active experiment for the zone is logically aborted
        (authority removed immediately; no proactive inverse command).  Stored
        learned models, shadow proposals and experiment history are preserved.
        Deterministic control may continue if active control stays enabled.
        """
        current = self.effective_zone_execution(zone_id)
        _state_actually_changed = enabled != current.learning_enabled
        self._zone_execution_overrides[zone_id] = ZoneExecutionConfig(
            learning_enabled=enabled,
            active_control_enabled=current.active_control_enabled,
        )
        # Push the new switch state to HA immediately. CoordinatorEntity is
        # push-only (should_poll=False), so without this the Learning Mode
        # switch would show no state_changed event until the full refresh below
        # completes (which can take several seconds for a busy zone) — long
        # enough that the frontend reverts its optimistic toggle back to the old
        # value and then flips again once the real update finally arrives,
        # producing a visible flicker. effective_zone_execution() already
        # reflects the new value synchronously, so this only pushes the correct,
        # already-true state; it does not touch coordinator.data or dispatch.
        self.async_update_listeners()
        if not enabled:
            _disable_now = dt_util.utcnow()
            try:
                self._abort_zone_experiment(zone_id, "learning_mode_disabled", _disable_now)
            except Exception:
                _LOGGER.warning("Learning: experiment abort on learning-disable failed for %s", zone_id)
            try:
                # Adoptions are preserved but suspended (authority removed at
                # runtime; no proactive inverse command).
                self._suspend_zone_adoptions(zone_id, "learning_mode_off", _disable_now)
            except Exception:
                _LOGGER.warning("Learning: adoption suspend on learning-disable failed for %s", zone_id)
            try:
                # P10: route through the differentiated invalidation matrix so the
                # behaviour-mode-away semantics (suspend strategy + position
                # authority, preserve history) are applied with stable reason codes.
                self.apply_config_change_invalidation(
                    zone_id, _CI_CHANGE_MODE_AWAY, _disable_now)
            except Exception:
                _LOGGER.warning("Learning: config-change invalidation failed for %s", zone_id)
            if _state_actually_changed:
                try:
                    self._interrupt_zone_pending_outcomes(zone_id)
                except Exception:
                    _LOGGER.warning(
                        "Learning: pending-outcome interruption on learning-disable failed for %s", zone_id)
        elif _state_actually_changed:
            try:
                self._reconcile_zone_pending_outcomes_on_resume(zone_id, dt_util.utcnow())
            except Exception:
                _LOGGER.warning(
                    "Learning: pending-outcome reconciliation on learning-enable failed for %s", zone_id)
        self._persist_zone_controls()
        if _state_actually_changed:
            # Event-Triggered Comfort Preemption (same pattern as f71c71e /
            # 69224fd / d6a92ce). A still-running plan baked in the OLD
            # learning_enabled value (learned vs. neutral AdaptiveProfile,
            # chosen once per window at Pass-1); without this, a not-yet-
            # dispatched item would keep the stale target. Coordinator-wide
            # generation/cancellation, gated on an actual value change so
            # redundant ON->ON / OFF->OFF calls never preempt.
            self._dispatch_generation += 1
            if self._active_dispatch_cancellation is not None:
                self._active_dispatch_cancellation.set()
        await self.async_request_refresh()

    def _interrupt_zone_pending_outcomes(self, zone_id: str) -> None:
        """Learning ON->OFF: mark every open PendingOutcome for this zone's
        windows as interrupted, via the same `_interrupted_decision_keys`
        mechanism `_restore_pending_outcomes` already uses for restart
        interruptions. Marking only -- no removal, no invalidation here, no
        synthetic outcome, no other zone touched, no learning data deleted.
        Every existing resolution call site (`_store_outcome` and its six
        `resolve_outcome()` callers) already reads this key set, so once the
        marked pending is eventually resolved, it will correctly receive
        `observation_interrupted=True` -- downgrading its resolution status
        to "interrupted_partial" and discounting its score instead of a
        clean "complete" -- without any new gating logic at resolution time.
        """
        for window_id, window in self.windows.items():
            if window.zone_id != zone_id:
                continue
            pending = self._pending_outcomes.get(window_id)
            if pending is not None:
                self._interrupted_decision_keys.add((window_id, pending.decision_timestamp))

    def _reconcile_zone_pending_outcomes_on_resume(self, zone_id: str, now: datetime) -> None:
        """Learning OFF->ON: for every open, interrupted PendingOutcome of this
        zone, decide -- same threshold shape as `_restore_pending_outcomes`'s
        restart-interruption gate (observation delay + grace) -- whether it
        can still resolve later, or must be invalidated now.

        Still within delay+grace: left queued and marked interrupted; the
        normal per-cycle timeout sweep (coordinator.py ~4926) resolves it
        once due, already discounted via the interrupted-keys mechanism
        above -- no action needed here.

        Delay+grace already exceeded: removed from the queue before the
        normal sweep gets a chance to resolve it with stale present-moment
        sensor data, and the underlying decision is marked invalidated via
        the existing `mark_decision_invalidated` mechanism (same one
        `_restore_pending_outcomes` uses) -- no synthetic outcome, no
        model/confidence/experiment/adoption effect.

        Deadline decision (delay source + grace) is `_pending_observation_
        deadline_exceeded` -- the SAME shared decision `_restore_pending_
        outcomes` uses, so the two can never drift apart -- and the same
        stable invalidation reason (`observation_interrupted_too_long`) is
        reused, since no consumer distinguishes restart from toggle
        interruption.
        """
        for window_id, window in self.windows.items():
            if window.zone_id != zone_id:
                continue
            pending = self._pending_outcomes.get(window_id)
            if pending is None:
                continue
            key = (window_id, pending.decision_timestamp)
            if key not in self._interrupted_decision_keys:
                continue  # never interrupted while OFF -- nothing to reconcile
            if self._pending_observation_deadline_exceeded(pending, now):
                self._pending_outcomes.remove(window_id)
                self._interrupted_decision_keys.discard(key)
                try:
                    rec = self._learning_store.get_decision_by_timestamp(
                        window_id, pending.decision_timestamp
                    )
                    if rec is not None:
                        self._learning_store.mark_decision_invalidated(
                            window_id, rec.decision_id, "observation_interrupted_too_long"
                        )
                        self._request_important_save()
                except Exception:
                    pass

    async def async_set_zone_active_control_enabled(
        self, zone_id: str, enabled: bool
    ) -> None:
        """Toggle active_control_enabled for a zone; persist and refresh."""
        current = self.effective_zone_execution(zone_id)
        self._zone_execution_overrides[zone_id] = ZoneExecutionConfig(
            learning_enabled=current.learning_enabled,
            active_control_enabled=enabled,
        )
        # See the matching comment in async_set_zone_learning_enabled: push the
        # new switch state immediately so the frontend does not revert its
        # optimistic toggle while the (potentially multi-second) refresh below
        # is still running.
        self.async_update_listeners()
        if enabled:
            # When Active Control is turned ON, clear any existing manual
            # override AND suppress detection for the first cycle.
            #
            # WHY clear(): while AC was off, the override detector still ran
            # every coordinator cycle (there is no AC gate on tick()).  If the
            # cover was at a position that differed from SmartShading's target,
            # a ManualOverride was written to _active_overrides.  That stale
            # override would survive suppress_next_override_tick() — which only
            # prevents NEW detection; it does not touch _active_overrides — and
            # would be returned by detector.get() on the very first AC-on cycle,
            # causing the shading-state sensor to show MANUAL_OVERRIDE
            # immediately after the user enables AC.
            #
            # WHY suppress(): after clear(), the cover is likely still at a
            # non-target position.  On the first cycle SmartShading will issue a
            # move command but the cover has not moved yet.  Without suppress(),
            # the delta on that cycle would be detected as a NEW override.  The
            # one-shot suppression bridges that gap.
            for window_id, window in self.windows.items():
                if window.zone_id == zone_id:
                    self._override_detector.clear(window_id)
                    self._override_detector.suppress_next_override_tick(window_id)
                    self._release_cover_stop_holds(window_id)
        self._persist_zone_controls()
        # Event-Triggered Comfort Preemption (same pattern as f71c71e /
        # 69224fd): a still-running comfort dispatch plan was built using
        # this zone's PREVIOUS active_control_enabled value baked into each
        # window's CommandFilterResult at Pass-1 time. Without invalidating
        # it here, a not-yet-dispatched item in that stale plan could keep
        # issuing cover commands for this zone using the old AUTOMATIC
        # decision even after the user just turned Active Control off — and
        # turning it back on could have its refresh silently dropped by the
        # Debouncer execute_lock exactly like presence/contact/lifecycle-
        # boundary already proven. _active_dispatch_cancellation/
        # _dispatch_generation are coordinator-wide (one comfort plan spans
        # all zones per cycle), so this necessarily invalidates the whole
        # current plan — the same granularity every other preemption path
        # already uses; unaffected zones are simply recomputed to their
        # already-correct target on the next cycle.
        self._dispatch_generation += 1
        if self._active_dispatch_cancellation is not None:
            self._active_dispatch_cancellation.set()
        await self.async_request_refresh()

    async def async_clear_manual_override(self, window_id: str) -> bool:
        """Explicitly end an active Manual Override for one window
        (v1.2.0-beta.1, T10) — the user-facing action the MANUAL release
        strategy relies on ("the user clears it themselves").

        Safe to call for a window with no active override (no-op, returns
        False). This is the coordinator-level public API for that action;
        deliberately independent of any specific entry point (a future HA
        service or button can call this directly) — see
        models/manual_override.py's `source="service_call"` field, which
        already anticipated exactly this.
        """
        if window_id not in self.windows:
            return False
        now = dt_util.utcnow()
        active = self._override_detector.get(window_id, now)
        released_holds = self._release_cover_stop_holds(window_id)
        if active is None:
            if released_holds:
                await self.async_request_refresh()
            return bool(released_holds)
        zone_id = self.windows[window_id].zone_id
        if self.effective_zone_execution(zone_id).learning_enabled:
            try:
                self._learning_store.record_override(OverrideRecord(
                    timestamp=now,
                    window_id=window_id,
                    event_type="cleared_by_manual",
                    lifecycle_state=self._lifecycle_state.value,
                    override_position=active.override_position,
                    overridden_state=active.overridden_state,
                    overridden_position=active.overridden_position,
                    override_duration_min=(now - active.started_at).total_seconds() / 60,
                    outdoor_temp_c=None,
                    solar_radiation_wm2=None,
                    sun_azimuth=None,
                    sun_elevation=None,
                    solar_relative_azimuth=None,
                    weather_condition=None,
                    cloud_cover_pct=None,
                    raw_solar_radiation_wm2=None,
                    effective_exposure_wm2=None,
                    learned_solar_impact_factor=None,
                    decided_by=None,  # outside a coordinator cycle — no tier_decision
                ))
                self._mark_learning_dirty()
            except Exception:
                _LOGGER.warning("Learning: override 'cleared_by_manual' record failed for %s", window_id)
        # T10.1: recorded so the next per-cycle loop iteration reports this
        # window's manual_override_release_reason accurately (instead of
        # misreading the transition as a natural "timeout") and skips
        # recording a duplicate "expired" Learning event for it — see the
        # per-window loop's _explicit_clear_reason handling.
        self._explicit_override_clear_reasons[window_id] = "manual_service"
        self._override_detector.clear(window_id)
        self._override_detector.suppress_next_override_tick(window_id)
        await self.async_request_refresh()
        return True

    def _persist_zone_controls(self) -> None:
        """Write current zone execution overrides into config_entry.options."""
        zone_controls = {
            zone_id: {
                "learning_enabled": cfg.learning_enabled,
                "active_control_enabled": cfg.active_control_enabled,
            }
            for zone_id, cfg in self._zone_execution_overrides.items()
        }
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={**self.config_entry.options, "zone_controls": zone_controls},
        )

    def _set_morning_occurrence(
        self, window_id: str, occ: MorningOccurrence,
    ) -> None:
        """B3-010 R12: single write-path for self._morning_reconciliation.
        Whenever the written occurrence has reached a terminal state
        (dispatched/superseded/invalidated), also records
        self._morning_last_processed[window_id] = occ.occurrence_date --
        the minimal, restart/reload-safe marker the missed-Morning-event
        check (see the per-window loop) consults to know "today's Morning
        has already been fachlich handled for this window, do not treat a
        due trigger as missed again". Uses the OCCURRENCE's own
        occurrence_date, not `now`, so a cycle that crosses midnight still
        records the correct day. A `pending` write is a pure no-op for the
        marker (nothing has been decided yet)."""
        self._morning_reconciliation[window_id] = occ
        if occ.status != "pending":
            self._morning_last_processed[window_id] = occ.occurrence_date

    def _get_or_detect_capability(self, cover_entity_id: str) -> CoverCapability:
        """Detect once per cover entity and cache. Capabilities essentially
        never change at runtime.

        A cover without a usable state yet (its own integration connects after
        SmartShading has started) only gets the detector's conservative
        placeholder. That one is not cached: the cover is detected again until
        it reports a state. A cached capability survives a later outage."""
        capability = self._cover_capabilities.get(cover_entity_id)
        if capability is None:
            capability = self._capability_detector.detect(self.hass, cover_entity_id)
            state = self.hass.states.get(cover_entity_id)
            if state is not None and state.state not in ("unknown", "unavailable"):
                self._cover_capabilities[cover_entity_id] = capability
        return capability

    def _read_current_position(self, cover_entity_id: str) -> int | None:
        """Aufgabe 2: never raises - missing entity, missing attribute,
        `unknown`/`unavailable`, or a non-numeric value all become None.
        """
        state = self.hass.states.get(cover_entity_id)
        if state is None:
            return None
        value = WeatherEngine.parse_numeric_state(state.attributes.get("current_position"))
        if value is None:
            return None
        return max(0, min(100, round(value)))

    def _read_presence(self) -> bool:
        """Lifecycle Engine round, Aufgabe 3 (T5: policy-aware). True if the
        configured presence_policy considers the house "present". Never
        raises - a missing entity or one in `unknown`/`unavailable` counts
        neither as home nor as away (see engines/presence_engine.py).

        Delegates entity-state aggregation to evaluate_presence_policy()
        (pure, policy-aware) and applies the ONE policy-independent safety
        mapping here: PresenceReading.INDETERMINATE -> True (never falsely
        trigger absence from missing/unreadable data).
        Only a definitive ABSENT verdict returns False.  An absence that is
        already confirmed is kept by the caller while trackers are down.

        Stores the raw PresenceReading on self._cycle_presence_reading for
        diagnostics (see diagnostics_builder.py presence_summary) and for the
        F29 absence-release exception, which needs a definitive PRESENT.
        """
        if not self._presence_entity_ids:
            self._cycle_presence_reading = PresenceReading.INDETERMINATE
            return True

        raw_states = [self._read_raw_presence_state(eid) for eid in self._presence_entity_ids]
        for entity_id, raw_state in zip(self._presence_entity_ids, raw_states):
            self._note_presence_state(entity_id, raw_state)
        reading = evaluate_presence_policy(raw_states, self._presence_policy)
        self._cycle_presence_reading = reading
        return reading is not PresenceReading.ABSENT

    def _read_raw_presence_state(self, entity_id: str) -> str | None:
        """Raw HA state string for one presence entity, or None if the
        entity is missing. Never raises."""
        state = self.hass.states.get(entity_id)
        return state.state if state is not None else None

    def _note_presence_state(self, entity_id: str | None, raw_state: str | None) -> None:
        """Remember the last readable answer of one presence entity."""
        answer = classify_presence_state(raw_state)
        if entity_id is not None and answer != "indeterminate":
            self._last_known_presence[entity_id] = answer

    def _away_person_unreadable(self) -> bool:
        """ALL_HOME: True while an absence waits for a person who was away and cannot be read.

        Somebody else who is home does not end the absence then, just as it would not
        if that person could still be read as away.  A person who was last home does
        not count.  Right after a restart nobody knows who was away, so a person who
        has not been readable since counts as well, until an absence is confirmed
        without an answer from that person."""
        if (
            self._presence_policy is not PresencePolicy.ALL_HOME
            or self._cycle_presence_reading is not PresenceReading.INDETERMINATE
            or not self._absence_resume_pending
        ):
            return False
        for entity_id in self._presence_entity_ids:
            if classify_presence_state(self._read_raw_presence_state(entity_id)) != "indeterminate":
                continue
            if self._last_known_presence.get(entity_id, "away") == "away":
                return True
        return False

    def _presence_uncertain(self) -> bool:
        """True when presence cannot be resolved clearly enough to actively open.

        Uncertain means: presence is configured, NO person is definitively home,
        and at least one person's state is currently undeterminable (missing or
        unknown/unavailable, e.g. right after an HA restart before the person
        entities hydrate).  In that situation absence cannot be confirmed either,
        so a FULLY_AUTOMATIC window must hold rather than drive the daytime
        fallback fully open (the dressing-room-opens-on-restart report).

        Returns False as soon as ANY person is definitively home (someone is
        clearly here → normal decision) or when every configured person has a
        definitive reading (all home/away → absence/fallback handle it), and
        also when no presence is configured at all (fallback open is intended).
        unknown is never treated as away — this only suppresses the open; it
        never forces a close.

        T5 pre-push review: deliberately independent of self._presence_policy
        — this method always asks its own, narrower question ("is anyone
        LITERALLY confirmed 'home'"), never the configured policy's question.
        _read_presence() (policy-aware) and this method (policy-independent)
        can therefore disagree in their confidence, e.g.:
          - ALL_HOME, entities=["not_home", "unknown"]: _read_presence()
            resolves this to a DEFINITIVE ABSENT — while THIS method still
            reports True (uncertain), since literally nobody is confirmed
            "home" and one entity is indeterminate.
          - ALL_HOME, entities=["home", "unknown"]: _read_presence() resolves
            this to INDETERMINATE (unanimity cannot be confirmed — see
            engines/presence_engine.py _evaluate_all_home()) — while THIS
            method reports False (not uncertain), since one person IS
            literally confirmed home.
        Both are intentional, not a bug: this divergence never produces a
        contradictory ACTION — both signals independently only ever lean
        toward a more cautious/held decision (never toward forcing an open
        or a close the other one disagrees with), so letting them reach
        their own answers from the same raw entity states is safe. Unifying
        them would require this method to become policy-aware too, which is
        out of scope for T5 (see the T5 final report "scope boundary" for
        the full reasoning) and was intentionally deferred rather than risk
        a backward-compatibility change to this method's existing, narrower
        contract. See tests/test_coordinator_presence_policy.py
        TestPresenceUncertainDivergenceFromPolicy for a locked-in regression
        test of both scenarios above.
        """
        if not self._presence_entity_ids:
            return False
        any_uncertain = False
        for entity_id in self._presence_entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                any_uncertain = True
                continue
            if state.state == "home":
                return False  # at least one person definitively home → not uncertain
        return any_uncertain

    def _read_indoor_temperature(self) -> float | None:
        """Read indoor temperature as average of all configured sensors.
        Returns None when no sensors are configured or all readings are invalid.
        Never raises: missing, unknown, unavailable, or non-numeric → skipped.
        F20: each sensor's own unit_of_measurement is checked; a °F reading is
        normalized to °C before being averaged in with the rest.
        """
        if not self._indoor_temperature_sensor_ids:
            return None
        readings: list[float] = []
        for sensor_id in self._indoor_temperature_sensor_ids:
            state = self.hass.states.get(sensor_id)
            if state is None or state.state in ("unknown", "unavailable"):
                continue
            value = WeatherEngine.parse_numeric_state(state.state)
            if value is not None:
                unit = state.attributes.get("unit_of_measurement")
                readings.append(WeatherEngine.normalize_temperature_c(value, unit))
        return (sum(readings) / len(readings)) if readings else None

    def _read_indoor_temperature_for_zone(self, zone_id: str | None) -> float | None:
        """Indoor temperature used for a zone's export/diagnostics provenance.

        Indoor temperature is currently a single house-wide reading (see
        _read_indoor_temperature); zone_id is accepted so per-zone sensors can be
        wired here later without changing callers.  This method exists specifically
        so the support/research export input provenance reports the REAL configured
        indoor value and status: the trace builder already calls this name, but the
        method was missing, so _call() returned None and the export always showed
        indoor_temperature as "missing" even when a valid sensor was configured and
        readable.  The decision path (_read_indoor_temperature) was never affected.
        """
        return self._read_indoor_temperature()

    def _build_cover_position_observation(self, window: WindowConfig, now: datetime) -> CoverPositionObservation:
        cover_group = self.cover_groups.get(window.cover_group_id)
        if cover_group is None or not cover_group.cover_ids:
            return CoverPositionObservation.unknown()

        # Simplification: one representative cover per window
        # (the first cover_id in its CoverGroup). Multi-cover divergence
        # within a SYNCHRONOUS group is an accepted open question,
        # not solved in this round.
        cover_entity_id = cover_group.cover_ids[0]
        capability = self._get_or_detect_capability(cover_entity_id)
        actual_position = self._read_current_position(cover_entity_id)

        # Aufgabe 3: passive observation only - observe() never increments
        # position_uncertainty_pct, unlike update() (reserved for once
        # SmartShading itself sends a command).
        if actual_position is not None:
            # AssumedStateManager uses internal convention (0=open, 100=shaded).
            # actual_position is raw HA attribute → convert before storing.
            self.assumed_state_manager.observe(
                cover_entity_id,
                to_internal_position(actual_position, invert=capability.invert_position),
                now,
                capability.has_reliable_position_feedback,
            )

        assumed_state = self.assumed_state_manager.get_state(cover_entity_id, now)
        assumed_position_internal = assumed_state.assumed_position if assumed_state is not None else None

        # Convert assumed_position from internal→HA (standard convention, invert=False)
        # for display. The Cover Position sensor always shows standard HA convention.
        assumed_position_ha = (
            to_ha_position(assumed_position_internal, invert=False)
            if assumed_position_internal is not None else None
        )

        if actual_position is not None:
            best_known_position = actual_position
            position_source = "actual"
        elif assumed_position_ha is not None:
            best_known_position = assumed_position_ha
            position_source = "assumed"
        else:
            best_known_position = None
            position_source = "unknown"

        confidence = assumed_state.confidence if assumed_state is not None else None
        return CoverPositionObservation(
            actual_position=actual_position,
            assumed_position=assumed_position_ha,
            best_known_position=best_known_position,
            position_source=position_source,
            position_confidence=confidence,
            position_confidence_level=confidence_level(confidence) if confidence is not None else None,
            position_uncertainty_pct=(
                assumed_state.position_uncertainty_pct if assumed_state is not None else None
            ),
            capability_type=capability.cover_profile.value,
            supports_position=capability.supports_position,
            supports_stop=capability.supports_stop,
            supports_open=capability.supports_open,
            supports_close=capability.supports_close,
            assumed_position_required=not capability.has_reliable_position_feedback,
        )

    def _build_cover_entity_snapshot_for_window(
        self,
        window: WindowConfig,
        now: datetime,
        cover_entity_id: str | None = None,
    ) -> tuple[str | None, CoverCapability | None, CoverEntitySnapshot | None]:
        """Build a CoverEntitySnapshot from live HA state for one cover of the window.

        Without ``cover_entity_id`` this is the window's first cover, which stands
        for the window in the whole-window evaluation.  Anything that acts on ONE
        cover (classification, validation right before its command, its completion
        wait) must pass that cover: the first cover's state says nothing about the
        others.

        Returns (cover_entity_id, capability, snapshot).
        All three are None when the window has no cover group or no covers.
        Uses the existing capability cache (_get_or_detect_capability) and
        AssumedStateManager — no additional HA reads beyond hass.states.get.

        Convention note:
          snapshot.current_position_ha   — HA convention (0=closed, 100=open)
          snapshot.current_position_internal — SmartShading internal (0=open, 100=shaded)
          snapshot.assumed_position_internal — SmartShading internal (from AssumedStateManager)
        """
        cover_group = self.cover_groups.get(window.cover_group_id)
        if cover_group is None or not cover_group.cover_ids:
            return None, None, None

        if cover_entity_id is None or cover_entity_id not in cover_group.cover_ids:
            cover_entity_id = cover_group.cover_ids[0]
        capability = self._get_or_detect_capability(cover_entity_id)

        state_obj = self.hass.states.get(cover_entity_id)
        state_str = state_obj.state if state_obj is not None else None
        attributes = dict(state_obj.attributes) if state_obj is not None else {}

        assumed_state = self.assumed_state_manager.get_state(cover_entity_id, now)
        assumed_pos = assumed_state.assumed_position if assumed_state is not None else None

        snapshot = build_cover_entity_snapshot(
            entity_id=cover_entity_id,
            state=state_str,
            attributes=attributes,
            invert=capability.invert_position,
            has_reliable_position_feedback=capability.has_reliable_position_feedback,
            assumed_position_internal=assumed_pos,
        )
        return cover_entity_id, capability, snapshot

    def _read_value(self, sensor_entity_id: str | None, weather_attribute: str | None) -> float | None:
        """Dedicated sensor > weather-entity attribute > None
        (multi-tier sensor fallback). Never raises:
        a missing entity, or one in `unknown`/`unavailable`, is simply
        treated as "no value yet".
        """
        if sensor_entity_id is not None:
            state = self.hass.states.get(sensor_entity_id)
            if state is not None:
                value = WeatherEngine.parse_numeric_state(state.state)
                if value is not None:
                    return value

        if weather_attribute is not None and self._weather_entity_id is not None:
            weather_state = self.hass.states.get(self._weather_entity_id)
            if weather_state is not None:
                value = WeatherEngine.parse_numeric_state(weather_state.attributes.get(weather_attribute))
                if value is not None:
                    return value

        return None

    def _sensor_unit(self, sensor_entity_id: str | None) -> str | None:
        """F20: unit_of_measurement for a dedicated sensor entity, if readable.
        None for a missing entity/attribute — never raises."""
        if sensor_entity_id is None:
            return None
        state = self.hass.states.get(sensor_entity_id)
        if state is None:
            return None
        unit = state.attributes.get("unit_of_measurement")
        return unit if isinstance(unit, str) else None

    def _read_normalized_temperature_c(
        self, sensor_entity_id: str | None, weather_attribute: str | None
    ) -> float | None:
        """F20: same dedicated-sensor > weather-attribute > None fallback as
        _read_value, but converts a °F reading to °C: a dedicated sensor states
        its unit in unit_of_measurement, a weather entity in temperature_unit.
        A missing unit means °C."""
        if sensor_entity_id is not None:
            state = self.hass.states.get(sensor_entity_id)
            if state is not None:
                value = WeatherEngine.parse_numeric_state(state.state)
                if value is not None:
                    unit = state.attributes.get("unit_of_measurement")
                    return WeatherEngine.normalize_temperature_c(value, unit)

        if weather_attribute is not None and self._weather_entity_id is not None:
            weather_state = self.hass.states.get(self._weather_entity_id)
            if weather_state is not None:
                value = WeatherEngine.parse_numeric_state(weather_state.attributes.get(weather_attribute))
                if value is not None:
                    return WeatherEngine.normalize_temperature_c(
                        value, weather_state.attributes.get("temperature_unit"))

        return None

    def _read_wind_source(
        self, entity_id: str | None, *, attribute: str | None, dedicated: bool
    ) -> tuple[float | None, str]:
        """One wind source in m/s, with the reason when it has no value.

        A dedicated sensor carries its unit in ``unit_of_measurement`` and
        keeps the compatibility rule "no unit = m/s".  A weather entity states
        its unit in ``wind_speed_unit`` (it applies to the speed and the gust);
        a missing or unsupported unit there is NEVER read as m/s.  Conversion
        is the single WeatherEngine.normalize_wind_speed_ms helper."""
        if entity_id is None:
            return None, WIND_NOT_CONFIGURED
        state = self.hass.states.get(entity_id)
        if state is None:
            return None, WIND_MISSING
        if dedicated:
            raw, unit = state.state, state.attributes.get("unit_of_measurement")
        else:
            raw, unit = state.attributes.get(attribute), state.attributes.get("wind_speed_unit")
        value = WeatherEngine.parse_numeric_state(raw)
        if value is None:
            text = "" if raw is None else str(raw).strip().lower()
            if text in ("", "unknown", "unavailable", "none"):
                return None, WIND_MISSING
            return None, WIND_INVALID_VALUE
        return WeatherEngine.normalize_wind_speed_ms(value, unit, implicit_ms=dedicated)

    def _update_solar_sensor_startup_wait(self, solar_radiation: float | None) -> bool:
        """True while a configured solar sensor still owes its first value after
        the start.  Once False it stays False, so a later sensor failure uses
        the weather estimate as usual."""
        if self._solar_first_value_pending and (
            self._solar_radiation_sensor_id is None
            or solar_radiation is not None
            or _monotonic() - self._solar_wait_started_mono >= SOLAR_SENSOR_STARTUP_WAIT_S
        ):
            self._solar_first_value_pending = False
        return self._solar_first_value_pending

    def _read_weather_inputs(self) -> _WeatherInputs:
        weather_condition: str | None = None
        if self._weather_entity_id is not None:
            weather_state = self.hass.states.get(self._weather_entity_id)
            if weather_state is not None and weather_state.state not in ("unknown", "unavailable"):
                weather_condition = weather_state.state

        # Staleness of the measured solar sensor: seconds since its last state write.
        # Defensive — any missing/unreadable timestamp yields None (treated as fresh),
        # so a stubbed/real state without last_updated never forces a false fallback.
        solar_age_s: float | None = None
        if self._solar_radiation_sensor_id is not None:
            _solar_state = self.hass.states.get(self._solar_radiation_sensor_id)
            _last_updated = getattr(_solar_state, "last_updated", None) if _solar_state is not None else None
            if _last_updated is not None:
                try:
                    solar_age_s = (dt_util.utcnow() - _last_updated).total_seconds()
                except Exception:
                    solar_age_s = None

        sensor_ms, sensor_status = self._read_wind_source(
            self._wind_speed_sensor_id, attribute=None, dedicated=True)
        weather_speed_ms, weather_speed_status = self._read_wind_source(
            self._weather_entity_id, attribute="wind_speed", dedicated=False)
        gust_sensor_ms, gust_sensor_status = self._read_wind_source(
            self._wind_gust_sensor_id, attribute=None, dedicated=True)
        weather_gust_ms, weather_gust_status = self._read_wind_source(
            self._weather_entity_id, attribute="wind_gust_speed", dedicated=False)

        return _WeatherInputs(
            outdoor_temperature=self._read_normalized_temperature_c(
                self._outdoor_temperature_sensor_id, "temperature"),
            solar_radiation=self._read_value(self._solar_radiation_sensor_id, None),
            solar_radiation_age_s=solar_age_s,
            solar_radiation_unit=self._sensor_unit(self._solar_radiation_sensor_id),
            cloud_cover=self._read_value(self._cloud_cover_sensor_id, "cloud_coverage"),
            # Highest valid value per kind: neither a dedicated sensor nor a
            # lower gust can hide a higher measurement from another source.
            wind_speed=effective_wind_ms(sensor_ms, weather_speed_ms),
            wind_gust=effective_wind_ms(gust_sensor_ms, weather_gust_ms),
            wind_source_status={
                "sensor": sensor_status,
                "weather_speed": weather_speed_status,
                "gust_sensor": gust_sensor_status,
                "weather_gust": weather_gust_status,
            },
            weather_condition=weather_condition,
            weather_condition_enum=WeatherEngine.parse_weather_condition(weather_condition),
        )

    async def _async_update_data(self) -> SmartShadingData:
        """Run one evaluation cycle, tracked so that unload can wait for it (A6)."""
        task = asyncio.current_task()
        if task is not None:
            self._active_cycle_tasks.add(task)
        try:
            if not self._safety_holds_restored:
                self._safety_holds_restored = True
                try:
                    await self._async_restore_safety_holds(dt_util.utcnow())
                except Exception:  # noqa: BLE001 - never block the first evaluation
                    _LOGGER.warning("SmartShading: restoring safety holds failed", exc_info=True)
            result = await self._async_update_data_cycle()
            self._persist_safety_holds(dt_util.utcnow())
            return result
        finally:
            if task is not None:
                self._active_cycle_tasks.discard(task)

    def _safety_hold_maps(self) -> dict[str, dict[str, Any]]:
        return {
            _HOLD_KIND_STORM: self._storm_holds,
            _HOLD_KIND_WIND: self._wind_holds,
            _HOLD_KIND_RAIN: self._rain_holds,
        }

    def _hold_protection_enabled(self, kind: str, window_id: str) -> bool:
        window = self.windows.get(window_id)
        if window is None:
            return False
        if kind == _HOLD_KIND_STORM:
            return True                      # storm protection cannot be switched off
        if kind == _HOLD_KIND_WIND:
            return bool(self._window_wind_enabled(window))
        return bool(self._window_rain_config(window)[0])

    async def _async_restore_safety_holds(self, now: datetime) -> None:
        """Bring the holds that were latched before the restart back (first cycle).

        The restored hold keeps its original trigger time; the normal hold logic
        of the first cycle then releases it on a confirming sensor, extends it
        without a reading, or lets it run out."""
        payload = await self._safety_hold_store.async_load()
        result = _parse_holds(
            payload, now=now, window_ids=set(self.windows),
            protection_enabled=self._hold_protection_enabled)
        hold_s = {
            _HOLD_KIND_STORM: _STORM_HOLD_S, _HOLD_KIND_WIND: _WIND_HOLD_S,
            _HOLD_KIND_RAIN: _RAIN_HOLD_S,
        }
        maps = self._safety_hold_maps()
        for kind, per_window in result.restored.items():
            for window_id, triggered in per_window.items():
                hold = maps[kind].setdefault(window_id, _SafetyHold(_hold_s=hold_s[kind]))
                hold._last_triggered = triggered
        self._safety_hold_stats = {**result.stats, "saves": 0}
        self._safety_hold_signature = _holds_signature(_serialize_holds(maps, now=now))
        if result.restored:
            _LOGGER.info(
                "SmartShading: restored %d safety hold(s) after the restart",
                result.stats["restored"])

    def _persist_safety_holds(self, now: datetime) -> None:
        """Write the latched holds when they changed (coalesced, never raises)."""
        try:
            payload = _serialize_holds(self._safety_hold_maps(), now=now)
            signature = _holds_signature(payload)
            if signature == self._safety_hold_signature:
                return
            if self._safety_hold_store.schedule_save(payload):
                self._safety_hold_stats["saves"] = self._safety_hold_stats.get("saves", 0) + 1
                self._safety_hold_signature = signature
        except Exception:  # noqa: BLE001
            _LOGGER.debug("SmartShading: persisting safety holds failed", exc_info=True)

    async def async_flush_safety_holds(self) -> None:
        """Write the current holds now (unload); cancels a pending delayed write."""
        try:
            payload = _serialize_holds(self._safety_hold_maps(), now=dt_util.utcnow())
            if await self._safety_hold_store.async_save_now(payload):
                self._safety_hold_signature = _holds_signature(payload)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("SmartShading: flushing safety holds failed", exc_info=True)

    async def _async_update_data_cycle(self) -> SmartShadingData:
        # Phase 9D: restore persisted learning data on the very first cycle.
        # Any failure in async_restore is caught internally — safe to await here.
        if not self._learning_restored:
            _restore_now = dt_util.utcnow()
            self._target_position_adapter = await self._learning_persistence.async_restore(
                self._learning_store, _restore_now
            )
            self._learning_restored = True
            # P2: reconcile restore extras — config generations + restart-safe
            # pending outcomes (with the interruption gate applied).
            try:
                _extras = self._learning_persistence.last_restore_extras
                if _extras is not None:
                    self._config_generation_tracker = ConfigGenerationTracker.from_storage_dict(
                        _extras.config_generations
                    )
                    self._restore_pending_outcomes(_extras.pending_outcomes, _restore_now)
                    # P4: restore per-zone thermal models + observations.
                    self._thermal_models = dict(_extras.thermal_models)
                    self._thermal_observations = {
                        z: list(lst) for z, lst in _extras.thermal_observations.items()
                    }
                    # P5: restore per-window contribution models + evidence.
                    self._contribution_models = dict(_extras.window_contribution_models)
                    self._contribution_evidence = {
                        w: list(lst) for w, lst in _extras.window_contribution_evidence.items()
                    }
                    # Nothing is kept for a window that was removed, also before this version.
                    self._target_position_adapter.keep_only_windows(set(self.windows))
                    for _per_window in (self._contribution_models, self._contribution_evidence):
                        for _wid in set(_per_window) - set(self.windows):
                            del _per_window[_wid]
                    # P6: restore shadow proposals (active by key vs terminal history).
                    _terminal = {"rejected", "expired", "invalidated"}
                    self._shadow_active = {}
                    self._shadow_history = []
                    for _p in _extras.shadow_proposals:
                        if _p.status in _terminal:
                            self._shadow_history.append(_p)
                        else:
                            self._shadow_active[_p.proposal_key] = _p
                    # P10: restore compact shadow tombstones (provenance only —
                    # never creates runtime authority); bounded on next save.
                    self._shadow_tombstones = {
                        t.tombstone_key: t
                        for t in getattr(_extras, "shadow_tombstones", []) or []
                    }
                    # P7: restore bounded experiments with the restart safety rule
                    # (activated/observing can NEVER resume as complete; no target
                    # is re-injected by restore alone).
                    self._experiments_active, self._experiment_history = (
                        reconcile_restored_experiments(
                            _extras.bounded_experiments, _restore_now)
                    )
                    # P8: restore adoptions suspended pending fresh revalidation;
                    # no target is re-applied by restore alone.
                    self._adoptions_active, self._adoption_history = (
                        reconcile_restored_adoptions(
                            _extras.persistent_adoptions, _restore_now)
                    )
                    # P10: ownership validation — a payload whose owner_entry_id is
                    # present but does NOT match this entry is foreign (copied file);
                    # drop ALL adaptive authority to prevent cross-zone authority.
                    _owner = getattr(_extras, "owner_entry_id", None)
                    if _owner is not None and _owner != self.config_entry.entry_id:
                        # P10: a foreign owner ⇒ reject the WHOLE learning payload of
                        # this file (not just adaptive sections) — no cross-zone data.
                        _LOGGER.warning(
                            "Learning: stored payload owner mismatch — rejecting whole payload")
                        self._learning_store = LearningStore()
                        self._thermal_models = {}
                        self._thermal_observations = {}
                        self._contribution_models = {}
                        self._contribution_evidence = {}
                        self._shadow_active = {}
                        self._shadow_history = []
                        self._shadow_tombstones = {}
                        self._experiments_active = {}
                        self._experiment_history = []
                        self._adoptions_active = {}
                        self._adoption_history = []
                        self._consumed_ledger = ConsumedExperimentLedger()
                        self._support_critical_events = []
                        self._research_daily_buckets = {}
                        self._restore_failures += 1
                    else:
                        # P10 acceptance fix: FAIL-CLOSED ledger restore.  Corruption
                        # / unsupported / owner-mismatch marks a namespace unsafe so
                        # we block new + suspend restored adaptive authority for it —
                        # consumed evidence is never released by corruption.
                        self._consumed_ledger, self._ledger_integrity = (
                            ConsumedExperimentLedger.restore_with_integrity(
                                getattr(_extras, "consumed_experiment_ledger", None),
                                owner_entry_id=getattr(_extras, "owner_entry_id", None),
                                current_entry_id=self.config_entry.entry_id,
                                now=_restore_now))
                        self._enforce_ledger_integrity(_restore_now)
                        # P10: structured per-section restore reason counters.
                        self._restore_diagnostics = (
                            getattr(_extras, "restore_diagnostics", {}) or {})
                        self._restore_diagnostics = dict(self._restore_diagnostics)
                        self._restore_diagnostics["consumed_ledger"] = {
                            "status_by_namespace": {
                                _LEDGER_POSITION: self._ledger_integrity.position,
                                _LEDGER_STRATEGY: self._ledger_integrity.strategy,
                            },
                            "invalid_by_reason": dict(self._ledger_integrity.invalid_by_reason),
                        }
                        # P10: reference-integrity — an adoption whose source/consumed
                        # experiment evidence is unresolvable is invalidated (hard
                        # reference), never blindly applied.
                        self._invalidate_unreferenced_adoptions(_restore_now)
                        # P10: typed config-change invalidation — diff the previous
                        # persisted config snapshot vs current and apply precise
                        # per-change directives (geometry/cover/sensor/forecast/mode/
                        # targets/window-removal) above the config_generation gate.
                        try:
                            self._apply_config_diff_on_restore(
                                getattr(_extras, "config_snapshot", {}) or {}, _restore_now)
                        except Exception:
                            _LOGGER.warning("Learning: config-diff invalidation failed (non-fatal)")
                        # Restart-safe: restore active manual overrides BEFORE the
                        # first dispatch decision so a pre-restart manual movement is
                        # honoured (not re-asserted).  Expired entries are dropped.
                        # Also seed the assumed-state last-commanded reference with the
                        # pre-override SmartShading target so the override is re-detected
                        # after its expiry exactly as in the no-restart case (otherwise
                        # the post-restart fallback to the observed user position would
                        # mask the override and re-assert the night position).
                        try:
                            _restored_ov = self._override_detector.restore_active_overrides(
                                getattr(_extras, "active_overrides", []) or [], _restore_now)
                            for _ov in _restored_ov:
                                if _ov.overridden_position is None:
                                    continue
                                _w = self.windows.get(_ov.window_id)
                                _cg = self.cover_groups.get(_w.cover_group_id) if _w else None
                                if _cg is None or not _cg.cover_ids:
                                    continue
                                _cid = _cg.cover_ids[0]
                                _cap = self._get_or_detect_capability(_cid)
                                self.assumed_state_manager.update(
                                    _cid, _ov.overridden_position,
                                    commanded_at=_ov.started_at,
                                    has_reliable_position_feedback=bool(
                                        getattr(_cap, "has_reliable_position_feedback", False)),
                                )
                        except Exception:
                            _LOGGER.warning("Learning: active-override restore failed (non-fatal)")
                        try:
                            self._restore_cover_stop_holds(
                                getattr(_extras, "cover_stop_holds", {}) or {}, _restore_now)
                        except Exception:
                            _LOGGER.warning("Learning: stop-hold restore failed (non-fatal)")
                        # Restart-safe: restore per-window shading state BEFORE the
                        # first dispatch decision.  Without this, current_state
                        # resets to the OPEN default on every restart, which can
                        # permanently strand an ABSENCE_ONLY/ABSENCE_AND_SCHEDULE
                        # window closed — the absence-release gate requires
                        # current_state == ABSENCE_CLOSED, and a forgotten
                        # ABSENCE_CLOSED can never be recovered without this.
                        # Unknown/corrupt entries are skipped individually; the
                        # window then simply falls back to the OPEN default,
                        # exactly as before this restore existed.
                        try:
                            _raw_cs = getattr(_extras, "current_states", {}) or {}
                            for _wid, _sv in _raw_cs.items():
                                if _wid not in self.windows:
                                    continue
                                try:
                                    self._current_states[_wid] = ShadingState(_sv)
                                except Exception:
                                    continue
                                if self._current_states[_wid] is ShadingState.ABSENCE_CLOSED:
                                    self._absence_resume_pending = True
                        except Exception:
                            _LOGGER.warning("Learning: current-state restore failed (non-fatal)")
                        # The absence that was in force when the state was last
                        # saved (also through the night, where no window stands
                        # in ABSENCE_CLOSED).  Only meaningful while presence is
                        # configured: without it nothing could ever settle it.
                        try:
                            if (
                                getattr(_extras, "absence_resume_pending", False) is True
                                and self._presence_entity_ids
                            ):
                                self._absence_resume_pending = True
                        except Exception:
                            _LOGGER.warning("Learning: absence-resume restore failed (non-fatal)")
                        # B3-010 R12: restore the minimal Morning last-processed
                        # marker BEFORE the first dispatch decision -- see
                        # self._morning_last_processed's own docstring in
                        # __init__ for the exact semantics. A marker from a
                        # PRIOR local date is intentionally NOT restored (it
                        # must never suppress TODAY's real Morning) --
                        # already the natural effect of comparing against
                        # local_now.date() on read, but filtered out here
                        # too so the in-memory dict never grows with stale
                        # entries. Malformed entries (bad ISO date, unknown
                        # window_id) are skipped individually, never raise.
                        try:
                            _raw_mlp = getattr(_extras, "morning_last_processed", {}) or {}
                            _restore_today = dt_util.as_local(_restore_now).date()
                            for _wid, _dv in _raw_mlp.items():
                                if _wid not in self.windows or not isinstance(_dv, str):
                                    continue
                                try:
                                    _parsed_date = date.fromisoformat(_dv)
                                except ValueError:
                                    continue
                                if _parsed_date == _restore_today:
                                    self._morning_last_processed[_wid] = _parsed_date
                        except Exception:
                            _LOGGER.warning("Learning: morning-last-processed restore failed (non-fatal)")
                        # R14 item 2: restore the minimal night-last-started
                        # evidence marker -- same per-entry error isolation
                        # as the morning-last-processed restore immediately
                        # above, but a WIDER valid-date filter: [today,
                        # yesterday] relative to THIS restore cycle's own
                        # date, not today-only. Night typically starts the
                        # evening BEFORE the day its Morning catch-up runs
                        # (crossing local midnight -- e.g. Night marked
                        # 2026-08-10, restart/restore happens the morning of
                        # 2026-08-11) -- a today-only filter would silently
                        # discard exactly the realistic restart case this
                        # marker exists for. Anything older than yesterday
                        # is still correctly dropped (no evidence of a
                        # NEWLY missed transition, just a stale technical
                        # gap). See self._night_last_started's own docstring
                        # in __init__ and the missed-event check's own
                        # matching [today, yesterday] window below.
                        try:
                            _raw_nls = getattr(_extras, "night_last_started", {}) or {}
                            _restore_today_nls = dt_util.as_local(_restore_now).date()
                            _restore_valid_nls_dates = (
                                _restore_today_nls, _restore_today_nls - timedelta(days=1),
                            )
                            for _wid, _dv in _raw_nls.items():
                                if _wid not in self.windows or not isinstance(_dv, str):
                                    continue
                                try:
                                    _parsed_date_nls = date.fromisoformat(_dv)
                                except ValueError:
                                    continue
                                if _parsed_date_nls in _restore_valid_nls_dates:
                                    self._night_last_started[_wid] = _parsed_date_nls
                        except Exception:
                            _LOGGER.warning("Learning: night-last-started restore failed (non-fatal)")
                        # P4c: restore persisted support critical events + daily buckets.
                        try:
                            self._support_critical_events = list(
                                getattr(_extras, "support_critical_events", []) or [])
                            self._research_daily_buckets = dict(
                                getattr(_extras, "research_daily_buckets", {}) or {})
                        except Exception:
                            _LOGGER.debug("Learning: P4c store restore skipped (non-fatal)")
                        # T16: restart-safe AssumedStateManager records. Without
                        # this, confidence/uncertainty tracking for covers
                        # without reliable position feedback (Somfy RTS etc.)
                        # resets to empty on every restart/reload — the manager
                        # has to rebuild trust from scratch instead of carrying
                        # over accumulated uncertainty/drift-suspicion state.
                        # Malformed entries are skipped individually; that
                        # cover then simply starts with no assumed state, same
                        # as a fresh install.
                        try:
                            _raw_as = getattr(_extras, "assumed_state", {}) or {}
                            for _cid, _av in _raw_as.items():
                                try:
                                    _lkg_raw = _av.get("last_known_good_at")
                                    _lca_raw = _av.get("last_commanded_at")
                                    self.assumed_state_manager.initialize_from_restore(
                                        AssumedPositionState(
                                            cover_id=_cid,
                                            assumed_position=int(_av["assumed_position"]),
                                            assumed_tilt=_av.get("assumed_tilt"),
                                            last_commanded_at=(
                                                dt_util.parse_datetime(_lca_raw)
                                                if _lca_raw else None
                                            ),
                                            last_known_good_at=dt_util.parse_datetime(_lkg_raw),
                                            confidence=0.0,  # recomputed on next get_state()
                                            position_uncertainty_pct=float(
                                                _av.get("position_uncertainty_pct", 0.0)),
                                            is_drift_suspected=False,  # recomputed on next get_state()
                                            interrupted_travel=bool(
                                                _av.get("interrupted_travel", False)),
                                            last_commanded_position=_av.get(
                                                "last_commanded_position"),
                                        )
                                    )
                                except Exception:
                                    continue
                        except Exception:
                            _LOGGER.debug("Learning: assumed-state restore skipped (non-fatal)")
            except Exception:
                _LOGGER.warning("Learning: failed to reconcile restore extras (non-fatal)")
                # F7: this catch can abort partway through P2-P10 reconciliation,
                # leaving learning state partially restored.  Without this counter
                # storage_diagnostics()["learning_store_restore_failures"] stayed at
                # 0 for this failure mode (only the owner-mismatch branch above
                # incremented it), making a partial restore indistinguishable from
                # a clean one in Support Export.
                self._restore_failures += 1
            # Write a schema-valid storage file immediately on first setup so
            # /config/.storage/smartshading_learning_<id> is visible right away,
            # even before any learning data has been collected.  Also performs the
            # one-shot controlled save after a v1→v2 migration (coordinator owns it).
            # Uses the SINGLE complete-snapshot authority (P10) — never partial.
            if self._learning_persistence.fresh_start or self._learning_persistence.migration_dirty:
                await self._save_learning_snapshot(_restore_now)
                self._learning_persistence.clear_migration_dirty()

        # P2: monotonic per-cycle id for grouping all windows decided this tick.
        self._cycle_counter += 1

        sun_state = self.hass.states.get("sun.sun")
        sun_position: SunPosition | None = _sun_position_from_state(sun_state)
        if sun_state is not None and sun_position is None:
            _LOGGER.warning("sun.sun has no usable azimuth/elevation attributes yet")
        # Remembered for the sun-listener catch-up check (async_setup_sun_listener).
        self._last_sun_usable = sun_position is not None

        _sun_event_times = _sun_event_times_from_state(sun_state)

        weather_inputs = self._read_weather_inputs()
        self._last_wind_band, self._last_wind_effective_ms = self._wind_band_of_inputs(
            weather_inputs)
        self._last_wind_sources = dict(weather_inputs.wind_source_status)
        self._sync_wind_availability(weather_inputs)
        self._sync_no_position_issue()
        self._last_wind_crossed = self._wind_thresholds_crossed(self._last_wind_effective_ms)
        _glare_awaiting_solar_sensor = self._update_solar_sensor_startup_wait(
            weather_inputs.solar_radiation)

        # Comfort Engine round (2026-06-17): read indoor temperature once per
        # cycle (house-wide, not per-window). is_in_solar_sector is per-window
        # and is computed inside the loop below.
        indoor_temperature = self._read_indoor_temperature()

        now = dt_util.utcnow()

        # Rain sensor reading — once per cycle, shared across all windows.
        # Source type auto-detected from entity domain: binary_sensor.* → BINARY_SENSOR,
        # sensor.* → NUMERIC_RATE (mm/h), unconfigured → NONE.
        # build_rain_sensor_reading() handles absent/unavailable/stale → UNKNOWN.
        # Per-window enable/disable is resolved inside the window loop below.
        _rain_hs = (
            self.hass.states.get(self._rain_sensor_id)
            if self._rain_sensor_id else None
        )
        _rain_source_type: _RainSourceType = self._rain_source_type()
        _rain_reading = _build_rain_sensor_reading(
            entity_id=self._rain_sensor_id,
            hass_state=_rain_hs.state if _rain_hs is not None else None,
            source_type=_rain_source_type,
            read_at_utc=getattr(_rain_hs, "last_updated", None) if _rain_hs is not None else None,
            now_utc=now,
        )
        _rain_status_global: _RainStatus = _rain_reading.status
        # Remembered for the rain-listener catch-up check (see async_setup_rain_listener).
        self._last_rain_status = _rain_status_global
        local_now = dt_util.as_local(now)  # same instant as now, converted to local timezone

        # Forecast Strategy Modifier (v1.0): compute once per cycle from the
        # live ForecastLearningStore.  Returns a no-op modifier when data is
        # unavailable, trust is insufficient, or no current forecast exists.
        # Applied per-window AFTER AdaptationApplication (see window loop below).
        _forecast_modifier: ForecastStrategyModifier | None = None
        if self._forecast_learning_store is not None:
            try:
                _forecast_modifier = compute_forecast_strategy_modifier(
                    self._forecast_learning_store,  # type: ignore[arg-type]
                    now,
                )
            except Exception:
                _forecast_modifier = None
        # Expose this cycle's forecast modifier for read-only diagnostics (trust,
        # applied delta, reason, forecast fields used) — never used as a measurement.
        self._cycle_forecast_modifier = _forecast_modifier

        # Lifecycle Engine: evaluated every cycle with absent-evidence semantics.
        # When sun.sun is unavailable, None is passed; the engine applies per-trigger
        # logic: FIXED_TIME fires on time alone, SUN_ELEVATION never triggers a new
        # state from absent data (elevation_met=False), BOTH uses only the time part.
        # This prevents false night triggers when a positive SUN_ELEVATION threshold
        # is configured and sun data is temporarily unavailable.
        _prev_lifecycle_state = self._lifecycle_state
        _sun_elevation = sun_position.elevation if sun_position is not None else None
        self._lifecycle_state = self.lifecycle_engine.get_lifecycle_state(
            local_now, _sun_elevation, self._lifecycle_config, self._lifecycle_state,
            _sun_event_times, morning_done=self._morning_done(local_now.date()),
        )
        if self._lifecycle_state is LifecycleState.MORNING or (
            self._lifecycle_state is LifecycleState.DAY
            and self.lifecycle_engine.is_morning_trigger_due(
                local_now, _sun_elevation, self._lifecycle_config, _sun_event_times)
        ):
            self._morning_seen_on = local_now.date()
        self._follow_sun_event_boundary(local_now)

        # Night Hard Hold: pre-computed once per cycle for O(1) per-window check.
        # Dual condition: cached lifecycle state OR independent fresh evaluation.
        # The independent check catches windows using ABSENCE_ONLY behavior mode
        # (their WDI has lifecycle_state forced to DAY, defeating NightEvaluator).
        # check_night_interval_active accepts None elevation (substitutes 0.0).
        # Safety and Manual Override are exempt — they are checked per-window.
        _night_interval_active: bool = (
            self._lifecycle_state is LifecycleState.NIGHT
            or (
                self._lifecycle_config.night_enabled
                and check_night_interval_active(
                    local_now,
                    sun_position.elevation if sun_position is not None else None,
                    self._lifecycle_config,
                    _sun_event_times,
                    morning_done=self._morning_done(local_now.date()),
                )
            )
        )

        # Diagnostics: lifecycle trigger reason and degraded-input codes.
        _lc_trigger_map = {
            LifecycleState.NIGHT: "night_start",
            LifecycleState.MORNING: "morning_start",
            LifecycleState.DAY: "day_start",
        }
        _lifecycle_trigger: str = (
            _lc_trigger_map.get(self._lifecycle_state, "no_change")
            if _prev_lifecycle_state != self._lifecycle_state
            else "no_change"
        )
        _degraded_input_codes: tuple[str, ...] = (
            ("sun_unavailable",) if sun_position is None else ()
        )
        _required_inputs_ready: bool = sun_position is not None

        # Presence/absence (2026-06-16) does not depend on sun data at all.
        presence_present = self._read_presence()
        # A restart or reload must not release an absence by itself: the
        # debouncer is runtime-only, so while the household is still definitively
        # away it continues the absence the restored ABSENCE_CLOSED state stands
        # for, instead of starting its activation delay again (during which the
        # daytime fallback would open the cover).  The same applies to a
        # confirmed absence whose trackers dropped out in the meantime (armed
        # below).  A definitive reading - either way - ends the pending resume;
        # an undeterminable one keeps it pending (the uncertain-presence hold
        # covers that time).
        _resume_pending_before = self._absence_resume_pending
        if self._absence_resume_pending:
            if self._cycle_presence_reading is PresenceReading.ABSENT:
                self._presence_debouncer.resume_absence(now, self._absence_delay_min)
                self._absence_resume_pending = False
            elif self._cycle_presence_reading is PresenceReading.PRESENT:
                self._absence_resume_pending = False
        # An absence confirmed at runtime also stays active while the trackers
        # are down and nobody is known to be home; only then is it still tracked
        # by the debouncer (after a restart it is not, see above).
        presence_uncertain = self._presence_uncertain() or self._away_person_unreadable()
        absence_kept_without_reading = (
            self._cycle_presence_reading is PresenceReading.INDETERMINATE
            and presence_uncertain
            and self._absence_resume_pending
            and self._presence_debouncer.absent_since is not None
        )
        if absence_kept_without_reading:
            presence_present = False
        elif not presence_uncertain:
            # Somebody came home, so a later absence is a new one with its own delay.
            self._absence_resume_pending = False
        absence_active = self._presence_debouncer.is_absence_active(
            presence_present, now, self._absence_delay_min
        )
        # A confirmed absence stays unresolved until presence is next read
        # definitively present.  The debouncer is runtime-only: after a restart
        # with trackers that are down (unknown/unavailable) the absence would
        # look over and the scheduled morning opening would run for a household
        # nobody has seen come back.  When they report away again the same flag
        # lets the resume above continue the absence at once.  The per-window
        # ABSENCE_CLOSED state cannot carry this: the night replaces it with
        # NIGHT_CLOSED, and a window without an absence position never has it.
        if absence_active:
            self._absence_resume_pending = True
        # The flag survives a restart (it is part of the learning snapshot), so a
        # net change is saved now - the end-of-cycle save plus one coalesced
        # near-immediate save - instead of waiting for the periodic one.  Only the
        # net change counts: a resume that re-arms in the same cycle writes nothing.
        if self._absence_resume_pending is not _resume_pending_before:
            self._request_important_save()
        self._sync_absence_deadline_timer(absence_active)
        # Diagnostics-only (v1.2.0-beta.1, T5) — see diagnostics_builder.py
        # presence_summary. Never read by any decision logic.
        self._cycle_absence_active = absence_active
        if absence_active:
            # Confirmed without an answer from these persons: see _away_person_unreadable().
            for entity_id in self._presence_entity_ids:
                self._last_known_presence.setdefault(entity_id, "indeterminate")
        # presence_uncertain (read above): presence is configured but nobody is
        # known to be home and a tracker is down, e.g. just after a restart, or an
        # "Everyone home" absence waits for the person who was away.  The
        # daytime fallback must hold instead of opening fully (absence might be active).

        window_results: dict[str, WindowObservation] = {}
        execution_diagnostics: dict[str, WindowExecutionDiagnostics] = {}
        # Intermediate state from pass 1, consumed by the dispatch pass below.
        _window_states: dict[str, _WindowComputeState] = {}

        # Windows whose safety hold only the lost dedicated wind sensor keeps.
        _wind_sensor_held_windows: set[str] = set()

        for window_id, window in self.windows.items():
            # Resolve zone and execution config at the very top of the loop so
            # obs_enabled is available for both the pre-sun and sun paths.
            # effective_zone_execution() applies any runtime switch override (Step 9G11).
            zone = self.zones.get(window.zone_id, ZoneConfig(id=window.zone_id, name=window.zone_id))
            _exec = self.effective_zone_execution(window.zone_id)
            _ownership_inactive = self._window_ownership_inactive(window)
            obs_enabled = _exec.learning_enabled and not _ownership_inactive

            # Capability/Position observation (2026-06-16) is independent
            # of sun data - a cover's position is worth reading even when
            # sun.sun is temporarily unavailable.
            cover_position = self._build_cover_position_observation(window, now)

            # Phase 9C: snapshot prev override state for event detection this cycle.
            _prev_override = self._prev_overrides.get(window_id)

            # Override expiry check runs before WDI construction so the WDI
            # always carries a fresh (or None) active_override this cycle.
            active_override = self._override_detector.get(window_id, now)

            # A cover other than the window's first that SmartShading commanded and that
            # now stands still short of its target is recognised here, in the regular
            # look, not only when a command to it is planned.
            self._scan_own_motion(window, now)

            # T10.1: an explicit, out-of-band clear (async_clear_manual_override(),
            # called from the clear_manual_override service) happened between
            # cycles — consume its recorded reason here so it is reported
            # accurately instead of falling through to the "timeout" guess
            # below, and so the Learning "expired" record right after this is
            # correctly skipped (that clear already recorded its own accurate
            # "cleared_by_manual" event synchronously).
            _explicit_clear_reason = self._explicit_override_clear_reasons.pop(window_id, None)

            # v1.1.3: manual_override_release_reason diagnostic — computed
            # unconditionally (unlike the obs_enabled-gated Learning record
            # below) so it is available even when Learning/observation is off.
            # May be overwritten later this cycle by the lifecycle-break or
            # safety-clear paths, which are mutually exclusive with this one
            # (both require active_override is not None, which a natural
            # timeout here has just made None).
            _override_release_reason: str | None = (
                _explicit_clear_reason if _explicit_clear_reason is not None
                else ("timeout" if _prev_override is not None and active_override is None else None)
            )

            # Phase 9C: detect natural expiry (detector.get() returned None
            # because expires_at < now, not because of an explicit clear).
            if obs_enabled and _prev_override is not None and active_override is None:
                # T10.1: an explicit clear (async_clear_manual_override(),
                # via the clear_manual_override service) already recorded its
                # own accurate "cleared_by_manual" OverrideRecord synchronously
                # — recording "expired" here too would be a duplicate,
                # misattributed event for the exact same transition. The
                # position-preference signal below is NOT skipped: it reflects
                # a real user-preferred position regardless of why the
                # override ended, so that learning signal stays intact.
                if _explicit_clear_reason is None:
                    try:
                        self._learning_store.record_override(OverrideRecord(
                            timestamp=now,
                            window_id=window_id,
                            event_type="expired",
                            lifecycle_state=self._lifecycle_state.value,
                            override_position=_prev_override.override_position,  # type: ignore[union-attr]
                            overridden_state=_prev_override.overridden_state,  # type: ignore[union-attr]
                            overridden_position=_prev_override.overridden_position,  # type: ignore[union-attr]
                            override_duration_min=(
                                (_prev_override.expires_at - _prev_override.started_at).total_seconds() / 60  # type: ignore[union-attr]
                            ),
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            sun_azimuth=sun_position.azimuth if sun_position is not None else None,
                            sun_elevation=sun_position.elevation if sun_position is not None else None,
                            solar_relative_azimuth=(
                                sun_position.azimuth - window.azimuth if sun_position is not None else None
                            ),
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=None,   # exposure not yet computed (pre-sun-branch)
                            effective_exposure_wm2=None,
                            learned_solar_impact_factor=None,
                            decided_by=None,  # tier_decision not available (pre-sun-branch)
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: override 'expired' record failed for %s", window_id)

                # Step 6: record position preference signal for target adaptation.
                try:
                    _overridden_state_str = (
                        _prev_override.overridden_state.value  # type: ignore[union-attr]
                        if _prev_override.overridden_state is not None  # type: ignore[union-attr]
                        else ""
                    )
                    self._target_position_adapter.record_override_signal(
                        window_id=window_id,
                        overridden_state_str=_overridden_state_str,
                        override_position_internal=_prev_override.override_position,  # type: ignore[union-attr]
                        overridden_position_internal=_prev_override.overridden_position,  # type: ignore[union-attr]
                        duration_min=(
                            (_prev_override.expires_at - _prev_override.started_at).total_seconds() / 60  # type: ignore[union-attr]
                        ),
                        now=now,
                    )
                    self._mark_learning_dirty()
                except Exception:
                    pass  # never block the update cycle

            # Step 8c: lifecycle transition clears active override so the new
            # phase takes effect immediately without waiting for expiry.
            # Restart-safe: during startup grace the lifecycle state is freshly
            # recomputed (RAM), so the very first post-restart cycle would report
            # a spurious previous→current "transition" that must NOT break a
            # restored override.  A genuine later transition (e.g. morning) still
            # breaks it (grace is over by then).
            _lifecycle_break = (
                self._startup_cycles_remaining == 0
                and lifecycle_should_break_override(
                    prev=_prev_lifecycle_state,
                    new=self._lifecycle_state,
                    break_enabled=(
                        self._override_release_strategy is OverrideReleaseStrategy.LIFECYCLE
                    ),
                )
            )
            if _lifecycle_break:
                self._release_cover_stop_holds(window_id)
            if _lifecycle_break and active_override is not None:
                # Phase 9C: record lifecycle clear before removing the override.
                # Learning write is gated — functional clear always runs.
                if obs_enabled:
                    try:
                        self._learning_store.record_override(OverrideRecord(
                            timestamp=now,
                            window_id=window_id,
                            event_type="cleared_by_lifecycle",
                            lifecycle_state=self._lifecycle_state.value,
                            override_position=active_override.override_position,
                            overridden_state=active_override.overridden_state,
                            overridden_position=active_override.overridden_position,
                            override_duration_min=(
                                (now - active_override.started_at).total_seconds() / 60
                            ),
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            sun_azimuth=sun_position.azimuth if sun_position is not None else None,
                            sun_elevation=sun_position.elevation if sun_position is not None else None,
                            solar_relative_azimuth=(
                                sun_position.azimuth - window.azimuth if sun_position is not None else None
                            ),
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=None,   # exposure not yet computed (pre-sun-branch)
                            effective_exposure_wm2=None,
                            learned_solar_impact_factor=None,
                            decided_by=None,  # tier_decision not available (pre-sun-branch)
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: override 'cleared_by_lifecycle' record failed for %s", window_id)

                    # Step 6: record position preference signal for target adaptation.
                    try:
                        _lc_state_str = (
                            active_override.overridden_state.value
                            if active_override.overridden_state is not None
                            else ""
                        )
                        self._target_position_adapter.record_override_signal(
                            window_id=window_id,
                            overridden_state_str=_lc_state_str,
                            override_position_internal=active_override.override_position,
                            overridden_position_internal=active_override.overridden_position,
                            duration_min=(now - active_override.started_at).total_seconds() / 60,
                            now=now,
                        )
                        self._mark_learning_dirty()
                    except Exception:
                        pass  # never block the update cycle

                self._override_detector.clear(window_id)
                _override_release_reason = "lifecycle_transition"
                # Suppress the next tick so that tick() in this same cycle does
                # not immediately re-create the override from the user's manual
                # position before the new morning/day target has been dispatched.
                # Without this suppress, abs(manual_pos - morning_target) > tolerance
                # would fire on every transition cycle, permanently undoing the clear.
                self._override_detector.suppress_next_override_tick(window_id)
                active_override = None

            # Phase 9C: persist override state for the no-sun path; overwritten
            # with current_override at end of the normal path below.
            self._prev_overrides[window_id] = active_override

            # Phase 9F4b-3: lifecycle state change resolves any active pending outcome.
            # Gated behind obs_enabled: pending outcomes only exist when obs_enabled=True.
            if obs_enabled and _prev_lifecycle_state != self._lifecycle_state:
                _lc_pending = self._pending_outcomes.remove(window_id)
                if _lc_pending is not None:
                    try:
                        _outcome = resolve_outcome(
                            _lc_pending,
                            OutcomeResolutionInput(
                                trigger=OutcomeResolutionTrigger.LIFECYCLE,
                                resolution_timestamp=now,
                                indoor_temp_outcome_c=indoor_temperature,
                                solar_exposure_at_decision=_lc_pending.solar_exposure_at_decision,
                                cleared_by_lifecycle=True,
                                observation_interrupted=(window_id, _lc_pending.decision_timestamp)
                                in self._interrupted_decision_keys,
                                movement_observation=self._movement_take(window_id, MOVE_CAUSE_LIFECYCLE),
                            ),
                        )
                        self._store_outcome(_outcome)
                    except Exception:
                        _LOGGER.warning(
                            "Learning: outcome resolution (lifecycle) failed for %s", window_id
                        )

            # Phase 9E: learning diagnostics — computed once per window per cycle,
            # used in both the no-sun path and the normal path below.
            _learn_diag = compute_learning_diagnostics(self._learning_store, window_id, now)

            # A1: Tier-1 Safety (Storm/Wind/Rain) does not depend on the sun, so
            # a window whose safety is currently active (or still latched by a
            # release hold) must not be dropped here just because sun.sun is
            # unusable.  Such a window continues through the normal pipeline
            # in a reduced "sun-less safety" mode (see _sunless_safety below);
            # every other window keeps the unchanged no-sun behavior.
            _sunless_safety: bool = sun_position is None and self._sunless_tier1_relevant(
                window, window_id, zone,
                weather_inputs=weather_inputs,
                rain_status=_rain_status_global,
                absence_active=absence_active,
                current_state=self._current_states.get(window_id, ShadingState.OPEN),
            )

            if sun_position is None and not _sunless_safety:
                self._remember_position_without_sun(window_id, window, cover_position)
                self._remember_morning_without_sun(window_id, window, local_now, _sun_event_times)
                window_results[window_id] = WindowObservation.unavailable(
                    self._current_states.get(window_id, ShadingState.OPEN),
                    cover_position=cover_position,
                    lifecycle_state=self._lifecycle_state.value,
                    night_active=self._lifecycle_state is LifecycleState.NIGHT,
                    absence_active=absence_active,
                    override_active=active_override is not None,
                    override_expires_at=active_override.expires_at if active_override is not None else None,
                    override_source=active_override.source if active_override is not None else None,
                    override_position=(
                        100 - active_override.override_position
                        if active_override is not None else None
                    ),
                    learning_diagnostics=_learn_diag,
                )
                # Minimal execution diagnostics for the no-sun path.
                _no_sun_exec_mode = (
                    ExecutionMode.AUTOMATIC.value
                    if _exec.active_control_enabled
                    else ExecutionMode.RECOMMENDATION_ONLY.value
                )
                execution_diagnostics[window_id] = WindowExecutionDiagnostics(
                    learning_enabled=obs_enabled,
                    active_control_enabled=_exec.active_control_enabled,
                    execution_mode=_no_sun_exec_mode,
                    cover_entity_id=None,
                    cover_available=None,
                    actual_position_ha=None,
                    actual_position_internal=None,
                    assumed_position_internal=None,
                    has_position_feedback=None,
                    tier_decided_by=None,
                    target_position_internal=None,
                    target_position_ha=None,
                    is_safety=False,
                    command_allowed=None,
                    command_blocked_reason=None,
                    last_command_status=None,
                    last_command_sent_at=None,
                    service_call_sent=False,
                    service_call_failed=False,
                    execution_error=None,
                    safety_result_failed=False,
                    dispatch_suppressed_reason=None,
                    dispatch_throttled=False,
                    throttle_wait_ms=None,
                    cycle_timestamp_utc=now,
                    restore_completed=self._learning_restored,
                    required_inputs_ready=_required_inputs_ready,
                    degraded_input_codes=_degraded_input_codes,
                    lifecycle_state_at_cycle=self._lifecycle_state.value,
                    previous_lifecycle_state=_prev_lifecycle_state.value,
                    lifecycle_trigger=_lifecycle_trigger,
                    startup_grace_active=(self._startup_cycles_remaining > 0),
                    rain_status=_rain_status_global.value,
                    rain_safe_active=None,
                    rain_release_remaining_s=None,
                )
                continue

            if _sunless_safety:
                # No sun context exists for this cycle, so nothing sun-related is
                # recorded: no learning/outcome/observation records are written
                # for this window (every such block is gated on obs_enabled).
                obs_enabled = False

            # zone is already resolved at the top of the loop.
            tolerance_start = ConfigResolver.resolve(window, zone, self.global_defaults, "tolerance_start")
            tolerance_end = ConfigResolver.resolve(window, zone, self.global_defaults, "tolerance_end")

            # Sun geometry / exposure need a real sun position; in sun-less
            # safety mode they stay None (WindowDecisionInput.exposure and
            # WindowObservation.exposure are already Optional for exactly this).
            # A manual sun sector replaces the automatic one, so the exposure has to
            # cover its additional range as well; the angle still counts in full.
            _manual_sun_sector_active = (
                sun_position is not None
                and window.manual_sun_sector_start_deg is not None
                and window.manual_sun_sector_end_deg is not None
            )
            _sun_in_manual_sector = _manual_sun_sector_active and azimuth_in_sector(
                sun_position.azimuth,
                window.manual_sun_sector_start_deg,
                window.manual_sun_sector_end_deg,
            )
            sun_geometry = (
                self.sun_engine.calculate(
                    sun_position=sun_position,
                    window_azimuth=window.azimuth,
                    tolerance_start=tolerance_start,
                    tolerance_end=tolerance_end,
                    floor_level=window.floor_level,
                    overhang_depth_m=window.overhang_depth_m,
                    in_manual_sector=_sun_in_manual_sector,
                )
                if sun_position is not None else None
            )
            # Authoritative solar source (solar_source.py): a configured, valid,
            # fresh and plausible measured sensor value is authoritative; a weather/
            # cloud estimate is a diagnosed fallback only and never overrides or
            # double-damps the measured value.  The estimate is always computed so
            # the diagnostics can show the value that was (or was not) used.
            _solar_estimate = (
                self.weather_engine.calculate_effective_radiation(
                    sun_elevation_deg=sun_position.elevation,
                    cloud_cover_pct=weather_inputs.cloud_cover or 0.0,
                )
                if sun_position is not None else None
            )
            _solar_sel = classify_solar_source(
                sensor_configured=self._solar_radiation_sensor_id is not None,
                measured_wm2=weather_inputs.solar_radiation,
                measured_age_s=weather_inputs.solar_radiation_age_s,
                estimated_wm2=_solar_estimate,
                cloud_cover_pct=weather_inputs.cloud_cover,
                measured_unit=weather_inputs.solar_radiation_unit,
            )
            effective_radiation = _solar_sel.effective_radiation_wm2
            _solar_source = "sensor" if _solar_sel.source == SOURCE_MEASURED else "estimate"
            exposure = (
                self.exposure_engine.calculate(
                    sun_geometry=sun_geometry,
                    effective_solar_radiation_wm2=effective_radiation,
                    window_id=window_id,
                    timestamp=now,
                )
                if sun_geometry is not None else None
            )

            current_state = self._current_states.get(window_id, ShadingState.OPEN)

            # Effective solar sector: start from automatic geometry, then apply
            # per-window manual sector override and obstruction zones.
            _effective_in_solar_sector = (
                sun_geometry.is_in_tolerance_window if sun_geometry is not None else False
            )
            _obstruction_blocked = False

            # Manual sun sector override: replaces the automatic azimuth sector
            # for this window when both start and end degrees are configured.
            if _manual_sun_sector_active:
                _effective_in_solar_sector = (
                    sun_geometry.is_above_horizon
                    and not sun_geometry.elevation_clipped
                    and _sun_in_manual_sector
                )

            # Obstruction zones: if sun is inside an enabled obstruction zone's
            # azimuth range AND inside its optional elevation range, exposure is
            # blocked.  OR-style: any single blocking zone suppresses direct solar
            # exposure.  elevation_blocks() handles the optional range semantics —
            # both bounds None = blocks at every elevation inside the azimuth range.
            if _effective_in_solar_sector and window.obstruction_zones:
                for _oz in window.obstruction_zones:
                    if not _oz.enabled:
                        continue
                    if (
                        _oz.elevation_blocks(sun_position.elevation)
                        and azimuth_in_sector(
                            sun_position.azimuth,
                            _oz.azimuth_start_deg,
                            _oz.azimuth_end_deg,
                        )
                    ):
                        _effective_in_solar_sector = False
                        _obstruction_blocked = True
                        break

            # v1.1.1: diagnostic-only flag — a locally-shaded/unrepresentative
            # measured solar sensor is plausible for this window this cycle.
            # Never affects exposure/thresholds/shading; surfaced in
            # diagnostics/export only. See _measured_solar_may_be_locally_shaded.
            _measured_solar_underrepresentation_flag = (
                _measured_solar_may_be_locally_shaded(
                    is_in_solar_sector=_effective_in_solar_sector,
                    sun_elevation_deg=sun_position.elevation,
                    solar_source=_solar_source,
                    measured_solar_wm2=exposure.measured_solar_wm2,
                    rain_status=_rain_status_global,
                )
                if sun_position is not None and exposure is not None else False
            )

            # Comfort Engine round (2026-06-17): per-window assessment because
            # is_in_solar_sector depends on the window's azimuth tolerance.
            # outdoor/indoor temperatures are house-wide (computed outside loop).
            comfort_assessment = ComfortEngine.assess(
                outdoor_temp=weather_inputs.outdoor_temperature,
                indoor_temp=indoor_temperature,
                is_in_solar_sector=_effective_in_solar_sector,
                sun_elevation=sun_position.elevation if sun_position is not None else None,
                config=self._comfort_config,
            )

            # Tier orchestration: build_window_decision_input() is the single
            # resolution point for config inheritance and HA-convention conversion
            # (INV-18).  TierOrchestrator runs Storm/Wind (Tier 1) → Night
            # (Tier 3, early exit) → Morning (Tier 3, PositionResolver candidate,
            # B3-010) → Absence/Heat/Glare (Tier 4) → Solar (Tier 5) →
            # PositionResolver → fallback OPEN.
            # StateGuard is applied after the orchestrator returns.
            #
            # Weekday/Weekend: derive the active schedule profile from local_now
            # and patch lifecycle_config with the active night/morning positions
            # before passing it to build_window_decision_input.  This ensures
            # Night and Morning evaluators use the correct target position for
            # the current day of week without modifying the stored config.
            # _sun_event_times (computed earlier this cycle, same instance
            # get_lifecycle_state() above already used) must be threaded
            # through here too -- otherwise a configured sun-event morning
            # trigger would resolve to a DIFFERENT (unclamped/wrong-day)
            # time here than the one that actually governed this cycle's
            # real MORNING/DAY decision.
            _active_lc_profile = self.lifecycle_engine.active_profile(
                local_now, self._lifecycle_config, _sun_event_times
            )
            # B3-010 diagnostics: which schedule source (same_every_day/
            # weekday/weekend) and month-gate applied this cycle — read-only,
            # threaded into _record_decision_trace()'s existing lifecycle_authority
            # block below; never affects control.
            _lc_schedule_diag = self.lifecycle_engine.schedule_diagnostics(
                local_now, self._lifecycle_config, self._lifecycle_state
            )
            _effective_lifecycle_config = replace(
                self._lifecycle_config,
                night_position=_active_lc_profile.night_position,
                morning_position=_active_lc_profile.morning_position,
            )
            # The per-window rain settings (enabled / safe position INTERNAL /
            # release delay) come from _window_rain_config() further below.
            # _early_hw_type is used below for wind/storm position correction
            # and Night Hard Hold; resolved once here to avoid duplication.
            _early_cg = self.cover_groups.get(window.cover_group_id)
            _early_hw_type = (
                _early_cg.hardware_type
                if _early_cg is not None
                else CoverHardwareType.GENERIC
            )
            # B3-010 fix: primary entity_id + its cached invert_position, resolved
            # cheaply this early (cache read only, no HA/detection calls) so every
            # to_ha_position() call in THIS per-window block before the real
            # capability-aware exec pass (~line 5200) can pass the correct
            # `invert=` and stay in the SAME convention the eventual real dispatch
            # payload uses. Without this, an inverted cover's HA-convention values
            # computed here (position-recovery direction check, morning diagnostics)
            # would silently use the wrong formula (100-x instead of x) and disagree
            # with both the real dispatch payload and the actual observed position.
            # None/False when the entity isn't cached yet (first-ever cycle for this
            # cover) -- matches to_ha_position()'s own invert=False default, so this
            # is never worse than the pre-existing behavior, only better once cached.
            _early_entity_id = (
                _early_cg.cover_ids[0] if _early_cg is not None and _early_cg.cover_ids else None
            )
            _early_invert_position = (
                self._cover_capabilities[_early_entity_id].invert_position
                if _early_entity_id is not None and _early_entity_id in self._cover_capabilities
                else False
            )
            # B3-010: best-known CURRENT position (internal convention,
            # already normalized by AssumedStateManager regardless of the
            # cover's own invert quirk — no invert= needed here) for
            # TierOrchestrator's numeric presence_uncertain direction check.
            # Only populated when AssumedStateManager itself considers the
            # position trustworthy (reliable feedback, or a sufficiently
            # confident assumed value) — otherwise None, the explicit
            # conservative Unknown-path WindowDecisionInput.
            # current_position_internal documents.
            _early_current_position_internal: int | None = None
            if _early_entity_id is not None and self.assumed_state_manager.is_position_trustworthy(
                _early_entity_id, local_now
            ):
                _early_assumed_state = self.assumed_state_manager.get_state(_early_entity_id, local_now)
                if _early_assumed_state is not None:
                    _early_current_position_internal = _early_assumed_state.assumed_position

            # B3-010 Morning Reconciliation: the still-pending target (if
            # any) for TODAY's occurrence, IN INTERNAL CONVENTION, resolved
            # BEFORE evaluation so MorningEvaluator can re-propose it (see
            # evaluators/morning_evaluator.py). Gated on BOTH
            # is_current_occurrence() (local_now.date() matching the
            # record's own occurrence_date -- no cross-day catch-up) AND
            # lifecycle_state is DAY specifically -- never re-proposed
            # during NIGHT/EVENING.
            #
            # B3-010 R10 (scope correction): the per-cover, live-polled
            # arrival-confirmation check that used to run here (reusing
            # cover_control/dispatch_completion.evaluate_travel_status(),
            # plus a completion-only fallback for unreliable-
            # feedback covers in the post-dispatch block) was removed. It
            # was a real, correct fix for the R8 command-echo bug it
            # targeted, but proving CONFIRMED PHYSICAL ARRIVAL is B3-021's
            # ("Completion-Neudefinition") scope, not B3-010's -- the
            # canonical B3-010 acceptance only requires that the configured
            # morning position act in the runtime path, not that arrival be
            # confirmed. The R8 bug's specific failure mode (claiming
            # position confirmation from SmartShading's own just-sent
            # command echoed back through AssumedStateManager) cannot recur
            # under the R10 design because no confirmed-arrival claim is
            # made at all any more: an occurrence becomes `dispatched` (see
            # mark_dispatched() below) directly from a real
            # ExecutionStatus.SENT with no ExecutionStatus.FAILED in the
            # same result set -- an honest, weaker claim ("the command left
            # SmartShading"), never a stand-in for "the cover physically
            # arrived".
            # B3-010 R14: a `pending` occurrence (left over from a technical
            # non-execution on its own creation cycle) is re-proposable on
            # ANY cycle -- periodic or event-triggered alike -- UNTIL it has
            # had its ONE real dispatch-capable attempt (see
            # MorningOccurrence.dispatch_attempted's own docstring and
            # mark_dispatch_attempted() in morning_reconciliation.py).
            # pending_target_position_internal() itself enforces this bound
            # (occ.dispatch_attempted -> None); no separate event-vs-
            # periodic distinction is made here any more (the R13
            # event-gating mechanism was found to still "conserve
            # historical Morning authority" indefinitely across unrelated
            # later real events, which is not fachlich justified -- see
            # this module's own docstring section for the full rationale).
            _early_morning_pending_target = _morning_reconciliation_module.pending_target_position_internal(
                self._morning_reconciliation.get(window_id), today=local_now.date(),
                lifecycle_state_is_day=self._lifecycle_state is LifecycleState.DAY,
            )

            # B3-010 R12: missed-Morning-event detection, corrected again.
            # Occurrence state is RAM-only for the CURRENT process (see the
            # persisted marker below for cross-restart/-reload
            # disambiguation) -- so a HA restart/reload starts with an
            # empty self._morning_reconciliation and, without this check, a
            # window whose MORNING transition already happened before the
            # restart would simply never receive its configured morning
            # position again until the NEXT calendar day's transition.
            #
            # R12 fix: the R11 condition (DAY + enabled + not-DISABLED +
            # month-active) proved only that Morning is theoretically
            # ELIGIBLE today -- NOT that today's trigger has actually FIRED
            # yet. A coordinator started before the configured trigger time
            # would have wrongly created a "missed" occurrence hours early.
            # Fixed by requiring self.lifecycle_engine.is_morning_trigger_due()
            # -- the SAME Fixed-Time/Sun-Elevation/BOTH/sun-event/Weekday-
            # Weekend/month-gate semantics get_lifecycle_state() itself uses
            # for the real transition, reused verbatim (see that method's
            # own docstring), never a second, parallel trigger computation.
            #
            # Gated on self._morning_missed_event_checked (a dedicated,
            # honestly-named marker: "have we already performed this check
            # for this window, this coordinator-instance lifetime" --
            # checked and set exactly once, independent of dispatch-
            # suppression timing; NOT self._startup_cycles_remaining, which
            # remains purely a technical dispatch-suppression counter and
            # never itself triggers an occurrence).
            #
            # The persisted last-processed-occurrence-date marker (see
            # self._morning_last_processed / _load_morning_last_processed_marker
            # below) resolves the R11-disclosed reload/restart-vs-already-
            # processed ambiguity: if today's date is already recorded for
            # this window, no occurrence is created here at all, regardless
            # of whether the trigger is due -- Morning for today is already
            # accounted for.
            #
            # _active_lc_profile.morning_position is still in HA convention
            # here (build_window_decision_input() below is the single
            # config-resolution boundary that converts it to internal, per
            # this file's own module docstring) -- converted the SAME way
            # (_ha_to_internal(), a fixed 100-x with no per-cover invert,
            # since this is a window-level target, not tied to one
            # physical cover's own invert quirk) build_window_decision_input()
            # itself uses for morning_position.
            # R14 item 2: record real evidence this window was genuinely
            # observed in LifecycleState.NIGHT today -- unconditional, every
            # cycle NIGHT applies (idempotent same-day overwrite, exactly
            # like _set_morning_occurrence's own many-cycles-write pattern
            # for _morning_last_processed). This is the minimal fachlich
            # evidence missed_transition_proven below requires beyond "the
            # trigger time has passed": proof THIS window's own Night phase
            # genuinely happened, not merely that today's clock already
            # passed the configured trigger. Excluded windows mirror the
            # missed-check's own exclusion below -- a window never under
            # lifecycle control has no real Night evidence to record either.
            if self._lifecycle_state is LifecycleState.NIGHT and window.behavior_mode not in (
                WindowBehaviorMode.ABSENCE_ONLY, WindowBehaviorMode.DISABLED_AUTOMATIC,
            ):
                if self._night_last_started.get(window_id) != local_now.date():
                    self._night_last_started[window_id] = local_now.date()
                    self._mark_learning_dirty()

            if window_id not in self._morning_missed_event_checked:
                self._morning_missed_event_checked.add(window_id)
                _missed_check_morning_position_internal = (
                    to_internal_position(_active_lc_profile.morning_position, invert=False)
                    if _active_lc_profile.morning_position is not None else None
                )
                _missed_check_already_processed_today = (
                    self._morning_last_processed.get(window_id) == local_now.date()
                )
                # R14 item 2: missed_transition_proven -- is_morning_trigger_due()
                # alone only proves the configured clock trigger has passed,
                # NOT that a real Morning transition was ever actually missed.
                # A fresh install, a newly added window, or a window newly
                # switched into lifecycle control today has no Night
                # evidence at all and must NOT receive a blind catch-up
                # merely because the clock already reads past the trigger.
                # The valid evidence window is exactly [today, yesterday]:
                # Night typically starts the evening BEFORE the Morning
                # trigger fires (crossing local midnight), but a same-day
                # Night+Morning pair (e.g. a very early configured trigger)
                # is also valid -- never anything older, which would mean
                # no NEW Night was ever observed since (a real technical
                # gap, not evidence of today's specific missed transition).
                _missed_check_night_evidence_date = self._night_last_started.get(window_id)
                _missed_check_transition_proven = _missed_check_night_evidence_date in (
                    local_now.date(), local_now.date() - timedelta(days=1),
                )
                if (
                    self._lifecycle_state is LifecycleState.DAY
                    and not _missed_check_already_processed_today
                    and self.lifecycle_engine.is_morning_trigger_due(
                        local_now, _sun_elevation, self._lifecycle_config, _sun_event_times,
                    )
                    and _missed_check_transition_proven
                    and window.behavior_mode not in (
                        WindowBehaviorMode.ABSENCE_ONLY, WindowBehaviorMode.DISABLED_AUTOMATIC,
                    )
                    and not _morning_reconciliation_module.is_current_occurrence(
                        self._morning_reconciliation.get(window_id), today=local_now.date(),
                    )
                    and _missed_check_morning_position_internal is not None
                ):
                    self._morning_reconciliation[window_id] = _morning_reconciliation_module.start_occurrence(
                        window_id=window_id, occurrence_date=local_now.date(),
                        target_position_internal=_missed_check_morning_position_internal, now=local_now,
                    )
                    _early_morning_pending_target = _morning_reconciliation_module.pending_target_position_internal(
                        self._morning_reconciliation.get(window_id), today=local_now.date(),
                        lifecycle_state_is_day=True,
                    )

            _rain_prot_enabled, _rain_safe_internal, _rain_delay_min = (
                self._window_rain_config(window)
            )

            # --- Per-window contact sensor reading(s) -----------------------------
            # A window may have several contacts (multiple sashes, a door+window
            # pair): build one reading per configured contact and aggregate them
            # (any open → open).  A single-contact window keeps prior behaviour.
            _cs_ids = window.contact_entity_ids
            _cs_configured = bool(_cs_ids)
            _cs_entity_id = _cs_ids[0] if _cs_ids else None  # legacy single (compat)
            _cs_readings = []
            for _eid in _cs_ids:
                _st_obj = self.hass.states.get(_eid)
                _cs_readings.append(_build_contact_reading(
                    entity_id=_eid,
                    hass_state=_st_obj.state if _st_obj is not None else None,
                    read_at_utc=_st_obj.last_updated if _st_obj is not None else None,
                    now_utc=now,
                ))
            _cs_agg = _aggregate_contact_readings(_cs_readings)
            _cs_reading = _build_contact_reading(
                entity_id=None, hass_state=None, read_at_utc=_cs_agg.read_at_utc,
                now_utc=now,
            )
            # Carry the aggregated status/staleness (build_contact_reading from a
            # None state yields UNKNOWN/closed defaults; override with the aggregate).
            from dataclasses import replace as _dc_replace
            _cs_reading = _dc_replace(
                _cs_reading, status=_cs_agg.status, is_stale=_cs_agg.is_stale)
            _vent_pos_ha: int = (
                window.window_open_night_position_ha
                if window.window_open_night_position_ha is not None
                else _DEFAULT_VENT_POS_HA
            )
            _vent_pos_internal: int = to_internal_position(_vent_pos_ha)

            # Heat protection release hysteresis (v1.2.0-beta.1, T9): read the
            # latch persisted from the PRIOR cycle before building this
            # cycle's WDI. See engines/heat_hysteresis.py and self._heat_active.
            _heat_was_active = self._heat_active.get(window_id, False)

            _wind_enabled = self._window_wind_enabled(window)
            wdi = build_window_decision_input(
                window=window,
                zone=zone,
                global_defaults=self.global_defaults,
                shade_position_defaults=self.shade_position_defaults,
                lifecycle_config=_effective_lifecycle_config,
                lifecycle_state=self._lifecycle_state,
                absence_active=absence_active,
                current_shading_state=current_state,
                outdoor_temp_c=weather_inputs.outdoor_temperature,
                indoor_temp_c=indoor_temperature,
                exposure=exposure,
                is_in_solar_sector=_effective_in_solar_sector,
                comfort_config=self._comfort_config,
                wind_speed_ms=weather_inputs.wind_speed,
                wind_gust_ms=weather_inputs.wind_gust,
                weather_condition=weather_inputs.weather_condition_enum,
                storm_protection_enabled=self._storm_protection_enabled,
                wind_protection_enabled=_wind_enabled,
                wind_threshold_ms=self._window_wind_threshold_ms(window),
                rain_status=_rain_status_global,
                rain_protection_enabled=_rain_prot_enabled,
                rain_safe_position=_rain_safe_internal,
                rain_release_delay_min=_rain_delay_min,
                active_override=active_override,
                override_detection_tolerance=self._override_detection_tolerance,
                override_release_strategy=self._override_release_strategy,
                override_allow_comfort_actions=self._override_allow_comfort_actions,
                override_allow_protection_actions=self._override_allow_protection_actions,
                night_block_on_window_open=window.night_block_on_window_open,
                night_lift_on_window_open=window.night_lift_on_window_open,
                window_open_night_position=_vent_pos_internal,
                contact_status=_cs_reading.status,
                presence_uncertain=presence_uncertain,
                absence_resume_pending=self._absence_resume_pending,
                absence_kept_without_reading=absence_kept_without_reading,
                heat_previously_active=_heat_was_active,
                current_position_internal=_early_current_position_internal,
                morning_reconciliation_pending_target_internal=_early_morning_pending_target,
            )
            if _glare_awaiting_solar_sensor:
                wdi = replace(wdi, glare_awaiting_solar_sensor=True)
            if (
                self._lifecycle_state is LifecycleState.MORNING
                and self._morning_already_handled(window_id, current_state, local_now.date())
            ):
                # A repeated change to morning: evaluated like an ordinary day cycle.
                wdi = replace(wdi, effective_behavior=replace(
                    wdi.effective_behavior, morning_position=None))
            # P2 provenance: snapshot the pre-adaptation (config) WDI so the
            # deterministic baseline can be evaluated from the same input.
            _wdi_preadapt = wdi
            try:
                self._reset_learning_for_changed_positions(window_id, now)
            except Exception:
                _LOGGER.warning(
                    "Learning: position comparison failed for %s (non-fatal)", window_id)
            _adapt_trace = None
            _any_pos_adapted = False
            _normal_cfg_ha = None
            _normal_eff_ha = None
            _adapt_conf_level = "very_low"
            _adapt_strength = 0.0

            # Adaptation Application (9F17): apply the last-cycle AdaptiveProfile
            # to the resolved BehaviorConfig.  Only when obs_enabled=True — when
            # observation is disabled, _NEUTRAL_ADAPTIVE_PROFILE is always used
            # and the WDI remains as resolved from config (no learning-based change).
            if obs_enabled:
                _adapt_profile = self._adaptive_profiles.get(window_id, _NEUTRAL_ADAPTIVE_PROFILE)
                _adapt_conf_level = _adapt_profile.confidence_level
                _adapt_strength = _adapt_profile.adaptation_strength
                _adapted_bc, _adapt_trace = apply_adaptive_profile(
                    wdi.effective_behavior,
                    _adapt_profile,
                    window_id=window_id,
                    now=now,
                )
                self._adaptation_traces[window_id] = _adapt_trace

                # P9A Unified Solar Threshold Resolver — composes the learned solar
                # delta (adapted − configured) and the forecast delta EXACTLY ONCE
                # with a single final clamp.  Replaces the former sequential
                # adaptive-then-forecast threshold mutation (which clamped twice).
                # Measured solar irradiance stays authoritative; forecast only
                # shifts the precautionary entry thresholds.
                _cfg_bc = _wdi_preadapt.effective_behavior
                _fc_applied = _forecast_modifier is not None and _forecast_modifier.applied
                _solar_res = resolve_solar_thresholds(
                    configured_light_wm2=_cfg_bc.light_shade_threshold_wm2,
                    configured_normal_wm2=_cfg_bc.normal_shade_threshold_wm2,
                    configured_strong_wm2=_cfg_bc.strong_shade_threshold_wm2,
                    learned_delta_light=(_adapted_bc.light_shade_threshold_wm2
                                         - _cfg_bc.light_shade_threshold_wm2),
                    learned_delta_normal=(_adapted_bc.normal_shade_threshold_wm2
                                          - _cfg_bc.normal_shade_threshold_wm2),
                    learned_delta_strong=(_adapted_bc.strong_shade_threshold_wm2
                                          - _cfg_bc.strong_shade_threshold_wm2),
                    forecast_delta_wm2=(_forecast_modifier.threshold_delta_wm2
                                        if _fc_applied else 0.0),
                    forecast_available=_fc_applied,
                    forecast_trust_score=(_forecast_modifier.trust_score
                                          if _forecast_modifier is not None else None),
                )
                _adapted_bc = replace(
                    _adapted_bc,
                    light_shade_threshold_wm2=_solar_res.effective_light_wm2,
                    normal_shade_threshold_wm2=_solar_res.effective_normal_wm2,
                    strong_shade_threshold_wm2=_solar_res.effective_strong_wm2,
                )
                self._cycle_solar_resolution[window_id] = _solar_res
                # P11.3 closure: read-only solar-transformation + entry-threshold
                # provenance from values ALREADY computed this cycle (no recompute).
                # Cloud is reflected in the source value (measured) or applied once in
                # the estimate path — never a second time here.
                self._cycle_solar_provenance[window_id] = {
                    "exposure": exposure,
                    "base_solar_wm2": effective_radiation,
                    "solar_source": _solar_source,
                    "solar_selection": _solar_sel,
                    "glare_protection_enabled": wdi.effective_behavior.glare_protection_enabled,
                    "glare_min_exposure_wm2": wdi.effective_behavior.glare_min_exposure_wm2,
                    "configured_light_wm2": _cfg_bc.light_shade_threshold_wm2,
                    "configured_normal_wm2": _cfg_bc.normal_shade_threshold_wm2,
                    "configured_strong_wm2": _cfg_bc.strong_shade_threshold_wm2,
                }
                wdi = replace(wdi, effective_behavior=_adapted_bc)

                # Step 6: per-window learned target position adaptation.
                # Runs after heat threshold adaptation so position deltas are
                # applied to the final BehaviorConfig before tier evaluation.
                _light_cfg_ha = to_ha_position(wdi.effective_behavior.light_shade_position)
                _normal_cfg_ha = to_ha_position(wdi.effective_behavior.normal_shade_position)
                _strong_cfg_ha = to_ha_position(wdi.effective_behavior.strong_shade_position)
                _light_eff_ha, _normal_eff_ha, _strong_eff_ha, _any_pos_adapted = (
                    self._target_position_adapter.get_effective_targets(
                        window_id=window_id,
                        light_ha=_light_cfg_ha,
                        normal_ha=_normal_cfg_ha,
                        strong_ha=_strong_cfg_ha,
                        confidence_level=_adapt_profile.confidence_level,
                    )
                )
                if _any_pos_adapted:
                    _adapted_eb = replace(
                        wdi.effective_behavior,
                        light_shade_position=to_internal_position(_light_eff_ha),
                        normal_shade_position=to_internal_position(_normal_eff_ha),
                        strong_shade_position=to_internal_position(_strong_eff_ha),
                    )
                    wdi = replace(wdi, effective_behavior=_adapted_eb)

                _eff_ha = {"light": _light_eff_ha, "normal": _normal_eff_ha,
                           "strong": _strong_eff_ha}
                _cfg_ha = {"light": _light_cfg_ha, "normal": _normal_cfg_ha,
                           "strong": _strong_cfg_ha}

                # P8 — persistent adoption injection (single Tier-5 parameter,
                # BELOW manual preference, ABOVE the P7 experiment).  Runs before
                # the experiment so a P7 experiment tests -5 pp against the adopted
                # base; the shared cumulative cap keeps total ≤ -10 pp vs config.
                try:
                    wdi = self._adoption_apply(
                        zone=zone, window=window, window_id=window_id, wdi=wdi,
                        eff_ha=_eff_ha, cfg_ha=_cfg_ha,
                        exposure_wm2=exposure.effective_exposure,
                        outdoor_temp=weather_inputs.outdoor_temperature, now=now,
                    )
                except Exception:
                    _LOGGER.warning(
                        "Learning: adoption injection failed for %s (non-fatal)", window_id
                    )

                # P7 — bounded experiment injection (single Tier-5 parameter).
                # Strictly gated; never bypasses any higher authority because it
                # only overrides one intensity position BEFORE the tier evaluation,
                # so every downstream resolver/clamp/harmonization/command-filter
                # still applies.  Returns the (possibly) modified wdi.
                try:
                    _nc_hold_pre = self._night_contact_holds.get(window_id)
                    _nc_blocked_pre = (
                        _nc_hold_pre is not None
                        and (_nc_hold_pre.blocked_this_night or _nc_hold_pre.night_vent_active)
                    )
                    wdi = self._experiment_try_inject(
                        zone=zone, window=window, window_id=window_id, wdi=wdi,
                        eff_ha=_eff_ha, cfg_ha=_cfg_ha,
                        exposure_wm2=exposure.effective_exposure,
                        outdoor_temp=weather_inputs.outdoor_temperature,
                        in_solar_sector=_effective_in_solar_sector,
                        manual_pref_active=_any_pos_adapted,
                        current_state=current_state,
                        night_contact_blocked=_nc_blocked_pre,
                        now=now,
                    )
                except Exception:
                    _LOGGER.warning(
                        "Learning: experiment injection failed for %s (non-fatal)", window_id
                    )

                # P9A Tier-Order Resolver — project the FINAL effective per-intensity
                # set onto Strong ≤ Normal ≤ Light so no adaptive change (manual
                # preference, adoption, experiment, learned position) can invert the
                # semantic stages.  Pure projection of the effective set; never
                # rewrites stored configuration.
                try:
                    _eb = wdi.effective_behavior
                    _proj = project_tier_order(
                        light_ha=to_ha_position(_eb.light_shade_position),
                        normal_ha=to_ha_position(_eb.normal_shade_position),
                        strong_ha=to_ha_position(_eb.strong_shade_position),
                    )
                    if _proj.projected:
                        wdi = replace(wdi, effective_behavior=replace(
                            _eb,
                            light_shade_position=to_internal_position(_proj.light_ha),
                            normal_shade_position=to_internal_position(_proj.normal_ha),
                            strong_shade_position=to_internal_position(_proj.strong_ha),
                        ))
                    self._cycle_tier_order[window_id] = _proj
                except Exception:
                    _LOGGER.warning(
                        "Learning: tier-order projection failed for %s (non-fatal)", window_id
                    )

                # P9A Strategy Resolver — observe/recommend only (no control
                # authority).  Builds a ShadingStrategyCandidate for diagnostics.
                try:
                    self._strategy_observe(
                        window=window, window_id=window_id, wdi=wdi,
                        exposure_wm2=exposure.effective_exposure,
                        in_solar_sector=_effective_in_solar_sector,
                        current_state=current_state, outdoor_temp=weather_inputs.outdoor_temperature,
                        solar_resolution=_solar_res, now=now)
                except Exception:
                    _LOGGER.warning(
                        "Learning: strategy observe failed for %s (non-fatal)", window_id
                    )
            # else: wdi stays as resolved from config; neutral profile is implied.

            # Per-window behavior mode (v1.0): restrict which tiers are active.
            # Safety (Tier 1: Storm/Wind) is never suppressed regardless of mode.
            # Extracted to a pure helper (P2) so the deterministic baseline pass
            # applies the identical masking before its own tier evaluation.
            wdi = _apply_window_behavior_mode(wdi, window.behavior_mode)

            # Resolve this cycle's heat-hysteresis state and persist it for
            # the NEXT cycle's _heat_was_active read above. Computed from the
            # POST-behavior-mode-masking wdi (heat thresholds are forced to
            # None for ABSENCE_ONLY / ABSENCE_AND_SCHEDULE / DISABLED_AUTOMATIC
            # by _apply_window_behavior_mode() above) — otherwise the latch
            # would persist a stale "active" state computed against thresholds
            # HeatEvaluator itself never actually sees this cycle. Same pure
            # function, same inputs HeatEvaluator uses internally — a cheap,
            # side-effect-free recomputation, not a second implementation
            # (engines/heat_hysteresis.py).
            _heat_result = resolve_heat_needed(
                outdoor_temp_c=wdi.outdoor_temp_c,
                indoor_temp_c=wdi.indoor_temp_c,
                outdoor_entry_c=wdi.effective_behavior.heat_outdoor_threshold_c,
                indoor_entry_c=wdi.effective_behavior.heat_indoor_threshold_c,
                hysteresis_c=wdi.effective_behavior.heat_hysteresis_c,
                previously_active=_heat_was_active,
            )
            self._heat_active[window_id] = _heat_result.active

            # A1: with unusable sun data only Tier-1 may act; everything else
            # holds (see TierOrchestrator.evaluate_without_sun).
            if _sunless_safety:
                tier_decision = self._tier_orchestrator.evaluate_without_sun(wdi)
            else:
                tier_decision = self._tier_orchestrator.evaluate_window(wdi)

            # Diagnostics-only: was Heat's own hysteresis-resolved decision
            # active this cycle but a higher-priority tier (Safety early-exit,
            # Lifecycle early-exit, another Tier 4 floor via PositionResolver,
            # or the Tier 2 Manual Override policy) decided the final outcome
            # instead? Never affects the decision itself — read-only, for
            # support-export/diagnostics visibility (T9 section 6).
            _heat_overlaid = _heat_result.active and tier_decision.decided_by != "HeatEvaluator"
            _heat_diag_reason = "overlaid_by_higher_priority" if _heat_overlaid else _heat_result.reason
            _heat_outdoor_entry_c = wdi.effective_behavior.heat_outdoor_threshold_c
            _heat_indoor_entry_c = wdi.effective_behavior.heat_indoor_threshold_c
            _heat_outdoor_exit_c = (
                _heat_outdoor_entry_c - wdi.effective_behavior.heat_hysteresis_c
                if _heat_outdoor_entry_c is not None else None
            )
            _heat_indoor_exit_c = (
                _heat_indoor_entry_c - wdi.effective_behavior.heat_hysteresis_c
                if _heat_indoor_entry_c is not None else None
            )
            _heat_outdoor_temp_c = wdi.outdoor_temp_c
            _heat_indoor_temp_c = wdi.indoor_temp_c

            # P2 Decision Provenance: evaluate the deterministic baseline from the
            # un-adapted config WDI.  The orchestrator is pure (stateless), so this
            # extra evaluation has no side effects: it never touches StateGuard,
            # transitions, override detection, AssumedState, or dispatch.  Used for
            # provenance only and only when observation is enabled.
            _baseline_decision = None
            _prov_fingerprint = ""
            _prov_generation = 0
            # P2: one decision_id per window per observation cycle.  Shared by the
            # PendingOutcome (if a transition creates one) and the decision record,
            # so the outcome is later attached by decision_id (authoritative v2 path).
            _decision_id = uuid.uuid4().hex if obs_enabled else None
            if obs_enabled:
                try:
                    _wdi_baseline = _apply_window_behavior_mode(_wdi_preadapt, window.behavior_mode)
                    _baseline_decision = self._tier_orchestrator.evaluate_window(_wdi_baseline)
                    _prov_fingerprint, _prov_generation = self._config_fingerprint_for_window(window, zone)
                except Exception:
                    _baseline_decision = None

            # --- Hardware-aware Safety Position Correction -------------------------
            # The evaluators (WindEvaluator, StormEvaluator) produce
            # target_position=0 (internal: 0=open).  For ROLLER_SHUTTER and
            # VENETIAN_BLIND, internal 0 → HA 100 (retracted/raised) — correct.
            # For an AWNING, "safe" means retracted which is HA 0 (= internal 100).
            # Without this correction it would be sent to HA 100% (fully
            # extended) during a wind/storm event — the most exposed position
            # possible.  An EXTERIOR_SCREEN is a vertical cover (HA 100 = raised
            # = safe), like roller shutters and venetian blinds.
            if tier_decision.shading_state in (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE):
                _hw_safe_pos = _HARDWARE_SAFE_POSITIONS.get(_early_hw_type, 0)
                if tier_decision.target_position != _hw_safe_pos:
                    tier_decision = replace(
                        tier_decision,
                        target_position=_hw_safe_pos,
                    )

            # --- Wind/Storm Release Hold (Hysteresis) ------------------------------
            # Prevent premature safety-state release when wind drops between scan
            # cycles.  Each safety state is held for _*_HOLD_S seconds after the
            # evaluator last fired — covers stay retracted through momentary lulls.
            #
            # Priority: STORM_SAFE > WIND_SAFE.  If the storm hold fires, it
            # overrides a WIND_SAFE decision from the current evaluator run.
            # Night Hard Hold and Manual Override are exempt — they are applied
            # after this block and carry their own exemption checks.
            _hw_safe_pos = _HARDWARE_SAFE_POSITIONS.get(_early_hw_type, 0)
            _eval_is_storm = tier_decision.shading_state is ShadingState.STORM_SAFE
            _eval_is_wind  = tier_decision.shading_state is ShadingState.WIND_SAFE

            # Sensor-unavailable flags: True when the wind sensor (and, for
            # storm, the weather condition source) cannot provide a reading.
            # Passed to the holds so they extend rather than release when data
            # disappears while a safety latch is active (Part 4).
            _wind_no_measurement = (
                weather_inputs.wind_speed is None
                and weather_inputs.wind_gust is None
            )
            # A configured dedicated wind sensor that delivers no usable value
            # (unavailable, unsupported unit, invalid number) keeps a latched
            # hold: a lower reading from another source (the weather entity)
            # does not confirm that the wind the sensor measured has dropped.
            # The hold releases normally once the sensor delivers again.
            _sensor_status = weather_inputs.wind_source_status.get("sensor")
            _wind_sensor_lost = (
                self._wind_speed_sensor_id is not None
                and _sensor_status is not None
                and _sensor_status != WIND_MEASURED
            )
            _wind_sensor_unavailable = _wind_no_measurement or _wind_sensor_lost
            # Storm: without any wind value the weather condition still
            # confirms the situation, unless the dedicated sensor is the
            # configured source of truth and it is lost.
            _storm_sensor_unavailable = _wind_sensor_lost or (
                _wind_no_measurement and weather_inputs.weather_condition is None
            )

            _storm_h = self._storm_holds.setdefault(window_id, _SafetyHold(_hold_s=_STORM_HOLD_S))
            _wind_h  = self._wind_holds.setdefault(window_id,  _SafetyHold(_hold_s=_WIND_HOLD_S))

            _storm_held = _storm_h.update(
                evaluator_triggered=_eval_is_storm,
                now=now,
                sensor_unavailable=_storm_sensor_unavailable,
            )
            _wind_held = _wind_h.update(
                evaluator_triggered=_eval_is_wind,
                now=now,
                sensor_unavailable=_wind_sensor_unavailable,
            )

            if (_wind_sensor_lost and (_storm_held or _wind_held)
                    and not (_eval_is_storm or _eval_is_wind)):
                _wind_sensor_held_windows.add(window_id)

            if _storm_held and not _eval_is_storm:
                # Storm hold still active but evaluator no longer returns STORM_SAFE.
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.STORM_SAFE,
                    target_position=_hw_safe_pos,
                    decided_by="StormSafeHold",
                    category=DecisionCategory.SAFETY,
                )
            elif _wind_held and not _eval_is_wind and tier_decision.shading_state is not ShadingState.STORM_SAFE:
                # Wind hold active, not in any storm state.
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.WIND_SAFE,
                    target_position=_hw_safe_pos,
                    decided_by="WindSafeHold",
                    category=DecisionCategory.SAFETY,
                )

            # --- Rain Safe Position Correction + Release Hold ----------------------
            # Mirror of the storm/wind position-correction block above.
            # AWNING: "safe" is HA 0 = retracted (internal 100); EXTERIOR_SCREEN and
            # the other vertical covers: HA 100 = raised (internal 0).  All taken
            # from HARDWARE_RAIN_SAFE_POSITIONS (internal) via _rain_safe_internal.
            # Position correction is only needed if the evaluator fired directly.
            if tier_decision.shading_state is ShadingState.RAIN_SAFE:
                if tier_decision.target_position != _rain_safe_internal:
                    tier_decision = replace(tier_decision, target_position=_rain_safe_internal)

            # Rain hysteresis hold — dry cooldown via per-call hold_s override.
            # RAIN_SAFE does not override STORM_SAFE or WIND_SAFE (lower priority).
            _eval_is_rain = tier_decision.shading_state is ShadingState.RAIN_SAFE
            _rain_sensor_unavailable = _rain_status_global is _RainStatus.UNKNOWN
            _rain_h = self._rain_holds.setdefault(window_id, _SafetyHold(_hold_s=_RAIN_HOLD_S))
            _rain_held = _rain_h.update(
                evaluator_triggered=_eval_is_rain,
                now=now,
                sensor_unavailable=_rain_sensor_unavailable,
                hold_s=_rain_delay_min * 60,
            )
            if (
                _rain_held
                and not _eval_is_rain
                and tier_decision.shading_state not in (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE)
            ):
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.RAIN_SAFE,
                    target_position=_rain_safe_internal,
                    decided_by="RainSafeHold",
                    category=DecisionCategory.SAFETY,
                )

            if self._debug_logging_enabled:
                _tier_ha = (
                    to_ha_position(tier_decision.target_position)
                    if tier_decision.target_position is not None else None
                )
                _LOGGER.debug(
                    "SmartShading: evaluator: window=%s decided_by=%s state=%s ha_target=%s",
                    window_id,
                    tier_decision.decided_by,
                    tier_decision.shading_state.value if hasattr(tier_decision.shading_state, "value") else tier_decision.shading_state,
                    _tier_ha,
                )

            # --- Night Contact Hold ------------------------------------------------
            # Post-safety modifier: Option A (block night move while contact OPEN),
            # Option B (lift to NIGHT_VENT when contact opens after night move done).
            # Runs BEFORE Night Hard Hold so NIGHT_VENT is exempt from NightHardHold.
            # Safety states (STORM_SAFE / WIND_SAFE / RAIN_SAFE) are never modified.
            _nc_hold = self._night_contact_holds.setdefault(window_id, _NightContactHold())
            _nc_hold.on_lifecycle_transition(night_active=_night_interval_active)
            _nc_action = _nc_hold.evaluate(
                contact_open=_cs_reading.status is _ContactStatus.OPEN,
                contact_unknown=_cs_reading.status is _ContactStatus.UNKNOWN,
                night_active=_night_interval_active,
                night_block_enabled=wdi.effective_behavior.night_block_on_window_open,
                night_lift_enabled=wdi.effective_behavior.night_lift_on_window_open,
                night_decision_pending=tier_decision.shading_state is ShadingState.NIGHT_CLOSED,
            )
            if _nc_action == _NightContactAction.BLOCK:
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.OPEN,
                    target_position=None,
                    decided_by="NightContactBlock",
                    category=DecisionCategory.LIFECYCLE,
                )
            elif _nc_action == _NightContactAction.CATCH_UP:
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.NIGHT_CLOSED,
                    target_position=wdi.effective_behavior.night_position,
                    decided_by="NightContactCatchUp",
                    category=DecisionCategory.LIFECYCLE,
                )
            elif _nc_action == _NightContactAction.HOLD_NIGHT_VENT:
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.NIGHT_VENT,
                    target_position=wdi.effective_behavior.window_open_night_position,
                    decided_by="NightContactVent",
                    category=DecisionCategory.LIFECYCLE,
                )
            elif _nc_action == _NightContactAction.RETURN_TO_NIGHT:
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.NIGHT_CLOSED,
                    target_position=wdi.effective_behavior.night_position,
                    decided_by="NightContactReturnToNight",
                    category=DecisionCategory.LIFECYCLE,
                )

            # --- Night Hard Hold ---------------------------------------------------
            # Block non-safety commands that would move a night-configured cover
            # more open than night_position during the active night interval.
            #
            # Only applies to FULLY_AUTOMATIC and ABSENCE_AND_SCHEDULE windows.
            # ABSENCE_ONLY and DISABLED_AUTOMATIC force lifecycle_state=DAY, so
            # NightEvaluator skips and TierOrchestrator falls back to OPEN —
            # applying the hold there would incorrectly drive the cover to
            # night_position against the user's explicit mode choice.
            # ABSENCE_AND_SCHEDULE keeps the night lifecycle active, so the hold
            # must guard it the same way as FULLY_AUTOMATIC.
            #
            # Priority: Safety > Night Contact Hold > Night Hard Hold.
            # NIGHT_VENT is exempt — it is an intentional above-night-position state.
            _window_behavior = window.behavior_mode
            _night_hard_hold_applied = False
            if (
                _night_interval_active
                and _window_behavior in (
                    WindowBehaviorMode.FULLY_AUTOMATIC,
                    WindowBehaviorMode.ABSENCE_AND_SCHEDULE,
                )
                and tier_decision.shading_state not in (
                    ShadingState.STORM_SAFE,
                    ShadingState.WIND_SAFE,
                    ShadingState.RAIN_SAFE,
                    ShadingState.MANUAL_OVERRIDE,
                    ShadingState.NIGHT_VENT,
                )
                and tier_decision.target_position is not None
                and wdi.effective_behavior.night_position is not None
                and tier_decision.target_position < wdi.effective_behavior.night_position
            ):
                _night_pos = wdi.effective_behavior.night_position
                _blocked_decided_by = tier_decision.decided_by
                tier_decision = WindowDecision(
                    window_id=window_id,
                    shading_state=ShadingState.NIGHT_CLOSED,
                    target_position=_night_pos,
                    decided_by="NightHardHold",
                    category=DecisionCategory.LIFECYCLE,
                )
                _night_hard_hold_applied = True
                _LOGGER.debug(
                    "SmartShading: NightHardHold: window=%s blocked opening (was %s) → NIGHT_CLOSED at %d",
                    window_id,
                    _blocked_decided_by,
                    _night_pos,
                )

            # --- Behavior Mode Dispatch Suppression --------------------------------
            # For non-FULLY_AUTOMATIC windows, automatic cover commands are limited
            # to specific allowed states per mode.
            #
            # ABSENCE_AND_SCHEDULE allows: Safety, Manual Override, NIGHT_CLOSED,
            # NIGHT_VENT (night-contact Option B ventilation — this mode keeps the
            # night schedule active, so a window opened at night must still vent and
            # return), ABSENCE_CLOSED, absence-release (ABSENCE_CLOSED → OPEN), and
            # lifecycle-release (NIGHT_CLOSED → OPEN when night ends).
            # Daytime OPEN fallback and all solar/heat/glare decisions are suppressed.
            #
            # ABSENCE_ONLY allows: Safety, Manual Override, ABSENCE_CLOSED, and
            # absence-release.  All lifecycle tiers (night/morning) are skipped via
            # lifecycle_state=DAY in the WDI.
            #
            # DISABLED_AUTOMATIC allows: Safety and Manual Override only.
            #
            # Absence-release: previous state was ABSENCE_CLOSED, no active override,
            # tier returns OPEN → one controlled OPEN dispatch is allowed so
            # SmartShading retracts the cover it moved to absence_position.
            #
            # Lifecycle-release (ABSENCE_AND_SCHEDULE only): previous state was
            # NIGHT_CLOSED, no active override, tier returns OPEN → morning or
            # post-night OPEN dispatch is allowed to retract the cover from night pos.
            #
            # All other tier results are suppressed: target_position=None so
            # CommandFilter blocks (BLOCKED_NO_TARGET_POSITION), and
            # decided_by="BehaviorMode:hold" prevents false learning outcomes and
            # signals the state machine to stay at current_state (see below).
            _behavior_recovery_open = False
            if _window_behavior is not WindowBehaviorMode.FULLY_AUTOMATIC:
                _is_absence_release = (
                    _window_behavior in (
                        WindowBehaviorMode.ABSENCE_ONLY,
                        WindowBehaviorMode.ABSENCE_AND_SCHEDULE,
                    )
                    and current_state is ShadingState.ABSENCE_CLOSED
                    and tier_decision.shading_state is ShadingState.OPEN
                    and active_override is None
                )
                _is_lifecycle_release = (
                    _window_behavior is WindowBehaviorMode.ABSENCE_AND_SCHEDULE
                    and should_allow_lifecycle_release(
                        prev=_prev_lifecycle_state,
                        new=self._lifecycle_state,
                        current_shading_state=current_state,
                        active_override=active_override,
                        proposed_is_open=tier_decision.shading_state is ShadingState.OPEN,
                    )
                )
                # v1.1.5 position-based self-healing release: when the internal
                # current_state has desynced from the physical position (e.g. an
                # ABSENCE_CLOSED lost across a restart / v1.1.3->v1.1.4 upgrade,
                # or an external close), the window can be stuck physically DOWN
                # while the tier baseline wants OPEN — neither absence- nor
                # lifecycle-release fires (both need a specific current_state).
                # This narrow, strictly one-directional gate allows one OPEN
                # retract to un-stick it; see _is_position_recovery_release for
                # the full guard set (Safety/Manual/NightContact/Night/absence/
                # cover-availability all keep it inert).
                _is_position_recovery = _is_position_recovery_release(
                    behavior_mode=_window_behavior,
                    proposed_is_open=tier_decision.shading_state is ShadingState.OPEN,
                    proposed_target_position_ha=(
                        to_ha_position(tier_decision.target_position, invert=_early_invert_position)
                        if tier_decision.target_position is not None else None
                    ),
                    actual_position_ha=cover_position.actual_position,
                    cover_available=cover_position.position_source == "actual",
                    active_control_enabled=_exec.active_control_enabled,
                    lifecycle_is_night=self._lifecycle_state is LifecycleState.NIGHT,
                    is_safety=tier_decision.shading_state in (
                        ShadingState.STORM_SAFE,
                        ShadingState.WIND_SAFE,
                        ShadingState.RAIN_SAFE,
                    ),
                    safety_hold_active=_rain_held,
                    active_override_present=active_override is not None,
                    night_contact_blocking=(
                        _nc_hold.blocked_this_night
                        or _nc_hold.catch_up_pending
                        or _nc_hold.night_vent_active
                    ),
                    absence_active=absence_active,
                )
                _dispatch_allowed = _mode_dispatch_allowed(
                    _window_behavior,
                    tier_decision.shading_state,
                    is_absence_release=_is_absence_release,
                    is_lifecycle_release=_is_lifecycle_release,
                    is_position_recovery=_is_position_recovery,
                )
                if not _dispatch_allowed:
                    tier_decision = replace(
                        tier_decision,
                        target_position=None,
                        decided_by="BehaviorMode:hold",
                    )
                elif (
                    _is_position_recovery
                    and not _is_absence_release
                    and not _is_lifecycle_release
                ):
                    # Recovery is the only reason this OPEN is allowed (no normal
                    # absence-/lifecycle-release applied). Tag it distinctly so
                    # the support export / timeline shows a position-based
                    # recovery open, not a plain fallback dispatch.
                    tier_decision = replace(
                        tier_decision,
                        decided_by="BehaviorMode:recovery_open",
                    )
                    _behavior_recovery_open = True

            # Override lifecycle: Safety beats override → clear it.
            # Otherwise, run override detection (position delta comparison).
            # Detection result is effective from the NEXT cycle (max 1-cycle delay).
            # Override-reference diagnostics: defaults for the safety path (tick not
            # called there). Overwritten in the else-branch below.
            _override_ref_source: str | None = None
            _last_commanded_was_available: bool = False
            _prev_obs_was_available: bool = False
            _observed_internal_stored: bool = False
            if tier_decision.shading_state in SAFETY_SHADING_STATES:
                # Phase 9C: record safety clear before removing the override.
                # Learning write is gated; functional clear always runs.
                # T8: RAIN_SAFE included here alongside STORM_SAFE/WIND_SAFE —
                # previously excluded (a pre-existing asymmetry, not a
                # deliberate design choice — see T8 audit), so a Rain-safe
                # cycle never cleared an active override. Rain now clears an
                # active override exactly like Storm/Wind.
                if obs_enabled and active_override is not None:
                    try:
                        self._learning_store.record_override(OverrideRecord(
                            timestamp=now,
                            window_id=window_id,
                            event_type="cleared_by_safety",
                            lifecycle_state=self._lifecycle_state.value,
                            override_position=active_override.override_position,
                            overridden_state=active_override.overridden_state,
                            overridden_position=active_override.overridden_position,
                            override_duration_min=(
                                (now - active_override.started_at).total_seconds() / 60
                            ),
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            sun_azimuth=sun_position.azimuth,
                            sun_elevation=sun_position.elevation,
                            solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=effective_radiation,
                            effective_exposure_wm2=exposure.effective_exposure,
                            learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                            decided_by=tier_decision.decided_by,
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: override 'cleared_by_safety' record failed for %s", window_id)
                if active_override is not None:
                    _override_release_reason = "safety"
                self._override_detector.clear(window_id)
                # Phase 9F4b-3: safety event resolves any active pending outcome.
                # Gated: pending outcomes only exist when obs_enabled=True.
                if obs_enabled:
                    _safety_pending = self._pending_outcomes.remove(window_id)
                    if _safety_pending is not None:
                        try:
                            _outcome = resolve_outcome(
                                _safety_pending,
                                OutcomeResolutionInput(
                                    trigger=OutcomeResolutionTrigger.SAFETY,
                                    resolution_timestamp=now,
                                    indoor_temp_outcome_c=indoor_temperature,
                                    solar_exposure_at_decision=_safety_pending.solar_exposure_at_decision,
                                    cleared_by_safety=True,
                                    observation_interrupted=(window_id, _safety_pending.decision_timestamp)
                                    in self._interrupted_decision_keys,
                                    movement_observation=self._movement_take(window_id, MOVE_CAUSE_SAFETY),
                                ),
                            )
                            self._store_outcome(_outcome)
                        except Exception:
                            _LOGGER.warning(
                                "Learning: outcome resolution (safety) failed for %s", window_id
                            )
            else:
                # v1.2.0-beta.1, T10: strategy-triggered release. The Tier 2
                # policy (evaluate_manual_override_policy(), via
                # engines/override_release.resolve_candidate_release()) has
                # already determined that THIS cycle's candidate is exactly
                # the kind of decision the active override's release_strategy
                # (FIRST_COMFORT / FIRST_PROTECTION / FIRST_ANY_DECISION) was
                # waiting for — clear it now, before tick() runs, same
                # pattern as the lifecycle-transition clear above.
                # The same decision releases the stop holds of this window's further
                # covers (see _release_stop_holds_by_policy), with or without an
                # override of the window.
                self._release_stop_holds_by_policy(window_id, tier_decision.category, now)
                if tier_decision.release_override and active_override is not None:
                    if obs_enabled:
                        try:
                            self._learning_store.record_override(OverrideRecord(
                                timestamp=now,
                                window_id=window_id,
                                event_type=(
                                    "cleared_by_comfort"
                                    if tier_decision.category is DecisionCategory.COMFORT
                                    else "cleared_by_protection"
                                ),
                                lifecycle_state=self._lifecycle_state.value,
                                override_position=active_override.override_position,
                                overridden_state=active_override.overridden_state,
                                overridden_position=active_override.overridden_position,
                                override_duration_min=(
                                    (now - active_override.started_at).total_seconds() / 60
                                ),
                                outdoor_temp_c=weather_inputs.outdoor_temperature,
                                solar_radiation_wm2=weather_inputs.solar_radiation,
                                sun_azimuth=sun_position.azimuth,
                                sun_elevation=sun_position.elevation,
                                solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                                weather_condition=weather_inputs.weather_condition,
                                cloud_cover_pct=weather_inputs.cloud_cover,
                                raw_solar_radiation_wm2=effective_radiation,
                                effective_exposure_wm2=exposure.effective_exposure,
                                learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                                decided_by=tier_decision.decided_by,
                            ))
                        except Exception:
                            _LOGGER.warning(
                                "Learning: override strategy-triggered clear record failed for %s",
                                window_id,
                            )
                    _override_release_reason = (
                        "comfort_decision" if tier_decision.category is DecisionCategory.COMFORT
                        else "protection_decision"
                    )
                    self._override_detector.clear(window_id)
                    # Suppress this SAME cycle's tick() call below — without
                    # this, tick() would immediately compare the still-
                    # unmoved override position against the just-approved
                    # candidate's (likely very different) target and
                    # re-create a brand-new override before dispatch has had
                    # any chance to move the cover, undoing the release.
                    self._override_detector.suppress_next_override_tick(window_id)
                    active_override = None

                # Convert observed position HA→internal for delta comparison.
                observed_internal = (
                    100 - cover_position.best_known_position
                    if cover_position.best_known_position is not None
                    else None
                )
                assumed_internal = (
                    100 - cover_position.assumed_position
                    if cover_position.assumed_position is not None
                    else None
                )
                # Override-reference selection (Fix D + observed_internal fallback).
                # Priority:
                #   1. last_commanded: set only by dispatch — never by passive observation.
                #      The correct reference when SmartShading has dispatched at least once.
                #   2. prev_observed: previous cycle's observed position.
                #      Cover stable → delta=0 → guard fires → no false override.
                #      Cover moved  → delta>0 → guard skips → real override detected.
                #   3. observed_internal: used when NEITHER is available (first cycle,
                #      or cover was unavailable last cycle).  abs(observed-observed)=0
                #      → guard always fires → no false positive on first observation.
                _cover_group = self.cover_groups.get(window.cover_group_id)
                _cov_id = _cover_group.cover_ids[0] if _cover_group and _cover_group.cover_ids else None
                _assumed_st = self.assumed_state_manager.get_state(_cov_id, now) if _cov_id else None
                _last_commanded = _assumed_st.last_commanded_position if _assumed_st is not None else None
                _prev_obs = self._prev_observed_internal.get(window_id)
                _last_commanded_was_available = _last_commanded is not None
                _prev_obs_was_available = _prev_obs is not None
                if self._failed_command_explains(_cov_id, observed_internal):
                    _override_assumed = observed_internal
                    _override_ref_source = "failed_command"
                elif self._silent_cover_unchanged(_cov_id, observed_internal):
                    # The cover timed out after our last command and still stands
                    # where it stood: it did not answer, nobody moved it.
                    _override_assumed = observed_internal
                    _override_ref_source = "silent_cover_unchanged"
                elif self._own_motion_explains(
                    _cov_id, observed_internal,
                    self._build_cover_entity_snapshot_for_window(window, now, _cov_id)[2]
                    if _cov_id is not None else None,
                ):
                    # Our own command is still on its way (its travel was cut short by
                    # Safety or a newer plan, or the feedback lags): the position is
                    # between where the cover stood and the target we sent.
                    _override_assumed = observed_internal
                    _override_ref_source = "own_motion_in_flight"
                elif _last_commanded is not None:
                    _override_assumed = _last_commanded
                    _override_ref_source = "last_commanded"
                elif _prev_obs is not None:
                    _override_assumed = _prev_obs
                    _override_ref_source = "previous_observation"
                else:
                    # First observation or cover was unavailable last cycle.
                    # observed_internal may itself be None (cover still unavailable);
                    # the OverrideDetector fail-safe handles that case (returns early).
                    _override_assumed = observed_internal
                    _override_ref_source = "unavailable"
                # v1.1.3: daytime override holds for a fixed duration; a night
                # override instead relies on the Morning lifecycle transition
                # (lifecycle_should_break_override(), unchanged) — the night
                # duration here is only a generous safety-net cap so a stuck
                # lifecycle detector cannot hold an override forever.
                _override_scope = (
                    "night" if self._lifecycle_state is LifecycleState.NIGHT else "daytime"
                )
                _override_duration_for_scope = (
                    self._override_night_duration_min
                    if _override_scope == "night"
                    else self._override_duration_min
                )
                self._override_detector.tick(
                    window_id=window_id,
                    observed_position=None if _ownership_inactive else observed_internal,
                    smartshading_target=(
                        self._last_still_internal.get(window_id)
                        if tier_decision.decided_by in _OVERRIDE_DETECTING_HOLDS
                        else tier_decision.target_position
                    ),
                    smartshading_assumed=_override_assumed,
                    prev_state=current_state,
                    tolerance=self._override_detection_tolerance,
                    duration_min=_override_duration_for_scope,
                    scope=_override_scope,
                    now=now,
                    # T10: release_strategy governs how expires_at is
                    # computed/interpreted uniformly across day/night scope —
                    # LIFECYCLE/FIRST_*/MANUAL are ended by their own
                    # mechanisms (handled independently above/at the top of
                    # this else-branch), duration_min here is then only the
                    # optional defensive safety-net for those strategies.
                    release_strategy=self._override_release_strategy,
                    safety_timeout_enabled=self._override_safety_timeout_enabled,
                    fixed_until=self._override_fixed_until,
                    # fixed_until is a LOCAL wall-clock time (what the user
                    # configured in HA's own timezone) — must be evaluated
                    # against local_now, not the UTC `now` above (see
                    # OverrideDetector.tick()'s now_local docstring).
                    now_local=local_now,
                )
                self._prev_observed_internal[window_id] = observed_internal
                if observed_internal is None:
                    self._last_still_internal.pop(window_id, None)
                elif not self._cover_reports_travel(_cov_id):
                    self._last_still_internal[window_id] = observed_internal
                _observed_internal_stored = observed_internal is not None

            proposed_state = tier_decision.shading_state
            # Suppressed hold decisions: no command was sent (target_position=None),
            # so no state transition should be recorded.  The suppressed orchestrator
            # result (an OPEN shading_state with no target) must not become a published
            # state change or a misleading snapshot entry — e.g. "State=OPEN, cover=20%"
            # would be factually wrong when no dispatch ran.  Hold the state machine at
            # current_state so no StateTransitionRecord or PendingOutcome is created.
            #
            # PresenceUncertain:hold matters here especially for ABSENCE_ONLY /
            # ABSENCE_AND_SCHEDULE: it carries shading_state=OPEN, so without this hold
            # it would flip current_state ABSENCE_CLOSED → OPEN while the cover stays at
            # the absence position (no dispatch).  The next cycle would then no longer
            # recognise the absence-release (which requires current_state ABSENCE_CLOSED)
            # and the cover would stay closed after returning home.
            proposed_state = _hold_state_for_no_dispatch(
                tier_decision.decided_by, proposed_state, current_state)

            # StateGuard — same logic as the former DecisionEngine.decide().
            # bypasses_guard() covers: no-ops, escalations, lifecycle-direct
            # exits (NIGHT→OPEN, ABSENCE→OPEN), MANUAL_OVERRIDE exits,
            # STORM_SAFE/WIND_SAFE exits.
            _mh_extra = timedelta(0)
            if bypasses_guard(current_state, proposed_state):
                new_state, guard_blocked = proposed_state, False
            elif self.guard.is_locked(window_id, current_state, now, extra_hold=_mh_extra):
                new_state, guard_blocked = current_state, True
                if self._debug_logging_enabled:
                    _LOGGER.debug(
                        "SmartShading: guard blocked: window=%s current=%s proposed=%s",
                        window_id,
                        current_state.value if hasattr(current_state, "value") else current_state,
                        proposed_state.value if hasattr(proposed_state, "value") else proposed_state,
                    )
            else:
                new_state, guard_blocked = proposed_state, False

            if new_state != current_state:
                # record_state_entered always runs (StateGuard needs it).
                self.guard.record_state_entered(window_id, now)
                # Learning writes gated behind obs_enabled.
                if obs_enabled:
                    # Phase 9C: record state transition (only on actual change).
                    try:
                        self._learning_store.record_transition(StateTransitionRecord(
                            timestamp=now,
                            window_id=window_id,
                            from_state=current_state,
                            to_state=new_state,
                            decided_by=tier_decision.decided_by,
                            lifecycle_state=self._lifecycle_state.value,
                            absence_active=absence_active,
                            is_in_solar_sector=_effective_in_solar_sector,
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            indoor_temp_c=indoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            wind_speed_ms=weather_inputs.wind_speed,
                            sun_azimuth=sun_position.azimuth,
                            sun_elevation=sun_position.elevation,
                            solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=effective_radiation,
                            effective_exposure_wm2=exposure.effective_exposure,
                            learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: state transition record failed for %s", window_id)
                    else:
                        if self._debug_logging_enabled:
                            _LOGGER.debug(
                                "SmartShading: learning: transition window=%s %s→%s decided_by=%s",
                                window_id,
                                current_state.value if hasattr(current_state, "value") else current_state,
                                new_state.value if hasattr(new_state, "value") else new_state,
                                tier_decision.decided_by,
                            )

                    # Phase 9F4b-3: create PendingOutcome for evaluator-driven states.
                    # MANUAL_OVERRIDE / safety states are excluded — they are not
                    # evaluator decisions and must not generate outcome observations.
                    # BehaviorMode:hold / PresenceUncertain:hold are also excluded:
                    # no command was sent, so there is no evaluator outcome to observe
                    # or score.
                    # active_control_enabled=False (SHADOW_ONLY / RECOMMENDATION_ONLY):
                    # no cover moved, so indoor-temperature observations are NOT caused
                    # by a SmartShading dispatch. Creating outcomes here would let the
                    # LE learn from non-causal thermal changes and corrupt confidence/
                    # adoption. Excluded.  StateTransitionRecord and LearningDecisionRecord
                    # are still produced (see above and _maybe_record_provenance) so
                    # SHADOW_ONLY remains visible in diagnostics and research exports.
                    # When a new pending is created, replace() returns the old one
                    # (if any) so it can be resolved as STATE_CHANGE before the new
                    # observation window starts.
                    if (
                        new_state not in _NO_OUTCOME_STATES
                        and tier_decision.decided_by not in _NO_DISPATCH_HOLD_DECIDERS
                        and _exec.active_control_enabled  # dispatch allowed → outcome causal
                    ):
                        try:
                            # P3 movement: record this transition into the OLD window
                            # before it resolves, classifying comfort vs excluded.
                            _new_target_ha = (
                                to_ha_position(tier_decision.target_position)
                                if tier_decision.target_position is not None else None
                            )
                            _mv_cause = self._classify_movement_cause(new_state)
                            if _mv_cause == MOVE_CAUSE_COMFORT:
                                self._movement_note_comfort_transition(window_id, _new_target_ha)
                            else:
                                self._movement_note_excluded_transition(window_id)

                            # P4 active authority: choose the observation window
                            # from the per-zone thermal model (cold-start/low-conf/
                            # no-temp → 30 min = unchanged behavior).
                            _zone_reading = self._read_zone_temperature()
                            _obs_window_min, _thermal_authority, _thermal_conf = (
                                self._thermal_select_window(
                                    window.zone_id,
                                    outdoor=weather_inputs.outdoor_temperature,
                                    exposure=exposure.effective_exposure,
                                    temperature_available=_zone_reading.available,
                                    now=now,
                                )
                            )
                            _new_pending = PendingOutcome(
                                window_id=window_id,
                                decision_timestamp=now,
                                from_state=current_state,
                                to_state=new_state,
                                decided_by=tier_decision.decided_by,
                                target_position=tier_decision.target_position,
                                lifecycle_state=self._lifecycle_state.value,
                                indoor_temp_at_decision=indoor_temperature,
                                outdoor_temp_at_decision=weather_inputs.outdoor_temperature,
                                solar_exposure_at_decision=exposure.effective_exposure,
                                solar_source_quality=_solar_sel.quality,
                                indoor_temp_outcome_delay_min=_obs_window_min,
                                # P2: authoritative link shared with the decision record.
                                decision_id=_decision_id,
                                config_fingerprint=_prov_fingerprint or None,
                                created_at_utc=now,
                                # P4: observation-window authority provenance.
                                thermal_authority_applied=_thermal_authority,
                                thermal_confidence_at_decision=_thermal_conf,
                                # P7: link the pending to an active experiment, only
                                # when this decision actually used the experiment's
                                # injected intensity (exact decision_id/experiment_id
                                # linkage — never a timestamp fallback).
                                experiment_id=self._experiment_pending_link(
                                    window_id, new_state, _decision_id, now,
                                ),
                                rain_status_at_decision=_rain_status_global.value,
                                rain_safe_active_at_decision=(
                                    new_state is ShadingState.RAIN_SAFE
                                    or _rain_status_global is _RainStatus.RAINING
                                ),
                                night_contact_blocked_at_decision=_nc_hold.blocked_this_night,
                                night_vent_active_at_decision=_nc_hold.night_vent_active,
                            )
                            _old_pending = self._pending_outcomes.replace(_new_pending)
                            if _old_pending is not None:
                                _outcome = resolve_outcome(
                                    _old_pending,
                                    OutcomeResolutionInput(
                                        trigger=OutcomeResolutionTrigger.STATE_CHANGE,
                                        resolution_timestamp=now,
                                        indoor_temp_outcome_c=indoor_temperature,
                                        solar_exposure_at_decision=_old_pending.solar_exposure_at_decision,
                                        observation_interrupted=(window_id, _old_pending.decision_timestamp)
                                        in self._interrupted_decision_keys,
                                        movement_observation=self._movement_take(window_id, _mv_cause),
                                    ),
                                )
                                self._store_outcome(_outcome)
                            # Start a fresh movement window for the new pending.
                            self._movement_reset(window_id, _new_target_ha)
                            # P4: open/extend the per-zone thermal observation.
                            self._thermal_start_or_extend(
                                window.zone_id, _decision_id, now=now,
                                indoor=indoor_temperature,
                                outdoor=weather_inputs.outdoor_temperature,
                                exposure=exposure.effective_exposure,
                                target_ha=(
                                    to_ha_position(tier_decision.target_position)
                                    if tier_decision.target_position is not None else None
                                ),
                                shading_state=new_state.value,
                            )
                            # P5: this window materially changed in the zone event.
                            self._thermal_mark_material_window(window.zone_id, window_id)
                        except Exception:
                            _LOGGER.warning(
                                "Learning: pending outcome create/resolve (state_change) failed for %s",
                                window_id,
                            )
                    # If new_state == MANUAL_OVERRIDE: leave the existing pending in
                    # the queue so the override "started" block below can resolve it
                    # with the correct OVERRIDE trigger.

            self._current_states[window_id] = new_state

            # Re-fetch the override after tick() — might have been newly
            # detected this cycle (effective next cycle for the evaluator,
            # but reflected in the observation immediately).
            current_override = self._override_detector.get(window_id, now)

            # v1.1.3: Manual Override diagnostics, derived from the post-tick
            # current_override (consistent with is_override_active below).
            _mo_scope: str | None = None
            _mo_expires_at: datetime | None = None
            _mo_remaining_min: float | None = None
            _mo_position_internal: int | None = None
            _mo_release_strategy: str | None = None
            _mo_started_at: datetime | None = None
            if current_override is not None:
                _mo_scope = current_override.scope
                _mo_expires_at = current_override.expires_at
                _mo_remaining_min = max(
                    0.0, (current_override.expires_at - now).total_seconds() / 60,
                )
                # F31a: the position the override is holding (internal
                # convention) — converted to HA convention at
                # WindowExecutionDiagnostics construction.
                _mo_position_internal = current_override.override_position
                # T10: which release strategy governs this override, and when
                # it started — support export/diagnostics need both to
                # explain why it is still active without code inspection.
                _mo_release_strategy = current_override.release_strategy
                _mo_started_at = current_override.started_at

            # Phase 9C: detect "started" and "renewed" from tick() outcome.
            # Safety path clears the override — no started/renewed possible there.
            # Learning writes gated behind obs_enabled. T8: RAIN_SAFE included
            # (see SAFETY_SHADING_STATES) — Rain now clears via the same path
            # above, so it must be excluded here too.
            if obs_enabled and tier_decision.shading_state not in SAFETY_SHADING_STATES:
                if active_override is None and current_override is not None:
                    try:
                        self._learning_store.record_override(OverrideRecord(
                            timestamp=now,
                            window_id=window_id,
                            event_type="started",
                            lifecycle_state=self._lifecycle_state.value,
                            override_position=current_override.override_position,
                            overridden_state=current_override.overridden_state,
                            overridden_position=current_override.overridden_position,
                            override_duration_min=None,
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            sun_azimuth=sun_position.azimuth,
                            sun_elevation=sun_position.elevation,
                            solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=effective_radiation,
                            effective_exposure_wm2=exposure.effective_exposure,
                            learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                            decided_by=tier_decision.decided_by,
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: override 'started' record failed for %s", window_id)
                    # Phase 9F4b-3: override "started" resolves the pending outcome.
                    _ov_pending = self._pending_outcomes.remove(window_id)
                    if _ov_pending is not None:
                        try:
                            _delay_min = (now - _ov_pending.decision_timestamp).total_seconds() / 60
                            _outcome = resolve_outcome(
                                _ov_pending,
                                OutcomeResolutionInput(
                                    trigger=OutcomeResolutionTrigger.OVERRIDE,
                                    resolution_timestamp=now,
                                    indoor_temp_outcome_c=indoor_temperature,
                                    override_delay_min=_delay_min,
                                    override_event_type="started",
                                    # P3: convert to logical HA (0=closed,100=open) BEFORE
                                    # resolve — no internal position enters the outcome.
                                    override_target_ha=to_ha_position(current_override.override_position),
                                    final_requested_target_ha=(
                                        to_ha_position(_ov_pending.target_position)
                                        if _ov_pending.target_position is not None else None
                                    ),
                                    solar_exposure_at_decision=_ov_pending.solar_exposure_at_decision,
                                    observation_interrupted=(window_id, _ov_pending.decision_timestamp)
                                    in self._interrupted_decision_keys,
                                    movement_observation=self._movement_take(window_id, MOVE_CAUSE_MANUAL),
                                ),
                            )
                            self._store_outcome(_outcome)
                        except Exception:
                            _LOGGER.warning(
                                "Learning: outcome resolution (override started) failed for %s",
                                window_id,
                            )
                elif (
                    active_override is not None
                    and current_override is not None
                    and current_override.started_at != active_override.started_at
                ):
                    try:
                        self._learning_store.record_override(OverrideRecord(
                            timestamp=now,
                            window_id=window_id,
                            event_type="renewed",
                            lifecycle_state=self._lifecycle_state.value,
                            override_position=current_override.override_position,
                            overridden_state=current_override.overridden_state,
                            overridden_position=current_override.overridden_position,
                            override_duration_min=None,
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            sun_azimuth=sun_position.azimuth,
                            sun_elevation=sun_position.elevation,
                            solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=effective_radiation,
                            effective_exposure_wm2=exposure.effective_exposure,
                            learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                            decided_by=tier_decision.decided_by,
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: override 'renewed' record failed for %s", window_id)
                    # Phase 9F4b-3: override "renewed" resolves the pending outcome.
                    _ren_pending = self._pending_outcomes.remove(window_id)
                    if _ren_pending is not None:
                        try:
                            _delay_min = (now - _ren_pending.decision_timestamp).total_seconds() / 60
                            _outcome = resolve_outcome(
                                _ren_pending,
                                OutcomeResolutionInput(
                                    trigger=OutcomeResolutionTrigger.OVERRIDE,
                                    resolution_timestamp=now,
                                    indoor_temp_outcome_c=indoor_temperature,
                                    override_delay_min=_delay_min,
                                    override_event_type="renewed",
                                    override_target_ha=to_ha_position(current_override.override_position),
                                    final_requested_target_ha=(
                                        to_ha_position(_ren_pending.target_position)
                                        if _ren_pending.target_position is not None else None
                                    ),
                                    solar_exposure_at_decision=_ren_pending.solar_exposure_at_decision,
                                    observation_interrupted=(window_id, _ren_pending.decision_timestamp)
                                    in self._interrupted_decision_keys,
                                    movement_observation=self._movement_take(window_id, MOVE_CAUSE_MANUAL),
                                ),
                            )
                            self._store_outcome(_outcome)
                        except Exception:
                            _LOGGER.warning(
                                "Learning: outcome resolution (override renewed) failed for %s",
                                window_id,
                            )

            # Phase 9C: update prev_override for next cycle (normal path).
            self._prev_overrides[window_id] = current_override

            # Phase 9C: periodic snapshot every SNAPSHOT_CYCLE_INTERVAL cycles.
            # Gated: snapshots are learning data; only written when obs_enabled=True.
            if obs_enabled:
                _snap_count = self._snapshot_counters.get(window_id, 0) + 1
                self._snapshot_counters[window_id] = _snap_count
                if _snap_count % SNAPSHOT_CYCLE_INTERVAL == 0:
                    try:
                        self._learning_store.record_snapshot(WindowCycleSnapshot(
                            timestamp=now,
                            window_id=window_id,
                            shading_state=new_state,
                            decided_by=tier_decision.decided_by,
                            lifecycle_state=self._lifecycle_state.value,
                            absence_active=absence_active,
                            override_active=current_override is not None,
                            target_position=tier_decision.target_position,
                            outdoor_temp_c=weather_inputs.outdoor_temperature,
                            indoor_temp_c=indoor_temperature,
                            solar_radiation_wm2=weather_inputs.solar_radiation,
                            effective_exposure_wm2=(
                                exposure.effective_exposure if exposure is not None else None
                            ),
                            wind_speed_ms=weather_inputs.wind_speed,
                            sun_azimuth=sun_position.azimuth,
                            sun_elevation=sun_position.elevation,
                            solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                            weather_condition=weather_inputs.weather_condition,
                            cloud_cover_pct=weather_inputs.cloud_cover,
                            raw_solar_radiation_wm2=effective_radiation,
                            learned_solar_impact_factor=exposure.learned_solar_impact_factor,
                        ))
                    except Exception:
                        _LOGGER.warning("Learning: snapshot record failed for %s", window_id)

            # Phase 9F4b-3: timeout — observation window elapsed without other trigger.
            # Gated: pending outcomes only exist when obs_enabled=True.
            if obs_enabled:
                try:
                    _to_pending = self._pending_outcomes.get(window_id)
                    if _to_pending is not None:
                        _elapsed_min = (now - _to_pending.decision_timestamp).total_seconds() / 60
                        if _elapsed_min >= _to_pending.indoor_temp_outcome_delay_min:
                            _to_pending = self._pending_outcomes.remove(window_id)
                            if _to_pending is not None:
                                _outcome = resolve_outcome(
                                    _to_pending,
                                    OutcomeResolutionInput(
                                        trigger=OutcomeResolutionTrigger.TIMEOUT,
                                        resolution_timestamp=now,
                                        indoor_temp_outcome_c=indoor_temperature,
                                        solar_exposure_at_decision=_to_pending.solar_exposure_at_decision,
                                        observation_interrupted=(window_id, _to_pending.decision_timestamp)
                                        in self._interrupted_decision_keys,
                                        movement_observation=self._movement_take(window_id, MOVE_CAUSE_NONE),
                                        thermal_maturity=self._thermal_maturity_for(
                                            window.zone_id, _to_pending, now
                                        ),
                                    ),
                                )
                                self._store_outcome(_outcome)
                except Exception:
                    _LOGGER.warning(
                        "Learning: outcome resolution (timeout) failed for %s", window_id
                    )

            # P4: sample the zone temperature into any open thermal observation
            # (once per zone per cycle, bounded).
            if obs_enabled:
                try:
                    self._thermal_sample(window.zone_id, now)
                except Exception:
                    pass

            # Learning Loop Closure (9F15) — run the full Learning Pipeline
            # for this window.  Purely observational: no evaluator is touched,
            # no threshold is modified.  Any failure retains the previous or
            # neutral profile and never interrupts the Coordinator cycle.
            # Gated: the full Learning Pipeline only runs when obs_enabled=True.
            if obs_enabled:
                try:
                    _current_situation = SituationRecord(
                        window_id=window_id,
                        decision_timestamp=now,
                        from_state=current_state,
                        decided_state=new_state,
                        decided_by=tier_decision.decided_by or "unknown",
                        lifecycle_state=self._lifecycle_state.value,
                        outcome_score=0.0,
                        override_occurred=current_override is not None,
                        override_delay_min=None,
                        resolution_status="none",
                        effective_exposure_wm2=exposure.effective_exposure,
                        sun_elevation=sun_position.elevation,
                        solar_relative_azimuth=sun_position.azimuth - window.azimuth,
                        indoor_temp_at_decision=indoor_temperature,
                        outdoor_temp_c=weather_inputs.outdoor_temperature,
                        absence_active=absence_active,
                    )
                    self._adaptive_profiles[window_id] = self._run_learning_pipeline(
                        window_id=window_id,
                        current_situation=_current_situation,
                        decided_by=tier_decision.decided_by,
                    )
                except Exception:
                    _LOGGER.warning(
                        "SmartShading: Learning Loop: SituationRecord build failed for %s", window_id
                    )
                    self._adaptive_profiles.setdefault(window_id, _NEUTRAL_ADAPTIVE_PROFILE)
            else:
                self._adaptive_profiles[window_id] = _NEUTRAL_ADAPTIVE_PROFILE

            # Execution Pipeline — Pass 1 (synchronous): snapshot + CommandFilter only.
            # Dispatch is deferred to the second loop pass after ShadingGroup
            # harmonization has aligned targets across windows in the same group.
            _exec_entity_id, _exec_cap, _exec_snapshot = (
                self._build_cover_entity_snapshot_for_window(window, now)
            )
            _exec_mode = (
                ExecutionMode.AUTOMATIC
                if _exec.active_control_enabled
                else ExecutionMode.RECOMMENDATION_ONLY
            )
            _is_safety = new_state in SAFETY_SHADING_STATES  # T8: includes RAIN_SAFE
            _exec_target_internal = tier_decision.target_position
            _exec_filter_result: CommandFilterResult | None = None

            # Night-contact Option B (and its catch-up/return) reacts to a real
            # window open/close, so let it bypass the per-window minimum action
            # interval on a valid, fresh contact — same_position and safety still
            # apply.  Only narrows the action-interval guard, nothing else.
            _min_interval_bypassed = _night_contact_bypasses_action_interval(
                tier_decision.decided_by, _window_behavior,
                contact_valid_and_fresh=(
                    _cs_reading.status in (_ContactStatus.OPEN, _ContactStatus.CLOSED)
                    and not _cs_reading.is_stale
                ),
            )
            # The first command to a cover after a confirmed absence does not wait for
            # the interval either: somebody came home, and the absence move may have been
            # sent just before.  Only while presence is definitively home; the night keeps
            # the interval, and every other check still applies.
            _absence_release_pending: list[str] = []
            if absence_active:
                if wdi.effective_behavior.absence_position is not None:
                    self._absence_release_covers.update(
                        _normalize_cover_id(c)
                        for c in self._dispatchable_cover_ids(window, False))
            elif (
                self._cycle_presence_reading is PresenceReading.PRESENT
                and tier_decision.shading_state not in (
                    ShadingState.NIGHT_CLOSED, ShadingState.NIGHT_VENT)
            ):
                _absence_release_pending = [
                    c for c in self._dispatchable_cover_ids(window, False)
                    if _normalize_cover_id(c) in self._absence_release_covers
                    and self._cover_can_be_commanded(window, c, False, now)
                ]
            _absence_release = bool(_absence_release_pending) and not _min_interval_bypassed
            _min_interval_bypassed = _min_interval_bypassed or _absence_release
            # Comfort Movement Stability Hold (v1.1.1, tightened v1.1.2,
            # extended B3-010): throttles repeated real non-priority
            # dispatches for the same window — Solar/Heat/Glare comfort
            # tiers, the daytime OPEN fallback, and (B3-010) the one-cycle
            # MorningEvaluator transition (e.g. the plain Fallback/Open
            # dispatched the cycle right after Morning's own dispatch is
            # held rather than immediately re-driving the cover). Independent
            # of StateGuard/minimum_state_duration; every genuinely
            # prioritized decision path (Safety, Night, Night Contact,
            # Absence, Manual Override) is unaffected — see
            # engines/comfort_movement_hold.py.
            _comfort_hold = self._comfort_movement_holds.setdefault(
                window_id, _ComfortMovementHold()
            )
            if current_override is not None:
                _comfort_hold.moved_by_hand = True
                _first_cover_hold = self._cover_movement_holds.get(
                    _normalize_cover_id(_exec_entity_id)) if _exec_entity_id else None
                if _first_cover_hold is not None:
                    _first_cover_hold.moved_by_hand = True
            _comfort_target_ha = (
                to_ha_position(_exec_target_internal, invert=_exec_cap.invert_position)
                if _exec_target_internal is not None and _exec_cap is not None
                else None
            )

            # Cover group + hardware settings — resolved once and shared between
            # Daytime Minimum Open Position and Anti-Heat-Buildup.
            _cg = self.cover_groups.get(window.cover_group_id)
            _hw_settings = (
                default_hardware_settings(_cg.hardware_type) if _cg is not None else {}
            )
            _hw_type = _cg.hardware_type if _cg is not None else CoverHardwareType.GENERIC
            _hw_min: int | None = _hw_settings.get("daytime_min_open_position_ha")
            _ahb_enabled: bool = _hw_settings.get("anti_heat_buildup_enabled", False)
            _ahb_position: int | None = _hw_settings.get("anti_heat_buildup_position_ha")
            _allow_during_absence: bool = _hw_settings.get(
                "allow_anti_heat_buildup_during_absence", False
            )

            # Daytime Minimum Open Position (Step 9G10f-b), then Anti-Heat-Buildup
            # (Step 9G10f-c: a roller shutter nearly closed under direct strong solar
            # radiation).  Both only ever raise the target, before ShadingGroup
            # harmonization, so no group can force a position below them.
            _daytime_min_applied = False
            _pre_daytime_min_target_ha: int | None = None
            _ahb_applied = False
            _pre_ahb_target_ha: int | None = None
            _raised_target_ha: int | None = None
            _raised_target_internal: int | None = None
            if _comfort_target_ha is not None and _exec_cap is not None:
                _clamped_ha, _daytime_min_applied, _pre_daytime_min_target_ha = (
                    apply_daytime_min_open(
                        target_position_ha=_comfort_target_ha,
                        daytime_min_ha=_hw_min,
                        new_state=new_state,
                    )
                )
                _clamped_ha, _ahb_applied, _pre_ahb_target_ha = apply_anti_heat_buildup(
                    target_position_ha=_clamped_ha,
                    ahb_position_ha=_ahb_position,
                    enabled=_ahb_enabled,
                    hardware_type=_hw_type,
                    new_state=new_state,
                    in_solar_sector=_effective_in_solar_sector,
                    effective_exposure_wm2=exposure.effective_exposure if exposure is not None else 0.0,
                    allow_during_absence=_allow_during_absence,
                )
                if _daytime_min_applied or _ahb_applied:
                    _raised_target_ha = _clamped_ha
                    _raised_target_internal = to_internal_position(
                        _clamped_ha, invert=_exec_cap.invert_position
                    )
            # Shading compares the cover with the raised target, so a closed cover is
            # opened to the minimum.  Other states keep comparing the decided one: a
            # cover that a morning position leaves closed is not opened by the minimum.
            _filter_target_internal = _exec_target_internal
            if _raised_target_internal is not None and new_state in _SHADE_STATES:
                _filter_target_internal = _raised_target_internal
                _comfort_target_ha = _raised_target_ha
            # Shared geometric, hysteresis-free fact for both carve-outs
            # below: a Fallback/Open proposal on a window confirmed OUT of
            # its solar sector this cycle (not exposure-threshold noise).
            _is_fallback_confirmed_exit = (
                tier_decision.decided_by == "TierOrchestrator:fallback"
                and not _effective_in_solar_sector
            )
            _comfort_hold_held = _comfort_hold.should_hold(
                proposed_decided_by=tier_decision.decided_by,
                proposed_target_ha=_comfort_target_ha,
                # v1.1.2 field-fix follow-up: STRONG_SHADE no longer bypasses
                # the hold unconditionally — no robust numeric escalation
                # margin is available here without duplicating each
                # evaluator's own threshold/ratio logic (see
                # engines/comfort_movement_hold.py module docstring). A
                # late-but-stable strong escalation is preferred over
                # frequent, unstable movement.
                is_strong_escalation=False,
                # v1.1.2 second follow-up: may open even within the hold
                # window. Never applied to Solar/Heat/Glare comfort
                # proposals or STRONG_SHADE — see module docstring.
                is_confirmed_exit=_is_fallback_confirmed_exit,
                now=now,
                # B3-010 R4 fact-based release: the REAL observed position
                # (same source _is_position_recovery_release already uses),
                # not the assumed one — if the cover has genuinely moved
                # away from where it was last dispatched (manual action,
                # external actor), the hold's "unchanged facts" premise no
                # longer holds and it releases immediately, without waiting
                # for hold_minutes to elapse.
                actual_position_ha=cover_position.actual_position,
            )
            _comfort_hold_last_dispatch_age_min = _comfort_hold.age_minutes(now)
            _comfort_hold_remaining_min = _comfort_hold.hold_remaining_minutes(now)
            # F29 field fix: hold back a Fallback/Open proposal until it has
            # been confirmed for FALLBACK_OPEN_RELEASE_CYCLES consecutive
            # cycles, avoiding a visible open-then-close flap when heat/
            # glare/solar protection clears for only a single outlier cycle.
            # Updates the window's consecutive-fallback-cycle counter as a
            # side effect — must run every cycle regardless of dispatch
            # capability, same as should_hold() above.
            #
            # An absence release is not such an outlier: the F29 debounce is
            # skipped when the window was ABSENCE_CLOSED at the start of this
            # cycle (current_state is the state committed by the previous
            # cycle) AND presence is definitively home now.  The definitive
            # reading matters: after a restart while still away the absence
            # debouncer starts over, which makes absence look inactive without
            # anyone being home.
            _presence_confirmed_home = (
                self._cycle_presence_reading is PresenceReading.PRESENT
            )
            _fallback_open_release_pending = _comfort_hold.should_delay_fallback_open(
                proposed_decided_by=tier_decision.decided_by,
                is_confirmed_exit=_is_fallback_confirmed_exit,
                absence_release_started=current_state is ShadingState.ABSENCE_CLOSED,
                presence_confirmed_home=_presence_confirmed_home,
            )
            # F31a: raw ComfortMovementHold / F29 state for support-export
            # diagnostics, beyond the derived ages/minutes above.
            _comfort_hold_last_decided_by = _comfort_hold.last_decided_by
            _comfort_hold_last_target_ha = _comfort_hold.last_target_ha
            _comfort_hold_pending_fallback_open_release_count = (
                _comfort_hold.pending_fallback_open_release_count
            )
            _comfort_hold_fallback_release_allowed = (
                (not _fallback_open_release_pending)
                if tier_decision.decided_by == "TierOrchestrator:fallback"
                else None
            )

            if _exec_entity_id is not None and _exec_cap is not None and _exec_snapshot is not None:
                _guard_action_allowed = (
                    self.guard.can_send_action(window_id, new_state, now)
                    or _min_interval_bypassed
                )
                # The first cover stands for the window.  When it is at the target
                # but another cover of the group is not, "same position" must not
                # block the window: each cover is validated on its own later.
                _filter_current_internal = _exec_snapshot.assumed_position_internal
                if not _is_safety and (
                    self._group_member_off_target(window, _filter_target_internal, now)
                    or any(
                        self._heads_elsewhere(c, _filter_target_internal)
                        for c in _absence_release_pending)
                ):
                    _filter_current_internal = None
                # One unavailable cover, the first one included, must not hold back
                # the others; it is left out on its own at the dispatch.
                # When no cover at all takes a position command, nothing can be sent.
                _no_position_command = (
                    not self._dispatchable_cover_ids(window, _is_safety)
                    and any(
                        not self._takes_commands(window, cover, _is_safety)
                        for cover in self._owned_cover_ids(window, _is_safety))
                )
                _any_cover_available = _exec_snapshot.available or _no_position_command or any(
                    self._cover_can_be_commanded(window, cover, _is_safety, now)
                    for cover in self._dispatchable_cover_ids(window, _is_safety)
                )
                # T16: widen the position-tolerance check instead of trusting
                # a low-confidence assumed position enough to keep issuing
                # corrective commands. No-op for
                # reliable-feedback covers — their confidence is always 1.0.
                _position_confidence_low = not self.assumed_state_manager.is_position_trustworthy(
                    _exec_entity_id, now
                )
                _exec_filter_result = CommandFilter().evaluate(
                    target_position_internal=_filter_target_internal,
                    current_position_internal=_filter_current_internal,
                    execution_mode=_exec_mode,
                    is_safety=_is_safety,
                    is_manual_override=current_override is not None,
                    is_cover_available=_any_cover_available,
                    state_guard_allowed=_guard_action_allowed,
                    execution_capability=ExecutionCapability(),
                    invert_position=_exec_cap.invert_position,
                    comfort_hold_allowed=not _comfort_hold_held,
                    fallback_release_allowed=not _fallback_open_release_pending,
                    position_confidence_low=_position_confidence_low,
                    has_position_command=not _no_position_command,
                )

            # The daytime minimum and Anti-Heat-Buildup may raise the decided target.
            if _exec_filter_result is not None and _raised_target_internal is not None:
                _exec_filter_result = replace(
                    _exec_filter_result,
                    target_position_ha=_raised_target_ha,
                    target_position_internal=_raised_target_internal,
                )

            # Combined floor for ShadingGroup harmonization.
            # Daytime floor: minimum open position that is never negotiable during
            # normal shading states (exemptions mirror DAYTIME_CLAMP_EXEMPT_STATES).
            # AHB floor: set when solar conditions warrant heat-buildup protection,
            # regardless of whether the current target already meets the minimum.
            _daytime_floor: int = (
                _hw_min
                if (_hw_min is not None and new_state not in DAYTIME_CLAMP_EXEMPT_STATES)
                else 0
            )
            _ahb_floor: int = (
                _ahb_position
                if (
                    _ahb_enabled
                    and _ahb_position is not None
                    and _hw_type is CoverHardwareType.ROLLER_SHUTTER
                    and new_state not in ANTI_HEAT_BUILDUP_EXEMPT_STATES
                    and not (
                        new_state is ShadingState.ABSENCE_CLOSED
                        and not _allow_during_absence
                    )
                    and _effective_in_solar_sector
                    and exposure.effective_exposure >= ANTI_HEAT_BUILDUP_MIN_EXPOSURE_WM2
                )
                else 0
            )
            _min_position_floor_ha: int = max(_daytime_floor, _ahb_floor)

            # Tilt Execution (Step 9G10f-d/e): derive target_tilt_ha for this window.
            # Gate: only VENETIAN_BLIND with supports_tilt=True and
            # tilt_control_enabled=True in hardware settings qualifies.
            # Each cover of the window is judged on its own when its command is sent
            # (see ha_service_adapter.py); here one that can be tilted is enough.
            # Calculation: sun-elevation bands via calculate_simple_tilt_target()
            # (Step 9G10f-e) — returns None for all non-tilt covers and
            # non-shading states, ensuring position-only behavior is unchanged.
            _tilt_control_enabled: bool = _hw_settings.get("tilt_control_enabled", False)
            _tilt_supported: bool = (
                _exec_cap is not None
                and _tilt_control_enabled
                and any(
                    self._get_or_detect_capability(cover).supports_tilt
                    for cover in self._dispatchable_cover_ids(window, _is_safety))
            )
            _exec_target_tilt_ha: int | None = calculate_simple_tilt_target(
                hardware_type=_hw_type,
                supports_tilt=_tilt_supported,
                tilt_control_enabled=_tilt_control_enabled,
                in_solar_sector=_effective_in_solar_sector,
                sun_elevation_deg=(
                    sun_position.elevation if sun_position is not None else None
                ),
                new_state=new_state,
            )

            # Only forward a tilt target when the cover physically supports it.
            _effective_tilt_ha: int | None = (
                _exec_target_tilt_ha if _tilt_supported else None
            )

            # Patch the filter result to carry the tilt target so CoverIntent
            # and ExecutionPlan can pick it up without extra parameters.
            if _exec_filter_result is not None and _effective_tilt_ha is not None:
                _exec_filter_result = replace(
                    _exec_filter_result,
                    target_tilt_ha=_effective_tilt_ha,
                )

            # B3-010 diagnostics: read-only morning-decision facts for this
            # window this cycle. MorningEvaluator only ever produces a
            # candidate on the actual MORNING transition cycle (see
            # evaluators/morning_evaluator.py) -- these fields therefore stay
            # None on every other cycle (DAY/NIGHT/EVENING), even when
            # wdi.effective_behavior.morning_position is configured, so a
            # reader can never mistake "a morning_position is configured" for
            # "Morning actually applied/competed this cycle". superseded_by
            # names the winning decider only when Morning genuinely competed
            # (lifecycle_state is MORNING) and something else won.
            _morning_applies_this_cycle = (
                wdi.lifecycle_state is LifecycleState.MORNING
                and wdi.effective_behavior.morning_position is not None
            )
            _morning_effective_position_ha = (
                to_ha_position(wdi.effective_behavior.morning_position, invert=_early_invert_position)
                if _morning_applies_this_cycle else None
            )
            _morning_superseded_by = (
                tier_decision.decided_by
                if _morning_applies_this_cycle and tier_decision.decided_by != "MorningEvaluator"
                else None
            )

            # B3-010 Morning occurrence bookkeeping. Creates/updates
            # self._morning_reconciliation[window_id] from real per-cycle
            # facts only (which decider actually won arbitration this
            # cycle, whether an override is actually active) -- never a
            # second target-arbitration or dispatch decision of its own.
            # `dispatched` is set later, in the dispatch pass, from a real
            # ExecutionStatus.SENT (see mark_dispatched() near
            # record_dispatch() below) -- an honest "the command left
            # SmartShading" claim, not a confirmed-arrival one (see
            # engines/morning_reconciliation.py's module docstring).
            #
            # Terminal-state fix (kept from R9, re-verified here): "not MorningEvaluator" alone is NOT
            # sufficient to call supersede() -- only a decider whose
            # DecisionCategory represents a real protective authority counts
            # (see _MORNING_RECONCILIATION_PROTECTIVE_CATEGORIES above) --
            # NEVER a numeric target-magnitude comparison. ManualOverrideEvaluator
            # winning is an invalidation, not a supersession -- including at
            # the MORNING transition cycle itself. Any other decider (the
            # plain fallback, a PresenceUncertain/BehaviorMode hold, or any
            # other technical/neutral outcome) leaves the record exactly
            # as-is (still `pending`) so a later cycle can be re-evaluated
            # on current facts -- it is neither a protective win nor a
            # changed fact, so it terminates nothing.
            if tier_decision.decided_by == "ManualOverrideEvaluator":
                _mr_is_protective_winner = False
                _mr_is_override_winner = True
            elif (
                tier_decision.decided_by != "MorningEvaluator"
                and (
                    tier_decision.category in _MORNING_RECONCILIATION_PROTECTIVE_CATEGORIES
                    or (
                        tier_decision.category is DecisionCategory.COMFORT
                        and tier_decision.decided_by == "SolarEvaluator"
                    )
                )
            ):
                _mr_is_protective_winner = True
                _mr_is_override_winner = False
            else:
                _mr_is_protective_winner = False
                _mr_is_override_winner = False

            if _morning_applies_this_cycle:
                _mr_fresh = _morning_reconciliation_module.start_occurrence(
                    window_id=window_id, occurrence_date=local_now.date(),
                    target_position_internal=wdi.effective_behavior.morning_position,
                    now=local_now,
                )
                if _mr_is_override_winner:
                    # Manual Override already active exactly at the MORNING
                    # transition itself -- invalidate immediately, never
                    # reaches a genuinely `pending` state (transition
                    # matrix item 20 applied at t=0).
                    _mr_fresh = _morning_reconciliation_module.invalidate(
                        _mr_fresh, now=local_now, reason="manual_override_active_at_transition",
                    )
                elif _mr_is_protective_winner:
                    # A stronger protective tier already won on the
                    # transition cycle itself -- the occurrence never
                    # reaches `pending` at all (transition matrix item 12).
                    _mr_fresh = _morning_reconciliation_module.supersede(
                        _mr_fresh, now=local_now,
                        reason=f"superseded_at_morning_transition_by_{tier_decision.decided_by}",
                    )
                self._set_morning_occurrence(window_id, _mr_fresh)
            elif _early_morning_pending_target is not None:
                _mr_record = self._morning_reconciliation.get(window_id)
                if _mr_record is not None and _morning_reconciliation_module.is_current_occurrence(
                    _mr_record, today=local_now.date(),
                ):
                    if _mr_is_override_winner:
                        self._set_morning_occurrence(window_id, _morning_reconciliation_module.invalidate(
                            _mr_record, now=local_now, reason="manual_override_active",
                        ))
                    elif _mr_is_protective_winner:
                        self._set_morning_occurrence(window_id, _morning_reconciliation_module.supersede(
                            _mr_record, now=local_now, reason=f"superseded_by_{tier_decision.decided_by}",
                        ))
                    # else: technical/neutral non-execution or the plain
                    # fallback winning -- record stays untouched (`pending`).

            # Store per-window state for harmonization + dispatch pass.
            # is_override_active uses current_override (post-tick), consistent with
            # CommandFilter which also uses the post-tick state so that a freshly
            # detected override is honoured in the same cycle it was found.
            _window_states[window_id] = _WindowComputeState(
                window=window,
                zone=zone,
                obs_enabled=obs_enabled,
                active_control_enabled=_exec.active_control_enabled,
                min_interval_bypassed=_min_interval_bypassed,
                absence_release=_absence_release,
                new_state=new_state,
                exec_entity_id=_exec_entity_id,
                exec_cap=_exec_cap,
                exec_snapshot=_exec_snapshot,
                exec_mode=_exec_mode,
                is_safety=_is_safety,
                exec_target_internal=_exec_target_internal,
                exec_filter_result=_exec_filter_result,
                tier_decided_by=tier_decision.decided_by,
                tier_decided_state=tier_decision.shading_state,
                is_override_active=current_override is not None,
                heat_hysteresis_active=_heat_result.active,
                heat_hysteresis_reason=_heat_diag_reason,
                heat_outdoor_entry_c=_heat_outdoor_entry_c,
                heat_outdoor_exit_c=_heat_outdoor_exit_c,
                heat_indoor_entry_c=_heat_indoor_entry_c,
                heat_indoor_exit_c=_heat_indoor_exit_c,
                heat_outdoor_temp_c=_heat_outdoor_temp_c,
                heat_indoor_temp_c=_heat_indoor_temp_c,
                manual_override_scope=_mo_scope,
                manual_override_expires_at=_mo_expires_at,
                manual_override_remaining_min=_mo_remaining_min,
                manual_override_release_reason=_override_release_reason,
                manual_override_position_internal=_mo_position_internal,
                manual_override_release_strategy=_mo_release_strategy,
                manual_override_started_at=_mo_started_at,
                behavior_mode_recovery_open=_behavior_recovery_open,
                selected_solar_source=_solar_sel.source,
                solar_source_quality=_solar_sel.quality,
                measured_solar_wm2=_solar_sel.measured_wm2,
                estimated_solar_wm2=_solar_sel.estimated_wm2,
                solar_cloud_applied=_solar_sel.cloud_applied,
                solar_fallback_reason=_solar_sel.fallback_reason,
                cover_available=(
                    _exec_snapshot.available if _exec_snapshot is not None else None
                ),
                daytime_min_open_applied=_daytime_min_applied,
                pre_daytime_min_target_position_ha=_pre_daytime_min_target_ha,
                anti_heat_buildup_applied=_ahb_applied,
                pre_anti_heat_buildup_target_position_ha=_pre_ahb_target_ha,
                min_position_floor_ha=_min_position_floor_ha,
                target_tilt_ha=_effective_tilt_ha,
                in_solar_sector=_effective_in_solar_sector,
                sunless_safety=_sunless_safety,
                rain_safe_active=(
                    _rain_held
                    or current_state is ShadingState.RAIN_SAFE
                    or new_state is ShadingState.RAIN_SAFE
                ),
                rain_release_remaining_s=(
                    max(0.0, _rain_delay_min * 60 - (_rain_h.seconds_held(now) or 0.0))
                    if _rain_held and not _eval_is_rain
                    else None
                ),
                measured_solar_may_be_locally_shaded=_measured_solar_underrepresentation_flag,
                comfort_hold_last_dispatch_age_min=_comfort_hold_last_dispatch_age_min,
                comfort_hold_remaining_min=_comfort_hold_remaining_min,
                comfort_hold_last_decided_by=_comfort_hold_last_decided_by,
                comfort_hold_last_target_ha=_comfort_hold_last_target_ha,
                comfort_hold_pending_fallback_open_release_count=(
                    _comfort_hold_pending_fallback_open_release_count
                ),
                comfort_hold_fallback_release_allowed=_comfort_hold_fallback_release_allowed,
                comfort_hold_confirmed_exit=_is_fallback_confirmed_exit,
                night_hard_hold_applied=_night_hard_hold_applied,
                contact_sensor_configured=_cs_configured,
                contact_sensor_count=_cs_agg.total,
                contact_open_count=_cs_agg.open_count,
                contact_status_value=_cs_reading.status.value,
                contact_is_stale=_cs_reading.is_stale,
                night_contact_blocked=_nc_hold.blocked_this_night,
                night_contact_catch_up_pending=_nc_hold.catch_up_pending,
                night_contact_catch_up_done=_nc_hold.caught_up_this_night,
                night_vent_active=_nc_hold.night_vent_active,
                night_contact_state_label=_nc_hold.state_label,
                override_ref_source=_override_ref_source,
                prev_observation_was_available=_prev_obs_was_available,
                last_commanded_was_available=_last_commanded_was_available,
                current_observation_available=_observed_internal_stored,
                # --- P2 Decision Provenance inputs ---
                baseline_state=(_baseline_decision.shading_state if _baseline_decision is not None else None),
                baseline_target_internal=(_baseline_decision.target_position if _baseline_decision is not None else None),
                baseline_decided_by=(_baseline_decision.decided_by if _baseline_decision is not None else None),
                adapt_trace=_adapt_trace,
                forecast_modifier=_forecast_modifier,
                any_pos_adapted=_any_pos_adapted,
                normal_cfg_ha_for_prov=_normal_cfg_ha,
                normal_eff_ha_for_prov=_normal_eff_ha,
                adapt_confidence_level=_adapt_conf_level,
                adapt_strength=_adapt_strength,
                config_fingerprint=_prov_fingerprint,
                config_generation=_prov_generation,
                lifecycle_state_value=self._lifecycle_state.value,
                absence_active_at_decision=absence_active,
                manual_override_active_at_decision=(current_override is not None),
                decision_id=_decision_id,
                morning_effective_position_ha=_morning_effective_position_ha,
                morning_schedule_source=(_lc_schedule_diag.source if _morning_applies_this_cycle else None),
                morning_month_active=(_lc_schedule_diag.month_active if _morning_applies_this_cycle else None),
                morning_effective_trigger_time=(
                    _active_lc_profile.morning_fixed_time.isoformat()
                    if _morning_applies_this_cycle and _active_lc_profile.morning_fixed_time is not None
                    else None
                ),
                morning_superseded_by=_morning_superseded_by,
            )

            # Build window_results now — WindowObservation has no dependency on
            # dispatch results; all inputs are available after pass 1.
            reason, reason_code = build_reason(new_state, comfort_assessment)
            window_results[window_id] = WindowObservation(
                state=new_state,
                reason=reason,
                reason_code=reason_code,
                next_action=build_next_action(
                    new_state, current_state, self.shade_position_defaults,
                    target_position_ha=(
                        _exec_filter_result.target_position_ha
                        if _exec_filter_result is not None else _comfort_target_ha
                    ),
                ),
                guard_blocked=guard_blocked,
                exposure=exposure,
                outdoor_temperature=weather_inputs.outdoor_temperature,
                solar_radiation=weather_inputs.solar_radiation,
                cloud_cover=weather_inputs.cloud_cover,
                wind_speed=weather_inputs.wind_speed,
                weather_condition=weather_inputs.weather_condition,
                cover_position=cover_position,
                lifecycle_state=self._lifecycle_state.value,
                previous_lifecycle_state=_prev_lifecycle_state.value,
                sun_elevation_deg=sun_position.elevation if sun_position is not None else None,
                night_active=self._lifecycle_state is LifecycleState.NIGHT,
                absence_active=absence_active,
                effective_solar_sector=_effective_in_solar_sector,
                solar_source=_solar_source,
                obstruction_blocked=_obstruction_blocked,
                manual_sun_sector_active=_manual_sun_sector_active,
                comfort_assessment=comfort_assessment,
                override_active=current_override is not None,
                override_expires_at=current_override.expires_at if current_override is not None else None,
                override_source=current_override.source if current_override is not None else None,
                # Convert internal → HA convention for sensor display.
                override_position=(
                    100 - current_override.override_position
                    if current_override is not None else None
                ),
                # Phase 9E: learning diagnostics (computed above, before the no-sun branch).
                **_learn_diag,
            )

        # Repairs visibility, after every hold of this cycle has been evaluated.
        self._sync_wind_degraded(weather_inputs, _wind_sensor_held_windows)

        # --- ShadingGroup Harmonization (Step 9G10e) ---------------------------
        # Run after all per-window CommandFilter results are available.
        # Groups windows by (zone_id, shading_group_id) and aligns
        # target_position_ha to min(group) for all eligible members.
        _harmonization_candidates: dict[str, ShadingGroupCandidate] = {
            window_id: ShadingGroupCandidate(
                window_id=window_id,
                zone_id=s.window.zone_id,
                shading_group_id=s.window.shading_group_id,
                execution_mode_value=s.exec_mode.value,
                command_allowed=(
                    s.exec_filter_result.allowed if s.exec_filter_result is not None else None
                ),
                target_position_ha=(
                    s.exec_filter_result.target_position_ha
                    if s.exec_filter_result is not None else None
                ),
                is_safety=s.is_safety,
                is_override_active=s.is_override_active,
                cover_available=s.cover_available,
                min_position_floor_ha=s.min_position_floor_ha,
                in_solar_sector=s.in_solar_sector,
            )
            for window_id, s in _window_states.items()
        }
        _harmonization: dict[str, HarmonizationResult] = compute_harmonization(
            _harmonization_candidates
        )

        if self._debug_logging_enabled:
            _harm_summary = {
                wid: h.final_target_position_ha
                for wid, h in _harmonization.items()
                if h.harmonized
            }
            if _harm_summary:
                _LOGGER.debug("SmartShading: harmonization applied: %s", _harm_summary)

        # --- Execution Pipeline — Pass 2 (async): dispatch + build diagnostics ---
        # Capture presence generation snapshot before any awaits in this pass.
        # If _on_presence_change fires during dispatch (between awaits), it
        # increments _dispatch_generation and stale intents self-cancel.
        _this_dispatch_gen = self._dispatch_generation

        # Zone-ordered dispatch sequencing (visual/RF-batching only — the
        # global serial dispatch + throttle below are unchanged and still
        # apply to every command in this order). Without this, the plain
        # dict order of _window_states is whatever order windows were added
        # in config_flow, which can freely interleave zones. Safety commands
        # are exempt from the zone/window sort (_dispatch_order_key) and
        # always sort first — this can only ever move a safety dispatch
        # earlier in the cycle, never later, so it is never visually delayed
        # relative to today's plain config-insertion order.
        _zone_order, _window_order_in_zone = _build_zone_dispatch_order(
            self.zones, self.windows
        )
        _ordered_window_states = sorted(
            _window_states.items(),
            key=lambda item: _dispatch_order_key(
                is_safety=item[1].is_safety,
                zone_id=item[1].window.zone_id,
                window_id=item[0],
                zone_order=_zone_order,
                window_order_in_zone=_window_order_in_zone,
            ),
        )

        # T22 Phase 5c: whether THIS cycle itself carries an executable
        # safety intent (already-computed Pass-1 data: is_safety AND its
        # own CommandFilterResult.allowed — no new Safety-Decision-Engine,
        # no recomputation). Computed once, up front, so the comfort
        # pre-pass below and the Pass-2 loop consult the same snapshot.
        _cycle_has_executable_safety = _cycle_has_executable_safety_intent(
            _ordered_window_states
        )

        # Which covers were already sent to the position their protection asks for
        # (a repeat), and which still wait for their first protective command.
        _protection_targets = {
            _cover: s.exec_filter_result.target_position_ha
            for _, s in _ordered_window_states
            if s.is_safety and s.exec_filter_result is not None and s.exec_filter_result.allowed
            for _cover in self._dispatchable_cover_ids(s.window, True)
            if self._cover_can_be_commanded(s.window, _cover, True, now)
        }
        self._protection_sent = {
            _cover: _target for _cover, _target in self._protection_sent.items()
            if _protection_targets.get(_cover) == _target
        }
        _first_protection = _protection_targets.keys() - self._protection_sent.keys()

        # Comfort dispatch has exactly ONE fixed rule (FULL_OPEN/FULL_CLOSE:
        # 2.0 s start pacing, no completion wait; INTERMEDIATE: strictly one
        # cover at a time, completion wait + 2.0 s settle -- see
        # dispatch_plan_executor.py), applied by the DispatchPlanExecutor
        # pre-pass below.

        # T22 Phase 4b: comfort dispatch runs via the isolated
        # DispatchPlanExecutor, in its own pre-pass — see
        # _predispatch_sequential_plan() docstring. Safety intents are
        # excluded from this pre-pass and keep dispatching through the main
        # loop's own unmodified lock block below (the final `else` branch).
        # T22 Phase 5b: routed through _run_comfort_dispatch_for_cycle(),
        # which guarantees at most one active comfort plan per coordinator
        # across overlapping _async_update_data() cycles.
        #
        # T22 Phase 5c: this cycle must not build/run its OWN new comfort
        # plan at all when it carries an executable safety intent — doing
        # so would await that plan's own completion/pacing/pause before
        # this SAME cycle's Pass-2 loop ever reaches its safety-dispatch
        # further down, defeating the whole point of preemption. Only the
        # invalidate-previous-plan half runs (_preempt_active_comfort_plan)
        # — comfort for this cycle is simply deferred to a later cycle once
        # safety clears.
        #
        # B3-013: unconditional — no longer gated on config.mode.
        _sequential_results: dict[tuple[str, str], object] = {}
        # STABLE-B1: a cycle with an executable safety intent still serves the
        # covers that safety does not touch.  Safety is dispatched first (it
        # sorts ahead of every normal window in the loop below); the normal
        # plan for the unaffected covers then runs lazily, at the first
        # non-safety window, through the same executor, package and pacing.
        _deferred_comfort_states: list | None = None
        _deferred_comfort_gen = -1
        if _cycle_has_executable_safety:
            _deferred_comfort_gen = await self._preempt_active_comfort_plan()
            _deferred_comfort_states = _comfort_states_unaffected_by_safety(
                _ordered_window_states, self._dispatchable_cover_ids,
            )
        else:
            _sequential_results = await self._run_comfort_dispatch_for_cycle(
                _ordered_window_states, _harmonization, now,
                _zone_order, _window_order_in_zone,
            )

        # First protective commands go ahead of the repeats of this zone: windows whose
        # protection only starts now, then the waiting covers of windows that also
        # repeat (an early visit that sends just those), then everything else in its
        # usual order.  Nothing is dropped, only the order changes.
        _visits: list = []
        _early_results: dict[tuple[str, str], object] = {}
        for window_id, s in _ordered_window_states:
            _covers = set(self._dispatchable_cover_ids(s.window, True)) if s.is_safety else set()
            _starts = bool(_covers & _first_protection)
            _repeats = bool(_covers & self._protection_sent.keys())
            if _starts and _repeats:
                _visits.append((1, window_id, s, True))
            _visits.append((0 if _starts and not _repeats else 2, window_id, s, False))
        _visits.sort(key=lambda visit: visit[0])

        # For harmonized windows, the filter result is replaced with a new one
        # carrying the group's harmonized target_position_ha before plan building.
        for _, window_id, s, _first_only in _visits:
            if _deferred_comfort_states is not None and not s.is_safety:
                # Every safety window of this cycle has been dispatched by now.
                _pending_comfort = _deferred_comfort_states
                _deferred_comfort_states = None
                # An event (presence, contact, lifecycle) that arrived while the
                # safety commands were sent makes this cycle's data stale: the
                # normal plan is not started from it, the next evaluation
                # decides afresh (exactly as a stale plan is dropped).
                if (
                    _pending_comfort
                    and self._dispatch_generation == _deferred_comfort_gen
                ):
                    _sequential_results = await self._run_comfort_dispatch_for_cycle(
                        _pending_comfort, _harmonization, now,
                        _zone_order, _window_order_in_zone,
                    )
            harm = _harmonization[window_id]
            _exec_filter_for_dispatch = _harmonized_filter_for_dispatch(
                s.exec_filter_result, harm, s.exec_cap,
            )

            _exec_plan_result = None
            _dispatch_suppressed_reason: str | None = None
            _dispatch_throttled: bool = False
            _throttle_wait_ms: int | None = None
            # P11 accuracy closure: planned (pre-sleep) vs ACTUAL elapsed global wait.
            _planned_global_wait_ms: int | None = None
            _actual_global_wait_ms: float | None = None
            _global_wait_started_mono: float | None = None
            _global_slot_granted_mono: float | None = None
            _global_timing_recording_status: str = "recorded"

            if (
                s.exec_entity_id is not None
                and s.exec_cap is not None
                and s.exec_snapshot is not None
                and _exec_filter_for_dispatch is not None
            ):
                _exec_plan = build_execution_plan(
                    window_id=window_id,
                    cover_entity_ids=self._dispatchable_cover_ids(s.window, s.is_safety),
                    filter_result=_exec_filter_for_dispatch,
                    decided_by=s.tier_decided_by or "unknown",
                    now=now,
                )
                _exec_results = []
                for _intent in _exec_plan.intents:
                    if _first_only and _intent.cover_entity_id not in _first_protection:
                        continue
                    _early = _early_results.get((window_id, _intent.cover_entity_id))
                    if _early is not None:
                        _exec_results.append(_early)
                        continue
                    _first_protection.discard(_intent.cover_entity_id)
                    if not _intent.allowed:
                        # CommandFilter blocked this intent — no dispatch.
                        _exec_results.append(build_blocked_result(
                            _intent,
                            reason=f"command blocked: {_intent.blocked_reason}",
                        ))
                    elif self._startup_cycles_remaining > 0 and not _intent.is_safety:
                        # Startup Grace: suppress non-safety dispatch until entity
                        # states have hydrated after HA restart.
                        # Safety gate: safety intents bypass grace but have already
                        # passed CommandFilter — active_control_enabled=False blocks
                        # all commands (including safety) via BLOCKED_RECOMMENDATION_ONLY
                        # before reaching here. Sensor unavailability prevents safety
                        # ShadingState from being set. No restored safety state exists.
                        _dispatch_suppressed_reason = "startup_grace_active"
                        _exec_results.append(build_not_attempted_result(
                            _intent,
                            reason="startup_grace_active: dispatch suppressed during startup hydration",
                        ))
                    elif (
                        window_id, _intent.cover_entity_id
                    ) in _sequential_results:
                        # T22 Phase 4b: this comfort intent was already
                        # dispatched (with pacing/completion/pause fully
                        # orchestrated by DispatchPlanExecutor, lock held
                        # only around the actual dispatch call — not across
                        # completion/pause) by _predispatch_sequential_plan()
                        # above, before this loop started. Look up the
                        # already-computed result. Membership in
                        # _sequential_results (not just is_safety) is
                        # the routing condition: safety intents are never
                        # added to that pre-pass's plan, and neither are
                        # allowed comfort intents the Phase 1 classification
                        # found not movement-required (a rare CommandFilter/
                        # classification tolerance mismatch) — both kinds
                        # correctly fall through to the unmodified lock
                        # block below instead of landing here.
                        _result = _sequential_results[(window_id, _intent.cover_entity_id)]
                        _exec_results.append(_result)
                        _throttle_info = self._last_sequential_throttle_by_entity.get(
                            _intent.cover_entity_id, {}
                        )
                        _dispatch_throttled = _throttle_info.get("throttled", False)
                        _planned_global_wait_ms = _throttle_info.get("planned_ms")
                        _actual_global_wait_ms = _throttle_info.get("actual_ms")
                        _global_wait_started_mono = _throttle_info.get("started_mono")
                        _global_slot_granted_mono = _throttle_info.get("slot_granted_mono")
                        _global_timing_recording_status = _throttle_info.get(
                            "timing_status", "recorded"
                        )
                    elif (
                        _cycle_has_executable_safety
                        and not _intent.is_safety
                    ):
                        # T22 Phase 5c: this cycle preempted its own comfort
                        # plan in favor of safety (see the call site above —
                        # _run_comfort_dispatch_for_cycle() was never
                        # called, only _preempt_active_comfort_plan(), so
                        # _sequential_results is empty this cycle). This
                        # comfort intent must NOT fall through to the
                        # unmodified lock block below — that block spans
                        # throttle+dispatch+completion+pause under one
                        # lock, exactly the long hold safety preemption
                        # exists to avoid blocking behind. Record it as
                        # not attempted with a stable, diagnostically
                        # distinct reason instead; a later cycle (once
                        # safety clears) will recompute and dispatch it
                        # normally.
                        _exec_results.append(build_not_attempted_result(
                            _intent, reason="safety_preempted",
                        ))
                    elif not _intent.is_safety:
                        # Every normal command belongs to the cycle's plan and goes
                        # through its package and pacing.  One that is somehow not
                        # part of it is refused here instead of being sent around
                        # them; the next evaluation decides afresh.
                        self._package_stats["normal_bypass_refused"] += 1
                        _exec_results.append(build_not_attempted_result(
                            _intent, reason="normal_dispatch_requires_package"))
                    elif not self._cover_can_be_commanded(
                        s.window, _intent.cover_entity_id, True, dt_util.utcnow()
                    ):
                        # Judged live, when its turn comes, and before the admission:
                        # a cover that cannot be reached costs the others no slot.
                        # The next evaluation tries it again.
                        _exec_results.append(build_blocked_result(
                            _intent, reason="command blocked: cover_unavailable",
                            blocked_reason=BLOCKED_COVER_UNAVAILABLE))
                    else:
                        # Serial Dispatch (Step 10): acquire the integration-wide
                        # lock before every cover command.  The lock is shared
                        # across ALL zone coordinators so commands from different
                        # zones are fully serialised — no two zones can dispatch
                        # at the same time.
                        #
                        # T22 Phase 4b / B3-013: every non-safety comfort intent
                        # now reaches _predispatch_sequential_plan()'s
                        # DispatchPlanExecutor pre-pass above unconditionally
                        # (with the lock held only around the dispatch call
                        # itself) and is looked up via the `_sequential_results`
                        # elif above — this block is therefore safety-only in
                        # practice. Left otherwise unmodified — this is the
                        # "existing, unmodified fastlane path" safety keeps per
                        # the Phase 4 callsite audit.
                        #
                        # While holding the lock:
                        #   1. Throttle: ALL intents (including safety) sleep until
                        #      the configured minimum interval
                        #      (DEFAULT_GLOBAL_DISPATCH_INTERVAL_SECONDS) has
                        #      elapsed since the previous SENT command.  Safety has
                        #      queue priority but not a timing exemption.
                        #   2. Stale-intent guard: non-safety only.  Safety always
                        #      dispatches even if the generation changed.
                        #
                        # POSITION INVARIANT: dispatch_cover_intent uses
                        # target_position_ha, never target_position_internal.
                        if (
                            _intent.cover_entity_id in self._protection_sent
                            and not _first_protection
                        ):
                            # A repeat.  It does not step back while a cover of
                            # this same evaluation still waits behind it.
                            await self._let_first_protection_pass(_deferred_comfort_gen)
                        async with self._serial_dispatch.admit(
                            safety=_intent.is_safety
                        ) as _admission:
                            # A2: a request that waits for the global
                            # admission is ordered by class (Safety first,
                            # FIFO within a class), and every wait performed
                            # while holding it ends as soon as a Safety
                            # request queues behind it.
                            _safety_yield = self._serial_dispatch.admission.safety_waiting_event
                            # Safety keeps the global minimum interval between
                            # two sent commands (a queue priority, not a timing
                            # exemption).
                            _wait = self._serial_dispatch.time_until_next_allowed()
                            if _wait.total_seconds() > 0:
                                _dispatch_throttled = True
                                # PLANNED wait = value returned BEFORE the sleep.
                                _throttle_wait_ms = round(_wait.total_seconds() * 1000)
                                _planned_global_wait_ms = _throttle_wait_ms
                                if self._debug_logging_enabled:
                                    _LOGGER.debug(
                                        "SmartShading: dispatch throttle: sleeping %.0f ms "
                                        "before cover=%s ha_pos=%s",
                                        _wait.total_seconds() * 1000,
                                        _intent.cover_entity_id,
                                        _intent.target_position_ha,
                                    )
                                # ACTUAL wait = monotonic elapsed across the real await.
                                try:
                                    _global_wait_started_mono = _monotonic()
                                    if _intent.is_safety:
                                        await asyncio.sleep(_wait.total_seconds())
                                    else:
                                        # A normal holder gives the admission
                                        # up the moment a Safety request
                                        # queues; it has not dispatched yet.
                                        await _sleep_or_abort(
                                            asyncio.sleep, _wait.total_seconds(),
                                            _safety_yield)
                                    _global_slot_granted_mono = _monotonic()
                                    _actual_global_wait_ms = max(
                                        0.0,
                                        (_global_slot_granted_mono - _global_wait_started_mono)
                                        * 1000.0)
                                except Exception:
                                    # Diagnostics clock failure must not affect dispatch:
                                    # the sleep already completed; mark timing not_recorded.
                                    _global_timing_recording_status = "not_recorded"
                                    _actual_global_wait_ms = None
                            else:
                                _planned_global_wait_ms = 0
                                _actual_global_wait_ms = 0.0
                            # Stale-intent guard: a presence event that fired
                            # while we waited for the lock or slept through the
                            # throttle already incremented _dispatch_generation.
                            # Cancel this non-safety intent; the refresh queued
                            # by that event will dispatch the correct state.
                            # Safety is exempt — always dispatches.
                            if not _intent.is_safety:
                                if self._dispatch_generation != _this_dispatch_gen:
                                    _exec_results.append(build_not_attempted_result(
                                        _intent,
                                        reason="stale_presence_superseded",
                                    ))
                                    continue
                                if _safety_yield.is_set() or self._unloading:
                                    # A Safety request is queued (or the entry
                                    # is going away): this normal intent was
                                    # never sent and is not replayed; a later
                                    # cycle recomputes it.
                                    _exec_results.append(build_not_attempted_result(
                                        _intent, reason="safety_preempted"))
                                    continue
                            if not self._ownership_allows(
                                window_id, _intent.cover_entity_id, _intent.is_safety
                            ):
                                # Ownership changed while this request waited:
                                # the plan is dropped, never sent and never replayed.
                                self._ownership_stats["commands_blocked"] += 1
                                _exec_results.append(build_not_attempted_result(
                                    _intent, reason="cover_ownership"))
                                continue
                            if self._unloading:
                                # The entry is going away: nothing new is started
                                # (Safety included); the next run decides afresh.
                                self._lifecycle_stats["dispatches_blocked_unloading"] += 1
                                _exec_results.append(build_not_attempted_result(
                                    _intent, reason="unloading"))
                                continue
                            _dispatch_now = dt_util.utcnow()
                            _intent_result = await self._send_command(
                                window_id, _intent, _dispatch_now)
                            if _admission.info is not None:
                                _intent_result = replace(
                                    _intent_result,
                                    admission_priority=(
                                        "safety" if _intent.is_safety else "normal"),
                                    admission_wait_ms=round(_admission.info.wait_ms, 1),
                                    admission_overtaken=_admission.info.overtaken,
                                )
                            # Update throttle clock whenever async_call was started.
                            # SENT:   confirmed dispatch — always update.
                            # FAILED: async_call was invoked (but raised) — the call
                            #   starts the global minimum-interval window regardless
                            #   of outcome.
                            # NOT_ATTEMPTED / BLOCKED: no async_call — do not update.
                            if _intent_result.status in (
                                ExecutionStatus.SENT, ExecutionStatus.FAILED
                            ):
                                self._serial_dispatch.record_dispatch(_dispatch_now)
                                if _intent_result.status is ExecutionStatus.SENT:
                                    self._protection_sent[_intent.cover_entity_id] = (
                                        _intent.target_position_ha)
                                else:
                                    self._protection_sent.pop(_intent.cover_entity_id, None)
                                if self._debug_logging_enabled:
                                    _LOGGER.debug(
                                        "SmartShading: dispatched cover=%s "
                                        "ha_pos=%s safety=%s",
                                        _intent.cover_entity_id,
                                        _intent.target_position_ha,
                                        _intent.is_safety,
                                    )
                                # F7-follow-up: a FAILED dispatch was previously only
                                # visible via ExecutionResult (diagnostics export) or
                                # the debug-gated line above, which is identical for
                                # SENT and FAILED.  Always log FAILED at warning so a
                                # cover command failure is visible in the HA log even
                                # without debug logging enabled.
                                if _intent_result.status == ExecutionStatus.FAILED:
                                    _LOGGER.warning(
                                        "SmartShading: cover dispatch FAILED entity=%s "
                                        "error=%s (%s)",
                                        _intent_result.entity_id,
                                        _intent_result.error,
                                        _intent_result.failure_exception_type,
                                    )
                        _exec_results.append(_intent_result)
                if _first_only:
                    # The window is completed by its regular visit.
                    _early_results.update(
                        ((window_id, _r.entity_id), _r) for _r in _exec_results)
                    continue
                _exec_plan_result = build_execution_plan_result(window_id, _exec_results)

                # B3-010 R12: resolve a still-pending Morning occurrence
                # from THIS cycle's real per-cover ExecutionResults,
                # validated against the window's real expected cover-ID set
                # -- see _resolve_morning_occurrence_after_dispatch()'s own
                # docstring for the full reasoning (module-level, pure,
                # directly unit-tested). Re-resolves the cover group fresh
                # here (not reusing the much-earlier _early_cg local) so the
                # expected set is unambiguous at the exact point it is used.
                if s.tier_decided_by == "MorningEvaluator":
                    _mr_record_dispatch = self._morning_reconciliation.get(window_id)
                    if _mr_record_dispatch is not None:
                        _mr_cg_dispatch = self.cover_groups.get(s.window.cover_group_id)
                        # A cover without a position command never has a morning
                        # position: it must not keep the opening of the others open.
                        _mr_expected_cover_ids = [
                            _cover for _cover in (
                                _mr_cg_dispatch.cover_ids if _mr_cg_dispatch is not None else ())
                            if not lacks_position_command(self.hass.states.get(_cover))
                        ]
                        _mr_results = [
                            r for r in _exec_plan_result.results
                            if not lacks_position_command(self.hass.states.get(r.entity_id))
                        ]
                        _mr_open = _mr_record_dispatch
                        _mr_record_dispatch = _resolve_morning_occurrence_after_dispatch(
                            _mr_record_dispatch, results=_mr_results,
                            expected_cover_ids=_mr_expected_cover_ids, now=now,
                        )
                        # A cover that failed or is unavailable has not had its
                        # morning position yet: propose it again while the hold
                        # time keeps the other covers of the window there anyway.
                        # After that the window moves on, whether the cover is
                        # back or not.
                        _mr_retry = (
                            _mr_open.created_at is not None
                            and now - _mr_open.created_at
                            < timedelta(minutes=COMFORT_MOVEMENT_MIN_HOLD_MINUTES)
                            and self._morning_cover_missing(
                                s.window, _mr_expected_cover_ids, _mr_results, now)
                        )
                        if _mr_retry and _mr_record_dispatch.status == "dispatched":
                            # "Same position" is judged for the window as a whole
                            # and says nothing about an unavailable cover.
                            _mr_record_dispatch = _mr_open
                        # B3-010 R14: this cycle's Morning candidate reached
                        # the real dispatch pipeline as MorningEvaluator's
                        # winning decision for THIS window -- record the ONE
                        # real dispatch-capable attempt (see
                        # mark_dispatch_attempted()'s own docstring) ONLY
                        # when every one of THIS cycle's real per-cover
                        # results actually reached dispatch/CommandFilter
                        # resolution, i.e. none of them is
                        # ExecutionStatus.NOT_ATTEMPTED. NOT_ATTEMPTED is the
                        # exact, reason-string-independent signal that a
                        # cover's intent never reached real resolution this
                        # cycle -- whether the cause is Startup Grace
                        # (reason startup_grace_active), a newer cycle
                        # already superseding this one (reason
                        # stale_generation or the stale-presence-superseded
                        # reason used elsewhere in this file), or this
                        # cycle's own comfort dispatch being deferred behind
                        # an executable safety intent (reason
                        # safety_preempted).
                        # Checking the ExecutionStatus itself (rather than
                        # one specific reason string) covers all of these
                        # uniformly, including any future NOT_ATTEMPTED
                        # reason, without a second, parallel "is dispatch
                        # capable" check duplicating the dispatch loop's own
                        # logic. A cycle left with any NOT_ATTEMPTED result
                        # leaves dispatch_attempted False, so a later
                        # dispatch-capable cycle -- periodic or
                        # event-triggered alike -- still gets the one real
                        # decision; nothing here is lost, only deferred.
                        # A cover left out because it already stands at the target
                        # is resolved, not deferred.
                        _mr_any_not_attempted = any(
                            r.status is ExecutionStatus.NOT_ATTEMPTED
                            and not (r.reason or "").startswith("no_movement")
                            for r in _mr_results
                        )
                        if not _mr_any_not_attempted and not _mr_retry:
                            _mr_record_dispatch = _morning_reconciliation_module.mark_dispatch_attempted(
                                _mr_record_dispatch, now=now,
                            )
                        self._set_morning_occurrence(window_id, _mr_record_dispatch)

                # Post-dispatch side effects — only on confirmed sends, never on failure.
                _window_hold_before: _ComfortMovementHold | None = None
                if _exec_plan_result.any_sent and not _exec_plan_result.any_failed:
                    # Record the action timestamp so StateGuard cooldown works correctly.
                    self.guard.record_action_sent(window_id, now)
                    # Comfort Movement Stability Hold (v1.1.1): record EVERY
                    # confirmed dispatch (comfort or not) so a non-comfort
                    # event (safety/night/absence/etc.) correctly clears the
                    # hold for the next comfort decision. Uses the final
                    # (post-harmonization) dispatched target.
                    _window_hold_before = replace(self._comfort_movement_holds[window_id])
                    self._comfort_movement_holds[window_id].record_dispatch(
                        decided_by=s.tier_decided_by or "unknown",
                        target_ha=(
                            _exec_filter_for_dispatch.target_position_ha
                            if _exec_filter_for_dispatch is not None else None
                        ),
                        now=now,
                    )
                if _exec_plan_result.any_sent:
                    # Per cover, also when the command to another cover of the window
                    # failed: a travel we did send must stay known as our own, or the
                    # override detection takes it for a movement by hand.
                    # Update assumed position for covers sent a command this cycle.
                    # For feedback-rich covers, the next observe() cycle will overwrite
                    # with the actual position; update() provides immediate best-estimate.
                    for _sent_result in _exec_plan_result.results:
                        if (
                            _sent_result.status is ExecutionStatus.SENT
                            and _sent_result.target_position_internal is not None
                        ):
                            _sent_cap = self._get_or_detect_capability(_sent_result.entity_id)
                            self.assumed_state_manager.update(
                                _sent_result.entity_id,
                                _sent_result.target_position_internal,
                                now,
                                _sent_cap.has_reliable_position_feedback,
                            )
                            # Settle-window guard: covers without reliable position
                            # feedback (e.g. Somfy RTS) may still expose a numeric
                            # current_position HA attribute (optimistic tracking on
                            # the bridge/integration side) that lags behind
                            # SmartShading's own just-sent command by more than the
                            # single-cycle own-command guard in OverrideDetector.tick()
                            # can cover — that stale reading would otherwise look like
                            # a manual override on the very next cycle. Reuse the
                            # existing one-shot suppression (already used after
                            # Active-Control-enable and lifecycle-clear) to give the
                            # cover one extra cycle to report a caught-up position
                            # before override detection resumes. Reliable-feedback
                            # covers are unaffected — their position reading is
                            # trustworthy immediately.
                            if not _sent_cap.has_reliable_position_feedback:
                                self._override_detector.suppress_next_override_tick(window_id)
                            _sent_key = _normalize_cover_id(_sent_result.entity_id)
                            self._record_own_motion(
                                window_id, _sent_result.entity_id,
                                _sent_result.target_position_internal, _sent_cap,
                                travel_ended=_sent_result.completion_status == "completed",
                                absence_release=(
                                    s.absence_release
                                    and _sent_key in self._absence_release_covers))
                            if not absence_active:
                                self._absence_release_covers.discard(_sent_key)
                            _sent_command = self._sent_commands.get(_sent_key)
                            if _sent_command is not None:
                                _cover_hold = self._cover_movement_holds.get(_sent_key)
                                _sent_command.holds_before = _HoldsBefore(
                                    now, _window_hold_before,
                                    replace(_cover_hold) if _cover_hold is not None else None)
                            if _exec_plan_result.any_failed:
                                self.guard.record_action_sent(_sent_key, now)
                                self._cover_movement_holds.setdefault(
                                    _sent_key, _ComfortMovementHold()
                                ).record_dispatch(
                                    decided_by=s.tier_decided_by or "unknown",
                                    target_ha=_sent_result.target_position_ha,
                                    now=now,
                                )
                            else:
                                # Covered by the window-wide records made above.
                                self._cover_movement_holds.pop(_sent_key, None)

            _last_exec_result = (
                _exec_plan_result.results[0]
                if _exec_plan_result is not None and _exec_plan_result.results
                else None
            )
            _safety_result_failed = (
                _exec_plan_result is not None
                and _exec_plan_result.contains_safety_result
                and _exec_plan_result.any_failed
            )
            # Post-dispatch diagnostic values: reflect the state AFTER this cycle
            # completes so the Support Export is not misleading for the first dispatch.
            # last_commanded_available: True if assumed_state_manager already had it
            # OR if a successful dispatch just set it this cycle.
            _diag_last_commanded_avail: bool = s.last_commanded_was_available or (
                _exec_plan_result is not None
                and _exec_plan_result.any_sent
                and not _exec_plan_result.any_failed
            )
            # previous_observation_available: True when a valid cover position was
            # captured this cycle and stored in _prev_observed_internal (post-cycle).
            # Reflects what will be available as the previous observation next cycle.
            _diag_prev_obs_avail: bool | None = (
                s.current_observation_available
                if s.override_ref_source is not None  # non-safety path ran
                else None  # safety / no-sun path: field stays None
            )
            # Learning trace (beta.10): deterministic baseline vs final target, in
            # HA convention, plus the adaptive-layer state at decision time.
            _lt_baseline_ha: int | None = (
                to_ha_position(s.baseline_target_internal, invert=False)
                if s.baseline_target_internal is not None else None
            )
            _lt_final_ha: int | None = (
                _exec_filter_for_dispatch.target_position_ha
                if _exec_filter_for_dispatch is not None else None
            )
            _lt_delta_ha: int | None = (
                _lt_final_ha - _lt_baseline_ha
                if _lt_baseline_ha is not None and _lt_final_ha is not None else None
            )
            # This window's own latches (the per-window locals of the evaluation
            # loop above still hold the last window's values here).
            _diag_wind_hold = self._wind_holds.get(window_id)
            _diag_storm_hold = self._storm_holds.get(window_id)
            _diag_wind_held = _diag_wind_hold is not None and _diag_wind_hold.is_held
            _diag_storm_held = _diag_storm_hold is not None and _diag_storm_hold.is_held
            execution_diagnostics[window_id] = WindowExecutionDiagnostics(
                learning_enabled=s.obs_enabled,
                active_control_enabled=s.active_control_enabled,
                execution_mode=s.exec_mode.value,
                cover_entity_id=s.exec_entity_id,
                cover_available=(
                    s.exec_snapshot.available if s.exec_snapshot is not None else None
                ),
                actual_position_ha=(
                    s.exec_snapshot.current_position_ha if s.exec_snapshot is not None else None
                ),
                actual_position_internal=(
                    s.exec_snapshot.current_position_internal
                    if s.exec_snapshot is not None else None
                ),
                assumed_position_internal=(
                    s.exec_snapshot.assumed_position_internal
                    if s.exec_snapshot is not None else None
                ),
                has_position_feedback=(
                    s.exec_snapshot.current_position_ha is not None
                    if s.exec_snapshot is not None else None
                ),
                tier_decided_by=s.tier_decided_by,
                target_position_internal=s.exec_target_internal,
                target_position_ha=(
                    _exec_filter_for_dispatch.target_position_ha
                    if _exec_filter_for_dispatch is not None else None
                ),
                is_safety=s.is_safety,
                command_allowed=(
                    _exec_filter_for_dispatch.allowed
                    if _exec_filter_for_dispatch is not None else None
                ),
                command_blocked_reason=(
                    _exec_filter_for_dispatch.blocked_reason
                    if _exec_filter_for_dispatch is not None else None
                ),
                last_command_status=(
                    _last_exec_result.status.value if _last_exec_result is not None else None
                ),
                last_command_sent_at=(
                    _last_exec_result.sent_at_utc if _last_exec_result is not None else None
                ),
                service_call_sent=(
                    _exec_plan_result.any_sent if _exec_plan_result is not None else False
                ),
                service_call_failed=(
                    _exec_plan_result.any_failed if _exec_plan_result is not None else False
                ),
                execution_error=(
                    _last_exec_result.error if _last_exec_result is not None else None
                ),
                safety_result_failed=_safety_result_failed,
                dispatch_suppressed_reason=(
                    _dispatch_suppressed_reason or _held_back_reason(_exec_plan_result)),
                night_hard_hold_applied=s.night_hard_hold_applied,
                startup_grace_remaining=self._startup_cycles_remaining,
                dispatch_throttled=_dispatch_throttled,
                throttle_wait_ms=_throttle_wait_ms,
                # ShadingGroup harmonization context (Step 9G10e).
                shading_group_id=s.window.shading_group_id,
                shading_group_harmonized=harm.harmonized,
                pre_harmonization_target_position_ha=harm.pre_harmonization_target_position_ha,
                # Daytime Minimum Open Position context (Step 9G10f-b).
                daytime_min_open_applied=s.daytime_min_open_applied,
                pre_daytime_min_target_position_ha=s.pre_daytime_min_target_position_ha,
                # Anti-Heat-Buildup context (Step 9G10f-c).
                anti_heat_buildup_applied=s.anti_heat_buildup_applied,
                pre_anti_heat_buildup_target_position_ha=s.pre_anti_heat_buildup_target_position_ha,
                # Tilt execution context (Step 9G10f-d).
                target_tilt_ha=s.target_tilt_ha,
                current_tilt_ha=(
                    s.exec_snapshot.current_tilt if s.exec_snapshot is not None else None
                ),
                has_tilt_feedback=(
                    s.exec_snapshot.has_tilt_feedback if s.exec_snapshot is not None else False
                ),
                tilt_command_sent=(
                    _last_exec_result.tilt_sent if _last_exec_result is not None else False
                ),
                tilt_command_failed=(
                    _last_exec_result.tilt_error is not None
                    if _last_exec_result is not None else False
                ),
                tilt_error=(
                    _last_exec_result.tilt_error if _last_exec_result is not None else None
                ),
                # Startup / override-reference diagnostics (Step 9G5c-diag).
                startup_grace_configured_cycles=STARTUP_GRACE_CYCLES,
                startup_initialization_complete=(self._startup_cycles_remaining == 0),
                previous_observation_available=_diag_prev_obs_avail,
                last_commanded_available=_diag_last_commanded_avail,
                override_reference_source=s.override_ref_source,
                # Clock / bootstrap / lifecycle diagnostics.
                cycle_timestamp_utc=now,
                restore_completed=self._learning_restored,
                required_inputs_ready=_required_inputs_ready,
                degraded_input_codes=(
                    _degraded_input_codes + (_SAFETY_WITHOUT_SUN_CODE,)
                    if s.sunless_safety else _degraded_input_codes
                ),
                lifecycle_state_at_cycle=self._lifecycle_state.value,
                previous_lifecycle_state=_prev_lifecycle_state.value,
                lifecycle_trigger=_lifecycle_trigger,
                startup_grace_active=(self._startup_cycles_remaining > 0),
                rain_status=_rain_status_global.value,
                rain_safe_active=s.rain_safe_active,
                rain_release_remaining_s=s.rain_release_remaining_s,
                cover_ownership_role=self._window_ownership_info(s.window)[0],
                cover_ownership_kind=self._window_ownership_info(s.window)[1],
                cover_ownership_owner_count=self._window_ownership_info(s.window)[2],
                cover_ownership_aspects=self._window_ownership_info(s.window)[3],
                wind_protection_effective=self._window_wind_enabled(s.window),
                wind_band=(
                    self._last_wind_band.value if self._last_wind_band is not None else None
                ),
                wind_effective_ms=self._last_wind_effective_ms,
                wind_sources=dict(self._last_wind_sources),
                wind_threshold_ms=self._window_wind_threshold_ms(s.window),
                storm_threshold_ms=DEFAULT_STORM_WIND_THRESHOLD_MS,
                wind_hold_active=_diag_wind_held,
                storm_hold_active=_diag_storm_held,
                wind_hold_data_missing=(
                    (_diag_wind_held and _wind_sensor_unavailable)
                    or (_diag_storm_held and _storm_sensor_unavailable)
                ),
                heat_hysteresis_active=s.heat_hysteresis_active,
                heat_hysteresis_reason=s.heat_hysteresis_reason,
                heat_outdoor_entry_c=s.heat_outdoor_entry_c,
                heat_outdoor_exit_c=s.heat_outdoor_exit_c,
                heat_indoor_entry_c=s.heat_indoor_entry_c,
                heat_indoor_exit_c=s.heat_indoor_exit_c,
                heat_outdoor_temp_c=s.heat_outdoor_temp_c,
                heat_indoor_temp_c=s.heat_indoor_temp_c,
                contact_sensor_configured=s.contact_sensor_configured,
                contact_sensor_count=s.contact_sensor_count,
                contact_open_count=s.contact_open_count,
                contact_status=s.contact_status_value,
                contact_is_stale=s.contact_is_stale,
                night_contact_blocked=s.night_contact_blocked,
                catch_up_pending=s.night_contact_catch_up_pending,
                catch_up_done=s.night_contact_catch_up_done,
                night_vent_active=s.night_vent_active,
                night_contact_state_label=s.night_contact_state_label,
                deterministic_baseline_target_ha=_lt_baseline_ha,
                deterministic_baseline_decided_by=s.baseline_decided_by,
                baseline_to_final_delta_ha=_lt_delta_ha,
                adaptive_strength=s.adapt_strength,
                adaptive_applied=s.any_pos_adapted,
                thermal_attribution_source=resolve_thermal_attribution_source(
                    # A config entry is one zone and indoor sensors are configured
                    # per entry, so a readable indoor value is zone-scoped.
                    has_indoor_temperature=indoor_temperature is not None,
                    zone_indoor_temp_available=indoor_temperature is not None,
                ),
                min_interval_bypassed=s.min_interval_bypassed,
                measured_solar_may_be_locally_shaded=s.measured_solar_may_be_locally_shaded,
                comfort_hold_last_dispatch_age_min=s.comfort_hold_last_dispatch_age_min,
                comfort_hold_remaining_min=s.comfort_hold_remaining_min,
                comfort_hold_last_decided_by=s.comfort_hold_last_decided_by,
                comfort_hold_last_target_ha=s.comfort_hold_last_target_ha,
                comfort_hold_pending_fallback_open_release_count=(
                    s.comfort_hold_pending_fallback_open_release_count
                ),
                comfort_hold_fallback_release_allowed=s.comfort_hold_fallback_release_allowed,
                manual_override_active=s.is_override_active,
                manual_override_scope=s.manual_override_scope,
                manual_override_expires_at=s.manual_override_expires_at,
                manual_override_remaining_min=s.manual_override_remaining_min,
                manual_override_release_reason=s.manual_override_release_reason,
                manual_override_position=(
                    to_ha_position(
                        s.manual_override_position_internal,
                        invert=s.exec_cap.invert_position,
                    )
                    if s.manual_override_position_internal is not None
                    and s.exec_cap is not None
                    else None
                ),
                manual_override_release_strategy=s.manual_override_release_strategy,
                manual_override_started_at=s.manual_override_started_at,
                behavior_mode_recovery_open=s.behavior_mode_recovery_open,
                selected_solar_source=s.selected_solar_source,
                solar_source_quality=s.solar_source_quality,
                measured_solar_wm2=s.measured_solar_wm2,
                estimated_solar_wm2=s.estimated_solar_wm2,
                solar_cloud_applied=s.solar_cloud_applied,
                solar_fallback_reason=s.solar_fallback_reason,
            )

            # --- P2 Decision Provenance: build dispatch provenance + record ---
            # Fully additive and guarded — never affects the cycle on failure.
            try:
                _dp_attempted = _exec_plan_result is not None and (
                    _exec_plan_result.any_sent or _exec_plan_result.any_failed
                )
                _dp_status = (
                    _last_exec_result.status.value if _last_exec_result is not None else None
                )
                # P3 movement: a CommandFilter block / not-attempted is NOT a command;
                # a successful service call counts as a successful command.
                self._movement_record_dispatch(
                    window_id,
                    attempted=bool(_dp_attempted),
                    success=bool(
                        _exec_plan_result is not None
                        and _exec_plan_result.any_sent
                        and not _exec_plan_result.any_failed
                    ),
                )
                _dispatch_prov = DispatchProvenance(
                    dispatch_allowed=(
                        _exec_filter_for_dispatch.allowed
                        if _exec_filter_for_dispatch is not None else None
                    ),
                    dispatch_filter_reason=(
                        _exec_filter_for_dispatch.blocked_reason
                        if _exec_filter_for_dispatch is not None else None
                    ) or _dispatch_suppressed_reason,
                    dispatch_attempted=bool(_dp_attempted),
                    dispatch_succeeded=(
                        bool(_exec_plan_result.any_sent and not _exec_plan_result.any_failed)
                        if _exec_plan_result is not None else None
                    ),
                    dispatch_status=_dp_status,
                    dispatch_error_category=(
                        _last_exec_result.error if _last_exec_result is not None else None
                    ),
                    requested_target_ha=(
                        _exec_filter_for_dispatch.target_position_ha
                        if _exec_filter_for_dispatch is not None else None
                    ),
                    transport_inversion_applied=(
                        s.exec_cap.invert_position if s.exec_cap is not None else False
                    ),
                )
                self._maybe_record_provenance(
                    window_id,
                    s,
                    harmonized_target_ha=harm.final_target_position_ha,
                    harmonized=harm.harmonized,
                    dispatch=_dispatch_prov,
                    now=now,
                )
                # P11: read-only ephemeral decision + dispatch trace (never
                # persisted, bounded).  Pure observation — control is unaffected.
                _disp_ctx = self._dispatch_context(
                    s, throttled=_dispatch_throttled,
                    planned_ms=_planned_global_wait_ms, actual_ms=_actual_global_wait_ms,
                    started_mono=_global_wait_started_mono,
                    slot_granted_mono=_global_slot_granted_mono,
                    timing_status=_global_timing_recording_status,
                    exec_result=_last_exec_result)
                try:
                    self._record_decision_trace(
                        window_id, s, harm, _dispatch_prov, _last_exec_result, now,
                        disp_ctx=_disp_ctx)
                except Exception:
                    _LOGGER.debug("Diagnostics: decision-trace capture skipped (non-fatal)")
                try:
                    self._record_support_event(
                        window_id, s, _dispatch_prov, now,
                        last_exec_result=_last_exec_result, disp_ctx=_disp_ctx)
                except Exception:
                    _LOGGER.debug("Diagnostics: support event capture skipped (non-fatal)")
                try:
                    self._update_daily_research_bucket(window_id, s, _dispatch_prov, now)
                except Exception:
                    _LOGGER.debug("Diagnostics: daily bucket update skipped (non-fatal)")
                try:
                    self._record_dispatch_trace(
                        window_id, s, harm, _dispatch_prov, _last_exec_result, now,
                        disp_ctx=_disp_ctx)
                except Exception:
                    _LOGGER.debug("Diagnostics: dispatch-trace capture skipped (non-fatal)")
                # P7: confirm or abort experiment activation from the real
                # dispatch result this cycle (command blocked/failed → not
                # activated).  Reliable feedback gates the confirmation class.
                try:
                    self._experiment_confirm_dispatch(
                        window_id,
                        dispatch_succeeded=bool(
                            _exec_plan_result is not None
                            and _exec_plan_result.any_sent
                            and not _exec_plan_result.any_failed
                        ),
                        has_reliable_feedback=(
                            s.exec_cap.has_reliable_position_feedback
                            if s.exec_cap is not None else False
                        ),
                        now=now,
                    )
                except Exception:
                    _LOGGER.warning(
                        "SmartShading: experiment dispatch-confirm failed for %s (non-fatal)",
                        window_id,
                    )
                # P5: record per-window event facts for the open zone observation.
                if s.obs_enabled and s.window.zone_id in self._thermal_open:
                    _obs_pos = (
                        s.exec_snapshot.assumed_position_internal
                        if s.exec_snapshot is not None and s.exec_snapshot.assumed_position_internal is not None
                        else (s.exec_snapshot.current_position_internal if s.exec_snapshot is not None else None)
                    )
                    self._thermal_record_window_facts(
                        s.window.zone_id, window_id,
                        command_status=(_dp_status.lower() if _dp_status else "none"),
                        harmonized=harm.harmonized,
                        has_reliable_feedback=(
                            s.exec_cap.has_reliable_position_feedback if s.exec_cap is not None else False
                        ),
                        active_control=s.active_control_enabled,
                        observed_position_internal=_obs_pos,
                        target_internal=s.exec_target_internal,
                    )
            except Exception:
                _LOGGER.warning(
                    "SmartShading: provenance recording failed for %s (non-fatal)", window_id
                )

        # Startup Grace Period (9G5): decrement at the end of the cycle so that
        # STARTUP_GRACE_CYCLES cycles are fully suppressed before dispatch is
        # allowed.  Decrementing here (after dispatch) rather than at the top of
        # the function ensures the count matches the number of suppressed cycles:
        # with STARTUP_GRACE_CYCLES=1, cycle 1 is suppressed and cycle 2 is
        # the first that can dispatch.
        if self._startup_cycles_remaining > 0:
            self._startup_cycles_remaining -= 1

        # Time-based periodic persistence save.
        # Saves when _learning_dirty (important event this cycle: override / outcome)
        # OR when at least PERSISTENCE_INTERVAL_MINUTES have elapsed since the last save.
        # async_save catches all exceptions internally; the coordinator is never blocked.
        _elapsed_since_save = (
            (now - self._persistence_last_save_at).total_seconds() / 60
            if self._persistence_last_save_at is not None
            else float("inf")
        )
        _should_persist = (
            self._learning_dirty
            or _elapsed_since_save >= PERSISTENCE_INTERVAL_MINUTES
        )
        if _should_persist:
            await self._save_learning_snapshot(now)

        self._settle_sent_commands(execution_diagnostics)
        return SmartShadingData(
            window_results=window_results,
            adaptive_profiles=dict(self._adaptive_profiles),
            adaptation_traces=dict(self._adaptation_traces),
            execution_diagnostics=execution_diagnostics,
            updated_at=now,
        )

    def _run_learning_pipeline(
        self,
        *,
        window_id: str,
        current_situation: SituationRecord,
        decided_by: str | None,
    ) -> AdaptiveProfile:
        """Run the full Learning Pipeline for *window_id* and return an AdaptiveProfile.

        Steps:
          1. SimilarityPipeline  — nearest-neighbour search in historical situations
          2. ConfidenceEngine    — data-richness and neighbourhood-quality gate
          3. OverrideLearning    — override pattern signal (inactive: no outcome yet)
          4. SolarImpactLearning — thermal solar signal from completed situations
          5. LearningSignalAggregator — weighted combination of all signals
          6. AdaptationLayer     — translate aggregate into AdaptiveProfile factors

        Tier safety:
          No evaluator threshold is read or written.  No Tier 1–5 component is
          touched.  The returned AdaptiveProfile is purely observational.

        Never raises — any exception produces _NEUTRAL_ADAPTIVE_PROFILE.
        """
        try:
            transitions = self._learning_store.get_transitions(window_id)
            outcomes    = self._learning_store.get_outcomes(window_id)

            resolved       = [o for o in outcomes if o.outcome_score is not None]
            total_resolved = len(resolved)
            global_override_rate: float | None = (
                sum(1 for o in resolved if o.override_occurred) / total_resolved
                if total_resolved > 0 else None
            )

            similarity_result = compute_similarity_result(
                window_id=window_id,
                current=current_situation,
                transitions=transitions,
                outcomes=outcomes,
            )
            confidence_result = compute_confidence(ConfidenceInput(
                result=similarity_result,
                total_resolved_outcomes=total_resolved,
            ))
            # override_signal_strength is None because the current situation has
            # no resolved outcome yet — the signal-strength gate will not pass,
            # producing learning_level=NONE.  This is the correct honest state.
            override_result = compute_override_learning(OverrideLearningInput(
                similarity_result=similarity_result,
                confidence_result=confidence_result,
                override_signal_strength=None,
                global_override_rate=global_override_rate,
                decided_by=decided_by,
            ))
            situations   = build_situations(transitions, outcomes)
            solar_result = compute_solar_impact(SolarImpactInput(
                situations=situations,
                confidence_result=confidence_result,
            ))
            aggregate_result = aggregate_learning_signals(LearningAggregateInput(
                similarity_result=similarity_result,
                confidence_result=confidence_result,
                override_result=override_result,
                solar_result=solar_result,
            ))
            return compute_adaptive_profile(AdaptationInput(
                aggregate_result=aggregate_result,
                solar_result=solar_result,
            ))
        except Exception:
            _LOGGER.warning(
                "SmartShading: Learning Pipeline failed for %s — neutral profile used", window_id
            )
            return _NEUTRAL_ADAPTIVE_PROFILE

    # ------------------------------------------------------------------
    # P2 Decision Provenance helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # P3 Movement counters (deterministic; no estimates)
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_movement_cause(state: ShadingState) -> str:
        if state in SAFETY_SHADING_STATES:  # T8: includes RAIN_SAFE
            return MOVE_CAUSE_SAFETY
        if state is ShadingState.NIGHT_CLOSED:
            return MOVE_CAUSE_LIFECYCLE
        if state is ShadingState.ABSENCE_CLOSED:
            return MOVE_CAUSE_ABSENCE
        if state is ShadingState.MANUAL_OVERRIDE:
            return MOVE_CAUSE_MANUAL
        return MOVE_CAUSE_COMFORT

    def _movement_reset(self, window_id: str, target_ha: int | None) -> None:
        """Start a fresh movement accumulator for a new observation window."""
        self._movement_acc[window_id] = {
            "decision_target_ha": target_ha,
            "command_attempt_count": 0,
            "successful_command_count": 0,
            "comfort_state_transition_count": 0,
            "excluded_transition_count": 0,
            "material_target_change_count": 0,
        }

    def _record_decision_trace(self, window_id, s, harm, dispatch_prov, exec_result,
                               now, *, disp_ctx=None) -> None:
        """P11: bounded, ephemeral, read-only decision trace at the real decision
        path.  Captures the resolved decision, an HONEST candidate trace (winner +
        baseline recorded; everything else not_recorded — never reconstructed), the
        authority map (actual runtime influence), the full target chain and the
        no-dispatch reason.  Never re-runs an evaluator; never affects control."""
        decision_id = getattr(s, "decision_id", None)
        if decision_id is None:
            return  # only material decisions (P2 materiality gates decision_id)
        window = getattr(s, "window", None)
        zone_id = getattr(window, "zone_id", None) or "unknown"
        filt = getattr(s, "exec_filter_result", None)

        def _sv(state):
            return getattr(state, "value", None) if state is not None else None

        decided_by = getattr(s, "tier_decided_by", None) or getattr(s, "baseline_decided_by", None)
        resolved_target = filt.target_position_ha if filt is not None else None
        # --- honest candidate trace: winner + baseline recorded; rest not_recorded ---
        winner = {
            "candidate_type": "winner", "recording_status": "recorded",
            "was_selected": True, "decided_by": decided_by,
            "proposed_state": _sv(getattr(s, "new_state", None)),
            "proposed_position_ha": resolved_target,
        }
        baseline = {
            "candidate_type": "baseline", "recording_status": "recorded",
            "was_selected": False,
            "decided_by": getattr(s, "baseline_decided_by", None),
            "proposed_state": _sv(getattr(s, "baseline_state", None)),
            "proposed_position_ha": getattr(s, "normal_cfg_ha_for_prov", None),
        }
        # T21 Phase D2: no longer append a fixed 9-entry "not_recorded" filler
        # for candidate categories that were never actually evaluated for
        # this decision — evaluators don't retain rejected candidate values
        # today, so those 9 entries always carried zero information beyond
        # "this category exists". The honest candidate trace is winner +
        # baseline only, matching what is genuinely recorded.
        # --- authority map: actual runtime influence only ---
        pos_applied = window_id in self._cycle_adoption_applied
        cf_blocked = bool(filt is not None and not filt.allowed)
        authorities = {
            "safety_authority": {"active": bool(getattr(s, "is_safety", False)),
                                 "applied": bool(getattr(s, "is_safety", False)),
                                 "source_type": "safety"},
            "manual_override_authority": {
                "active": bool(getattr(s, "manual_override_active_at_decision", False)
                               or getattr(s, "is_override_active", False)),
                "source_type": "manual_override"},
            "lifecycle_authority": {
                "active": getattr(s, "lifecycle_state_value", "day") != "day",
                "source_type": "lifecycle",
                # B3-010: effective morning position, its weekday/weekend/
                # same_every_day source, the resolved+clamped trigger time,
                # the active-month check result, and (when Morning competed
                # but did not win) which decider won instead. None fields
                # mean MorningEvaluator did not produce a candidate this
                # cycle for this window (see _WindowComputeState field
                # comments above for the exact gating condition).
                "morning_effective_position_ha": getattr(s, "morning_effective_position_ha", None),
                "morning_schedule_source": getattr(s, "morning_schedule_source", None),
                "morning_month_active": getattr(s, "morning_month_active", None),
                "morning_effective_trigger_time": getattr(s, "morning_effective_trigger_time", None),
                "morning_superseded_by": getattr(s, "morning_superseded_by", None)},
            "behavior_mode_authority": {
                "source_type": str(getattr(window, "behavior_mode", None))},
            "absence_authority": {
                "active": bool(getattr(s, "absence_active_at_decision", False)),
                "source_type": "absence"},
            "solar_authority": {"active": bool(getattr(s, "in_solar_sector", True)),
                                "source_type": "solar"},
            "position_learning_authority": {"applied": pos_applied,
                                            "source_type": "position_learning"},
            "harmonization_authority": {
                "applied": bool(getattr(harm, "harmonized", False)),
                "source_type": "harmonization"},
            "state_guard_authority": {"recording_status": "not_recorded"},
            "command_filter_authority": {
                "blocked": cf_blocked,
                "reason_code": (filt.blocked_reason if filt is not None else None),
                "source_type": "command_filter"},
            "dispatch_authority": {
                "applied": bool(dispatch_prov.dispatch_succeeded),
                "blocked": dispatch_prov.dispatch_allowed is False,
                "reason_code": dispatch_prov.dispatch_filter_reason,
                "source_type": "dispatch"},
        }
        # --- no-dispatch reason (follows the real gate/filter order) ---
        command_sent = bool(dispatch_prov.dispatch_succeeded)
        contributing: list = []
        primary = None
        if not command_sent:
            primary = _no_dispatch_reason(s, dispatch_prov, exec_result)
            _filter_reason = dispatch_prov.dispatch_filter_reason
            if (_filter_reason and _filter_reason != primary
                    and not (primary == "startup_grace"
                             and _filter_reason == "startup_grace_active")):
                contributing.append(_filter_reason)
        # F31a: real post-throttle dispatch timestamp, distinct from the
        # shared per-cycle decision_timestamp_utc above. None when nothing
        # was actually dispatched this cycle (blocked/no-op).
        _real_sent_at = getattr(exec_result, "sent_at_utc", None) if command_sent else None
        rec = {
            "decision_id": decision_id,
            "window_id": window_id,
            "decision_timestamp_utc": now.isoformat() if now is not None else None,
            "dispatch_sent_at_utc": _real_sent_at.isoformat() if _real_sent_at is not None else None,
            "baseline_state": _sv(getattr(s, "baseline_state", None)),
            "resolved_state": _sv(getattr(s, "new_state", None)),
            "decided_by": decided_by,
            "config_generation": getattr(s, "config_generation", 0),
            "adapt_confidence_level": getattr(s, "adapt_confidence_level", None),
            "candidates": [winner, baseline],
            "authorities": authorities,
            "target_chain": {
                "recommendation_position_ha": getattr(s, "normal_cfg_ha_for_prov", None),
                "resolved_target_position_ha": resolved_target,
                "pre_command_filter_target_ha": resolved_target,
                "post_harmonization_target_ha": getattr(harm, "final_target_position_ha", None),
                "intended_payload_position_ha": (
                    dispatch_prov.requested_target_ha if command_sent else None),
                # ACTUAL payload from the real ExecutionResult (== the async_call
                # value); None when nothing was actually sent.
                "actual_payload_position_ha": (
                    getattr(exec_result, "target_position_ha", None) if command_sent else None),
                "final_dispatched_target_ha": (
                    getattr(exec_result, "target_position_ha", None) if command_sent else None),
                "target_tilt_ha": getattr(s, "target_tilt_ha", None),
            },
            "no_dispatch": {
                "recommendation_exists": getattr(s, "normal_cfg_ha_for_prov", None) is not None,
                "command_sent": command_sent,
                "primary_reason": primary,
                "contributing_reasons": contributing,
            },
            "dispatch_context": disp_ctx if isinstance(disp_ctx, dict) else {},
        }
        ring = self._decision_trace.setdefault(
            zone_id, deque(maxlen=DECISION_TRACE_MAX_RECORDS_PER_ZONE))
        ring.append(rec)

    def decision_trace_snapshot(self) -> dict:
        """Read-only snapshot of the ephemeral decision trace (RAM only, bounded).
        Raw ids present here; the export layer pseudonymizes them."""
        return {zid: {"records": list(ring), "count": len(ring)}
                for zid, ring in self._decision_trace.items()}

    def _record_support_event(
        self, window_id: str, s, dispatch_prov, now, *,
        last_exec_result=None, disp_ctx=None,
    ) -> None:
        """P4c: record a compact critical support event into the persisted history."""
        filt = getattr(s, "exec_filter_result", None)
        command_sent = bool(getattr(dispatch_prov, "dispatch_succeeded", False))
        # v1.1.1: when a command was actually sent, report the state that was
        # acted on (tier_decided_state) rather than new_state, which may still
        # be held at a PRIOR state by StateGuard.is_locked() for hysteresis
        # bookkeeping even though the dispatch itself proceeded under the
        # separate minimum_action_interval check — avoids a trace showing a
        # stale shading_state (e.g. "strong_shade") next to the freshly
        # dispatched target_ha (e.g. 100 = fully open).
        state = getattr(
            getattr(s, "tier_decided_state", None) if command_sent else getattr(s, "new_state", None),
            "value", None,
        )
        decided_by = (getattr(s, "tier_decided_by", None)
                      or getattr(s, "baseline_decided_by", None))

        primary = None if command_sent else _no_dispatch_reason(
            s, dispatch_prov, last_exec_result)

        ps = primary or ""
        if command_sent:
            evt_type = "dispatch_sent"
        elif ps == "active_control_off":
            evt_type = "recommendation_only"
        elif state in ("storm_safe", "wind_safe", "rain_safe"):
            evt_type = "safety"
        elif state == "manual_override":
            evt_type = "manual_override"
        elif ps == "behavior_mode_hold":
            evt_type = "behavior_hold"
        elif ps == "presence_uncertain":
            evt_type = "presence_hold"
        elif ps == "guard_action_interval":
            evt_type = "min_interval"
        elif ps == "startup_grace":
            evt_type = "startup_grace"
        elif decided_by and "Night" in decided_by:
            evt_type = "night_transition"
        elif decided_by and "Absence" in decided_by:
            evt_type = "absence"
        elif ps:
            evt_type = "command_blocked"
        else:
            evt_type = "no_change"

        _CRITICAL_SE = frozenset({
            "dispatch_sent", "dispatch_failed", "command_blocked", "recommendation_only",
            "safety", "manual_override", "absence", "night_transition", "presence_hold",
            "behavior_hold", "min_interval", "startup_grace",
        })
        if evt_type not in _CRITICAL_SE:
            return

        # F31a fix: the real decided/held target (CommandFilterResult is
        # populated identically on every return path — allowed or blocked)
        # is available regardless of command_sent. Previously this fell
        # back to normal_cfg_ha_for_prov (a static configured baseline,
        # unrelated to the actual target) whenever the command was blocked
        # — e.g. by manual_override or comfort_position_hold — which made
        # blocked/manual_override timeline events show a misleading target.
        target_ha = getattr(filt, "target_position_ha", None) if filt is not None else None

        # F31a: real post-throttle dispatch timestamp, distinct from the
        # shared per-cycle "ts" below. None when nothing was actually
        # dispatched this cycle.
        _real_sent_at = (
            getattr(last_exec_result, "sent_at_utc", None) if command_sent else None
        )
        _ctx = disp_ctx if isinstance(disp_ctx, dict) else {}

        self._support_critical_events.append({
            "ts": now.isoformat(),
            "window_id": window_id,
            "event_type": evt_type,
            "decided_by": decided_by,
            "resolved_state": state,
            "target_ha": target_ha,
            "reason": primary,
            "is_recommendation_only": (evt_type == "recommendation_only"),
            "dispatch_sent_at_utc": (
                _real_sent_at.isoformat() if _real_sent_at is not None else None
            ),
            "global_wait_required": _ctx.get("global_wait_required"),
            "planned_global_interval_wait_ms": _ctx.get("planned_global_interval_wait_ms"),
            "actual_global_interval_wait_ms": _ctx.get("actual_global_interval_wait_ms"),
            "global_wait_overrun_ms": _ctx.get("global_wait_overrun_ms"),
            "required_global_interval_ms": _ctx.get("required_global_interval_ms"),
            # Completion outcome of the intermediate-position wait.
            "completion_method": _ctx.get("completion_method"),
            "completion_wait_s": _ctx.get("completion_wait_s"),
            "completion_timed_out": _ctx.get("completion_timed_out"),
            "completion_expected_s": _ctx.get("completion_expected_s"),
            "completion_movement_observed": _ctx.get("completion_movement_observed"),
            "completion_travel_time_source": _ctx.get("completion_travel_time_source"),
            "completion_settle_s": _ctx.get("completion_settle_s"),
            "completion_downgraded": _ctx.get("completion_downgraded"),
            "completion_status": _ctx.get("completion_status"),
            "completion_cancel_reason": _ctx.get("completion_cancel_reason"),
            "admission_priority": _ctx.get("admission_priority"),
            "admission_wait_ms": _ctx.get("admission_wait_ms"),
            "admission_overtaken": _ctx.get("admission_overtaken"),
        })
        if len(self._support_critical_events) > 500:
            self._support_critical_events = self._support_critical_events[-500:]

    def _update_daily_research_bucket(self, window_id: str, s, dispatch_prov, now) -> None:
        """P4c: increment today's daily research accumulation bucket."""
        date_key = now.strftime("%Y-%m-%d")
        bucket = self._research_daily_buckets.setdefault(date_key, {
            "decisions": 0, "dispatched": 0, "recommendation_only": 0,
            "safety": 0, "absence": 0, "night": 0,
            "behavior_hold": 0, "presence_hold": 0, "command_blocked": 0, "adapted": 0,
        })
        command_sent = bool(getattr(dispatch_prov, "dispatch_succeeded", False))
        state = getattr(getattr(s, "new_state", None), "value", None)
        decided_by = (getattr(s, "tier_decided_by", None)
                      or getattr(s, "baseline_decided_by", None) or "")

        primary = None if command_sent else _no_dispatch_reason(s, dispatch_prov)

        bucket["decisions"] = bucket.get("decisions", 0) + 1
        if command_sent:
            bucket["dispatched"] = bucket.get("dispatched", 0) + 1
        if primary == "active_control_off":
            bucket["recommendation_only"] = bucket.get("recommendation_only", 0) + 1
        if state in ("storm_safe", "wind_safe", "rain_safe"):
            bucket["safety"] = bucket.get("safety", 0) + 1
        if "Absence" in decided_by:
            bucket["absence"] = bucket.get("absence", 0) + 1
        if "Night" in decided_by:
            bucket["night"] = bucket.get("night", 0) + 1
        if primary == "behavior_mode_hold":
            bucket["behavior_hold"] = bucket.get("behavior_hold", 0) + 1
        if primary == "presence_uncertain":
            bucket["presence_hold"] = bucket.get("presence_hold", 0) + 1
        if (primary is not None
                and primary not in ("active_control_off", "dispatch_not_required",
                                    "same_position", "same_position_no_change", "startup_grace")
                and not command_sent):
            bucket["command_blocked"] = bucket.get("command_blocked", 0) + 1
        if window_id in getattr(self, "_cycle_adoption_applied", set()):
            bucket["adapted"] = bucket.get("adapted", 0) + 1

        if len(self._research_daily_buckets) > 365:
            oldest = sorted(self._research_daily_buckets)[0]
            del self._research_daily_buckets[oldest]

    def _subscribe_cover_state_changes(self, entity_id: str, on_change):
        """State-change feed of one cover for a completion wait (DT-1): the wait is woken
        by every change and keeps the evidence of real travel.  Returns the remover; the
        wait calls it when it ends, so nothing outlives it."""
        return async_track_state_change_event(self.hass, entity_id, callback(on_change))

    def _completion_abort_check(
        self, dispatch_gen: int, is_safety: bool, *,
        window_id: str | None = None, cover_id: str | None = None,
    ):
        """Abort verdict for a completion wait (see wait_for_travel_completion).

        Unload always ends the wait.  A superseded generation ends a NORMAL
        wait only -- Safety is exempt from generation cancellation.  A cover
        that is no longer ours to command (ownership changed) ends it too."""
        def _check():
            if self._unloading:
                return (CompletionStatus.UNLOADED, "unloading")
            if not is_safety and self._dispatch_generation != dispatch_gen:
                return (CompletionStatus.STALE, "generation_superseded")
            if (
                window_id is not None and cover_id is not None
                and not self._ownership_allows(window_id, cover_id, is_safety)
            ):
                return (CompletionStatus.CANCELLED, "cover_ownership")
            return None
        return _check

    async def _preempt_active_comfort_plan(self, *, keep_slot: bool = False) -> int:
        """T22 Phase 5b/5c: bump the shared generation counter and signal +
        await any still-active comfort DispatchPlanExecutor task, WITHOUT
        starting a new one. Returns the freshly-bumped generation value.

        This is steps 1-3 of the original Phase 5b
        `_run_comfort_dispatch_for_cycle()` sequence, extracted so T22
        Phase 5c can invoke JUST the invalidate-and-wait-for-previous part
        on a cycle that carries an executable safety intent — without also
        building and running THIS cycle's own new comfort plan (which
        would otherwise itself block this same cycle's Pass-2 loop, and
        therefore its own safety dispatch, until fully finished). See
        _async_update_data()'s call site for the safety-precedence check
        that decides which of the two (this method alone, vs. the full
        _run_comfort_dispatch_for_cycle()) a given cycle uses.

        Because every genuinely long-running executor wait (completion,
        FULL_OPEN pacing, INTERMEDIATE post-completion pause) is already
        raced against the SAME cancellation Event (T22 Phase 3's
        `_race_against_cancellation`), awaiting the previous task here
        resolves quickly — bounded by whatever single in-flight port call
        (a dispatch_item HA-service call, or a quick validate_item check)
        is currently running, never by the full remaining plan duration.
        This is what satisfies "Safety must not wait on a completion wait,
        pacing, or pause" without needing a separate, harder cancellation
        mechanism.

        Idempotent: calling this repeatedly (e.g. two safety cycles in
        quick succession) is always safe — a None/already-done previous
        task or cancellation is simply a no-op past the bump.
        """
        # Step 1: this cycle becomes authoritative immediately.
        self._dispatch_generation += 1
        this_dispatch_gen = self._dispatch_generation

        # A normal package of this zone that is still WAITING for its turn is
        # replaced, never revived: its waiter ends here.  When a new comfort plan
        # follows (``keep_slot``) it takes over the waiting package's place in
        # the queue; otherwise nothing is kept.  A package that is already ACTIVE
        # is not touched here -- its holder winds down through the cancellation
        # below and the replacement registers anew at the tail.
        _packages = self._serial_dispatch.packages
        if keep_slot:
            _packages.retain_slot(self.config_entry.entry_id, self)
        else:
            _packages.withdraw(self.config_entry.entry_id, self)

        # Steps 2-3: signal and await any still-active previous plan.
        prev_cancellation = self._active_dispatch_cancellation
        if prev_cancellation is not None:
            prev_cancellation.set()
        prev_task = self._active_comfort_dispatch_task
        if prev_task is not None and not prev_task.done():
            try:
                await prev_task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug(
                    "SmartShading: previous comfort dispatch task raised "
                    "while winding down for a new cycle",
                    exc_info=True,
                )
        return this_dispatch_gen

    async def _run_comfort_dispatch_for_cycle(
        self, ordered_window_states, harmonization, now,
        zone_order, window_order_in_zone,
    ) -> dict:
        """T22 Phase 5b: concurrent-cycle guard for comfort dispatch.

        Guarantees at most one active comfort DispatchPlanExecutor run per
        coordinator, even when a NEW `_async_update_data()` cycle (a
        separate task — presence/contact/lifecycle-boundary event, or the
        periodic timer) starts while a PREVIOUS cycle's comfort plan is
        still mid-flight (e.g. waiting on a completion wait or FULL_OPEN
        pacing sleep). Safety is entirely unaffected — it never goes
        through this method (see _predispatch_sequential_plan's own
        docstring: safety keeps its unmodified fastlane path).

        T22 Phase 5c: a cycle that itself carries an executable safety
        intent does not call this method at all — see
        _preempt_active_comfort_plan() and this method's call site in
        _async_update_data().

        Sequence, matching the required flow exactly:
          1-3. Delegates to _preempt_active_comfort_plan() (generation
             bump + signal + await any previous plan).
          4. Only then create the new cancellation Event + task for THIS
             cycle's own plan, register it as the active one, run it, and
             clear the registration afterward (identity-guarded, so a
             still-newer cycle that raced ahead is never clobbered — same
             pattern _predispatch_sequential_plan already used for
             self._active_dispatch_cancellation before Phase 5b moved that
             ownership here).

        Reuses self._dispatch_generation — the SAME counter the Safety
        fast lane reads via its own `_this_dispatch_gen` snapshot (captured
        once, earlier, at the top of Pass-2) — no second generation counter.
        Safety is exempt from all generation checks.
        """
        this_dispatch_gen = await self._preempt_active_comfort_plan(keep_slot=True)

        # Step 4: this cycle's own plan.
        cancellation = asyncio.Event()
        self._active_dispatch_cancellation = cancellation
        # A2: coordinator-local cancellation alone cannot end this plan when a
        # Safety request of ANOTHER zone enters the shared admission.  The
        # plan therefore also listens to the integration-wide safety epoch.
        plan_signal = AnyOfSignals(
            local=cancellation,
            safety=self._serial_dispatch.safety_epoch_signal(),
        )

        async def _run():
            return await self._predispatch_sequential_plan(
                ordered_window_states, harmonization, now, this_dispatch_gen,
                zone_order, window_order_in_zone, plan_signal,
            )

        task = asyncio.ensure_future(_run())
        self._active_comfort_dispatch_task = task
        try:
            return await task
        finally:
            # A kept queue position that no package claimed is forgotten here.
            self._serial_dispatch.packages.drop_slot(self.config_entry.entry_id, self)
            if self._active_comfort_dispatch_task is task:
                self._active_comfort_dispatch_task = None
            if self._active_dispatch_cancellation is cancellation:
                self._active_dispatch_cancellation = None
            if plan_signal.fired == "safety" and not self._unloading:
                # The plan was ended by another zone's Safety: it is not
                # replayed; a fresh evaluation is requested instead.
                self._create_tracked_background_task(
                    self.config_entry, self.async_request_refresh(),
                    "smartshading_safety_yield_refresh",
                )

    async def _predispatch_sequential_plan(
        self, ordered_window_states, harmonization, now, this_dispatch_gen,
        zone_order, window_order_in_zone, cancellation,
    ) -> dict:
        """Comfort dispatch for one cycle, via the isolated DispatchPlanExecutor
        (cover_control/dispatch_plan_executor.py) -- the ONE comfort dispatch
        path.

        Runs BEFORE the main per-window Pass-2 loop as one self-contained
        pre-pass and produces a (window_id, cover_entity_id)-keyed lookup the
        main loop consumes instead of dispatching again.

        Fixed rule (not configurable): 0/100 % covers start 2.0 s apart without
        waiting for the end of travel; intermediate positions (1-99 %) move one
        cover at a time per synchronized group -- the next cover starts only
        after a trustworthy completion plus a fixed 2.0 s settle; a timeout is
        never a success and the rest of the group does not start.

        Safety intents are excluded from the DispatchPlan entirely -- they
        dispatch through the main loop's own Safety fast lane (a normal plan
        never contains a safety item).

        Lock ownership: the injected dispatch port acquires the global
        admission ONLY around the actual `dispatch_cover_intent()` call, never
        across the completion wait or the settle pause.

        `validate_item` performs live revalidation (CommandFilter against a
        freshly re-fetched snapshot, manual override, comfort/night holds,
        same-position, already-moving) -- see _validate_item_port.

        `cancellation` is owned by the CALLER (_run_comfort_dispatch_for_cycle):
        a new cycle sets it to wind this plan down before starting its own.
        """
        plan_items = []
        # Per-item side channels, keyed by cover_entity_id (unique within one
        # plan — Phase 2's build_dispatch_plan() rejects true duplicates):
        # the executor only needs a minimal DispatchOutcome/CompletionOutcome,
        # but the surrounding per-window loop needs the FULL ExecutionResult
        # (and throttle-timing) for its unchanged diagnostics/learning code.
        intent_by_entity: dict[str, tuple] = {}
        exec_result_by_entity: dict[str, object] = {}
        throttle_by_entity: dict[str, dict] = {}
        # (capability, snapshot) of the cover a command is about: filled when the
        # plan is built, refreshed by the live validation right before the send.
        cover_state_by_entity: dict[str, tuple] = {}

        def _released(s, cover_id):
            return (
                s.absence_release
                and _normalize_cover_id(cover_id) in self._absence_release_covers)

        def _called_back(s, intent):
            """Still on its absence move when somebody comes home: not at any target yet."""
            return _released(s, intent.cover_entity_id) and self._heads_elsewhere(
                intent.cover_entity_id, intent.target_position_internal)

        for window_id, s in ordered_window_states:
            harm = harmonization[window_id]
            exec_filter_for_dispatch = _harmonized_filter_for_dispatch(
                s.exec_filter_result, harm, s.exec_cap,
            )
            if not (
                s.exec_entity_id is not None and s.exec_cap is not None
                and s.exec_snapshot is not None and exec_filter_for_dispatch is not None
            ):
                continue
            exec_plan = build_execution_plan(
                window_id=window_id,
                cover_entity_ids=self._dispatchable_cover_ids(s.window, s.is_safety),
                filter_result=exec_filter_for_dispatch,
                decided_by=s.tier_decided_by or "unknown",
                now=now,
            )
            zone_idx = zone_order.get(s.window.zone_id, len(zone_order))
            window_idx = window_order_in_zone.get(window_id, 0)
            for cover_ordinal, intent in enumerate(exec_plan.intents):
                if intent.is_safety:
                    continue  # safety keeps its own unmodified fastlane
                if not intent.allowed:
                    continue  # main loop builds the BLOCKED result itself
                if self._startup_cycles_remaining > 0:
                    continue  # main loop builds the NOT_ATTEMPTED result itself
                # Classify by THIS cover's own position: the first cover of the
                # window says nothing about the others.
                _own_id, _own_cap, _own_snap = self._build_cover_entity_snapshot_for_window(
                    s.window, now, intent.cover_entity_id)
                if _own_snap is not None and _own_cap is not None:
                    cover_state_by_entity[intent.cover_entity_id] = (_own_cap, _own_snap)
                classification = classify_cover_intent(
                    intent,
                    current_position_ha=(
                        None if _called_back(s, intent)
                        else _own_snap.current_position_ha if _own_snap is not None
                        else (
                            s.exec_snapshot.current_position_ha
                            if s.exec_snapshot is not None else None)
                    ),
                )
                # An allowed intent whose cover is already at its target is still a
                # plan item (class NO_MOVEMENT): the executor reports it as skipped
                # and the main loop records why.  It is never sent from anywhere
                # else, so no normal command can bypass the package and the pacing.
                item = build_dispatch_plan_item(
                    zone_id=s.window.zone_id,
                    zone_index=zone_idx,
                    cover_index=window_idx * 1000 + cover_ordinal,
                    intent=intent,
                    classification=classification,
                    decision_ref=f"{window_id}:{self._cycle_counter}",
                    zone_generation=this_dispatch_gen,
                )
                plan_items.append(item)
                intent_by_entity[intent.cover_entity_id] = (window_id, s, intent)

        if not plan_items:
            return {}

        plan = build_cycle_dispatch_plan(
            entry_id=self.config_entry.entry_id,
            cycle_counter=self._cycle_counter,
            items=plan_items,
            trigger="coordinator_evaluation",
            created_at=now,
        )

        async def _dispatch_item_port(plan_item):
            window_id, s, intent = intent_by_entity[plan_item.cover_entity_id]

            async def _do_dispatch():
                async with self._serial_dispatch.admit(
                    safety=False, abort=cancellation,
                ) as _admission:
                    if _admission.aborted:
                        return build_not_attempted_result(intent, reason="safety_preempted")
                    # Preemption check before the service call: once Safety (or
                    # an ownership/generation change) cancels the plan, nothing
                    # further is sent from it.
                    if cancellation.is_set() or self._dispatch_generation != this_dispatch_gen:
                        return build_not_attempted_result(intent, reason="safety_preempted")
                    # Comfort pacing (2.0 s start pacing for 0/100 %, completion
                    # wait + 2.0 s settle for 1-99 %) is enforced by
                    # DispatchPlanExecutor itself, so the global minimum interval
                    # is not applied again here.  What this admission still does
                    # is serialise the actual service call against every other
                    # zone's and Safety's dispatch.
                    throttled = False
                    planned_ms = 0
                    actual_ms = 0.0
                    started_mono = None
                    slot_granted_mono = None
                    timing_status = "recorded"
                    if cancellation.is_set() or self._dispatch_generation != this_dispatch_gen:
                        return build_not_attempted_result(intent, reason="safety_preempted")
                    throttle_by_entity[plan_item.cover_entity_id] = {
                        "throttled": throttled, "planned_ms": planned_ms,
                        "actual_ms": actual_ms, "started_mono": started_mono,
                        "slot_granted_mono": slot_granted_mono,
                        "timing_status": timing_status,
                    }
                    if not self._ownership_allows(window_id, intent.cover_entity_id, False):
                        self._ownership_stats["commands_blocked"] += 1
                        return build_not_attempted_result(intent, reason="cover_ownership")
                    if self._unloading:
                        self._lifecycle_stats["dispatches_blocked_unloading"] += 1
                        return build_not_attempted_result(intent, reason="unloading")
                    dispatch_now = dt_util.utcnow()
                    result = await self._send_command(window_id, intent, dispatch_now)
                    if _admission.info is not None:
                        result = replace(
                            result,
                            admission_priority="normal",
                            admission_wait_ms=round(_admission.info.wait_ms, 1),
                            admission_overtaken=_admission.info.overtaken,
                        )
                    if result.status in (ExecutionStatus.SENT, ExecutionStatus.FAILED):
                        self._serial_dispatch.record_dispatch(dispatch_now)
                        if self._debug_logging_enabled:
                            _LOGGER.debug(
                                "SmartShading: dispatched cover=%s ha_pos=%s safety=%s",
                                intent.cover_entity_id, intent.target_position_ha,
                                intent.is_safety,
                            )
                        if result.status == ExecutionStatus.FAILED:
                            _LOGGER.warning(
                                "SmartShading: cover dispatch FAILED entity=%s "
                                "error=%s (%s)",
                                result.entity_id, result.error,
                                result.failure_exception_type,
                            )
                    return result

            result = await _do_dispatch()
            # B3-012: record the classification this item was actually
            # dispatched under (already final/revalidated by this point —
            # plan_item is the SAME item live-revalidated by
            # DispatchPlanExecutor immediately before dispatch_item was
            # called) — diagnostics only, never re-interpreted for control.
            # B3-013: zone/package diagnostics — same source (plan_item),
            # same "already final" guarantee, same diagnostics-only status.
            result = replace(
                result,
                dispatch_target_class=plan_item.target_class.value,
                dispatch_zone_id=plan_item.zone_id,
                dispatch_zone_index=plan_item.zone_index,
                dispatch_cover_index_in_package=plan_item.cover_index,
                dispatch_zone_generation=plan_item.zone_generation,
                dispatch_wait_type=(
                    "start_pacing"
                    if plan_item.target_class in (
                        DispatchTargetClass.FULL_OPEN, DispatchTargetClass.FULL_CLOSE,
                    )
                    else "completion_plus_pacing"
                ),
            )
            exec_result_by_entity[plan_item.cover_entity_id] = result
            _expected_s = None
            _cover_state = cover_state_by_entity.get(plan_item.cover_entity_id)
            if _cover_state is not None and plan_item.target_class is DispatchTargetClass.INTERMEDIATE:
                _cap, _snap = _cover_state
                _expected_s = min(MAX_TRAVEL_WAIT_S, estimate_travel_duration_s(
                    start_position_ha=_snap.current_position_ha,
                    target_position_ha=intent.target_position_ha,
                    travel_time_open_s=_cap.travel_time_open_s,
                    travel_time_close_s=_cap.travel_time_close_s,
                ))
            return DispatchOutcome(
                success=result.status in (ExecutionStatus.SENT,),
                error_type=(
                    result.failure_exception_type
                    if result.status is ExecutionStatus.FAILED else None
                ),
                attempted=result.status in (ExecutionStatus.SENT, ExecutionStatus.FAILED),
                expected_travel_s=_expected_s,
            )

        async def _wait_for_completion_port(plan_item, cancellation):
            window_id, s, intent = intent_by_entity[plan_item.cover_entity_id]
            prior = exec_result_by_entity.get(plan_item.cover_entity_id)
            # This port is only ever invoked by DispatchPlanExecutor for an
            # INTERMEDIATE item (FULL_OPEN/FULL_CLOSE never call it — see
            # _NO_COMPLETION_WAIT_CLASSES): the single fixed rule always
            # requires a real completion wait for those.
            if prior is None:
                return CompletionOutcome(status="completed")
            # THIS cover's capability and its state from right before the send --
            # not the first cover of the window.
            _cap, _snap = cover_state_by_entity.get(
                plan_item.cover_entity_id, (s.exec_cap, s.exec_snapshot))
            _downgraded = bool(
                _cap is not None and _cap.has_reliable_position_feedback
                and not self._feedback_trusted(intent.cover_entity_id, True)
            )
            completion = await wait_for_travel_completion(
                self.hass,
                entity_id=intent.cover_entity_id,
                target_position_ha=intent.target_position_ha,
                invert_position=(_cap.invert_position if _cap is not None else False),
                has_reliable_position_feedback=(
                    self._feedback_trusted(
                        intent.cover_entity_id, _cap.has_reliable_position_feedback)
                    if _cap is not None else False
                ),
                start_position_ha=(_snap.current_position_ha if _snap is not None else None),
                travel_time_open_s=(_cap.travel_time_open_s if _cap is not None else 30.0),
                travel_time_close_s=(_cap.travel_time_close_s if _cap is not None else 30.0),
                max_wait_s=MAX_TRAVEL_WAIT_S,
                cancellation=cancellation,
                abort_check=self._completion_abort_check(
                    this_dispatch_gen, False,
                    window_id=window_id, cover_id=intent.cover_entity_id),
                subscribe_state_changes=self._subscribe_cover_state_changes,
            )
            exec_result_by_entity[plan_item.cover_entity_id] = replace(
                prior,
                completion_method=completion.method.value,
                completion_wait_s=round(completion.elapsed_s, 3),
                completion_timed_out=completion.timed_out,
                completion_status=completion.status.value,
                completion_cancel_reason=completion.cancel_reason,
                completion_expected_s=completion.expected_s,
                completion_movement_observed=completion.movement_observed,
                completion_travel_time_source="default",
                completion_settle_s=INTERMEDIATE_POST_COMPLETION_PAUSE_S,
                completion_downgraded=_downgraded,
            )
            if completion.timed_out and not _downgraded:
                # A cover that was expected to report back did not: from now on
                # (for _COMPLETION_DOWNGRADE_S) it is waited on by estimate.
                self._completion_downgraded[intent.cover_entity_id] = _monotonic()
                self._completion_recovery_stats["downgraded"] += 1
                if _snap is not None and _snap.current_position_ha is not None:
                    self._silent_cover_baseline[intent.cover_entity_id] = (
                        _snap.current_position_ha)
            elif _downgraded and completion.completed and _cap is not None:
                # Estimated, not observed -- but the cover may answer again now.
                self._recover_completion_feedback(
                    intent.cover_entity_id, intent.target_position_ha,
                    _cap.invert_position)
            if not completion.completed and not completion.timed_out:
                # Cancelled / stale / unloaded: the plan stops here and is
                # never replayed; a timeout is NOT folded into this.
                return CompletionOutcome(
                    status="cancelled", completion_method=completion.method.value)
            if completion.timed_out:
                _LOGGER.warning(
                    "SmartShading: cover travel completion timed out entity=%s "
                    "after %.1fs — the rest of this group is not started",
                    intent.cover_entity_id, completion.elapsed_s,
                )
            elif self._debug_logging_enabled:
                _LOGGER.debug(
                    "SmartShading: dispatch completion cover=%s method=%s elapsed=%.1fs",
                    intent.cover_entity_id, completion.method.value, completion.elapsed_s,
                )
            return CompletionOutcome(
                status="timed_out" if completion.timed_out else "completed",
                completion_method=completion.method.value,
            )

        # T22 Phase 5a: blocked_reason -> stable skip reason, per the
        # BLOCKED_* priority order CommandFilter.evaluate() already
        # enforces (command_filter.py) — reused verbatim, never
        # reimplemented here.
        _BLOCKED_REASON_TO_SKIP_REASON = {
            BLOCKED_MANUAL_OVERRIDE: "manual_override",
            BLOCKED_COVER_UNAVAILABLE: "cover_unavailable",
            BLOCKED_SAME_POSITION: "already_at_target",
            BLOCKED_COMFORT_POSITION_HOLD: "comfort_position_hold",
            BLOCKED_FALLBACK_RELEASE_PENDING: "fallback_release_pending",
            BLOCKED_NO_TARGET_POSITION: "target_no_longer_needed",
        }

        def _validate_item_port(plan_item):
            """T22 Phase 5a: real live revalidation, immediately before
            dispatch. Reuses CommandFilter.evaluate() (pure, side-effect-
            free, command_filter.py:231) as the single source of truth for
            manual_override/cover_unavailable/same_position/comfort_hold —
            never a second, independently-maintained copy of that logic.

            Re-fetches a FRESH CoverEntitySnapshot (self._build_cover_
            entity_snapshot_for_window, the same helper Pass-1 uses) rather
            than trusting the Pass-1-frozen `s.exec_snapshot` — this is the
            actual "live" part.

            Deliberately does NOT re-call ComfortMovementHold.should_delay_
            fallback_open() — its own docstring documents a load-bearing,
            once-per-cycle-only side effect (F29 consecutive-cycle counter);
            re-invoking it here would corrupt that debounce state. Its
            Pass-1 result is reused instead (`s.comfort_hold_fallback_
            release_allowed`).

            Night Contact Hold has no live-safe re-query method (audited:
            it mutates itself via internal tick methods) and is not one of
            CommandFilter.evaluate()'s parameters at all in today's
            production pipeline — its Pass-1-computed mirror
            (`s.night_contact_blocked`) is reused as-is; a from-scratch
            live re-check is out of this phase's scope (documented
            limitation, not a silent gap).

            Already-moving-to-target: no "last commanded target" is stored
            anywhere in this codebase (audited: CoverEntitySnapshot/
            AssumedStateManager track current/assumed position, never a
            commanded destination) — so "moving toward THIS EXACT target"
            cannot be proven. What IS safely checkable: the cover is
            currently moving (is_opening/is_closing) AND that movement's
            direction is consistent with the target being further in that
            same direction from the fresh current position — never based
            on is_opening/is_closing alone, and never true for an opposing
            direction. Documented reduced precision, not false confidence.
            """
            window_id, s, intent = intent_by_entity[plan_item.cover_entity_id]

            if not self._ownership_allows(window_id, intent.cover_entity_id, False):
                return ExecutionValidation(ValidationAction.SKIP, reason="cover_ownership")

            # The cover this command is about -- not the window's first cover.
            fresh_entity_id, fresh_cap, fresh_snapshot = (
                self._build_cover_entity_snapshot_for_window(
                    s.window, dt_util.utcnow(), intent.cover_entity_id)
            )
            if fresh_snapshot is None or fresh_cap is None or fresh_entity_id is None:
                return ExecutionValidation(ValidationAction.SKIP, reason="cover_unavailable")
            if not fresh_snapshot.available:
                return ExecutionValidation(ValidationAction.SKIP, reason="cover_unavailable")
            cover_state_by_entity[intent.cover_entity_id] = (fresh_cap, fresh_snapshot)
            if fresh_snapshot.current_position_internal is not None:
                self._send_start_internal[_normalize_cover_id(intent.cover_entity_id)] = (
                    fresh_snapshot.current_position_internal)

            if s.night_contact_blocked:
                return ExecutionValidation(ValidationAction.SKIP, reason="night_hold")

            current_override = self._override_detector.get(window_id, dt_util.utcnow())
            # THIS cover may have been stopped on its way to our earlier target after the
            # plan was made: judged now, on the live reading taken right before the send.
            stopped_now = self._judge_own_motion(window_id, intent.cover_entity_id, fresh_snapshot)
            if current_override is None and (
                stopped_now or self._cover_stop_hold_active(intent.cover_entity_id, dt_util.utcnow())
            ):
                # The window override (OverrideDetector) reads the window's first cover only
                # and holds the whole window; it cannot speak for a further cover of the
                # group, and a stop of one cover must not lock its siblings.  So the stop is
                # respected per cover, here, immediately before the send, whatever the
                # automation wants now: while the cover's stop hold lasts (see
                # _hold_stopped_cover), not just as long as the command's own-motion window.
                # An existing window override keeps its own policy (allowed protection or
                # comfort actions pass as the user configured it).
                return ExecutionValidation(ValidationAction.SKIP, reason="manual_stop")
            # The cover's own record (see _cover_movement_holds) is the newer one for
            # this cover while it exists; the window's record speaks for all others.
            _cover_key = _normalize_cover_id(intent.cover_entity_id)
            comfort_hold = self._cover_movement_holds.get(_cover_key)
            if comfort_hold is None:
                comfort_hold = self._comfort_movement_holds.setdefault(
                    window_id, _ComfortMovementHold()
                )
            # Judged on the facts of the evaluation (the sun has left the window, the cover
            # was moved away): without them this check would take back every early release
            # that was just allowed there.  A position away from the target counts only
            # after a move by hand; a cover that reports late or not at all stays held.
            comfort_hold_held = comfort_hold.should_hold(
                proposed_decided_by=intent.decided_by,
                proposed_target_ha=intent.target_position_ha,
                is_strong_escalation=False,
                is_confirmed_exit=s.comfort_hold_confirmed_exit,
                now=dt_util.utcnow(),
                actual_position_ha=(
                    s.exec_snapshot.current_position_ha if comfort_hold.moved_by_hand else None
                ),
            )

            try:
                execution_mode = ExecutionMode(intent.execution_mode)
            except ValueError:
                execution_mode = ExecutionMode.AUTOMATIC

            # Only the window's first cover has an assumed position from the
            # whole-window evaluation; any other cover is judged by what it reports.
            _own_position_internal = (
                fresh_snapshot.assumed_position_internal
                if fresh_snapshot.assumed_position_internal is not None
                else fresh_snapshot.current_position_internal
            )
            if _called_back(s, intent):
                _own_position_internal = None
            # The window's cooldown was checked when the plan was made; this is the
            # cover's own one after a cycle in which another cover failed.  After an
            # absence the window passed only for the covers that still wait for their
            # first command: any other one keeps the window's cooldown as well.
            _interval_allowed = _released(s, intent.cover_entity_id) or (
                s.min_interval_bypassed and not s.absence_release
            ) or (
                self.guard.can_send_action(_cover_key, s.new_state, dt_util.utcnow())
                and (not s.absence_release or self.guard.can_send_action(
                    window_id, s.new_state, dt_util.utcnow()))
            )
            filt = CommandFilter().evaluate(
                target_position_internal=intent.target_position_internal,
                current_position_internal=_own_position_internal,
                execution_mode=execution_mode,
                is_safety=False,
                is_manual_override=current_override is not None,
                is_cover_available=fresh_snapshot.available,
                state_guard_allowed=_interval_allowed,
                execution_capability=ExecutionCapability(),
                invert_position=fresh_cap.invert_position,
                comfort_hold_allowed=not comfort_hold_held,
                fallback_release_allowed=bool(
                    s.comfort_hold_fallback_release_allowed
                    if s.comfort_hold_fallback_release_allowed is not None else True
                ),
                position_confidence_low=not self.assumed_state_manager.is_position_trustworthy(
                    fresh_entity_id, dt_util.utcnow()
                ),
            )
            if not filt.allowed:
                reason = _BLOCKED_REASON_TO_SKIP_REASON.get(
                    filt.blocked_reason, "command_filtered"
                )
                return ExecutionValidation(ValidationAction.SKIP, reason=reason)

            if (
                fresh_snapshot.is_moving
                and _own_position_internal is not None
                and intent.target_position_internal is not None
            ):
                delta = intent.target_position_internal - _own_position_internal
                # internal convention: 0=open, 100=shaded. is_closing moves
                # toward higher internal values, is_opening toward lower.
                moving_toward_target = (
                    (fresh_snapshot.is_closing and delta > 0)
                    or (fresh_snapshot.is_opening and delta < 0)
                )
                if moving_toward_target:
                    return ExecutionValidation(
                        ValidationAction.SKIP, reason="already_moving_to_target"
                    )

            return ExecutionValidation(ValidationAction.EXECUTE)

        def _is_generation_current_port(plan_item):
            return self._dispatch_generation == this_dispatch_gen

        async def _sleep_port(seconds):
            await asyncio.sleep(seconds)

        def _clock_port():
            return _monotonic()


        executor = DispatchPlanExecutor()
        _entry_id = self.config_entry.entry_id
        _skip_reason: str | None = None
        plan_execution_result = None
        _package_facts: dict = {"outcome": "none"}
        self._package_state = "waiting"
        try:
            async with self._serial_dispatch.package(
                _entry_id, self, abort=cancellation, clock=lambda: _monotonic(),
            ) as _package:
                _package_facts = {"outcome": _package.outcome}
                if _package.info is not None:
                    _package_facts.update(
                        wait_ms=round(_package.info.wait_ms, 1),
                        position=_package.info.position,
                        inherited_slot=_package.info.inherited_slot,
                    )
                if not _package.granted:
                    self._package_stats[
                        "aborted" if _package.outcome == "aborted" else _package.outcome
                    ] += 1
                    _skip_reason = (
                        "safety_preempted" if getattr(cancellation, "fired", None) == "safety"
                        else f"package_{_package.outcome}"
                    )
                elif (
                    cancellation.is_set() or self._unloading
                    or self._dispatch_generation != this_dispatch_gen
                ):
                    # Granted, but this plan is no longer the current one: nothing
                    # from it is sent, and it is not replayed.
                    self._package_stats["refused_after_grant"] += 1
                    _skip_reason = (
                        "unloading" if self._unloading
                        else "stale_generation" if self._dispatch_generation != this_dispatch_gen
                        else None)
                    _package.reason = "stale_after_grant"
                else:
                    self._package_state = "active"
                    self._package_stats["granted"] += 1
                    plan_execution_result = await executor.execute_plan(
                        plan=plan,
                        dispatch_item=_dispatch_item_port,
                        wait_for_completion=_wait_for_completion_port,
                        validate_item=_validate_item_port,
                        is_generation_current=_is_generation_current_port,
                        cancellation=cancellation,
                        sleep=_sleep_port,
                        clock=_clock_port,
                        pacing=self._serial_dispatch.pacing,
                    )
                    _package.reason = plan_execution_result.status
        finally:
            self._package_state = "none"
        _gate_stats = self._serial_dispatch.packages.stats()
        _package_facts["release_reason"] = _gate_stats.get("last_release_reason")
        _package_facts["pacing_basis"] = self._serial_dispatch.pacing.basis
        _package_facts["pacing_remaining_ms"] = round(
            self._serial_dispatch.pacing.remaining(_monotonic()) * 1000.0)
        self._last_package = _package_facts

        # T22 Phase 5a: an item never reaching dispatch_item is not always
        # generation-staleness anymore — it may be a genuine validate_item
        # SKIP (already_at_target, manual_override, night_hold, ...). Use
        # the executor's OWN per-item reason (item_results, keyed by
        # cover_entity_id) rather than a single blanket fallback string.
        _item_results = (
            plan_execution_result.item_results if plan_execution_result is not None else ()
        )
        item_result_by_entity = {
            item_result.item.cover_entity_id: item_result
            for item_result in _item_results
        }

        results: dict[tuple[str, str], object] = {}
        for cover_entity_id, (window_id, s, intent) in intent_by_entity.items():
            exec_result = exec_result_by_entity.get(cover_entity_id)
            if exec_result is None:
                item_result = item_result_by_entity.get(cover_entity_id)
                reason = (
                    item_result.reason
                    if item_result is not None and item_result.reason
                    else (_skip_reason or "stale_presence_superseded")
                )
                exec_result = build_not_attempted_result(intent, reason=reason)
            results[(window_id, cover_entity_id)] = exec_result
            throttle_by_entity.setdefault(cover_entity_id, {
                "throttled": False, "planned_ms": None, "actual_ms": None,
                "started_mono": None, "slot_granted_mono": None,
                "timing_status": "recorded",
            })
        self._last_sequential_throttle_by_entity = throttle_by_entity
        reason_counts: dict[str, int] = {}
        for item_result in _item_results:
            key = f"{item_result.status}:{item_result.reason}" if item_result.reason else item_result.status
            reason_counts[key] = reason_counts.get(key, 0) + 1
        self._last_plan_completion = {
            "status": (
                plan_execution_result.status if plan_execution_result is not None
                else "not_started"),
            "abort_reason": (
                plan_execution_result.abort_reason if plan_execution_result is not None
                else _skip_reason),
            "preempted": (
                plan_execution_result.preempted if plan_execution_result is not None
                else _skip_reason == "safety_preempted"),
            "items": reason_counts,
            "package": dict(self._last_package),
        }
        return results

    def _dispatch_context(self, s, *, throttled=False, planned_ms=None, actual_ms=None,
                          started_mono=None, slot_granted_mono=None,
                          timing_status="recorded", exec_result=None) -> dict:
        """P11: read-only global-interval + movement + position-before context from
        ALREADY-COMPUTED runtime data (this-cycle snapshot + throttle observation).
        No new polling/state read; honest not_recorded where data is absent.

        Architecture note: there is NO real dispatch queue — only a global asyncio
        lock + monotonic min-interval throttle.  Queue fields are therefore
        not_recorded.  PLANNED wait is the pre-sleep value from
        time_until_next_allowed(); ACTUAL wait is the monotonic elapsed across the
        real await — they are kept distinct and never silently equated."""
        # actual: honest null when the diagnostic clock failed (never fall back to
        # planned).  overrun = actual − planned when both are present.
        overrun = None
        if (isinstance(actual_ms, (int, float)) and isinstance(planned_ms, (int, float))):
            overrun = max(0.0, float(actual_ms) - float(planned_ms))
        ctx: dict = {
            # No real queue exists → honest not_recorded (never mislabel throttle).
            "queue_entered_at_monotonic": None,
            "queue_slot_granted_at_monotonic": None,
            "queue_wait_ms": None,
            "queue_recording_status": "not_recorded",
            # Completion outcome of the intermediate-position wait (if any).
            "completion_method": getattr(exec_result, "completion_method", None),
            "completion_wait_s": getattr(exec_result, "completion_wait_s", None),
            "completion_timed_out": bool(getattr(exec_result, "completion_timed_out", False)),
            "completion_expected_s": getattr(exec_result, "completion_expected_s", None),
            "completion_movement_observed": getattr(exec_result, "completion_movement_observed", None),
            "completion_travel_time_source": getattr(exec_result, "completion_travel_time_source", None),
            "completion_settle_s": getattr(exec_result, "completion_settle_s", None),
            "completion_downgraded": bool(getattr(exec_result, "completion_downgraded", False)),
            "completion_status": getattr(exec_result, "completion_status", None),
            "completion_cancel_reason": getattr(exec_result, "completion_cancel_reason", None),
            "admission_priority": getattr(exec_result, "admission_priority", None),
            "admission_wait_ms": getattr(exec_result, "admission_wait_ms", None),
            "admission_overtaken": getattr(exec_result, "admission_overtaken", None),
            # Real global serial min-interval wait (planned vs measured).
            "global_wait_required": bool(throttled),
            "planned_global_interval_wait_ms": (planned_ms if throttled else 0),
            "actual_global_interval_wait_ms": (
                actual_ms if (timing_status == "recorded") else None),
            "global_wait_started_at_monotonic": started_mono,
            "global_slot_granted_at_monotonic": slot_granted_mono,
            "global_wait_overrun_ms": overrun if timing_status == "recorded" else None,
            "timing_recording_status": timing_status,
            "required_global_interval_ms": None,
        }
        try:
            mi = getattr(getattr(self._serial_dispatch, "_throttle", None), "min_interval", None)
            ctx["required_global_interval_ms"] = (
                round(mi.total_seconds() * 1000) if mi is not None else None)
        except Exception:
            ctx["required_global_interval_ms"] = None
        # Movement + position-before from THIS cycle's snapshot (entity_state
        # source). No estimation-based tracker is consulted here — for
        # travel-completion detection see
        # cover_control/dispatch_completion.py instead, which
        # estimates from each cover's own travel_time_open_s/close_s
        # directly. unknown ≠ false: movement is only recorded when the
        # entity is available with a definite (non-unknown) state.
        snap = getattr(s, "exec_snapshot", None)
        _unknown_states = (None, "unknown", "unavailable")
        if snap is not None and getattr(snap, "available", False) and \
                getattr(snap, "state", None) not in _unknown_states:
            moving = bool(getattr(snap, "is_opening", False) or getattr(snap, "is_closing", False))
            has_fb = bool(getattr(snap, "has_position_feedback", False))
            ctx.update({
                "cover_was_moving": moving,
                "moving_state_source": "entity_state",
                "moving_state_confidence": "reported",
                "movement_recording_status": "recorded",
                "reported_position_before_ha": (
                    getattr(snap, "current_position_ha", None) if has_fb else None),
                "position_feedback_type": "reliable" if has_fb else "estimated_or_none",
                "position_is_estimated": not has_fb,
                "position_before_recording_status": "recorded" if has_fb else "not_recorded",
            })
        else:
            # No reliable source → honest unknown (never false), no position claim.
            ctx.update({
                "cover_was_moving": None, "moving_state_source": "not_recorded",
                "moving_state_confidence": None, "movement_recording_status": "not_recorded",
                "reported_position_before_ha": None,
                "position_feedback_type": "not_recorded", "position_is_estimated": None,
                "position_before_recording_status": "not_recorded",
            })
        # reported_position_after is honestly not_recorded (no exact later correlation
        # and no diagnostic polling is performed).
        ctx["reported_position_after_ha"] = None
        ctx["post_position_recording_status"] = "not_recorded"
        return ctx

    def _record_dispatch_trace(self, window_id, s, harm, dispatch_prov, exec_result,
                               now, *, disp_ctx=None) -> None:
        """P11: append a read-only, ephemeral, bounded dispatch trace record + update
        per-cover retarget state.  The ACTUAL payload + service name + monotonic
        service duration + safe failure type come from the real ExecutionResult
        captured AT the service boundary (ha_service_adapter); the intended payload
        is the coordinator/filter value, kept distinct.  Never affects control."""
        window = getattr(s, "window", None)
        zone_id = getattr(window, "zone_id", None) or "unknown"
        cover_id = getattr(s, "exec_entity_id", None)
        if not dispatch_prov.dispatch_attempted:
            return  # only real service-boundary attempts enter the trace
        intended = dispatch_prov.requested_target_ha
        filt = getattr(s, "exec_filter_result", None)
        er = exec_result
        status = getattr(getattr(er, "status", None), "value", None) or dispatch_prov.dispatch_status
        actually_sent = bool(er is not None and status in ("SENT", "sent"))
        # ExecutionResult.target_position_ha is exactly the value the adapter passed
        # to hass.services.async_call (code-proven: no adapter conversion).
        actual_pos = getattr(er, "target_position_ha", None) if actually_sent else None
        actual_tilt = getattr(er, "target_tilt", None) if (
            actually_sent and getattr(er, "tilt_sent", False)) else None
        rec = {
            "decision_id": getattr(s, "decision_id", None),
            "window_id": window_id,
            "cover_id": cover_id,
            "actual_service_domain": "cover" if actually_sent else None,
            "actual_service_name": ("set_cover_position" if actual_pos is not None
                                    else ("set_cover_tilt_position" if actual_tilt is not None
                                          else None)),
            "intended_payload_position_ha": intended,
            "actual_payload_position_ha": actual_pos,
            "actual_payload_tilt_ha": actual_tilt,
            "actual_payload_has_position": actual_pos is not None,
            "actual_payload_has_tilt": actual_tilt is not None,
            "service_duration_ms": getattr(er, "service_duration_ms", None),
            "service_started_monotonic": getattr(er, "service_started_monotonic", None),
            "service_completed_monotonic": getattr(er, "service_completed_monotonic", None),
            "dispatch_status": status,
            "failure_exception_type_safe": getattr(er, "failure_exception_type", None),
            "dispatch_filter_reason": dispatch_prov.dispatch_filter_reason,
            "recommendation_position_ha": getattr(s, "normal_cfg_ha_for_prov", None),
            "pre_command_filter_target_ha": (
                filt.target_position_ha if filt is not None else None),
            "post_harmonization_target_ha": getattr(harm, "final_target_position_ha", None),
            "harmonized": bool(getattr(harm, "harmonized", False)),
            "at": now.isoformat() if now is not None else None,
        }
        # P11 final: global-interval + movement + position-before context (read-only).
        if isinstance(disp_ctx, dict):
            rec.update(disp_ctx)
        # Retarget detection on ACTUALLY sent commands only (suppressed / failed-
        # before-start / intended-only do not count).  Per-cover state advances only
        # on an actual send.
        cstate = self._cover_dispatch_state.setdefault(cover_id or "unknown", {
            "last_actual_position_ha": None, "last_dispatch_at": None,
            "last_dispatch_status": None, "recent_at": deque(maxlen=64),
            "same_cover_retarget_count": 0,
        })
        is_retarget = False
        if actually_sent and actual_pos is not None:
            prev = cstate["last_actual_position_ha"]
            prev_at = cstate["last_dispatch_at"]
            is_retarget = (
                prev is not None and prev != actual_pos and prev_at is not None
                and (now - prev_at) <= timedelta(seconds=RETARGET_TRACE_WINDOW_SECONDS))
            rec["previous_actual_target_position_ha"] = prev
            rec["previous_dispatch_status"] = cstate["last_dispatch_status"]
            rec["previous_dispatch_age_ms"] = (
                round((now - prev_at).total_seconds() * 1000.0, 1)
                if prev_at is not None else None)
            rec["target_delta_ha"] = (
                (actual_pos - prev) if is_retarget and prev is not None else None)
            if is_retarget:
                cstate["same_cover_retarget_count"] += 1
            cstate["last_actual_position_ha"] = actual_pos
            cstate["last_dispatch_at"] = now
            cstate["last_dispatch_status"] = status
            cstate["recent_at"].append(now)
        rec["is_retarget"] = bool(is_retarget)
        # Source provenance only when production proves it — else not_recorded.
        rec["retarget_source"] = None
        rec["source_recording_status"] = "not_recorded" if is_retarget else "n/a"
        ring = self._dispatch_trace.setdefault(
            zone_id, deque(maxlen=DISPATCH_TRACE_MAX_RECORDS_PER_ZONE))
        ring.append(rec)

    def dispatch_trace_snapshot(self) -> dict:
        """Read-only snapshot of the ephemeral dispatch trace (RAM only, bounded).
        Raw ids are returned here; the export layer pseudonymizes them.  Counts are
        per zone; per-cover retarget state is summarised."""
        zones = {
            zid: {"records": list(ring), "count": len(ring)}
            for zid, ring in self._dispatch_trace.items()
        }
        covers = {
            cid: {
                "last_actual_position_ha": st.get("last_actual_position_ha"),
                "same_cover_retarget_count": st.get("same_cover_retarget_count", 0),
                "commands_last_5m": sum(
                    1 for t in st.get("recent_at", ()) if (self._dispatch_now() - t)
                    <= timedelta(minutes=5)),
                "commands_last_30m": sum(
                    1 for t in st.get("recent_at", ()) if (self._dispatch_now() - t)
                    <= timedelta(minutes=30)),
            }
            for cid, st in self._cover_dispatch_state.items()
        }
        return {"zones": zones, "covers": covers}

    def _dispatch_now(self) -> datetime:
        return dt_util.utcnow()

    def _movement_record_dispatch(self, window_id: str, attempted: bool, success: bool) -> None:
        acc = self._movement_acc.get(window_id)
        if acc is None:
            return
        if attempted:
            acc["command_attempt_count"] += 1
        if success:
            acc["successful_command_count"] += 1

    def _movement_note_comfort_transition(self, window_id: str, target_ha: int | None) -> None:
        """Record a comfort-driven transition into the active accumulator and the
        rolling oscillation history."""
        acc = self._movement_acc.get(window_id)
        hist = self._recent_comfort_targets.setdefault(window_id, [])
        if acc is not None:
            acc["comfort_state_transition_count"] += 1
            prev = hist[-1] if hist else acc.get("decision_target_ha")
            if target_ha is not None and prev is not None and abs(target_ha - prev) >= 3:
                acc["material_target_change_count"] += 1
        if target_ha is not None:
            hist.append(target_ha)
            del hist[:-6]  # keep last 6

    def _movement_note_excluded_transition(self, window_id: str) -> None:
        acc = self._movement_acc.get(window_id)
        if acc is not None:
            acc["excluded_transition_count"] += 1

    def _movement_take(self, window_id: str, resolving_cause: str) -> MovementObservation:
        """Snapshot the accumulator for a resolving observation window."""
        acc = self._movement_acc.pop(window_id, None)
        hist = tuple(self._recent_comfort_targets.get(window_id, []))
        if acc is None:
            return MovementObservation(movement_cause=resolving_cause, target_history=hist)
        return MovementObservation(
            decision_target_ha=acc["decision_target_ha"],
            command_attempt_count=acc["command_attempt_count"],
            successful_command_count=acc["successful_command_count"],
            comfort_state_transition_count=acc["comfort_state_transition_count"],
            excluded_transition_count=acc["excluded_transition_count"],
            material_target_change_count=acc["material_target_change_count"],
            target_history=hist,
            movement_cause=resolving_cause,
        )

    # ------------------------------------------------------------------
    # P4 Thermal Response (per-zone == per-entry)
    # ------------------------------------------------------------------

    def _read_zone_temperature(self):
        """Robustly aggregate this zone's configured indoor temperature sensors.

        Returns a ZoneTemperatureReading.  Uses the existing (already
        zone-specific) indoor_temperature_sensor_ids — never a second source —
        and does NOT replace the Heat-Evaluator temperature path.
        """
        values: list[float | None] = []
        for sensor_id in self._indoor_temperature_sensor_ids:
            state = self.hass.states.get(sensor_id)
            if state is None or state.state in ("unknown", "unavailable"):
                values.append(None)
                continue
            value = WeatherEngine.parse_numeric_state(state.state)
            if value is not None:
                value = WeatherEngine.normalize_temperature_c(
                    value, state.attributes.get("unit_of_measurement"))
            values.append(value)
        # previous value keyed by the (single) zone; first window's zone is fine
        prev = next(iter(self._thermal_prev_zone_temp.values()), None)
        reading = aggregate_zone_temperature(values, previous_value=prev)
        return reading

    # ------------------------------------------------------------------
    # P7 — Bounded experiment lifecycle (real cover movement, gated)
    # ------------------------------------------------------------------

    _EXP_STATE_FOR_INTENSITY = {
        "light": ShadingState.LIGHT_SHADE,
        "normal": ShadingState.NORMAL_SHADE,
        "strong": ShadingState.STRONG_SHADE,
    }

    def _experiment_context_family(self, now, outdoor, exposure) -> str:
        parts = thermal_context_key(now, outdoor, exposure).split("|")
        return f"{parts[0]}|{parts[-1]}"

    def _experiment_find_supported_proposal(self, window_id: str, ctx_family: str):
        """A supported shadow proposal for this window in the current context."""
        for (wid, _intensity, cfam), prop in self._shadow_active.items():
            if wid == window_id and cfam == ctx_family and prop.status == STATUS_SUPPORTED:
                return prop
        return None

    def _experiment_cooldown(self, zone_id: str, key: tuple, now: datetime):
        last_zone = self._experiment_zone_last_activation.get(zone_id)
        last_ctx = None
        last_rej = None
        win_count = 0
        cutoff = now - timedelta(days=30)
        for e in self._experiment_history:
            if e.experiment_key == key:
                if e.completed_at is not None:
                    if last_ctx is None or e.completed_at > last_ctx:
                        last_ctx = e.completed_at
                    if e.completed_at >= cutoff:
                        win_count += 1
                    if e.evaluation.decision in (EVAL_DEGRADED, EVAL_PREFERENCE_REJECTED):
                        if last_rej is None or e.completed_at > last_rej:
                            last_rej = e.completed_at
        return is_cooldown_active(
            now=now, last_zone_activation_at=last_zone, last_context_completion_at=last_ctx,
            last_rejection_at=last_rej, window_activations_last_30d=win_count,
        )

    def _experiment_try_inject(
        self, *, zone, window, window_id, wdi, eff_ha, cfg_ha, exposure_wm2,
        outdoor_temp, in_solar_sector, manual_pref_active, current_state,
        night_contact_blocked: bool = False, now,
    ):
        """Plan/arm + (single) inject a bounded experiment parameter.  Returns wdi
        (possibly with one intensity position overridden).  Fully gated; never
        bypasses a higher authority."""
        self._cycle_experiment.pop(window_id, None)
        zone_id = window.zone_id
        exec_cfg = self.effective_zone_execution(zone_id)
        # Central authority: real experiments require ADAPTIVE mode (Learning
        # Mode + Active Control).  There is no separate experiments control.
        if not exec_cfg.authority.experiments_allowed:
            return wdi
        # P10 acceptance fix: no new position experiment while the position
        # consumed-ledger namespace is unsafe.
        if not self._ledger_namespace_safe(_LEDGER_POSITION):
            return wdi

        exp = self._experiments_active.get(zone_id)
        if exp is not None and exp.window_id != window_id:
            return wdi  # zone's single slot is held by another window

        ctx_family = self._experiment_context_family(now, outdoor_temp, exposure_wm2)
        proposal = self._experiment_find_supported_proposal(window_id, ctx_family)
        if exp is not None and (proposal is None or proposal.intensity_level != exp.intensity_level):
            return wdi
        if proposal is None:
            return wdi
        intensity = proposal.intensity_level
        state = self._EXP_STATE_FOR_INTENSITY.get(intensity)
        if state is None or intensity not in eff_ha:
            return wdi

        # P8 experiment-need gate: a stable adoption suppresses needless repeat
        # experiments; a maxed (-10) adoption blocks all further close_more tests.
        if not self._experiment_need_allows(window_id, intensity, proposal, now):
            return wdi

        gen = self._thermal_config_generation(zone_id)
        tmodel = self._thermal_models.get(zone_id)
        contrib = self._contribution_models.get(window_id)
        _shadow_elig, contrib_exp_elig = derive_eligibility(contrib, gen)
        cg = self.cover_groups.get(window.cover_group_id)
        cap = (
            self._get_or_detect_capability(cg.cover_ids[0])
            if cg is not None and cg.cover_ids else None
        )
        reliable_fb = bool(cap.has_reliable_position_feedback) if cap is not None else False
        reading = self._read_zone_temperature()

        cur_auth_ha = eff_ha[intensity]
        cfg_base_ha = cfg_ha[intensity]
        hw = default_hardware_settings(cg.hardware_type) if cg is not None else {}

        # 3H staged step: a NEW experiment escalates per the bounded staged
        # contract (Stage 1 = 5pp; Stage 2 = 10pp TOTAL vs the authoritative base
        # only after a complete, attributable, non-confounded, non-degraded Stage 1
        # on a later distinct day; never a Stage 3).  A running experiment keeps
        # its stamped step.  The config-base cumulative cap (10pp) is enforced in
        # revalidate, so a larger step can never exceed the total deviation bound.
        if exp is None:
            _terminal_for_key = [
                e for e in self._experiment_history
                if e.experiment_key == (window_id, intensity, ctx_family)
                and self._experiment_at_configured_position(e)
            ]
            stage_dec = evaluate_stage_escalation(
                terminal_experiments_for_key=_terminal_for_key, now=now)
            step_ha = stage_dec.target_step_ha
        else:
            stage_dec = None
            step_ha = exp.target_step_ha

        reval = revalidate_experiment_candidate(
            current_authoritative_target_ha=cur_auth_ha,
            real_regular_target_ha=cur_auth_ha,
            configured_base_target_ha=cfg_base_ha,
            new_state=state,
            daytime_min_ha=hw.get("daytime_min_open_position_ha"),
            ahb_position_ha=hw.get("anti_heat_buildup_position_ha"),
            ahb_enabled=False,
            hardware_type=(cg.hardware_type if cg is not None else CoverHardwareType.GENERIC),
            in_solar_sector=in_solar_sector,
            effective_exposure_wm2=exposure_wm2,
            step_ha=step_ha,
        )

        # 3H monotonicity + min spacing: a close-more candidate must never cross
        # (or come within the minimum spacing of) the next-stronger configured
        # shade level — strong < normal < light must be preserved and neighbour
        # intensities are never silently shifted.  ``strong`` has no stronger
        # neighbour.  If the remaining room is too small for a material step, the
        # position experiment is blocked and the zone slot is left free for
        # Strategy Learning.
        if reval.valid and reval.experiment_parameter_target_ha is not None:
            _stronger = {"light": eff_ha.get("normal"),
                         "normal": eff_ha.get("strong")}.get(intensity)
            _floor, _was = enforce_monotonic_spacing(
                intensity_level=intensity,
                candidate_ha=reval.experiment_parameter_target_ha,
                stronger_neighbor_ha=_stronger)
            if _was:
                if abs(cur_auth_ha - _floor) < EXPERIMENT_MATERIALITY_HA:
                    if exp is not None:
                        self._abort_zone_experiment(
                            zone_id, "monotonic_spacing_insufficient", now)
                    return wdi
                _final = reval.expected_final_candidate_target_ha
                _final = _floor if _final is None else max(_final, _floor)
                reval = replace(
                    reval, experiment_parameter_target_ha=_floor,
                    expected_final_candidate_target_ha=_final,
                    cumulative_delta_from_config_ha=(cfg_base_ha - _final))

        elig = evaluate_experiment_eligibility(ExperimentEligibilityInput(
            intensity_level=intensity,
            learning_enabled=exec_cfg.learning_enabled,
            active_control_enabled=exec_cfg.active_control_enabled,
            shadow_status=proposal.status, proposal_present=True,
            p5_reference_valid=window_id in self._contribution_models,
            contribution_current=contrib_exp_elig,
            attribution_quality=proposal.attribution_quality,
            config_generation_matches=(proposal.config_generation == gen),
            thermal_available=tmodel is not None,
            # The zone-level ThermalResponseModel has no `.active` attribute
            # (only the per-context sub-model does).  A zone model is mature/usable
            # exactly when it has an effective observation window — the same
            # definition the diagnostics use for thermal_model_active.
            thermal_mature=bool(tmodel and tmodel.effective_observation_minutes is not None),
            thermal_reliability=(tmodel.confidence if tmodel else 0.0),
            temperature_source_available=reading.available,
            preference_veto=proposal.evaluation.preference_veto,
            manual_preference_active=manual_pref_active,
            fully_automatic=getattr(window.behavior_mode, "name", "") == "FULLY_AUTOMATIC",
            manual_override_active=self._override_detector.get(window_id, now) is not None,
            safety_active=current_state in (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE, ShadingState.RAIN_SAFE),
            lifecycle_active=self._lifecycle_state.value != "day",
            presence_absence_transition=False,
            solar_context_ok=((exposure_wm2 or 0.0) >= 150.0
                              and ctx_family == proposal.context_family),
            reliable_position_feedback=reliable_fb,
            confounded=False,
            candidate_valid=reval.valid,
            other_active_zone_experiment=False,
            # Cooldown is a CREATION gate only: it must prevent arming a NEW
            # experiment, but must never retroactively abort an already-running
            # one (which set its own activation cooldown — a self-abort that
            # otherwise makes every experiment incapable of completing).  For an
            # existing experiment, continuation validity is governed by the other
            # gates (safety / override / feedback / candidate / config).
            cooldown_active=(
                self._experiment_cooldown(zone_id, proposal.proposal_key, now)[0]
                if exp is None else False),
            night_contact_blocked=night_contact_blocked,
        ))
        if not elig.eligible:
            # Lost eligibility while an experiment was armed for this window →
            # invalidate/abort logically (no command).  Genuine continuation
            # blockers (safety/override/feedback/config) still abort here.
            if exp is not None:
                self._abort_zone_experiment(
                    zone_id, f"ineligible:{elig.block_reason}", now)
            return wdi

        # Continuation: an experiment that is activated (just dispatched) or
        # observing (running with an open pending outcome) must run to its
        # outcome.  Do NOT re-arm or re-inject — that would revert it to ARMED,
        # cause a second dispatch and orphan the pending outcome so it never
        # finalizes.  Only an ARMED experiment (still waiting for the decision to
        # land on its intensity) is (re-)armed below.
        if exp is not None and exp.status in (STATUS_ACTIVATED, STATUS_OBSERVING):
            return wdi

        # Arm a new experiment if none exists for the zone.
        if exp is None:
            exp = BoundedExperiment(
                experiment_id=uuid.uuid4().hex, source_shadow_id=proposal.shadow_id,
                window_id=window_id, zone_id=zone_id, intensity_level=intensity,
                context_family=ctx_family, created_at=now, updated_at=now,
                config_generation=gen,
                source_decision_ids=proposal.source_decision_ids[:10],
                status=STATUS_ARMED, planned_start_at=now,
                # 3H staged lineage (stamped from the escalation decision).
                stage=stage_dec.stage, target_step_ha=stage_dec.target_step_ha,
                previous_experiment_id=stage_dec.previous_experiment_id,
                previous_stage_evaluation=stage_dec.previous_stage_evaluation,
            )
        exp = replace(
            exp, updated_at=now, status=STATUS_ARMED,
            baseline_parameter_target_ha=cur_auth_ha,
            experiment_parameter_target_ha=reval.experiment_parameter_target_ha,
            expected_final_candidate_target_ha=reval.expected_final_candidate_target_ha,
            cumulative_delta_from_config_ha=reval.cumulative_delta_from_config_ha,
            eligibility_snapshot=elig.to_dict(),
        )
        self._experiments_active[zone_id] = exp
        # P10: experiment activation is an important event (not tied to a later
        # outcome) → schedule a coalesced near-immediate save.
        self._request_important_save()

        # Inject: override exactly this intensity position (Tier-5 parameter).
        param_internal = to_internal_position(reval.experiment_parameter_target_ha)
        eb = wdi.effective_behavior
        if intensity == "light":
            eb = replace(eb, light_shade_position=param_internal)
        elif intensity == "normal":
            eb = replace(eb, normal_shade_position=param_internal)
        else:
            eb = replace(eb, strong_shade_position=param_internal)
        wdi = replace(wdi, effective_behavior=eb)
        self._cycle_experiment[window_id] = {
            "experiment_id": exp.experiment_id, "zone_id": zone_id,
            "intensity": intensity, "state": state,
            "baseline_ha": cur_auth_ha,
            "param_ha": reval.experiment_parameter_target_ha,
            "expected_final_ha": reval.expected_final_candidate_target_ha,
            "configured_base_ha": cfg_base_ha,
        }
        return wdi

    def _experiment_pending_link(self, window_id, new_state, decision_id, now):
        """Mark the experiment activated when the committed decision actually used
        the injected intensity, and return its experiment_id for the pending."""
        ctx = self._cycle_experiment.get(window_id)
        if ctx is None:
            return None
        if self._SHADE_INTENSITY.get(new_state) != ctx["intensity"]:
            return None  # a higher authority chose a different state → not activated
        zone_id = ctx["zone_id"]
        exp = self._experiments_active.get(zone_id)
        if exp is None or exp.experiment_id != ctx["experiment_id"]:
            return None
        self._experiments_active[zone_id] = replace(
            exp, status=STATUS_ACTIVATED, activated_at=now, updated_at=now,
            experiment_decision_id=decision_id,
            outcome_reference=decision_id,
            confirmation="command_attempted",
        )
        self._experiment_zone_last_activation[zone_id] = now
        self._mark_learning_dirty()
        return ctx["experiment_id"]

    def _experiment_confirm_dispatch(
        self, window_id, *, dispatch_succeeded, has_reliable_feedback, now,
    ):
        """Confirm or abort activation based on the real dispatch result this
        cycle.  A command that was blocked/failed means NOT activated."""
        ctx = self._cycle_experiment.get(window_id)
        if ctx is None:
            return
        zone_id = ctx["zone_id"]
        exp = self._experiments_active.get(zone_id)
        if exp is None or exp.experiment_id != ctx["experiment_id"]:
            return
        if exp.status != STATUS_ACTIVATED:
            return  # decision did not land on the experiment intensity this cycle
        if not dispatch_succeeded:
            self._abort_zone_experiment(zone_id, "command_blocked", now)
            return
        # Activated + dispatched → move to observing (pending outcome open).
        delta = (
            (exp.expected_final_candidate_target_ha - exp.baseline_parameter_target_ha)
            if exp.expected_final_candidate_target_ha is not None
            and exp.baseline_parameter_target_ha is not None else None
        )
        self._experiments_active[zone_id] = replace(
            exp, status=STATUS_OBSERVING, updated_at=now, delta_ha=delta,
            confirmation=("position_change_confirmed" if has_reliable_feedback
                          else "command_sent"),
        )
        self._mark_learning_dirty()

    def _experiment_finalize_from_outcome(self, outcome) -> None:
        """Evaluate the experiment whose decision produced this outcome."""
        did = outcome.decision_id
        if did is None:
            return
        match = None
        for zone_id, exp in self._experiments_active.items():
            if exp.experiment_decision_id == did:
                match = (zone_id, exp)
                break
        if match is None:
            return
        zone_id, exp = match

        mo = outcome.multi_objective
        exp_thermal = mo.thermal.score if (mo and mo.thermal.available) else None
        open_more = bool(mo and mo.preference.override_direction == "open_more")
        reliability = (mo.reliability.thermal if mo else 0.0)

        # Causal same-cycle baseline (3H): collect ONLY comparable, regular
        # (non-experiment) outcomes from the SAME context family.  The current
        # experiment is excluded (by decision_id) and so are all other experiment
        # outcomes (by their experiment_decision_ids) — an experiment must never
        # be part of its own / any experiment's counterfactual baseline.  A thin
        # context yields inconclusive in evaluate_experiment_causal (no fallback
        # to a favourable window-wide median).
        exp_ctx = exp.context_family
        _exp_decision_ids = {
            e.experiment_decision_id
            for e in (list(self._experiment_history)
                      + list(self._experiments_active.values()))
            if e.experiment_decision_id is not None
        }
        baseline_abs_deltas: list[float] = []
        baseline_solars: list[float] = []
        baseline_days: set = set()
        for o in self._learning_store.get_outcomes(exp.window_id):
            if o.window_id != exp.window_id or o.decision_id == did:
                continue
            if o.decision_id in _exp_decision_ids:
                continue  # never use an experiment outcome as a baseline
            omo = o.multi_objective
            if omo is None or not omo.thermal.available or omo.thermal.score is None:
                continue
            if (omo.thermal.temperature_delta is None
                    or omo.thermal.solar_exposure_at_decision is None):
                continue
            o_ctx = self._experiment_context_family(
                o.decision_timestamp, omo.thermal.outdoor_temp_at_decision,
                omo.thermal.solar_exposure_at_decision)
            if o_ctx != exp_ctx:
                continue
            baseline_abs_deltas.append(abs(omo.thermal.temperature_delta))
            baseline_solars.append(omo.thermal.solar_exposure_at_decision)
            baseline_days.add(o.decision_timestamp.date())

        evaluation = evaluate_experiment_causal(CausalSameCycleInput(
            experiment_outcome_available=exp_thermal is not None,
            observed_experiment_delta_c=(mo.thermal.temperature_delta if mo else None),
            observed_solar_wm2=(mo.thermal.solar_exposure_at_decision if mo else None),
            outdoor_temp_c=(mo.thermal.outdoor_temp_at_decision if mo else None),
            baseline_open_fraction=(
                exp.baseline_parameter_target_ha / 100.0
                if exp.baseline_parameter_target_ha is not None else None),
            experiment_open_fraction=(
                exp.expected_final_candidate_target_ha / 100.0
                if exp.expected_final_candidate_target_ha is not None else None),
            baseline_abs_deltas=tuple(baseline_abs_deltas[-30:]),
            baseline_solars=tuple(baseline_solars[-30:]),
            baseline_distinct_days=len(baseline_days),
            reliability=reliability,
            user_open_more_rejection=open_more,
        ))

        # P8 adoption snapshot from this window/context history (+ this result).
        hist = [e for e in self._experiment_history
                if e.experiment_key == exp.experiment_key]
        valid_non_degraded = sum(
            1 for e in hist
            if e.evaluation.decision in (EVAL_IMPROVED, EVAL_NO_DEGRADATION)
        ) + (1 if evaluation.decision in (EVAL_IMPROVED, EVAL_NO_DEGRADATION) else 0)
        days = {e.completed_at.date() for e in hist if e.completed_at is not None}
        if outcome.decision_timestamp is not None:
            days.add(outcome.decision_timestamp.date())
        any_rej = any(e.evaluation.decision == EVAL_PREFERENCE_REJECTED for e in hist) or open_more
        any_deg = any(e.evaluation.decision == EVAL_DEGRADED for e in hist) \
            or evaluation.decision == EVAL_DEGRADED
        min_conf = min(
            [e.evaluation.confidence for e in hist] + [evaluation.confidence]
        ) if hist else evaluation.confidence
        p8_ok = derive_p8_adoption_eligible(P8AdoptionInput(
            valid_non_degraded_experiments=valid_non_degraded, distinct_days=len(days),
            any_preference_rejection=any_rej, any_degraded=any_deg,
            min_confidence_seen=min_conf,
        ))
        evaluation = replace(evaluation, p8_adoption_eligible=p8_ok)

        if evaluation.decision in (EVAL_DEGRADED, EVAL_PREFERENCE_REJECTED):
            final_status = STATUS_REJECTED
        elif p8_ok:
            final_status = STATUS_ACCEPTED_FOR_P8
        else:
            final_status = STATUS_COMPLETED
        completed = replace(
            exp, status=final_status, completed_at=outcome.decision_timestamp or exp.updated_at,
            updated_at=outcome.decision_timestamp or exp.updated_at,
            evaluation=evaluation,
        )
        self._experiments_active.pop(zone_id, None)
        self._experiment_to_history(completed)
        self._mark_learning_dirty()
        # P8: a freshly completed experiment is new evidence — re-evaluate whether
        # a persistent adoption can be created or upgraded for this (window,intensity).
        try:
            self._maybe_adopt(
                completed.window_id, completed.intensity_level, completed.zone_id,
                outcome.decision_timestamp or completed.updated_at)
        except Exception:
            _LOGGER.warning("Learning: adoption evaluation failed (non-fatal)")

    def _abort_zone_experiment(self, zone_id: str, reason: str, now: datetime) -> None:
        """Logical rollback: remove the experiment authority immediately (no
        proactive counter-command).  The next regular decision uses the regular
        target.  Shadow/learned data and history are preserved."""
        exp = self._experiments_active.pop(zone_id, None)
        if exp is None:
            return
        terminal = STATUS_INTERRUPTED_PARTIAL if reason.startswith("interrupted") else STATUS_ABORTED
        self._experiment_to_history(replace(
            exp, status=terminal, abort_reason=reason, updated_at=now,
            completed_at=now, rollback_state="logical",
        ))
        # P10: experiment abort/interruption is an important event.
        self._request_important_save()

    def _experiment_to_history(self, exp) -> None:
        self._experiment_history.append(exp)
        # Bounded terminal history per (window,intensity,context).
        per_key: dict = {}
        for e in self._experiment_history:
            per_key.setdefault(e.experiment_key, []).append(e)
        trimmed: list = []
        for _key, items in per_key.items():
            trimmed.extend(items[-EXPERIMENT_HISTORY_PER_WINDOW:])
        # Preserve chronological order.
        trimmed.sort(key=lambda e: e.updated_at)
        self._experiment_history = trimmed

    def _experiments_storage(self) -> list:
        out = [e.to_dict() for e in self._experiments_active.values()]
        out.extend(e.to_dict() for e in self._retain_terminal_history(self._experiment_history))
        return out

    # ------------------------------------------------------------------
    # P8 — Persistent adoption lifecycle (real, bounded, monitored)
    # ------------------------------------------------------------------

    def _adoption_consumed_ids(self, key: tuple) -> set:
        """Permanent consumed-experiment ledger for one (window,intensity) — never
        released, including after rollback/reduction or history pruning."""
        ids: set = set()
        a = self._adoptions_active.get(key)
        if a is not None:
            ids.update(a.consumed_experiment_ids)
        for h in self._adoption_history:
            if h.adoption_key == key:
                ids.update(h.consumed_experiment_ids)
        ids.update(self._consumed_ledger.consumed_ids(_LEDGER_POSITION))
        return ids

    def _adoption_experiment_evidence(self, window_id: str, intensity: str) -> list:
        """Fresh ExperimentEvidence list from terminal valid P7 experiments."""
        out: list = []
        for e in self._experiment_history:
            if e.window_id != window_id or e.intensity_level != intensity:
                continue
            if not e.evaluation.experiment_outcome_available or e.completed_at is None:
                continue
            if not self._experiment_at_configured_position(e):
                continue
            out.append(ExperimentEvidence(
                experiment_id=e.experiment_id, decision_class=e.evaluation.decision,
                day=e.completed_at.date(), reliability=e.evaluation.reliability,
                confidence=e.evaluation.confidence, context_family=e.context_family,
                config_generation=e.config_generation,
                decision_id=e.experiment_decision_id, shadow_id=e.source_shadow_id,
                target_step_ha=e.target_step_ha,
            ))
        return out

    def _configured_shade_positions_ha(self, window_id: str) -> dict[str, int]:
        """The configured shade positions of a window: its own, else the zone's."""
        window = self.windows[window_id]
        positions: dict[str, int] = {}
        for intensity in ("light", "normal", "strong"):
            name = f"{intensity}_shade_position"
            own = getattr(window, name)
            positions[intensity] = (
                own if own is not None else getattr(self.shade_position_defaults, name))
        return positions

    def _experiment_at_configured_position(self, experiment) -> bool:
        """False for an experiment made while another position was configured."""
        final = experiment.expected_final_candidate_target_ha
        cumulative = experiment.cumulative_delta_from_config_ha
        if final is None or cumulative is None or experiment.window_id not in self.windows:
            return True  # not recorded: nothing to compare
        configured = self._configured_shade_positions_ha(experiment.window_id)
        return final + cumulative == configured.get(experiment.intensity_level)

    def _reset_learning_for_changed_positions(self, window_id: str, now: datetime) -> None:
        """A position the user changed is used as entered: what was learned for the
        old value ends, per intensity.  Everything else stays, history included."""
        configured = self._configured_shade_positions_ha(window_id)
        reset = bool(
            self._target_position_adapter.sync_configured_positions(window_id, configured))
        for intensity, position in configured.items():
            adoption = self._adoptions_active.get((window_id, intensity))
            if (
                adoption is not None
                and adoption.configured_target_ha is not None
                and adoption.configured_target_ha != position
            ):
                self._invalidate_adoption(
                    adoption.adoption_key, "configured_target_changed", now)
                reset = True
        if reset:
            self._request_important_save()

    def _invalidate_adoption(self, key: tuple, reason: str, now: datetime) -> None:
        """End an active adoption for good; it stays in the history."""
        adoption = self._adoptions_active.pop(key, None)
        if adoption is not None:
            self._adoption_to_history(replace(
                adoption, status=ADOPT_STATUS_INVALIDATED, rollback_reason=reason,
                updated_at=now))

    def _invalidate_window_adoptions(self, window_id: str, reason: str, now: datetime) -> None:
        """The window's orientation or cover was replaced: its adoptions end, and the
        experiments made before do not count towards a new one."""
        for key in [k for k in self._adoptions_active if k[0] == window_id]:
            self._invalidate_adoption(key, reason, now)
        for e in self._experiment_history:
            if e.window_id == window_id:
                self._consumed_ledger.record(_LEDGER_POSITION, e.experiment_id, e.created_at)

    @staticmethod
    def _intensity_manual_pref(eff_ha: dict, cfg_ha: dict, intensity: str) -> bool:
        """Per-intensity manual preference = TargetPositionAdapter changed exactly
        this intensity's position (eff differs from the post-config base)."""
        return eff_ha.get(intensity) != cfg_ha.get(intensity)

    def _adoption_context_compatible(self, adoption, ctx_family: str) -> bool:
        fams = set(adoption.validated_context_families) | {adoption.context_family}
        return ctx_family in fams

    def _adoption_cooldown_for(self, key: tuple):
        latest = None
        for h in self._adoption_history:
            if h.adoption_key == key and h.cooldown_until is not None:
                if latest is None or h.cooldown_until > latest:
                    latest = h.cooldown_until
        return latest

    def _adoption_apply(self, *, zone, window, window_id, wdi, eff_ha, cfg_ha,
                        exposure_wm2, outdoor_temp, now):
        """Inject persistent adoptions (per intensity) as a Tier-5 parameter below
        manual preference and above the P7 experiment.  Mutates eff_ha in place so
        the experiment tests against the adopted base.  Applied only when context
        is compatible and no per-intensity manual preference is present."""
        self._cycle_adoption_applied.pop(window_id, None)
        zone_id = window.zone_id
        exec_cfg = self.effective_zone_execution(zone_id)
        ctx_family = self._experiment_context_family(now, outdoor_temp, exposure_wm2)
        gen = self._thermal_config_generation(zone_id)
        applied: dict = {}
        for intensity in ("light", "normal", "strong"):
            key = (window_id, intensity)
            a = self._adoptions_active.get(key)
            if a is None or a.adopted_delta_ha == 0:
                continue
            # P10 acceptance closure: while the position ledger namespace is unsafe,
            # a restored adoption stays PERMANENTLY suspended — never re-activated,
            # no learned delta reaches effective behaviour.  Rechecked every cycle;
            # consumed evidence + history are preserved.
            if not self._ledger_namespace_safe(_LEDGER_POSITION):
                self._adoptions_active[key] = replace(
                    a, suspended=True, current_gate_reason="ledger_integrity_unsafe",
                    updated_at=now)
                continue
            # Per-intensity manual preference always wins → do not apply.
            if self._intensity_manual_pref(eff_ha, cfg_ha, intensity):
                self._adoptions_active[key] = replace(
                    a, suspended=True, current_gate_reason="manual_preference_active",
                    updated_at=now)
                continue
            # Applicability: current context compatible + current config generation.
            if a.config_generation != gen:
                self._adoptions_active[key] = replace(
                    a, suspended=True, current_gate_reason="config_generation_changed",
                    updated_at=now)
                continue
            if not self._adoption_context_compatible(a, ctx_family):
                self._adoptions_active[key] = replace(
                    a, suspended=True, current_gate_reason="context_incompatible",
                    updated_at=now)
                continue
            base = a.configured_target_ha
            if base is None:
                continue
            effective = clamp_position(base - abs(a.adopted_delta_ha))
            # Inject into exactly this intensity position.
            eb = wdi.effective_behavior
            internal = to_internal_position(effective)
            if intensity == "light":
                eb = replace(eb, light_shade_position=internal)
            elif intensity == "normal":
                eb = replace(eb, normal_shade_position=internal)
            else:
                eb = replace(eb, strong_shade_position=internal)
            wdi = replace(wdi, effective_behavior=eb)
            eff_ha[intensity] = effective  # experiment will test -5 from here
            control_applied = exec_cfg.active_control_enabled
            applied[intensity] = (a.adoption_id, control_applied, base, effective)
            self._adoptions_active[key] = replace(
                a, suspended=False, current_gate_reason=None,
                effective_target_ha=effective, last_validated_at=now,
                status=(ADOPT_STATUS_MONITORING if a.status == ADOPT_STATUS_ADOPTED else a.status),
                updated_at=now)
        if applied:
            self._cycle_adoption_applied[window_id] = applied
        return wdi

    def _experiment_need_allows(self, window_id, intensity, proposal, now) -> bool:
        """P8 experiment-need gate for P7 planning/activation."""
        key = (window_id, intensity)
        a = self._adoptions_active.get(key)
        if a is None:
            allowed, _ = evaluate_experiment_need(ExperimentNeedInput(
                has_adoption=False, stage=0, status="none", confirmed_stable=False,
                activated_at=None, repeated_underprotection=False,
                new_independent_supported_evidence=True, revalidation_required=False, now=now))
            return allowed
        confirmed_stable = a.status == ADOPT_STATUS_CONFIRMED
        repeated_under = a.monitoring.degraded_count >= 1
        # "New independent evidence" = a supported proposal exists AND at least one
        # terminal experiment for this (window,intensity) is not yet consumed.
        consumed = self._adoption_consumed_ids(key)
        ev = self._adoption_experiment_evidence(window_id, intensity)
        has_unconsumed = any(e.experiment_id not in consumed for e in ev)
        new_evidence = proposal is not None and has_unconsumed
        allowed, _ = evaluate_experiment_need(ExperimentNeedInput(
            has_adoption=True, stage=a.stage, status=a.status,
            confirmed_stable=confirmed_stable, activated_at=a.activated_at,
            repeated_underprotection=repeated_under,
            new_independent_supported_evidence=new_evidence,
            revalidation_required=False, now=now))
        return allowed

    def _maybe_adopt(self, window_id: str, intensity: str, zone_id: str, now: datetime) -> None:
        """Create a first -5 pp adoption, or upgrade a confirmed/stable one to
        -10 pp, strictly from multiple fresh, exact, non-consumed P7 experiments."""
        # P10 acceptance fix: never activate adaptive authority while the position
        # consumed-ledger namespace is unsafe (consumed evidence integrity unknown).
        if not self._ledger_namespace_safe(_LEDGER_POSITION):
            return
        key = (window_id, intensity)
        existing = self._adoptions_active.get(key)
        # Cooldown after a prior rollback/rejection for this identity.
        cd = self._adoption_cooldown_for(key)
        if existing is None and cd is not None and _adoption_cooldown_active(cd, now):
            return

        if existing is None:
            stage = 1
        elif (existing.stage == 1 and existing.status == ADOPT_STATUS_CONFIRMED
              and existing.activated_at is not None
              and (now - existing.activated_at) >= timedelta(days=S2_STABILITY_DAYS)):
            stage = 2
        else:
            return  # stage-1 not yet confirmed/stable, or already stage-2

        gen = self._thermal_config_generation(zone_id)
        consumed = self._adoption_consumed_ids(key)
        evidence = self._adoption_experiment_evidence(window_id, intensity)
        # 3H: a deeper adoption must rest only on experiments that tested at least
        # the corresponding close-more magnitude (-5 → step≥5; -10 → step≥10), so
        # a -10 adoption can never be satisfied by -5-only evidence.
        _min_step = ADOPTION_STEP_HA if stage == 1 else 2 * ADOPTION_STEP_HA
        res = evaluate_adoption_evidence(
            evidence, stage=stage, consumed_ids=frozenset(consumed),
            config_generation=gen, min_experiment_step_ha=_min_step)
        if not res.sufficient:
            return

        # Configured base: for stage 1 use the latest experiment baseline (= config
        # when no adoption existed); for stage 2 keep the existing configured base.
        if existing is not None:
            configured = existing.configured_target_ha
        else:
            base_exp = None
            for e in self._experiment_history:
                if (e.window_id == window_id and e.intensity_level == intensity
                        and e.baseline_parameter_target_ha is not None):
                    if base_exp is None or (e.completed_at or e.updated_at) > (base_exp.completed_at or base_exp.updated_at):
                        base_exp = e
            configured = base_exp.baseline_parameter_target_ha if base_exp is not None else None
        if configured is None:
            return
        delta = -(ADOPTION_STEP_HA if stage == 1 else 2 * ADOPTION_STEP_HA)
        effective = clamp_position(configured + delta)
        if configured - effective < ADOPTION_MATERIALITY_HA:
            return

        window = self.windows.get(window_id)
        cg = self.cover_groups.get(window.cover_group_id) if window is not None else None
        cap = (self._get_or_detect_capability(cg.cover_ids[0])
               if cg is not None and cg.cover_ids else None)
        reliable_fb = bool(cap.has_reliable_position_feedback) if cap is not None else False
        tmodel = self._thermal_models.get(zone_id)
        contrib = self._contribution_models.get(window_id)
        _se, contrib_exp_elig = derive_eligibility(contrib, gen)
        exec_cfg = self.effective_zone_execution(zone_id)
        # Conservative window-level manual-preference check at creation (precise
        # per-intensity gating happens at apply time).
        try:
            _mp = self._target_position_adapter.get_adaptation_diagnostics(
                window_id, (self._adaptive_profiles.get(window_id).confidence_level
                            if self._adaptive_profiles.get(window_id) else "very_low"))
            mp_active = bool(_mp.get("target_adaptation_active", False))
        except Exception:
            # F7: fallback is fail-open (mp_active=False lets adoption proceed) —
            # kept as-is (no behavior change), logged so a persistent failure here
            # is distinguishable from a genuine "no manual preference" reading.
            _LOGGER.warning(
                "Learning: manual-preference check failed for adoption gating "
                "window=%s (non-fatal, treated as no-preference)", window_id)
            mp_active = False

        elig = evaluate_adoption_eligibility(AdoptionEligibilityInput(
            intensity_level=intensity, learning_enabled=exec_cfg.learning_enabled,
            active_control_required_now=False,
            active_control_enabled=exec_cfg.active_control_enabled,
            fully_automatic=getattr(window.behavior_mode, "name", "") == "FULLY_AUTOMATIC"
            if window is not None else False,
            manual_preference_active=mp_active, manual_override_active=False,
            safety_active=False, lifecycle_active=False, presence_absence_transition=False,
            config_generation_matches=True, contribution_current=contrib_exp_elig,
            attribution_quality=(ATTR_WINDOW_ISOLATED if contrib is not None else "unknown"),
            thermal_available=tmodel is not None,
            thermal_reliability=(tmodel.confidence if tmodel else 0.0),
            p6_p7_reference_present=True, reliable_position_feedback=reliable_fb,
            context_compatible=True, confounded=False,
            candidate_material_and_safe=True, evidence_sufficient=True, cooldown_active=False,
        ))
        if not elig.eligible:
            return

        new_consumed = tuple(sorted(set(consumed) | set(res.selected_experiment_ids)))
        fams = tuple(sorted(set(res.validated_context_families)
                            | (set(existing.validated_context_families) if existing else set())))
        primary_ctx = (existing.context_family if existing is not None
                       else (res.validated_context_families[0] if res.validated_context_families else "global"))
        src_exp = tuple(sorted(set(res.selected_experiment_ids)
                               | (set(existing.source_experiment_ids) if existing else set())))
        adoption = PersistentTargetAdoption(
            adoption_id=(existing.adoption_id if existing is not None else uuid.uuid4().hex),
            window_id=window_id, zone_id=zone_id, intensity_level=intensity,
            context_family=primary_ctx, validated_context_families=fams,
            configured_target_ha=configured, adopted_delta_ha=delta,
            effective_target_ha=effective, source_experiment_ids=src_exp,
            consumed_experiment_ids=new_consumed,
            created_at=(existing.created_at if existing is not None else now), updated_at=now,
            activated_at=(existing.activated_at if existing is not None else now),
            stage2_activated_at=(now if stage == 2 else None),
            last_validated_at=now, config_generation=gen, status=ADOPT_STATUS_ADOPTED,
            confidence=res.confidence, reliability=res.reliability,
            distinct_experiment_days=res.distinct_days,
            successful_experiment_count=res.improved_count + res.no_degradation_count,
            no_degradation_count=res.no_degradation_count,
            # Fresh monitoring phase begins for each newly activated stage.
            monitoring=AdoptionMonitoringState(monitoring_started_at=now),
        )
        self._adoptions_active[key] = adoption
        for _eid in res.selected_experiment_ids:
            _ce = next((e for e in self._experiment_history if e.experiment_id == _eid), None)
            self._consumed_ledger.record(
                _LEDGER_POSITION, _eid, _ce.created_at if _ce is not None else now)
        # P10: adoption activation + consumed-ledger mutation are important events.
        self._request_important_save()

    def _monitor_adoption(self, outcome) -> None:
        """Update monitoring for an active adoption from a production outcome and
        apply confirm/suspend/reduce/rollback/invalidate (robust evidence only)."""
        intensity = self._SHADE_INTENSITY.get(outcome.decided_state)
        if intensity is None:
            return
        key = (outcome.window_id, intensity)
        a = self._adoptions_active.get(key)
        if a is None or a.adopted_delta_ha == 0:
            return
        now = outcome.decision_timestamp or dt_util.utcnow()
        mo = outcome.multi_objective
        thermal_available = bool(mo and mo.thermal.available)
        thermal_score = mo.thermal.score if mo else None
        open_more = bool(mo and mo.preference.override_direction == "open_more")
        confounded = bool(mo and getattr(mo.reliability, "thermal_confounded", False))
        cls = classify_monitoring_outcome(
            thermal_available=thermal_available, thermal_score=thermal_score,
            confounded=confounded, open_more_rejection=open_more)
        new_mon = update_monitoring(
            a.monitoring, outcome_class=cls, open_more_rejection=open_more,
            day=now.date(), now=now)
        a = replace(a, monitoring=new_mon, updated_at=now,
                    degraded_count=new_mon.degraded_count,
                    preference_rejection_count=new_mon.preference_rejection_count)
        self._adoptions_active[key] = a

        exec_cfg = self.effective_zone_execution(a.zone_id)
        gen = self._thermal_config_generation(a.zone_id)
        action, reason = evaluate_monitoring_action(MonitoringActionInput(
            stage=a.stage, learning_enabled=exec_cfg.learning_enabled,
            config_generation_matches=(a.config_generation == gen), reference_valid=True,
            context_compatible=True, sensor_available=thermal_available,
            open_more_rejection_now=open_more, monitoring=new_mon))

        if action == ACTION_FULL_ROLLBACK:
            self._adoptions_active.pop(key, None)
            self._adoption_to_history(replace(
                a, status=ADOPT_STATUS_ROLLED_BACK, rollback_reason=reason,
                suspended=False, cooldown_until=rollback_cooldown_until(now), updated_at=now))
        elif action == ACTION_INVALIDATE:
            self._adoptions_active.pop(key, None)
            self._adoption_to_history(replace(
                a, status=ADOPT_STATUS_INVALIDATED, rollback_reason=reason, updated_at=now))
        elif action == ACTION_REDUCE_ONE_STEP and a.stage == 2:
            self._adoptions_active[key] = replace(
                a, adopted_delta_ha=-ADOPTION_STEP_HA,
                effective_target_ha=clamp_position(a.configured_target_ha - ADOPTION_STEP_HA),
                status=ADOPT_STATUS_REDUCED, rollback_reason=reason,
                monitoring=AdoptionMonitoringState(monitoring_started_at=now), updated_at=now)
        elif action == ACTION_TEMPORARY_SUSPEND:
            self._adoptions_active[key] = replace(
                a, suspended=True, current_gate_reason=reason, updated_at=now)
        else:  # retain → maybe confirm
            activated = a.stage2_activated_at if a.stage == 2 else a.activated_at
            if evaluate_confirmation(stage=a.stage, activated_at=activated,
                                     monitoring=new_mon, now=now):
                self._adoptions_active[key] = replace(a, status=ADOPT_STATUS_CONFIRMED, updated_at=now)
        self._mark_learning_dirty()

    def _suspend_zone_adoptions(self, zone_id: str, reason: str, now: datetime) -> None:
        for key, a in list(self._adoptions_active.items()):
            if a.zone_id == zone_id and not a.suspended:
                self._adoptions_active[key] = replace(
                    a, suspended=True, current_gate_reason=reason, updated_at=now)

    def _invalidate_unreferenced_adoptions(self, now: datetime) -> None:
        """P10 reference integrity: drop any restored adoption whose source/consumed
        experiment evidence is unresolvable (hard reference) → move to history as
        invalidated, never apply.  Provenance-only gaps (e.g. a missing shadow
        tombstone) are NOT a reason to invalidate.  Reason code from the validator."""
        entry_id = self.config_entry.entry_id
        # Hard source-experiment resolution: EVERY required source_experiment_id must
        # resolve to a restored experiment (active or terminal history).  The consumed
        # ledger only proves prior consumption — it is NOT accepted as resolution.
        pos_resolvable = {
            e.experiment_id for e in self._experiment_history
        } | {e.experiment_id for e in self._experiments_active.values()}
        pos = _validate_adoptions(
            list(self._adoptions_active.values()),
            owner_entry_id=entry_id, current_entry_id=entry_id,
            resolvable_experiment_ids=pos_resolvable)
        for key, a in list(self._adoptions_active.items()):
            if a.adoption_id in pos.invalid_ids:
                self._adoptions_active.pop(key, None)
                self._adoption_to_history(replace(
                    a, status=ADOPT_STATUS_INVALIDATED,
                    rollback_reason=f"reference:{pos.reason_codes.get(a.adoption_id, 'invalid')}",
                    updated_at=now))

    def _adoption_to_history(self, adoption) -> None:
        self._adoption_history.append(adoption)
        per_key: dict = {}
        for h in self._adoption_history:
            per_key.setdefault(h.adoption_key, []).append(h)
        trimmed: list = []
        for _k, items in per_key.items():
            trimmed.extend(items[-ADOPTION_HISTORY_PER_WINDOW:])
        trimmed.sort(key=lambda h: (h.updated_at or h.created_at))
        self._adoption_history = trimmed

    def adoption_diagnostics(self, window_id: str) -> dict:
        """Privacy-safe per-window adoption diagnostics (one entry per intensity
        with an active adoption; plus the latest terminal otherwise)."""
        window = self.windows.get(window_id)
        zone_id = window.zone_id if window is not None else ""
        exec_cfg = self.effective_zone_execution(zone_id) if zone_id else ZoneExecutionConfig()
        gate = None
        if not exec_cfg.learning_enabled:
            gate = "learning_mode_required"
        out: dict = {"learning_mode_gate": gate, "intensities": {}}
        for intensity in ("light", "normal", "strong"):
            a = self._adoptions_active.get((window_id, intensity))
            if a is None:
                continue
            out["intensities"][intensity] = {
                "adoption_status": a.status, "adoption_id": a.adoption_id,
                "adopted_delta_ha": a.adopted_delta_ha,
                "effective_adopted_target_ha": a.effective_target_ha,
                "source_experiment_count": len(a.source_experiment_ids),
                "source_experiment_days": a.distinct_experiment_days,
                "adoption_confidence": round(a.confidence, 3),
                "adoption_reliability": round(a.reliability, 3),
                "monitoring_outcome_count": a.monitoring.outcome_count,
                "monitoring_degraded_count": a.monitoring.degraded_count,
                "preference_rejection_count": a.preference_rejection_count,
                "current_gate_reason": a.current_gate_reason, "suspended": a.suspended,
                "rollback_reason": a.rollback_reason,
                "cooldown_remaining_days": (
                    round((a.cooldown_until - dt_util.utcnow()).total_seconds() / 86400.0, 1)
                    if a.cooldown_until is not None else None),
            }
        if not out["intensities"]:
            out["adoption_status"] = "none"
        return out

    def _adoptions_storage(self) -> list:
        out = [a.to_dict() for a in self._adoptions_active.values()]
        out.extend(a.to_dict() for a in self._retain_terminal_history(self._adoption_history))
        return out

    # ------------------------------------------------------------------
    # P9A — Strategy foundation (observe / recommend / diagnostics)
    # ------------------------------------------------------------------

    def _strategy_observe(self, *, window, window_id, wdi, exposure_wm2, in_solar_sector,
                          current_state, outdoor_temp, solar_resolution, now) -> None:
        """Compute a non-authoritative ShadingStrategyCandidate for diagnostics."""
        eb = wdi.effective_behavior
        ctx = self._experiment_context_family(now, outdoor_temp, exposure_wm2)
        tmodel = self._thermal_models.get(window.zone_id)
        trust_level = getattr(solar_resolution, "forecast_trust_level", "forecast_unavailable")
        fc = ForecastLoadFeatures(
            available=(trust_level != "forecast_unavailable"), trust_level=trust_level)
        state_name = current_state.value if hasattr(current_state, "value") else str(current_state)
        cand = resolve_strategy(StrategyResolverInput(
            window_id=window_id, zone_id=window.zone_id, context_family=ctx,
            current_state=state_name, in_solar_sector=in_solar_sector,
            measured_exposure_wm2=exposure_wm2,
            light_threshold_wm2=eb.light_shade_threshold_wm2,
            normal_threshold_wm2=eb.normal_shade_threshold_wm2,
            strong_threshold_wm2=eb.strong_shade_threshold_wm2,
            forecast=fc,
            confidence=(tmodel.confidence if tmodel else 0.0),
            reliability=(tmodel.confidence if tmodel else 0.0)))
        self._strategy_candidates[window_id] = cand

    def _classify_outcome_insufficiency(self, outcome) -> None:
        """Best-effort thermal-insufficiency cause for diagnostics (observe only)."""
        mo = outcome.multi_objective
        if mo is None or not mo.thermal.available or not mo.thermal.insufficient_response:
            return
        contrib = self._contribution_models.get(outcome.window_id)
        attribution = (ATTR_WINDOW_ISOLATED if contrib is not None else "unknown")
        cause, follow_up = classify_thermal_insufficiency(InsufficiencyInput(
            thermal_available=True, confounded=bool(getattr(mo.reliability, "thermal_confounded", False)),
            shade_was_active=True, insufficient_response=True, attribution_quality=attribution,
            onset_reached=bool(mo.thermal.response_onset_detected),
            shade_was_timely=True, at_max_intensity=(outcome.decided_state == ShadingState.STRONG_SHADE),
            load_duration_long=False, outdoor_or_internal_dominant=False))
        self._last_thermal_cause[outcome.window_id] = (cause, follow_up)

    def apply_config_change_invalidation(
        self, zone_id: str, change_type: str, now: datetime
    ) -> tuple:
        """P10: differentiated config-change invalidation with REAL runtime effect.

        Uses the typed invalidation matrix (engines/config_invalidation) to decide
        per scope whether learned position/strategy authority for *zone_id* is
        suspended or invalidated.  The generic config_generation gate remains the
        final safety net; this is the precise, reason-coded layer above it.  Marks
        learning dirty and requests a near-immediate save.  Returns the applied
        (scope, action, reason) directives for diagnostics/tests."""
        plan = _classify_config_change(change_type)
        applied: list = []
        for d in plan.directives:
            if d.scope == _CI_SCOPE_POSITION and d.action in (_CI_SUSPEND, _CI_INVALIDATE):
                if d.action == _CI_INVALIDATE:
                    self._abort_zone_experiment(zone_id, f"config:{d.reason}", now)
                self._suspend_zone_adoptions(zone_id, d.reason, now)
                applied.append((d.scope, d.action, d.reason))
        if applied:
            self._request_important_save()
        return tuple(applied)

    def _ledger_namespace_safe(self, namespace: str) -> bool:
        """P10 acceptance fix: adaptive authority for a namespace is permitted only
        while its consumed-ledger integrity is safe (valid or legitimately missing).
        Corruption/unsupported/owner-mismatch ⇒ unsafe ⇒ no evidence-consuming
        adaptive authority (deterministic baseline control is unaffected)."""
        return self._ledger_integrity.is_safe(namespace)

    def _enforce_ledger_integrity(self, now: datetime) -> int:
        """Suspend restored adaptive authority for any UNSAFE ledger namespace.

        Position-namespace unsafe ⇒ suspend all position adoptions + abort active
        position experiments.  Consumed evidence is never released; baseline
        control stays."""
        blocked = 0
        if not self._ledger_namespace_safe(_LEDGER_POSITION):
            for key, a in list(self._adoptions_active.items()):
                if not getattr(a, "suspended", False):
                    self._adoptions_active[key] = replace(
                        a, suspended=True,
                        current_gate_reason="ledger_integrity_unsafe", updated_at=now)
                    blocked += 1
            for zid, exp in list(self._experiments_active.items()):
                self._abort_zone_experiment(zid, "ledger_integrity_unsafe", now)
                blocked += 1
        if blocked:
            self._mark_learning_dirty()
            self._request_important_save()
        return blocked

    def _apply_config_diff_on_restore(self, prev_snapshot: dict, now: datetime) -> list:
        """P10: typed config-change invalidation across a restart/reload.

        Diffs the persisted PREVIOUS normalised config snapshot against the current
        one and routes each real change through the matrix (geometry/cover/sensor/
        forecast/behaviour/targets) or direct cleanup (window removal).  First setup
        (no previous snapshot) and an unchanged restart produce zero changes, so
        neither fabricates an invalidation.  The config_generation gate remains the
        final safety net.  Returns the applied ConfigChange list (for diagnostics)."""
        if not prev_snapshot:
            return []
        # P10: never compute typed changes from a corrupt snapshot — that could
        # fake an orientation/cover/sensor change.  The config_generation gate
        # remains the safety net; record structured diagnostics.
        from .engines.restore_validation import validate_config_snapshot
        ok, reasons = validate_config_snapshot(prev_snapshot)
        if not ok:
            self._restore_diagnostics = dict(self._restore_diagnostics or {})
            self._restore_diagnostics.setdefault("invalid_records_by_section", {})
            self._restore_diagnostics["invalid_records_by_section"]["config_snapshot"] = (
                sum(reasons.values()))
            return []
        current = self._build_config_snapshot()
        changes = _diff_config_snapshots(prev_snapshot, current)
        for ch in changes:
            if ch.change_type == _CI_CHANGE_WINDOW_REMOVAL:
                self._cleanup_removed_window(ch.window_id, now)
                continue
            self.apply_config_change_invalidation(ch.zone_id, ch.change_type, now)
            # Geometry / cover replacement / feedback loss also interrupt the single
            # active experiment of that window's zone (inconclusive, logical rollback).
            if ch.change_type in (
                _CI_CHANGE_ORIENTATION, _CI_CHANGE_COVER, _CI_CHANGE_FEEDBACK_LOSS,
            ) and ch.zone_id:
                self._abort_zone_experiment(
                    ch.zone_id, f"config:{ch.change_type}", now)
            if ch.change_type in (_CI_CHANGE_ORIENTATION, _CI_CHANGE_COVER) and ch.window_id:
                self._invalidate_window_adoptions(
                    ch.window_id, f"config:{ch.change_type}", now)
        if changes:
            self._request_important_save()
        return changes

    def _cleanup_removed_window(self, window_id: str, now: datetime) -> None:
        """P10: a removed window leaves no orphan runtime/persisted authority.

        Active adoptions/shadows for the window go to terminal history (invalidated);
        the zone's active experiment for this window is aborted; the pending outcome
        is dropped.  Consumed-ledger evidence stays protected (never reusable)."""
        if not window_id:
            return
        for key, a in list(self._adoptions_active.items()):
            if getattr(a, "window_id", None) == window_id:
                self._adoptions_active.pop(key, None)
                self._adoption_to_history(replace(
                    a, status=ADOPT_STATUS_INVALIDATED,
                    rollback_reason="window_removed", updated_at=now))
        for key in [k for k, p in self._shadow_active.items()
                    if getattr(p, "window_id", None) == window_id]:
            self._shadow_active.pop(key, None)
        for zid, exp in list(self._experiments_active.items()):
            if getattr(exp, "window_id", None) == window_id:
                self._abort_zone_experiment(zid, "window_removed", now)
        try:
            self._pending_outcomes.remove(window_id)
        except Exception:
            pass
        # No orphaned interruption marker may survive the window's removal --
        # any (window_id, decision_timestamp) key for this window is dropped,
        # not just the one tied to whatever pending happened to be present.
        for key in [k for k in self._interrupted_decision_keys if k[0] == window_id]:
            self._interrupted_decision_keys.discard(key)
        self._request_important_save()

    def _shadow_proposals_storage(self) -> list:
        out = [p.to_dict() for p in self._shadow_active.values()]
        out.extend(p.to_dict() for p in self._retain_terminal_history(self._shadow_history))
        return out

    def _contribution_models_storage(self) -> dict:
        return {w: m.to_dict() for w, m in self._contribution_models.items()}

    def _contribution_evidence_storage(self) -> dict:
        return {w: [e.to_dict() for e in lst] for w, lst in self._contribution_evidence.items()}

    def _thermal_models_storage(self) -> dict:
        return {z: m.to_dict() for z, m in self._thermal_models.items()}

    def _thermal_observations_storage(self) -> dict:
        return {
            z: [o.to_dict() for o in lst]
            for z, lst in self._thermal_observations.items()
        }

    def _thermal_config_generation(self, zone_id: str) -> int:
        """Monotonic generation that changes when the zone's temperature SENSOR
        configuration changes (not on unrelated per-window config)."""
        fp = compute_config_fingerprint(
            {"thermal_sensors": sorted(self._indoor_temperature_sensor_ids)}
        )
        gen, _changed = self._config_generation_tracker.observe(f"thermal::{zone_id}", fp)
        return gen

    _THERMAL_FALLBACK_REASONS = frozenset(
        {"cold_start_fallback", "low_confidence_diagnostic", "no_temperature_fallback"}
    )

    def _thermal_select_window(
        self, zone_id: str, *, outdoor: float | None, exposure: float | None,
        temperature_available: bool, now: datetime,
    ) -> tuple[int, bool, float | None]:
        """P4 active authority: choose the outcome observation window (minutes).

        Returns (window_minutes, authority_applied, model_confidence).
        Cold-start / low-confidence / no-temperature → fixed 30-min fallback
        with authority_applied=False (unchanged behavior).
        """
        model = self._thermal_models.get(zone_id)
        ctx = thermal_context_key(now, outdoor, exposure)
        window, reason = select_observation_window(
            model, ctx, temperature_available=temperature_available
        )
        authority = reason not in self._THERMAL_FALLBACK_REASONS
        confidence = model.confidence if model is not None else None
        return window, authority, confidence

    def _thermal_maturity_for(self, zone_id: str, pending, now: datetime):
        """Build the P4 ThermalMaturityInput for a TIMEOUT resolution."""
        from .engines.outcome_resolution import (
            ThermalMaturityInput, MATURITY_MATURE, MATURITY_MAXIMUM_REACHED,
            MATURITY_IMMATURE,
        )
        from .engines.thermal_response_engine import (
            detect_response_onset, MAX_OBSERVATION_MIN,
        )

        authority = getattr(pending, "thermal_authority_applied", False)
        window = getattr(pending, "indoor_temp_outcome_delay_min", _OUTCOME_OBSERVATION_DELAY_MIN)
        conf = getattr(pending, "thermal_confidence_at_decision", None)
        duration = (now - pending.decision_timestamp).total_seconds() / 60.0

        acc = self._thermal_open.get(zone_id)
        samples = tuple(acc["samples"]) if acc else ()
        onset = detect_response_onset(samples, solar_exposure=pending.solar_exposure_at_decision)
        stable = onset is not None

        if window >= MAX_OBSERVATION_MIN:
            maturity, reason = MATURITY_MAXIMUM_REACHED, "maximum_window"
        elif not authority:
            maturity, reason = MATURITY_MATURE, "fallback_window"   # legacy 30-min
        elif window < _OUTCOME_OBSERVATION_DELAY_MIN:
            if stable:
                maturity, reason = MATURITY_MATURE, "learned_window_stable_early"
            else:
                maturity, reason = MATURITY_IMMATURE, "learned_window_unstable_early"
        else:
            maturity, reason = MATURITY_MATURE, "learned_window"

        return ThermalMaturityInput(
            authority_applied=authority, selected_window_minutes=window,
            model_confidence_at_decision=conf, response_onset_detected=stable,
            response_onset_minutes=onset, stable_trend_detected=stable,
            resolution_reason=reason, maturity=maturity,
        )

    def _thermal_start_or_extend(
        self, zone_id: str, decision_id: str | None, *, now: datetime,
        indoor: float | None, outdoor: float | None, exposure: float | None,
        target_ha: int | None, shading_state: str,
    ) -> None:
        """Open a per-zone thermal observation, or attach a concurrent window's
        decision_id to the open one (zone-shared event, single observation)."""
        if decision_id is None:
            return
        reading = self._read_zone_temperature()
        gen = self._thermal_config_generation(zone_id)
        acc = self._thermal_open.get(zone_id)
        if acc is not None and acc.get("config_generation") == gen:
            acc["decision_ids"].add(decision_id)   # zone-shared — no new observation
            return
        # Start a fresh observation window for the zone.
        if reading.value is not None:
            self._thermal_prev_zone_temp[zone_id] = reading.value
        self._thermal_open[zone_id] = {
            "started_at": now,
            "indoor_start": indoor,
            "outdoor_start": outdoor,
            "solar_start": exposure,
            "target_before": target_ha,
            "shading_state": shading_state,
            "decision_ids": {decision_id},
            "samples": [(0, indoor)] if indoor is not None else [],
            "source_kind": reading.source_kind,
            "valid_sensor_count": reading.valid_count,
            "configured_sensor_count": reading.configured_count,
            "aggregation_method": reading.aggregation_method,
            "reliability_factor": source_reliability_factor(reading),
            "config_generation": gen,
            "context_key": thermal_context_key(now, outdoor, exposure),
            "window_facts": {},        # P5: per-window event facts (sticky)
            "material_windows": set(),  # P5: windows with a material change this observation
        }

    def _thermal_sample(self, zone_id: str, now: datetime) -> None:
        """Append one sparse zone-temperature sample to the open observation
        (once per zone per cycle, bounded, decimated)."""
        if self._thermal_sampled_cycle.get(zone_id) == self._cycle_counter:
            return
        self._thermal_sampled_cycle[zone_id] = self._cycle_counter
        acc = self._thermal_open.get(zone_id)
        if acc is None:
            return
        # Invalidate on sensor-config change.
        if self._thermal_config_generation(zone_id) != acc.get("config_generation"):
            self._thermal_open.pop(zone_id, None)
            return
        reading = self._read_zone_temperature()
        if reading.value is None:
            return
        self._thermal_prev_zone_temp[zone_id] = reading.value
        offset = int(round((now - acc["started_at"]).total_seconds() / 60.0))
        samples: list = acc["samples"]
        samples.append((offset, reading.value))
        if len(samples) > _THERMAL_SAMPLE_CAP:
            # Keep first, last, and a decimated middle.
            acc["samples"] = [samples[0]] + samples[-(_THERMAL_SAMPLE_CAP - 1):]

    def _thermal_mark_material_window(self, zone_id: str, window_id: str) -> None:
        """Mark a window as having a material change during the open zone obs."""
        acc = self._thermal_open.get(zone_id)
        if acc is not None:
            acc.setdefault("material_windows", set()).add(window_id)

    def _thermal_record_window_facts(
        self, zone_id: str, window_id: str, *, command_status: str,
        harmonized: bool, has_reliable_feedback: bool, active_control: bool,
        observed_position_internal: int | None, target_internal: int | None,
    ) -> None:
        """Capture/merge per-window event facts into the open zone observation
        (sticky material/external flags; latest positions/status)."""
        acc = self._thermal_open.get(zone_id)
        if acc is None:
            return
        material = window_id in acc.get("material_windows", set())
        wf: dict = acc.setdefault("window_facts", {})
        f = wf.get(window_id)
        if f is None:
            f = {
                "material": False, "command_status": "none", "harmonized": False,
                "has_reliable_feedback": has_reliable_feedback, "active_control": active_control,
                "start_position": observed_position_internal, "end_position": observed_position_internal,
                "target": target_internal, "external_movement": False,
            }
            wf[window_id] = f
        # Sticky material/harmonized; latest status/positions.
        f["material"] = f["material"] or material
        f["harmonized"] = f["harmonized"] or harmonized
        if command_status == "sent":
            f["command_status"] = "sent"
        elif f["command_status"] != "sent":
            f["command_status"] = command_status
        f["has_reliable_feedback"] = has_reliable_feedback
        f["active_control"] = active_control
        if target_internal is not None:
            f["target"] = target_internal
        # External movement: position moved materially in a cycle with no command.
        if observed_position_internal is not None and f["end_position"] is not None:
            moved = abs(observed_position_internal - f["end_position"])
            if not material and command_status != "sent" and moved >= 3:
                f["external_movement"] = True
        if observed_position_internal is not None:
            f["end_position"] = observed_position_internal

    def _thermal_finalize(self, outcome: DecisionOutcome) -> None:
        """On a resolved outcome, build a thermal observation when usable and
        recompute the zone model; otherwise drop the (confounded) zone window."""
        window = self.windows.get(outcome.window_id)
        if window is None:
            return
        zone_id = window.zone_id
        acc = self._thermal_open.get(zone_id)
        if acc is None or outcome.decision_id not in acc["decision_ids"]:
            return

        mo = outcome.multi_objective
        gen = self._thermal_config_generation(zone_id)
        interrupted = (outcome.window_id, outcome.decision_timestamp) in self._interrupted_decision_keys
        usable = (
            mo is not None and mo.thermal.available
            and acc.get("config_generation") == gen
            and not interrupted
        )
        # Dedupe: at most one observation per zone per cycle (multi-window event).
        already = self._thermal_last_obs_cycle.get(zone_id) == self._cycle_counter

        if usable and not already:
            now = outcome.evaluation_timestamp or acc["started_at"]
            # Circularity guard: an early (<30 min) learned-window observation
            # trains the model with reduced weight vs a full-length observation.
            _obs_reliability = acc["reliability_factor"]
            _dur = mo.thermal.actual_observation_duration_minutes
            if (mo.thermal.thermal_model_authority_applied and _dur is not None
                    and _dur < _OUTCOME_OBSERVATION_DELAY_MIN):
                _obs_reliability *= 0.6
            # P5: conservative window attribution (may upgrade zone_shared →
            # window_candidate / window_isolated under the strict solo gate).
            mature = mo.thermal.thermal_maturity in ("mature", "maximum_reached")
            _attr = self._classify_zone_attribution(
                zone_id, acc, thermal_available=True, thermal_mature=mature,
                thermal_reliability=mo.reliability.thermal,
                confounded=mo.confounders.thermal_confounded,
            )
            # Real current outdoor temperature at finalization (descriptive
            # metadata; recompute_model does not use the start→end delta).
            _outdoor_now = self._read_normalized_temperature_c(
                self._outdoor_temperature_sensor_id, "temperature")
            obs = ThermalResponseObservation(
                zone_id=zone_id,
                decision_ids=tuple(sorted(acc["decision_ids"])),
                started_at=acc["started_at"], ended_at=now,
                observation_duration_min=(now - acc["started_at"]).total_seconds() / 60.0,
                indoor_start=acc["indoor_start"], indoor_end=outcome.indoor_temp_outcome_c,
                indoor_samples=tuple(acc["samples"]),
                outdoor_start=acc["outdoor_start"],
                outdoor_end=(_outdoor_now if _outdoor_now is not None
                             else acc["outdoor_start"]),
                solar_start=acc["solar_start"], solar_end=acc["solar_start"],
                shading_state=acc["shading_state"],
                target_before_ha=acc["target_before"], target_after_ha=acc["target_before"],
                thermal_available=True, thermal_score=mo.thermal.score,
                thermal_direction=mo.thermal.observed_direction,
                attribution_quality=_attr.attribution_quality,
                source_kind=acc["source_kind"],
                valid_sensor_count=acc["valid_sensor_count"],
                configured_sensor_count=acc["configured_sensor_count"],
                aggregation_method=acc["aggregation_method"],
                reliability=_obs_reliability,
                context_key=acc["context_key"], confounded=False,
                config_generation=gen,
            )
            lst = self._thermal_observations.setdefault(zone_id, [])
            lst.append(obs)
            if len(lst) > _THERMAL_OBS_CAP_PER_ZONE:
                del lst[0]
            self._thermal_models[zone_id] = recompute_model(
                zone_id, lst, now, config_generation=gen,
                previous=self._thermal_models.get(zone_id),
            )
            self._thermal_last_obs_cycle[zone_id] = self._cycle_counter
            # P5: record contribution evidence + recompute contribution models.
            try:
                self._update_contribution(zone_id, acc, _attr, mo, now, gen)
            except Exception:
                _LOGGER.warning("Learning: contribution update failed for %s (non-fatal)", zone_id)
            # P6: shadow proposal (analysis only; never applied).
            try:
                self._maybe_shadow(zone_id, acc, mo, _attr, now, gen)
            except Exception:
                _LOGGER.warning("Learning: shadow update failed for %s (non-fatal)", zone_id)
            self._mark_learning_dirty()
        # Whether usable or not, the zone window is now closed.
        self._thermal_open.pop(zone_id, None)

    _SHADE_INTENSITY = {
        ShadingState.LIGHT_SHADE: "light",
        ShadingState.NORMAL_SHADE: "normal",
        ShadingState.STRONG_SHADE: "strong",
    }

    def _maybe_shadow(self, zone_id: str, acc: dict, mo, attr, now: datetime, gen: int) -> None:
        """P6: compute/observe a close-more shadow candidate (analysis only).

        Read-only: never writes back to WDI/TierDecision/harmonization/dispatch.
        """
        if attr.attribution_quality not in (ATTR_WINDOW_ISOLATED, "window_candidate"):
            return
        wid = attr.candidate_window_id
        if wid is None or wid not in self.windows:
            return
        try:
            state = ShadingState(acc["shading_state"])
        except ValueError:
            return
        intensity = self._SHADE_INTENSITY.get(state)
        if intensity is None:
            return
        real_applied = acc.get("target_before")
        if real_applied is None:
            return
        window = self.windows[wid]
        parts = acc["context_key"].split("|")
        context_family = f"{parts[0]}|{parts[-1]}"
        key = (wid, intensity, context_family)

        # Manual preference detection (conservative: an active learned preference
        # blocks an extra shadow step → no double application).
        _conf_level = (
            self._adaptive_profiles.get(wid).confidence_level
            if self._adaptive_profiles.get(wid) is not None else "very_low"
        )
        try:
            _mp_diag = self._target_position_adapter.get_adaptation_diagnostics(wid, _conf_level)
            mp_active = bool(_mp_diag.get("target_adaptation_active", False))
        except Exception:
            # F7: same fail-open fallback as the adoption-gating site above —
            # behavior unchanged, now logged for diagnosability.
            _LOGGER.warning(
                "Learning: manual-preference check failed for shadow gating "
                "window=%s (non-fatal, treated as no-preference)", wid)
            mp_active = False

        shadow_eligible = derive_eligibility(self._contribution_models.get(wid), gen)[0]
        elig = evaluate_shadow_eligibility(ShadowEligibilityInput(
            intensity_level=intensity, observation_mode=True,
            fully_automatic=getattr(window.behavior_mode, "name", "") == "FULLY_AUTOMATIC",
            safety_active=mo.confounders.safety_event,
            manual_override_active=mo.confounders.manual_override,
            lifecycle_active=state in (ShadingState.NIGHT_CLOSED,),
            presence_absence_transition=mo.confounders.presence_absence_transition,
            thermal_available=mo.thermal.available,
            thermal_mature=mo.thermal.thermal_maturity in ("mature", "maximum_reached"),
            thermal_reliability=mo.reliability.thermal,
            attribution_quality=attr.attribution_quality,
            contribution_shadow_eligible=shadow_eligible,
            config_generation_matches=True,
            p5_reference_valid=wid in self._contribution_models,
            manual_preference_active=mp_active,
            manual_preference_open_more=False,
            confounded=mo.confounders.thermal_confounded,
        ))
        if not elig.eligible:
            # Pause an existing proposal; do not invalidate on transient gates.
            existing = self._shadow_active.get(key)
            if existing is not None:
                self._shadow_active[key] = replace(
                    existing, block_reason=elig.block_reason, updated_at=now)
            return

        # Candidate reason (defensible signals only).
        reason = compute_candidate_reason(CandidateReasonInput(
            thermal_available=mo.thermal.available,
            thermal_mature=mo.thermal.thermal_maturity in ("mature", "maximum_reached"),
            shade_state_active=True,
            insufficient_response=mo.thermal.insufficient_response,
            thermal_score=mo.thermal.score,
            sufficient_solar_load=(acc.get("solar_start") or 0.0) >= 150.0,
            shade_was_timely_active=True,
            contribution_present=True,
            close_more_preference=False,
        ))
        if reason is None:
            return

        # Pure dry-run through the REAL clamp functions.
        cg = self.cover_groups.get(window.cover_group_id)
        hw = default_hardware_settings(cg.hardware_type) if cg is not None else {}
        cand = compute_shadow_candidate(
            current_authoritative_target_ha=real_applied,
            real_applied_target_ha=real_applied,
            configured_base_target_ha=real_applied,
            new_state=state,
            daytime_min_ha=hw.get("daytime_min_open_position_ha"),
            ahb_position_ha=hw.get("anti_heat_buildup_position_ha"),
            ahb_enabled=False,
            hardware_type=(cg.hardware_type if cg is not None else CoverHardwareType.GENERIC),
            in_solar_sector=True,
            effective_exposure_wm2=acc.get("solar_start"),
        )
        if not cand.valid:
            return

        # Dedup: update existing proposal for the key, else create.
        existing = self._shadow_active.get(key)
        negative = mo.thermal.score is not None and mo.thermal.score < 0
        prev_eval = existing.evaluation if existing is not None else ShadowEvaluation()
        neg_count = prev_eval.negative_baseline_outcomes + (1 if negative else 0)
        comparable = prev_eval.comparable_baseline_outcomes + 1
        # distinct-day tracking (RAM side index; count persists on the proposal).
        day_key = (key, now.date())
        days = prev_eval.distinct_days
        if not hasattr(self, "_shadow_day_seen"):
            self._shadow_day_seen = set()
        if day_key not in self._shadow_day_seen:
            self._shadow_day_seen.add(day_key)
            days += 1
        # T12: shares the same evidence-maturity ramp as Global Confidence (G)
        # in ConfidenceEngine — ONE formula for "confidence from evidence
        # quantity", not two independently maintained copies.
        confidence = compute_sample_maturity_confidence(
            neg_count, count_target=8.0, distinct_days=days, day_target=3.0,
        )
        evaluation = ShadowEvaluation(
            comparable_baseline_outcomes=comparable,
            negative_baseline_outcomes=neg_count,
            neutral_baseline_outcomes=prev_eval.neutral_baseline_outcomes + (0 if negative else 1),
            contradictory_outcomes=prev_eval.contradictory_outcomes,
            distinct_days=days, context_consistency=1.0,
            candidate_direction_consistency=1.0, preference_support=False,
            preference_veto=False, confidence=confidence,
        )
        status = evaluate_supported_status(
            evaluation, attribution_quality=attr.attribution_quality, preference_veto=False)
        evaluation = replace(evaluation, status=status)

        contrib = self._contribution_models.get(wid)
        proposal = ShadowProposal(
            shadow_id=(existing.shadow_id if existing is not None else uuid.uuid4().hex),
            window_id=wid, zone_id=zone_id, intensity_level=intensity,
            context_family=context_family,
            created_at=(existing.created_at if existing is not None else now), updated_at=now,
            configured_intensity_target_ha=real_applied,
            current_authoritative_intensity_target_ha=real_applied,
            shadow_parameter_target_ha=cand.shadow_parameter_target_ha,
            real_applied_target_ha=real_applied,
            shadow_final_candidate_target_ha=cand.shadow_final_candidate_target_ha,
            net_shadow_delta_vs_real_ha=cand.net_delta_vs_real_ha,
            proposal_reason=reason,
            evidence_sources=("thermal", "contribution"),
            source_decision_ids=tuple(sorted(acc["decision_ids"]))[:10],
            attribution_quality=attr.attribution_quality,
            contribution_index=(contrib.normalized_relative_contribution_index if contrib else None),
            contribution_confidence=(contrib.confidence if contrib else None),
            config_generation=gen, status=status, evaluation=evaluation,
        )
        self._shadow_active[key] = proposal
        # P10: upsert a compact provenance tombstone for this shadow (durable even
        # if the full proposal is later pruned).  Never creates runtime authority.
        self._upsert_shadow_tombstone(
            _TOMB_POSITION, shadow_id=proposal.shadow_id, window_id=wid,
            parameter_family=intensity, context_family=context_family,
            config_generation=gen,
            confidence=getattr(evaluation, "confidence", 0.0) or 0.0,
            reliability=attr.attribution_quality if isinstance(attr.attribution_quality, (int, float)) else 0.0,
            terminal_status=status, now=now)

    def _upsert_shadow_tombstone(
        self, kind: str, *, shadow_id: str, window_id: str, parameter_family: str,
        context_family: str, config_generation: int, confidence: float,
        reliability: float, terminal_status: str, now: datetime,
    ) -> None:
        """Create/refresh a compact tombstone (separate position/strategy namespace
        via *kind*).  No full shadow payload; bounded by _prune_shadow_tombstones."""
        if not shadow_id:
            return
        tkey = (kind, shadow_id)
        existing = self._shadow_tombstones.get(tkey)
        created = existing.created_at if existing is not None else now
        self._shadow_tombstones[tkey] = ShadowTombstone(
            shadow_id=shadow_id, kind=kind, window_id=window_id,
            parameter_family=parameter_family, context_family=context_family,
            config_generation=config_generation, created_at=created,
            expires_at=created + timedelta(days=_TOMB_AGE_DAYS),
            confidence=float(confidence), reliability=float(reliability),
            terminal_status=terminal_status)

    def _referenced_shadow_ids(self) -> set:
        """Shadow ids that an active experiment/adoption still references → their
        tombstones must never be pruned (provenance must stay resolvable)."""
        refs: set = set()
        for a in self._adoptions_active.values():
            refs.update(getattr(a, "source_shadow_ids", ()) or ())
        for p in self._shadow_active.values():
            sid = getattr(p, "shadow_id", None)
            if sid:
                refs.add(sid)
        return refs

    def _prune_shadow_tombstones(self, now: datetime, max_count: int = 1000) -> None:
        """Age + count bound the tombstone collection; referenced tombstones are
        always retained even past the age/count limits."""
        refs = self._referenced_shadow_ids()
        kept: dict = {}
        droppable: list = []
        for tkey, t in self._shadow_tombstones.items():
            if t.shadow_id in refs:
                kept[tkey] = t  # referenced → protected
            elif t.expires_at is not None and t.expires_at <= now:
                continue        # unreferenced + expired → prune
            else:
                droppable.append((tkey, t))
        # Count cap on the surviving unreferenced set (newest kept).
        droppable.sort(key=lambda kt: kt[1].created_at or now)
        budget = max(0, max_count - len(kept))
        for tkey, t in droppable[-budget:] if budget else []:
            kept[tkey] = t
        self._shadow_tombstones = kept

    def _classify_zone_attribution(
        self, zone_id: str, acc: dict, *, thermal_available: bool,
        thermal_mature: bool, thermal_reliability: float, confounded: bool,
    ):
        """Build WindowEventFacts from the accumulator and run the solo gate."""
        facts = []
        for wid, f in acc.get("window_facts", {}).items():
            facts.append(WindowEventFacts(
                window_id=wid, material_change=f["material"],
                command_status=f["command_status"],
                has_reliable_feedback=f["has_reliable_feedback"],
                active_control=f["active_control"],
                start_position_internal=f["start_position"],
                end_position_internal=f["end_position"],
                target_internal=f["target"], harmonized=f["harmonized"],
                external_movement_detected=f["external_movement"],
            ))
        return classify_window_attribution(
            facts, thermal_available=thermal_available, thermal_mature=thermal_mature,
            thermal_reliability=thermal_reliability, confounded=confounded,
        )

    def _update_contribution(self, zone_id, acc, attr, mo, now, gen) -> None:
        """Append per-window evidence and recompute the zone's contribution models."""
        signal = mo.thermal.score
        # Evidence: one record per contributing window (shared keeps all).
        for wid in attr.contributing_window_ids:
            f = acc.get("window_facts", {}).get(wid, {})
            ev = WindowContributionEvidence(
                window_id=wid, zone_id=zone_id, decision_id=None,
                observation_decision_ids=tuple(sorted(acc["decision_ids"])),
                timestamp=now, attribution_quality=attr.attribution_quality,
                event_weight=event_weight_for(attr.attribution_quality),
                observation_reliability=mo.reliability.thermal,
                observed_contribution_signal=signal,
                effective_exposure=acc.get("solar_start"),
                blocked_or_no_exposure=(acc.get("solar_start") or 0.0) <= 0.0,
                context_key=acc["context_key"], config_generation=gen,
            )
            lst = self._contribution_evidence.setdefault(wid, [])
            lst.append(ev)
            if len(lst) > 200:
                del lst[0]
        # Recompute models over all eligible windows of the zone.
        eligible = [
            w.id for w in self.windows.values()
            if w.zone_id == zone_id
            and getattr(w.behavior_mode, "name", "") == "FULLY_AUTOMATIC"
        ]
        if not eligible:
            return
        priors = compute_geometric_solar_prior([
            WindowPriorFacts(
                window_id=w.id,
                effective_exposure=(acc.get("solar_start") if w.id in acc.get("window_facts", {}) else None),
                sector_factor=1.0,
                area_m2=getattr(self.windows[w.id], "area_m2", None),
                blocked=False,
            )
            for w in self.windows.values() if w.id in eligible
        ])
        self._contribution_models.update(recompute_contribution_models(
            zone_id, eligible, self._contribution_evidence, priors, now,
            config_generation=gen, previous=self._contribution_models,
        ))

    def _config_fingerprint_for_window(
        self, window: WindowConfig, zone: ZoneConfig
    ) -> tuple[str, int]:
        """Compute (fingerprint, generation) for a window's learning-relevant config."""
        eb = self._comfort_config
        fields = {
            "behavior_mode": getattr(window.behavior_mode, "value", str(window.behavior_mode)),
            "azimuth": getattr(window, "azimuth", None),
            "cover_group_id": getattr(window, "cover_group_id", None),
            "zone_id": getattr(window, "zone_id", None),
            "shading_group_id": getattr(window, "shading_group_id", None),
            "indoor_sensor_ids": sorted(self._indoor_temperature_sensor_ids),
            "heat_outdoor_c": getattr(eb, "heat_outdoor_threshold_c", None),
            "heat_indoor_c": getattr(eb, "heat_indoor_threshold_c", None),
        }
        fp = compute_config_fingerprint(fields)
        gen, _changed = self._config_generation_tracker.observe(window.id, fp)
        return fp, gen

    def _store_outcome(self, outcome: DecisionOutcome) -> None:
        """Persist a resolved outcome (legacy ring) AND link it to its decision
        record (P2).

        v2 outcomes are linked EXCLUSIVELY by decision_id (authoritative).  An
        unknown v2 decision_id leaves the outcome unlinked — it NEVER silently
        falls back to timestamp matching, which could hit the wrong record.
        Timestamp matching is reserved for legacy v1 outcomes (decision_id is
        None) via an explicitly isolated path.  The merged get_outcomes() view
        deduplicates so the legacy stream is never duplicated.
        """
        self._learning_store.record_outcome(outcome)
        try:
            status = outcome.resolution_status
            key = (outcome.window_id, outcome.decision_timestamp)
            if key in self._interrupted_decision_keys:
                # Observation was interrupted by a restart — never claim complete.
                status = "interrupted_partial"
                self._interrupted_decision_keys.discard(key)

            if outcome.decision_id is not None:
                # Authoritative v2 path — by decision_id only.
                linked = self._learning_store.attach_outcome_by_decision_id(
                    outcome.window_id, outcome.decision_id, outcome, status
                )
                if not linked:
                    _LOGGER.warning(
                        "Learning: outcome with unknown v2 decision_id %s for %s — "
                        "left unlinked (no timestamp fallback)",
                        outcome.decision_id, outcome.window_id,
                    )
            else:
                # Legacy v1 outcome (no decision_id) — isolated timestamp fallback.
                self._learning_store.attach_outcome_by_timestamp_legacy(outcome, status)
        except Exception:
            pass  # provenance link is best-effort; never blocks learning
        # P4: feed the resolved outcome into the per-zone thermal response model.
        # Best-effort: a model error must never crash the cycle, but it must NOT
        # be silently invisible either (this is exactly how the 3A defect hid).
        # We record a privacy-safe health signal (exception class name only) and
        # skip this outcome's thermal step — no partial observation is written
        # because _thermal_finalize only mutates state after a successful build,
        # and the same outcome is not re-fed (resolution happens once).
        try:
            self._thermal_finalize(outcome)
        except Exception as _exc:
            self._thermal_finalize_failures += 1
            self._thermal_finalize_last_reason = type(_exc).__name__
            _LOGGER.warning(
                "Learning: thermal finalize failed (non-fatal) for %s — %s",
                outcome.window_id, type(_exc).__name__,
            )
        # P7: if this outcome belongs to an active experiment (exact decision_id
        # linkage), finalize and evaluate the experiment.
        try:
            self._experiment_finalize_from_outcome(outcome)
        except Exception:
            _LOGGER.warning("Learning: experiment finalize failed (non-fatal)")
        # P8: feed the production outcome into continuous adoption monitoring.
        try:
            self._monitor_adoption(outcome)
        except Exception:
            _LOGGER.warning("Learning: adoption monitoring failed (non-fatal)")
        # P9A: classify "still heating despite shading" cause (diagnostics only).
        try:
            self._classify_outcome_insufficiency(outcome)
        except Exception:
            _LOGGER.warning("Learning: thermal insufficiency classify failed (non-fatal)")
        # P10 completion: a resolved outcome (and its experiment/adoption/monitoring
        # cascade) is an important event → schedule a coalesced near-immediate save.
        self._request_important_save()

    def _pending_observation_deadline_exceeded(self, pending: PendingOutcome, now: datetime) -> bool:
        """Single authoritative deadline decision for "has this PendingOutcome's
        observation window definitively expired" -- shared by the restart-
        restore interruption gate and the Learning-toggle reconciliation gate,
        so the two can never drift apart.

        Delay source is `pending.indoor_temp_outcome_delay_min` -- the same
        per-instance field the live per-cycle resolution gate (coordinator.py
        ~4931) already treats as authoritative -- plus the same 5-minute
        grace both gates have always used.
        """
        grace = timedelta(minutes=5)
        delay = timedelta(minutes=pending.indoor_temp_outcome_delay_min)
        return (now - pending.decision_timestamp) > (delay + grace)

    def _restore_pending_outcomes(
        self, pendings: list, now: datetime
    ) -> None:
        """Apply the P2.6 restart interruption gate to restored pending outcomes.

        A pending is INVALIDATED (dropped, no synthetic outcome) when the total
        elapsed time exceeds the observation window + grace (shared deadline
        decision, see `_pending_observation_deadline_exceeded`), the config
        fingerprint changed, or it has already survived more than one restart.
        Surviving pendings are restored and flagged interrupted so their later
        outcome can never be scored as 'complete'.
        """
        for po in pendings:
            if po.window_id not in self.windows:
                continue
            window = self.windows[po.window_id]
            zone = self.zones.get(window.zone_id, ZoneConfig(id=window.zone_id, name=window.zone_id))
            try:
                current_fp, _gen = self._config_fingerprint_for_window(window, zone)
            except Exception:
                current_fp = None
            restart_count = po.restart_count + 1
            fingerprint_changed = (
                po.config_fingerprint is not None
                and current_fp is not None
                and po.config_fingerprint != current_fp
            )
            if (self._pending_observation_deadline_exceeded(po, now)
                    or fingerprint_changed or restart_count > 1):
                # Invalidate the associated record (if any); never fabricate an outcome.
                try:
                    rec = self._learning_store.get_decision_by_timestamp(
                        po.window_id, po.decision_timestamp
                    )
                    if rec is not None:
                        self._learning_store.mark_decision_invalidated(
                            po.window_id, rec.decision_id, "observation_interrupted_too_long"
                        )
                except Exception:
                    pass
                continue
            # Survive as an interrupted observation.
            from dataclasses import replace as _replace
            restored = _replace(
                po,
                restart_count=restart_count,
                created_at_utc=po.created_at_utc or po.decision_timestamp,
            )
            self._pending_outcomes.restore(restored)
            self._interrupted_decision_keys.add((po.window_id, po.decision_timestamp))

    def _maybe_record_provenance(
        self,
        window_id: str,
        s: "_WindowComputeState",
        harmonized_target_ha: int | None,
        harmonized: bool,
        dispatch: DispatchProvenance,
        now: datetime,
    ) -> None:
        """Build and (if material) persist a LearningDecisionRecord.

        Purely additive: never influences the decision, dispatch, or timing.
        All positions are logical HA convention (0=closed, 100=open).
        """
        if not s.obs_enabled or s.baseline_state is None:
            return

        def _ha(internal: int | None) -> int | None:
            return to_ha_position(internal) if internal is not None else None

        baseline_ha = _ha(s.baseline_target_internal)
        final_internal = s.exec_target_internal
        learning_ha = _ha(final_internal)
        cf_ha = s.exec_filter_result.target_position_ha if s.exec_filter_result is not None else None
        final_requested = harmonized_target_ha if harmonized else cf_ha

        # --- Adaptation steps (ordered) ---
        steps: list[AdaptationStep] = []
        sources: list[str] = []
        tr = s.adapt_trace
        if tr is not None and getattr(tr, "heat_outdoor_factor", None) is not None:
            steps.append(AdaptationStep(
                source=SOURCE_ADAPTIVE_HEAT, applied=True,
                input_thresholds={"outdoor": tr.heat_outdoor_original, "indoor": tr.heat_indoor_original},
                output_thresholds={"outdoor": tr.heat_outdoor_adapted, "indoor": tr.heat_indoor_adapted},
                strength=s.adapt_strength,
            ))
            sources.append(SOURCE_ADAPTIVE_HEAT)
        if tr is not None and getattr(tr, "solar_escalation_factor_applied", None) is not None:
            steps.append(AdaptationStep(
                source=SOURCE_ADAPTIVE_SOLAR, applied=True,
                input_thresholds={"light": tr.light_shade_threshold_original,
                                  "normal": tr.normal_shade_threshold_original,
                                  "strong": tr.strong_shade_threshold_original},
                output_thresholds={"light": tr.light_shade_threshold_adapted,
                                   "normal": tr.normal_shade_threshold_adapted,
                                   "strong": tr.strong_shade_threshold_adapted},
                strength=s.adapt_strength,
            ))
            sources.append(SOURCE_ADAPTIVE_SOLAR)
        fm = s.forecast_modifier
        fm_delta = None
        # F8: trust_score is populated by compute_forecast_strategy_modifier even
        # on its below-threshold no-op branch (reason="trust_below_threshold") —
        # capture it regardless of `applied` so research_export_v3.py's
        # forecast_not_applied_reason can distinguish "low_trust" from
        # "forecast_unavailable" from live data.  `applied`-gated fields
        # (fm_delta, the AdaptationStep/sources entry) are unchanged.
        fm_trust = getattr(fm, "trust_score", None) if fm is not None else None
        if fm is not None and getattr(fm, "applied", False):
            fm_delta = getattr(fm, "threshold_delta_wm2", None)
            steps.append(AdaptationStep(
                source=SOURCE_FORECAST_MODIFIER, applied=True,
                input_thresholds={"delta_wm2": fm_delta}, confidence=fm_trust,
            ))
            sources.append(SOURCE_FORECAST_MODIFIER)
        mp_applied = bool(s.any_pos_adapted)
        mp_target_ha = s.normal_eff_ha_for_prov if mp_applied else None
        mp_delta_ha = (
            (s.normal_eff_ha_for_prov - s.normal_cfg_ha_for_prov)
            if (mp_applied and s.normal_eff_ha_for_prov is not None and s.normal_cfg_ha_for_prov is not None)
            else None
        )
        if mp_applied:
            steps.append(AdaptationStep(
                source=SOURCE_MANUAL_PREFERENCE, applied=True,
                input_target_ha=s.normal_cfg_ha_for_prov, output_target_ha=s.normal_eff_ha_for_prov,
                confidence=s.adapt_confidence_level,  # type: ignore[arg-type]
            ))
            sources.append(SOURCE_MANUAL_PREFERENCE)

        net_delta = (
            (final_requested - baseline_ha)
            if (final_requested is not None and baseline_ha is not None) else None
        )

        # --- Materiality dedup ---
        candidate = DecisionCandidate(
            shading_state=s.new_state.value,
            baseline_target_ha=baseline_ha,
            final_target_ha=final_requested,
            adaptation_sources=frozenset(sources),
            dispatch_attempted=dispatch.dispatch_attempted,
            dispatch_status=dispatch.dispatch_status,
            filter_reason=dispatch.dispatch_filter_reason,
            suppression_reason=None,
        )
        prev_summary = self._last_decision_summaries.get(window_id)
        if not is_material_learning_decision(prev_summary, candidate):  # type: ignore[arg-type]
            return

        # --- Build provenance ---
        # Reuse the cycle's decision_id (shared with any PendingOutcome) so the
        # outcome is later attached by decision_id, not by timestamp.
        decision_id = s.decision_id or uuid.uuid4().hex
        safety_active = s.new_state in SAFETY_SHADING_STATES  # T8: includes RAIN_SAFE
        is_night = s.new_state is ShadingState.NIGHT_CLOSED
        is_absence = s.new_state is ShadingState.ABSENCE_CLOSED
        shade_states = (ShadingState.LIGHT_SHADE, ShadingState.NORMAL_SHADE, ShadingState.STRONG_SHADE)
        shading_eligible = (
            window_id in self.windows
            and getattr(self.windows[window_id].behavior_mode, "name", "") == "FULLY_AUTOMATIC"
            and s.obs_enabled
        )
        indoor_available = bool(self._indoor_temperature_sensor_ids)
        thermal_ok = (
            shading_eligible and indoor_available and s.new_state in shade_states
            and not (safety_active or s.manual_override_active_at_decision or is_night or s.absence_active_at_decision)
        )
        eligibility = ModelEligibility(
            thermal=thermal_ok,
            preference=s.new_state in shade_states,
            movement=True,
            forecast=s.forecast_modifier is not None and getattr(s.forecast_modifier, "applied", False),
            shadow=thermal_ok,
            experiment=False,
        )
        clamps: list[str] = []
        if s.daytime_min_open_applied:
            clamps.append("daytime_min_open")
        if s.anti_heat_buildup_applied:
            clamps.append("anti_heat_buildup")
        if harmonized:
            clamps.append("harmonization")

        provenance = DecisionProvenance(
            decision_id=decision_id,
            context=DecisionContext(
                window_id=window_id,
                zone_id=s.window.zone_id,
                decision_timestamp=now,
                cycle_id=self._cycle_counter,
                config_fingerprint=s.config_fingerprint,
                config_generation=s.config_generation,
                behavior_mode_at_decision=getattr(s.window.behavior_mode, "value", str(s.window.behavior_mode)),
                observation_mode=s.obs_enabled,
                active_control=s.active_control_enabled,
                shading_learning_eligible=shading_eligible,
                model_eligibility=eligibility,
                lifecycle_state=s.lifecycle_state_value,
                presence_absence="absent" if s.absence_active_at_decision else "present",
                manual_override_active=s.manual_override_active_at_decision,
                safety_active=safety_active,
            ),
            baseline=BaselineDecision(
                baseline_state=s.baseline_state.value,
                baseline_requested_target_ha=baseline_ha,
                baseline_decided_by=s.baseline_decided_by or "unknown",
            ),
            adaptation=AdaptationDecision(
                steps=tuple(steps),
                adaptation_sources=tuple(sources),
                net_target_delta_ha=net_delta,
                adaptation_strength=s.adapt_strength,
                confidence_level_at_decision=s.adapt_confidence_level,
                manual_preference_available=mp_applied,
                manual_preference_applied=mp_applied,
                manual_preference_target_ha=mp_target_ha,
                manual_preference_delta_ha=mp_delta_ha,
                manual_preference_profile_key="normal" if mp_applied else None,
                manual_preference_confidence=s.adapt_confidence_level if mp_applied else None,
                forecast_modifier_delta_wm2=fm_delta,
                forecast_trust_score=fm_trust,
                selected_solar_source=(
                    getattr(_ssel, "source", None)
                    if (_ssel := self._cycle_solar_provenance.get(
                        window_id, {}).get("solar_selection")) is not None else None),
                solar_source_quality=(
                    getattr(_ssel, "quality", None)
                    if (_ssel := self._cycle_solar_provenance.get(
                        window_id, {}).get("solar_selection")) is not None else None),
                solar_threshold_resolution=(
                    _sr.to_dict() if (_sr := self._cycle_solar_resolution.get(window_id)) is not None
                    else None),
                tier_order_projected=bool(
                    (_to := self._cycle_tier_order.get(window_id)) is not None and _to.projected),
                tier_order_notes=(
                    tuple(_to.notes) if (_to := self._cycle_tier_order.get(window_id)) is not None
                    else ()),
            ),
            resolved=ResolvedDecision(
                final_state=s.new_state.value,
                decided_by=s.tier_decided_by or "unknown",
                target_after_learning_ha=learning_ha,
                target_after_tier_resolution_ha=learning_ha,
                target_after_command_filter_ha=cf_ha,
                target_after_daytime_min_ha=cf_ha if s.daytime_min_open_applied else None,
                target_after_anti_heat_buildup_ha=cf_ha if s.anti_heat_buildup_applied else None,
                target_after_harmonization_ha=harmonized_target_ha if harmonized else None,
                final_requested_target_ha=final_requested,
                applied_clamps=tuple(clamps),
                suppression_reason=None,
            ),
            dispatch=dispatch,
        )
        record = LearningDecisionRecord(
            decision_id=decision_id,
            decision_timestamp=now,
            cycle_id=self._cycle_counter,
            window_id=window_id,
            provenance=provenance,
            outcome=None,
            outcome_status="none",
            provenance_available=True,
            legacy_record=False,
        )
        self._learning_store.record_decision(record)
        self._last_decision_summaries[window_id] = candidate.to_summary()
        self._mark_learning_dirty()
