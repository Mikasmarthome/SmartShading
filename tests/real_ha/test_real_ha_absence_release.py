"""Coming home releases an absence close on the FIRST presence-triggered evaluation.

The F29 exit-debounce used to delay the daytime fallback OPEN by one more evaluation
for a window inside its solar sector right after an absence close; a window outside
its sector opened at once.  Real coordinators, the real presence listener, the real
shared dispatch and pacing, simulated covers and virtual time (see conftest.py).
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

PERSON = "person.first"
ABSENCE_HA = 20
SHADE_HA = 50
#: inside the solar sector, but so low that nothing asks for shading (fallback open)
WEAK_SUN = {
    "azimuth": 180.0, "elevation": 8.0,
    "next_rising": "2026-08-12T05:00:00+00:00", "next_setting": "2026-08-11T19:00:00+00:00",
}
_AFTERNOON = datetime(2026, 8, 11, 12, 30, tzinfo=timezone.utc)


def _count_cycles(h, entry_id):
    """Record, after each completed evaluation of the zone, how many commands the
    shared dispatch had sent by then."""
    coordinator = h.coord(entry_id)
    original = coordinator._async_update_data
    seen: list[int] = []

    async def counted():
        result = await original()
        seen.append(len(h.clock.calls()))
        return result

    coordinator._async_update_data = counted
    return seen


async def _event_cycles(h, rounds=10):
    if h.hass.states.get("sensor.solar_test") is not None:
        # a real sensor keeps reporting; the reading must not age out under the frozen clock
        h.hass.states.async_set("sensor.solar_test", "40", force_update=True)
    for _ in range(rounds):
        await h.fire_ha_timers(30)
        await h.drive(horizon=h.clock.t + 120)


async def _boot_home(zones, sector="inside"):
    """``inside``: strong sun inside every window's solar sector, comfort goals off, so
    the measured radiation is low, so nothing asks for shading (the daytime fallback is the open).  ``outside``: the sun
    is outside the sector (comfort goals on, as by default)."""
    zones.hass.states.async_set(PERSON, "home")
    extra = {"presence": [PERSON], "absence_position": ABSENCE_HA, "comfort_off": sector == "inside"}
    if sector == "inside":
        zones.hass.states.async_set("sensor.solar_test", "40")        # measured: far below any shade threshold
        extra["solar_sensor"] = "sensor.solar_test"
    zones.zone_extra["ea"] = dict(extra)
    zones.zone_extra["eb"] = dict(extra)
    h = await zones.boot([
        ("ea", {"wa1": ["cover.a1"], "wa2": ["cover.a2"]}, 50, None),
        ("eb", {"wb": ["cover.b1"]}, 50, None),
    ])
    _sun(h, None if sector == "inside" else WEAK_SUN)
    await h.drive(h.refresh())
    return h


async def _go_away(h):
    h.hass.states.async_set(PERSON, "not_home")
    await _event_cycles(h)
    return h


def _sun(h, attributes):
    if attributes is None:
        h.sun_up()                              # the harness's strong in-sector sun
        return
    h.frozen.move_to(_AFTERNOON)
    h.hass.states.async_set("sun.sun", "above_horizon", attributes)


def _hold(h, entry_id, window_id):
    return h.coord(entry_id)._comfort_movement_holds[window_id]


@pytest.mark.parametrize("sector", ["inside", "outside"])
async def test_every_window_opens_on_the_first_evaluation_after_coming_home(zones, sector):
    h = await _boot_home(zones, sector)
    assert h.clock.calls() == [], "already open, sun without a shading need: nothing to send"

    await _go_away(h)
    away = h.clock.calls()
    assert sorted((c[1], c[2]) for c in away) == [
        ("cover.a1", ABSENCE_HA), ("cover.a2", ABSENCE_HA), ("cover.b1", ABSENCE_HA)]

    cycles = {e: _count_cycles(h, e) for e in ("ea", "eb")}
    h.hass.states.async_set(PERSON, "home")
    await _event_cycles(h)

    opened = [c for c in h.clock.calls()[len(away):]]
    assert sorted((c[1], c[2]) for c in opened) == [
        ("cover.a1", 100), ("cover.a2", 100), ("cover.b1", 100)]
    # ... and every one of them went out within the first evaluation the event caused
    for entry_id, covers in (("ea", {"cover.a1", "cover.a2"}), ("eb", {"cover.b1"})):
        first = cycles[entry_id][0]
        sent_by_then = {c[1] for c in h.clock.calls()[len(away):first] if c[2] == 100}
        assert covers <= sent_by_then, (entry_id, cycles[entry_id], h.clock.calls())


async def test_shading_still_required_on_return_sends_the_protective_target_not_an_open(zones):
    h = await _boot_home(zones, "outside")
    await _go_away(h)
    away = len(h.clock.calls())
    _sun(h, None)                               # strong sun is there when they come home
    # the sun-shade is a different state than the absence close: let the state guard's
    # minimum duration pass (the open below is a direct transition and never needs this)
    h.frozen.move_to(datetime.now(timezone.utc) + timedelta(minutes=30))
    h.hass.states.async_set(PERSON, "home")
    await _event_cycles(h)
    after = h.clock.calls()[away:]
    assert sorted((c[1], c[2]) for c in after) == [
        ("cover.a1", SHADE_HA), ("cover.a2", SHADE_HA), ("cover.b1", SHADE_HA)]
    assert all(c[2] != 100 for c in after), "no open in between"


async def test_window_state_and_hold_are_ordinary_again_after_the_release(zones):
    h = await _boot_home(zones)
    await _go_away(h)
    h.hass.states.async_set(PERSON, "home")
    await _event_cycles(h)
    sent = len(h.clock.calls())

    for entry_id, window_id in (("ea", "wa1"), ("ea", "wa2"), ("eb", "wb")):
        hold = _hold(h, entry_id, window_id)
        assert hold.absence_release_open_pending is False
        assert hold.pending_fallback_open_release_count == 0

    # nothing is re-sent by later evaluations of the same, settled situation
    await h.drive(h.refresh())
    assert len(h.clock.calls()) == sent


async def test_still_away_after_a_restart_style_second_cycle_does_not_open(zones):
    h = await _boot_home(zones)
    await _go_away(h)
    sent = len(h.clock.calls())
    await h.drive(h.refresh())
    assert len(h.clock.calls()) == sent, "away stays away: nothing is released"
    for entry_id, window_id in (("ea", "wa1"), ("eb", "wb")):
        assert _hold(h, entry_id, window_id).absence_release_open_pending is False


async def test_unconfirmed_presence_does_not_count_as_coming_home(zones):
    """A person entity that is merely unavailable is not 'home': whatever the fallback
    does with it, the exception for a genuine release must not switch on."""
    h = await _boot_home(zones)
    await _go_away(h)
    h.hass.states.async_set(PERSON, "unavailable")
    await _event_cycles(h)
    for entry_id, window_id in (("ea", "wa1"), ("ea", "wa2"), ("eb", "wb")):
        assert _hold(h, entry_id, window_id).absence_release_open_pending is False


async def test_a_later_departure_and_return_is_a_fresh_release(zones):
    h = await _boot_home(zones)
    await _go_away(h)
    h.hass.states.async_set(PERSON, "home")
    await _event_cycles(h)
    first_round = len(h.clock.calls())
    h.clock.t += 60                             # the covers arrive ...
    h.sim.tick()
    await h.settle()
    h.frozen.move_to(datetime.now(timezone.utc) + timedelta(minutes=30))   # ... and the guard's interval passes
    await _go_away(h)
    h.hass.states.async_set(PERSON, "home")
    await _event_cycles(h)
    second = h.clock.calls()[first_round:]
    assert {(c[1], c[2]) for c in second if c[2] == 100} == {
        ("cover.a1", 100), ("cover.a2", 100), ("cover.b1", 100)}


# --- the first command after a confirmed absence does not wait for the action interval ---

MODES = ["fully_automatic", "absence_and_schedule", "absence_only"]


async def _soon(h, seconds=11, until=None):
    """A few seconds later (far less than the minimum action interval of 3 minutes)."""
    if h.hass.states.get("sensor.solar_test") is not None:
        h.hass.states.async_set("sensor.solar_test", "40", force_update=True)
    await h.settle()                            # a running evaluation ends first
    await h.fire_ha_timers(seconds)
    if until is None:
        await h.drive(horizon=h.clock.t + 90)
    else:
        await h.drive(until=until)


async def _leave_and_catch_it_closing(h, seconds):
    """The absence move of the only cover is sent; stop the clock ``seconds`` later."""
    h.hass.states.async_set(PERSON, "not_home")
    await _soon(h, until=lambda: len(h.clock.calls()) == 1)
    await h.settle()
    h.clock.t += seconds
    h.sim.tick()
    # a new command makes it turn round from where it is
    h.sim.pos["cover.a1"] = h.hass.states.get("cover.a1").attributes["current_position"]


async def _leave_shortly(h):
    done = len(h.clock.calls())
    h.hass.states.async_set(PERSON, "not_home")
    await _soon(h)
    await _soon(h, 1)
    return [c[1:] for c in h.clock.calls()[done:]]


async def _return(h, state="home"):
    done = len(h.clock.calls())
    h.hass.states.async_set(PERSON, state)
    await _soon(h)
    await _soon(h, 1)
    return [c[1:] for c in h.clock.calls()[done:]]


def _set_mode(h, mode):
    from dataclasses import replace

    from custom_components.smartshading.models.window import WindowBehaviorMode

    for coordinator in (e.runtime_data.coordinator for e in h.entries.values()):
        for window_id, window in list(coordinator.windows.items()):
            coordinator.windows[window_id] = replace(
                window, behavior_mode=WindowBehaviorMode(mode))


async def _boot_group(zones, covers=("cover.a1", "cover.a2"), absence=ABSENCE_HA, sensor=True,
                      persons=(PERSON,), **kwargs):
    for person in persons:
        zones.hass.states.async_set(person, "home")
    extra = {"presence": list(persons), "absence_position": absence}
    if sensor:
        zones.hass.states.async_set("sensor.solar_test", "40")
        extra.update(comfort_off=True, solar_sensor="sensor.solar_test")
    zones.zone_extra["ea"] = extra
    h = await zones.boot([("ea", {"wa": list(covers)}, SHADE_HA, "binary_sensor.rain_a")], **kwargs)
    h.sun_up()
    await h.drive(h.refresh())
    return h


def _overridden(h):
    from homeassistant.util import dt as dt_util
    c = h.coord("ea")
    return c._override_detector.get("wa", dt_util.utcnow()), dict(c._cover_stop_holds)


@pytest.mark.parametrize("mode", MODES)
async def test_coming_home_shortly_after_the_absence_move_opens_at_once(zones, mode):
    h = await _boot_group(zones)
    _set_mode(h, mode)
    assert await _leave_shortly(h) == [("cover.a1", ABSENCE_HA), ("cover.a2", ABSENCE_HA)]
    assert await _return(h) == [("cover.a1", 100), ("cover.a2", 100)]


async def test_coming_home_shortly_after_the_absence_move_shades_at_once(zones):
    h = await _boot_group(zones, sensor=False)
    _set_mode(h, "fully_automatic")
    await h.pass_time(200)                      # shaded, and the interval has passed
    assert await _leave_shortly(h) == [("cover.a1", ABSENCE_HA), ("cover.a2", ABSENCE_HA)]
    assert await _return(h) == [("cover.a1", SHADE_HA), ("cover.a2", SHADE_HA)]


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
async def test_an_unknown_presence_does_not_lift_the_interval(zones, state):
    h = await _boot_group(zones)
    await _leave_shortly(h)
    assert await _return(h, state) == []
    # ... and does not use up the release either
    assert await _return(h) == [("cover.a1", 100), ("cover.a2", 100)]


async def test_shading_under_an_unknown_presence_keeps_the_interval(zones):
    h = await _boot_group(zones, covers=("cover.a1",), sensor=False)
    await h.pass_time(200)
    await _leave_shortly(h)
    assert await _return(h, "unknown") == []
    assert await _return(h) == [("cover.a1", SHADE_HA)]


async def test_only_the_first_command_after_the_absence_skips_the_interval(zones):
    h = await _boot_group(zones)
    await _leave_shortly(h)
    assert len(await _return(h)) == 2
    c = h.coord("ea")
    assert c._absence_release_covers == set()
    assert not c.guard.can_send_action("wa", c._current_states["wa"], datetime.now(timezone.utc))


@pytest.mark.parametrize("absence", [0, ABSENCE_HA])
@pytest.mark.parametrize("seconds", [0.5, 6.0, 12.0])
async def test_a_cover_still_closing_turns_round_and_is_no_manual_override(zones, absence, seconds):
    h = await _boot_group(zones, covers=("cover.a1",), absence=absence)
    await _leave_and_catch_it_closing(h, seconds)
    assert h.hass.states.get("cover.a1").state == "closing"
    assert await _return(h) == [("cover.a1", 100)]
    for _ in range(4):
        h.clock.t += 20
        h.sim.tick()
        await h.drive(h.refresh())
        assert _overridden(h) == (None, {})
    assert h.sim.pos["cover.a1"] == 100 and len(h.clock.calls()) == 2


async def test_a_late_report_of_the_absence_move_is_no_manual_override(zones):
    # The cover reports with a delay: when somebody comes home it still shows "open, 100",
    # and only later the position it had reached on its way down.
    h = await _boot_group(zones, covers=("cover.a1",), absence=0,
                          behaviours={"cover.a1": "delayed"}, delay={"cover.a1": 30.0})
    await _leave_and_catch_it_closing(h, 5)
    assert h.hass.states.get("cover.a1").state == "open"
    assert await _return(h) == [("cover.a1", 100)]
    h.sim.covers.remove("cover.a1")
    for state, position in (("closing", 70), ("opening", 65), ("opening", 85), ("open", 100)):
        h.hass.states.async_set("cover.a1", state, {"supported_features": 15, "current_position": position})
        await h.drive(h.refresh())
        assert _overridden(h) == (None, {}), (state, position)
    assert len(h.clock.calls()) == 2


async def test_a_stop_by_hand_after_the_turn_is_still_a_manual_override(zones):
    h = await _boot_group(zones, covers=("cover.a1",), absence=0)
    await _leave_and_catch_it_closing(h, 15)
    h.hass.states.async_set(PERSON, "home")
    await _soon(h, until=lambda: len(h.clock.calls()) == 2)
    await h.settle()
    h.sim.motion.pop("cover.a1")
    h.sim.pos["cover.a1"] = 60
    h.sim.publish("cover.a1")
    await h.drive(h.refresh())
    assert _overridden(h)[0] is not None


async def test_a_manual_override_still_blocks_the_command_on_return(zones):
    h = await _boot_group(zones, covers=("cover.a1",))
    await _leave_shortly(h)
    h.sim.motion.clear()
    h.sim.pos["cover.a1"] = 70
    h.sim.tick()
    await h.drive(h.refresh())
    assert _overridden(h)[0] is not None
    assert await _return(h) == []


async def test_a_night_move_on_return_keeps_the_interval(zones):
    """The night starts in the same moment: its command waits as it always did."""
    from dataclasses import replace
    from datetime import time

    from custom_components.smartshading.engines.lifecycle_engine import MorningTrigger, NightTrigger

    h = await _boot_group(zones, covers=("cover.a1",))
    await _leave_shortly(h)
    c = h.coord("ea")
    c._lifecycle_config = replace(
        c._lifecycle_config, night_enabled=True, night_trigger=NightTrigger.FIXED_TIME,
        night_fixed_time=time(12, 30), night_position=0, morning_enabled=True,
        morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=time(7, 0))
    assert await _return(h) == []
    assert c._current_states["wa"].value == "night_closed"
    await h.pass_time(200)
    await h.drive(h.refresh())
    assert [x[1:] for x in h.clock.calls()][1:] == [("cover.a1", 0)]


async def test_rain_on_return_is_sent_and_the_interval_applies_afterwards(zones):
    h = await _boot_group(zones, covers=("cover.a1",))
    await _leave_shortly(h)
    h.rain("binary_sensor.rain_a")
    assert (await _return(h))[0] == ("cover.a1", 0)
    assert h.coord("ea")._absence_release_covers == set()


async def test_a_cover_that_fails_on_return_is_tried_again_at_once(zones, monkeypatch):
    from custom_components.smartshading import coordinator as cm
    from custom_components.smartshading.cover_control.execution_result import build_failed_result

    h = await _boot_group(zones)
    await _leave_shortly(h)
    failed, send = [], cm.dispatch_cover_intent

    async def flaky(hass, intent, **kwargs):
        if intent.cover_entity_id == "cover.a1" and not failed:
            failed.append(1)
            return build_failed_result(intent, error="gateway busy", reason="gateway busy",
                                       sent_at_utc=kwargs["now_utc"])
        return await send(hass, intent, **kwargs)

    monkeypatch.setattr(cm, "dispatch_cover_intent", flaky)
    assert await _return(h) == [("cover.a2", 100)]
    assert h.coord("ea")._absence_release_covers == {"cover.a1"}
    done = len(h.clock.calls())
    await h.drive(h.refresh())
    assert [c[1:] for c in h.clock.calls()[done:]] == [("cover.a1", 100)]
    assert h.coord("ea")._absence_release_covers == set()


async def test_a_second_arrival_during_the_return_does_not_lose_the_command(zones):
    zones.hass.states.async_set("person.second", "not_home")
    h = await _boot_group(zones)
    await _leave_shortly(h)
    h.hass.states.async_set(PERSON, "home")
    await h.fire_ha_timers(11)
    h.coord("ea")._dispatch_generation += 1     # a newer event overtakes the first evaluation
    await _soon(h)
    await h.drive(h.refresh())
    assert {c[1:] for c in h.clock.calls()[2:]} == {("cover.a1", 100), ("cover.a2", 100)}


async def test_a_cover_that_is_back_later_does_not_lift_the_interval_of_the_others(zones):
    h = await _boot_group(zones, sensor=False)
    await h.pass_time(200)
    await _leave_shortly(h)
    h.sim.covers.remove("cover.a1")
    h.hass.states.async_set("cover.a1", "unavailable")
    h.hass.states.async_set("sun.sun", "above_horizon", WEAK_SUN)
    assert await _return(h) == [("cover.a2", 100)]
    h.sim.covers.append("cover.a1")
    h.sim.tick()
    h.hass.states.async_set("sun.sun", "above_horizon", {**WEAK_SUN, "elevation": 60.0})
    done = len(h.clock.calls())
    await h.drive(h.refresh())
    assert [c[1:] for c in h.clock.calls()[done:]] == [("cover.a1", SHADE_HA)]


# --- a tracker that drops out is not "away", and does not end a confirmed absence -------------

SECOND = "person.second"


async def _set_persons(h, first, second):
    h.hass.states.async_set(PERSON, first)
    h.hass.states.async_set(SECOND, second)
    await _soon(h)
    await _soon(h, 1)


def _sent(h, since=0):
    return [c[1:] for c in h.clock.calls()[since:]]


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
async def test_a_failing_tracker_does_not_make_the_house_empty(zones, state):
    h = await _boot_group(zones, covers=("cover.a1",), persons=(PERSON, SECOND))
    await _set_persons(h, "not_home", "home")
    assert _sent(h) == []
    await _set_persons(h, "not_home", state)
    await h.drive(h.refresh())
    assert _sent(h) == [], "the other person may well be at home"
    assert h.coord("ea")._cycle_absence_active is False

    await _set_persons(h, "not_home", "not_home")
    assert _sent(h) == [("cover.a1", ABSENCE_HA)], "now everybody is known to be away"


@pytest.mark.parametrize("trackers", [
    ("not_home", "unavailable"), ("unknown", "unavailable"), ("unavailable", "not_home")])
async def test_a_confirmed_absence_continues_while_trackers_are_down(zones, trackers):
    """The sun asks for a more open position than the absence: it must not get it."""
    h = await _boot_group(zones, covers=("cover.a1",), sensor=False, persons=(PERSON, SECOND))
    await h.pass_time(1800)
    await _set_persons(h, "not_home", "not_home")
    assert _sent(h)[-1] == ("cover.a1", ABSENCE_HA)
    done = len(h.clock.calls())
    await _set_persons(h, *trackers)
    for _ in range(3):
        await h.pass_time(1800)
        await h.drive(h.refresh())
        assert _sent(h, done) == []
        assert h.coord("ea")._cycle_absence_active is True

    await _set_persons(h, "home", trackers[1])
    assert _sent(h, done) == [("cover.a1", SHADE_HA)], "a definite return ends it at once"


async def test_a_return_ends_everyone_home_although_the_other_tracker_is_down(zones):
    """"Everyone home" cannot be confirmed then, but somebody is known to be back."""
    from custom_components.smartshading.models.presence import PresencePolicy

    h = await _boot_group(zones, covers=("cover.a1",), sensor=False, persons=(PERSON, SECOND))
    h.coord("ea")._presence_policy = PresencePolicy.ALL_HOME
    await h.pass_time(1800)
    await _set_persons(h, "not_home", "home")
    assert _sent(h)[-1] == ("cover.a1", ABSENCE_HA)
    done = len(h.clock.calls())
    await _set_persons(h, "not_home", "unavailable")
    assert h.coord("ea")._cycle_absence_active is True
    await _set_persons(h, "home", "unavailable")
    assert h.coord("ea")._cycle_absence_active is False
    await h.pass_time(1800)
    await h.drive(h.refresh())
    assert _sent(h, done) == [("cover.a1", SHADE_HA)]


async def test_coming_home_after_an_absence_move_that_failed_late_calls_the_cover_back(zones):
    from homeassistant.exceptions import HomeAssistantError

    h = await _boot_group(zones, covers=("cover.a1",))

    async def handler(call):
        target = call.data["position"]
        h.clock.event("CALL", f"cover.a1->{target}")
        if target == ABSENCE_HA:
            await h.clock.sleep(5)
            raise HomeAssistantError("timeout")      # it may drive all the same

    h.hass.services.async_register("cover", "set_cover_position", handler)
    assert await _leave_shortly(h) == [("cover.a1", ABSENCE_HA)]
    assert "cover.a1" in h.coord("ea")._failed_commands
    assert await _return(h) == [("cover.a1", 100)]


# --- "Everyone home": the tracker of the person who is away drops out --------------------------

async def _everyone_home(zones, **kwargs):
    from custom_components.smartshading.models.presence import PresencePolicy

    h = await _boot_group(zones, covers=("cover.a1",), persons=(PERSON, SECOND), **kwargs)
    h.coord("ea")._presence_policy = PresencePolicy.ALL_HOME
    return h


async def _half_an_hour(h):
    for _ in range(6):
        if h.hass.states.get("sensor.solar_test") is not None:
            h.hass.states.async_set("sensor.solar_test", "40", force_update=True)
        await h.pass_time(300)
        await h.drive(h.refresh())


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
@pytest.mark.parametrize("sensor", [True, False])           # fallback open / shading wanted
async def test_everyone_home_keeps_the_absence_when_the_away_tracker_drops_out(zones, state, sensor):
    h = await _everyone_home(zones, sensor=sensor)
    await _half_an_hour(h)
    await _set_persons(h, "home", "not_home")
    assert _sent(h)[-1] == ("cover.a1", ABSENCE_HA)
    done = len(h.clock.calls())
    await _set_persons(h, "home", state)
    for _ in range(3):
        await _half_an_hour(h)
        assert _sent(h, done) == []
        assert h.coord("ea")._cycle_absence_active is True
    await _set_persons(h, "home", "not_home")
    assert _sent(h, done) == [], "still away: nothing to do"

    await _set_persons(h, "home", "home")
    assert _sent(h, done) == [("cover.a1", 100 if sensor else SHADE_HA)], "the return ends it at once"


async def test_everyone_home_waits_for_the_person_who_is_still_away(zones):
    """Both were away; one comes back while the tracker of the other one is down."""
    h = await _everyone_home(zones)
    await _set_persons(h, "not_home", "not_home")
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
    await _set_persons(h, "not_home", "unavailable")
    await _set_persons(h, "home", "unavailable")
    await _half_an_hour(h)
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
    await _set_persons(h, "home", "home")
    assert _sent(h)[1:] == [("cover.a1", 100)]


async def test_everyone_home_sees_a_return_just_before_the_tracker_drops_out(zones):
    """Both changes fall into the same pause between two evaluations."""
    h = await _everyone_home(zones)
    await _set_persons(h, "home", "not_home")
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
    h.hass.states.async_set(SECOND, "home")
    h.hass.states.async_set(SECOND, "unavailable")
    await _half_an_hour(h)
    assert h.coord("ea")._cycle_absence_active is False
    assert _sent(h)[1:] == [("cover.a1", 100)]


async def test_everyone_home_starts_no_absence_from_a_tracker_that_drops_out(zones):
    h = await _everyone_home(zones)
    await _set_persons(h, "home", "unavailable")
    await _half_an_hour(h)
    assert _sent(h) == [] and h.coord("ea")._cycle_absence_active is False


async def test_everyone_home_does_not_confirm_an_absence_after_its_tracker_dropped_out(zones):
    """Away for less than the delay: the absence is not confirmed, and unknown is not away."""
    h = await _everyone_home(zones)
    h.coord("ea")._absence_delay_min = 30
    await _set_persons(h, "home", "not_home")
    await _set_persons(h, "home", "unavailable")
    for _ in range(2):
        await _half_an_hour(h)
    assert _sent(h) == [] and h.coord("ea")._cycle_absence_active is False


async def test_everyone_home_kept_absence_does_not_open_the_cover_further(zones):
    """As out of the night position in the morning: neither to the absence position nor fully."""
    h = await _everyone_home(zones)
    await _set_persons(h, "home", "not_home")
    await _set_persons(h, "home", "unavailable")
    zones_of = h.coord("ea").zones                  # the absence position is now more open
    for zone_id, zone in list(zones_of.items()):
        zones_of[zone_id] = dataclasses.replace(zone, absence_position=60)
    done = len(h.clock.calls())
    for _ in range(3):
        await _half_an_hour(h)
        assert _sent(h, done) == []
        assert h.coord("ea").data.execution_diagnostics["wa"].tier_decided_by == "PresenceUncertain:hold"
    await _set_persons(h, "home", "not_home")
    assert _sent(h, done) == [("cover.a1", 60)], "read as away again: the move is allowed"


async def test_everyone_home_a_tracker_that_never_answered_does_not_hold_up_a_return(zones):
    """Nobody was ever known to be away there, so the return of the other one counts."""
    h = await _everyone_home(zones)
    h.coord("ea")._last_known_presence.clear()
    h.hass.states.async_set(SECOND, "unavailable")
    h.coord("ea")._last_known_presence.clear()
    await _set_persons(h, "not_home", "unavailable")
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
    await _set_persons(h, "home", "unavailable")
    await _half_an_hour(h)
    assert _sent(h)[1:] == [("cover.a1", 100)]


DELAY_MIN = 30


async def _everyone_home_with_a_delay(zones):
    """One is away long enough, the tracker of the other one (last home) is down."""
    h = await _everyone_home(zones)
    h.coord("ea")._absence_delay_min = DELAY_MIN
    await _set_persons(h, "not_home", "home")
    await _half_an_hour(h)
    await _half_an_hour(h)
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
    await _set_persons(h, "not_home", "unavailable")
    return h


async def test_everyone_home_a_new_absence_waits_although_a_tracker_is_down(zones):
    """The return ended the absence: leaving again is a new one, with its full delay."""
    h = await _everyone_home_with_a_delay(zones)
    await _set_persons(h, "home", "unavailable")
    await h.pass_time(300)
    await h.drive(h.refresh())
    assert _sent(h)[1:] == [("cover.a1", 100)]
    h.clock.t += 60                                 # the cover arrives
    h.sim.tick()
    await _half_an_hour(h)

    done = len(h.clock.calls())
    await _set_persons(h, "not_home", "unavailable")
    await h.pass_time(300)
    await h.drive(h.refresh())
    assert _sent(h, done) == [] and h.coord("ea")._cycle_absence_active is False
    await _half_an_hour(h)
    assert _sent(h, done) == [("cover.a1", ABSENCE_HA)]


async def test_everyone_home_an_absence_that_did_not_end_continues_without_a_delay(zones):
    """Nobody was seen at home in between: still the same absence."""
    h = await _everyone_home_with_a_delay(zones)
    await _set_persons(h, "unavailable", "unavailable")
    await _half_an_hour(h)
    assert h.coord("ea")._cycle_absence_active is True
    assert h.coord("ea")._absence_resume_pending is True
    await _set_persons(h, "not_home", "unavailable")
    assert h.coord("ea")._cycle_absence_active is True
    assert _sent(h) == [("cover.a1", ABSENCE_HA)]
