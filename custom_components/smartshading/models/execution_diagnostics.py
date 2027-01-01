"""WindowExecutionDiagnostics — per-window execution runtime snapshot.

Produced each coordinator cycle alongside WindowObservation.
Captures the full execution-layer state for diagnostics, debugging,
and future UI/sensor entities.

No Home Assistant dependency. Pure frozen dataclass.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class WindowExecutionDiagnostics:
    """Execution state snapshot for one window, one coordinator cycle.

    Stored in SmartShadingData.execution_diagnostics[window_id].
    Not yet exposed as HA entities — RuntimeData only in Step 9G5a.
    All position fields clearly document their convention so no implicit
    mixing is possible at the reader side.

    In Step 9G5a (dry-run), service_call_sent, service_call_failed,
    last_command_sent_at, and safety_result_failed are always False/None.
    They are reserved for Step 9G5b/9G6 when actual dispatch is enabled.
    """

    # --- Zone configuration (source of truth for this cycle) ---------------

    learning_enabled: bool
    """True when the zone's Learning Mode (learning pipeline) is active."""

    active_control_enabled: bool
    """True when the zone allows cover commands to be dispatched."""

    execution_mode: str
    """ExecutionMode.value: "automatic" when active_control_enabled=True,
    "recommendation_only" when active_control_enabled=False."""

    # --- Cover entity state (from CoverEntitySnapshot, first cover) ---------

    cover_entity_id: str | None
    """HA entity_id of the representative cover for this window.
    None when the window has no cover group or no covers configured."""

    cover_available: bool | None
    """True when the cover entity is reachable and not in unknown/unavailable.
    None when no cover entity_id is configured."""

    actual_position_ha: int | None
    """Raw position from the cover's current_position attribute,
    in HA convention: 0=closed, 100=open. None if unavailable or absent."""

    actual_position_internal: int | None
    """Same position converted to SmartShading internal convention:
    0=open/retracted, 100=shaded/closed. None if actual_position_ha is None."""

    assumed_position_internal: int | None
    """Best-estimate position from AssumedStateManager,
    in SmartShading internal convention. None if no assumed state yet."""

    has_position_feedback: bool | None
    """True when the cover provides reliable position feedback (not Somfy RTS).
    None when no cover entity_id is configured."""

    # --- TierDecision output ------------------------------------------------

    tier_decided_by: str | None
    """Evaluator name that produced the TierDecision (e.g. "SolarEvaluator").
    None when sun data is unavailable this cycle."""

    target_position_internal: int | None
    """Target position from TierDecision, SmartShading internal convention
    (0=open, 100=shaded). None if TierOrchestrator produced no position."""

    target_position_ha: int | None
    """target_position_internal converted to HA convention (0=closed, 100=open)
    by CommandFilter / CoverIntent. None when target_position_internal is None."""

    is_safety: bool
    """True when TierDecision is STORM_SAFE, WIND_SAFE or RAIN_SAFE (Tier 1 Safety)."""

    # --- CommandFilter result -----------------------------------------------

    command_allowed: bool | None
    """True when CommandFilter permitted the command.
    None when no cover entity_id or no TierDecision is available."""

    command_blocked_reason: str | None
    """BLOCKED_* constant explaining why execution was prevented.
    None when command_allowed=True or no filter result available."""

    # --- ExecutionResult (most recent result per window) --------------------

    last_command_status: str | None
    """ExecutionStatus.value for the dry-run result:
    "blocked" when CommandFilter blocked, "not_attempted" for all others
    in 9G5a (dispatch not yet enabled). None when no intents were built."""

    last_command_sent_at: datetime | None
    """UTC timestamp when the HA service call was dispatched.
    Always None in Step 9G5a (no dispatch). Reserved for 9G5b/9G6."""

    service_call_sent: bool
    """True when a cover.set_cover_position call was dispatched.
    Always False in Step 9G5a."""

    service_call_failed: bool
    """True when dispatch raised an exception.
    Always False in Step 9G5a."""

    execution_error: str | None
    """Exception text when service_call_failed=True.
    None when dispatch succeeded or was never attempted."""

    safety_result_failed: bool
    """True when is_safety=True AND the service call failed (FAILED status).
    Always False when no dispatch has occurred."""

    dispatch_suppressed_reason: str | None
    """Human-readable reason dispatch was suppressed for an otherwise-allowed intent.
    None when dispatch was not suppressed (either allowed+sent, blocked by CommandFilter,
    or no intent at all).

    Current values:
      "startup_grace_active"  — dispatch suppressed during the post-restart hydration
                                period (_startup_cycles_remaining > 0) for non-safety intents.
      otherwise the reason of the last checks right before the send, for example
      "comfort_position_hold", "manual_stop" or "cover_unavailable"."""

    night_hard_hold_applied: bool = False
    """True when Night Hard Hold suppressed a non-safety OPEN/raise command that
    would have moved the cover past night_position during the active night interval.
    The decision is replaced with NIGHT_CLOSED at the configured night_position."""

    startup_grace_remaining: int | None = None
    """Number of coordinator startup grace cycles remaining at the time this
    diagnostic was produced. 0 when the grace period has expired and dispatch
    is fully allowed; None in the no-sun path (diagnostics not fully built)."""

    dispatch_throttled: bool = False
    """True when the global dispatch throttle (GlobalDispatchThrottle) delayed this
    dispatch by sleeping before the HA service call.

    False when no throttle wait was applied:
      - First dispatch in this coordinator session (no previous SENT recorded).
      - Minimum inter-dispatch interval had already elapsed.
      - Command was BLOCKED, NOT_ATTEMPTED, or startup-grace suppressed (no dispatch).

    Safety commands (STORM_SAFE / WIND_SAFE) do NOT bypass the throttle wait
    (v1.0.8 hardening) — they only sort first among a cycle's intents (see
    coordinator.py's zone-ordered dispatch sequencing / F18) and are exempt
    from the stale-generation cancellation, never from the timing gate.

    See throttle_wait_ms for the actual delay duration."""

    throttle_wait_ms: int | None = None
    """Duration in milliseconds the global dispatch throttle slept before dispatching.
    None when dispatch_throttled=False.

    Populated only when dispatch_throttled=True — the integer value is the actual
    wait computed by GlobalDispatchThrottle.time_until_next_allowed(), rounded to
    the nearest millisecond."""

    # --- ShadingGroup harmonization fields (Step 9G10e) ----------------------

    shading_group_id: str | None = None
    """The shading_group_id from WindowConfig, or None when no group is assigned.
    Zone-scoped string key (e.g. 'south', 'west')."""

    shading_group_harmonized: bool = False
    """True when ShadingGroup harmonization changed this window's target_position_ha
    from its own window-level recommendation to the group's minimum value.
    False when: not in a group, group had < 2 eligible members, or this window
    already had the minimum target in the group (target unchanged)."""

    pre_harmonization_target_position_ha: int | None = None
    """This window's own target_position_ha (HA convention, 0=closed/100=open)
    before ShadingGroup harmonization was applied.
    Only populated when shading_group_harmonized=True; None otherwise."""

    # --- Daytime Minimum Open Position fields (Step 9G10f-b) ------------------

    daytime_min_open_applied: bool = False
    """True when the daytime minimum open position clamp raised target_position_ha
    above the TierOrchestrator's original recommendation.
    False when: hardware type has no minimum (GENERIC, VENETIAN_BLIND, AWNING),
    the original target was already at or above the minimum, or the current
    ShadingState is exempt (STORM_SAFE, WIND_SAFE, MANUAL_OVERRIDE,
    NIGHT_CLOSED, ABSENCE_CLOSED)."""

    pre_daytime_min_target_position_ha: int | None = None
    """The target_position_ha value before the daytime minimum open clamp was
    applied (HA convention, 0=closed/100=open).
    Only populated when daytime_min_open_applied=True; None otherwise."""

    # --- Anti-Heat-Buildup fields (Step 9G10f-c) ----------------------------------

    anti_heat_buildup_applied: bool = False
    """True when the anti-heat-buildup clamp raised target_position_ha above
    the TierOrchestrator's recommendation.
    Active only for CoverHardwareType.ROLLER_SHUTTER with anti_heat_buildup_enabled=True,
    when the window is in the solar sector, effective solar exposure meets the
    threshold, and the current ShadingState is not exempt
    (STORM_SAFE, WIND_SAFE, MANUAL_OVERRIDE, NIGHT_CLOSED, or
    ABSENCE_CLOSED unless allow_anti_heat_buildup_during_absence=True)."""

    pre_anti_heat_buildup_target_position_ha: int | None = None
    """The target_position_ha value before the anti-heat-buildup clamp was
    applied (HA convention, 0=closed/100=open).
    Only populated when anti_heat_buildup_applied=True; None otherwise."""

    # --- Tilt execution fields (Step 9G10f-d) ------------------------------------

    target_tilt_ha: int | None = None
    """Target tilt position in HA tilt convention [0, 100].
    None when no tilt target was computed this cycle (position-only covers or
    before Step 9G10f-e implements tilt calculation)."""

    current_tilt_ha: int | None = None
    """Current tilt position as reported by the cover entity [0, 100] HA convention.
    None when the cover does not report tilt or tilt feedback is unavailable."""

    has_tilt_feedback: bool = False
    """True when the cover entity provided a valid numeric tilt value this cycle.
    Mirrors CoverEntitySnapshot.has_tilt_feedback for the representative cover."""

    tilt_command_sent: bool = False
    """True when cover.set_cover_tilt_position was successfully dispatched.
    False for position-only commands, blocked intents, or failed tilt dispatches."""

    tilt_command_failed: bool = False
    """True when the tilt service call raised an exception or HA returned an error.
    When True, tilt_error contains the exception text."""

    tilt_error: str | None = None
    """Exception text when tilt_command_failed=True.
    None when tilt was not attempted, succeeded, or was not part of this command."""

    # --- Startup / override-reference diagnostics (Step 9G5c-diag) -----------

    startup_grace_configured_cycles: int | None = None
    """The STARTUP_GRACE_CYCLES constant used for this coordinator instance.
    Allows support exports to report the configured warmup length alongside
    startup_grace_remaining so the user can see both values."""

    startup_initialization_complete: bool | None = None
    """True when the coordinator startup grace period has fully elapsed
    (_startup_cycles_remaining == 0) at the time this diagnostic was produced.
    False during the grace period (cycles 1..STARTUP_GRACE_CYCLES).
    None in the no-sun path (minimal diagnostics)."""

    previous_observation_available: bool | None = None
    """True when a valid cover position (observed_internal ≠ None) was captured
    this cycle and stored in _prev_observed_internal — i.e. it will be available
    as the previous-observation reference for the NEXT cycle's override check.
    False when the cover was unavailable this cycle (no position to store).
    None in the safety or no-sun path (override branch did not run).

    Note: this reflects the POST-cycle stored state, not the value that was used
    as input to this cycle's override tick (which may have been None on first
    dispatch if the cover was unavailable during the grace cycle)."""

    last_commanded_available: bool | None = None
    """True when, after this cycle, AssumedStateManager has a last_commanded_position
    for this cover — either because SmartShading dispatched in a prior cycle, or
    because a successful dispatch happened in this cycle.
    False only when no dispatch has ever succeeded for this cover since HA restart.
    None in the safety or no-sun path."""

    override_reference_source: str | None = None
    """Source used as the own-command guard reference this cycle.
    One of:
      "last_commanded"        — AssumedStateManager.last_commanded_position used.
      "previous_observation"  — Previous cycle's observed position used.
      "unavailable"           — Neither available; observed_internal used as
                                 fallback so the guard fires (delta=0→no false
                                 override on first observation).
    None in the safety or no-sun path (tick not called)."""

    # --- Clock / bootstrap / lifecycle diagnostics ---------------------------

    cycle_timestamp_utc: datetime | None = None
    """UTC timestamp of the coordinator cycle that produced this diagnostic
    (the `now` captured at the start of _async_update_data). Allows log
    correlation between diagnostics snapshots and coordinator log lines."""

    restore_completed: bool | None = None
    """True when the learning-store restore has finished (_learning_restored=True).
    False on the very first cycle if restore is still pending (rare).
    None when not populated (pre-upgrade snapshots)."""

    required_inputs_ready: bool | None = None
    """True when all inputs required for a full evaluation cycle are available
    this cycle (sun_position is not None). False when operating degraded
    (sun.sun entity unavailable). None when not populated."""

    degraded_input_codes: tuple[str, ...] | None = None
    """Codes for inputs that are missing or degraded this cycle.
    Empty tuple when all inputs are present. None when not populated.
    Current codes: "sun_unavailable"; "safety_active_without_sun" (added for a
    window whose Tier-1 Storm/Wind/Rain safety is acting while sun.sun is
    unusable)."""

    lifecycle_state_at_cycle: str | None = None
    """LifecycleState.value after lifecycle engine evaluation this cycle
    ("day", "night", "morning"). None when not populated."""

    previous_lifecycle_state: str | None = None
    """LifecycleState.value before lifecycle engine evaluation this cycle —
    the state the coordinator held entering this cycle. Paired with
    lifecycle_state_at_cycle to verify lifecycle_trigger independently.
    None when not populated."""

    lifecycle_trigger: str | None = None
    """Reason code for any lifecycle state transition this cycle.
    "no_change" when state is unchanged. "night_start", "morning_start",
    "day_start" when state transitioned. None when not populated."""

    startup_grace_active: bool | None = None
    """True when startup_grace_remaining > 0 (grace period not yet expired).
    False when grace has fully elapsed and dispatch is allowed.
    None when not populated."""

    rain_status: str | None = None
    """Normalized rain status for this cycle: "raining", "dry", "unknown", or None
    when no rain sensor is configured."""

    rain_safe_active: bool | None = None
    """True when this window is currently in RAIN_SAFE state or holding via
    RainSafeHold. False when rain protection is idle. None when not populated."""

    rain_release_remaining_s: float | None = None
    """Seconds remaining in the rain dry-cooldown hold, or None when no hold
    is active. Computed from SafetyHold._last_triggered and rain_release_delay_min."""

    # --- Cover ownership diagnostics (A4) ------------------------------------

    cover_ownership_role: str | None = None
    """Role of this window's primary cover: "active", "deduplicated" (an
    identical duplicate owned by another window), "quarantined" (conflicting
    assignments, no commands) or "quarantined_safety_only" (conflicting
    assignments; only Safety is sent, by this window).  None when not populated."""

    cover_ownership_kind: str | None = None
    """"unique", "identical" or "conflict"."""

    cover_ownership_owner_count: int | None = None
    """How many windows claim the primary cover."""

    cover_ownership_aspects: tuple[str, ...] = ()
    """Which configuration aspects differ between conflicting assignments
    (hardware / safety / contact_override / targets)."""

    # --- Wind / storm diagnostics (A3) ---------------------------------------

    wind_protection_effective: bool | None = None
    """Whether Wind protection (WIND_SAFE) is effectively enabled for THIS
    window: the coordinator-wide override when one was given, else the
    hardware-type default.  Storm protection is separate (always on).
    None when not populated."""

    wind_band: str | None = None
    """Band of the last wind reading: "clear", "wind", "storm" or "unknown"."""

    wind_effective_ms: float | None = None
    """The wind value the evaluators used (the highest valid measurement of
    the dedicated sensor, the weather entity's speed and its gust), in m/s;
    None without a usable reading (band "unknown", never "clear")."""

    wind_sources: dict[str, str] | None = None
    """Per wind source why it has a value or not: "measured", "not_configured",
    "missing", "invalid_unit" or "invalid_value".  Keys: sensor, weather_speed,
    gust_sensor, weather_gust.  A source that is not "measured" and not
    "not_configured" is unknown, never calm."""

    wind_threshold_ms: float | None = None
    storm_threshold_ms: float | None = None

    wind_hold_active: bool | None = None
    storm_hold_active: bool | None = None
    """True while the release hold of WIND_SAFE / STORM_SAFE is latched."""

    wind_hold_data_missing: bool | None = None
    """True when a latched wind/storm hold is being kept because the wind
    reading is missing (the hold is extended, never released, on absent data)."""

    # --- Heat protection hysteresis diagnostics (v1.2.0-beta.1, T9) ---------

    heat_hysteresis_active: bool = False
    """True when HeatEvaluator's hysteresis-resolved decision was active this
    cycle (entered, held by hysteresis, or held due to missing data) —
    regardless of whether it was the tier that actually decided the final
    outcome (see heat_hysteresis_reason for that distinction)."""

    heat_hysteresis_reason: str | None = None
    """One of engines.heat_hysteresis's REASON_* codes ("disabled",
    "insufficient_data", "held_missing_data", "not_needed", "entered",
    "held_by_hysteresis", "exited"), or "overlaid_by_higher_priority" when
    heat_hysteresis_active is True but a higher-priority tier (Safety,
    Lifecycle, another Tier 4 floor, or the Manual Override policy gate)
    decided the final outcome instead. None when not populated."""

    heat_outdoor_entry_c: float | None = None
    """The configured outdoor heat entry threshold this cycle, or None when
    the outdoor check is disabled."""

    heat_outdoor_exit_c: float | None = None
    """heat_outdoor_entry_c minus the configured hysteresis margin, or None
    when the outdoor check is disabled."""

    heat_indoor_entry_c: float | None = None
    """The configured indoor heat entry threshold this cycle, or None when
    the indoor check is disabled."""

    heat_indoor_exit_c: float | None = None
    """heat_indoor_entry_c minus the configured hysteresis margin, or None
    when the indoor check is disabled."""

    heat_outdoor_temp_c: float | None = None
    """The outdoor temperature reading HeatEvaluator saw this cycle, or None
    when unavailable."""

    heat_indoor_temp_c: float | None = None
    """The indoor temperature reading HeatEvaluator saw this cycle, or None
    when unavailable/not configured."""

    # --- Night contact diagnostics (v1.1.0) ----------------------------------

    contact_sensor_configured: bool = False
    """True when at least one contact sensor is set for this window."""

    contact_sensor_count: int = 0
    """Number of contact sensors configured for this window (multi-contact)."""

    contact_open_count: int = 0
    """How many of the configured contacts currently read open (aggregated)."""

    contact_status: str | None = None
    """ContactStatus.value ("open", "closed", "unknown") or None when not configured."""

    contact_is_stale: bool = False
    """True when the contact sensor reading is older than the staleness threshold (10 min default).
    A stale reading keeps its last normalized status; the flag surfaces the age in diagnostics."""

    night_contact_blocked: bool = False
    """True when the night move was blocked this night (Option A active, contact OPEN)."""

    catch_up_pending: bool = False
    """True when the night move was blocked and the contact has not yet closed (catch-up waiting)."""

    catch_up_done: bool = False
    """True when a catch-up move was executed this night (contact closed after block)."""

    night_vent_active: bool = False
    """True when the cover is currently commanded to NIGHT_VENT position (Option B)."""

    night_contact_state_label: str | None = None
    """Human-readable NightContactHold.state_label: "idle", "blocked", "caught_up", "night_vent_active"."""

    # --- Learning trace (beta.10) — read-only diagnostics, HA convention ---
    # These surface the deterministic baseline vs the final dispatched target plus
    # the adaptive-layer state at decision time, so beta testers can see what
    # learning changed (if anything) without a research export.  All None on the
    # no-sun / unavailable path and when no learning data exists yet.
    deterministic_baseline_target_ha: int | None = None
    """The deterministic (no-learning) baseline target for this cycle, HA convention."""

    deterministic_baseline_decided_by: str | None = None
    """Which evaluator produced the deterministic baseline (e.g. SolarEvaluator)."""

    baseline_to_final_delta_ha: int | None = None
    """final target_position_ha − deterministic baseline (HA convention).  Includes the
    adaptive layer and any post-baseline clamps; 0 means learning/clamps changed nothing."""

    adaptive_strength: float | None = None
    """AdaptiveProfile.adaptation_strength at decision time [0.0, 1.0]; 0.0 = no adaptation."""

    adaptive_applied: bool | None = None
    """True when a learned position adaptation was actually applied this cycle."""

    thermal_attribution_source: str | None = None
    """Indoor-temperature basis for this window's thermal reasoning: "zone" (this
    zone's configured indoor sensor(s) — a config entry is one zone), "window" or
    "global" (reserved), or "unknown" (no indoor sensor).  Transparency only; it
    does not change control or learning."""

    min_interval_bypassed: bool = False
    """True when a contact-driven night-contact move (Option B vent / return /
    catch-up) bypassed the minimum action interval this cycle so it could react to
    a real window open/close at once.  False for all other decisions, which keep
    the normal interval."""

    measured_solar_may_be_locally_shaded: bool = False
    """Diagnostic-only (v1.1.1): True when the window is geometrically in its solar
    sector, the sun is high enough for direct sun to be plausible, the measured
    solar sensor (not a weather/cloud estimate) is authoritative this cycle, its
    reading is unusually low, and it is not currently raining. Suggests the sensor
    may be locally shaded/unrepresentative for this specific window (e.g. a nearby
    obstruction near the sensor). Never overrides measured solar, never drives
    shading, and never re-applies cloud damping — purely surfaces the discrepancy
    so the installation can be reviewed."""

    comfort_hold_last_dispatch_age_min: float | None = None
    """Comfort Movement Stability Hold (v1.1.1): minutes since the last confirmed
    dispatch of any kind for this window. None when no dispatch has ever been
    recorded. Surfaced so command_blocked_reason="comfort_position_hold" is
    explainable without a research export."""

    comfort_hold_remaining_min: float | None = None
    """Comfort Movement Stability Hold (v1.1.1): minutes remaining before a new
    comfort-tier (Solar/Heat/Glare) dispatch is allowed again. None when not
    currently held (no prior comfort dispatch, or the hold window has elapsed).
    See engines/comfort_movement_hold.py."""

    comfort_hold_last_decided_by: str | None = None
    """F31a: the decider (e.g. "SolarEvaluator", "TierOrchestrator:fallback") of
    the last confirmed dispatch this hold is tracking. None when no dispatch has
    ever been recorded. Raw ComfortMovementHold state, surfaced so a held/blocked
    cycle is explainable without a research export."""

    comfort_hold_last_target_ha: int | None = None
    """F31a: the HA target position of the last confirmed dispatch this hold is
    tracking. None when no dispatch has ever been recorded."""

    comfort_hold_pending_fallback_open_release_count: int | None = None
    """F29/F31a: consecutive "TierOrchestrator:fallback" cycles observed so far
    toward FALLBACK_OPEN_RELEASE_CYCLES (exit-debounce). 0 when no fallback
    proposal is currently pending. See engines/comfort_movement_hold.py
    should_delay_fallback_open()."""

    comfort_hold_fallback_release_allowed: bool | None = None
    """F29/F31a: whether this cycle's "TierOrchestrator:fallback" OPEN proposal
    (if any) was allowed to dispatch, or held back by the exit-debounce. None
    when the proposal this cycle was not a fallback/open at all."""

    manual_override_active: bool = False
    """v1.1.3: True when a manual override is currently active for this window
    (OverrideDetector.get() returned non-None this cycle)."""

    manual_override_scope: str | None = None
    """v1.1.3: "daytime" or "night" — which duration policy produced the active
    override's expires_at (see engines/override_detector.py). None when no
    override is active."""

    manual_override_expires_at: datetime | None = None
    """v1.1.3: absolute UTC timestamp the active override expires at. For a
    "night"-scope override this is a generous safety-net cap, not the real
    release point — the real release is the Morning lifecycle transition.
    None when no override is active."""

    manual_override_remaining_min: float | None = None
    """v1.1.3: minutes remaining until manual_override_expires_at. None when no
    override is active."""

    manual_override_release_reason: str | None = None
    """v1.1.3: why the override that was active last cycle is no longer active
    this cycle: "timeout" (duration elapsed), "lifecycle_transition" (Morning/
    other lifecycle change), "safety" (Tier 1 Safety took over),
    "comfort_decision" / "protection_decision" (T10 strategy-triggered
    release), "manual_service" (T10.1: explicit clear_manual_override
    service/action), or None (no release happened this cycle — either still
    active or already inactive before this cycle)."""

    manual_override_position: int | None = None
    """F31a: HA position (0=closed, 100=open) the active override is holding —
    the position the user set the cover to, distinct from expiry/scope/release
    timing. None when no override is active."""

    manual_override_release_strategy: str | None = None
    """T10: which OverrideReleaseStrategy value governs the active override's
    end condition ("duration", "fixed_time", "lifecycle", "first_comfort",
    "first_protection", "first_any_decision", "manual"). None when no
    override is active."""

    manual_override_started_at: datetime | None = None
    """T10: absolute UTC timestamp the active override started at. None when
    no override is active."""

    behavior_mode_recovery_open: bool = False
    """v1.1.5: True when the position-based self-healing recovery released this
    ABSENCE_ONLY / ABSENCE_AND_SCHEDULE window with a one-directional OPEN
    because it was stuck physically down after a current_state desync (e.g. an
    ABSENCE_CLOSED lost across a restart/upgrade). When True the cycle's
    decided_by is "BehaviorMode:recovery_open". See _is_position_recovery_release
    in coordinator.py for the full guard set. Never activates shading."""

    selected_solar_source: str | None = None
    """Which solar input was authoritative this cycle, from
    engines/solar_source.py's classify_solar_source(): "measured_sensor" (a
    configured, valid, fresh sensor reading), "weather_estimate" (fallback
    derived from cloud cover), or "unavailable" (no usable source). None when
    the no-sun fast path skipped solar classification entirely this cycle."""

    solar_source_quality: str | None = None
    """Quality label paired with selected_solar_source (e.g. "high"/"low"/
    "none" from solar_source.py's QUALITY_* constants). None when solar
    classification did not run this cycle."""

    measured_solar_wm2: float | None = None
    """The measured solar sensor's raw reading this cycle in W/m², regardless of
    whether it was selected as authoritative. None when no sensor is configured
    or solar classification did not run this cycle."""

    estimated_solar_wm2: float | None = None
    """The weather/cloud-cover-derived solar estimate in W/m², always computed
    so diagnostics can show the value that was (or was not) used, regardless of
    whether it was selected as authoritative. None when solar classification
    did not run this cycle."""

    solar_cloud_applied: bool | None = None
    """True when the cloud-cover-derived estimate (not the measured sensor) was
    the value actually used this cycle. Never true when a measured sensor value
    was authoritative. None when solar classification did not run this cycle."""

    solar_fallback_reason: str | None = None
    """Why the measured sensor was not used as authoritative this cycle (e.g.
    "not_configured", "stale", "implausible"), or None when the measured sensor
    was authoritative or solar classification did not run this cycle."""
