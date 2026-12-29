"""Global Dispatch Throttle and Serial Dispatch — Step 9G8 / Step 10.

GlobalDispatchThrottle
----------------------
Tracks the last confirmed cover dispatch and computes how long the next
dispatch must wait to respect the minimum inter-dispatch gap.  Uses an
injectable monotonic clock (defaults to ``time.monotonic``) so elapsed-time
measurement is immune to wall-clock adjustments (NTP, timezone changes).

GlobalSerialDispatch
--------------------
Combines the priority-aware admission (``PriorityAdmission``) with a
GlobalDispatchThrottle.  Must be shared across ALL zone coordinators so cover
service calls from different zones are serialised in addition to being
throttled.

  Admission purpose: Only one coordinator may dispatch at a time.  Without it
                    two coordinators could both see "wait=0" and dispatch at
                    the same time -- a burst.  Admission is ordered by class
                    (Safety before not-yet-admitted normals, arrival order
                    within a class); it is not a plain FIFO lock.

  Throttle purpose: The holder of the admission still waits until the minimum
                    inter-dispatch interval has elapsed since the *previous*
                    dispatch (which may have come from a different zone).

Usage in the coordinator's Safety fast lane::

    async with self._serial_dispatch.admit(safety=True) as admission:
        wait = self._serial_dispatch.time_until_next_allowed()
        if wait.total_seconds() > 0:
            await asyncio.sleep(wait.total_seconds())
        result = await dispatch_cover_intent(hass, intent, now_utc=dt_util.utcnow())
        if result.status is ExecutionStatus.SENT:
            self._serial_dispatch.record_dispatch(dt_util.utcnow())

Comfort dispatch holds the admission only around the service call itself
(DispatchPlanExecutor paces the covers and waits for completion outside it).
Only one cover command is in flight at any moment, which is the desired
behaviour for Somfy RTS and similar RF-based systems.

Safety behavior
---------------
Admission is priority-aware (``PriorityAdmission``): a Safety request
(STORM_SAFE / WIND_SAFE / RAIN_SAFE) is admitted before every normal request
that has not been admitted yet, independent of arrival order; among
themselves Safety requests and normal requests are admitted strictly in
arrival order.  Safety still waits for the throttle like every other command
-- the minimum interval is a timing gate, not a queue position -- and a
request that is already admitted is never revoked.  Safety is exempt from
stale-intent cancellation (it always dispatches even if the generation
changed).

A normal request that is admitted must not hold the admission through a long
wait while Safety queues up: waits performed under admission end as soon as
``safety_waiting`` is true (see ``safety_waiting_event``), and normal plans of
other zones that are waiting outside the admission are ended by the
integration-wide ``safety_epoch`` signal (see ``SafetyEpochSignal``).

Zone packages and normal pacing (one global coordination)
---------------------------------------------------------
Admission orders single service calls.  It does NOT decide which zone's normal
travel may run, because a zone's completion wait and settle pause happen outside
it.  Two additional pieces of the SAME component close that gap, for normal
(non-Safety) travel only:

  ZonePackageGate  -- at most one zone's current normal package runs at a time;
                      waiting zones are served FIFO, one waiting ticket per zone.
                      Whoever holds the package does its own pacing; the gate
                      never sends anything and never touches Safety.
  NormalPacing     -- the earliest permitted start of the next normal command
                      (2 s after an end-position command start, completion plus
                      2 s settle after an intermediate command), kept across
                      packages and zones.

Safety never takes a package and never consults the pacing; it only goes through
the admission, exactly as before.  Waiting for a package is abortable by the
same signals as every other normal wait (local cancellation, any zone's Safety).

Monotonic clock
---------------
Elapsed time is measured with a monotonic clock (``time.monotonic`` by
default) so NTP adjustments and wall-clock jumps cannot shorten the interval.
The ``last_dispatch_at`` property still returns a wall-clock ``datetime`` for
human-readable diagnostics.

This module has no Home Assistant dependency.  Pure Python.  Testable without HA.
"""
from __future__ import annotations

import asyncio
import heapq
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Protocol

from .normal_pacing import NormalPacing


