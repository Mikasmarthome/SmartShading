"""HA Service Adapter — Phase 9G4.

Single, authoritative boundary between SmartShading's pure execution model
and Home Assistant cover service calls.

RESPONSIBILITY
--------------
This is the ONLY module in SmartShading that may call
    hass.services.async_call("cover", ...)

No other code in cover_control/ or elsewhere may make HA cover service calls
directly.  All such calls must go through dispatch_cover_intent().

WHAT THIS MODULE DOES
---------------------
  CoverIntent (MOVE_TO_POSITION)
      → hass.services.async_call("cover", "set_cover_position", {position: ha})
      → ExecutionResult (SENT or FAILED)

  CoverIntent (MOVE_TO_TILT)
      → hass.services.async_call("cover", "set_cover_tilt_position", {tilt_position: ha})
      → ExecutionResult (SENT or FAILED, tilt_sent=True/False)

  CoverIntent (MOVE_TO_POSITION_AND_TILT)
      → cover.set_cover_position first, then cover.set_cover_tilt_position
      → ExecutionResult:
            both succeed → SENT,   tilt_sent=True
            position ok, tilt fails → FAILED, tilt_sent=False, tilt_error set
            position fails → FAILED (no tilt attempt)

WHAT THIS MODULE DOES NOT DO
-----------------------------
  - No position conversion.  target_position_ha / target_tilt come pre-converted.
  - No Stop dispatch (future use).
  - No state reading, except whether the cover takes a position command at all.
    CoverEntitySnapshot is produced upstream.
  - No waiting for the cover's integration (see _call_service): an error it raises at
    once makes the command FAILED; a call that is still running counts as sent, and
    the caller hears about a later error through ``on_late_failure``.
  - No StateGuard update.  The Coordinator calls StateGuard.record_action_sent()
    ONLY when ExecutionPlanResult.any_sent=True AND any_failed=False.
  - No retry logic.  One attempt per cycle; the next cycle retries naturally.

POSITION INVARIANT (CRITICAL)
------------------------------
    ALWAYS:   service_data["position"] = intent.target_position_ha
    NEVER:    service_data["position"] = intent.target_position_internal

HA cover.set_cover_position expects HA convention: 0=closed, 100=open.
SmartShading internal convention is the opposite: 0=open, 100=shaded.
Sending an internal position to HA would move the cover to the WRONG position.

TILT INVARIANT
--------------
    ALWAYS:   service_data["tilt_position"] = intent.target_tilt
    target_tilt is already in HA tilt convention [0, 100] as stored in
    CoverIntent.target_tilt (populated from CommandFilterResult.target_tilt_ha).

DISPATCH DECISION TREE
-----------------------
Each gate is evaluated in order; the first matching gate produces the result.

1. now_utc is naive datetime            → ValueError
2. intent.allowed = False               → BLOCKED
3. execution_mode = recommendation_only → BLOCKED (defensive)
   cover without a position command     → NOT_ATTEMPTED, or its tilt target only
   cover without a tilt command         → its position target only
4. command_type = NO_OP / BLOCKED / STOP → NOT_ATTEMPTED
5. command_type = MOVE_TO_POSITION      → send position → SENT or FAILED
6. command_type = MOVE_TO_TILT         → send tilt → SENT(tilt_sent=True) or FAILED
7. command_type = MOVE_TO_POSITION_AND_TILT
       → send position first
       → if position fails → FAILED (no tilt attempt)
       → send tilt
       → if tilt succeeds → SENT (tilt_sent=True)
       → if tilt fails → SENT (tilt_sent=False, tilt_error set): the cover drives

SENT_AT_UTC ON EXCEPTION
-------------------------
When async_call() raises, sent_at_utc is set to now_utc — the call was started,
which begins the global 1.0 s dispatch interval regardless of outcome.
For MOVE_TO_POSITION_AND_TILT where position succeeded but tilt raised:
status=SENT, sent_at_utc reflects the position dispatch time and tilt_error
names the failed tilt.  Only NOT_ATTEMPTED and BLOCKED leave sent_at_utc as None
because no async_call was ever invoked.

HOMEASSISTANT IMPORT
--------------------
HomeAssistant is only imported under TYPE_CHECKING so this module remains
importable in the pure-Python test environment without a real HA installation.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING

from .command_filter import (
    BLOCKED_COVER_NO_POSITION_COMMAND,
    BLOCKED_RECOMMENDATION_ONLY,
    ExecutionMode,
)
from .cover_capabilities import (
    accepts_tilt_command,
    lacks_position_command,
    lacks_tilt_command,
)
from .execution_plan import CoverCommandType, CoverIntent
from .execution_result import (
    ExecutionResult,
    build_blocked_result,
    build_failed_result,
    build_not_attempted_result,
    build_sent_result,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


# ---------------------------------------------------------------------------
# HA service constants
# ---------------------------------------------------------------------------

_COVER_DOMAIN: str = "cover"
_SERVICE_SET_POSITION: str = "set_cover_position"
_SERVICE_SET_TILT: str = "set_cover_tilt_position"

#: Turns of the event loop a call gets to refuse the command (see _call_service).
_REFUSAL_TURNS = 3

_LOGGER = logging.getLogger(__name__)

#: Called with (service, error text) when a call that counted as sent fails later.
LateFailure = Callable[[str, str], None]

_FIELD_ENTITY_ID: str = "entity_id"
_FIELD_POSITION: str = "position"          # HA convention: 0=closed, 100=open
_FIELD_TILT_POSITION: str = "tilt_position"  # HA tilt convention: [0, 100]


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

def _require_utc(dt: datetime) -> None:
    """Raise ValueError when *dt* has no timezone information."""
    if dt.tzinfo is None:
        raise ValueError(
            f"now_utc must be a timezone-aware datetime (UTC). "
            f"Got naive datetime: {dt!r}. "
            f"Use datetime.now(timezone.utc) or dt_util.utcnow()."
        )


def _service_trace(
    result, *, started: float | None, completed: float | None, exc_type: str | None,
):
    """P11: attach read-only monotonic service-boundary timing + safe exception class
    to the ExecutionResult.  Additive; behaviour-neutral; never raises."""
    try:
        duration = None
        if started is not None and completed is not None:
            duration = max(0.0, (completed - started) * 1000.0)
        return replace(
            result,
            service_started_monotonic=started,
            service_completed_monotonic=completed,
            service_duration_ms=duration,
            failure_exception_type=exc_type,
        )
    except Exception:
        return result


async def _watch_call(
    call: asyncio.Task, service: str, entity_id: str, on_late_failure: LateFailure | None,
) -> None:
    """See a call through that was still running when the dispatch went on."""
    await asyncio.wait({call})
    error = _call_error(call)
    if error is not None:
        _LOGGER.warning(
            "SmartShading: cover.%s failed after it was sent: entity=%s error=%s (%s)",
            service, entity_id, error, type(error).__name__)
        if on_late_failure is not None:
            on_late_failure(service, f"cover.{service} failed: {type(error).__name__}: {error!s}")


def _call_error(call: asyncio.Task) -> BaseException | None:
    return asyncio.CancelledError("call cancelled") if call.cancelled() else call.exception()


async def _call_service(
    hass: HomeAssistant, service: str, service_data: dict, on_late_failure: LateFailure | None,
) -> None:
    """Call a cover service and raise the error its integration raises at once.

    The call runs in its own task and is never waited for: the caller holds the
    integration-wide admission, and an integration may need the whole travel time or
    never return.  A few turns of the event loop are enough for a refusal that does not
    depend on an answer from outside.  An error that comes later is reported through
    ``on_late_failure``."""
    call = asyncio.Task(
        hass.services.async_call(_COVER_DOMAIN, service, service_data, blocking=True),
        loop=asyncio.get_running_loop(), eager_start=True)
    try:
        for _ in range(_REFUSAL_TURNS):
            if call.done():
                break
            await asyncio.sleep(0)
    finally:
        if not call.done():
            # Tracked by Home Assistant, like a call it does not wait for itself.
            hass.async_create_task(_watch_call(
                call, service, service_data[_FIELD_ENTITY_ID], on_late_failure))
    if call.done() and (error := _call_error(call)) is not None:
        if isinstance(error, Exception):
            raise error
        raise RuntimeError(str(error) or type(error).__name__)


async def _dispatch_position(
    hass: HomeAssistant,
    intent: CoverIntent,
    *,
    now_utc: datetime,
    on_late_failure: LateFailure | None = None,
) -> tuple[bool, str | None, float, float, str | None]:
    """Send cover.set_cover_position.

    Returns (sent_ok, error_str, started_monotonic, completed_monotonic,
    exc_type).  Monotonic timestamps bracket the actual async_call for read-only
    diagnostics; they never change behaviour."""
    service_data = {
        _FIELD_ENTITY_ID: intent.cover_entity_id,
        _FIELD_POSITION: intent.target_position_ha,
    }
    started = time.monotonic()
    try:
        await _call_service(hass, _SERVICE_SET_POSITION, service_data, on_late_failure)
        return True, None, started, time.monotonic(), None
    except Exception as exc:
        return (False, f"cover.set_cover_position raised {type(exc).__name__}: {exc!s}",
                started, time.monotonic(), type(exc).__name__)


async def _dispatch_tilt(
    hass: HomeAssistant,
    intent: CoverIntent,
    on_late_failure: LateFailure | None = None,
) -> tuple[bool, str | None, float, float, str | None]:
    """Send cover.set_cover_tilt_position.

    Returns (sent_ok, error_str, started_monotonic, completed_monotonic,
    exc_type)."""
    service_data = {
        _FIELD_ENTITY_ID: intent.cover_entity_id,
        _FIELD_TILT_POSITION: intent.target_tilt,
    }
    started = time.monotonic()
    try:
        await _call_service(hass, _SERVICE_SET_TILT, service_data, on_late_failure)
        return True, None, started, time.monotonic(), None
    except Exception as exc:
        return (False, f"cover.set_cover_tilt_position raised {type(exc).__name__}: {exc!s}",
                started, time.monotonic(), type(exc).__name__)


# ---------------------------------------------------------------------------
# Main dispatch function
# ---------------------------------------------------------------------------

async def dispatch_cover_intent(
    hass: HomeAssistant,
    intent: CoverIntent,
    *,
    now_utc: datetime,
    on_late_failure: LateFailure | None = None,
) -> ExecutionResult:
    """Dispatch one CoverIntent to the appropriate HA cover service(s).

    This is the ONLY function that may issue cover service calls in SmartShading.

    Supports:
      MOVE_TO_POSITION              → cover.set_cover_position
      MOVE_TO_TILT                  → cover.set_cover_tilt_position
      MOVE_TO_POSITION_AND_TILT     → position first, then tilt (two calls)

    Returns one of: BLOCKED, NOT_ATTEMPTED, SENT, or FAILED.
    For MOVE_TO_POSITION_AND_TILT partial failure (position ok, tilt fails):
      status=SENT, tilt_error set, sent_at_utc reflects position dispatch time.
    """
    _require_utc(now_utc)

    # Gate 1: CommandFilter already blocked this intent.
    if not intent.allowed:
        return build_blocked_result(
            intent,
            reason=f"intent not allowed by CommandFilter: {intent.blocked_reason}",
        )

    # Gate 2: Recommendation-only mode (defensive — normally caught by gate 1).
    if intent.execution_mode == ExecutionMode.RECOMMENDATION_ONLY.value:
        return build_blocked_result(
            intent,
            reason="execution_mode is recommendation_only — no service call sent",
            blocked_reason=BLOCKED_RECOMMENDATION_ONLY,
        )

    # A cover without a position command: Home Assistant would refuse the call.  A
    # blind that can only be tilted still gets its tilt target.
    if intent.target_position_ha is not None:
        state = hass.states.get(intent.cover_entity_id)
        if lacks_position_command(state):
            if intent.target_tilt is None or not accepts_tilt_command(state):
                return build_not_attempted_result(
                    intent, reason=BLOCKED_COVER_NO_POSITION_COMMAND)
            intent = replace(
                intent, command_type=CoverCommandType.MOVE_TO_TILT,
                target_position_ha=None, target_position_internal=None)
        elif intent.target_tilt is not None and lacks_tilt_command(state):
            # The tilt target is the window's; this cover of it cannot be tilted.
            intent = replace(
                intent, command_type=CoverCommandType.MOVE_TO_POSITION, target_tilt=None)

    # Gate 3: Dispatch by command type.
    if intent.command_type is CoverCommandType.MOVE_TO_POSITION:
        if intent.target_position_ha is None:
            return build_not_attempted_result(
                intent,
                reason="target_position_ha is None — cannot dispatch cover.set_cover_position",
            )
        sent_ok, err, _t0, _t1, _et = await _dispatch_position(
            hass, intent, now_utc=now_utc, on_late_failure=on_late_failure)
        if not sent_ok:
            return _service_trace(build_failed_result(
                intent, error=err or "unknown", sent_at_utc=now_utc,
                reason=f"{err} for {intent.cover_entity_id!r}",
            ), started=_t0, completed=_t1, exc_type=_et)
        return _service_trace(build_sent_result(
            intent, sent_at_utc=now_utc,
            reason=(
                f"cover.set_cover_position dispatched: "
                f"entity={intent.cover_entity_id!r} "
                f"ha_position={intent.target_position_ha} "
                f"internal_position={intent.target_position_internal}"
            ),
        ), started=_t0, completed=_t1, exc_type=None)

    if intent.command_type is CoverCommandType.MOVE_TO_TILT:
        if intent.target_tilt is None:
            return build_not_attempted_result(
                intent,
                reason="target_tilt is None — cannot dispatch cover.set_cover_tilt_position",
            )
        tilt_ok, tilt_err, _t0, _t1, _et = await _dispatch_tilt(hass, intent, on_late_failure)
        if not tilt_ok:
            return _service_trace(replace(
                build_failed_result(
                    intent, error=tilt_err or "unknown", sent_at_utc=now_utc,
                    reason=f"{tilt_err} for {intent.cover_entity_id!r}",
                ),
                tilt_error=tilt_err,
            ), started=_t0, completed=_t1, exc_type=_et)
        return _service_trace(replace(
            build_sent_result(
                intent, sent_at_utc=now_utc,
                reason=(
                    f"cover.set_cover_tilt_position dispatched: "
                    f"entity={intent.cover_entity_id!r} tilt={intent.target_tilt}"
                ),
            ),
            tilt_sent=True,
        ), started=_t0, completed=_t1, exc_type=None)

    if intent.command_type is CoverCommandType.MOVE_TO_POSITION_AND_TILT:
        if intent.target_position_ha is None and intent.target_tilt is None:
            return build_not_attempted_result(
                intent, reason="both target_position_ha and target_tilt are None",
            )
        pos_sent_at = now_utc
        _pt0 = _pt1 = None
        # Step 1: position dispatch (if a position target exists).
        if intent.target_position_ha is not None:
            sent_ok, pos_err, _pt0, _pt1, _pet = await _dispatch_position(
                hass, intent, now_utc=now_utc, on_late_failure=on_late_failure)
            if not sent_ok:
                return _service_trace(build_failed_result(
                    intent, error=pos_err or "unknown", sent_at_utc=now_utc,
                    reason=f"position dispatch failed for {intent.cover_entity_id!r}: {pos_err}",
                ), started=_pt0, completed=_pt1, exc_type=_pet)
        # Step 2: tilt dispatch.
        if intent.target_tilt is None:
            return _service_trace(build_sent_result(
                intent, sent_at_utc=pos_sent_at,
                reason=(
                    f"cover.set_cover_position dispatched (no tilt target): "
                    f"entity={intent.cover_entity_id!r} ha_position={intent.target_position_ha}"
                ),
            ), started=_pt0, completed=_pt1, exc_type=None)
        tilt_ok, tilt_err, _tt0, _tt1, _tet = await _dispatch_tilt(hass, intent, on_late_failure)
        if not tilt_ok:
            # Position succeeded, tilt failed: the cover drives, so the command counts
            # as sent.  sent_at_utc reflects when position was dispatched.
            return _service_trace(replace(
                build_sent_result(
                    intent,
                    sent_at_utc=pos_sent_at,
                    reason=(
                        f"position sent but tilt dispatch failed "
                        f"for {intent.cover_entity_id!r}: {tilt_err}"
                    ),
                ),
                tilt_error=tilt_err,
            ), started=(_pt0 or _tt0), completed=_tt1, exc_type=_tet)
        return _service_trace(replace(
            build_sent_result(
                intent, sent_at_utc=pos_sent_at,
                reason=(
                    f"cover.set_cover_position and cover.set_cover_tilt_position dispatched: "
                    f"entity={intent.cover_entity_id!r} "
                    f"ha_position={intent.target_position_ha} tilt={intent.target_tilt}"
                ),
            ),
            tilt_sent=True,
        ), started=(_pt0 or _tt0), completed=_tt1, exc_type=None)

    # All other types (NO_OP, BLOCKED, STOP): no dispatch.
    return build_not_attempted_result(
        intent,
        reason=(
            f"command_type '{intent.command_type.value}' does not produce a service call "
            f"(NO_OP, BLOCKED, or STOP)"
        ),
    )
