"""Presence entity aggregation — v1.2.0-beta.1, Beta.1-T5. No Home Assistant
dependency, consistent with the rest of engines/.

Architecture
------------
This module owns exactly ONE responsibility: turning a list of raw
`person.*` entity state strings into a single, policy-aggregated
PresenceReading (PRESENT / ABSENT / INDETERMINATE). Time-based debouncing
(the `absence_delay_min` grace period) is a SEPARATE, unrelated
responsibility that stays entirely in PresenceDebouncer
(engines/lifecycle_engine.py) — this module never sees a clock and
PresenceDebouncer never sees an entity string:

    entity states -> evaluate_presence_policy() -> PresenceReading
        -> Coordinator maps INDETERMINATE to a safe default -> bool
        -> PresenceDebouncer.is_absence_active() -> stable presence state

Why VACATION_HOME/VACATION_AWAY are not PresencePolicy values
---------------------------------------------------------------
T5's audit deliberately rejected folding "vacation" concepts into this
module. A PresencePolicy answers "how are the selected entities combined
into one signal" (an aggregation RULE over entity states) — it has no
opinion on what SmartShading should DO once that signal is known. "Vacation
at home" / "vacation away" describe an intended OPERATING STATE (which
schedule, which comfort thresholds, which shading behavior should apply),
not an entity-aggregation rule — cramming them in here would require this
module to start making product decisions it has no business making, and
would need to be un-done (a real migration) once a general Profile system
lands. That system is the correct home for "vacation" as a named operating
state; PresencePolicy stays a narrow, purely evaluative concept.

Indeterminate entities, and the ANY_AWAY / ALL_AWAY redundancy proof
--------------------------------------------------------------------------
An entity whose state is unknown, unavailable or missing counts neither as
home nor as away.  A policy reaches a definitive verdict only when no possible
state of the unreadable entities could change it:

- one confirmed "home" decides ANY_HOME (present) and INVERTED_ANY_HOME
  (absent), whatever the others are;
- without a confirmed "home", one unreadable entity leaves both of them
  INDETERMINATE, because that person may be at home.  ANY_HOME is absent, and
  INVERTED_ANY_HOME present, only when every entity is confirmed away;
- one confirmed "away" decides ALL_HOME (absent), see _evaluate_all_home().

ANY_AWAY and ALL_AWAY are redundant with ALL_HOME and ANY_HOME (which is why
only ANY_HOME / ALL_HOME / INVERTED_ANY_HOME are implemented — see
models/presence.py PresencePolicy docstring). Proof sketch: let D be a fully
readable set of entities, i.e. only "home"/"away" classifications. Then:
    any_away(D)  ==  NOT all_home(D)   (De Morgan, D has only 2 outcomes)
    all_away(D)  ==  NOT any_home(D)
So a policy defined as "present unless any_away" is IDENTICAL, for every
possible D, to a policy defined as "present iff all_home" — there is no D
for which they disagree. Same argument for "present unless all_away" vs
"present iff any_home". Only when D is empty do all four hypothetical
policies coincide anyway (all abstain). Implementing both members of either
pair would be two names for one behavior — exactly what T5 was asked to
avoid.

INDETERMINATE is mapped by the Coordinator, not here: it never starts an
absence, and it does not end one that was already confirmed.
"""
from __future__ import annotations

from ..models.presence import PresencePolicy, PresenceReading

_UNDETERMINABLE_STATES = ("unknown", "unavailable")


def classify_presence_state(raw_state: str | None) -> str:
    """Classify one entity's raw HA state string into "home" / "away" /
    "indeterminate". Never raises.

    Only the exact string "home" counts as home — anything else determinate
    (including "not_home" and any custom HA zone name a person entity may
    report) counts as away, matching pre-T5 Coordinator._read_presence()
    exactly (it never special-cased "not_home"; every non-"home",
    non-indeterminate state was already treated as away).
    """
    if raw_state is None or raw_state in _UNDETERMINABLE_STATES:
        return "indeterminate"
    return "home" if raw_state == "home" else "away"


def evaluate_presence_policy(
    raw_states: list[str | None], policy: PresencePolicy
) -> PresenceReading:
    """Aggregate raw presence-entity state strings into one PresenceReading
    under the given policy. Never raises.

    Unknown is not away: an unreadable entity leaves the verdict open unless
    the others already decide it (see module docstring).

    Empty input -> INDETERMINATE (no entities configured — the same
    "nothing to evaluate" outcome as every entity being indeterminate).
    """
    classifications = [classify_presence_state(s) for s in raw_states]
    determinate = [c for c in classifications if c != "indeterminate"]
    has_indeterminate = len(determinate) < len(classifications)

    if policy is PresencePolicy.ALL_HOME:
        return _evaluate_all_home(determinate, has_indeterminate)

    if "home" in determinate:
        any_home = True
    elif has_indeterminate or not determinate:
        return PresenceReading.INDETERMINATE
    else:
        any_home = False

    if policy is PresencePolicy.INVERTED_ANY_HOME:
        return PresenceReading.ABSENT if any_home else PresenceReading.PRESENT
    # ANY_HOME (legacy default) — also the fallback for any future/unknown
    # policy value, matching this codebase's "never crash, safe default"
    # convention elsewhere (e.g. config_entry_data.py's storage fallbacks).
    return PresenceReading.PRESENT if any_home else PresenceReading.ABSENT


def _evaluate_all_home(determinate: list[str], has_indeterminate: bool) -> PresenceReading:
    """ALL_HOME's asymmetric indeterminate handling (T5 pre-push review fix).

    "ALL home" promises unanimous confirmation, so it needs an asymmetric
    rule, the mirror image of ANY_HOME's:

    - ABSENT is definitive the moment ANY entity is confirmed away,
      REGARDLESS of how many others are indeterminate. One confirmed
      absence already disproves "all home" — nothing else needs to be
      known. This is also what keeps an in-progress absence-delay
      countdown robust against an unrelated entity's tracker glitching to
      "unknown" mid-countdown: as long as at least one entity is still
      confirmed away, ALL_HOME keeps reporting ABSENT, so a flaky second
      tracker can never spuriously look like "everyone's home again" and
      cancel a real, still-active absence sequence.
    - PRESENT requires EVERY entity to be positively confirmed home —
      an indeterminate entity (when no entity is confirmed away) means
      unanimity genuinely cannot be confirmed, so the honest answer is
      INDETERMINATE, not a silent PRESENT based on whoever happens to be
      readable. (INDETERMINATE still maps to "present" for the absence
      debounce input via the caller's policy-independent safety net — so
      this does not itself cause a false absence trigger; it only means
      the raw reading, e.g. in diagnostics, honestly reflects "not
      confirmed" instead of overclaiming certainty.)
    - Empty determinate set with no indeterminate entities cannot occur
      (that only happens when raw_states itself is empty, handled by the
      has_indeterminate=False, determinate=[] branch below exactly like
      "all indeterminate" would).
    """
    if "away" in determinate:
        return PresenceReading.ABSENT
    if has_indeterminate or not determinate:
        return PresenceReading.INDETERMINATE
    return PresenceReading.PRESENT  # every entity determinate, none away -> all home