DEFAULT_GLOBAL_DISPATCH_INTERVAL_SECONDS: float = 2.0
"""Default minimum time between cover service calls (seconds).

Chosen for Somfy RTS / ESP-Somfy reliability: 2.0 seconds gives a single-
threaded RF gateway enough time to complete one transmission before the next
command arrives (F32 field fix — raised from 1.5s after a same-second RF
collision report).  Deliberately conservative — reliability over throughput.
Coordinator cycles are 5 minutes apart, so any intra-cycle burst is at most
a handful of covers, and the total additional wait is a few seconds.
"""

MonoClock = Callable[[], float]
"""Type alias for an injectable monotonic clock function (returns float seconds)."""


class GlobalDispatchThrottle:
    """Integration-wide minimum inter-dispatch interval.

    Tracks the monotonic timestamp of the most recent confirmed SENT dispatch
    and computes how long the next dispatch must wait.

    The wall-clock ``last_dispatch_at`` is kept separately for diagnostics only
    and is never used for elapsed-time calculations.

    Usage pattern (coordinator dispatch loop)::

        wait = throttle.time_until_next_allowed()
        if wait.total_seconds() > 0:
            await asyncio.sleep(wait.total_seconds())

        result = await dispatch_cover_intent(hass, intent, now_utc=dt_util.utcnow())

        if result.status is ExecutionStatus.SENT:
            throttle.record_dispatch(dt_util.utcnow())
    """

    def __init__(
        self,
        min_interval: timedelta | None = None,
        mono_clock: MonoClock | None = None,
    ) -> None:
        self._min_interval: timedelta = (
            min_interval
            if min_interval is not None
            else timedelta(seconds=DEFAULT_GLOBAL_DISPATCH_INTERVAL_SECONDS)
        )
        self._mono_clock: MonoClock = (
            mono_clock if mono_clock is not None else time.monotonic
        )
        self._last_dispatch_mono: float | None = None
        self._last_dispatch_at: datetime | None = None

    @property
    def min_interval(self) -> timedelta:
        """Configured minimum interval between dispatches."""
        return self._min_interval

    @property
    def last_dispatch_at(self) -> datetime | None:
        """Wall-clock UTC timestamp of the most recent recorded dispatch.
        None when no dispatch has been recorded yet.  For diagnostics only —
        not used for elapsed-time calculation."""
        return self._last_dispatch_at

    def time_until_next_allowed(self) -> timedelta:
        """Return the remaining wait before the next dispatch is allowed.

        Uses the injectable monotonic clock so the result is immune to
        wall-clock jumps.

        Returns ``timedelta(0)`` when:

        - No dispatch has been recorded yet (first dispatch is always immediate).
        - The minimum interval has fully elapsed since the last dispatch.

        Returns a positive ``timedelta`` when the minimum interval has not yet
        elapsed and the caller must sleep before dispatching.
        """
        if self._last_dispatch_mono is None:
            return timedelta(0)
        elapsed = self._mono_clock() - self._last_dispatch_mono
        remaining = self._min_interval.total_seconds() - elapsed
        return timedelta(seconds=remaining) if remaining > 0 else timedelta(0)

    def record_dispatch(self, now: datetime) -> None:
        """Record that a dispatch occurred.

        Must be called after every SENT result — for both safety and non-safety
        commands.  BLOCKED, NOT_ATTEMPTED, and FAILED results must NOT call
        this method, as no service call was confirmed sent.

        Parameters
        ----------
        now:
            Wall-clock UTC timestamp of the dispatch.  Stored in
            ``last_dispatch_at`` for diagnostics.  Elapsed time is always
            measured with the injected monotonic clock, not from this value.
        """
        self._last_dispatch_mono = self._mono_clock()
        self._last_dispatch_at = now

ADMISSION_SAFETY: int = 0
"""Admission priority of a Safety request (lower value = admitted first)."""
ADMISSION_NORMAL: int = 1
"""Admission priority of every other request."""


@dataclass(order=True)
class _Waiter:
    """One queued admission request.  Ordered by (priority, arrival)."""

    priority: int
    seq: int
    future: asyncio.Future = field(compare=False)
    queued_mono: float = field(compare=False, default=0.0)


@dataclass(frozen=True, slots=True)
class AdmissionInfo:
    """What one admission request experienced (diagnostics only)."""

    priority: int
    wait_ms: float
    overtaken: int
    """How many normal requests that arrived earlier were admitted AFTER this
    (Safety) request -- 0 for normal requests."""


