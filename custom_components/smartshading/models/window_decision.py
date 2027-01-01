"""WindowDecision: the execution-oriented output of one evaluation cycle.

One WindowDecision is produced per window per cycle by the evaluator pipeline
(Tier 1–5).  It answers "what should happen" — not "what was observed."
Observation data lives in WindowObservation / EvaluationObservations (separate
concern, INV-14).
"""
from __future__ import annotations

from dataclasses import dataclass

from ..state_machine.states import DecisionCategory, ShadingState


@dataclass(frozen=True)
class WindowDecision:
    """What the evaluator tier that fired decided to do for one window.

    target_position uses the internal convention: 0 = fully open,
    100 = fully shaded / closed.  to_ha_position() converts to the
    HA cover convention when commanding a physical device.

    target_tilt is not set by any evaluator; the Coordinator calculates the tilt
    target when it builds the command.

    decided_by names the evaluator class or tier that produced this decision,
    primarily for logging and diagnostics (surfaces as a sensor attribute).

    category (v1.2.0-beta.1, T7) is the DecisionCategory this decision
    belongs to for Manual Override policy purposes — required (no default)
    so every construction site must state it explicitly; see
    state_machine/states.py:DecisionCategory for the full rationale (it is
    NOT derivable from shading_state, since e.g. STRONG_SHADE is returned by
    both a Tier 4 Protection evaluator and the Tier 5 Comfort evaluator).

    release_override (v1.2.0-beta.1, T10) is True only when
    evaluate_manual_override_policy() determines this candidate's category
    is exactly the kind of decision the ACTIVE override's configured
    release_strategy is waiting for (FIRST_COMFORT / FIRST_PROTECTION /
    FIRST_ANY_DECISION — see engines/override_release.py). It never mutates
    override state itself (this remains a pure model); the Coordinator reads
    this flag on the returned WindowDecision and calls
    OverrideDetector.clear() when it is True. Always False everywhere else —
    every other construction site in the codebase is unaffected by this
    field's default.
    """

    window_id: str
    shading_state: ShadingState
    target_position: int | None    # 0=open, 100=shaded; None = no explicit position command
    decided_by: str
    category: DecisionCategory
    target_tilt: int | None = None  # not set by any evaluator
    release_override: bool = False
