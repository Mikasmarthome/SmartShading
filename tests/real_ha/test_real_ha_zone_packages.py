"""Global zone packages in real Home Assistant: zone-by-zone normal travel.

Several real zone coordinators share the one ``GlobalSerialDispatch``.  Normal
travel of one zone is worked off as one contiguous package before the next zone's
package starts; the pacing (completion + 2 s settle after an intermediate command,
2 s start spacing after an end-position command) holds across the zone boundary;
Safety never waits for a package.  Time is virtual (see the harness in conftest.py).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timezone

import pytest
from homeassistant.exceptions import HomeAssistantError


TRAVEL_S = 20.0             # the simulated cover's travel time (see the harness in conftest.py)
S = TRAVEL_S + 2.0          # one intermediate cover: travel + settle


def NOW() -> datetime:
    return datetime.now(timezone.utc)


def _zone_of(cover: str) -> str:
    return cover.split(".")[1][0]


def _order(h) -> str:
    return "".join(c[1].split(".")[1][0] + c[1].split(".")[1][1] for c in h.clock.calls())


def _gaps(h):
    times = [c[0] for c in h.clock.calls()]
    return [round(b - a, 2) for a, b in zip(times, times[1:])]


async def _run(h, *entry_ids):
    h.sun_up()
    tasks = h.refresh(*entry_ids)
    await h.drive(tasks)
    return tasks


# --- 1. two zones, two intermediate covers each --------------------------------------------

async def test_two_zones_intermediate_run_zone_by_zone(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, None),
    ])
    await _run(h)
    calls = h.clock.calls()
    assert [_zone_of(c[1]) for c in calls] == ["a", "a", "b", "b"] or [_zone_of(c[1]) for c in calls] == ["b", "b", "a", "a"]
    assert [c[2] for c in calls] == [50] * 4
    # completion + settle between every two commands, also across the zone boundary
    assert _gaps(h) == [S, S, S]
    # exactly one settle at the boundary: the first cover of the second zone starts
    # 2 s after the last completion of the first zone
    last_end = max(t for t in h.clock.times_of("WAIT_END") if t < calls[2][0])
    assert round(calls[2][0] - last_end, 2) == 2.0


# --- 2. three zones, different package lengths -------------------------------------------------

async def test_three_zones_different_lengths_stay_contiguous(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2", "cover.a3"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
        ("ec", {"wc": ["cover.c1", "cover.c2"]}, 50, None),
    ])
    await _run(h)
    letters = [_zone_of(c[1]) for c in h.clock.calls()]
    assert len(letters) == 6
    runs = [letters[0]] + [b for a, b in zip(letters, letters[1:]) if a != b]
    assert sorted(runs) == ["a", "b", "c"], f"a zone was interleaved: {letters}"
    assert _gaps(h) == [S] * 5


# --- 3. several groups in one zone ---------------------------------------------------------------

async def test_groups_of_one_zone_keep_their_order_before_the_next_zone(zones):
    h = await zones.boot([
        ("ea", {"wa1": ["cover.a1", "cover.a2"], "wa2": ["cover.a3", "cover.a4"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    await _run(h)
    covers = [c[1] for c in h.clock.calls()]
    assert covers[:4] == ["cover.a1", "cover.a2", "cover.a3", "cover.a4"] or covers[1:] == [
        "cover.a1", "cover.a2", "cover.a3", "cover.a4"]
    assert covers[-1] == "cover.b1" or covers[0] == "cover.b1"
    assert _gaps(h) == [S] * 4


# --- 4. end positions: global 2 s start spacing ----------------------------------------------------

@pytest.mark.parametrize("shade,target,initial", [(0, 0, 100)])
async def test_end_position_packages_use_the_global_start_spacing(zones, shade, target, initial):
    covers_a, covers_b = ["cover.a1", "cover.a2", "cover.a3"], ["cover.b1", "cover.b2"]
    h = await zones.boot(
        [("ea", {"wa": covers_a}, shade, None), ("eb", {"wb": covers_b}, shade, None)])
    for cover in covers_a + covers_b:               # moved after boot: no boot-time dispatch
        h.sim.pos[cover] = initial
    h.sim.tick()
    await _run(h)
    calls = h.clock.calls()
    assert len(calls) == 5, calls
    assert all(c[2] == target for c in calls)
    letters = [_zone_of(c[1]) for c in calls]
    runs = [letters[0]] + [b for a, b in zip(letters, letters[1:]) if a != b]
    assert len(runs) == 2, f"zones interleaved: {letters}"
    assert _gaps(h) == [2.0] * 4                    # also across the zone boundary
    assert h.clock.times_of("WAIT_START") == []     # no completion is awaited


# --- 5. mixed targets between zones -----------------------------------------------------------------

async def test_endpoint_zone_after_intermediate_zone_waits_for_completion_and_settle(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 0, None),
    ])
    await _run(h)
    calls = h.clock.calls()
    letters = [_zone_of(c[1]) for c in calls]
    assert letters in (["a", "a", "b", "b"], ["b", "b", "a", "a"]), letters
    if letters[0] == "a":
        # intermediate package first: completion + settle, then the end positions
        assert _gaps(h) == [S, S, 2.0]
    else:
        # end positions first: 2 s after the last START, then the intermediate cover
        assert _gaps(h) == [2.0, 2.0, S]


# --- 21. the end-position skip --------------------------------------------------------------------------

async def test_end_position_group_sends_every_cover_not_only_the_first(zones):
    covers = ["cover.a1", "cover.a2", "cover.a3"]
    h = await zones.boot([("ea", {"wa": covers}, 0, None)])
    await _run(h)
    assert [c[1] for c in h.clock.calls()] == covers
    assert [c[2] for c in h.clock.calls()] == [0, 0, 0]
    assert _gaps(h) == [2.0, 2.0]
    plan = h.coord("ea")._last_plan_completion
    assert plan["items"] == {"dispatched": 3}, plan


# --- 22. diagnostics -----------------------------------------------------------------------------------------

async def test_package_diagnostics_are_json_safe_and_primitive(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    await _run(h)
    for entry_id in ("ea", "eb"):
        diag = h.coord(entry_id).lifecycle_diagnostics()
        text = json.dumps(diag)
        assert "cover." not in text and "ea" not in diag["packages"]["last"]
        package = diag["last_plan_completion"]["package"]
        assert package["outcome"] == "granted" and "wait_ms" in package and "position" in package
        assert diag["packages"]["this_zone"] == "idle"
        assert diag["packages"]["global"]["active"] is False
        assert diag["packages"]["global"]["queued"] == 0
        assert diag["packages"]["pacing"]["basis"] in ("observed", "estimated")
    positions = [h.coord(i)._last_package.get("position") for i in ("ea", "eb")]
    assert sorted(positions) == [0, 1], "the second zone queued behind the first"


# ============================================================================
# Safety never waits for a package
# ============================================================================

RAIN = "binary_sensor.rain_c"


def _normal(h, since=0.0):
    return [c for c in h.clock.calls() if c[2] == 50 and c[0] >= since]


def _retractions(h):
    return [c for c in h.clock.calls() if c[2] == 0]


def _first_slot(h, at):
    """When a Safety command triggered at ``at`` may leave: at once, or 2 s after the
    command that was sent last (the minimum interval is kept by Safety too)."""
    sent = [c[0] for c in h.clock.calls() if c[0] <= at]
    return max(at, sent[-1] + 2.0) if sent else at


async def _rain_scenario(zones, *, rain_on_zone="ec", when):
    """Zone A (3 covers) is the active package, zone B (2 covers) waits, zone C has
    a rain sensor.  ``when`` picks the moment of the rain: ``completion``,
    ``settle`` or ``queued`` (B is still waiting for the package)."""
    h = zones
    await h.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2", "cover.a3"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, None),
        ("ec", {"wc": ["cover.c1"]}, 50, RAIN),
    ])
    h.sun_up()
    tasks = h.refresh("ea", "eb")
    if when == "completion":
        await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
    elif when == "settle":
        await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_END", "cover.a1"))
    else:
        await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
        assert h.coord("eb")._package_state == "waiting", "zone B must be waiting for the package"
    rain_at = h.clock.t
    sent_before, slot = len(h.clock.calls()), _first_slot(h, rain_at)
    h.rain(RAIN)
    return h, tasks, slot, sent_before


@pytest.mark.parametrize("when", ["completion", "settle", "queued"])
async def test_safety_of_a_third_zone_is_sent_at_once_and_ends_the_normal_plans(zones, when):
    h, tasks, slot, sent_before = await _rain_scenario(zones, when=when)
    rain_wall = h.coord("ea").data.updated_at
    await h.drive(tasks, until=lambda: any(c[1] == "cover.c1" and c[2] == 0 for c in h.clock.calls()))
    retraction = [c for c in h.clock.calls() if c[1] == "cover.c1" and c[2] == 0]
    assert retraction and retraction[0][0] == slot, "Safety must not wait for any package or pacing"
    await h.settle()
    # nothing normal was sent from the preempted plans before or with the protection
    assert [c for c in h.clock.calls()[sent_before:] if c[2] == 50 and c[0] <= slot] == []
    # fresh evaluation, not a replay: every normal cover ends up with its target
    # exactly once (the debounced request is driven with controlled HA time)
    for _ in range(8):
        await h.fire_ha_timers(15)
        await h.drive(horizon=h.clock.t + 30)
    sent = [c[1] for c in h.clock.calls() if c[2] == 50 and c[1] != "cover.c1"]
    assert len(sent) == len(set(sent)), f"a command was replayed: {sent}"
    # zone B's preempted plan was evaluated afresh and sent in full ...
    assert {"cover.b1", "cover.b2"} <= set(sent), sent
    # ... and zone A was evaluated afresh too (its own decision, e.g. the override
    # logic, may still hold the remaining covers back -- that is not a replay)
    assert h.coord("ea").data.updated_at > rain_wall, "zone A was not evaluated again"
    assert h.serial.packages.stats()["queued"] == 0 and not h.serial.packages.active


async def test_safety_in_a_zone_whose_own_cycle_waits_for_the_package(zones):
    h = zones
    await h.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2", "cover.a3"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, "binary_sensor.rain_b"),
    ])
    h.sun_up()
    tasks = h.refresh("ea", "eb")
    await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
    assert h.coord("eb")._package_state == "waiting"
    assert h.serial.packages.waiting_position("eb", h.coord("eb")) == 1
    slot = _first_slot(h, h.clock.t)
    h.rain("binary_sensor.rain_b")
    await h.drive(tasks, until=lambda: len([c for c in _retractions(h) if c[1].startswith("cover.b")]) == 2)
    retract = [c for c in _retractions(h) if c[1].startswith("cover.b")]
    assert sorted(c[1] for c in retract) == ["cover.b1", "cover.b2"]
    assert [c[0] for c in retract] == [slot, slot + 2.0], "the waiting zone's own Safety is evaluated and sent at once"
    assert h.clock.calls_of("cover.b") and all(c[2] == 0 for c in h.clock.calls_of("cover.b"))
    await h.settle()


async def test_safety_in_the_active_package_during_execution(zones):
    h = zones
    await h.boot([("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, "binary_sensor.rain_a"),
                  ("eb", {"wb": ["cover.b1"]}, 50, None)])
    h.sun_up()
    tasks = h.refresh("ea", "eb")
    await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
    rain_at = h.clock.t
    slot = _first_slot(h, rain_at)
    h.rain("binary_sensor.rain_a")
    await h.drive(tasks, until=lambda: len(_retractions(h)) >= 2)
    assert {c[1] for c in _retractions(h)} >= {"cover.a1", "cover.a2"}
    assert [c[0] for c in _retractions(h)][:2] == [slot, slot + 2.0]
    assert [c for c in _normal(h, rain_at) if c[1] in ("cover.a2",)] == []
    await h.settle()


async def test_several_simultaneous_safety_requests_all_overtake_the_package_queue(zones):
    h = zones
    await h.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, "binary_sensor.rain_b"),
        ("ec", {"wc": ["cover.c1"]}, 50, RAIN),
    ])
    h.sun_up()
    tasks = h.refresh("ea")
    await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
    slot = _first_slot(h, h.clock.t)
    h.rain("binary_sensor.rain_b")
    h.rain(RAIN)
    await h.drive(tasks, until=lambda: {c[1] for c in _retractions(h)} >= {"cover.b1", "cover.c1"})
    assert {c[1] for c in _retractions(h)} >= {"cover.b1", "cover.c1"}
    assert [c[0] for c in _retractions(h) if c[1] in ("cover.b1", "cover.c1")][:2] == [slot, slot + 2.0]
    await h.settle()


# ============================================================================
# Waiting packages: coalescence, fairness, replacement
# ============================================================================

async def _active_and_waiting(zones, specs):
    h = await zones.boot(specs)
    h.sun_up()
    tasks = h.refresh(*[spec[0] for spec in specs])
    await h.drive(tasks, until=lambda: h.clock.times_of("WAIT_START", "cover.a1"))
    return h, tasks


async def test_waiting_package_is_coalesced_and_the_old_generation_never_sends(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2", "cover.a3"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, None),
    ])
    assert h.coord("eb")._package_state == "waiting"
    more = h.refresh("eb") + h.refresh("eb") + h.refresh("eb")
    await h.settle()
    assert h.serial.packages.queued_count == 1, "one waiting package per zone"
    await h.drive(tasks + more)
    covers = [c[1] for c in h.clock.calls()]
    assert covers == ["cover.a1", "cover.a2", "cover.a3", "cover.b1", "cover.b2"], covers
    assert _gaps(h) == [S] * 4
    assert h.serial.packages.queued_count == 0 and not h.serial.packages.active


async def test_frequent_updates_of_one_zone_do_not_starve_the_others(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
        ("ec", {"wc": ["cover.c1"]}, 50, None),
    ])
    more = []
    for _ in range(6):                      # zone B keeps being re-evaluated while it waits
        more += h.refresh("eb")
        await h.settle()
    await h.drive(tasks + more)
    zones_in_order = [_zone_of(c[1]) for c in h.clock.calls()]
    assert zones_in_order == ["a", "a", "b", "c"], zones_in_order    # B kept its place before C
    assert _gaps(h) == [S] * 3


async def test_replacing_the_active_package_during_travel_keeps_the_boundary(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, None),
    ])
    started = h.clock.times_of("WAIT_START", "cover.a1")[0]
    more = h.refresh("ea")                  # the running package is replaced mid-travel
    await h.drive(tasks + more)
    calls = h.clock.calls()
    b_calls = [c for c in calls if c[1].startswith("cover.b")]
    assert [c[1] for c in b_calls] == ["cover.b1", "cover.b2"], calls
    # the abandoned travel is not forgotten: the next package starts only after its
    # conservative end (estimated travel + settle), never right at the replacement
    assert b_calls[0][0] - started >= 17.0, (started, b_calls)


async def test_timeout_releases_with_the_bounded_settle_and_the_rest_is_not_repeated(zones):
    h = await zones.boot(
        [("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
         ("eb", {"wb": ["cover.b1"]}, 50, None)],
        silent=("cover.a1",))
    await _run(h)
    calls = h.clock.calls()
    assert [c[1] for c in calls] == ["cover.a1", "cover.b1"], calls      # a2 is not started
    ended = h.clock.times_of("WAIT_END", "cover.a1")[0]
    assert round(calls[1][0] - ended, 2) == 2.0
    assert any(k == "WAIT_END" and "timeout" in w for _, k, w in h.clock.log)
    assert h.coord("ea")._last_package["pacing_basis"] == "timeout_unconfirmed"


# ============================================================================
# Unload / reload, ownership
# ============================================================================

async def _unload(h, entry_id):
    task = asyncio.ensure_future(h.hass.config_entries.async_unload(entry_id))
    await h.drive([task])
    assert task.result() is True
    h.entries.pop(entry_id)         # nothing may touch the removed runtime_data any more


async def test_unloading_a_waiting_zone_removes_only_its_ticket(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
        ("ec", {"wc": ["cover.c1"]}, 50, None),
    ])
    assert h.serial.packages.queued_count == 2
    await _unload(h, "eb")
    assert h.serial.packages.queued_count == 1, "only the unloaded zone's ticket is gone"
    await h.drive(tasks)
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a2", "cover.c1"]
    assert h.serial.packages.queued_count == 0 and not h.serial.packages.active


async def test_unloading_the_active_zone_releases_the_package_for_the_next(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    started = h.clock.times_of("WAIT_START", "cover.a1")[0]
    await _unload(h, "ea")
    await h.drive(tasks)
    calls = h.clock.calls()
    assert [c[1] for c in calls] == ["cover.a1", "cover.b1"], calls
    assert calls[1][0] - started >= 17.0        # bounded conservative pacing, not zero
    assert h.serial.packages.queued_count == 0 and not h.serial.packages.active
    assert h.serial.packages.stats()["kept_positions"] == 0


async def test_reloading_a_zone_starts_clean_and_sends_its_package_once(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    await _unload(h, "eb")
    await h.drive(tasks)
    assert h.serial.packages.queued_count == 0
    await h.add_zone("eb", {"wb": ["cover.b1"]}, 50)
    more = h.refresh("eb")
    await h.drive(more)
    assert [c[1] for c in h.clock.calls()].count("cover.b1") == 1
    assert h.serial.packages.queued_count == 0 and not h.serial.packages.active


async def test_ownership_change_during_a_package_drops_the_stale_plan(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    stale = h.coord("ea")._ownership_stats["plan_invalidations"]
    # the roles of zone A's covers change under the running plan: the registry calls
    # the coordinator's real ownership listener, exactly as on a claim change
    registry = h.coord("ea")._cover_ownership
    for callback in list(registry._listeners["ea"]):
        callback()
    await h.drive(tasks)
    assert h.coord("ea")._ownership_stats["plan_invalidations"] == stale + 1
    assert [c[1] for c in h.clock.calls()].count("cover.a2") <= 1, "the stale plan is not replayed"
    assert h.serial.packages.queued_count == 0 and not h.serial.packages.active


# ============================================================================
# Normal fall-through and cover-specific validation
# ============================================================================

async def test_covers_without_movement_never_fall_through_around_the_package(zones):
    h = await zones.boot(
        [("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
         ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, None)],
        initial={"cover.a1": 50})
    await _run(h)
    calls = h.clock.calls()
    assert "cover.a1" not in [c[1] for c in calls]       # already there: nothing is sent
    assert sorted(c[1] for c in calls) == ["cover.a2", "cover.b1", "cover.b2"]
    assert _gaps(h) == [S, S]
    for entry_id in ("ea", "eb"):
        assert h.coord(entry_id)._package_stats["normal_bypass_refused"] == 0


async def _three_covers(zones, *, initial=None, motion=None, shade=0, unavailable=()):
    covers = ["cover.a1", "cover.a2", "cover.a3"]
    h = await zones.boot([("ea", {"wa": covers}, shade, None)], initial={c: 100 for c in covers})
    for cover, pos in (initial or {}).items():
        h.sim.pos[cover] = pos
    for cover, spec in (motion or {}).items():
        h.sim.motion[cover] = spec
    h.sim.tick()
    for cover in unavailable:
        h.sim.covers.remove(cover)          # the simulation must not publish over it
        h.hass.states.async_set(cover, "unavailable")
    await _run(h)
    return h


async def test_first_cover_travelling_does_not_hide_the_others(zones):
    # the base read cover 1 only: a moving first cover skipped covers 2 and 3
    h = await _three_covers(zones, motion={"cover.a1": (0.0, 100, 0)})
    assert [c[1] for c in h.clock.calls()] == ["cover.a2", "cover.a3"]


async def test_first_cover_at_target_does_not_hide_the_others(zones):
    h = await _three_covers(zones, initial={"cover.a1": 0})
    assert [c[1] for c in h.clock.calls()] == ["cover.a2", "cover.a3"]
    assert _gaps(h) == [2.0]


async def test_second_cover_already_travelling_to_the_target_is_not_sent_again(zones):
    h = await _three_covers(zones, motion={"cover.a2": (0.0, 100, 0)})
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a3"]


async def test_unavailable_cover_is_skipped_and_the_rest_still_moves(zones):
    h = await _three_covers(zones, unavailable=("cover.a2",))
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a3"]


async def test_intermediate_positions_with_different_actual_positions(zones):
    h = await _three_covers(zones, shade=50, initial={"cover.a1": 50, "cover.a2": 100, "cover.a3": 20})
    assert [c[1] for c in h.clock.calls()] == ["cover.a2", "cover.a3"]
    assert _gaps(h) == [S]
    # the completion wait reads the cover that was really sent, not the first one
    assert [w for _, k, w in h.clock.log if k == "WAIT_START"] == ["cover.a2", "cover.a3"]


async def test_a_debounced_refresh_drops_the_plan_of_a_waiting_zone(zones):
    h, tasks = await _active_and_waiting(zones, [
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    cancellation = h.coord("eb")._active_dispatch_cancellation
    assert h.coord("eb")._package_state == "waiting" and not cancellation.is_set()
    h.coord("eb")._request_refresh(h.entries["eb"], "test_refresh")
    assert cancellation.is_set(), "the waiting plan holds the refresh lock and must end at once"
    await h.drive(tasks)
    await h.fire_ha_timers(15)
    await h.drive(horizon=h.clock.t + 60)
    assert [c[1] for c in h.clock.calls()].count("cover.b1") <= 1


# ============================================================================
# Safety commands: per cover, and at least 2 s apart
# ============================================================================

RAIN_A = "binary_sensor.rain_a"
WIND_A = "sensor.wind_a"
THREE = ["cover.a1", "cover.a2", "cover.a3"]


def _lose(h, cover, state="unavailable"):
    if cover in h.sim.covers:
        h.sim.covers.remove(cover)          # the simulation must not publish over it
    h.hass.states.async_set(cover, state)


def _bring_back(h, cover):
    h.sim.covers.append(cover)
    h.sim.tick()


async def _safety_zone(zones, covers=THREE, windows=None):
    """One zone of extended awnings with a rain and a wind sensor, nothing moving."""
    windows = windows or {"wa": list(covers)}
    zones.hass.states.async_set(WIND_A, "2", {"unit_of_measurement": "m/s"})
    zones.zone_extra["ea"] = {"wind_sensor": WIND_A, "comfort_off": True}
    h = await zones.boot([("ea", windows, 50, RAIN_A)])
    return h


def _trigger(h, kind):
    if kind == "rain":
        h.rain(RAIN_A)
    else:
        speed = {"wind": "16", "storm": "25"}[kind]
        h.hass.states.async_set(WIND_A, speed, {"unit_of_measurement": "m/s"})


@pytest.mark.parametrize("kind", ["rain", "wind", "storm"])
@pytest.mark.parametrize("dead", THREE)
async def test_safety_reaches_every_other_cover_when_one_is_unavailable(zones, kind, dead):
    h = await _safety_zone(zones)
    _lose(h, dead)
    _trigger(h, kind)
    await h.drive(horizon=20)
    alive = [c for c in THREE if c != dead]
    # the unavailable cover gets no command and costs no waiting time either
    assert h.clock.calls() == [(0.0, alive[0], 0), (2.0, alive[1], 0)]


async def test_safety_commands_are_two_seconds_apart(zones):
    h = await _safety_zone(zones)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    assert h.clock.calls() == [(0.0, "cover.a1", 0), (2.0, "cover.a2", 0), (4.0, "cover.a3", 0)]


async def test_safety_commands_of_two_zones_are_two_seconds_apart(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, RAIN_A),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, "binary_sensor.rain_b"),
    ])
    h.rain(RAIN_A)
    h.rain("binary_sensor.rain_b")
    await h.drive(horizon=30)
    assert {c[1] for c in h.clock.calls()} == {"cover.a1", "cover.a2", "cover.b1", "cover.b2"}
    assert [c[0] for c in h.clock.calls()] == [0.0, 2.0, 4.0, 6.0]


async def test_safety_waits_only_for_the_rest_of_the_interval(zones):
    h = await _safety_zone(zones, windows={"wa": ["cover.a1"]})
    h.serial.record_dispatch(None)
    h.clock.t = 1.5
    _trigger(h, "rain")
    await h.drive(horizon=10)
    assert h.clock.calls() == [(2.0, "cover.a1", 0)]


@pytest.mark.parametrize("first", ["open", "unavailable"])
async def test_a_further_cover_without_a_known_state_still_gets_safety(zones, first):
    # Covers without feedback can stay "unknown"; Home Assistant delivers commands to them.
    h = await _safety_zone(zones, covers=["cover.a1", "cover.a2"])
    if first != "open":
        _lose(h, "cover.a1", first)
    _lose(h, "cover.a2", "unknown")
    _trigger(h, "rain")
    await h.drive(horizon=20)
    assert ("cover.a2", 0) in [c[1:] for c in h.clock.calls()]


@pytest.mark.parametrize("kind", ["rain", "wind", "storm"])
@pytest.mark.parametrize("covers", [["cover.a1"], ["cover.a1", "cover.a2"]])
async def test_the_first_or_only_cover_without_a_known_state_gets_safety(zones, kind, covers):
    h = await _safety_zone(zones, covers=covers)
    _lose(h, "cover.a1", "unknown")
    _trigger(h, kind)
    await h.drive(horizon=20)
    assert h.clock.calls() == [(2.0 * i, cover, 0) for i, cover in enumerate(covers)]


async def test_a_cover_without_a_known_state_gets_no_normal_command(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)])
    _lose(h, "cover.a1", "unknown")
    h.sun_up()
    await h.drive(h.refresh("ea"))
    assert h.clock.calls() == []


async def test_safety_judges_each_cover_when_its_turn_comes(zones):
    h = await _safety_zone(zones)
    _lose(h, "cover.a3")
    _trigger(h, "rain")
    await h.drive(until=lambda: len(h.clock.calls()) == 1)
    _bring_back(h, "cover.a3")              # back while the second cover waits for its slot
    await h.drive(horizon=20)
    assert [c[1] for c in h.clock.calls()] == THREE


async def test_a_cover_that_returns_gets_its_protection_with_the_next_evaluation(zones):
    h = await _safety_zone(zones)
    for cover in THREE:
        _lose(h, cover)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    assert h.clock.calls() == []
    _bring_back(h, "cover.a1")
    tasks = h.refresh("ea")
    await h.drive(tasks)
    assert [c[1:] for c in h.clock.calls()] == [("cover.a1", 0)]


async def test_first_cover_unavailable_does_not_hold_back_normal_shading(zones):
    h = await _three_covers(zones, unavailable=("cover.a1",))
    assert [c[1] for c in h.clock.calls()] == ["cover.a2", "cover.a3"]
    assert _gaps(h) == [2.0]


async def test_all_covers_unavailable_sends_nothing(zones):
    h = await _three_covers(zones, unavailable=("cover.a1", "cover.a2", "cover.a3"))
    assert h.clock.calls() == []


# --- the same protection asked for again while other covers still wait for theirs ---

async def test_a_second_evaluation_does_not_delay_the_covers_still_waiting(zones):
    h = await _safety_zone(zones)
    _trigger(h, "rain")
    await h.drive(until=lambda: len(h.clock.calls()) == 1)
    h.refresh("ea")
    await h.drive(horizon=30)
    assert h.clock.calls() == [(2.0 * i, cover, 0) for i, cover in enumerate(THREE + THREE)]


@pytest.mark.parametrize("repeating", [["cover.a1"], ["cover.a1", "cover.a2"]])
async def test_a_repeat_does_not_delay_the_first_protection_of_another_zone(zones, repeating):
    h = await zones.boot([
        ("ea", {"wa": repeating}, 50, RAIN_A),
        ("eb", {"wb": ["cover.b1", "cover.b2", "cover.b3"]}, 50, "binary_sensor.rain_b"),
    ])
    h.rain(RAIN_A)
    await h.drive(h.refresh("ea"))
    start, done = h.clock.t, len(h.clock.calls())
    h.rain("binary_sensor.rain_b")
    h.refresh("ea")                         # zone A repeats while zone B protects for the first time
    await h.drive(horizon=start + 40)
    calls = h.clock.calls()[done:]
    first = [c[0] for c in calls if c[1].startswith("cover.b")]
    assert [b - a for a, b in zip(first, first[1:])] == [2.0, 2.0]
    assert first[0] <= start + 2.0
    # the repeats are sent afterwards, none is dropped
    repeats = [c for c in calls if c[1].startswith("cover.a")]
    assert [c[1] for c in repeats] == repeating and repeats[0][0] == first[-1] + 2.0


async def test_zones_that_only_repeat_do_not_block_each_other(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1"]}, 50, RAIN_A),
        ("eb", {"wb": ["cover.b1"]}, 50, "binary_sensor.rain_b"),
    ])
    h.rain(RAIN_A)
    h.rain("binary_sensor.rain_b")
    await h.drive(horizon=20)
    h.clock.t += 10                         # the interval has passed
    done, start = len(h.clock.calls()), h.clock.t
    await h.serial.admission.acquire()      # a holder that ends up sending nothing
    tasks = h.refresh("ea", "eb")
    await h.settle(100)
    h.serial.admission.release()
    await h.drive(tasks)
    calls = h.clock.calls()[done:]
    assert sorted(c[1] for c in calls) == ["cover.a1", "cover.b1"]
    assert [c[0] - start for c in calls] == [0.0, 2.0]


async def test_a_new_event_ends_the_waiting_of_a_repeating_zone(zones):
    # The running evaluation holds back the next one of its zone, which may carry a
    # first protective command: it must not keep letting the other zone go ahead.
    others = [f"cover.b{i}" for i in range(1, 7)]
    zones.hass.states.async_set(WIND_A, "2", {"unit_of_measurement": "m/s"})
    zones.zone_extra["ea"] = {"wind_sensor": WIND_A}
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1"]}, 50, RAIN_A), ("eb", {"wb": others}, 50, "binary_sensor.rain_b"),
    ])
    h.rain(RAIN_A)
    await h.drive(h.refresh("ea"))
    before = len(h.clock.calls_of("cover.a"))
    h.rain("binary_sensor.rain_b")
    h.refresh("ea")
    await h.drive(until=lambda: len(h.clock.calls_of("cover.b")) == 2)
    waited = len(h.clock.calls_of("cover.a")) == before     # still letting zone B go ahead
    _trigger(h, "storm")
    await h.drive(horizon=h.clock.t + 40)
    order = [c[1] for c in h.clock.calls()][before:]
    assert waited and order.index("cover.a1") < order.index(others[-1])


async def test_a_new_protection_after_a_release_is_a_first_one_again(zones):
    h = await _safety_zone(zones, covers=["cover.a1"])
    _trigger(h, "rain")
    await h.drive(horizon=5)
    assert h.coord("ea")._protection_sent == {"cover.a1": 0}
    h.rain(RAIN_A, on=False)
    h.coord("ea")._rain_holds.clear()
    await h.drive(h.refresh("ea"))
    assert h.coord("ea")._protection_sent == {}


async def test_a_later_evaluation_still_repeats_the_protection(zones):
    h = await _safety_zone(zones)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    before = len(h.clock.calls())
    await h.drive(h.refresh("ea"))
    assert [c[1:] for c in h.clock.calls()[before:]] == [(c, 0) for c in THREE]


async def test_a_failed_protection_is_tried_again_by_the_next_evaluation(zones):
    h = await _safety_zone(zones)
    failed = []

    async def set_position(call):
        cover = call.data["entity_id"]
        if cover == "cover.a1" and not failed:
            failed.append(cover)
            raise RuntimeError("gateway busy")
        h.clock.event("CALL", f"{cover}->{call.data['position']}")

    h.hass.services.async_register("cover", "set_cover_position", set_position)
    _trigger(h, "rain")
    await h.drive(until=lambda: bool(failed))
    h.refresh("ea")
    await h.drive(horizon=30)
    assert [c[1] for c in h.clock.calls()][:3] == ["cover.a2", "cover.a3", "cover.a1"]


@pytest.mark.parametrize("windows, back, expected", [
    # one window: the cover that is back is its last one
    ({"wa": THREE}, ["cover.a3"], ["cover.a3", "cover.a1", "cover.a2"]),
    # one window per cover
    ({"w1": ["cover.a1"], "w2": ["cover.a2"], "w3": ["cover.a3"]}, ["cover.a3"],
     ["cover.a3", "cover.a1", "cover.a2"]),
    # several windows with a cover that repeats and one that is back
    ({"w1": ["cover.a1", "cover.a2"], "w2": ["cover.a3", "cover.a4"]}, ["cover.a2", "cover.a4"],
     ["cover.a2", "cover.a4", "cover.a1", "cover.a3"]),
])
async def test_the_first_protection_goes_ahead_of_the_repeats_of_its_own_zone(
        zones, monkeypatch, windows, back, expected):
    from custom_components.smartshading import coordinator as cm

    reported, build = {}, cm.build_execution_plan_result

    def recorded(window_id, results):
        reported[window_id] = [r.entity_id for r in results]
        return build(window_id, results)

    monkeypatch.setattr(cm, "build_execution_plan_result", recorded)
    h = await _safety_zone(zones, windows=windows)
    for cover in back:
        _lose(h, cover)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    done, start = len(h.clock.calls()), h.clock.calls()[-1][0]
    h.sim.covers.extend(back)
    h.sim.tick()
    resumed = h.clock.t
    await h.drive(h.refresh("ea"))
    calls = h.clock.calls()[done:]
    assert [c[1:] for c in calls] == [(cover, 0) for cover in expected], "none is dropped or doubled"
    assert [b[0] - a[0] for a, b in zip(calls, calls[1:])] == [2.0] * (len(expected) - 1)
    assert calls[0][0] == max(start + 2.0, resumed), "sent as soon as the interval allows"
    assert reported == windows, "every window still reports all of its covers, in their order"


# --- an evaluation cancelled at the moment it is granted the package or the admission ---

@pytest.mark.parametrize("turns", range(7))
@pytest.mark.parametrize("held", ["package", "admission"])
async def test_a_cancelled_evaluation_does_not_block_any_zone(zones, held, turns):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1"]}, 50, None),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, "binary_sensor.rain_b"),
        ("ec", {"wc": ["cover.c1"]}, 50, None),
    ])
    h.sun_up()
    gate, admission = h.serial.packages, h.serial.admission
    if held == "package":
        ticket, _, _ = await gate.acquire("other", object())
    else:
        await admission.acquire()
    (evaluation,) = h.refresh("ea")
    await h.settle()
    assert not evaluation.done() and h.clock.calls() == []
    if held == "package":
        gate.release(ticket)
    else:
        admission.release()
    await h.settle(turns)
    evaluation.cancel()
    await asyncio.wait({evaluation}, timeout=2)
    await h.settle()
    assert admission.is_free and not gate.holds("ea", h.coord("ea"))

    rain = h.clock.t                        # the other zones may be on their normal way already
    h.rain("binary_sensor.rain_b")
    await h.drive(horizon=rain + 10, cap=300)
    protection = [c for c in h.clock.calls_of("cover.b") if c[2] == 0]
    assert [c[1] for c in protection][:2] == ["cover.b1", "cover.b2"]
    assert protection[0][0] <= rain + 2.0 and protection[1][0] == protection[0][0] + 2.0
    await h.drive(h.refresh("ea", "ec"), cap=300)
    await h.drive()
    assert {c[1] for c in h.clock.calls() if c[2] == 50} >= {"cover.a1", "cover.c1"}
    assert min(_gaps(h)) >= 2.0
    assert admission.is_free and gate.is_free


@pytest.mark.parametrize("repeats", [False, True])
@pytest.mark.parametrize("steps", range(4))
async def test_a_cancelled_protection_does_not_block_any_zone(zones, repeats, steps):
    # Cancelled while it is queued, while it holds the admission for the interval, and
    # (a repeat) while it lets the first protective commands of the other zone go ahead.
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 50, RAIN_A),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 50, "binary_sensor.rain_b"),
    ])
    if repeats:
        h.rain(RAIN_A)
        await h.drive(h.refresh("ea"))
    done = len(h.clock.calls())
    h.rain("binary_sensor.rain_b")
    if not repeats:
        h.hass.states.async_set(RAIN_A, "on")
    (evaluation,) = h.refresh("ea")
    await h.settle()
    for _ in range(steps):                  # two seconds each
        h.clock.advance()
        await h.settle()
    evaluation.cancel()
    await asyncio.wait({evaluation}, timeout=2)
    await h.drive(horizon=h.clock.t + 20, cap=300)
    await h.drive(h.refresh("ea", "eb"), cap=300)
    assert {c[1] for c in h.clock.calls()[done:]} == {"cover.a1", "cover.a2", "cover.b1", "cover.b2"}
    assert min(_gaps(h)) >= 2.0
    assert h.serial.admission.is_free and not h.serial.admission.safety_waiting


# ============================================================================
# Covers without a position command (open/close only)
# ============================================================================

NO_POSITION = 11            # OPEN | CLOSE | STOP, without SET_POSITION


def _open_close_only(h, cover, state="open"):
    if cover in h.sim.covers:
        h.sim.covers.remove(cover)          # the simulation must not publish over it
    h.hass.states.async_set(cover, state, {"supported_features": NO_POSITION})


def _diag(h, entry_id="ea", window_id="wa"):
    return h.coord(entry_id).data.execution_diagnostics[window_id]


@pytest.mark.parametrize("kind", ["rain", "wind", "storm"])
@pytest.mark.parametrize("state", ["open", "unknown"])
async def test_a_cover_without_a_position_command_is_not_reported_as_sent(zones, kind, state):
    h = await _safety_zone(zones, covers=["cover.a1"])
    _open_close_only(h, "cover.a1", state)
    _trigger(h, kind)
    await h.drive(horizon=20)
    await h.drive(h.refresh("ea"))
    assert h.clock.calls() == []
    diag = _diag(h)
    assert not diag.service_call_sent and not diag.service_call_failed
    assert diag.command_blocked_reason == "cover_no_position_command"
    assert h.coord("ea")._protection_sent == {}
    assert h.coord("ea")._own_motion == {}


async def test_normal_shading_is_not_reported_as_sent_either(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)])
    _open_close_only(h, "cover.a1")
    await _run(h)
    assert h.clock.calls() == []
    assert not _diag(h).service_call_sent
    assert _diag(h).command_blocked_reason == "cover_no_position_command"


@pytest.mark.parametrize("unsuited", THREE)
async def test_the_other_covers_of_the_window_are_protected_without_delay(zones, unsuited):
    h = await _safety_zone(zones)
    _open_close_only(h, unsuited)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    others = [c for c in THREE if c != unsuited]
    assert h.clock.calls() == [(0.0, others[0], 0), (2.0, others[1], 0)]


@pytest.mark.parametrize("unsuited", THREE)
async def test_the_other_covers_of_the_window_are_shaded(zones, unsuited):
    h = await zones.boot([("ea", {"wa": THREE}, 0, None)], initial={c: 100 for c in THREE})
    _open_close_only(h, unsuited)
    await _run(h)
    assert [c[1] for c in h.clock.calls()] == [c for c in THREE if c != unsuited]
    assert _gaps(h) == [2.0]


async def test_a_cover_that_is_only_unavailable_is_not_called_unsuited(zones):
    # An unavailable cover often lists fewer features than it really has.
    h = await _safety_zone(zones, covers=["cover.a1"])
    h.sim.covers.remove("cover.a1")
    h.hass.states.async_set("cover.a1", "unavailable", {"supported_features": NO_POSITION})
    _trigger(h, "rain")
    await h.drive(horizon=20)
    assert h.clock.calls() == [] and _diag(h).command_blocked_reason == "cover_unavailable"
    _bring_back(h, "cover.a1")
    await h.drive(h.refresh("ea"))
    assert [c[1:] for c in h.clock.calls()] == [("cover.a1", 0)]


@pytest.mark.parametrize("hardware", ["venetian_blind", "awning"])
async def test_only_a_venetian_blind_that_can_be_tilted_keeps_its_tilt_commands(zones, hardware):
    from custom_components.smartshading.models.cover_group import CoverHardwareType

    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)])
    coordinator = h.coord("ea")
    group = coordinator.cover_groups["cg_wa"]
    coordinator.cover_groups["cg_wa"] = dataclasses.replace(
        group, hardware_type=CoverHardwareType(hardware))
    _open_close_only(h, "cover.a1")
    h.hass.states.async_set("cover.a1", "open", {"supported_features": 128 | NO_POSITION})
    window = coordinator.windows["wa"]
    tilts = hardware == "venetian_blind"
    assert coordinator._dispatchable_cover_ids(window, False) == (["cover.a1"] if tilts else [])
    assert coordinator._dispatchable_cover_ids(window, True) == []


def _notice(h, entry_id="ea"):
    from homeassistant.helpers import issue_registry as ir

    return ir.async_get(h.hass).async_get_issue(
        "smartshading", f"cover_no_position_command_{entry_id}")


async def _minutes(h, minutes, entry_id="ea"):
    h.frozen.tick(minutes * 60)
    await h.drive(h.refresh(entry_id))


async def _reported(zones):
    h = await _safety_zone(zones)
    _open_close_only(h, "cover.a2")
    await _minutes(h, 0)
    assert _notice(h) is None
    await _minutes(h, 9)
    assert _notice(h) is None, "only what lasts is reported"
    await _minutes(h, 2)
    assert _notice(h).translation_key == "cover_no_position_command"
    assert _notice(h).translation_placeholders["covers"] == "cover.a2"
    return h


@pytest.mark.parametrize("state", ["open", "unknown"])
async def test_the_notice_closes_when_the_cover_takes_positions(zones, state):
    h = await _reported(zones)
    h.hass.states.async_set("cover.a2", "unavailable", {"supported_features": 0})
    await _minutes(h, 1)
    assert _notice(h) is not None, "unavailable says nothing about the cover"
    h.hass.states.async_set("cover.a2", state, {"supported_features": 15})
    await _minutes(h, 1)
    assert _notice(h) is None


async def test_an_unavailable_cover_is_never_reported_and_starts_over(zones):
    h = await _safety_zone(zones)
    _open_close_only(h, "cover.a2")
    await _minutes(h, 0)
    await _minutes(h, 9)
    _open_close_only(h, "cover.a2", "unavailable")
    for _ in range(4):
        await _minutes(h, 30)
        assert _notice(h) is None
    _open_close_only(h, "cover.a2")
    await _minutes(h, 1)
    await _minutes(h, 9)
    assert _notice(h) is None
    await _minutes(h, 2)
    assert _notice(h) is not None


async def test_the_notice_needs_active_control(zones):
    h = await _reported(zones)
    coordinator = h.coord("ea")
    for zone_id, zone in list(coordinator.zones.items()):
        coordinator.zones[zone_id] = dataclasses.replace(
            zone, execution=dataclasses.replace(zone.execution, active_control_enabled=False))
    await _minutes(h, 1)
    assert _notice(h) is None


@pytest.mark.parametrize("action", ["reload", "disable", "remove"])
async def test_the_notice_follows_the_entry_and_nothing_is_removed(zones, action):
    from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState

    h = await _reported(zones)
    entry = h.entries["ea"]
    stored = json.dumps(entry.data["cover_groups"])
    entries = h.hass.config_entries
    if action == "reload":
        work = entries.async_reload("ea")
    elif action == "disable":
        work = entries.async_set_disabled_by("ea", ConfigEntryDisabler.USER)
    else:
        work = entries.async_remove("ea")
    await h.drive([asyncio.ensure_future(work)])
    await h.settle()
    if action == "reload":
        assert entry.state is ConfigEntryState.LOADED
        assert json.dumps(entry.data["cover_groups"]) == stored
        await _minutes(h, 1)
    else:
        del h.entries["ea"]
    assert (_notice(h) is not None) is (action == "reload")


def test_the_feature_values_are_those_of_home_assistant():
    from homeassistant.components.cover import CoverEntityFeature

    from custom_components.smartshading.cover_control import cover_capabilities as cc

    assert cc.FEATURE_SET_POSITION == CoverEntityFeature.SET_POSITION
    assert cc.FEATURE_SET_TILT_POSITION == CoverEntityFeature.SET_TILT_POSITION


# --- a command the cover's integration refuses with an error -------------------------------

def _service(h, behave):
    """Every position command runs ``behave(cover, go)`` instead of the simulated motor;
    ``go()`` is that motor."""
    async def handler(call):
        cover, target = call.data["entity_id"], call.data["position"]
        h.clock.event("CALL", f"{cover}->{target}")

        def go():
            h.sim.motion[cover] = (h.clock.t, h.sim.pos[cover], target)
            h.sim.publish(cover)

        await behave(cover, go)

    h.hass.services.async_register("cover", "set_cover_position", handler)


async def _refuse(cover, go):
    raise HomeAssistantError("the gateway does not answer")


async def _evaluate(h, minutes=5, entry_id="ea"):
    h.frozen.tick(60 * minutes)
    h.clock.t += 60 * minutes
    h.sim.tick()
    await h.settle()
    await h.drive(h.refresh(entry_id))
    await h.settle()


async def test_a_refused_shading_command_is_failed_and_sent_again(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 0, None)])
    _service(h, _refuse)
    await _run(h)
    assert _diag(h).service_call_failed and not _diag(h).service_call_sent
    await _evaluate(h)
    assert len(h.clock.calls()) == 2
    assert h.coord("ea")._override_detector.active_overrides_snapshot(NOW()) == []


async def test_a_refused_protection_command_is_failed_and_sent_again(zones):
    h = await _safety_zone(zones, covers=["cover.a1"])
    _service(h, _refuse)
    _trigger(h, "rain")
    await h.drive(horizon=20)
    await h.settle()
    assert _diag(h).is_safety and _diag(h).safety_result_failed
    assert not _diag(h).service_call_sent
    before = len(h.clock.calls())
    await _evaluate(h)
    assert len(h.clock.calls()) == before + 1


async def test_a_command_that_never_returns_holds_up_nothing(zones):
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1", "cover.a2"]}, 0, RAIN_A),
        ("eb", {"wb": ["cover.b1", "cover.b2"]}, 0, None),
    ])
    stuck = asyncio.Event()

    async def behave(cover, go):
        go()
        await stuck.wait()

    _service(h, behave)
    try:
        h.sun_up()
        tasks = h.refresh()
        await h.drive(until=lambda: len(h.clock.calls()) == 3)
        h.rain(RAIN_A)                       # protection overtakes the last normal command
        await h.drive(until=lambda: len(h.clock.calls()) == 5)
        await h.drive(tasks)
        assert [c[0] for c in h.clock.calls()] == [0.0, 2.0, 4.0, 6.0, 8.0]
        assert [c[1] for c in h.clock.calls()[3:]] == ["cover.a1", "cover.a2"]
    finally:
        stuck.set()
        await h.settle()


# --- a command that fails after it was sent (a gateway that gives up after seconds) --------

def _gives_up(h, after=10.0, *, drives=False, only=None):
    """The call runs for ``after`` seconds and then raises; the cover stands still or,
    with ``drives``, starts at that moment all the same."""
    async def behave(cover, go):
        if only is not None and cover not in only:
            go()
            return
        await h.clock.sleep(after)
        if drives:
            go()
        raise HomeAssistantError("timeout")

    return behave


def _overrides(h, entry_id="ea"):
    return h.coord(entry_id)._override_detector.active_overrides_snapshot(NOW())


async def _late(h, seconds=30):
    end = h.clock.t + seconds
    await h.drive(horizon=end)
    h.clock.t = max(h.clock.t, end)
    h.sim.tick()
    await h.settle()


@pytest.mark.parametrize("shade", [0, 50])       # without and with a wait for the travel
@pytest.mark.parametrize("behaviour", ["real", "assumed"])
async def test_a_late_failure_is_shown_and_the_command_sent_again(zones, shade, behaviour):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, shade, None)],
                         behaviours={"cover.a1": behaviour})
    _service(h, _gives_up(h))
    await _run(h)
    await _late(h)
    assert _diag(h).service_call_failed and not _diag(h).service_call_sent
    assert "timeout" in _diag(h).execution_error
    for count in (2, 3, 4):
        await _evaluate(h)
        await _late(h)
        assert len(h.clock.calls()) == count
        assert _overrides(h) == [] and _diag(h).service_call_failed


async def test_a_late_failure_concerns_only_its_own_cover(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1", "cover.a2"]}, 0, None)])
    _service(h, _gives_up(h, only=["cover.a2"]))
    await _run(h)
    await _late(h)
    assert _diag(h).service_call_failed and _diag(h).service_call_sent
    await _evaluate(h)
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a2", "cover.a2"]


async def test_a_protection_command_that_fails_late_is_shown_and_repeated(zones):
    h = await _safety_zone(zones, covers=["cover.a1"])
    _service(h, _gives_up(h))
    _trigger(h, "rain")
    await _late(h)
    assert _diag(h).safety_result_failed and not _diag(h).service_call_sent
    before = len(h.clock.calls())
    await _evaluate(h)
    assert len(h.clock.calls()) == before + 1


@pytest.mark.parametrize("shade", [0, 50])
@pytest.mark.parametrize("travel", [20.0, 400.0])     # arrived / still under way at the next look
async def test_a_cover_that_drives_after_the_late_failure_was_not_moved_by_hand(zones, shade, travel):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, shade, None)], travel={"cover.a1": travel})
    _service(h, _gives_up(h, drives=True))
    await _run(h)
    await _late(h)
    for _ in range(4):
        await _evaluate(h)
        await _late(h)
        assert _overrides(h) == [] and h.coord("ea")._cover_stop_holds == {}


@pytest.mark.parametrize("cover", ["cover.a1", "cover.a2"])
async def test_a_cover_that_stops_on_the_way_after_a_late_failure_was_not_stopped_by_hand(zones, cover):
    h = await zones.boot([("ea", {"wa": ["cover.a1", "cover.a2"]}, 0, None)])
    _service(h, _gives_up(h, only=[cover]))
    await _run(h)
    await _late(h)
    h.sim.motion.pop(cover, None)
    h.sim.pos[cover] = 60
    h.sim.tick()
    before = len(h.clock.calls())
    await _evaluate(h)
    assert _overrides(h) == [] and h.coord("ea")._cover_stop_holds == {}
    assert [c[1] for c in h.clock.calls()[before:]] == [cover]


async def test_a_movement_by_hand_after_a_late_failure_is_still_recognised(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)])
    _service(h, _gives_up(h))
    await _run(h)
    await _late(h)
    h.sim.pos["cover.a1"] = 20                          # beyond the target of 50
    h.sim.tick()
    await _evaluate(h)
    assert len(_overrides(h)) == 1


async def test_an_old_failure_does_not_take_back_a_newer_command(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, RAIN_A)])
    gives_up = asyncio.Event()

    async def behave(cover, go):
        if len(h.clock.calls()) == 1:                   # the shading command
            await gives_up.wait()
            raise HomeAssistantError("timeout")
        go()                                            # the protection command

    _service(h, behave)
    await _run(h)
    await _late(h)
    h.rain(RAIN_A)
    await _late(h)
    coordinator = h.coord("ea")
    assert [c[2] for c in h.clock.calls()] == [50, 0] and h.sim.pos["cover.a1"] == 0
    assert _diag(h).is_safety and _diag(h).service_call_sent

    def known():
        return (_diag(h), dict(coordinator._own_motion), dict(coordinator._failed_commands),
                coordinator.assumed_state_manager.get_state("cover.a1", NOW()))

    before = known()
    gives_up.set()                                      # only now the older call fails
    await h.settle()
    assert known() == before
    await _evaluate(h)
    assert _overrides(h) == [] and _diag(h).safety_result_failed is False


async def test_a_morning_opening_that_fails_late_is_sent_again(zones):
    from custom_components.smartshading.engines import morning_reconciliation as mr

    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 0, None)])
    _service(h, _gives_up(h))
    coordinator = h.coord("ea")
    coordinator._set_morning_occurrence("wa", mr.start_occurrence(
        window_id="wa", occurrence_date=NOW().date(), target_position_internal=30, now=NOW()))
    await h.drive(h.refresh("ea"))
    await _late(h)
    await _evaluate(h)
    await _late(h)
    assert [c[2] for c in h.clock.calls()] == [70, 70]


async def test_a_late_failure_after_the_zone_was_unloaded_does_nothing(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 0, None)])
    _service(h, _gives_up(h))
    await _run(h)
    coordinator = h.coord("ea")
    assert await h.hass.config_entries.async_unload("ea")
    del h.entries["ea"]
    await _late(h)
    assert not coordinator.data.execution_diagnostics["wa"].service_call_failed


# --- a new target after a command that failed late ----------------------------------------

def _shade_to(h, position, entry_id="ea"):
    from custom_components.smartshading.models.config import ShadePositionDefaults

    h.coord(entry_id).shade_position_defaults = ShadePositionDefaults(
        light_shade_position=position, normal_shade_position=position, strong_shade_position=position)


@pytest.mark.parametrize("behaviour", ["real", "assumed"])
async def test_a_new_target_after_a_late_failure_does_not_wait_for_the_hold_time(zones, behaviour):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)], behaviours={"cover.a1": behaviour})
    _service(h, _gives_up(h, after=5.0))
    await _run(h)
    await _late(h)
    _shade_to(h, 20)
    await _evaluate(h)
    assert [c[2] for c in h.clock.calls()] == [50, 20]
    assert _overrides(h) == []


@pytest.mark.parametrize("failing", ["cover.a1", "cover.a2"])
async def test_only_the_cover_that_failed_late_is_released_from_the_hold_time(zones, failing):
    h = await zones.boot([("ea", {"wa": ["cover.a1", "cover.a2"]}, 0, None)])
    _service(h, _gives_up(h, after=5.0, only=[failing]))
    await _run(h)
    await _late(h)
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a2"]
    _shade_to(h, 20)
    before = len(h.clock.calls())
    await _evaluate(h)
    await _late(h)
    assert [c[1:] for c in h.clock.calls()[before:]] == [(failing, 20)]
    _service(h, _gives_up(h, only=[]))          # the gateway answers again
    await _evaluate(h, minutes=60)              # the other one follows when its time is up
    other = ({"cover.a1", "cover.a2"} - {failing}).pop()
    assert (other, 20) in [c[1:] for c in h.clock.calls()[before:]]
    assert _overrides(h) == []


async def test_two_covers_that_both_fail_late_are_both_released(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1", "cover.a2"]}, 0, None)])
    _service(h, _gives_up(h, after=5.0))
    await _run(h)
    await _late(h)
    assert [c[1] for c in h.clock.calls()] == ["cover.a1", "cover.a2"]
    before = len(h.clock.calls())
    _service(h, _gives_up(h, after=5.0, only=[]))
    _shade_to(h, 20)
    await _evaluate(h)
    assert [c[1:] for c in h.clock.calls()[before:]] == [("cover.a1", 20), ("cover.a2", 20)]


async def test_a_late_failure_keeps_the_hold_of_the_command_before_it(zones):
    """The hold time of the last command that was carried out goes on, as after a command
    that is refused at once."""
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)])
    await _run(h)
    await _late(h)
    hold = h.coord("ea")._comfort_movement_holds["wa"]
    carried_out = (hold.last_decided_by, hold.last_target_ha, hold.last_dispatch_at)
    assert hold.last_target_ha == 50
    _service(h, _gives_up(h, after=5.0))
    _shade_to(h, 20)
    await _evaluate(h, minutes=61)
    await _late(h)
    assert [c[2] for c in h.clock.calls()] == [50, 20]
    hold = h.coord("ea")._comfort_movement_holds["wa"]
    assert (hold.last_decided_by, hold.last_target_ha, hold.last_dispatch_at) == carried_out


async def test_diagnostics_name_what_held_back_an_allowed_command(zones):
    h = await zones.boot([("ea", {"wa": ["cover.a1"]}, 50, None)], silent=["cover.a1"])
    await _run(h)
    await _late(h)
    _shade_to(h, 20)
    await _evaluate(h)
    assert [c[2] for c in h.clock.calls()] == [50]
    diag = _diag(h)
    assert diag.command_allowed and diag.last_command_status == "not_attempted"
    assert diag.dispatch_suppressed_reason == "comfort_position_hold"


async def test_a_protection_that_failed_late_is_a_first_one_again(zones):
    others = ["cover.b1", "cover.b2", "cover.b3"]
    h = await zones.boot([
        ("ea", {"wa": ["cover.a1"]}, 50, RAIN_A),
        ("eb", {"wb": others}, 50, "binary_sensor.rain_b"),
    ])
    _service(h, _gives_up(h, after=5.0, only=["cover.a1"]))
    h.rain(RAIN_A)
    await _late(h)
    assert [c[1] for c in h.clock.calls()] == ["cover.a1"]
    assert h.coord("ea")._protection_sent == {}
    done = len(h.clock.calls())
    h.rain("binary_sensor.rain_b")
    h.refresh("ea")
    await h.drive(horizon=h.clock.t + 20)
    order = [c[1] for c in h.clock.calls()[done:]]
    assert sorted(order[:4]) == ["cover.a1", *others]
    assert order.index("cover.a1") < order.index("cover.b3"), order
    assert min(_gaps(h)[done:]) >= 2.0


# --- a blind that takes the position but not the tilt --------------------------------------

TILTS = 15 | 128


async def _blinds(h, covers, *, shade=50, **boot):
    """One window with venetian blinds that are open."""
    from custom_components.smartshading.models.cover_group import CoverHardwareType

    await h.boot([("ea", {"wa": covers}, shade, None)], **boot)
    groups = h.coord("ea").cover_groups
    groups["cg_wa"] = dataclasses.replace(
        groups["cg_wa"], hardware_type=CoverHardwareType.VENETIAN_BLIND)
    return h


def _tilt_service(h, *, after=None, fails=True):
    async def handler(call):
        cover = call.data["entity_id"]
        h.clock.event("TILT", cover)
        if after is not None:
            await h.clock.sleep(after)
        if fails or not h.sim.features.get(cover, 15) & 128:
            raise HomeAssistantError("no tilt")

    h.hass.services.async_register("cover", "set_cover_tilt_position", handler)


def _tilts(h):
    return [what for _, kind, what in h.clock.log if kind == "TILT"]


@pytest.mark.parametrize("shade", [0, 50])
@pytest.mark.parametrize("after", [None, 5.0])          # refused at once / fails later
async def test_a_failed_tilt_does_not_fail_the_position(zones, shade, after):
    h = await _blinds(zones, ["cover.a1"], shade=shade, features={"cover.a1": TILTS})
    _tilt_service(h, after=after)
    await _run(h)
    await _late(h)
    assert _tilts(h) == ["cover.a1"] and len(h.clock.calls()) == 1
    diag = _diag(h)
    assert diag.service_call_sent and not diag.service_call_failed
    assert diag.last_command_status == "sent" and diag.execution_error is None
    assert diag.tilt_command_failed and not diag.tilt_command_sent and "no tilt" in diag.tilt_error
    coordinator = h.coord("ea")
    assert coordinator._comfort_movement_holds["wa"].last_target_ha == diag.target_position_ha
    assert not coordinator.guard.can_send_action("wa", coordinator._current_states["wa"], NOW())
    assert coordinator._failed_commands == {}


@pytest.mark.parametrize("after", [None, 5.0])
async def test_a_failed_tilt_does_not_repeat_the_position_without_feedback(zones, after):
    h = await _blinds(zones, ["cover.a1"], features={"cover.a1": TILTS},
                      behaviours={"cover.a1": "assumed"})
    _tilt_service(h, after=after)
    await _run(h)
    for _ in range(8):
        await _evaluate(h, minutes=0.5)
    assert len(h.clock.calls()) <= 2


@pytest.mark.parametrize("tilting", ["cover.a1", "cover.a2"])
async def test_only_the_covers_that_can_be_tilted_are_tilted(zones, tilting):
    covers = ["cover.a1", "cover.a2"]
    h = await _blinds(zones, covers, features={tilting: TILTS})
    _tilt_service(h, fails=False)
    await _run(h)
    assert [c[1] for c in h.clock.calls()] == covers
    assert _tilts(h) == [tilting]
    assert _diag(h).service_call_sent and not _diag(h).service_call_failed
    assert not _diag(h).tilt_command_failed


async def test_a_blind_that_can_only_be_tilted_still_fails_with_its_tilt(zones):
    only_tilt = 128 | NO_POSITION
    h = await _blinds(zones, ["cover.a1"], features={"cover.a1": only_tilt},
                      behaviours={"cover.a1": "assumed"})
    _tilt_service(h, after=5.0)
    await _run(h)
    await _late(h)
    assert _tilts(h) == ["cover.a1"] and h.clock.calls() == []
    assert _diag(h).service_call_failed and not _diag(h).service_call_sent
    assert _diag(h).tilt_command_failed and not _diag(h).tilt_command_sent