class SafetyEpochSignal:
    """Edge-triggered, integration-wide "a Safety request entered admission
    after this signal was created" signal.

    Created by a normal plan when it starts; ``is_set()`` turns true -- and
    ``wait()`` returns -- as soon as ANY zone's Safety request enters the
    admission afterwards.  A plan that starts later is not affected by an
    earlier Safety request, so an aborted plan being re-evaluated does not
    abort itself again.  Satisfies the executor's ``CancellationSignal``.
    """

    def __init__(self, admission: "PriorityAdmission") -> None:
        self._admission = admission
        self._since = admission.safety_epoch

    def is_set(self) -> bool:
        return self._admission.safety_epoch != self._since

    async def wait(self) -> None:
        while not self.is_set():
            await self._admission._wait_for_epoch_change()


class PriorityAdmission:
    """Integration-wide serial admission with an explicit priority queue.

    API-compatible with the ``asyncio.Lock`` it replaces (``acquire`` /
    ``release`` / ``locked`` / ``async with``), so every existing user keeps
    working; a bare ``acquire()`` is a NORMAL request.

    Invariants
    ----------
    * At most one holder.  Ownership is handed from ``release()`` straight to
      the best queued waiter -- the admission never becomes free in between,
      so a newcomer cannot barge past a queued request.
    * The next holder is the waiter with the smallest ``(priority, arrival)``:
      Safety before every not-yet-admitted normal request regardless of
      arrival order; FIFO within one priority class.  Nothing here ranks
      Safety kinds against each other.
    * A waiter cancelled while queued is removed immediately.  A waiter that
      was handed the admission but is cancelled before it resumed passes the
      admission on, so ownership is never leaked.
    * Normal requests cannot starve: only a Safety request ever overtakes
      them, and a Safety request is bounded by its own dispatch.
    """

    def __init__(self, mono_clock: Callable[[], float] | None = None) -> None:
        self._mono: Callable[[], float] = mono_clock or time.monotonic
        self._held = False
        self._holder_priority: int | None = None
        self._queue: list[_Waiter] = []
        self._seq = 0
        self._safety_epoch = 0
        self._epoch_waiters: list[asyncio.Future] = []
        self._safety_waiting_event: asyncio.Event | None = None
        # Counters (diagnostics)
        self._admitted_total = 0
        self._admitted_safety = 0
        self._safety_overtook_total = 0
        self._cancelled_waiting_total = 0
        self._last_info: AdmissionInfo | None = None

    # -- lock-compatible surface ------------------------------------------

    def locked(self) -> bool:
        return self._held

    @property
    def is_free(self) -> bool:
        """True when a request would be admitted at once (not held, nobody queued)."""
        return not self._held and not self._queue

    async def acquire(self, priority: int = ADMISSION_NORMAL) -> bool:
        return (await self.acquire_with_info(priority)) is not None

    async def acquire_with_info(self, priority: int = ADMISSION_NORMAL) -> AdmissionInfo:
        started = self._mono()
        if priority == ADMISSION_SAFETY:
            self._safety_epoch += 1
            self._notify_epoch()
        self._seq += 1
        waiter = _Waiter(priority, self._seq, None)  # type: ignore[arg-type]
        if not self._held and not self._queue:
            self._held = True
            self._holder_priority = priority
            return self._admitted(waiter, started, overtaken=0)
        loop = asyncio.get_running_loop()
        waiter.future = loop.create_future()
        waiter.queued_mono = started
        heapq.heappush(self._queue, waiter)
        self._sync_safety_waiting()
        try:
            await waiter.future
        except asyncio.CancelledError:
            if waiter.future.done() and not waiter.future.cancelled():
                # Handed the admission and cancelled before resuming: pass it on.
                self.release()
            else:
                self._remove(waiter)
                self._cancelled_waiting_total += 1
            raise
        overtaken = 0
        if priority == ADMISSION_SAFETY:
            overtaken = waiter.future.result()
        return self._admitted(waiter, started, overtaken=overtaken)

    def release(self) -> None:
        if not self._held:
            raise RuntimeError("PriorityAdmission is not held")
        self._held = False
        self._holder_priority = None
        self._grant_next()

    async def __aenter__(self) -> "PriorityAdmission":
        await self.acquire()
        return self

    async def __aexit__(self, *exc) -> None:
        self.release()

    def admit(self, *, safety: bool, abort: "AbortSignal | None" = None) -> "_Admission":
        """Async context manager that admits a request of the given class and
        exposes its :class:`AdmissionInfo` as ``.info`` once entered.

        With ``abort`` the wait for the admission ends as soon as the signal is
        set: the context is then entered with ``.aborted`` True, holds nothing
        and releases nothing on exit (A6: a plan that is cancelled or unloaded
        must not stay queued behind another holder)."""
        return _Admission(self, ADMISSION_SAFETY if safety else ADMISSION_NORMAL, abort)

    # -- signals ------------------------------------------------------------

    @property
    def safety_epoch(self) -> int:
        """Counts Safety requests that ever entered admission (monotonic)."""
        return self._safety_epoch

    @property
    def safety_waiting(self) -> bool:
        """True while at least one Safety request is queued (not yet admitted)."""
        return any(w.priority == ADMISSION_SAFETY for w in self._queue)

    @property
    def safety_waiting_event(self) -> asyncio.Event:
        """Set while ``safety_waiting`` is true.  Created lazily inside the loop."""
        if self._safety_waiting_event is None:
            self._safety_waiting_event = asyncio.Event()
            self._sync_safety_waiting()
        return self._safety_waiting_event

    # -- diagnostics ----------------------------------------------------------

    @property
    def queued_count(self) -> int:
        return len(self._queue)

    @property
    def queued_safety_count(self) -> int:
        return sum(1 for w in self._queue if w.priority == ADMISSION_SAFETY)

    @property
    def holder_priority(self) -> int | None:
        return self._holder_priority

    @property
    def last_info(self) -> AdmissionInfo | None:
        return self._last_info

    def stats(self) -> dict:
        return {
            "held": self._held,
            "holder_is_safety": self._holder_priority == ADMISSION_SAFETY,
            "queued": len(self._queue),
            "queued_safety": self.queued_safety_count,
            "admitted_total": self._admitted_total,
            "admitted_safety": self._admitted_safety,
            "safety_overtook_total": self._safety_overtook_total,
            "cancelled_while_waiting_total": self._cancelled_waiting_total,
            "safety_epoch": self._safety_epoch,
        }

    # -- internals ------------------------------------------------------------

    def _admitted(self, waiter: _Waiter, started: float, *, overtaken: int) -> AdmissionInfo:
        info = AdmissionInfo(
            priority=waiter.priority,
            wait_ms=max(0.0, (self._mono() - started) * 1000.0),
            overtaken=overtaken,
        )
        self._admitted_total += 1
        if waiter.priority == ADMISSION_SAFETY:
            self._admitted_safety += 1
            self._safety_overtook_total += overtaken
        self._last_info = info
        return info

    def _grant_next(self) -> None:
        while self._queue:
            waiter = heapq.heappop(self._queue)
            if waiter.future.done():          # cancelled while queued
                continue
            self._held = True
            self._holder_priority = waiter.priority
            overtaken = 0
            if waiter.priority == ADMISSION_SAFETY:
                overtaken = sum(
                    1 for w in self._queue
                    if w.priority == ADMISSION_NORMAL and w.seq < waiter.seq
                )
            waiter.future.set_result(overtaken)
            break
        self._sync_safety_waiting()

    def _remove(self, waiter: _Waiter) -> None:
        try:
            self._queue.remove(waiter)
        except ValueError:
            return
        heapq.heapify(self._queue)
        self._sync_safety_waiting()

    def _sync_safety_waiting(self) -> None:
        ev = self._safety_waiting_event
        if ev is None:
            return
        if self.safety_waiting:
            ev.set()
        else:
            ev.clear()

    def _notify_epoch(self) -> None:
        waiters, self._epoch_waiters = self._epoch_waiters, []
        for fut in waiters:
            if not fut.done():
                fut.set_result(None)

    async def _wait_for_epoch_change(self) -> None:
        fut = asyncio.get_running_loop().create_future()
        self._epoch_waiters.append(fut)
        try:
            await fut
        finally:
            try:
                self._epoch_waiters.remove(fut)
            except ValueError:
                pass


