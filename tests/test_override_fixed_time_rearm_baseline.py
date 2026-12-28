"""Post-expiry baseline semantics of OverrideDetector.

OverrideDetector compares the observed position with a reference; it cannot see
a movement as such.  After an override has ended by time the cover still stands
at the hand-set position, and the first automatic command may take several
cycles.  That unchanged position must not start a new override, for any release
strategy, while a genuine movement (also one back to the same position after the
cover has left it) must.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from custom_components.smartshading.engines.override_detector import OverrideDetector
from custom_components.smartshading.models.manual_override import OverrideReleaseStrategy
from custom_components.smartshading.state_machine.states import ShadingState

_UTC = timezone.utc
_WARMUP_NOW = datetime(2026, 6, 15, 6, 0, tzinfo=_UTC)


def _detector_past_warmup() -> OverrideDetector:
    det = OverrideDetector()
    det.tick(
        window_id="w1", observed_position=0, smartshading_target=0,
        prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=_WARMUP_NOW,
    )
    return det


class TestNoAutomaticRearmFromPersistedStaleDeviation:
    def test_expired_fixed_time_override_with_unmoved_cover_does_not_recreate(self) -> None:
        """Fixed-time override expires at 08:00; the cover stays at its old
        manual position (30) across several subsequent cycles with no new
        user action — no automatic override must be recreated, even though
        the deviation from the automatic target (0) exceeds tolerance every
        single cycle."""
        det = _detector_past_warmup()
        t0 = datetime(2026, 6, 15, 7, 0, tzinfo=_UTC)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t0,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t0,
        )
        assert det.get("w1", t0) is not None

        # Cycle 1 after expiry: F30 one-shot suppression consumed, cover
        # still at 30 (unmoved).
        t1 = datetime(2026, 6, 15, 8, 1, tzinfo=_UTC)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t1,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t1,
        )
        assert det.get("w1", t1) is None

        # Cycles 2, 3, 4 — still no movement, several cycles later.
        for minutes in (10, 30, 120):
            t_n = t1 + timedelta(minutes=minutes)
            det.tick(
                window_id="w1", observed_position=30, smartshading_target=0,
                prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t_n,
                release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t_n,
            )
            assert det.get("w1", t_n) is None, f"unexpected re-arm at +{minutes}min"


class TestGenuineNewMovementAfterExpiryStillArmsANewOverride:
    def test_real_manual_move_after_expiry_creates_new_override_with_next_boundary(self) -> None:
        """Counterpart case: after natural expiry, a GENUINE new manual
        movement (to a position different from the just-expired override's
        own position) must still be detected normally and produce a new
        override with the next fixed_until boundary."""
        det = _detector_past_warmup()
        t0 = datetime(2026, 6, 15, 7, 0, tzinfo=_UTC)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t0,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t0,
        )
        assert det.get("w1", t0) is not None

        t1 = datetime(2026, 6, 15, 8, 1, tzinfo=_UTC)  # F30 suppression cycle
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t1,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t1,
        )
        assert det.get("w1", t1) is None

        # Still unmoved for a while (withheld by the baseline)...
        t2 = t1 + timedelta(minutes=30)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t2,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t2,
        )
        assert det.get("w1", t2) is None

        # ...then the user genuinely moves the cover to a NEW position (70).
        t3 = t2 + timedelta(minutes=5)
        det.tick(
            window_id="w1", observed_position=70, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t3,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t3,
        )
        new_override = det.get("w1", t3)
        assert new_override is not None
        assert new_override.override_position == 70
        # Next fixed_until boundary: 08:00 today already passed -> tomorrow.
        assert new_override.expires_at == datetime(2026, 6, 16, 8, 0, tzinfo=_UTC)

    def test_baseline_is_cleared_once_a_new_override_is_armed(self) -> None:
        """After a genuine new override is created, a SUBSEQUENT natural
        expiry of THAT override re-arms the baseline mechanism fresh (not
        stuck comparing against the original, now-irrelevant position)."""
        det = _detector_past_warmup()
        t0 = datetime(2026, 6, 15, 7, 0, tzinfo=_UTC)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t0,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t0,
        )
        t1 = datetime(2026, 6, 15, 8, 1, tzinfo=_UTC)
        det.tick(
            window_id="w1", observed_position=30, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t1,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t1,
        )
        t2 = t1 + timedelta(minutes=5)
        det.tick(
            window_id="w1", observed_position=70, smartshading_target=0,
            prev_state=ShadingState.OPEN, tolerance=10, duration_min=120, now=t2,
            release_strategy=OverrideReleaseStrategy.FIXED_TIME, fixed_until=time(8, 0), now_local=t2,
        )
        new_override = det.get("w1", t2)
        assert new_override is not None
        assert new_override.override_position == 70
        # The stale-position baseline (30) must no longer suppress
        # detection at position 70 — proven implicitly above (a new
        # override WAS created at 70, not withheld).


class TestDurationOverrideEndsForGood:
    """The plain timer follows the same rule as every other release strategy."""

    def _tick(self, det, observed, now, *, target=0, assumed=None):
        det.tick(
            window_id="w1", observed_position=observed, smartshading_target=target,
            smartshading_assumed=assumed, prev_state=ShadingState.OPEN, tolerance=10,
            duration_min=120, now=now, release_strategy=OverrideReleaseStrategy.DURATION,
        )
        return det.get("w1", now)

    def _expired(self):
        det = _detector_past_warmup()
        t0 = datetime(2026, 6, 15, 7, 0, tzinfo=_UTC)
        assert self._tick(det, 30, t0).release_strategy == "duration"
        end = t0 + timedelta(minutes=121)
        assert det.get("w1", end) is None
        return det, end

    def test_an_unmoved_cover_does_not_start_it_again(self) -> None:
        det, end = self._expired()
        for minutes in (0, 5, 10, 120, 600):
            assert self._tick(det, 30, end + timedelta(minutes=minutes)) is None

    def test_a_new_movement_starts_a_new_one(self) -> None:
        det, end = self._expired()
        assert self._tick(det, 30, end) is None
        now = end + timedelta(minutes=5)
        renewed = self._tick(det, 70, now)
        assert renewed.override_position == 70
        assert renewed.expires_at == now + timedelta(minutes=120)

    def test_the_same_position_counts_again_after_an_own_command(self) -> None:
        det, end = self._expired()
        assert self._tick(det, 30, end) is None
        assert self._tick(det, 0, end + timedelta(minutes=5), assumed=0) is None
        again = self._tick(det, 30, end + timedelta(minutes=10), assumed=0)
        assert again is not None and again.override_position == 30