class AbortSignal(Protocol):
    """Anything with ``wait()``/``is_set()`` (an ``asyncio.Event``, a cancellation signal)."""

    def is_set(self) -> bool: ...
    async def wait(self) -> object: ...


class _Admission:
    """``async with admission.admit(safety=...) as adm`` -> ``adm.info``."""

    def __init__(
        self, admission: PriorityAdmission, priority: int, abort: AbortSignal | None = None,
    ) -> None:
        self._admission = admission
        self._priority = priority
        self._abort = abort
        self.info: AdmissionInfo | None = None
        self.aborted = False

    async def __aenter__(self) -> "_Admission":
        if self._abort is None:
            self.info = await self._admission.acquire_with_info(self._priority)
            return self
        if self._abort.is_set():
            self.aborted = True
            return self
        if self._admission.is_free:
            # Nothing to wait for: granted without a suspension, exactly as
            # without an abort signal.
            self.info = await self._admission.acquire_with_info(self._priority)
            return self
        acquire = asyncio.ensure_future(self._admission.acquire_with_info(self._priority))
        watch = asyncio.ensure_future(self._abort.wait())
        try:
            await asyncio.wait({acquire, watch}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            if acquire.done() and not acquire.cancelled() and acquire.exception() is None:
                # Admitted, but cancelled before this context took it over: pass it on.
                self._admission.release()
            acquire.cancel()
            watch.cancel()
            raise
        watch.cancel()
        if acquire.done() and not acquire.cancelled():
            self.info = acquire.result()
            return self
        # The signal won while still queued: leave the queue (a grant that raced
        # the cancellation is handed on by acquire_with_info itself).
        acquire.cancel()
        try:
            await acquire
        except asyncio.CancelledError:
            pass
        self.aborted = True
        return self

    async def __aexit__(self, *exc) -> None:
        if not self.aborted:
            self._admission.release()


# ---------------------------------------------------------------------------
# Zone package gate
# ---------------------------------------------------------------------------

PACKAGE_GRANTED = "granted"
PACKAGE_ABORTED = "aborted"
PACKAGE_SUPERSEDED = "superseded"
PACKAGE_WITHDRAWN = "withdrawn"

_ST_WAITING = "waiting"
_ST_SLOT = "slot"          # keeps a replaced waiting ticket's queue position; never granted
_ST_ACTIVE = "active"
_ST_DONE = "done"


class _PackageTicket:
    __slots__ = ("zone_key", "owner", "seq", "future", "state", "enqueued_mono",
                 "position", "inherited")

    def __init__(self, zone_key: str, owner: object, seq: int, enqueued_mono: float) -> None:
        self.zone_key = zone_key
        self.owner = owner
        self.seq = seq
        self.future: asyncio.Future | None = None
        self.state = _ST_WAITING
        self.enqueued_mono = enqueued_mono
        self.position = 0
        self.inherited = False


@dataclass(frozen=True, slots=True)
class PackageInfo:
    """What one package request experienced (diagnostics only)."""

    wait_ms: float
    position: int
    """Number of packages (active one included) that were ahead when this request queued."""
    inherited_slot: bool
    """True when a replaced waiting ticket's queue position was taken over."""


class ZonePackageGate:
    """At most one zone's current normal package runs at a time.

    A zone is identified by ``zone_key`` (its config entry); ``owner`` is the
    coordinator instance, so that tearing down an old instance never removes the
    tickets of its successor.

    Invariants
    ----------
    * Grants are atomic: ``release`` hands the package straight to the oldest
      waiting ticket in the same synchronous step; there is no window in which it
      is free while somebody waits, and no wake-up can be lost.
    * FIFO by first arrival.  A zone has at most one waiting ticket: a newer
      request of the same zone replaces it and takes over its position (a stale
      package is never revived, and the zone is neither promoted nor demoted).
      A zone that finished or lost its ACTIVE package registers anew at the tail.
    * ``release`` is identity-guarded and idempotent.  A waiter cancelled while
      queued leaves the queue; one cancelled right after it was granted passes
      the package on.
    * The gate owns no lock that is held across anything else: it never awaits
      while mutating, and Safety does not use it.
    """

    def __init__(self, pacing: NormalPacing, mono_clock: Callable[[], float] | None = None) -> None:
        self._pacing = pacing
        self._mono: Callable[[], float] = mono_clock or time.monotonic
        self._active: _PackageTicket | None = None
        self._active_since: float = 0.0
        self._queue: list[_PackageTicket] = []
        self._seq = 0
        self._granted_total = 0
        self._superseded_total = 0
        self._withdrawn_total = 0
        self._cancelled_waiting_total = 0
        self._last_release_reason: str | None = None
        self._last_wait_ms: float | None = None

    # -- request ---------------------------------------------------------------

    async def acquire(self, zone_key: str, owner: object):
        """Wait for the package.  Returns ``(ticket, outcome, info)``; ``ticket`` is
        only set for ``PACKAGE_GRANTED`` and must be released by the caller."""
        started = self._mono()
        inherited_seq: int | None = None
        for old in list(self._queue):
            if old.zone_key != zone_key:
                continue
            inherited_seq = old.seq if inherited_seq is None else min(inherited_seq, old.seq)
            self._queue.remove(old)
            if old.state == _ST_WAITING and old.future is not None and not old.future.done():
                old.future.set_result(PACKAGE_SUPERSEDED)
                self._superseded_total += 1
            old.state = _ST_DONE
        self._seq += 1
        ticket = _PackageTicket(
            zone_key, owner, inherited_seq if inherited_seq is not None else self._seq, started)
        ticket.inherited = inherited_seq is not None
        ahead = sum(1 for w in self._queue if w.state == _ST_WAITING and w.seq < ticket.seq)
        ticket.position = ahead + (1 if self._active is not None else 0)
        if self._active is None and not any(w.state == _ST_WAITING for w in self._queue):
            return self._activate(ticket, started)
        loop = asyncio.get_running_loop()
        ticket.future = loop.create_future()
        self._insert(ticket)
        try:
            outcome = await ticket.future
        except asyncio.CancelledError:
            if ticket.state == _ST_ACTIVE:
                self.release(ticket, reason="cancelled_after_grant")
            else:
                self._remove(ticket)
                self._cancelled_waiting_total += 1
            raise
        if outcome != PACKAGE_GRANTED:
            return None, outcome, None
        info = self._info(ticket, started)
        self._last_wait_ms = info.wait_ms
        return ticket, outcome, info

    def _activate(self, ticket: _PackageTicket, started: float):
        ticket.state = _ST_ACTIVE
        self._active = ticket
        self._active_since = self._mono()
        self._granted_total += 1
        info = self._info(ticket, started)
        self._last_wait_ms = info.wait_ms
        return ticket, PACKAGE_GRANTED, info

    def _info(self, ticket: _PackageTicket, started: float) -> PackageInfo:
        return PackageInfo(
            wait_ms=max(0.0, (self._mono() - started) * 1000.0),
            position=ticket.position,
            inherited_slot=ticket.inherited,
        )

    # -- release / replacement --------------------------------------------------

    def release(self, ticket: _PackageTicket, *, now: float | None = None,
                reason: str | None = None) -> bool:
        """Free the package (identity-guarded, idempotent) and hand it on.

        ``now`` is the plan clock's current time: a travel that was started and
        never resolved keeps its bounded conservative boundary in the pacing."""
        if self._active is not ticket:
            return False
        if now is not None:
            self._pacing.resolve_pending(now)
        self._active = None
        ticket.state = _ST_DONE
        self._last_release_reason = reason
        self._grant_next()
        return True

    def retain_slot(self, zone_key: str, owner: object) -> bool:
        """The zone's waiting ticket is being replaced by a fresh evaluation:
        its waiter ends (superseded) and its queue position is kept for the
        replacement.  False when the zone had no waiting ticket."""
        for t in self._queue:
            if t.zone_key == zone_key and t.owner is owner and t.state == _ST_WAITING:
                t.state = _ST_SLOT
                if t.future is not None and not t.future.done():
                    t.future.set_result(PACKAGE_SUPERSEDED)
                self._superseded_total += 1
                return True
        return False

    def drop_slot(self, zone_key: str, owner: object) -> None:
        """Forget a kept position that was never claimed (idempotent)."""
        for t in list(self._queue):
            if t.zone_key == zone_key and t.owner is owner and t.state == _ST_SLOT:
                self._queue.remove(t)
                t.state = _ST_DONE

    def withdraw(self, zone_key: str, owner: object) -> int:
        """Remove the zone's waiting ticket and kept position (no replacement is
        coming).  The ACTIVE package is not touched: its holder releases it."""
        removed = 0
        for t in list(self._queue):
            if t.zone_key != zone_key or t.owner is not owner:
                continue
            self._queue.remove(t)
            if t.state == _ST_WAITING and t.future is not None and not t.future.done():
                t.future.set_result(PACKAGE_WITHDRAWN)
                self._withdrawn_total += 1
            t.state = _ST_DONE
            removed += 1
        return removed

    def discard_owner(self, owner: object) -> int:
        """Teardown of one coordinator instance: remove only ITS waiting tickets and
        kept positions (a successor instance of the same zone is not affected)."""
        removed = 0
        for t in list(self._queue):
            if t.owner is not owner:
                continue
            self._queue.remove(t)
            if t.state == _ST_WAITING and t.future is not None and not t.future.done():
                t.future.set_result(PACKAGE_WITHDRAWN)
                self._withdrawn_total += 1
            t.state = _ST_DONE
            removed += 1
        return removed

    # -- internals ----------------------------------------------------------------

    def _insert(self, ticket: _PackageTicket) -> None:
        idx = len(self._queue)
        for i, other in enumerate(self._queue):
            if other.seq > ticket.seq:
                idx = i
                break
        self._queue.insert(idx, ticket)

    def _remove(self, ticket: _PackageTicket) -> None:
        try:
            self._queue.remove(ticket)
        except ValueError:
            pass
        ticket.state = _ST_DONE

    def _grant_next(self) -> None:
        for t in list(self._queue):
            if t.state != _ST_WAITING:
                continue
            if t.future is None or t.future.done():      # cancelled while queued
                self._queue.remove(t)
                continue
            self._queue.remove(t)
            t.state = _ST_ACTIVE
            self._active = t
            self._active_since = self._mono()
            self._granted_total += 1
            t.future.set_result(PACKAGE_GRANTED)
            return

    # -- diagnostics ----------------------------------------------------------------

    @property
    def is_free(self) -> bool:
        return self._active is None and not any(t.state == _ST_WAITING for t in self._queue)

    @property
    def active(self) -> bool:
        return self._active is not None

    @property
    def queued_count(self) -> int:
        return sum(1 for t in self._queue if t.state == _ST_WAITING)

    @property
    def slot_count(self) -> int:
        return sum(1 for t in self._queue if t.state == _ST_SLOT)

    def waiting_position(self, zone_key: str, owner: object) -> int | None:
        """1-based place of the zone's waiting ticket in the FIFO order, else None."""
        place = 0
        for t in self._queue:
            if t.state != _ST_WAITING:
                continue
            place += 1
            if t.zone_key == zone_key and t.owner is owner:
                return place
        return None

    def holds(self, zone_key: str, owner: object) -> bool:
        a = self._active
        return a is not None and a.zone_key == zone_key and a.owner is owner

    def stats(self) -> dict:
        return {
            "active": self._active is not None,
            "active_ms": (
                round(max(0.0, self._mono() - self._active_since) * 1000.0)
                if self._active is not None else None),
            "queued": self.queued_count,
            "kept_positions": self.slot_count,
            "granted_total": self._granted_total,
            "superseded_total": self._superseded_total,
            "withdrawn_total": self._withdrawn_total,
            "cancelled_while_waiting_total": self._cancelled_waiting_total,
            "last_release_reason": self._last_release_reason,
            "last_wait_ms": (None if self._last_wait_ms is None else round(self._last_wait_ms, 1)),
        }


class _PackageContext:
    """``async with serial.package(key, owner, abort=..., clock=...) as pkg`` ->
    ``pkg.outcome`` / ``pkg.info``.  Not granted (aborted, replaced, withdrawn):
    the context holds nothing and releases nothing on exit."""

    def __init__(self, gate: ZonePackageGate, zone_key: str, owner: object,
                 abort: "AbortSignal | None", clock: Callable[[], float] | None) -> None:
        self._gate = gate
        self._zone_key = zone_key
        self._owner = owner
        self._abort = abort
        self._clock = clock
        self._ticket: _PackageTicket | None = None
        self.outcome: str = PACKAGE_ABORTED
        self.info: PackageInfo | None = None
        self.reason: str | None = None

    @property
    def granted(self) -> bool:
        return self.outcome == PACKAGE_GRANTED

    async def __aenter__(self) -> "_PackageContext":
        gate = self._gate
        if self._abort is not None and self._abort.is_set():
            self.outcome = PACKAGE_ABORTED
            return self
        if self._abort is None or gate.is_free:
            ticket, self.outcome, self.info = await gate.acquire(self._zone_key, self._owner)
            self._ticket = ticket
            return self
        acquire = asyncio.ensure_future(gate.acquire(self._zone_key, self._owner))
        watch = asyncio.ensure_future(self._abort.wait())
        try:
            await asyncio.wait({acquire, watch}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            if acquire.done() and not acquire.cancelled() and acquire.exception() is None:
                # Granted, but cancelled before this context took it over: pass it on.
                ticket, _, _ = acquire.result()
                if ticket is not None:
                    gate.release(ticket, reason="cancelled_after_grant")
            acquire.cancel()
            watch.cancel()
            raise
        watch.cancel()
        if acquire.done() and not acquire.cancelled():
            ticket, self.outcome, self.info = acquire.result()
            self._ticket = ticket
            return self
        acquire.cancel()                      # a grant that raced is handed on by acquire()
        try:
            await acquire
        except asyncio.CancelledError:
            pass
        self.outcome = PACKAGE_ABORTED
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        ticket, self._ticket = self._ticket, None
        if ticket is None:
            return
        reason = self.reason or ("error" if exc_type is not None else "released")
        now = self._clock() if self._clock is not None else None
        self._gate.release(ticket, now=now, reason=reason)


class GlobalSerialDispatch:
    """Integration-wide serial cover dispatch: PriorityAdmission + GlobalDispatchThrottle.

    A single instance must be shared across ALL SmartShading zone coordinators
    (stored in hass.data[DOMAIN][DATA_GLOBAL_DISPATCH]) so cover service calls
    from different zones are serialised.

    See module docstring for correct usage.
    """

    def __init__(
        self,
        min_interval: timedelta | None = None,
        mono_clock: MonoClock | None = None,
    ) -> None:
        # The admission holds no loop-bound object until a waiter queues, so it
        # can be created eagerly; it survives config-entry reloads with this
        # (shared) instance.
        self._admission: PriorityAdmission = PriorityAdmission()
        self._throttle: GlobalDispatchThrottle = GlobalDispatchThrottle(
            min_interval, mono_clock
        )
        # Normal-travel coordination (zone packages + shared pacing); Safety
        # uses neither.  Same component, same lifetime, no second dispatcher.
        self._pacing: NormalPacing = NormalPacing()
        self._packages: ZonePackageGate = ZonePackageGate(self._pacing, mono_clock)

    @property
    def lock(self) -> PriorityAdmission:
        """The admission, usable like the asyncio.Lock it replaces (a bare
        ``async with`` is a NORMAL request)."""
        return self._admission

    @property
    def admission(self) -> PriorityAdmission:
        return self._admission

    def admit(self, *, safety: bool, abort: AbortSignal | None = None) -> "_Admission":
        """Admit one request; Safety is selected before all queued normals."""
        return self._admission.admit(safety=safety, abort=abort)

    @property
    def pacing(self) -> NormalPacing:
        return self._pacing

    @property
    def packages(self) -> ZonePackageGate:
        return self._packages

    def package(self, zone_key: str, owner: object, *, abort: AbortSignal | None = None,
                clock: Callable[[], float] | None = None) -> "_PackageContext":
        """Reserve the one normal-travel package for this zone (never for Safety)."""
        return _PackageContext(self._packages, zone_key, owner, abort, clock)

    def safety_epoch_signal(self) -> SafetyEpochSignal:
        """A signal that fires when any zone's Safety enters admission from now on."""
        return SafetyEpochSignal(self._admission)

    def time_until_next_allowed(self) -> timedelta:
        """Return the remaining wait before the next dispatch is allowed."""
        return self._throttle.time_until_next_allowed()

    def record_dispatch(self, now: datetime) -> None:
        """Record a confirmed SENT dispatch."""
        self._throttle.record_dispatch(now)

    @property
    def min_interval(self) -> timedelta:
        """Configured minimum interval between dispatches."""
        return self._throttle.min_interval

    @property
    def last_dispatch_at(self) -> datetime | None:
        """Wall-clock UTC timestamp of the most recent confirmed dispatch."""
        return self._throttle.last_dispatch_at
