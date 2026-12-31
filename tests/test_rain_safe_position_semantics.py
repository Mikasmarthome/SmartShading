"""Rain-safe target position and Tier-1 safety handling — regression tests.

Field report (GitHub issue #4): with rain protection active, an awning was
driven to HA position 100 — fully extended, the most exposed position —
instead of being retracted.

Conventions involved (see cover_control/position_semantics.py and
engines/safety_hold.py):

  Home Assistant cover position   0 = retracted / closed, 100 = extended / open
  SmartShading internal position  internal = 100 - HA   (converted at exactly
                                  one place, to_ha_position(), at the execution
                                  boundary)

``HARDWARE_RAIN_SAFE_POSITIONS`` is an INTERNAL-convention table.  The decision
path consumes its value as internal and converts only an explicit per-window
``rain_safe_position_ha`` (HA convention), once.

RAIN_SAFE is a Tier-1 safety state like STORM_SAFE and WIND_SAFE, so in the
dispatch layer it must get the same safety treatment: it is not delayed by the
startup grace, the StateGuard action interval or the same-position tolerance,
it is never cancelled as a stale intent, and it overrides (clears) a manual
override.  While Active Control is off no cover command is sent at all — the
recommendation is still computed and published.

Most tests drive the real SmartShadingCoordinator update cycle (real tier
orchestration, rain hold, CommandFilter, harmonization, dispatch) with a
stubbed Home Assistant and assert on the actual ``cover.set_cover_position``
service calls.

Plan invalidation vs. queue: the rain-sensor listener invalidates a not yet sent
normal plan of the SAME coordinator (generation bump).  Intents other zones
already queued in the global dispatch lock are plain FIFO and are served first,
exactly as for wind/storm — there is no global preemption.
"""
from __future__ import annotations

import asyncio
import datetime as _datetime
import json
import re
import sys
import types
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# HA stubs — installed before the coordinator import, same pattern as the
# other coordinator-level tests in this directory.
# ---------------------------------------------------------------------------


def _stub(name: str, **attrs: Any) -> types.ModuleType:
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


class _CoordBase:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, config_entry=None, name=None, update_interval=None):
        self.hass = hass
        self.config_entry = config_entry

    async def async_request_refresh(self) -> None:
        pass

    async def async_refresh(self) -> None:
        await self._async_update_data()

    async def async_shutdown(self) -> None:
        pass

    def async_update_listeners(self) -> None:
        pass


class _StoreStub:
    def __init__(self, hass, version, key) -> None:
        pass

    async def async_load(self):
        return None

    async def async_save(self, data) -> None:
        pass

    async def async_remove(self) -> None:
        pass


for _name, _mod in {
    "homeassistant": _stub("homeassistant"),
    "homeassistant.components": _stub("homeassistant.components"),
    "homeassistant.components.cover": _stub(
        "homeassistant.components.cover",
        CoverEntityFeature=type("CEF", (), {
            "SET_POSITION": 1, "SET_TILT_POSITION": 2,
            "OPEN": 4, "CLOSE": 8, "STOP": 16,
        }),
    ),
    "homeassistant.config_entries": _stub("homeassistant.config_entries", ConfigEntry=object),
    "homeassistant.core": _stub(
        "homeassistant.core", HomeAssistant=object, Event=object, callback=lambda fn: fn,
    ),
    "homeassistant.helpers": _stub("homeassistant.helpers"),
    "homeassistant.helpers.entity_registry": _stub(
        "homeassistant.helpers.entity_registry", async_get=lambda *a, **k: None,
    ),
    "homeassistant.helpers.event": _stub(
        "homeassistant.helpers.event",
        async_track_state_change_event=lambda hass, entity_id, action: (lambda: None),
        async_call_later=lambda hass, delay, action: (lambda: None),
    ),
    "homeassistant.util": _stub("homeassistant.util"),
}.items():
    sys.modules.setdefault(_name, _mod)

if "homeassistant.util.dt" not in sys.modules:
    sys.modules["homeassistant.util.dt"] = _stub("homeassistant.util.dt")

sys.modules["homeassistant.helpers.update_coordinator"] = _stub(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=_CoordBase,
    CoordinatorEntity=type(
        "CE", (),
        {"__class_getitem__": classmethod(lambda cls, x: cls), "__init__": lambda self, c: None},
    ),
)
sys.modules["homeassistant.helpers.storage"] = _stub("homeassistant.helpers.storage", Store=_StoreStub)

sys.modules.pop("custom_components.smartshading.coordinator", None)
import custom_components.smartshading.coordinator as _coord_mod  # noqa: E402

from custom_components.smartshading.config_entry_data import (  # noqa: E402
    SmartShadingConfigEntryData,
    from_storage_dict,
    to_storage_dict,
)
from custom_components.smartshading.cover_control.anti_heat_buildup import (  # noqa: E402
    apply_anti_heat_buildup,
)
from custom_components.smartshading.cover_control.cover_capabilities import (  # noqa: E402
    CoverCapability,
    CoverProfile,
)
from custom_components.smartshading.cover_control.daytime_min_open import (  # noqa: E402
    apply_daytime_min_open,
)
from custom_components.smartshading.cover_control.global_dispatch_throttle import (  # noqa: E402
    GlobalSerialDispatch,
)
from custom_components.smartshading.cover_control.position_semantics import (  # noqa: E402
    to_ha_position,
)
from custom_components.smartshading.engines.diagnostics_privacy import (  # noqa: E402
    NS_WINDOW,
    Pseudonymizer,
)
from custom_components.smartshading.engines.observability_evaluator import (  # noqa: E402
    build_next_action,
    build_reason,
)
from custom_components.smartshading.engines.rain_engine import RainStatus  # noqa: E402
from custom_components.smartshading.engines.decision_record import resolve_dispatch_action  # noqa: E402
from custom_components.smartshading.engines.safety_hold import (  # noqa: E402
    HARDWARE_RAIN_SAFE_POSITIONS,
    HARDWARE_SAFE_POSITIONS,
)
from custom_components.smartshading.engines.support_export import (  # noqa: E402
    _hardware_type_name,
    build_support_export_v3,
    privacy_scan,
)
from custom_components.smartshading.evaluators.rain_evaluator import RainEvaluator  # noqa: E402
from custom_components.smartshading.models.config import (  # noqa: E402
    GlobalDefaults,
    ShadePositionDefaults,
)
from custom_components.smartshading.models.cover_group import (  # noqa: E402
    CoverGroup,
    CoverHardwareType,
    cover_hardware_type_from_str,
)
from custom_components.smartshading.models.lifecycle import (  # noqa: E402
    LifecycleState,
    MorningTrigger,
    NightTrigger,
    NightDayLifecycleConfig,
)
from custom_components.smartshading.models.manual_override import (  # noqa: E402
    OverrideReleaseStrategy,
)
from custom_components.smartshading.models.window import WindowBehaviorMode, WindowConfig  # noqa: E402
from custom_components.smartshading.models.window_decision_input import (  # noqa: E402
    build_window_decision_input,
)
from custom_components.smartshading.models.zone import ZoneConfig  # noqa: E402
from custom_components.smartshading.models.zone_execution_config import (  # noqa: E402
    ZoneExecutionConfig,
)
from custom_components.smartshading.state_machine.guards import StateGuard  # noqa: E402
from custom_components.smartshading.state_machine.states import (  # noqa: E402
    STATE_PRIORITY,
    SAFETY_SHADING_STATES,
    ShadingState,
)
from custom_components.smartshading.state_machine.transitions import bypasses_guard  # noqa: E402

_UTC = _datetime.timezone.utc
_NOW = _datetime.datetime(2026, 6, 30, 12, 0, 0, tzinfo=_UTC)
_NIGHT = _datetime.datetime(2026, 9, 8, 3, 24, 59, tzinfo=_UTC)

_COVER = "cover.test_cover"
_RAIN = "binary_sensor.rain"
_WIND = "sensor.wind_speed"

# The Tier-1 safety states, spelled out so parametrization does not depend on the
# production constant (which has its own test below).
_TIER1_STATES = sorted(
    (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE, ShadingState.RAIN_SAFE),
    key=lambda s: s.value,
)

AWNING = CoverHardwareType.AWNING
SCREEN = CoverHardwareType.EXTERIOR_SCREEN
ROLLER = CoverHardwareType.ROLLER_SHUTTER
VENETIAN = CoverHardwareType.VENETIAN_BLIND
GENERIC = CoverHardwareType.GENERIC


@pytest.fixture(autouse=True)
def _no_real_travel_waits(monkeypatch):
    """Normal (non-safety) dispatches wait for the cover to finish travelling and
    pause afterwards; the stubbed covers never move, so neither wait is real here."""
    from custom_components.smartshading.cover_control import dispatch_plan_executor
    from custom_components.smartshading.cover_control.dispatch_completion import (
        CompletionMethod,
        CompletionResult,
    )

    async def _instant_completion(*_args, **_kwargs):
        return CompletionResult(CompletionMethod.POSITION, 0.0, False)

    monkeypatch.setattr(_coord_mod, "wait_for_travel_completion", _instant_completion)
    monkeypatch.setattr(dispatch_plan_executor, "INTERMEDIATE_POST_COMPLETION_PAUSE_S", 0.0)


# ---------------------------------------------------------------------------
# Harness: a stubbed Home Assistant around the real coordinator
# ---------------------------------------------------------------------------


class _State:
    def __init__(self, state: str, attributes: dict | None = None) -> None:
        self.state = state
        self.attributes = attributes or {}
        self.last_updated = _NOW


class _States:
    def __init__(self) -> None:
        self._d: dict[str, _State] = {}

    def set(self, entity_id: str, state: str, **attributes: Any) -> None:
        self._d[entity_id] = _State(state, attributes)

    def get(self, entity_id: str) -> _State | None:
        return self._d.get(entity_id)

    def touch(self, when: _datetime.datetime) -> None:
        """Every entity was just updated (sensors never look stale)."""
        for st in self._d.values():
            st.last_updated = when


def _make_hass() -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    hass.states = _States()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock(return_value=None)

    def _create_task(coro, *a, **k):
        if asyncio.iscoroutine(coro):
            coro.close()
        return None

    hass.async_create_task = MagicMock(side_effect=_create_task)
    # Daylight, sun in the window's solar sector (windows face south).  60 deg is
    # deliberately away from the exposure thresholds (45 deg sits exactly on the
    # 500 W/m2 strong-shade threshold and rounds differently per platform).
    hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=60.0)
    hass.states.set(_RAIN, "off")
    return hass


def _make_entry(entry_id: str = "e1") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.options = {}
    entry.data = {}
    entry.async_on_unload = MagicMock()
    entry.async_create_background_task = MagicMock(
        side_effect=lambda hass, coro, name: (getattr(coro, "close", lambda: None)(), MagicMock())[1])
    return entry


def _capability(entity_id: str = _COVER, *, invert: bool = False) -> CoverCapability:
    return CoverCapability(
        entity_id=entity_id,
        supports_position=True,
        supports_tilt=False,
        supports_open_close_only=False,
        supports_stop=True,
        supports_open=True,
        supports_close=True,
        has_reliable_position_feedback=True,
        invert_position=invert,
        cover_profile=CoverProfile.GENERIC_POSITION,
    )


_UNSET_WIND = object()


class _Win:
    """An additional window (with its own cover group) in the primary zone."""

    def __init__(self, window_id: str, hardware_type: CoverHardwareType,
                 covers: Sequence[str], *, rain_protection_enabled=None,
                 rain_safe_position_ha=None, cover_position: int = 40) -> None:
        self.window_id = window_id
        self.hardware_type = hardware_type
        self.covers = list(covers)
        self.rain_protection_enabled = rain_protection_enabled
        self.rain_safe_position_ha = rain_safe_position_ha
        self.cover_position = cover_position


class _Scenario:
    """Windows with covers, driven through the real update cycle.

    The primary window (``window_id``) carries the scenario's hardware type;
    ``extra`` adds more windows to the same zone/coordinator.  Several
    scenarios may share one ``hass`` and one ``serial`` dispatch to model
    several zones/coordinators.
    """

    def __init__(
        self,
        hardware_type: CoverHardwareType,
        *,
        rain_protection_enabled: bool | None = None,
        rain_safe_position_ha: int | None = None,
        active_control: bool = True,
        cover_position: int = 40,
        window_id: str = "w1",
        zone_id: str = "z1",
        covers: Sequence[str] = (_COVER,),
        extra: Sequence[_Win] = (),
        hass: MagicMock | None = None,
        serial: GlobalSerialDispatch | None = None,
        base_now: _datetime.datetime | None = None,
        rain_entity: str = _RAIN,
        wind_protection_enabled: Any = True,
        wind_entity: str = _WIND,
        entry_id: str = "e1",
        cover_ownership: Any = None,
    ) -> None:
        self.hass = hass if hass is not None else _make_hass()
        self.rain_entity = rain_entity
        if rain_entity != _RAIN:
            self.hass.states.set(
                rain_entity, "off" if rain_entity.startswith("binary_sensor.") else "0.0")
        self.wid = window_id
        self.cover = covers[0]
        self.base_now = base_now if base_now is not None else _NOW
        self.serial = serial if serial is not None else GlobalSerialDispatch(
            min_interval=timedelta(milliseconds=1))
        specs = [_Win(window_id, hardware_type, covers,
                      rain_protection_enabled=rain_protection_enabled,
                      rain_safe_position_ha=rain_safe_position_ha,
                      cover_position=cover_position), *extra]
        windows, groups = {}, {}
        for i, sp in enumerate(specs):
            gid = f"cg_{sp.window_id}"
            windows[sp.window_id] = WindowConfig(
                id=sp.window_id, name=sp.window_id, zone_id=zone_id, azimuth=180.0,
                floor_level=0, cover_group_id=gid,
                rain_protection_enabled=sp.rain_protection_enabled,
                rain_safe_position_ha=sp.rain_safe_position_ha,
            )
            groups[gid] = CoverGroup(id=gid, window_id=sp.window_id,
                                     cover_ids=list(sp.covers), hardware_type=sp.hardware_type)
            for cid in sp.covers:
                self.set_cover_position(sp.cover_position, cover=cid)
        zone = ZoneConfig(
            id=zone_id, name=zone_id,
            execution=ZoneExecutionConfig(
                learning_enabled=False, active_control_enabled=active_control,
            ),
        )
        # _UNSET_WIND = construct exactly like __init__.py does (the argument is
        # not passed at all), so production wiring is what is exercised.
        _wind_kwargs = (
            {} if wind_protection_enabled is _UNSET_WIND
            else {"wind_protection_enabled": wind_protection_enabled}
        )
        self.wind_entity = wind_entity
        self.entry_id = entry_id
        self.coord = _coord_mod.SmartShadingCoordinator(
            self.hass,
            _make_entry(entry_id),
            windows=windows,
            zones={zone_id: zone},
            cover_groups=groups,
            global_defaults=GlobalDefaults(),
            shade_position_defaults=ShadePositionDefaults(),
            rain_sensor_id=rain_entity,
            wind_speed_sensor_id=wind_entity,
            global_serial_dispatch=self.serial,
            cover_ownership=cover_ownership,
            **_wind_kwargs,
        )
        # Steady state: restore done, startup grace elapsed (production state
        # from the second cycle on).
        self.coord._learning_restored = True
        self.coord._startup_cycles_remaining = 0
        for sp in specs:
            for cid in sp.covers:
                self.coord._cover_capabilities[cid] = _capability(cid)

    # -- environment ------------------------------------------------------
    def set_rain(self, raining: bool) -> None:
        if self.rain_entity.startswith("binary_sensor."):
            self.hass.states.set(self.rain_entity, "on" if raining else "off")
        else:
            self.hass.states.set(self.rain_entity, "1.5" if raining else "0.0")

    def set_wind(self, ms: float | str) -> None:
        self.hass.states.set(self.wind_entity, str(ms), unit_of_measurement="m/s")

    def set_cover_position(self, ha_position: int, *, cover: str | None = None,
                           state: str = "open") -> None:
        self.hass.states.set(
            cover or self.cover, state, current_position=ha_position, supported_features=15,
        )

    def set_invert(self, invert: bool, *, cover: str | None = None) -> None:
        cid = cover or self.cover
        self.coord._cover_capabilities[cid] = _capability(cid, invert=invert)

    def night(self) -> None:
        """Sun below the horizon (default lifecycle config => night)."""
        self.base_now = _NIGHT
        self.hass.states.set("sun.sun", "below_horizon", azimuth=40.0, elevation=-25.0)

    # -- one coordinator cycle ---------------------------------------------
    def _clock(self, minutes: float) -> ExitStack:
        when = self.base_now + timedelta(minutes=minutes)
        self.hass.states.touch(when)
        stack = ExitStack()
        d = _coord_mod.dt_util
        stack.enter_context(patch.object(d, "utcnow", create=True, side_effect=lambda: when))
        stack.enter_context(patch.object(d, "now", create=True, side_effect=lambda: when))
        stack.enter_context(patch.object(d, "as_local", create=True, side_effect=lambda dt: dt))
        stack.enter_context(patch.object(d, "as_utc", create=True, side_effect=lambda dt: dt))
        return stack

    def cycle(self, minutes: float = 0):
        """Run one real update cycle at base_now + minutes; return SmartShadingData."""
        with self._clock(minutes):
            return asyncio.run(self.coord._async_update_data())

    # -- observation ---------------------------------------------------------
    @property
    def calls(self) -> list[tuple[str, int]]:
        """(entity_id, HA position) of every cover.set_cover_position call so far."""
        out = []
        for c in self.hass.services.async_call.await_args_list:
            args = c.args
            if args[0] == "cover" and args[1] == "set_cover_position":
                out.append((args[2]["entity_id"], args[2]["position"]))
        return out

    def calls_for(self, cover: str) -> list[int]:
        return [pos for ent, pos in self.calls if ent == cover]

    @property
    def position_calls(self) -> list[int]:
        """HA positions sent to the primary cover."""
        return self.calls_for(self.cover)

    def diag(self, data, wid: str | None = None):
        return data.execution_diagnostics[wid or self.wid]

    def state(self, data, wid: str | None = None) -> ShadingState:
        return data.window_results[wid or self.wid].state


def _state_of(data) -> ShadingState:
    return data.window_results["w1"].state


def _establish_manual_override(s: _Scenario, *, user_position: int = 90) -> None:
    """Normal shading command, then the user moves the cover by hand."""
    s.cycle(0)
    s.set_cover_position(user_position)
    s.cycle(5)
    data = s.cycle(10)
    d = s.diag(data)
    assert d.manual_override_active, "precondition: manual override must be active"
    assert s.state(data) is ShadingState.MANUAL_OVERRIDE


# ---------------------------------------------------------------------------
# Convention table: HARDWARE_RAIN_SAFE_POSITIONS is INTERNAL convention
# ---------------------------------------------------------------------------


class TestRainSafeTableConvention:
    """The tables are internal convention; HA position = 100 - internal, once.

    Physical meaning of the HA position (Home Assistant: 0 = closed, 100 = open):
      awning           0 = retracted, 100 = extended   -> safe = HA 0
      exterior screen  0 = lowered,   100 = raised     -> safe = HA 100
      roller / venetian                100 = raised    -> safe = HA 100
    """

    def test_awning_retracts_to_ha_zero(self):
        assert to_ha_position(HARDWARE_RAIN_SAFE_POSITIONS[AWNING]) == 0

    @pytest.mark.parametrize("hw", [SCREEN, ROLLER, VENETIAN])
    def test_vertical_covers_are_raised_to_ha_open(self, hw):
        # Roller/venetian: documented table decision (rain protection is off by
        # default for these types and cannot be switched on from the stable UI).
        assert to_ha_position(HARDWARE_RAIN_SAFE_POSITIONS[hw]) == 100

    def test_awning_and_screen_do_not_share_a_target(self):
        assert HARDWARE_RAIN_SAFE_POSITIONS[AWNING] != HARDWARE_RAIN_SAFE_POSITIONS[SCREEN]
        assert HARDWARE_SAFE_POSITIONS[AWNING] != HARDWARE_SAFE_POSITIONS[SCREEN]

    def test_generic_never_extends_in_rain(self):
        # GENERIC is what a missing/None hardware type is normalized to, and it
        # may physically be an awning: it must not default to an extended HA 100.
        assert to_ha_position(HARDWARE_RAIN_SAFE_POSITIONS[GENERIC]) == 0

    def test_missing_hardware_type_is_generic(self):
        assert cover_hardware_type_from_str(None) is GENERIC
        assert cover_hardware_type_from_str("") is GENERIC
        assert cover_hardware_type_from_str("not-a-type") is GENERIC

    def test_every_hardware_type_has_a_target_in_both_tables(self):
        assert set(HARDWARE_RAIN_SAFE_POSITIONS) == set(CoverHardwareType)
        assert set(HARDWARE_SAFE_POSITIONS) == set(CoverHardwareType)

    @pytest.mark.parametrize("hw", [h for h in CoverHardwareType if h is not GENERIC])
    def test_rain_and_wind_storm_tables_agree(self, hw):
        assert HARDWARE_RAIN_SAFE_POSITIONS[hw] == HARDWARE_SAFE_POSITIONS[hw]

    def test_wind_storm_targets_in_ha_terms(self):
        assert {hw: to_ha_position(v) for hw, v in HARDWARE_SAFE_POSITIONS.items()} == {
            AWNING: 0, SCREEN: 100, ROLLER: 100, VENETIAN: 100, GENERIC: 100,
        }


# ---------------------------------------------------------------------------
# Real decision + execution path — position semantics (package A)
# ---------------------------------------------------------------------------


class TestRainSafeTargetAtServiceCall:
    def test_default_target_retracts_an_awning(self):
        s = _Scenario(AWNING)  # rain protection on by hardware default
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [0]
        assert s.diag(data).target_position_ha == 0
        assert s.diag(data).rain_safe_active is True

    def test_default_target_raises_an_exterior_screen(self):
        # A vertical cover: HA 100 = raised/rolled up (HA 0 would lower it).
        s = _Scenario(SCREEN)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [100]
        assert s.diag(data).target_position_ha == 100
        assert s.diag(data).rain_safe_active is True

    @pytest.mark.parametrize("hw,expected", [(AWNING, 0), (SCREEN, 100)])
    def test_explicit_rain_protection_enabled_gives_the_same_target(self, hw, expected):
        # The configuration quoted in the field report: protection enabled
        # explicitly, no explicit rain-safe position.
        s = _Scenario(hw, rain_protection_enabled=True, rain_safe_position_ha=None)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [expected]

    def test_extended_awning_is_retracted(self):
        s = _Scenario(AWNING, cover_position=100)   # fully extended when rain starts
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [0]

    def test_retracted_awning_is_never_extended(self):
        s = _Scenario(AWNING, cover_position=0)     # already retracted
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        # Safety commands are not suppressed by the same-position filter (the
        # assumed position may be stale), so the retract may be repeated — but
        # a rain decision can never send anything other than "retracted".
        assert s.position_calls and set(s.position_calls) == {0}

    def test_lowered_exterior_screen_is_raised(self):
        s = _Scenario(SCREEN, cover_position=0)     # lowered (covering the window)
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [100]

    def test_raised_exterior_screen_is_never_lowered(self):
        s = _Scenario(SCREEN, cover_position=100)   # already raised
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls and set(s.position_calls) == {100}

    @pytest.mark.parametrize("hw", [AWNING, SCREEN])
    @pytest.mark.parametrize("explicit", [0, 30, 100])
    def test_explicit_position_is_used_in_ha_semantics(self, hw, explicit):
        s = _Scenario(hw, rain_safe_position_ha=explicit)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [explicit]

    def test_explicit_low_position_is_not_raised_by_the_daytime_minimum(self):
        # Exterior screens carry a daytime minimum-open clamp for normal shading;
        # a configured rain-safe position below it must be honoured, not raised.
        s = _Scenario(SCREEN, rain_safe_position_ha=5)
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [5]

    def test_explicit_low_position_is_not_raised_by_anti_heat_buildup(self):
        # Roller shutters raise a nearly-closed target under strong sun in the
        # solar sector; that protection must not alter a configured rain-safe
        # position either (sun-shower: rain and strong sun at the same time).
        s = _Scenario(ROLLER, rain_protection_enabled=True, rain_safe_position_ha=5)
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [5]

    @pytest.mark.parametrize("hw", [ROLLER, VENETIAN])
    def test_roller_and_venetian_default_to_open_when_rain_is_enabled(self, hw):
        s = _Scenario(hw, rain_protection_enabled=True)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [100]

    @pytest.mark.parametrize("hw", [ROLLER, VENETIAN, GENERIC])
    def test_rain_protection_is_off_by_default_outside_awning_and_screen(self, hw):
        s = _Scenario(hw)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is not ShadingState.RAIN_SAFE

    def test_missing_hardware_type_cannot_extend_a_cover(self):
        # A cover group stored without a hardware type resolves to GENERIC;
        # with rain protection explicitly enabled the fallback must retract.
        s = _Scenario(cover_hardware_type_from_str(None), rain_protection_enabled=True)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [0]

    def test_rain_protection_disabled_for_the_window_is_respected(self):
        s = _Scenario(AWNING, rain_protection_enabled=False)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is not ShadingState.RAIN_SAFE


class TestNightIncident:
    """The reported event happened at 03:24:59 local time, sun below horizon."""

    @pytest.mark.parametrize("start", [0, 40])
    def test_night_rain_never_extends_the_awning(self, start):
        s = _Scenario(AWNING, cover_position=start)
        s.night()
        s.set_rain(True)
        data = s.cycle()
        assert data.window_results["w1"].night_active is True
        assert data.window_results["w1"].lifecycle_state == "night"
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.diag(data).rain_safe_active is True
        assert s.diag(data).target_position_ha == 0
        assert s.position_calls and set(s.position_calls) == {0}


class TestNoRainUnchanged:
    def test_no_rain_enforces_no_rain_target(self):
        s = _Scenario(AWNING)
        s.set_rain(False)
        data = s.cycle()
        assert _state_of(data) is not ShadingState.RAIN_SAFE
        assert s.diag(data).tier_decided_by not in ("RainEvaluator", "RainSafeHold")
        assert s.diag(data).rain_safe_active is False
        assert s.diag(data).is_safety is False

    def test_normal_shading_decision_is_not_altered(self):
        # Same decision as before the change: strong shade from the solar
        # evaluator, dispatched as a normal (non-safety) command.
        s = _Scenario(AWNING)
        data = s.cycle()
        assert _state_of(data) is ShadingState.STRONG_SHADE
        assert s.diag(data).tier_decided_by == "SolarEvaluator"
        assert s.diag(data).is_safety is False
        assert s.position_calls == [10]


class TestRainSafeStaysConsistentAcrossEvaluations:
    def test_repeated_evaluation_keeps_the_same_target(self):
        s = _Scenario(AWNING)
        s.set_rain(True)
        first = s.cycle(0)
        s.set_cover_position(0)          # cover reached the retracted position
        second = s.cycle(5)
        assert _state_of(first) is _state_of(second) is ShadingState.RAIN_SAFE
        assert s.diag(first).target_position_ha == 0
        assert s.diag(second).target_position_ha == 0
        # Wind/storm parity: the safety command may be repeated every cycle,
        # but never with a different (opposite) target.
        assert s.position_calls and set(s.position_calls) == {0}

    def test_dry_cooldown_hold_keeps_the_same_target(self):
        s = _Scenario(AWNING)
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0)
        s.set_rain(False)                # rain stopped; dry cooldown (30 min) running
        held = s.cycle(10)
        assert _state_of(held) is ShadingState.RAIN_SAFE
        assert s.diag(held).tier_decided_by == "RainSafeHold"
        assert s.diag(held).target_position_ha == 0
        assert s.diag(held).rain_safe_active is True
        assert set(s.position_calls) == {0}

    def test_hold_is_released_after_the_dry_cooldown(self):
        s = _Scenario(AWNING)
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0)
        s.set_rain(False)
        assert _state_of(s.cycle(29)) is ShadingState.RAIN_SAFE
        released = s.cycle(31)           # > 30 min dry
        assert _state_of(released) is not ShadingState.RAIN_SAFE
        # (the release cycle itself still reports the state it is leaving)
        after = s.cycle(36)
        assert s.diag(after).rain_safe_active is False
        assert s.diag(after).is_safety is False

    def test_reload_with_rain_still_active_gives_the_same_target(self):
        first = _Scenario(AWNING)
        first.set_rain(True)
        first.cycle()
        reloaded = _Scenario(AWNING)     # fresh coordinator, as after an entry reload
        reloaded.set_rain(True)
        data = reloaded.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert reloaded.position_calls == first.position_calls == [0]


class TestRainSafeWithActiveControl:
    def test_recommendation_is_correct_but_no_command_when_active_control_is_off(self):
        # Active Control off is recommendation-only for every state, safety
        # included (CommandFilter: recommendation_only blocks everything).
        s = _Scenario(AWNING, active_control=False)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.diag(data).target_position_ha == 0
        assert s.diag(data).is_safety is True
        assert s.diag(data).command_blocked_reason == "recommendation_only"
        assert s.hass.services.async_call.await_count == 0

    def test_no_command_even_with_a_manual_override_when_active_control_is_off(self):
        s = _Scenario(AWNING, active_control=False)
        s.cycle(0)
        s.set_cover_position(90)
        s.cycle(5)
        s.set_rain(True)
        data = s.cycle(15)
        assert s.diag(data).target_position_ha == 0
        assert s.hass.services.async_call.await_count == 0


_WIND_MS = 16.0     # >= 14 m/s wind threshold, < 20 m/s storm threshold
_STORM_MS = 25.0    # >= 20 m/s storm threshold

_MATRIX = [
    (AWNING, "rain", 0), (AWNING, "wind", 0), (AWNING, "storm", 0),
    (SCREEN, "rain", 100), (SCREEN, "wind", 100), (SCREEN, "storm", 100),
    (ROLLER, "rain", 100), (ROLLER, "wind", 100), (ROLLER, "storm", 100),
    (VENETIAN, "rain", 100), (VENETIAN, "wind", 100), (VENETIAN, "storm", 100),
]


def _trigger(s: _Scenario, trigger: str) -> None:
    if trigger == "rain":
        s.set_rain(True)
    else:
        s.set_wind(_WIND_MS if trigger == "wind" else _STORM_MS)


def _safety_scenario(hw: CoverHardwareType, trigger: str, **kw) -> _Scenario:
    # Roller/venetian rain protection is off by default and not switchable from
    # the stable UI: enable it explicitly to exercise the documented target.
    if trigger == "rain" and hw in (ROLLER, VENETIAN):
        kw.setdefault("rain_protection_enabled", True)
    s = _Scenario(hw, **kw)
    _trigger(s, trigger)
    return s


class TestWindStormTargets:
    @pytest.mark.parametrize("trigger,state", [
        ("wind", ShadingState.WIND_SAFE), ("storm", ShadingState.STORM_SAFE),
    ])
    @pytest.mark.parametrize("hw,expected", [
        (AWNING, 0), (SCREEN, 100), (ROLLER, 100), (VENETIAN, 100), (GENERIC, 100),
    ])
    def test_targets_follow_the_hardware_table(self, hw, expected, trigger, state):
        s = _Scenario(hw)
        _trigger(s, trigger)
        data = s.cycle()
        assert _state_of(data) is state
        assert s.position_calls == [expected]
        assert to_ha_position(HARDWARE_SAFE_POSITIONS[hw]) == expected
        assert s.diag(data).is_safety is True

    def test_storm_still_outranks_rain(self):
        s = _Scenario(AWNING)
        s.set_wind(_STORM_MS)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.STORM_SAFE


class TestExteriorScreenWindStormFix:
    """Additional safety fix, independent of the rain conversion: an exterior
    screen is a vertical cover and is RAISED (HA 100) in wind/storm; it used to
    be lowered to HA 0, the most exposed position."""

    @pytest.mark.parametrize("trigger", ["wind", "storm"])
    def test_screen_is_raised_not_lowered(self, trigger):
        s = _Scenario(SCREEN, cover_position=40)
        _trigger(s, trigger)
        s.cycle()
        assert s.position_calls == [100]
        assert 0 not in s.position_calls

    @pytest.mark.parametrize("trigger", ["wind", "storm"])
    def test_lowered_screen_is_raised(self, trigger):
        s = _Scenario(SCREEN, cover_position=0)
        _trigger(s, trigger)
        s.cycle()
        assert s.position_calls == [100]

    @pytest.mark.parametrize("trigger", ["wind", "storm"])
    def test_already_raised_screen_gets_no_opposing_command(self, trigger):
        s = _Scenario(SCREEN, cover_position=100)
        _trigger(s, trigger)
        s.cycle()
        assert s.position_calls and set(s.position_calls) == {100}

    @pytest.mark.parametrize("trigger", ["wind", "storm"])
    def test_awning_wind_storm_stays_retracted(self, trigger):
        s = _Scenario(AWNING, cover_position=40)
        _trigger(s, trigger)
        s.cycle()
        assert s.position_calls == [0]

    @pytest.mark.parametrize("trigger", ["rain", "wind", "storm"])
    def test_no_safety_state_ever_lowers_a_screen(self, trigger):
        for start in (0, 40, 100):
            s = _Scenario(SCREEN, cover_position=start)
            _trigger(s, trigger)
            s.cycle(0)
            s.set_cover_position(100)
            s.cycle(5)
            assert s.position_calls and set(s.position_calls) == {100}, (trigger, start)


class TestSafetyTargetMatrix:
    """Rain / wind / storm x awning / screen / roller / venetian."""

    @pytest.mark.parametrize("hw,trigger,expected", _MATRIX)
    def test_documented_target(self, hw, trigger, expected):
        s = _safety_scenario(hw, trigger)
        data = s.cycle()
        assert s.diag(data).is_safety is True
        assert s.diag(data).target_position_ha == expected
        assert s.position_calls == [expected]

    @pytest.mark.parametrize("hw,trigger,expected", _MATRIX)
    def test_already_safe_position_gets_no_unsafe_counter_command(self, hw, trigger, expected):
        s = _safety_scenario(hw, trigger, cover_position=expected)
        s.cycle(0)
        s.cycle(5)
        assert s.position_calls and set(s.position_calls) == {expected}

    @pytest.mark.parametrize("hw,trigger,expected", _MATRIX)
    def test_stale_assumed_position_cannot_block_the_safety_command(self, hw, trigger, expected):
        # RF-style cover without position feedback: SmartShading assumes "already
        # safe" but the cover was moved with the remote control.
        s = _safety_scenario(hw, trigger)
        cap = _capability(s.cover)
        cap.has_reliable_position_feedback = False
        cap.assumed_state = True
        s.coord._cover_capabilities[s.cover] = cap
        s.hass.states.set(s.cover, "open", supported_features=15)     # no current_position
        s.coord.assumed_state_manager.update(
            s.cover, 100 - expected, commanded_at=_NOW - timedelta(hours=1),
            has_reliable_position_feedback=False)
        data = s.cycle()
        assert s.diag(data).command_blocked_reason is None
        assert s.position_calls == [expected]

    @pytest.mark.parametrize("hw,trigger,expected", _MATRIX)
    def test_position_clamps_do_not_change_the_safety_target(self, hw, trigger, expected):
        s = _safety_scenario(hw, trigger)
        data = s.cycle()
        d = s.diag(data)
        assert d.daytime_min_open_applied is False
        assert d.anti_heat_buildup_applied is False
        assert d.target_position_ha == expected

    @pytest.mark.parametrize("hw", [AWNING, SCREEN, ROLLER, VENETIAN])
    def test_rain_wind_and_storm_agree_per_hardware(self, hw):
        results = {}
        for trigger in ("rain", "wind", "storm"):
            s = _safety_scenario(hw, trigger)
            s.cycle()
            results[trigger] = s.position_calls
        assert results["rain"] == results["wind"] == results["storm"]


class TestInvertPosition:
    """With invert_position the cover's integration already inverts the numbering,
    so the HA value equals the internal value (no arithmetic conversion).  Rain,
    wind and storm must stay consistent and must not be converted twice."""

    @pytest.mark.parametrize("hw,trigger,expected", _MATRIX)
    def test_inverted_cover_gets_the_internal_value_without_double_conversion(
            self, hw, trigger, expected):
        s = _safety_scenario(hw, trigger)
        s.set_invert(True)
        s.cycle()
        assert s.position_calls == [100 - expected]

    @pytest.mark.parametrize("hw", [AWNING, SCREEN, ROLLER, VENETIAN])
    @pytest.mark.parametrize("invert", [False, True])
    def test_rain_and_wind_storm_agree(self, hw, invert):
        results = {}
        for trigger in ("rain", "wind", "storm"):
            s = _safety_scenario(hw, trigger)
            s.set_invert(invert)
            s.cycle()
            results[trigger] = s.position_calls
        assert results["rain"] == results["wind"] == results["storm"]


# ---------------------------------------------------------------------------
# Package B1 — RAIN_SAFE gets the Tier-1 dispatch treatment
# ---------------------------------------------------------------------------


class TestTier1DispatchParity:
    def test_rain_is_flagged_as_safety(self):
        s = _Scenario(AWNING)
        s.set_rain(True)
        data = s.cycle()
        assert s.diag(data).is_safety is True

    def test_startup_grace_does_not_delay_rain_safety(self):
        s = _Scenario(AWNING, cover_position=100)
        s.coord._startup_cycles_remaining = 1        # first cycle after a restart
        s.set_rain(True)
        data = s.cycle(0)
        assert s.diag(data).dispatch_suppressed_reason is None
        assert s.position_calls == [0]

    def test_startup_grace_still_delays_normal_shading(self):
        s = _Scenario(AWNING)
        s.coord._startup_cycles_remaining = 1
        data = s.cycle(0)
        assert s.diag(data).dispatch_suppressed_reason == "startup_grace_active"
        assert s.position_calls == []

    def test_state_guard_interval_does_not_block_rain_safety(self):
        s = _Scenario(AWNING, cover_position=40)
        s.cycle(0)                                    # normal command -> action interval starts
        shading_calls = list(s.position_calls)
        assert shading_calls
        s.set_cover_position(shading_calls[-1])
        s.set_rain(True)
        data = s.cycle(1)                             # < 3 min later
        assert s.diag(data).command_blocked_reason is None
        assert s.position_calls == [*shading_calls, 0]

    def test_state_guard_interval_still_blocks_normal_shading(self):
        # Control for the test above: a normal (non-safety) re-target within the
        # action interval is still held back by the StateGuard.
        s = _Scenario(AWNING, cover_position=40)
        s.cycle(0)
        shading_calls = list(s.position_calls)
        s.set_cover_position(shading_calls[-1])
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=12.0)
        data = s.cycle(1)
        assert s.diag(data).command_blocked_reason == "guard_action_interval"
        assert s.position_calls == shading_calls

    def test_same_position_filter_does_not_suppress_a_stale_assumed_position(self):
        # RF-style cover without position feedback: SmartShading assumes
        # "retracted" but the awning was extended with the remote control.
        s = _Scenario(AWNING, cover_position=0)
        cap = _capability()
        cap.has_reliable_position_feedback = False
        cap.assumed_state = True
        s.coord._cover_capabilities[_COVER] = cap
        s.hass.states.set(_COVER, "open", supported_features=15)   # no current_position
        s.coord.assumed_state_manager.update(
            _COVER, 100, commanded_at=_NOW - timedelta(hours=1),
            has_reliable_position_feedback=False)
        s.set_rain(True)
        data = s.cycle(0)
        assert s.diag(data).command_blocked_reason is None
        assert s.position_calls == [0]

    def test_rain_and_storm_are_treated_identically_by_the_command_filter(self):
        rain = _Scenario(AWNING, cover_position=0)
        rain.set_rain(True)
        rd = rain.diag(rain.cycle())
        storm = _Scenario(AWNING, cover_position=0)
        storm.set_wind(40.0)
        sd = storm.diag(storm.cycle())
        for attr in ("is_safety", "command_allowed", "command_blocked_reason",
                     "service_call_sent", "dispatch_suppressed_reason",
                     "target_position_ha"):
            assert getattr(rd, attr) == getattr(sd, attr), attr


# ---------------------------------------------------------------------------
# Package B2 — Rain-Safety overrules a manual override like wind/storm
# ---------------------------------------------------------------------------


class TestManualOverridePreemption:
    def test_rain_overrules_a_daytime_manual_override(self):
        s = _Scenario(AWNING, cover_position=40)
        _establish_manual_override(s, user_position=90)   # user extended the awning
        calls_before = len(s.position_calls)
        s.set_rain(True)
        data = s.cycle(15)
        d = s.diag(data)
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert d.manual_override_active is False
        assert d.manual_override_release_reason == "safety"
        assert d.command_blocked_reason is None
        assert s.position_calls[calls_before:] == [0]

    def test_rain_overrules_a_night_manual_override(self):
        s = _Scenario(AWNING, cover_position=40)
        s.night()
        s.cycle(0)                          # night command
        s.set_cover_position(60)            # user moves the cover during the night
        s.cycle(5)
        data = s.cycle(10)
        assert s.diag(data).manual_override_active
        assert s.diag(data).manual_override_scope == "night"
        calls_before = len(s.position_calls)
        s.set_rain(True)
        data = s.cycle(15)
        d = s.diag(data)
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert d.manual_override_active is False
        assert d.manual_override_release_reason == "safety"
        assert s.position_calls[calls_before:] == [0]

    def test_override_does_not_come_back_after_the_rain(self):
        s = _Scenario(AWNING, cover_position=40)
        _establish_manual_override(s)
        s.set_rain(True)
        s.cycle(15)
        s.set_cover_position(0)             # cover followed the rain command
        s.set_rain(False)
        for minutes in (20, 25, 40, 45):
            data = s.cycle(minutes)
            assert s.diag(data).manual_override_active is False, minutes

    def test_manual_move_during_rain_safety_is_not_registered_as_override(self):
        # Same as wind/storm: while the safety state is active no override
        # detection runs, so the next cycle simply retracts again.
        s = _Scenario(AWNING, cover_position=40)
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(90)            # user extends it during the rain
        data = s.cycle(5)
        assert s.diag(data).manual_override_active is False
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls[-1] == 0

    def test_override_handling_is_identical_for_rain_and_storm(self):
        rain = _Scenario(AWNING, cover_position=40)
        _establish_manual_override(rain)
        rain.set_rain(True)
        rd = rain.diag(rain.cycle(15))
        storm = _Scenario(AWNING, cover_position=40)
        _establish_manual_override(storm)
        storm.set_wind(40.0)
        sd = storm.diag(storm.cycle(15))
        for attr in ("manual_override_active", "manual_override_release_reason",
                     "command_blocked_reason", "service_call_sent", "is_safety"):
            assert getattr(rd, attr) == getattr(sd, attr), attr


# ---------------------------------------------------------------------------
# Preemption: running / waiting dispatch, stale generation, covers and zones
# ---------------------------------------------------------------------------


class _GenerationBumpingSerial(GlobalSerialDispatch):
    """Simulates a presence/contact/lifecycle event arriving while the first
    queued intent waits for its dispatch slot (bumps the coordinator's
    dispatch generation once)."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.coordinator = None
        self._armed = True

    def time_until_next_allowed(self, *args, **kwargs):
        if self._armed and self.coordinator is not None:
            self._armed = False
            self.coordinator._dispatch_generation += 1
        return super().time_until_next_allowed(*args, **kwargs)


class TestPreemptionAndStaleGenerations:
    def test_cover_that_is_still_moving_receives_the_rain_command(self):
        s = _Scenario(AWNING, cover_position=55)
        s.set_cover_position(55, state="opening")        # moving out right now
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [0]

    def test_rain_command_waits_for_its_dispatch_slot_and_is_then_sent(self):
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=150))
        s = _Scenario(AWNING, serial=serial)
        serial.record_dispatch(_NOW)                      # another zone just dispatched
        s.set_rain(True)
        data = s.cycle()
        assert s.diag(data).dispatch_throttled is True
        assert s.position_calls == [0]

    def test_stale_generation_cancels_normal_intents_but_not_rain_safety(self):
        serial = _GenerationBumpingSerial(min_interval=timedelta(milliseconds=1))
        s = _Scenario(AWNING, serial=serial,
                      extra=[_Win("w2", ROLLER, ["cover.roller"])],
                      covers=["cover.awning"])
        serial.coordinator = s.coord
        s.set_rain(True)
        data = s.cycle(0)
        # Rain intent (safety) is dispatched first and is exempt from the stale
        # check; the roller's normal shading intent is cancelled (old plan).
        assert s.calls_for("cover.awning") == [0]
        assert s.calls_for("cover.roller") == []
        assert s.diag(data, "w2").service_call_sent is False
        # The cancelled plan is not executed later; the next cycle plans anew
        # (restored hotfix assertion: the roller is shaded once, not starved).
        s.set_cover_position(0, cover="cover.awning")
        s.cycle(5)
        assert s.calls_for("cover.roller") == [10]
        assert set(s.calls_for("cover.awning")) == {0}

    def test_every_cover_of_a_group_is_retracted(self):
        covers = ["cover.awning_left", "cover.awning_right"]
        s = _Scenario(AWNING, covers=covers)
        s.set_rain(True)
        s.cycle()
        assert s.calls_for("cover.awning_left") == [0]
        assert s.calls_for("cover.awning_right") == [0]



# ---------------------------------------------------------------------------
# Rain-sensor state listener
# ---------------------------------------------------------------------------


class _FakeBus:
    """Stand-in for async_track_state_change_event with real subscribe /
    unsubscribe semantics, so tests can count active listeners and prove that
    nothing is called after unload."""

    def __init__(self) -> None:
        self.subs: dict[str, list] = {}
        self.registered = 0

    def track(self, hass, entity_id, action):
        entity_ids = [entity_id] if isinstance(entity_id, str) else list(entity_id)
        for eid in entity_ids:
            self.subs.setdefault(eid, []).append(action)
            self.registered += 1

        def _unsub():
            for eid in entity_ids:
                lst = self.subs.get(eid, [])
                if action in lst:
                    lst.remove(action)

        return _unsub

    def active(self, entity_id: str) -> int:
        return len(self.subs.get(entity_id, []))

    def fire(self, entity_id: str, old, new) -> None:
        event = SimpleNamespace(
            data={"entity_id": entity_id, "old_state": old, "new_state": new})
        for callback in list(self.subs.get(entity_id, [])):
            callback(event)


def _rain_refreshes(s) -> int:
    """Refreshes the rain listener requested: debounced plus immediate ones."""
    return s.coord.async_request_refresh.call_count + s.coord.async_refresh.call_count


def _attach_rain_listener(s: _Scenario, bus: _FakeBus) -> _Scenario:
    s.coord.async_request_refresh = MagicMock(return_value=None)
    s.coord.async_refresh = MagicMock(return_value=None)
    s.entry = _make_entry()
    with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
        s.coord.async_setup_rain_listener(s.entry)
    return s


def _change_rain(s: _Scenario, bus: _FakeBus, new_raw: str | None) -> None:
    """The rain entity changes to ``new_raw`` (None = entity removed)."""
    old = s.hass.states.get(s.rain_entity)
    if new_raw is None:
        s.hass.states._d.pop(s.rain_entity, None)
    else:
        s.hass.states.set(s.rain_entity, new_raw)
    bus.fire(s.rain_entity, old, s.hass.states.get(s.rain_entity))


def _listener_scenario(hw=AWNING, *, rain_entity=_RAIN, **kw):
    bus = _FakeBus()
    s = _Scenario(hw, rain_entity=rain_entity, **kw)
    _attach_rain_listener(s, bus)
    return s, bus


class TestRainSensorListener:
    def test_dry_to_raining_bumps_the_generation_and_requests_a_refresh(self):
        s, bus = _listener_scenario()
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "on")
        assert s.coord._dispatch_generation == gen + 1
        assert _rain_refreshes(s) == 1

    def test_raining_to_dry_requests_a_refresh_without_a_generation_bump(self):
        s, bus = _listener_scenario()
        s.set_rain(True)
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "off")
        assert _rain_refreshes(s) == 1
        assert s.coord._dispatch_generation == gen       # old plan stays valid

    def test_raining_to_dry_starts_the_hold_and_dry_cooldown(self):
        s, bus = _listener_scenario()
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0)
        _change_rain(s, bus, "off")                       # event -> prompt re-evaluation
        data = s.cycle(1)                                 # what the debounced refresh runs
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.diag(data).tier_decided_by == "RainSafeHold"
        assert _state_of(s.cycle(25)) is ShadingState.RAIN_SAFE      # still inside the cooldown
        assert _state_of(s.cycle(32)) is not ShadingState.RAIN_SAFE  # released afterwards

    def test_numeric_changes_inside_the_same_status_do_nothing(self):
        s, bus = _listener_scenario(rain_entity="sensor.rain_rate")
        s.set_rain(True)                                  # 1.5 mm/h
        gen = s.coord._dispatch_generation
        for raw in ("0.2", "0.5", "3.4", "12.0", "0.01"):
            _change_rain(s, bus, raw)
        assert _rain_refreshes(s) == 0
        assert s.coord._dispatch_generation == gen

    def test_numeric_status_changes_are_detected(self):
        s, bus = _listener_scenario(rain_entity="sensor.rain_rate")
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "0.3")                       # 0.0 -> raining
        assert (_rain_refreshes(s), s.coord._dispatch_generation) == (1, gen + 1)
        _change_rain(s, bus, "0.0")                       # raining -> dry
        assert (_rain_refreshes(s), s.coord._dispatch_generation) == (2, gen + 1)

    @pytest.mark.parametrize("raw", ["unavailable", "unknown"])
    def test_unavailable_or_unknown_to_raining_reacts(self, raw):
        s, bus = _listener_scenario()
        s.hass.states.set(_RAIN, raw)
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "on")
        assert (_rain_refreshes(s), s.coord._dispatch_generation) == (1, gen + 1)

    def test_raining_to_unavailable_reevaluates_without_a_bump(self):
        s, bus = _listener_scenario()
        s.set_rain(True)
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "unavailable")
        assert _rain_refreshes(s) == 1
        assert s.coord._dispatch_generation == gen

    def test_dry_and_unavailable_flapping_is_ignored(self):
        # Neither status triggers the evaluator: nothing to re-evaluate.
        s, bus = _listener_scenario()
        for raw in ("unavailable", "off", "unknown", "off", "unavailable"):
            _change_rain(s, bus, raw)
        assert _rain_refreshes(s) == 0

    def test_invalid_values_are_treated_conservatively(self):
        s, bus = _listener_scenario()
        _change_rain(s, bus, "garbage")                   # dry -> unknown: ignored
        assert _rain_refreshes(s) == 0
        _change_rain(s, bus, "on")                        # unknown -> raining: reacts
        assert _rain_refreshes(s) == 1

    def test_entity_added_or_removed(self):
        s, bus = _listener_scenario()
        s.hass.states._d.pop(_RAIN, None)
        _change_rain(s, bus, "on")                        # appears already raining
        assert _rain_refreshes(s) == 1
        _change_rain(s, bus, None)                        # removed while raining
        assert _rain_refreshes(s) == 2

    def test_no_listener_without_a_configured_rain_entity(self):
        s = _Scenario(AWNING)
        s.coord._rain_sensor_id = None
        bus = _FakeBus()
        _attach_rain_listener(s, bus)
        assert bus.registered == 0

    def test_listener_subscribes_only_to_the_configured_rain_entity(self):
        s, bus = _listener_scenario()
        assert list(bus.subs) == [_RAIN]
        assert bus.registered == 1

    # -- setup / reload / unload --------------------------------------------------
    def test_setup_with_rain_already_active_is_covered_by_the_first_cycle(self):
        s = _Scenario(AWNING)
        s.set_rain(True)
        data = s.cycle()                                  # the first refresh of the setup
        assert s.position_calls == [0] and _state_of(data) is ShadingState.RAIN_SAFE
        bus = _FakeBus()
        gen = s.coord._dispatch_generation
        _attach_rain_listener(s, bus)
        assert _rain_refreshes(s) == 0     # nothing missed
        assert s.coord._dispatch_generation == gen

    def test_rain_that_starts_between_the_first_refresh_and_the_listener_is_caught(self):
        s = _Scenario(AWNING)
        s.cycle()                                         # first refresh: dry
        s.set_rain(True)                                  # rain starts before registration
        bus = _FakeBus()
        gen = s.coord._dispatch_generation
        _attach_rain_listener(s, bus)
        assert _rain_refreshes(s) == 1
        assert s.coord._dispatch_generation == gen + 1

    def test_repeated_setup_keeps_exactly_one_subscription(self):
        s, bus = _listener_scenario()
        with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
            s.coord.async_setup_rain_listener(s.entry)
        assert bus.registered == 2 and bus.active(_RAIN) == 1
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "on")
        assert s.coord._dispatch_generation == gen + 1      # one reaction, not two

    def test_reload_with_a_new_coordinator_leaves_exactly_one_listener(self):
        bus = _FakeBus()
        hass = _make_hass()
        old = _attach_rain_listener(_Scenario(AWNING, hass=hass), bus)
        old.coord.async_teardown_rain_listener()            # entry unload
        new = _attach_rain_listener(_Scenario(AWNING, hass=hass), bus)   # entry setup
        assert bus.active(_RAIN) == 1
        old_gen, new_gen = old.coord._dispatch_generation, new.coord._dispatch_generation
        _change_rain(new, bus, "on")
        assert old.coord._dispatch_generation == old_gen
        assert new.coord._dispatch_generation == new_gen + 1

    def test_unload_removes_the_listener_and_is_idempotent(self):
        s, bus = _listener_scenario()
        s.entry.async_on_unload.assert_called_once()
        assert bus.active(_RAIN) == 1
        s.coord.async_teardown_rain_listener()
        s.coord.async_teardown_rain_listener()
        assert bus.active(_RAIN) == 0

    def test_no_callback_and_no_service_call_after_unload(self):
        s, bus = _listener_scenario()
        s.coord.async_teardown_rain_listener()
        gen = s.coord._dispatch_generation
        _change_rain(s, bus, "on")
        assert s.coord._dispatch_generation == gen
        assert _rain_refreshes(s) == 0
        assert s.hass.services.async_call.await_count == 0

    # -- production-faithful plan invalidation ------------------------------------
    def _hazard_scenario(self, *, with_event: bool):
        """Zone with a normal plan that would EXTEND the awning (shade = HA 100)
        and queued behind another zone's command; rain starts while it waits."""
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=600))
        s = _Scenario(AWNING, hass=hass, serial=serial, cover_position=0,
                      window_id="x1", zone_id="zx", covers=["cover.x1"])
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
        bus = _FakeBus()
        _attach_rain_listener(s, bus)

        async def main():
            with s._clock(0):
                await serial.lock.acquire()                # another zone is dispatching
                old_plan = asyncio.ensure_future(s.coord._async_update_data())
                await asyncio.sleep(0.05)                  # old plan waits for its slot
                if with_event:
                    _change_rain(s, bus, "on")             # rain event -> listener
                else:
                    s.set_rain(True)                       # rain only visible on the next poll
                serial.lock.release()
                await old_plan
                # HA runs refreshes of one coordinator serially: the next cycle
                # (event-requested or periodic) starts after the old one.
                await s.coord._async_update_data()

        asyncio.run(main())
        return s

    def test_old_unsent_normal_plan_of_the_zone_is_discarded_after_the_rain_event(self):
        s = self._hazard_scenario(with_event=True)
        assert s.position_calls == [0]                      # never extended, then retracted

    def test_without_the_event_the_old_plan_still_extends_the_cover(self):
        # Documents the limitation the listener removes: only an event can
        # invalidate a plan that was computed before the rain was visible.
        s = self._hazard_scenario(with_event=False)
        assert s.position_calls == [100, 0]

    def test_all_windows_of_the_zone_drop_their_old_plan(self):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=500))
        s = _Scenario(AWNING, hass=hass, serial=serial, cover_position=40,
                      window_id="x1", zone_id="zx", covers=["cover.x1"],
                      extra=[_Win("x2", SCREEN, ["cover.x2"], cover_position=40),
                             _Win("x3", ROLLER, ["cover.x3"], cover_position=40)])
        bus = _FakeBus()
        _attach_rain_listener(s, bus)

        async def main():
            with s._clock(0):
                await serial.lock.acquire()                # another zone is dispatching
                old_plan = asyncio.ensure_future(s.coord._async_update_data())
                await asyncio.sleep(0.05)
                _change_rain(s, bus, "on")
                serial.lock.release()
                await old_plan
                await s.coord._async_update_data()

        asyncio.run(main())
        assert s.calls_for("cover.x1") == [0]               # awning retracted, no old command
        assert s.calls_for("cover.x2") == [100]             # screen raised, never lowered to 10
        # Not rain-protected: the old plan was discarded and never sent, and the
        # fresh cycle that follows (rain still active) shades it once -- an
        # unrelated safety protection must not starve normal control (STABLE-B1).
        assert s.calls_for("cover.x3") == [10]

    @pytest.mark.parametrize("zones", [2, 3])
    def test_every_zone_invalidates_its_own_plan(self, zones):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=400))
        bus = _FakeBus()
        scenarios = []
        for i in range(zones):
            tag = "abc"[i]
            z = _Scenario(AWNING, hass=hass, serial=serial, cover_position=0,
                          window_id=f"{tag}1", zone_id=f"z{tag}", covers=[f"cover.{tag}1"])
            z.coord.shade_position_defaults = ShadePositionDefaults(
                light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
            _attach_rain_listener(z, bus)
            scenarios.append(z)
        gens: list[int] = []
        after_event: list[int] = []

        async def main():
            with scenarios[0]._clock(0):
                await serial.lock.acquire()                  # another zone is dispatching
                old_plans = [asyncio.ensure_future(z.coord._async_update_data())
                             for z in scenarios]
                await asyncio.sleep(0.05)
                gens.extend(z.coord._dispatch_generation for z in scenarios)
                _change_rain(scenarios[0], bus, "on")        # one shared rain entity
                after_event.extend(z.coord._dispatch_generation for z in scenarios)
                serial.lock.release()
                await asyncio.gather(*old_plans)
                for z in scenarios:                          # each zone's next cycle
                    await z.coord._async_update_data()

        asyncio.run(main())
        for z, gen, after in zip(scenarios, gens, after_event):
            assert after == gen + 1                          # exactly one bump per zone
            assert _rain_refreshes(z) == 1
        for tag in "abc"[:zones]:
            assert hass_calls(scenarios[0], f"cover.{tag}1") == [0], tag

    def test_rain_start_signals_a_running_comfort_dispatch(self):
        s, bus = _listener_scenario()
        cancellation = asyncio.Event()
        s.coord._active_dispatch_cancellation = cancellation
        _change_rain(s, bus, "on")
        assert cancellation.is_set()

    def test_rain_end_does_not_signal_a_running_comfort_dispatch(self):
        s, bus = _listener_scenario()
        s.set_rain(True)
        cancellation = asyncio.Event()
        s.coord._active_dispatch_cancellation = cancellation
        _change_rain(s, bus, "off")
        assert not cancellation.is_set()

    def test_refresh_is_a_tracked_background_task_of_the_entry(self):
        s, bus = _listener_scenario()
        _change_rain(s, bus, "on")
        assert s.entry.async_create_background_task.call_count == 1
        assert s.entry.async_create_background_task.call_args.args[2] == "smartshading_rain_refresh"

    def test_no_refresh_is_scheduled_once_the_coordinator_is_unloading(self):
        s, bus = _listener_scenario()
        s.coord.async_request_refresh = MagicMock(return_value=MagicMock())
        s.coord._unloading = True
        _change_rain(s, bus, "on")
        assert s.entry.async_create_background_task.call_count == 0

    # -- interplay with the other gates ---------------------------------------------
    def test_active_control_off_reacts_but_sends_nothing(self):
        s, bus = _listener_scenario(active_control=False)
        _change_rain(s, bus, "on")
        assert _rain_refreshes(s) == 1
        data = s.cycle()
        assert s.diag(data).target_position_ha == 0
        assert s.hass.services.async_call.await_count == 0

    def test_event_during_a_manual_override(self):
        s, bus = _listener_scenario(cover_position=40)
        _establish_manual_override(s)
        n = len(s.position_calls)
        _change_rain(s, bus, "on")
        data = s.cycle(15)
        assert s.diag(data).manual_override_active is False
        assert s.position_calls[n:] == [0]

    def test_event_during_the_startup_grace(self):
        s, bus = _listener_scenario(cover_position=100)
        s.coord._startup_cycles_remaining = 1
        _change_rain(s, bus, "on")
        data = s.cycle()
        assert s.diag(data).dispatch_suppressed_reason is None
        assert s.position_calls == [0]

    def test_event_inside_the_state_guard_interval(self):
        s, bus = _listener_scenario(cover_position=40)
        s.cycle(0)                                          # normal command -> interval starts
        s.set_cover_position(s.position_calls[-1])
        n = len(s.position_calls)
        _change_rain(s, bus, "on")
        data = s.cycle(1)
        assert s.diag(data).command_blocked_reason is None
        assert s.position_calls[n:] == [0]


def hass_calls(s: _Scenario, cover: str) -> list[int]:
    return s.calls_for(cover)


# ---------------------------------------------------------------------------
# Global dispatch queue: plain FIFO, no global preemption
# ---------------------------------------------------------------------------


class TestGlobalDispatchQueue:
    def test_rain_command_waits_fifo_behind_intents_other_zones_already_queued(self):
        # The rain listener invalidates the old plan of ITS OWN coordinator only.
        # Normal travel is worked off zone by zone (one package per zone, FIFO):
        # zone A's items run contiguously, then zone B's -- the zones no longer
        # take their dispatch slots alternately.  "x1" is sent once and after the
        # normal items that were already admitted.
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=500))
        zone_a = _Scenario(ROLLER, hass=hass, serial=serial, window_id="a1", zone_id="za",
                           covers=["cover.a1"], extra=[_Win("a2", ROLLER, ["cover.a2"])])
        zone_b = _Scenario(ROLLER, hass=hass, serial=serial, window_id="b1", zone_id="zb",
                           covers=["cover.b1"], extra=[_Win("b2", ROLLER, ["cover.b2"])])
        zone_x = _Scenario(AWNING, hass=hass, serial=serial, window_id="x1", zone_id="zx",
                           covers=["cover.x1"])
        order: list[str] = []

        async def record(domain, service, data, *a, **k):
            order.append(data["entity_id"].replace("cover.", ""))

        hass.services.async_call = AsyncMock(side_effect=record)

        async def main():
            with zone_a._clock(0):
                task_a = asyncio.ensure_future(zone_a.coord._async_update_data())
                task_b = asyncio.ensure_future(zone_b.coord._async_update_data())
                await asyncio.sleep(0.05)
                zone_a.set_rain(True)                         # rain reported while A/B are queued
                task_x = asyncio.ensure_future(zone_x.coord._async_update_data())
                await asyncio.gather(task_a, task_b, task_x)

        asyncio.run(main())
        assert order == ["a1", "a2", "b1", "b2", "x1"]
        assert order.index("x1") > order.index("b1")           # waited behind queued intents
        assert order.count("x1") == 1                          # and was sent exactly once

    def test_wind_storm_have_the_same_queue_behaviour(self):
        results = {}
        for trigger in ("rain", "storm"):
            hass = _make_hass()
            serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=400))
            zone_a = _Scenario(ROLLER, hass=hass, serial=serial, window_id="a1", zone_id="za",
                               covers=["cover.a1"], extra=[_Win("a2", ROLLER, ["cover.a2"])])
            zone_x = _Scenario(AWNING, hass=hass, serial=serial, window_id="x1", zone_id="zx",
                               covers=["cover.x1"])
            order: list[str] = []

            async def record(domain, service, data, *a, _o=order, **k):
                _o.append(data["entity_id"].replace("cover.", ""))

            hass.services.async_call = AsyncMock(side_effect=record)

            async def main():
                with zone_a._clock(0):
                    task_a = asyncio.ensure_future(zone_a.coord._async_update_data())
                    await asyncio.sleep(0.05)
                    _trigger(zone_a, trigger)
                    task_x = asyncio.ensure_future(zone_x.coord._async_update_data())
                    await asyncio.gather(task_a, task_x)

            asyncio.run(main())
            results[trigger] = order
        assert results["rain"] == results["storm"]


# ---------------------------------------------------------------------------
# Audit guards: no stray storm/wind-only safety checks
# ---------------------------------------------------------------------------


class TestSafetyGateAudit:
    def test_tier1_set_matches_the_priority_table(self):
        tier1 = {s for s, rank in STATE_PRIORITY.items() if rank <= 3}
        assert tier1 == set(SAFETY_SHADING_STATES) == {
            ShadingState.STORM_SAFE, ShadingState.WIND_SAFE, ShadingState.RAIN_SAFE,
        }

    @pytest.mark.parametrize("state", _TIER1_STATES)
    def test_state_guard_never_throttles_a_tier1_command(self, state):
        guard = StateGuard()
        now = _NOW
        guard.record_action_sent("w1", now)
        assert guard.can_send_action("w1", state, now + timedelta(seconds=5)) is True

    def test_state_guard_still_throttles_normal_commands(self):
        guard = StateGuard()
        guard.record_action_sent("w1", _NOW)
        assert guard.can_send_action(
            "w1", ShadingState.STRONG_SHADE, _NOW + timedelta(seconds=5)) is False

    @pytest.mark.parametrize("state", _TIER1_STATES)
    def test_leaving_a_tier1_state_is_not_delayed(self, state):
        assert bypasses_guard(state, ShadingState.OPEN) is True

    def test_rain_moves_are_classified_as_safety_movements(self):
        classify = _coord_mod.SmartShadingCoordinator._classify_movement_cause
        for state in _TIER1_STATES:
            assert classify(state) == _coord_mod.MOVE_CAUSE_SAFETY

    def test_only_the_intended_storm_wind_only_checks_remain(self):
        # Any tuple/set/list literal that names STORM_SAFE and WIND_SAFE but not
        # RAIN_SAFE is a place that would treat rain differently from the other
        # Tier-1 states.  Only two such checks are specific to storm/wind on
        # purpose (comments and docstrings are ignored by the AST walk).
        import ast

        root = Path(_coord_mod.__file__).parent
        found = []
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            for node in ast.walk(ast.parse(text)):
                if not isinstance(node, (ast.Tuple, ast.Set, ast.List)):
                    continue
                names = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
                names |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                if {"STORM_SAFE", "WIND_SAFE"} <= names and "RAIN_SAFE" not in names:
                    found.append((path.relative_to(root).as_posix(),
                                  lines[node.lineno - 1].strip()))
        allowed = [
            # hardware-aware wind/storm position correction (own block for rain)
            ("coordinator.py",
             "if tier_decision.shading_state in (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE):"),
            # rain hold must not override a storm/wind decision (lower priority)
            ("coordinator.py",
             "and tier_decision.shading_state not in (ShadingState.STORM_SAFE, ShadingState.WIND_SAFE)"),
        ]
        assert sorted(found) == sorted(allowed), found


# ---------------------------------------------------------------------------
# Position clamps must not alter a rain-safe (Tier-1 safety) target
# ---------------------------------------------------------------------------


class TestClampsExemptTier1States:
    @pytest.mark.parametrize("state", _TIER1_STATES)
    def test_daytime_minimum_open_does_not_raise_a_safety_target(self, state):
        target, applied, original = apply_daytime_min_open(
            target_position_ha=0, daytime_min_ha=10, new_state=state,
        )
        assert (target, applied, original) == (0, False, None)

    def test_daytime_minimum_open_still_applies_to_normal_shading(self):
        target, applied, _ = apply_daytime_min_open(
            target_position_ha=0, daytime_min_ha=10, new_state=ShadingState.STRONG_SHADE,
        )
        assert (target, applied) == (10, True)

    @pytest.mark.parametrize("state", _TIER1_STATES)
    def test_anti_heat_buildup_does_not_raise_a_safety_target(self, state):
        target, applied, original = apply_anti_heat_buildup(
            target_position_ha=5, ahb_position_ha=10, enabled=True,
            hardware_type=ROLLER, new_state=state,
            in_solar_sector=True, effective_exposure_wm2=600.0,
            allow_during_absence=False,
        )
        assert (target, applied, original) == (5, False, None)

    def test_anti_heat_buildup_still_applies_to_normal_shading(self):
        target, applied, _ = apply_anti_heat_buildup(
            target_position_ha=5, ahb_position_ha=10, enabled=True,
            hardware_type=ROLLER, new_state=ShadingState.STRONG_SHADE,
            in_solar_sector=True, effective_exposure_wm2=600.0,
            allow_during_absence=False,
        )
        assert (target, applied) == (10, True)


# ---------------------------------------------------------------------------
# RainEvaluator fallback when no safe position was resolved
# ---------------------------------------------------------------------------


class TestRainEvaluatorFallback:
    def test_unresolved_safe_position_falls_back_to_retracted(self):
        wdi = build_window_decision_input(
            window=WindowConfig(
                id="w1", name="w1", zone_id="z1", azimuth=180.0, floor_level=0,
                cover_group_id="cg1",
            ),
            zone=ZoneConfig(id="z1", name="z1"),
            global_defaults=GlobalDefaults(),
            shade_position_defaults=ShadePositionDefaults(),
            lifecycle_config=NightDayLifecycleConfig(id="default"),
            lifecycle_state=LifecycleState.DAY,
            absence_active=False,
            current_shading_state=ShadingState.OPEN,
            outdoor_temp_c=None,
            indoor_temp_c=None,
            exposure=None,
            is_in_solar_sector=False,
            rain_status=RainStatus.RAINING,
            rain_protection_enabled=True,
            rain_safe_position=None,
            rain_release_delay_min=30,
        )
        decision = RainEvaluator().evaluate(wdi)
        assert decision is not None
        assert to_ha_position(decision.target_position) == 0


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def _coordinator_like(groups: dict[str, CoverHardwareType | None], windows: dict[str, str]):
    return SimpleNamespace(
        cover_groups={gid: SimpleNamespace(hardware_type=hw) for gid, hw in groups.items()},
        windows={wid: SimpleNamespace(cover_group_id=gid) for wid, gid in windows.items()},
    )


class TestSupportExportHardwareType:
    @pytest.mark.parametrize("hw", list(CoverHardwareType))
    def test_hardware_type_comes_from_the_cover_group(self, hw):
        c = _coordinator_like({"cg": hw}, {"w": "cg"})
        assert _hardware_type_name(c, c.windows["w"]) == hw.name

    def test_each_window_maps_to_its_own_group(self):
        c = _coordinator_like(
            {"cg1": AWNING, "cg2": SCREEN, "cg3": GENERIC},
            {"w1": "cg1", "w2": "cg2", "w3": "cg3", "w4": "cg1"},
        )
        got = {wid: _hardware_type_name(c, w) for wid, w in c.windows.items()}
        assert got == {"w1": "AWNING", "w2": "EXTERIOR_SCREEN",
                       "w3": "GENERIC", "w4": "AWNING"}

    def test_missing_assignment_is_reported_as_unknown_not_invented(self):
        c = _coordinator_like({"cg": AWNING}, {"w": "other_group"})
        assert _hardware_type_name(c, c.windows["w"]) is None
        assert _hardware_type_name(c, None) is None
        no_type = _coordinator_like({"cg": None}, {"w": "cg"})
        assert _hardware_type_name(no_type, no_type.windows["w"]) is None

    def test_full_export_reports_the_real_hardware_type_and_stays_private(self):
        s = _Scenario(AWNING, extra=[_Win("w2", SCREEN, ["cover.screen"])])
        s.set_rain(True)
        s.coord.data = s.cycle()          # what DataUpdateCoordinator stores after a refresh
        with s._clock(0):
            export = build_support_export_v3(s.coord, now=_NOW)
        pz = Pseudonymizer(s.coord.config_entry.entry_id)
        snap = export["current_snapshot"]
        assert snap[pz.ref(NS_WINDOW, "w1")]["hardware_type"] == "AWNING"
        assert snap[pz.ref(NS_WINDOW, "w2")]["hardware_type"] == "EXTERIOR_SCREEN"
        assert snap[pz.ref(NS_WINDOW, "w1")]["is_safety"] is True
        assert privacy_scan(export) == []
        assert export["section_errors"] == {}


class TestNextActionAndReason:
    DEFAULTS = ShadePositionDefaults()

    @pytest.mark.parametrize("state", _TIER1_STATES)
    def test_safety_label_reports_the_real_target(self, state):
        assert build_next_action(state, ShadingState.OPEN, self.DEFAULTS,
                                 target_position_ha=100) == "MOVE_TO_100"
        assert build_next_action(state, ShadingState.OPEN, self.DEFAULTS,
                                 target_position_ha=30) == "MOVE_TO_30"

    def test_without_a_target_the_old_constant_label_is_kept(self):
        assert build_next_action(
            ShadingState.RAIN_SAFE, ShadingState.OPEN, self.DEFAULTS) == "MOVE_TO_0"

    @pytest.mark.parametrize("state", [
        ShadingState.LIGHT_SHADE, ShadingState.NORMAL_SHADE, ShadingState.STRONG_SHADE,
        ShadingState.NIGHT_CLOSED, ShadingState.ABSENCE_CLOSED,
    ])
    def test_every_other_state_reports_the_real_target_too(self, state):
        assert build_next_action(
            state, ShadingState.OPEN, self.DEFAULTS, target_position_ha=17) == "MOVE_TO_17"

    @pytest.mark.parametrize("shade_position, sent", [(25, 25), (0, 10)],
                             ids=["window_position", "raised_to_the_daytime_minimum"])
    def test_coordinator_label_matches_the_shading_command(self, shade_position, sent):
        s = _Scenario(ROLLER)
        s.coord.windows["w1"] = replace(
            s.coord.windows["w1"], light_shade_position=shade_position,
            normal_shade_position=shade_position, strong_shade_position=shade_position)
        data = s.cycle()
        assert s.position_calls == [sent]
        assert data.window_results["w1"].next_action == f"MOVE_TO_{sent}"

    def test_no_action_when_the_state_does_not_change(self):
        assert build_next_action(
            ShadingState.RAIN_SAFE, ShadingState.RAIN_SAFE, self.DEFAULTS,
            target_position_ha=0) == "NO_ACTION"

    @pytest.mark.parametrize("kwargs,expected", [
        (dict(hw=AWNING), "MOVE_TO_0"),
        (dict(hw=SCREEN), "MOVE_TO_100"),
        (dict(hw=AWNING, rain_safe_position_ha=30), "MOVE_TO_30"),
        (dict(hw=ROLLER, rain_protection_enabled=True), "MOVE_TO_100"),
    ])
    def test_coordinator_label_matches_the_dispatched_target(self, kwargs, expected):
        hw = kwargs.pop("hw")
        s = _Scenario(hw, **kwargs)
        s.set_rain(True)
        data = s.cycle()
        assert data.window_results["w1"].next_action == expected
        assert f"MOVE_TO_{s.diag(data).target_position_ha}" == expected
        assert s.position_calls == [int(expected.rsplit("_", 1)[1])]

    @pytest.mark.parametrize("hw", [ROLLER, SCREEN])
    @pytest.mark.parametrize("position, target, sent", [
        (0, 0, [10]), (0, 3, [10]), (0, 5, [10]),     # below the minimum: opened to it
        (10, 0, []), (13, 0, []), (8, 0, []),         # already there, no command and no repeat
        (40, 0, [10]),
    ])
    def test_the_daytime_minimum_applies_wherever_the_cover_stands(self, hw, position, target, sent):
        s = _Scenario(hw, cover_position=position)
        self._shade_at(s, target)
        for minutes in (0, 5, 10, 70):
            data = s.cycle(minutes)
            if s.position_calls:
                s.set_cover_position(s.position_calls[-1])
        assert s.position_calls == sent
        d = s.diag(data)
        assert (d.target_position_ha, d.daytime_min_open_applied) == (10, True)
        assert d.command_blocked_reason == "same_position"

    def test_a_cover_type_without_a_minimum_stays_closed(self):
        s = _Scenario(VENETIAN, cover_position=0)
        self._shade_at(s, 0)
        s.cycle()
        assert s.position_calls == []

    def test_a_morning_position_that_leaves_the_cover_closed_is_kept(self, monkeypatch):
        s = _Scenario(ROLLER, cover_position=0)
        s.coord._lifecycle_config = replace(s.coord._lifecycle_config, morning_position=0)
        s.coord._current_states["w1"] = ShadingState.NIGHT_CLOSED
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        monkeypatch.setattr(s.coord.lifecycle_engine, "get_lifecycle_state",
                            lambda *a, **k: LifecycleState.MORNING)
        data = s.cycle()
        assert s.diag(data).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == []

    def test_the_minimum_does_not_open_a_closed_cover_at_night(self):
        s = _Scenario(ROLLER, cover_position=0)
        self._shade_at(s, 0)
        s.night()
        data = s.cycle()
        assert s.state(data) is ShadingState.NIGHT_CLOSED
        assert s.position_calls == []

    @staticmethod
    def _shade_at(s, target):
        s.coord.windows["w1"] = replace(
            s.coord.windows["w1"], light_shade_position=target,
            normal_shade_position=target, strong_shade_position=target)

    def test_rain_reason_is_reported_as_rain(self):
        assert build_reason(ShadingState.RAIN_SAFE) == ("RAIN", "rain_detected")
        s = _Scenario(AWNING)
        s.set_rain(True)
        data = s.cycle()
        assert data.window_results["w1"].reason == "RAIN"
        assert data.window_results["w1"].reason_code == "rain_detected"


# ---------------------------------------------------------------------------
# Stored configuration needs no migration
# ---------------------------------------------------------------------------


class TestStoredConfigurationUnchanged:
    def test_rain_fields_and_hardware_type_survive_a_storage_roundtrip(self):
        data = SmartShadingConfigEntryData(
            name="Test", use_home_location=False,
            zones=[ZoneConfig(id="z1", name="z1")],
            windows=[
                WindowConfig(id="w1", name="w1", zone_id="z1", azimuth=180.0,
                             floor_level=0, cover_group_id="cg1"),
                WindowConfig(id="w2", name="w2", zone_id="z1", azimuth=90.0,
                             floor_level=0, cover_group_id="cg2",
                             rain_protection_enabled=True, rain_safe_position_ha=30),
            ],
            cover_groups=[
                CoverGroup(id="cg1", window_id="w1", cover_ids=["cover.a"], hardware_type=AWNING),
                CoverGroup(id="cg2", window_id="w2", cover_ids=["cover.b"], hardware_type=SCREEN),
            ],
        )
        stored = to_storage_dict(data)
        restored = from_storage_dict(stored)
        assert {w.id: (w.rain_protection_enabled, w.rain_safe_position_ha)
                for w in restored.windows} == {"w1": (None, None), "w2": (True, 30)}
        assert {g.id: g.hardware_type for g in restored.cover_groups} == {
            "cg1": AWNING, "cg2": SCREEN}

    def test_entries_stored_without_rain_fields_still_load(self):
        data = SmartShadingConfigEntryData(
            name="Test", use_home_location=False,
            zones=[ZoneConfig(id="z1", name="z1")],
            windows=[WindowConfig(id="w1", name="w1", zone_id="z1", azimuth=180.0,
                                  floor_level=0, cover_group_id="cg1")],
            cover_groups=[CoverGroup(id="cg1", window_id="w1", cover_ids=["cover.a"])],
        )
        stored = to_storage_dict(data)
        for window in stored["windows"]:
            for key in ("rain_protection_enabled", "rain_safe_position_ha",
                        "rain_release_delay_min"):
                window.pop(key, None)                     # as written by older versions
        for group in stored["cover_groups"]:
            group.pop("hardware_type", None)
        restored = from_storage_dict(stored)
        assert restored.windows[0].rain_safe_position_ha is None
        assert restored.cover_groups[0].hardware_type is GENERIC


# ===========================================================================
# A1: Tier-1 Safety (Storm / Wind / Rain) without usable sun.sun
#
# Before A1 the per-window loop dropped a window with an early `continue` as
# soon as sun.sun was unusable, so Tier-1 -- which needs no sun data -- never
# ran.  Now a window whose Tier-1 guard fires, or whose release hold is still
# latched, continues through the normal pipeline in a reduced "sun-less safety"
# mode (Tier-1 only, nothing else may act, nothing sun-related is recorded);
# every other window keeps the unchanged conservative no-sun behavior; usable
# <-> unusable changes of sun.sun trigger an immediate re-evaluation and a
# loss invalidates a running plan.  Real Home Assistant scenarios:
# tests/real_ha/test_real_ha_a1_safety_without_sun.py.
# ===========================================================================

SUN_KINDS = ["unknown", "unavailable", "missing", "garbage"]


def _sun_unusable(s: _Scenario, kind: str) -> None:
    if kind == "missing":
        s.hass.states._d.pop("sun.sun", None)
    elif kind == "garbage":
        s.hass.states.set("sun.sun", "above_horizon", azimuth="n/a", elevation=None)
    else:
        s.hass.states.set("sun.sun", kind)   # no azimuth/elevation attributes


def _sun_valid(s: _Scenario) -> None:
    s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=60.0)


# ---------------------------------------------------------------------------
# Real update cycle: Rain / Wind / Storm act without usable sun data
# ---------------------------------------------------------------------------


class TestTier1ActsWithoutSun:
    @pytest.mark.parametrize("kind", SUN_KINDS)
    def test_rain_retracts_an_awning(self, kind):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, kind)
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == [0]
        d = s.diag(data)
        assert d.rain_safe_active is True
        assert d.is_safety is True

    @pytest.mark.parametrize("kind", SUN_KINDS)
    def test_rain_raises_an_exterior_screen(self, kind):
        s = _Scenario(SCREEN, cover_position=0)
        _sun_unusable(s, kind)
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [100]

    @pytest.mark.parametrize("kind", SUN_KINDS)
    def test_wind_retracts_an_awning(self, kind):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, kind)
        s.set_wind(16.0)
        data = s.cycle()
        assert _state_of(data) is ShadingState.WIND_SAFE
        assert s.position_calls == [0]

    @pytest.mark.parametrize("kind", SUN_KINDS)
    def test_storm_retracts_an_awning(self, kind):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, kind)
        s.set_wind(25.0)
        data = s.cycle()
        assert _state_of(data) is ShadingState.STORM_SAFE
        assert s.position_calls == [0]

    def test_storm_beats_rain_without_the_sun(self):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.set_wind(25.0)
        assert _state_of(s.cycle()) is ShadingState.STORM_SAFE

    def test_same_result_as_with_a_valid_sun(self):
        a = _Scenario(AWNING, cover_position=100)
        a.set_rain(True)
        with_sun = a.cycle()
        b = _Scenario(AWNING, cover_position=100)
        _sun_unusable(b, "unavailable")
        b.set_rain(True)
        without_sun = b.cycle()
        assert _state_of(with_sun) is _state_of(without_sun)
        assert a.position_calls == b.position_calls == [0]
        assert a.diag(with_sun).target_position_ha == b.diag(without_sun).target_position_ha

    def test_active_control_off_gives_a_recommendation_but_no_command(self):
        s = _Scenario(AWNING, cover_position=100, active_control=False)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        data = s.cycle()
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls == []

    def test_safety_overrides_a_manual_override_without_the_sun(self):
        s = _Scenario(AWNING, cover_position=40)
        s.cycle(0)
        s.set_cover_position(90)          # the user moves it by hand
        s.cycle(5)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        data = s.cycle(10)
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.position_calls[-1] == 0

    def test_release_hold_keeps_the_safe_target_while_the_sun_is_still_gone(self):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0)
        s.set_rain(False)                  # dry cooldown (30 min) running
        held = s.cycle(10)
        assert _state_of(held) is ShadingState.RAIN_SAFE
        assert s.diag(held).tier_decided_by == "RainSafeHold"
        assert set(s.position_calls) == {0}

    def test_release_after_the_cooldown_never_extends_the_cover_without_the_sun(self):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0)
        s.set_rain(False)
        for minutes in (10, 29, 31, 36, 41):
            s.cycle(minutes)
        assert set(s.position_calls) == {0}     # nothing but the retract, ever

    def test_only_the_safety_window_acts_other_windows_stay_conservative(self):
        s = _Scenario(
            AWNING, cover_position=100,
            extra=[_Win("w2", ROLLER, ["cover.roller"], cover_position=40)],
        )
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        data = s.cycle()
        assert s.calls_for(s.cover) == [0]
        assert s.calls_for("cover.roller") == []
        assert data.window_results["w2"].reason_code == "unavailable"


# ---------------------------------------------------------------------------
# Normal automation stays conservative when sun data is unusable
# ---------------------------------------------------------------------------


class TestNormalAutomationStaysConservative:
    @pytest.mark.parametrize("kind", SUN_KINDS)
    @pytest.mark.parametrize("hw", [AWNING, ROLLER, GENERIC])
    def test_no_safety_no_sun_sends_nothing(self, kind, hw):
        s = _Scenario(hw, cover_position=40)
        _sun_unusable(s, kind)
        for minutes in (0, 5, 10):
            data = s.cycle(minutes)
        assert s.calls == []
        assert data.window_results["w1"].reason_code == "unavailable"

    def test_diagnostics_show_sun_unavailable_without_a_safety_claim(self):
        s = _Scenario(AWNING, cover_position=40)
        _sun_unusable(s, "unavailable")
        d = s.diag(s.cycle())
        assert d.required_inputs_ready is False
        assert d.degraded_input_codes == ("sun_unavailable",)

    def test_valid_sun_returns_to_the_full_pipeline(self):
        s = _Scenario(AWNING, cover_position=40)
        _sun_unusable(s, "unavailable")
        s.cycle(0)
        _sun_valid(s)
        d = s.diag(s.cycle(5))
        assert d.required_inputs_ready is True
        assert d.degraded_input_codes == ()
        assert d.tier_decided_by != "SunUnavailable:hold"


class TestSafetyDiagnosticsWithoutSun:
    def test_window_is_flagged_as_acting_on_safety_alone(self):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        d = s.diag(s.cycle())
        assert d.required_inputs_ready is False
        assert d.degraded_input_codes == ("sun_unavailable", "safety_active_without_sun")
        assert d.tier_decided_by == "RainEvaluator"
        assert d.target_position_ha == 0
        assert d.service_call_sent is True

    def test_flag_is_per_window(self):
        s = _Scenario(
            AWNING, cover_position=100,
            extra=[_Win("w2", ROLLER, ["cover.roller"], cover_position=40)],
        )
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        data = s.cycle()
        assert "safety_active_without_sun" in s.diag(data, "w1").degraded_input_codes
        assert "safety_active_without_sun" not in s.diag(data, "w2").degraded_input_codes

    def test_flag_disappears_when_the_sun_is_back(self):
        s = _Scenario(AWNING, cover_position=100)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.cycle(0)
        _sun_valid(s)
        d = s.diag(s.cycle(5))
        assert "safety_active_without_sun" not in d.degraded_input_codes
        assert d.required_inputs_ready is True


class TestNothingSunRelatedIsRecordedWithoutSun:
    @staticmethod
    def _learning_scenario() -> _Scenario:
        s = _Scenario(AWNING, cover_position=100)
        s.coord.zones["z1"].execution = ZoneExecutionConfig(
            learning_enabled=True, active_control_enabled=True,
        )
        s.coord._learning_store.record_transition = MagicMock()
        return s

    def test_control_a_state_change_with_sun_is_recorded_for_learning(self):
        s = self._learning_scenario()
        s.set_rain(True)
        s.cycle()
        assert s.coord._learning_store.record_transition.call_count >= 1

    def test_the_sunless_safety_cycle_records_no_learning_transition(self):
        """Learning records carry sun azimuth/elevation/exposure; there is no
        sun context in this cycle, so none may be written (the safety command
        itself is still sent)."""
        s = self._learning_scenario()
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.cycle()
        assert s.position_calls == [0]
        assert s.coord._learning_store.record_transition.call_count == 0


# ---------------------------------------------------------------------------
# Sun listener
# ---------------------------------------------------------------------------


def _sun_state(az=180.0, el=60.0, state="above_horizon"):
    return SimpleNamespace(state=state, attributes={"azimuth": az, "elevation": el})


_UNUSABLE = SimpleNamespace(state="unavailable", attributes={})


def _attach_sun_listener(s: _Scenario, bus: _FakeBus) -> _Scenario:
    s.coord.async_request_refresh = MagicMock(return_value=None)
    s.entry = _make_entry()
    with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
        s.coord.async_setup_sun_listener(s.entry)
    return s


def _sun_listener_scenario(**kw):
    bus = _FakeBus()
    s = _Scenario(AWNING, **kw)
    s.cycle()                       # first refresh: records whether the sun was usable
    _attach_sun_listener(s, bus)
    s.coord.async_request_refresh.reset_mock()
    return s, bus


class TestSunListener:
    def test_routine_sun_updates_do_not_refresh(self):
        s, bus = _sun_listener_scenario()
        gen = s.coord._dispatch_generation
        bus.fire("sun.sun", _sun_state(180.0, 60.0), _sun_state(181.0, 60.2))
        assert s.coord.async_request_refresh.call_count == 0
        assert s.coord._dispatch_generation == gen

    def test_loss_bumps_the_generation_signals_the_running_plan_and_refreshes(self):
        s, bus = _sun_listener_scenario()
        cancel = MagicMock()
        s.coord._active_dispatch_cancellation = cancel
        gen = s.coord._dispatch_generation
        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
        assert s.coord._dispatch_generation == gen + 1
        cancel.set.assert_called_once()
        assert s.coord.async_request_refresh.call_count == 1

    def test_return_refreshes_without_a_generation_bump(self):
        s, bus = _sun_listener_scenario()
        gen = s.coord._dispatch_generation
        bus.fire("sun.sun", _UNUSABLE, _sun_state())
        assert s.coord.async_request_refresh.call_count == 1
        assert s.coord._dispatch_generation == gen

    def test_unusable_to_unusable_is_ignored(self):
        s, bus = _sun_listener_scenario()
        bus.fire("sun.sun", _UNUSABLE, SimpleNamespace(state="unknown", attributes={}))
        bus.fire("sun.sun", None, _UNUSABLE)
        assert s.coord.async_request_refresh.call_count == 0

    def test_entity_removed_counts_as_loss_and_added_as_return(self):
        s, bus = _sun_listener_scenario()
        bus.fire("sun.sun", _sun_state(), None)
        bus.fire("sun.sun", None, _sun_state())
        assert s.coord.async_request_refresh.call_count == 2

    def test_a_cycle_after_the_return_is_a_fresh_evaluation(self):
        s, bus = _sun_listener_scenario(cover_position=100)
        _sun_unusable(s, "unavailable")
        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
        s.set_rain(True)
        s.cycle(1)
        assert s.position_calls[-1] == 0
        first_retract = s.position_calls.index(0)    # earlier calls: the initial sunny cycle
        _sun_valid(s)
        bus.fire("sun.sun", _UNUSABLE, _sun_state())
        data = s.cycle(2)
        assert s.diag(data).required_inputs_ready is True
        # From the retract on -- through the outage and after the return -- nothing
        # but "retracted" is ever sent (no stale pre-outage plan is replayed).
        assert set(s.position_calls[first_retract:]) == {0}

    # -- catch-up ----------------------------------------------------------
    def test_loss_between_the_first_refresh_and_the_listener_is_caught(self):
        s = _Scenario(AWNING)
        s.cycle()                                    # sun usable at the first refresh
        _sun_unusable(s, "unavailable")              # lost before registration
        gen = s.coord._dispatch_generation
        _attach_sun_listener(s, _FakeBus())
        assert s.coord.async_request_refresh.call_count == 1
        assert s.coord._dispatch_generation == gen + 1

    def test_return_between_the_first_refresh_and_the_listener_is_caught(self):
        s = _Scenario(AWNING)
        _sun_unusable(s, "unavailable")
        s.cycle()
        _sun_valid(s)
        _attach_sun_listener(s, _FakeBus())
        assert s.coord.async_request_refresh.call_count == 1

    def test_nothing_missed_means_no_catch_up_refresh(self):
        s = _Scenario(AWNING)
        s.cycle()
        _attach_sun_listener(s, _FakeBus())
        assert s.coord.async_request_refresh.call_count == 0

    # -- lifecycle -----------------------------------------------------------
    def test_repeated_setup_keeps_exactly_one_subscription(self):
        s, bus = _sun_listener_scenario()
        with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
            s.coord.async_setup_sun_listener(s.entry)
        assert bus.registered == 2 and bus.active("sun.sun") == 1
        gen = s.coord._dispatch_generation
        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
        assert s.coord._dispatch_generation == gen + 1       # one reaction, not two

    def test_unload_removes_the_listener_and_is_idempotent(self):
        s, bus = _sun_listener_scenario()
        s.entry.async_on_unload.assert_called_once()
        assert bus.active("sun.sun") == 1
        s.coord.async_teardown_sun_listener()
        s.coord.async_teardown_sun_listener()
        assert bus.active("sun.sun") == 0

    def test_no_callback_and_no_service_call_after_unload(self):
        s, bus = _sun_listener_scenario()
        s.coord.async_teardown_sun_listener()
        gen = s.coord._dispatch_generation
        calls_before = s.hass.services.async_call.await_count   # initial sunny cycle's command
        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
        assert s.coord._dispatch_generation == gen
        assert s.coord.async_request_refresh.call_count == 0
        assert s.hass.services.async_call.await_count == calls_before

    def test_reload_with_a_new_coordinator_leaves_exactly_one_listener(self):
        bus = _FakeBus()
        old = _attach_sun_listener(_Scenario(AWNING), bus)
        old.coord.async_teardown_sun_listener()              # entry unload
        new = _attach_sun_listener(_Scenario(AWNING), bus)   # entry setup
        assert bus.active("sun.sun") == 1
        old_gen, new_gen = old.coord._dispatch_generation, new.coord._dispatch_generation
        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
        assert old.coord._dispatch_generation == old_gen
        assert new.coord._dispatch_generation == new_gen + 1

    def test_unload_wiring_tears_the_listener_down(self):
        """Setup is wired into the zone-entry setup and the teardown into
        async_unload_entry -- checked on the AST of __init__.py (function
        bodies), not as a loose text match, so a call that merely appears
        somewhere else in the file cannot satisfy it."""
        import ast
        from pathlib import Path

        tree = ast.parse((
            Path(__file__).resolve().parent.parent / "custom_components" / "smartshading"
            / "__init__.py"
        ).read_text(encoding="utf-8"))

        def calls_in(func_name: str) -> set[str]:
            func = next(
                n for n in ast.walk(tree)
                if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == func_name
            )
            return {
                c.func.attr for c in ast.walk(func)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
            }

        assert "async_setup_sun_listener" in calls_in("_async_setup_zone_entry")
        assert "async_teardown_sun_listener" in calls_in("async_unload_entry")
        # ...next to the rain listener it mirrors, so neither can silently go missing alone.
        assert "async_teardown_rain_listener" in calls_in("async_unload_entry")


class TestSunLossDiscardsAQueuedNormalPlan:
    """The real thing behind "losing the sun invalidates a running plan": a
    normal plan computed WITH sun data and still waiting for its dispatch slot
    (another zone holds the global lock) must not be sent after the sun is gone
    -- and must not come back when the sun returns.  Same production-faithful
    construction as the rain listener's hazard tests above."""

    def _scenario(self, events):
        """events: sequence of "lose" / "return", fired in order while the
        normal plan waits for its slot.  Returns (scenario, bus)."""
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=600))
        s = _Scenario(AWNING, hass=hass, serial=serial, cover_position=0,
                      window_id="x1", zone_id="zx", covers=["cover.x1"])
        # A normal plan that would EXTEND the awning (shade = HA 100).
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
        bus = _FakeBus()
        _attach_sun_listener(s, bus)

        async def main():
            with s._clock(0):
                await serial.lock.acquire()                    # another zone is dispatching
                old_plan = asyncio.ensure_future(s.coord._async_update_data())
                await asyncio.sleep(0.05)                      # old plan waits for its slot
                for event in events:
                    if event == "lose":
                        _sun_unusable(s, "unavailable")
                        bus.fire("sun.sun", _sun_state(), _UNUSABLE)
                    else:
                        _sun_valid(s)
                        bus.fire("sun.sun", _UNUSABLE, _sun_state())
                serial.lock.release()
                await old_plan
        asyncio.run(main())
        return s, bus

    def test_control_without_an_event_the_queued_plan_still_extends_the_cover(self):
        s, _ = self._scenario([])
        assert s.position_calls == [100]

    def test_queued_plan_is_discarded_when_the_sun_is_lost(self):
        s, _ = self._scenario(["lose"])
        assert s.position_calls == []                  # never extended
        assert s.coord.async_request_refresh.call_count == 1

    def test_the_returning_sun_does_not_resurrect_the_old_plan(self):
        s, _ = self._scenario(["lose", "return"])
        assert s.position_calls == []                  # old plan stays dead
        assert s.coord.async_request_refresh.call_count == 2

    def test_the_next_cycle_after_the_return_is_a_fresh_evaluation(self):
        s, _ = self._scenario(["lose", "return"])
        with s._clock(1):
            data = asyncio.run(s.coord._async_update_data())
        # A fresh normal evaluation, not a replay: it runs the full pipeline again
        # (sun data usable) and is the only thing that may send the extend now.
        assert s.diag(data).required_inputs_ready is True
        assert s.diag(data).tier_decided_by != "SunUnavailable:hold"
        assert s.position_calls == [100]

    def test_with_the_sun_still_gone_the_next_cycle_sends_nothing(self):
        s, _ = self._scenario(["lose"])
        with s._clock(1):
            data = asyncio.run(s.coord._async_update_data())
        assert s.position_calls == []
        assert s.diag(data).required_inputs_ready is False

    def test_rain_after_the_loss_still_retracts_and_never_extends(self):
        s, _ = self._scenario(["lose"])
        s.set_rain(True)
        with s._clock(1):
            asyncio.run(s.coord._async_update_data())
        assert s.position_calls == [0]


class TestSunlessSafetyCycleKeepsTheLatchesHonest:
    """With sun geometry and exposure None, state kept between cycles must not
    be corrupted.  The heat hysteresis latch is driven by temperatures only
    (engines/heat_hysteresis.py), so a sun-less safety cycle must neither drop
    it for lack of exposure nor hold it for lack of sun."""

    def _hot_scenario(self, outdoor_c: str, indoor_c: str):
        s = _Scenario(AWNING, cover_position=100)
        s.coord._outdoor_temperature_sensor_id = "sensor.outdoor"
        s.coord._indoor_temperature_sensor_ids = ["sensor.indoor"]
        self._temps(s, outdoor_c, indoor_c)
        return s

    @staticmethod
    def _temps(s, outdoor_c: str, indoor_c: str) -> None:
        s.hass.states.set("sensor.outdoor", outdoor_c, unit_of_measurement="\u00b0C")
        s.hass.states.set("sensor.indoor", indoor_c, unit_of_measurement="\u00b0C")

    def test_control_heat_latch_is_established_with_a_valid_sun(self):
        s = self._hot_scenario("30", "26")
        s.cycle(0)
        assert s.coord._heat_active.get("w1") is True

    def test_latch_survives_a_sunless_safety_cycle_while_it_is_still_hot(self):
        s = self._hot_scenario("30", "26")
        s.cycle(0)
        assert s.coord._heat_active.get("w1") is True
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        data = s.cycle(5)
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert s.coord._heat_active.get("w1") is True

    def test_latch_follows_the_temperature_not_the_sun_data(self):
        s = self._hot_scenario("30", "26")
        s.cycle(0)
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        self._temps(s, "15", "20")                       # both well below their exit bounds
        s.cycle(5)
        assert s.coord._heat_active.get("w1") is False

    def test_a_sunless_safety_cycle_never_creates_a_heat_latch(self):
        s = self._hot_scenario("15", "20")
        _sun_unusable(s, "unavailable")
        s.set_rain(True)
        s.cycle(0)
        assert not s.coord._heat_active.get("w1")

    def test_comfort_hold_bookkeeping_is_identical_with_and_without_the_sun(self):
        """The comfort-movement hold records every command that was actually
        sent (a safety command included) -- with a valid sun just as without.
        The sun-less path must not add, drop or alter that bookkeeping."""
        def run(sunless: bool):
            s = _Scenario(AWNING, cover_position=100)
            if sunless:
                _sun_unusable(s, "unavailable")
            s.set_rain(True)
            s.cycle(0)
            hold = s.coord._comfort_movement_holds.get("w1")
            return (hold.last_decided_by, hold.last_target_ha) if hold is not None else None

        assert run(sunless=True) == run(sunless=False) == ("RainEvaluator", 0)


class TestSunPositionFromState:
    @pytest.mark.parametrize("state", [
        None,
        SimpleNamespace(state="unknown", attributes={}),
        SimpleNamespace(state="unavailable", attributes={}),
        SimpleNamespace(state="above_horizon", attributes={"azimuth": 10.0}),
        SimpleNamespace(state="above_horizon", attributes={"azimuth": 10.0, "elevation": None}),
        SimpleNamespace(state="above_horizon", attributes={"azimuth": "x", "elevation": 5.0}),
    ])
    def test_unusable(self, state):
        assert _coord_mod._sun_position_from_state(state) is None

    def test_usable(self):
        pos = _coord_mod._sun_position_from_state(_sun_state(123.0, 45.5))
        assert (pos.azimuth, pos.elevation) == (123.0, 45.5)

    def test_numeric_strings_are_accepted_like_before(self):
        pos = _coord_mod._sun_position_from_state(_sun_state("12.5", "3"))
        assert (pos.azimuth, pos.elevation) == (12.5, 3.0)


# ---------------------------------------------------------------------------
# A2 -- global Safety priority and abortable completion waits, through the real
# coordinator (two or three zones sharing ONE GlobalSerialDispatch)
# ---------------------------------------------------------------------------


class TestA2CoordinatorGlobalSafetyPriority:
    _RAIN_B = "binary_sensor.rain_b"
    _RAIN_C = "binary_sensor.rain_c"

    @staticmethod
    def _real_completion(monkeypatch):
        from custom_components.smartshading.cover_control import dispatch_completion
        monkeypatch.setattr(
            _coord_mod, "wait_for_travel_completion", dispatch_completion.wait_for_travel_completion)

    @staticmethod
    async def _until(predicate, timeout: float = 3.0) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not predicate():
            assert loop.time() < end, "condition not reached"
            await asyncio.sleep(0.005)

    def _zone_b(self, hass, serial, **kw):
        s = _Scenario(AWNING, cover_position=100, window_id="b1", zone_id="zb",
                      covers=["cover.b1"], hass=hass, serial=serial,
                      rain_entity=self._RAIN_B, **kw)
        s.set_rain(True)
        return s

    def test_safety_of_another_zone_is_dispatched_before_every_queued_normal(self):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
        b = self._zone_b(hass, serial)
        order: list[str] = []

        async def rec(*args, **kwargs):
            if args[1] == "set_cover_position":
                order.append("SAFETY")

        hass.services.async_call = AsyncMock(side_effect=rec)

        async def normal(i: int):
            async with serial.admit(safety=False):
                order.append(f"n{i}")

        async def main():
            with b._clock(0):
                await serial.admission.acquire()                 # zone A is dispatching
                normals = [asyncio.ensure_future(normal(i)) for i in range(6)]
                await asyncio.sleep(0.02)
                safety_cycle = asyncio.ensure_future(b.coord._async_update_data())
                await self._until(lambda: serial.admission.safety_waiting)
                assert order == []
                serial.admission.release()
                await asyncio.wait_for(asyncio.gather(safety_cycle, *normals), timeout=5)

        asyncio.run(main())
        assert order == ["SAFETY", "n0", "n1", "n2", "n3", "n4", "n5"]
        assert b.calls_for("cover.b1") == [0]
        assert serial.admission.stats()["safety_overtook_total"] == 6

    def test_foreign_safety_ends_a_running_normal_completion_wait(self, monkeypatch):
        self._real_completion(monkeypatch)
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
        a = _Scenario(AWNING, cover_position=0, window_id="a1", zone_id="za",
                      covers=["cover.a1"], hass=hass, serial=serial,
                      extra=[_Win("a2", AWNING, ["cover.a2"], cover_position=0)])
        a.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=50, normal_shade_position=50, strong_shade_position=50)
        a.coord.async_request_refresh = MagicMock(return_value=None)
        b = self._zone_b(hass, serial)

        async def main():
            with a._clock(0):
                plan_a = asyncio.ensure_future(a.coord._async_update_data())
                await self._until(lambda: a.calls_for("cover.a1") == [50])
                await asyncio.sleep(0.05)
                assert not plan_a.done()                  # parked in a REAL completion wait
                assert not serial.admission.locked()      # ... outside the admission
                await asyncio.wait_for(b.coord._async_update_data(), timeout=5)
                await asyncio.wait_for(plan_a, timeout=2)  # far below one 1 s poll interval

        asyncio.run(main())
        assert b.calls_for("cover.b1") == [0]
        assert a.calls_for("cover.a1") == [50]
        assert a.calls_for("cover.a2") == []              # aborted plan never continues ...
        assert a.coord.async_request_refresh.call_count == 1   # ... a fresh evaluation is requested

    def test_completion_abort_check_semantics(self):
        s = _Scenario(AWNING)
        from custom_components.smartshading.cover_control.dispatch_completion import (
            CompletionStatus,
        )
        coord = s.coord
        coord._dispatch_generation = 5
        assert coord._completion_abort_check(5, False)() is None
        assert coord._completion_abort_check(4, False)() == (
            CompletionStatus.STALE, "generation_superseded")
        assert coord._completion_abort_check(4, True)() is None      # Safety ignores generation
        coord._unloading = True
        assert coord._completion_abort_check(5, False)() == (CompletionStatus.UNLOADED, "unloading")
        assert coord._completion_abort_check(5, True)() == (CompletionStatus.UNLOADED, "unloading")

    def test_admission_diagnostics_reach_the_global_stats_and_the_diagnostics_section(self):
        s = _Scenario(AWNING, cover_position=100)
        s.set_rain(True)
        s.cycle(0)
        stats = s.serial.admission.stats()
        assert stats["admitted_safety"] == 1 and stats["held"] is False and stats["queued"] == 0


# ---------------------------------------------------------------------------
# A3 -- wind / storm wiring and thresholds (production construction)
# ---------------------------------------------------------------------------


class TestA3WindWiring:
    """The coordinator is built exactly like __init__.py builds it (no
    wind_protection_enabled argument), so the production wiring is exercised."""

    @staticmethod
    def _scenario(hw, *, cover_position=100, wind_protection_enabled=_UNSET_WIND, **kw):
        s = _Scenario(hw, cover_position=cover_position,
                      wind_protection_enabled=wind_protection_enabled, **kw)
        # Sun outside the window's sector: no comfort movement competes with
        # the safety behaviour under test.
        s.hass.states.set("sun.sun", "above_horizon", azimuth=0.0, elevation=30.0)
        return s

    @classmethod
    def _run(cls, hw, wind, *, cover_position=100, **kw):
        s = cls._scenario(hw, cover_position=cover_position, **kw)
        s.set_wind(wind)
        return s, s.cycle(0)

    def test_awning_default_retracts_at_wind_threshold(self):
        s, data = self._run(AWNING, 16)
        assert s.position_calls == [0]
        assert _state_of(data) is ShadingState.WIND_SAFE
        assert s.diag(data).tier_decided_by == "WindEvaluator"

    @pytest.mark.parametrize("wind,expected", [
        (13.9, []), (14.0, [0]), (19.9, [0]),
    ])
    def test_wind_threshold_boundaries_for_an_awning(self, wind, expected):
        s, _ = self._run(AWNING, wind)
        assert s.position_calls == expected

    @pytest.mark.parametrize("wind", [20.0, 25.0])
    def test_storm_at_and_above_threshold_is_storm_safe(self, wind):
        s, data = self._run(AWNING, wind)
        assert _state_of(data) is ShadingState.STORM_SAFE
        assert s.position_calls == [0]
        assert s.diag(data).tier_decided_by == "StormEvaluator"

    def test_explicitly_disabled_wind_protection_stays_disabled_but_storm_still_acts(self):
        s = self._scenario(AWNING, wind_protection_enabled=False)
        s.set_wind(16)
        s.cycle(0)
        assert s.position_calls == []
        s.set_wind(25)
        s.cycle(10)
        assert s.position_calls == [0]

    @pytest.mark.parametrize("hw", [ROLLER, VENETIAN, SCREEN, GENERIC])
    def test_hardware_default_off_types_ignore_wind_but_obey_storm(self, hw):
        s, data = self._run(hw, 16, cover_position=60)
        assert _state_of(data) not in (ShadingState.WIND_SAFE, ShadingState.STORM_SAFE)
        s.set_wind(25)
        data = s.cycle(10)
        assert _state_of(data) is ShadingState.STORM_SAFE
        assert s.position_calls[-1] == 100          # raised/open for every vertical type

    def test_storm_wins_over_wind_and_rain(self):
        s, data = self._run(AWNING, 25)
        s.set_rain(True)
        data = s.cycle(10)
        assert _state_of(data) is ShadingState.STORM_SAFE

    def test_wind_wins_over_rain(self):
        s = self._scenario(AWNING)
        s.set_rain(True)
        s.set_wind(16)
        data = s.cycle(0)
        assert _state_of(data) is ShadingState.WIND_SAFE


# ---------------------------------------------------------------------------
# A3 -- wind / storm listener, holds and recovery, dispatch interaction
# ---------------------------------------------------------------------------


def _attach_wind_listener(s: _Scenario, bus: _FakeBus) -> _Scenario:
    s.coord.async_request_refresh = MagicMock(return_value=None)
    s.coord.async_refresh = MagicMock(return_value=None)
    s.entry = _make_entry()
    with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
        s.coord.async_setup_wind_listener(s.entry)
    return s


def _change_wind(s: _Scenario, bus: _FakeBus, raw: str | None, *, entity: str | None = None) -> None:
    """The wind entity changes to ``raw`` (None = entity removed)."""
    entity = entity or s.wind_entity
    old = s.hass.states.get(entity)
    if raw is None:
        s.hass.states._d.pop(entity, None)
    else:
        s.hass.states.set(entity, raw, unit_of_measurement="m/s")
    bus.fire(entity, old, s.hass.states.get(entity))


def _wind_scenario(hw=AWNING, *, initial_wind="5", attach=True, **kw):
    """A zone built like production, one evaluated cycle at the given wind, then
    the wind listener attached (as __init__.py does after the first refresh)."""
    bus = _FakeBus()
    s = TestA3WindWiring._scenario(hw, **kw)
    s.set_wind(initial_wind)
    s.cycle(0)
    if attach:
        _attach_wind_listener(s, bus)
        _reset_refreshes(s)
    return s, bus


def _reset_refreshes(s) -> None:
    s.coord.async_request_refresh.reset_mock()
    s.coord.async_refresh.reset_mock()


def _refreshes(s) -> int:
    """Refreshes requested by the listener: debounced plus immediate ones."""
    return s.coord.async_request_refresh.call_count + s.coord.async_refresh.call_count


class TestA3WindListenerTransitions:
    def test_clear_to_wind_invalidates_the_plan_and_refreshes(self):
        s, bus = _wind_scenario()
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "16")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)

    def test_wind_to_storm_invalidates_again(self):
        s, bus = _wind_scenario(initial_wind="16")
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "25")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)

    def test_storm_to_wind_refreshes_without_invalidation(self):
        s, bus = _wind_scenario(initial_wind="25")
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "16")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen, 1)

    def test_wind_to_clear_refreshes_for_the_release_hold_without_invalidation(self):
        s, bus = _wind_scenario(initial_wind="16")
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "5")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen, 1)

    def test_clear_to_storm_directly(self):
        s, bus = _wind_scenario()
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "30")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)

    @pytest.mark.parametrize("initial,values", [
        ("5", ["6", "7.5", "13.9", "0", "9"]),          # wobbling below the wind threshold
        ("16", ["14", "15", "19.9", "14.5"]),           # wobbling inside the wind band
    ])
    def test_movement_inside_a_band_produces_no_refresh(self, initial, values):
        s, bus = _wind_scenario(initial_wind=initial)
        for v in values:
            _change_wind(s, bus, v)
        assert _refreshes(s) == 0

    def test_threshold_edges_are_band_changes(self):
        s, bus = _wind_scenario()
        _change_wind(s, bus, "14.0")
        assert _refreshes(s) == 1
        _change_wind(s, bus, "20.0")
        assert _refreshes(s) == 2
        _change_wind(s, bus, "19.99")
        assert _refreshes(s) == 3

    def test_storm_weather_condition_is_a_storm_band_change(self):
        bus = _FakeBus()
        s = TestA3WindWiring._scenario(AWNING)
        s.coord._weather_entity_id = "weather.home"
        s.hass.states.set("weather.home", "sunny")
        s.set_wind("5")
        s.cycle(0)
        _attach_wind_listener(s, bus)
        _reset_refreshes(s)
        gen = s.coord._dispatch_generation
        old = s.hass.states.get("weather.home")
        s.hass.states.set("weather.home", "lightning")
        bus.fire("weather.home", old, s.hass.states.get("weather.home"))
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)


class TestA3WindListenerAvailability:
    @pytest.mark.parametrize("bad", ["unavailable", "unknown", "garbage", None])
    def test_losing_the_reading_while_clear_does_not_refresh(self, bad):
        s, bus = _wind_scenario()
        _change_wind(s, bus, bad)
        assert _refreshes(s) == 0

    @pytest.mark.parametrize("bad", ["unavailable", "unknown", "garbage", None])
    def test_losing_the_reading_while_in_wind_refreshes_without_invalidation(self, bad):
        s, bus = _wind_scenario(initial_wind="16")
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, bad)
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen, 1)

    def test_reading_returning_into_wind_invalidates_and_refreshes(self):
        s, bus = _wind_scenario(initial_wind="16")
        _change_wind(s, bus, "unavailable")
        _reset_refreshes(s)
        gen = s.coord._dispatch_generation
        _change_wind(s, bus, "17")
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)

    def test_reading_returning_clear_after_an_outage_is_quiet(self):
        s, bus = _wind_scenario()
        _change_wind(s, bus, "unavailable")
        _change_wind(s, bus, "4")
        assert _refreshes(s) == 0


class TestA3WindListenerLifecycle:
    def test_setup_is_idempotent_and_teardown_removes_everything(self):
        s, bus = _wind_scenario()
        with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
            s.coord.async_setup_wind_listener(s.entry)
            s.coord.async_setup_wind_listener(s.entry)
        assert bus.active(s.wind_entity) == 1
        s.coord.async_teardown_wind_listener()
        s.coord.async_teardown_wind_listener()
        assert bus.active(s.wind_entity) == 0
        _reset_refreshes(s)
        _change_wind(s, bus, "25")
        assert _refreshes(s) == 0
        assert s.coord._unsub_wind_listener is None

    def test_teardown_is_registered_with_the_entry_unload(self):
        s, _ = _wind_scenario()
        assert s.coord.async_teardown_wind_listener in [
            c.args[0] for c in s.entry.async_on_unload.call_args_list]

    def test_no_wind_entities_means_no_subscription(self):
        bus = _FakeBus()
        s = TestA3WindWiring._scenario(AWNING)
        s.coord._wind_speed_sensor_id = None
        s.coord._wind_gust_sensor_id = None
        s.coord._weather_entity_id = None
        _attach_wind_listener(s, bus)
        assert bus.registered == 0 and s.coord._unsub_wind_listener is None

    def test_dangerous_band_present_at_setup_is_caught_up(self):
        s, bus = _wind_scenario(attach=False)          # last evaluation saw "clear"
        s.set_wind("17")                               # ... then the wind rose before the listener existed
        gen = s.coord._dispatch_generation
        _attach_wind_listener(s, bus)
        assert (s.coord._dispatch_generation, _refreshes(s)) == (gen + 1, 1)

    def test_no_catch_up_when_the_last_evaluation_already_saw_the_band(self):
        bus = _FakeBus()
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("17")
        s.cycle(0)
        _attach_wind_listener(s, bus)
        assert _refreshes(s) == 0

    def test_wiring_in_init_setup_and_unload(self):
        import ast
        root = Path(__file__).resolve().parent.parent / "custom_components" / "smartshading"
        tree = ast.parse((root / "__init__.py").read_text(encoding="utf-8"))

        def calls_in(name):
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name)
            return {c.func.attr for c in ast.walk(fn)
                    if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}

        assert "async_setup_wind_listener" in calls_in("_async_setup_zone_entry")
        assert "async_teardown_wind_listener" in calls_in("async_unload_entry")


class TestA3WindHoldAndSensorLoss:
    """The conservative principle: absent or invalid wind data never releases an
    active wind/storm protection; release needs a confirmed low reading plus
    the 10 minute hold (WIND_HOLD_S / STORM_HOLD_S)."""

    def test_release_needs_confirmed_low_wind_plus_the_hold_time(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        assert _state_of(s.cycle(0)) is ShadingState.WIND_SAFE
        s.set_wind("5")
        assert _state_of(s.cycle(5)) is ShadingState.WIND_SAFE           # inside the hold
        assert _state_of(s.cycle(9.9)) is ShadingState.WIND_SAFE
        assert _state_of(s.cycle(10.0)) is not ShadingState.WIND_SAFE    # released
        assert set(s.position_calls) == {0}                               # never re-extended by safety

    @pytest.mark.parametrize("bad", ["unavailable", "unknown", "garbage", None])
    def test_sensor_loss_keeps_the_protection_indefinitely(self, bad):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        s.cycle(0)
        if bad is None:
            s.hass.states._d.pop(s.wind_entity, None)
        else:
            s.hass.states.set(s.wind_entity, bad)
        for minute in (5, 15, 40, 120):
            data = s.cycle(minute)
            assert _state_of(data) is ShadingState.WIND_SAFE
            assert s.diag(data).wind_hold_data_missing is True
        assert set(s.position_calls) == {0}

    def test_recovery_after_an_outage_restarts_the_hold_from_the_last_missing_cycle(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        s.cycle(0)
        s.hass.states.set(s.wind_entity, "unavailable")
        s.cycle(30)
        s.set_wind("5")
        assert _state_of(s.cycle(31)) is ShadingState.WIND_SAFE
        assert _state_of(s.cycle(39)) is ShadingState.WIND_SAFE
        assert _state_of(s.cycle(40)) is not ShadingState.WIND_SAFE

    def test_a_short_outage_never_causes_an_extend(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        s.cycle(0)
        s.hass.states.set(s.wind_entity, "unavailable")
        s.cycle(5)
        s.cycle(10)
        s.set_wind("16")
        s.cycle(15)
        assert s.position_calls and set(s.position_calls) == {0}   # only retracts, never an extend

    def test_never_triggered_and_no_data_does_nothing(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.hass.states.set(s.wind_entity, "unavailable")
        data = s.cycle(0)
        assert s.position_calls == []
        assert s.diag(data).wind_band == "unknown"

    def test_storm_hold_survives_sensor_loss_even_with_a_benign_weather_condition(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.coord._weather_entity_id = "weather.home"
        s.hass.states.set("weather.home", "sunny")
        s.set_wind("25")
        assert _state_of(s.cycle(0)) is ShadingState.STORM_SAFE
        s.hass.states.set(s.wind_entity, "unavailable")
        for minute in (15, 60):
            data = s.cycle(minute)
            assert _state_of(data) is ShadingState.STORM_SAFE
            assert s.diag(data).wind_hold_data_missing is True

    def test_storm_hold_without_a_wind_sensor_still_releases_via_the_weather_entity(self):
        """No dedicated sensor configured: the weather entity is the only
        source, so a benign condition IS the confirmation (unchanged behaviour)."""
        s = TestA3WindWiring._scenario(AWNING)
        s.coord._wind_speed_sensor_id = None
        s.coord._weather_entity_id = "weather.home"
        s.hass.states.set("weather.home", "lightning")
        assert _state_of(s.cycle(0)) is ShadingState.STORM_SAFE
        s.hass.states.set("weather.home", "sunny")
        assert _state_of(s.cycle(11)) is not ShadingState.STORM_SAFE

    def test_wind_hold_never_overrides_a_storm(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        s.cycle(0)
        s.set_wind("25")
        data = s.cycle(2)
        assert _state_of(data) is ShadingState.STORM_SAFE
        s.set_wind("16")
        assert _state_of(s.cycle(4)) is ShadingState.STORM_SAFE          # storm hold wins
        assert _state_of(s.cycle(13)) is ShadingState.WIND_SAFE          # then the wind hold remains

    @pytest.mark.parametrize("sun", ["valid", "unknown", "unavailable", "missing"])
    def test_wind_acts_whatever_state_the_sun_is_in(self, sun):
        s = TestA3WindWiring._scenario(AWNING)
        if sun == "valid":
            _sun_valid(s)
        else:
            _sun_unusable(s, sun)
        s.set_wind("16")
        assert _state_of(s.cycle(0)) is ShadingState.WIND_SAFE
        assert set(s.position_calls) == {0}


class TestA3DispatchAndZones:
    def test_a_queued_normal_plan_is_discarded_by_the_wind_event_and_never_replayed(self):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=600))
        bus = _FakeBus()
        s = _Scenario(AWNING, hass=hass, serial=serial, cover_position=0, window_id="x1",
                      zone_id="zx", covers=["cover.x1"], wind_protection_enabled=_UNSET_WIND)
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
        s.set_wind("5")
        s.cycle()
        s.hass.services.async_call.reset_mock()
        _attach_wind_listener(s, bus)
        _reset_refreshes(s)

        async def main():
            with s._clock(0):
                await serial.admission.acquire()                 # another zone is dispatching
                old_plan = asyncio.ensure_future(s.coord._async_update_data())
                for _ in range(200):
                    if serial.admission.queued_count:
                        break
                    await asyncio.sleep(0)
                _change_wind(s, bus, "16")                       # wind arrives while the plan waits
                serial.admission.release()
                await old_plan

        asyncio.run(main())
        assert s.position_calls == []                            # the old extend was never sent
        assert _refreshes(s) == 1
        # ... and the fresh evaluation that follows retracts instead of extending.
        data = s.cycle(1)
        assert s.state(data, "x1") is ShadingState.WIND_SAFE and set(s.position_calls) == {0}
        # The wind returning to calm does not resurrect the old plan.
        s.set_wind("5")
        s.cycle(2)
        assert 100 not in s.position_calls

    def test_wind_safety_of_zone_b_is_dispatched_before_queued_normals_of_zone_a(self):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
        b = _Scenario(AWNING, cover_position=100, window_id="b1", zone_id="zb", covers=["cover.b1"],
                      hass=hass, serial=serial, wind_protection_enabled=_UNSET_WIND,
                      rain_entity="binary_sensor.rain_b", wind_entity="sensor.wind_b")
        hass.states.set("sun.sun", "above_horizon", azimuth=0.0, elevation=30.0)
        b.set_wind("16")
        order: list[str] = []

        async def rec(*args, **kwargs):
            if args[1] == "set_cover_position":
                order.append("SAFETY")
            else:
                order.append(f"other:{args[1]}")

        hass.services.async_call = AsyncMock(side_effect=rec)

        async def normal(i):
            async with serial.admit(safety=False):
                order.append(f"n{i}")

        async def main():
            with b._clock(0):
                await serial.admission.acquire()
                normals = [asyncio.ensure_future(normal(i)) for i in range(5)]
                for _ in range(100):
                    await asyncio.sleep(0)
                cycle = asyncio.ensure_future(b.coord._async_update_data())
                for _ in range(2000):
                    if serial.admission.safety_waiting:
                        break
                    await asyncio.sleep(0)
                assert order == []
                serial.admission.release()
                await asyncio.wait_for(asyncio.gather(cycle, *normals), timeout=5)

        asyncio.run(main())
        assert order == ["SAFETY", "n0", "n1", "n2", "n3", "n4"]
        assert serial.admission.stats()["admitted_safety"] == 1

    def test_wind_safety_of_zone_b_ends_a_running_normal_completion_wait_of_zone_a(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        until = TestA2CoordinatorGlobalSafetyPriority._until
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
        a = _Scenario(AWNING, cover_position=0, window_id="a1", zone_id="za",
                      covers=["cover.a1"], hass=hass, serial=serial,
                      extra=[_Win("a2", AWNING, ["cover.a2"], cover_position=0)],
                      wind_protection_enabled=_UNSET_WIND)
        a.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=50, normal_shade_position=50, strong_shade_position=50)
        a.coord.async_request_refresh = MagicMock(return_value=None)
        b = _Scenario(AWNING, cover_position=100, window_id="b1", zone_id="zb",
                      covers=["cover.b1"], hass=hass, serial=serial,
                      wind_protection_enabled=_UNSET_WIND,
                      rain_entity="binary_sensor.rain_b", wind_entity="sensor.wind_b")
        a.set_wind("5")
        b.set_wind("16")

        async def main():
            with a._clock(0):
                plan_a = asyncio.ensure_future(a.coord._async_update_data())
                await until(lambda: a.calls_for("cover.a1") == [50])
                await asyncio.sleep(0.05)
                assert not plan_a.done() and not serial.admission.locked()
                await asyncio.wait_for(b.coord._async_update_data(), timeout=5)
                await asyncio.wait_for(plan_a, timeout=2)

        asyncio.run(main())
        assert b.calls_for("cover.b1") == [0]
        assert a.calls_for("cover.a2") == []                     # the aborted plan is not continued
        assert a.coord.async_request_refresh.call_count == 1

    def test_only_cover_position_commands_are_sent_never_a_stop(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("25")
        s.cycle(0)
        services = {(c.args[0], c.args[1]) for c in s.hass.services.async_call.await_args_list}
        assert services <= {("cover", "set_cover_position")}

    def test_several_windows_each_follow_their_own_hardware_default(self):
        s = TestA3WindWiring._scenario(
            AWNING, cover_position=100, covers=["cover.aw"],
            extra=[_Win("r1", ROLLER, ["cover.rl"], cover_position=60),
                   _Win("a2", AWNING, ["cover.aw2"], cover_position=100)])
        s.set_wind("16")
        data = s.cycle(0)
        assert s.state(data, "w1") is ShadingState.WIND_SAFE
        assert s.state(data, "a2") is ShadingState.WIND_SAFE
        assert s.state(data, "r1") is not ShadingState.WIND_SAFE
        assert s.calls_for("cover.aw") == [0] and s.calls_for("cover.aw2") == [0]
        assert s.diag(data, "w1").wind_protection_effective is True
        assert s.diag(data, "r1").wind_protection_effective is False

    def test_rain_listener_and_wind_listener_do_not_interfere(self):
        s, wbus = _wind_scenario()
        rbus = _FakeBus()
        with patch.object(_coord_mod, "async_track_state_change_event", side_effect=rbus.track):
            s.coord.async_setup_rain_listener(s.entry)
        _reset_refreshes(s)
        _change_rain(s, rbus, "on")
        assert _refreshes(s) == 1
        _change_wind(s, wbus, "16")
        assert _refreshes(s) == 2


class TestA3Diagnostics:
    def test_window_diagnostics_describe_the_wind_situation(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("16")
        d = s.diag(s.cycle(0))
        assert d.wind_protection_effective is True
        assert (d.wind_band, d.wind_effective_ms) == ("wind", 16.0)
        assert (d.wind_threshold_ms, d.storm_threshold_ms) == (14.0, 20.0)
        assert d.wind_hold_active is True and d.storm_hold_active is False
        assert d.wind_hold_data_missing is False and d.tier_decided_by == "WindEvaluator"

    def test_storm_diagnostics(self):
        s = TestA3WindWiring._scenario(AWNING)
        s.set_wind("25")
        d = s.diag(s.cycle(0))
        assert (d.wind_band, d.storm_hold_active) == ("storm", True)

    def test_listener_counters(self):
        s, bus = _wind_scenario()
        _change_wind(s, bus, "16")
        stats = s.coord._wind_listener_stats
        assert (stats["events"], stats["band_changes"], stats["refreshes_requested"],
                stats["plan_invalidations"], stats["last_band"]) == (1, 1, 1, 1, "wind")
        assert stats["last_trigger"].startswith("state_change:")


# ---------------------------------------------------------------------------
# A4 -- cover ownership through the real coordinator
# ---------------------------------------------------------------------------

from custom_components.smartshading.engines.cover_ownership import (  # noqa: E402
    CoverClaim,
    CoverOwnershipRegistry,
)

_SHARED = "cover.shared"


def _claim(entry_id, window_id, *, cover=_SHARED, hardware="awning", target="t", rain_safe=None, rain=True):
    return CoverClaim(
        entry_id=entry_id, window_id=window_id, cover_id=cover, window_name=window_id,
        zone_name=f"zone_{entry_id}", hardware=hardware, safety_sig="s", contact_sig="c",
        target_sig=target, rain_safe_ha=rain_safe, rain_enabled=rain)


def _registry(*claims):
    reg = CoverOwnershipRegistry()
    reg.update(list(claims))
    return reg


def _a4_zone(entry_id, reg, hass, serial, *, hw=AWNING, cover=_SHARED, window_id="w1",
             cover_position=0, rain_entity=None, extra=(), **kw):
    s = _Scenario(
        hw, entry_id=entry_id, window_id=window_id, zone_id=f"z_{entry_id}", covers=[cover],
        hass=hass, serial=serial, cover_position=cover_position, cover_ownership=reg,
        rain_entity=rain_entity or f"binary_sensor.rain_{entry_id}", extra=extra,
        wind_entity=f"sensor.wind_{entry_id}", wind_protection_enabled=_UNSET_WIND, **kw)
    s.coord.shade_position_defaults = ShadePositionDefaults(
        light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
    return s


def _world():
    hass = _make_hass()
    serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
    return hass, serial


def _cover_calls(hass, cover=_SHARED):
    return [c.args[2]["position"] for c in hass.services.async_call.await_args_list
            if c.args[0] == "cover" and c.args[1] == "set_cover_position"
            and c.args[2]["entity_id"] == cover]


def _all_services(hass):
    return {(c.args[0], c.args[1]) for c in hass.services.async_call.await_args_list}


class TestA4Quarantine:
    def test_unique_cover_is_controlled_as_before(self):
        hass, serial = _world()
        a = _a4_zone("e1", _registry(), hass, serial)
        a.cycle(0)
        assert _cover_calls(hass) == [100]

    def test_conflict_sends_no_normal_command_from_any_party(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = _a4_zone("e1", reg, hass, serial)
        b = _a4_zone("e2", reg, hass, serial)
        a.cycle(0)
        b.cycle(0)
        assert _cover_calls(hass) == []

    def test_identical_duplicate_is_commanded_exactly_once_by_the_owner(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1"), _claim("e2", "w1"))
        a = _a4_zone("e1", reg, hass, serial)
        b = _a4_zone("e2", reg, hass, serial)
        b.cycle(0)                                       # setup order must not matter
        a.cycle(0)
        assert _cover_calls(hass) == [100]

    def test_rain_safety_is_sent_by_exactly_one_deterministic_sender(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = _a4_zone("e1", reg, hass, serial, cover_position=100)
        b = _a4_zone("e2", reg, hass, serial, cover_position=100)
        a.set_rain(True)
        b.set_rain(True)
        b.cycle(0)
        a.cycle(0)
        assert _cover_calls(hass) == [0]                 # one retract, from the smallest key (e1)
        assert _all_services(hass) <= {("cover", "set_cover_position")}     # never a stop

    def test_rain_union_protects_when_only_the_other_party_enabled_rain(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a", rain=False), _claim("e2", "w1", target="b", rain=True))
        a = _a4_zone("e1", reg, hass, serial, cover_position=100, rain_protection_enabled=False)
        a.set_rain(True)
        a.cycle(0)
        assert _cover_calls(hass) == [0]

    def test_storm_is_sent_once_by_the_sender(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = _a4_zone("e1", reg, hass, serial, cover_position=100)
        b = _a4_zone("e2", reg, hass, serial, cover_position=100)
        a.set_wind("25")
        b.set_wind("25")
        a.cycle(0)
        b.cycle(0)
        assert _cover_calls(hass) == [0]

    def test_ambiguous_hardware_sends_nothing_at_all(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", hardware="awning"), _claim("e2", "w1", hardware="roller_shutter"))
        a = _a4_zone("e1", reg, hass, serial, cover_position=100)
        b = _a4_zone("e2", reg, hass, serial, hw=ROLLER, cover_position=100)
        for s in (a, b):
            s.set_rain(True)
            s.set_wind("25")
            s.cycle(0)
        assert _cover_calls(hass) == []

    def test_other_covers_of_the_same_and_of_other_zones_keep_running(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = _a4_zone("e1", reg, hass, serial, extra=[_Win("w2", AWNING, ["cover.own"], cover_position=0)])
        c = _a4_zone("e3", reg, hass, serial, cover="cover.third")
        a.cycle(0)
        c.cycle(0)
        assert _cover_calls(hass) == []
        assert _cover_calls(hass, "cover.own") == [100] and _cover_calls(hass, "cover.third") == [100]

    def test_a_cover_listed_twice_in_a_window_is_commanded_once(self):
        hass, serial = _world()
        s = _Scenario(AWNING, covers=[_SHARED, _SHARED], hass=hass, serial=serial, cover_position=0,
                      cover_ownership=_registry())
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=100, normal_shade_position=100, strong_shade_position=100)
        s.cycle(0)
        assert _cover_calls(hass) == [100]

    def test_no_override_is_detected_for_a_deduplicated_window(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1"), _claim("e2", "w1"))
        b = _a4_zone("e2", reg, hass, serial, cover_position=40)
        b.cycle(0)
        b.set_cover_position(20, cover=_SHARED)            # the owner moved the cover
        b.cycle(5)
        data = b.cycle(10)
        assert b.diag(data).manual_override_active is False
        assert b.diag(data).cover_ownership_role == "deduplicated"

    def test_control_unique_window_does_detect_a_manual_move(self):
        hass, serial = _world()
        a = _a4_zone("e1", _registry(), hass, serial, cover_position=40)
        a.cycle(0)
        a.set_cover_position(20, cover=_SHARED)
        a.cycle(5)
        assert a.diag(a.cycle(10)).manual_override_active is True

    def test_diagnostics_describe_role_kind_owners_and_aspects(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = _a4_zone("e1", reg, hass, serial)
        d = a.diag(a.cycle(0))
        assert (d.cover_ownership_role, d.cover_ownership_kind, d.cover_ownership_owner_count) == (
            "quarantined_safety_only", "conflict", 2)
        assert d.cover_ownership_aspects == ("targets",)
        h2, s2 = _world()
        u = _a4_zone("e9", _registry(), h2, s2, cover="cover.free")
        assert u.diag(u.cycle(0)).cover_ownership_role == "active"


class TestA4PlanInvalidationAndRecovery:
    @staticmethod
    def _listener_zone(entry_id, reg, hass, serial, **kw):
        s = _a4_zone(entry_id, reg, hass, serial, **kw)
        s.coord.async_request_refresh = MagicMock(return_value=None)
        s.entry = _make_entry(entry_id)
        s.coord.async_setup_ownership_listener(s.entry)
        return s

    def test_a_queued_normal_plan_is_dropped_when_the_cover_is_quarantined_and_never_replayed(self):
        hass, serial = _world()
        reg = _registry()
        a = self._listener_zone("e1", reg, hass, serial)

        async def main():
            with a._clock(0):
                await serial.admission.acquire()
                plan = asyncio.ensure_future(a.coord._async_update_data())
                for _ in range(300):
                    if serial.admission.queued_count:
                        break
                    await asyncio.sleep(0)
                gen = a.coord._dispatch_generation
                reg.update([_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b")])
                assert a.coord._dispatch_generation == gen + 1       # invalidated at once
                reg.update([])                                        # ... and the conflict is already gone
                serial.admission.release()
                await plan

        asyncio.run(main())
        assert _cover_calls(hass) == []                              # the old plan is not replayed
        assert a.coord.async_request_refresh.call_count == 2
        assert a.coord._ownership_stats["plan_invalidations"] == 2

    def test_a_queued_safety_plan_is_not_sent_once_this_party_is_no_longer_the_sender(self):
        hass, serial = _world()
        reg = _registry()
        a = self._listener_zone("e2", reg, hass, serial, cover_position=100)
        a.set_rain(True)

        async def main():
            with a._clock(0):
                await serial.admission.acquire()
                plan = asyncio.ensure_future(a.coord._async_update_data())
                for _ in range(300):
                    if serial.admission.safety_waiting:
                        break
                    await asyncio.sleep(0)
                # another entry (smaller key) now claims the cover differently: e2 is quarantined
                reg.update([_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b")])
                serial.admission.release()
                await plan

        asyncio.run(main())
        assert _cover_calls(hass) == []

    def test_a_running_completion_wait_ends_when_the_cover_is_quarantined(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        until = TestA2CoordinatorGlobalSafetyPriority._until
        hass, serial = _world()
        reg = _registry()
        a = self._listener_zone("e1", reg, hass, serial,
                                extra=[_Win("a2", AWNING, ["cover.a2"], cover_position=0)])
        a.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=50, normal_shade_position=50, strong_shade_position=50)

        async def main():
            with a._clock(0):
                plan = asyncio.ensure_future(a.coord._async_update_data())
                await until(lambda: _cover_calls(hass) == [50])
                await asyncio.sleep(0.05)
                assert not plan.done()                               # parked in a REAL completion wait
                reg.update([_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b")])
                await asyncio.wait_for(plan, timeout=2)

        asyncio.run(main())
        assert _cover_calls(hass) == [50]                            # no further command to that cover
        assert _cover_calls(hass, "cover.a2") == []                  # the aborted plan is not continued
        assert _all_services(hass) <= {("cover", "set_cover_position")}   # no stop of a moving cover

    def test_resolution_gives_a_fresh_evaluation_and_the_cover_is_controlled_again(self):
        hass, serial = _world()
        reg = _registry(_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b"))
        a = self._listener_zone("e1", reg, hass, serial)
        a.cycle(0)
        assert _cover_calls(hass) == []
        reg.update([_claim("e1", "w1")])                             # the other party was removed
        assert a.coord.async_request_refresh.call_count == 1
        a.cycle(30)
        assert _cover_calls(hass) == [100]

    def test_listener_is_idempotent_and_removed_on_teardown(self):
        hass, serial = _world()
        reg = _registry()
        a = self._listener_zone("e1", reg, hass, serial)
        a.coord.async_setup_ownership_listener(a.entry)
        a.coord.async_setup_ownership_listener(a.entry)
        assert reg.listener_count() == 1
        a.coord.async_teardown_ownership_listener()
        a.coord.async_teardown_ownership_listener()
        assert reg.listener_count() == 0 and a.coord._unsub_ownership_listener is None
        a.coord.async_request_refresh.reset_mock()
        reg.update([_claim("e1", "w1", target="a"), _claim("e2", "w1", target="b")])
        assert a.coord.async_request_refresh.call_count == 0
        assert a.coord.async_teardown_ownership_listener in [
            c.args[0] for c in a.entry.async_on_unload.call_args_list]

    def test_wiring_in_init(self):
        import ast
        root = Path(__file__).resolve().parent.parent / "custom_components" / "smartshading"
        tree = ast.parse((root / "__init__.py").read_text(encoding="utf-8"))

        def calls_in(name):
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name)
            out = set()
            for c in ast.walk(fn):
                if isinstance(c, ast.Call):
                    out.add(c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", ""))
            return out

        assert "async_sync_cover_ownership" in calls_in("_async_setup_zone_entry")
        assert "async_setup_ownership_listener" in calls_in("_async_setup_zone_entry")
        assert "async_sync_cover_ownership" in calls_in("async_remove_entry")
        assert "async_teardown_ownership_listener" in calls_in("async_unload_entry")


# ---------------------------------------------------------------------------
# A5 -- trustworthy end of travel and the one-at-a-time rule, through the coordinator
# ---------------------------------------------------------------------------


def _fake_time_completion(monkeypatch):
    """The REAL wait_for_travel_completion, driven by a fake clock so a 40 s
    timeout costs no real time."""
    from custom_components.smartshading.cover_control import dispatch_completion

    clock = {"t": 0.0}

    async def fake_sleep(seconds):
        clock["t"] += max(0.0, seconds)
        await asyncio.sleep(0)

    async def wrapped(*args, **kwargs):
        kwargs.update(mono_clock=lambda: clock["t"], sleep=fake_sleep)
        return await dispatch_completion.wait_for_travel_completion(*args, **kwargs)

    monkeypatch.setattr(_coord_mod, "wait_for_travel_completion", wrapped)
    return clock


def _two_cover_zone(**kw):
    s = _Scenario(AWNING, covers=["cover.a", "cover.b"], cover_position=0, **kw)
    s.coord.shade_position_defaults = ShadePositionDefaults(
        light_shade_position=50, normal_shade_position=50, strong_shade_position=50)
    return s


class TestA5CoordinatorSequence:
    def test_a_silent_cover_times_out_and_the_rest_of_the_group_is_not_started(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        data = s.cycle(0)
        assert s.calls_for("cover.a") == [50]
        assert s.calls_for("cover.b") == []                       # a timeout is not a success
        assert s.coord._completion_downgraded.get("cover.a") is not None
        assert s.state(data) is not None

    def test_a_downgraded_cover_is_waited_on_by_estimate_so_the_group_is_not_blocked_forever(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        s.coord._completion_downgraded["cover.a"] = _coord_mod._monotonic()   # an earlier timeout
        s.cycle(0)
        assert s.calls_for("cover.a") == [50] and s.calls_for("cover.b") == [50]
        events = [e for e in s.coord._support_critical_events if e.get("completion_downgraded")]
        assert events and events[0]["completion_method"] == "time_estimate"
        assert events[0]["completion_travel_time_source"] == "default"
        assert events[0]["completion_expected_s"] == pytest.approx(15.0)

    def test_a_cover_that_reports_travel_is_completed_by_observation_and_the_next_one_follows(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        original = s.hass.services.async_call.side_effect

        async def move(domain, service, data, **kw):
            if service == "set_cover_position":
                s.set_cover_position(data["position"], cover=data["entity_id"])
            return None

        s.hass.services.async_call = AsyncMock(side_effect=move)
        s.cycle(0)
        # the stub cover jumps to the target and never shows movement: the estimate decides
        assert s.calls_for("cover.a") == [50] and s.calls_for("cover.b") == [50]
        evs = {e["completion_method"] for e in s.coord._support_critical_events if e.get("completion_method")}
        assert "combined" in evs and "position" not in evs

    def test_feedback_trust_is_restored_after_the_downgrade_period(self, monkeypatch):
        s = _two_cover_zone()
        now = {"t": 1000.0}
        monkeypatch.setattr(_coord_mod, "_monotonic", lambda: now["t"])
        s.coord._completion_downgraded["cover.a"] = now["t"]
        assert s.coord._feedback_trusted("cover.a", True) is False
        assert s.coord._feedback_trusted("cover.a", False) is False
        now["t"] += _coord_mod._COMPLETION_DOWNGRADE_S + 1
        assert s.coord._feedback_trusted("cover.a", True) is True
        assert "cover.a" not in s.coord._completion_downgraded

    def test_safety_between_two_covers_of_a_normal_sequence_overtakes_the_rest(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        until = TestA2CoordinatorGlobalSafetyPriority._until
        s = _two_cover_zone()

        async def main():
            with s._clock(0):
                plan = asyncio.ensure_future(s.coord._async_update_data())
                await until(lambda: s.calls_for("cover.a") == [50])
                await asyncio.sleep(0.05)
                assert not plan.done()                            # cover a is in its completion wait
                s.set_rain(True)
                with s._clock(1):
                    await asyncio.wait_for(s.coord._async_update_data(), timeout=5)
                await asyncio.wait_for(plan, timeout=5)

        asyncio.run(main())
        assert 50 not in s.calls_for("cover.b")                   # the normal sequence never reached b
        assert s.calls_for("cover.b") == [0] and s.calls_for("cover.a")[-1] == 0
        services = {(c.args[0], c.args[1]) for c in s.hass.services.async_call.await_args_list}
        assert services <= {("cover", "set_cover_position")}      # no stop of the travelling cover

    def test_a_sequence_does_not_resume_after_it_was_cancelled(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        until = TestA2CoordinatorGlobalSafetyPriority._until
        s = _two_cover_zone()

        async def main():
            with s._clock(0):
                plan = asyncio.ensure_future(s.coord._async_update_data())
                await until(lambda: s.calls_for("cover.a") == [50])
                await asyncio.sleep(0.05)
                s.coord._dispatch_generation += 1
                s.coord._active_dispatch_cancellation.set()
                await asyncio.wait_for(plan, timeout=5)
                await asyncio.sleep(0.05)

        asyncio.run(main())
        assert s.calls_for("cover.b") == []


class TestA5OwnershipDuringTheSequence:
    def test_the_next_cover_is_revalidated_against_a_role_change_during_the_wait(self, monkeypatch):
        from custom_components.smartshading.cover_control import dispatch_completion

        hass, serial = _world()
        reg = _registry()
        s = _a4_zone("e1", reg, hass, serial, cover="cover.a")
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=50, normal_shade_position=50, strong_shade_position=50)
        s.coord.cover_groups["cg_w1"].cover_ids = ["cover.a", "cover.b"]    # one window, two covers
        s.set_cover_position(0, cover="cover.b")
        s.coord._cover_capabilities["cover.b"] = _capability("cover.b")
        ticks = {"n": 0}
        clock = {"t": 0.0}

        async def fake_sleep(seconds):
            clock["t"] += seconds
            ticks["n"] += 1
            if ticks["n"] == 1:
                s.set_cover_position(25, cover="cover.a", state="opening")
                # the second cover is claimed by another entry while the first one travels
                reg.update([_claim("e1", "w1", cover="cover.b", target="a"),
                            _claim("e2", "w1", cover="cover.b", target="b")])
            else:
                s.set_cover_position(50, cover="cover.a")
            await asyncio.sleep(0)

        async def wrapped(*args, **kwargs):
            kwargs.update(mono_clock=lambda: clock["t"], sleep=fake_sleep)
            return await dispatch_completion.wait_for_travel_completion(*args, **kwargs)

        monkeypatch.setattr(_coord_mod, "wait_for_travel_completion", wrapped)
        s.cycle(0)
        assert _cover_calls(hass, "cover.a") == [50]
        assert _cover_calls(hass, "cover.b") == []                 # revalidated under the new roles


class TestA5NoBlindReplayAfterRestart:
    def test_a_rebuilt_coordinator_decides_live_and_sends_nothing_from_an_old_plan(self):
        s1 = _two_cover_zone()
        s1.cycle(0)
        sent_before = len(s1.calls)
        # a "restart": a brand-new coordinator over the same (already moved) covers
        s2 = _two_cover_zone(hass=s1.hass, serial=s1.serial)
        s2.set_cover_position(50, cover="cover.a")
        s2.set_cover_position(50, cover="cover.b")
        s2.cycle(30)
        assert len(s2.calls) == sent_before                       # nothing replayed: both already at target


# ---------------------------------------------------------------------------
# A6 -- unload / reload hardening
# ---------------------------------------------------------------------------


class TestA6UnloadDuringPlan:
    _until = staticmethod(TestA2CoordinatorGlobalSafetyPriority._until)

    def test_unload_during_the_completion_wait_ends_the_plan_and_sends_nothing_more(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        s = _two_cover_zone()

        async def main():
            with s._clock(0):
                plan = asyncio.ensure_future(s.coord._async_update_data())
                await self._until(lambda: s.calls_for("cover.a") == [50])
                await asyncio.sleep(0.05)
                assert not plan.done()
                await asyncio.wait_for(s.coord.async_shutdown(), timeout=5)
                assert plan.done(), "unload returned while the cycle was still running"
                sent = len(s.calls)
                await asyncio.wait_for(plan, timeout=5)
                await asyncio.sleep(0.1)
                return sent

        sent = asyncio.run(main())
        assert s.calls_for("cover.b") == []
        assert len(s.calls) == sent

    def test_unload_while_the_plan_waits_for_global_admission_sends_nothing(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        s = _two_cover_zone()

        async def main():
            await s.serial.lock.acquire()
            with s._clock(0):
                plan = asyncio.ensure_future(s.coord._async_update_data())
                await asyncio.sleep(0.1)
                await asyncio.wait_for(s.coord.async_shutdown(), timeout=5)
                assert plan.done(), "unload returned while the plan still queued for admission"
                s.serial.lock.release()
                await asyncio.wait_for(plan, timeout=5)
                await asyncio.sleep(0.1)

        asyncio.run(main())
        assert s.calls == []

    def test_unload_during_the_settle_pause_ends_it_at_once_and_starts_no_further_cover(self, monkeypatch):
        from custom_components.smartshading.cover_control import dispatch_plan_executor
        monkeypatch.setattr(dispatch_plan_executor, "INTERMEDIATE_POST_COMPLETION_PAUSE_S", 30.0)
        s = _two_cover_zone()

        async def main():
            loop = asyncio.get_running_loop()
            with s._clock(0):
                plan = asyncio.ensure_future(s.coord._async_update_data())
                await self._until(lambda: s.calls_for("cover.a") == [50])
                await asyncio.sleep(0.05)
                started = loop.time()
                await asyncio.wait_for(s.coord.async_shutdown(), timeout=5)
                await asyncio.wait_for(plan, timeout=5)
                return loop.time() - started

        took = asyncio.run(main())
        assert took < 2.0                                          # not the 30 s settle
        assert s.calls_for("cover.b") == []

    def test_unload_during_a_running_safety_dispatch_sends_no_command_afterwards(self):
        s = _Scenario(AWNING, covers=["cover.a"], cover_position=100,
                      extra=[_Win("w2", AWNING, ["cover.b"], cover_position=100)])
        s.set_rain(True)

        async def main():
            gate = asyncio.Event()
            dispatch = _coord_mod.dispatch_cover_intent

            async def slow(*args, **kw):
                result = await dispatch(*args, **kw)
                await gate.wait()
                return result

            with s._clock(0), patch.object(_coord_mod, "dispatch_cover_intent", slow):
                cycle = asyncio.ensure_future(s.coord._async_update_data())
                await self._until(lambda: len(s.calls) == 1)
                shutdown = asyncio.ensure_future(s.coord.async_shutdown())
                await asyncio.sleep(0.05)
                gate.set()
                await asyncio.wait_for(shutdown, timeout=5)
                after_unload = len(s.calls)
                await asyncio.wait_for(cycle, timeout=5)
                await asyncio.sleep(0.1)
                return after_unload

        after_unload = asyncio.run(main())
        assert len(s.calls) == after_unload                        # nothing sent after unload returned


# ---------------------------------------------------------------------------
# A6 -- one refresh rule for every listener
# ---------------------------------------------------------------------------

_CONTACT = "binary_sensor.window_contact"


def _contact_scenario():
    from dataclasses import replace as _dc_replace
    bus = _FakeBus()
    s = _Scenario(AWNING)
    s.coord.windows["w1"] = _dc_replace(s.coord.windows["w1"], contact_sensor_entity_ids=[_CONTACT])
    s.coord.async_request_refresh = MagicMock(return_value=None)
    s.coord.async_refresh = MagicMock(return_value=None)
    s.entry = _make_entry()
    with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
        s.coord.async_setup_contact_listeners(s.entry)
    return s, bus


def _change_contact(s, bus, old: str, new: str) -> None:
    s.hass.states.set(_CONTACT, new)
    bus.fire(_CONTACT, _State(old), _State(new))


class TestA6RefreshSemantics:
    def test_rain_start_is_evaluated_at_once_not_behind_the_debouncer(self):
        s, bus = _listener_scenario()
        _change_rain(s, bus, "on")
        assert (s.coord.async_refresh.call_count, s.coord.async_request_refresh.call_count) == (1, 0)
        assert s.coord._refresh_stats["immediate"] == 1

    def test_rain_end_stays_debounced(self):
        s, bus = _listener_scenario()
        s.set_rain(True)
        _change_rain(s, bus, "off")
        assert (s.coord.async_refresh.call_count, s.coord.async_request_refresh.call_count) == (0, 1)
        assert s.coord._refresh_stats["debounced"] == 1

    def test_the_old_plan_is_invalidated_before_the_immediate_evaluation(self):
        s, bus = _listener_scenario()
        cancellation = asyncio.Event()
        s.coord._active_dispatch_cancellation = cancellation
        gen = s.coord._dispatch_generation
        order: list[str] = []
        s.coord.async_refresh = MagicMock(
            side_effect=lambda: order.append(
                f"refresh gen+{s.coord._dispatch_generation - gen} cancel={cancellation.is_set()}"))
        _change_rain(s, bus, "on")
        assert order == ["refresh gen+1 cancel=True"]

    def test_a_contact_that_opens_is_evaluated_at_once(self):
        s, bus = _contact_scenario()
        gen = s.coord._dispatch_generation
        _change_contact(s, bus, "off", "on")
        assert (s.coord.async_refresh.call_count, s.coord.async_request_refresh.call_count) == (1, 0)
        assert s.coord._dispatch_generation == gen + 1

    @pytest.mark.parametrize("old,new", [("on", "off"), ("off", "unavailable"), ("unavailable", "off")])
    def test_a_contact_that_closes_or_goes_unknown_stays_debounced(self, old, new):
        s, bus = _contact_scenario()
        _change_contact(s, bus, old, new)
        assert (s.coord.async_refresh.call_count, s.coord.async_request_refresh.call_count) == (0, 1)

    def test_a_flapping_sensor_costs_one_running_refresh_and_one_follow_up(self):
        s, bus = _listener_scenario()
        runs: list[str] = []

        async def main():
            gate = asyncio.Event()

            async def refresh():
                runs.append("start")
                if len(runs) == 1:
                    await gate.wait()
                runs.append("end")

            async def debounced():
                runs.append("debounced")

            s.coord.async_refresh = refresh
            s.coord.async_request_refresh = debounced
            s.entry.async_create_background_task = lambda hass, coro, name: asyncio.ensure_future(coro)
            for raw in ("on", "off", "on", "off", "on", "off", "on"):
                _change_rain(s, bus, raw)
            await asyncio.sleep(0.05)
            assert [r for r in runs if r != "debounced"] == ["start"]   # one refresh is running
            gate.set()
            await asyncio.gather(*s.coord._background_tasks)

        asyncio.run(main())
        assert [r for r in runs if r != "debounced"] == ["start", "end", "start", "end"]  # one follow-up
        stats = s.coord._refresh_stats
        assert (stats["immediate"], stats["coalesced"]) == (4, 3)

    def test_nothing_is_requested_once_the_coordinator_unloads(self):
        s, bus = _listener_scenario()
        s.coord._unloading = True
        _change_rain(s, bus, "on")
        assert s.coord.async_refresh.call_count == 0 and s.coord.async_request_refresh.call_count == 0

    def test_setting_the_listeners_up_twice_leaves_one_subscription(self):
        s, bus = _contact_scenario()
        with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
            s.coord.async_setup_contact_listeners(s.entry)
            s.coord.async_setup_contact_listeners(s.entry)
        assert len(bus.subs.get(_CONTACT, [])) == 1
        s.coord.async_teardown_contact_listeners()
        s.coord.async_teardown_contact_listeners()
        assert bus.subs.get(_CONTACT, []) == []


# ---------------------------------------------------------------------------
# A6 -- safety release holds across a restart
# ---------------------------------------------------------------------------


class _FakeHoldStore:
    """Stands in for the storage behind the safety holds."""

    def __init__(self, payload=None, *, fail_save=False) -> None:
        self.payload = payload
        self.scheduled: list[dict] = []
        self.saved: list[dict] = []
        self.removed = 0
        self.fail_save = fail_save

    async def async_load(self):
        return self.payload

    def schedule_save(self, payload) -> bool:
        if self.fail_save:
            raise RuntimeError("disk full")
        self.scheduled.append(payload)
        return True

    async def async_save_now(self, payload) -> bool:
        self.saved.append(payload)
        return True

    async def async_remove(self) -> None:
        self.removed += 1


def _restart(previous: "_Scenario", **kw) -> "_Scenario":
    """A fresh coordinator (HA restart) that finds what the previous one stored."""
    store = _FakeHoldStore(previous.coord._safety_hold_store.scheduled[-1])
    s = _Scenario(AWNING, **kw)
    s.coord._safety_hold_store = store
    return s


def _storing(s: "_Scenario") -> "_Scenario":
    s.coord._safety_hold_store = _FakeHoldStore()
    return s


class TestA6SafetyHoldRecovery:
    def test_a_latched_rain_hold_is_stored(self):
        s = _storing(_Scenario(AWNING))
        s.set_rain(True)
        s.cycle(0)
        stored = s.coord._safety_hold_store.scheduled[-1]
        assert list(stored["holds"]["rain"]) == ["w1"]

    def test_nothing_is_written_while_no_hold_is_latched(self):
        s = _storing(_Scenario(AWNING))
        s.cycle(0)
        s.cycle(1)
        assert s.coord._safety_hold_store.scheduled == []

    def test_at_most_one_write_is_scheduled_per_cycle(self):
        s = _storing(_Scenario(AWNING))
        s.set_rain(True)
        for minute in (0, 1, 2):
            s.cycle(minute)
        assert len(s.coord._safety_hold_store.scheduled) <= 3

    def test_restart_inside_the_dry_cooldown_keeps_the_awning_retracted(self):
        first = _storing(_Scenario(AWNING))
        first.set_rain(True)
        first.cycle(0)
        second = _restart(first, cover_position=0)       # sensor reads dry again, 10 min later
        data = second.cycle(10)
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert second.diag(data).tier_decided_by == "RainSafeHold"
        assert all(pos == 0 for _cover, pos in second.calls)   # never an extend command
        assert second.coord._safety_hold_stats["restored"] == 1

    def test_without_the_stored_hold_the_restart_would_release_at_once(self):
        # the contrast that proves the storage is what keeps the hold
        s = _Scenario(AWNING, cover_position=0)
        assert _state_of(s.cycle(10)) is not ShadingState.RAIN_SAFE

    def test_restart_with_the_rain_sensor_unavailable_keeps_the_hold(self):
        first = _storing(_Scenario(AWNING))
        first.set_rain(True)
        first.cycle(0)
        second = _restart(first, cover_position=0)
        second.hass.states.set(_RAIN, "unavailable")
        data = second.cycle(90)                            # long after the cooldown, no confirmation
        assert _state_of(data) is ShadingState.RAIN_SAFE
        assert all(pos == 0 for _cover, pos in second.calls)

    def test_restart_after_the_cooldown_with_a_confirming_dry_sensor_releases(self):
        first = _storing(_Scenario(AWNING))
        first.set_rain(True)
        first.cycle(0)
        second = _restart(first, cover_position=0)
        assert _state_of(second.cycle(45)) is not ShadingState.RAIN_SAFE

    def test_a_hold_older_than_the_limit_is_not_restored_even_with_an_unavailable_sensor(self):
        first = _storing(_Scenario(AWNING))
        first.set_rain(True)
        first.cycle(0)
        second = _restart(first, cover_position=0)
        second.hass.states.set(_RAIN, "unavailable")
        data = second.cycle(7 * 60)                        # seven hours later
        assert _state_of(data) is not ShadingState.RAIN_SAFE
        assert second.coord._safety_hold_stats["expired"] == 1

    def test_a_storm_hold_is_restored_and_wind_below_the_threshold_does_not_release_it(self):
        first = _storing(TestA3WindWiring._scenario(AWNING))
        first.set_wind("25")
        first.cycle(0)
        stored = first.coord._safety_hold_store.scheduled[-1]
        assert "w1" in stored["holds"]["storm"]
        second = TestA3WindWiring._scenario(AWNING)
        second.coord._safety_hold_store = _FakeHoldStore(stored)
        second.set_wind("5")
        data = second.cycle(5)                             # calm again, inside the 10 minute hold
        assert _state_of(data) is ShadingState.STORM_SAFE
        assert second.diag(data).tier_decided_by == "StormSafeHold"

    def test_a_wind_hold_is_not_restored_when_wind_protection_is_off_for_the_window(self):
        first = _storing(TestA3WindWiring._scenario(AWNING))
        first.set_wind("16")
        first.cycle(0)
        stored = first.coord._safety_hold_store.scheduled[-1]
        second = TestA3WindWiring._scenario(AWNING, wind_protection_enabled=False)
        second.coord._safety_hold_store = _FakeHoldStore(stored)
        second.set_wind("5")
        data = second.cycle(5)
        assert _state_of(data) is not ShadingState.WIND_SAFE
        assert second.coord._safety_hold_stats["protection_off"] >= 1

    def test_the_first_cycle_restores_exactly_once(self):
        first = _storing(_Scenario(AWNING))
        first.set_rain(True)
        first.cycle(0)
        second = _restart(first, cover_position=0)
        second.cycle(10)
        store = second.coord._safety_hold_store
        store.payload = None                               # a later load would restore nothing
        second.cycle(11)
        assert second.coord._safety_hold_stats["restored"] == 1

    def test_unload_writes_the_current_holds_now(self):
        s = _storing(_Scenario(AWNING))
        s.set_rain(True)
        s.cycle(0)
        with s._clock(0):
            asyncio.run(s.coord.async_flush_safety_holds())
        assert list(s.coord._safety_hold_store.saved[-1]["holds"]["rain"]) == ["w1"]

    def test_a_storage_failure_never_breaks_the_evaluation(self):
        s = _Scenario(AWNING)
        s.coord._safety_hold_store = _FakeHoldStore(fail_save=True)
        s.set_rain(True)
        data = s.cycle(0)
        assert _state_of(data) is ShadingState.RAIN_SAFE

    def test_an_unreadable_stored_payload_is_ignored(self):
        s = _Scenario(AWNING, cover_position=0)
        s.coord._safety_hold_store = _FakeHoldStore({"version": 7, "junk": True})
        assert _state_of(s.cycle(10)) is not ShadingState.RAIN_SAFE


# ---------------------------------------------------------------------------
# A6 -- a silent cover: downgrade, probation, recovery, no false manual override
# ---------------------------------------------------------------------------


class TestA6SilentCover:
    def _timed_out_zone(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        s.cycle(0)                                            # cover.a never answers: timeout
        assert "cover.a" in s.coord._completion_downgraded
        return s

    def test_the_timeout_remembers_where_the_silent_cover_stood(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        assert s.coord._silent_cover_baseline["cover.a"] == 0
        assert s.coord._completion_recovery_stats["downgraded"] == 1

    def test_a_silent_cover_that_did_not_move_is_not_a_manual_override(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        data = s.cycle(10)                                    # cover.a still at 0
        assert s.diag(data).manual_override_active is not True
        assert s.calls_for("cover.a")[-1] == 50 and len(s.calls_for("cover.a")) >= 1
        assert s.calls_for("cover.b") == [50]                 # the group goes on by estimate

    def test_a_cover_that_was_really_moved_by_someone_is_still_an_override(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        s.set_cover_position(90, cover="cover.a")             # a person moved it elsewhere
        data = s.cycle(10)
        assert s.diag(data).manual_override_active is True

    def test_a_downgraded_cover_that_answers_again_is_trusted_again(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        before = len(s.calls_for("cover.a"))

        async def move(domain, service, data, **kw):
            if service == "set_cover_position":
                s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        s.cycle(10)                                           # now the cover reports the target
        assert "cover.a" not in s.coord._completion_downgraded
        assert s.coord._completion_recovery_stats["recovered"] == 1
        assert before >= 1

    def test_feedback_is_tried_again_after_the_probation(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        now = {"t": _coord_mod._monotonic()}
        monkeypatch.setattr(_coord_mod, "_monotonic", lambda: now["t"])
        s.coord._completion_downgraded["cover.a"] = now["t"]
        assert s.coord._feedback_trusted("cover.a", True) is False
        now["t"] += _coord_mod._COMPLETION_DOWNGRADE_S + 1
        assert s.coord._feedback_trusted("cover.a", True) is True
        assert s.coord._completion_recovery_stats["retried"] == 1
        assert "cover.a" not in s.coord._silent_cover_baseline

    def test_the_probation_is_minutes_not_hours(self):
        assert _coord_mod._COMPLETION_DOWNGRADE_S <= 3600.0

    def test_a_reload_forgets_the_downgrade_and_tries_the_cover_again_without_replaying_the_plan(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        sent = len(s.calls)
        fresh = _two_cover_zone(hass=s.hass, serial=s.serial)  # rebuilt coordinator
        assert fresh.coord._completion_downgraded == {}
        fresh.set_cover_position(50, cover="cover.a")
        fresh.set_cover_position(50, cover="cover.b")
        fresh.cycle(30)
        assert len(s.calls) == sent                           # nothing from the old plan was sent again

    def test_another_zone_keeps_working_while_one_cover_is_silent(self, monkeypatch):
        s = self._timed_out_zone(monkeypatch)
        other = _Scenario(AWNING, covers=["cover.z"], cover_position=0, window_id="wz", zone_id="zz",
                          hass=s.hass, serial=s.serial)
        other.coord.shade_position_defaults = s.coord.shade_position_defaults
        other.cycle(1)
        assert other.calls_for("cover.z") == [50]


class TestA6LifecycleDiagnosticsAndRename:
    def test_diagnostics_are_counts_only_and_reflect_the_state(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        s.cycle(0)                                            # cover.a never answers
        diag = s.coord.lifecycle_diagnostics()
        assert diag["completion_feedback"]["downgraded_now"] == 1
        assert 0 < diag["completion_feedback"]["max_remaining_s"] <= _coord_mod._COMPLETION_DOWNGRADE_S
        assert diag["unloading"] is False and diag["background_tasks"] >= 0
        assert set(diag["listeners_active"]) == {"presence", "contact", "rain", "wind", "sun", "ownership"}
        assert diag["safety_holds"]["latched"] == {"storm": 0, "wind": 0, "rain": 0}
        text = json.dumps(diag)
        assert "cover." not in text and "binary_sensor" not in text      # no ids

    def test_only_active_safety_holds_are_counted_as_latched(self):
        s = _Scenario(AWNING, extra=[
            _Win("w2", SCREEN, ["cover.w2"], rain_protection_enabled=False)])
        s.set_rain(True)
        s.cycle(0)
        holds = s.coord._rain_holds
        expected = sum(1 for h in holds.values() if h.is_held)
        assert len(holds) == 2 and expected == 1          # w2 is tracked, not held
        assert s.coord.lifecycle_diagnostics()["safety_holds"]["latched"] == {
            "storm": 0, "wind": 0, "rain": 1}

    def test_diagnostics_show_the_shutdown_reason_and_cancelled_tasks(self):
        s = _two_cover_zone()
        s.cycle(0)
        asyncio.run(s.coord.async_shutdown())
        diag = s.coord.lifecycle_diagnostics()
        assert diag["unloading"] is True
        assert diag["lifecycle"]["shutdowns"] == 1 and diag["lifecycle"]["last_shutdown_reason"] == "unload"
        assert "background_tasks_cancelled" in diag["lifecycle"]

    def test_a_rename_ends_the_plan_and_forgets_the_old_id(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        s.cycle(0)
        generation = s.coord._dispatch_generation
        assert s.coord.async_invalidate_for_cover_identity_change("cover.a", "cover.a_new") == 1
        assert s.coord._dispatch_generation == generation + 1
        assert "cover.a" not in s.coord._completion_downgraded
        assert "cover.a" not in s.coord._silent_cover_baseline
        assert s.coord.lifecycle_diagnostics()["lifecycle"]["cover_renames"] == 1

    def test_a_rename_of_a_cover_the_zone_does_not_command_changes_nothing(self):
        s = _two_cover_zone()
        generation = s.coord._dispatch_generation
        assert s.coord.async_invalidate_for_cover_identity_change("cover.elsewhere", "cover.x") == 0
        assert s.coord._dispatch_generation == generation


class TestGlareAfterRestartWaitsForTheSolarSensor:
    """After a restart the startup grace covers exactly one cycle and does not look
    at the solar sensor.  With a configured sensor that has not reported yet, the
    weather estimate must not start glare shading for up to two minutes."""

    _SOLAR = "sensor.solar"

    def _boot(self, monkeypatch, *, sensor: bool = True, hardware=ROLLER, cover_position: int = 100):
        self.clock = {"t": 1000.0}
        monkeypatch.setattr(_coord_mod, "_monotonic", lambda: self.clock["t"])
        s = _Scenario(hardware, cover_position=cover_position)
        # Low sun in the window's sector: glare fires, solar shading does not.
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=20.0)
        if sensor:
            s.coord._solar_radiation_sensor_id = self._SOLAR
            s.hass.states.set(self._SOLAR, "unavailable")
        s.coord._startup_cycles_remaining = _coord_mod.STARTUP_GRACE_CYCLES
        return s

    def _cycle(self, s, seconds: float):
        self.clock["t"] = 1000.0 + seconds
        return s.diag(s.cycle(seconds / 60))

    def test_the_estimate_does_not_shade_once_the_startup_grace_is_over(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        assert s.coord._startup_cycles_remaining == 0
        assert self._cycle(s, 30).tier_decided_by == "SolarSensorPending:hold"
        assert s.position_calls == []

    def test_a_shaded_window_is_not_opened_while_waiting(self, monkeypatch):
        s = self._boot(monkeypatch, cover_position=10)
        self._cycle(s, 0)
        self._cycle(s, 30)
        assert s.position_calls == []

    def test_the_estimate_is_used_again_after_two_minutes(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        assert self._cycle(s, 119).tier_decided_by == "SolarSensorPending:hold"
        assert self._cycle(s, 120).tier_decided_by == "GlareEvaluator"
        assert len(s.position_calls) == 1

    def test_the_first_reading_ends_the_wait_for_good(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        s.hass.states.set(self._SOLAR, "0")
        assert self._cycle(s, 20).tier_decided_by == "TierOrchestrator:fallback"
        s.hass.states.set(self._SOLAR, "unavailable")
        assert self._cycle(s, 40).tier_decided_by == "GlareEvaluator"

    def test_a_measured_value_starts_glare_at_once(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        s.hass.states.set(self._SOLAR, "120")
        assert self._cycle(s, 20).tier_decided_by == "GlareEvaluator"
        assert len(s.position_calls) == 1

    def test_without_a_configured_sensor_nothing_changes(self, monkeypatch):
        s = self._boot(monkeypatch, sensor=False)
        self._cycle(s, 0)
        assert self._cycle(s, 30).tier_decided_by == "GlareEvaluator"
        assert len(s.position_calls) == 1

    def test_rain_and_night_act_during_the_wait(self, monkeypatch):
        s = self._boot(monkeypatch, hardware=AWNING, cover_position=60)
        s.set_rain(True)
        self._cycle(s, 0)
        assert s.position_calls == [0]
        n = self._boot(monkeypatch)
        n.night()
        self._cycle(n, 0)
        assert self._cycle(n, 30).tier_decided_by == "NightEvaluator"
        assert len(n.position_calls) == 1

    def test_the_state_machine_keeps_its_state_during_the_wait(self, monkeypatch):
        # The hold carries OPEN as shading state but sent no command.
        s = self._boot(monkeypatch, cover_position=10)
        s.coord._current_states["w1"] = ShadingState.STRONG_SHADE
        self._cycle(s, 0)
        self.clock["t"] = 1030.0
        data = s.cycle(0.5)
        assert s.diag(data).tier_decided_by == "SolarSensorPending:hold"
        assert s.state(data) is ShadingState.STRONG_SHADE

    # -- morning opening during the wait ----------------------------------------
    def _boot_night(self, monkeypatch, *, cover_position: int = 0, morning_ha: int = 70):
        s = self._boot(monkeypatch, cover_position=cover_position)
        s.coord._lifecycle_config = replace(s.coord._lifecycle_config, morning_position=morning_ha)
        s.coord._current_states["w1"] = ShadingState.NIGHT_CLOSED
        self.lifecycle = LifecycleState.NIGHT
        monkeypatch.setattr(s.coord.lifecycle_engine, "get_lifecycle_state",
                            lambda *a, **k: self.lifecycle)
        self._cycle(s, 0)
        self.lifecycle = LifecycleState.MORNING
        return s

    def test_a_morning_opening_waits_and_glare_then_shades_without_opening_first(self, monkeypatch):
        s = self._boot_night(monkeypatch)
        assert self._cycle(s, 30).tier_decided_by == "SolarSensorPending:hold"
        self.lifecycle = LifecycleState.DAY
        assert self._cycle(s, 60).tier_decided_by == "SolarSensorPending:hold"
        assert s.position_calls == []
        s.hass.states.set(self._SOLAR, "120")
        assert self._cycle(s, 90).tier_decided_by == "GlareEvaluator"
        assert len(s.position_calls) == 1 and s.position_calls[0] < 70

    def test_a_morning_opening_is_made_up_for_when_the_sensor_reports_no_glare(self, monkeypatch):
        s = self._boot_night(monkeypatch)
        self._cycle(s, 30)
        self.lifecycle = LifecycleState.DAY
        self._cycle(s, 60)
        s.hass.states.set(self._SOLAR, "0")
        assert self._cycle(s, 90).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == [70]                       # the configured morning position

    def test_a_morning_move_that_does_not_open_is_not_held(self, monkeypatch):
        s = self._boot_night(monkeypatch, cover_position=100)
        assert self._cycle(s, 30).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == [70]

    # -- the end of the wait triggers an evaluation -------------------------------
    def _attach(self, s, monkeypatch):
        bus, timers = _FakeBus(), []

        def call_later(hass, delay, action):
            timer = SimpleNamespace(delay=delay, action=action, active=True)
            timers.append(timer)
            return lambda: setattr(timer, "active", False)

        monkeypatch.setattr(_coord_mod, "async_track_state_change_event", bus.track)
        monkeypatch.setattr(_coord_mod, "async_call_later", call_later)
        s.coord.async_request_refresh = MagicMock(return_value=None)
        s.coord.async_setup_solar_sensor_wait(_make_entry())
        return bus, timers

    def _report(self, s, bus, raw):
        old = s.hass.states.get(self._SOLAR)
        s.hass.states.set(self._SOLAR, raw)
        bus.fire(self._SOLAR, old, s.hass.states.get(self._SOLAR))

    def test_the_first_value_requests_exactly_one_evaluation(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        bus, timers = self._attach(s, monkeypatch)
        self._report(s, bus, "unknown")
        assert s.coord.async_request_refresh.call_count == 0
        self._report(s, bus, "120")
        self._report(s, bus, "130")
        assert s.coord.async_request_refresh.call_count == 1
        assert bus.active(self._SOLAR) == 0 and not timers[0].active

    def test_the_time_limit_requests_an_evaluation_and_ends_the_wait(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        self.clock["t"] = 1005.0
        bus, timers = self._attach(s, monkeypatch)
        assert timers[0].delay == pytest.approx(115.0)        # counted from the start
        timers[0].action(None)
        assert s.coord.async_request_refresh.call_count == 1
        assert bus.active(self._SOLAR) == 0
        # Also when the timer runs a moment before the limit by the clock.
        assert self._cycle(s, 119.9).tier_decided_by == "GlareEvaluator"

    def test_a_value_that_arrived_before_the_subscription_is_not_missed(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        s.hass.states.set(self._SOLAR, "120")
        bus, timers = self._attach(s, monkeypatch)
        assert s.coord.async_request_refresh.call_count == 1
        assert bus.active(self._SOLAR) == 0 and timers == []

    @pytest.mark.parametrize("sensor", [True, False], ids=["already_reported", "no_sensor"])
    def test_nothing_is_armed_without_a_wait(self, monkeypatch, sensor):
        s = self._boot(monkeypatch, sensor=sensor)
        if sensor:
            s.hass.states.set(self._SOLAR, "5")
        self._cycle(s, 0)
        bus, timers = self._attach(s, monkeypatch)
        assert bus.registered == 0 and timers == []
        assert s.coord.async_request_refresh.call_count == 0

    def test_unload_leaves_no_listener_and_no_timer(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._cycle(s, 0)
        bus, timers = self._attach(s, monkeypatch)
        asyncio.run(s.coord.async_shutdown())
        s.coord.async_teardown_solar_sensor_wait()
        s.coord.async_teardown_solar_sensor_wait()            # idempotent
        assert bus.active(self._SOLAR) == 0 and not timers[0].active
        assert s.coord.async_request_refresh.call_count == 0


class TestManualMoveDuringAHold:
    """A hold sends no command and has no target of its own.  A cover moved by hand
    meanwhile must still become a manual override, also while no command of this
    coordinator exists yet (after a restart), and only for a movement that really
    happened between two evaluations."""

    _KINDS = ["SolarSensorPending:hold", "PresenceUncertain:hold"]

    def _boot(self, monkeypatch, kind, *, cover_position: int = 100, state: str = "open"):
        self.clock = {"t": 1000.0}
        monkeypatch.setattr(_coord_mod, "_monotonic", lambda: self.clock["t"])
        s = _Scenario(ROLLER, cover_position=cover_position)
        s.set_cover_position(cover_position, state=state)
        if kind == "SolarSensorPending:hold":
            s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=20.0)
            s.coord._solar_radiation_sensor_id = "sensor.solar"
            s.hass.states.set("sensor.solar", "unavailable")
        else:
            self._presence_hold(s)
        return s

    @staticmethod
    def _presence_hold(s):
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        s.coord._presence_uncertain = lambda: True

    def _cycle(self, s, seconds: float):
        self.clock["t"] = 1000.0 + seconds
        return s.diag(s.cycle(seconds / 60))

    def _end_hold(self, s, kind):
        if kind == "SolarSensorPending:hold":
            s.hass.states.set("sensor.solar", "120")          # glare wants to shade
        else:
            s.coord._presence_uncertain = lambda: False        # the fallback wants to open

    @pytest.mark.parametrize("kind", _KINDS)
    def test_a_manual_move_is_recognised_and_respected_after_the_hold(self, monkeypatch, kind):
        s = self._boot(monkeypatch, kind)
        self._cycle(s, 0)
        assert self._cycle(s, 20).tier_decided_by == kind
        s.set_cover_position(60)
        self._cycle(s, 40)                                    # follow-up cycle inside the hold
        assert self._cycle(s, 60).manual_override_active
        self._end_hold(s, kind)
        assert self._cycle(s, 80).manual_override_active
        assert s.position_calls == []

    @pytest.mark.parametrize("kind", _KINDS)
    def test_a_cover_that_stands_still_is_no_override(self, monkeypatch, kind):
        s = self._boot(monkeypatch, kind, cover_position=40)
        for t in (0, 20, 40, 60):
            assert not self._cycle(s, t).manual_override_active
        self._end_hold(s, kind)
        self._cycle(s, 80)
        assert len(s.position_calls) == 1

    @pytest.mark.parametrize("kind", _KINDS)
    def test_a_travel_that_was_running_at_the_start_is_no_override(self, monkeypatch, kind):
        # Reload while a cover is still moving on a command of the previous instance.
        s = self._boot(monkeypatch, kind, cover_position=70, state="closing")
        self._cycle(s, 0)
        s.set_cover_position(30)
        for t in (20, 40):
            assert not self._cycle(s, t).manual_override_active

    def test_an_expired_override_is_not_renewed_by_the_old_position(self, monkeypatch):
        s = _Scenario(ROLLER, cover_position=100)
        s.coord._override_release_strategy = OverrideReleaseStrategy.DURATION
        s.coord._override_duration_min = 30
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=20.0)
        s.cycle(0)
        assert len(s.position_calls) == 1                     # an own command exists
        s.set_cover_position(s.position_calls[0])
        s.cycle(5)
        s.set_cover_position(100)
        s.cycle(10)
        assert s.diag(s.cycle(15)).manual_override_active
        self._presence_hold(s)
        s.cycle(45)
        for minute in (50, 55, 60):
            d = s.diag(s.cycle(minute))
            assert d.tier_decided_by == "PresenceUncertain:hold"
            assert not d.manual_override_active


class TestManualMoveBeforeTheFirstSunData:
    """Without sun data a window is not evaluated at all.  When the sun is missing
    from the start on, a cover moved by hand meanwhile must still be recognised once
    the sun is there, before any command could move it away."""

    @staticmethod
    def _boot(monkeypatch, *, cover_position: int = 100, state: str = "open",
              solar_sensor: bool = False):
        _fake_time_completion(monkeypatch)
        s = _Scenario(ROLLER)
        s.set_cover_position(cover_position, state=state)
        s.hass.states.set("sun.sun", "unavailable")
        if solar_sensor:
            s.coord._solar_radiation_sensor_id = "sensor.solar"
            s.hass.states.set("sensor.solar", "unavailable")
        s.cycle(0)
        return s

    @staticmethod
    def _sun_returns(s):                                      # glare wants to shade
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=20.0)

    def test_a_manual_move_is_recognised_and_respected_when_the_sun_is_there(self, monkeypatch):
        s = self._boot(monkeypatch)
        s.set_cover_position(60)
        s.cycle(5)
        s.cycle(10)
        self._sun_returns(s)
        for minute in (15, 20, 25):
            assert s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == []

    def test_a_manual_move_is_recognised_when_the_solar_sensor_is_still_awaited(self, monkeypatch):
        s = self._boot(monkeypatch, solar_sensor=True)
        s.set_cover_position(60)
        s.cycle(5)
        self._sun_returns(s)
        d = s.diag(s.cycle(10))
        assert d.tier_decided_by == "SolarSensorPending:hold"
        assert d.manual_override_active

    def test_a_cover_that_stands_still_is_no_override(self, monkeypatch):
        s = self._boot(monkeypatch)
        s.cycle(5)
        self._sun_returns(s)
        assert not s.diag(s.cycle(10)).manual_override_active
        assert len(s.position_calls) == 1

    def test_a_travel_that_was_running_at_the_start_is_no_override(self, monkeypatch):
        s = self._boot(monkeypatch, cover_position=70, state="closing")
        s.set_cover_position(30)
        s.cycle(5)
        self._sun_returns(s)
        assert not s.diag(s.cycle(10)).manual_override_active


class TestOwnMoveWhileASiblingCoverFails:
    """Two covers in one window: one command fails, the other cover carries its command
    out.  That travel is our own and must not become a manual override, while a real
    movement by hand is still recognised."""

    @staticmethod
    def _boot(*, failing: str = "cover.b"):
        s = _two_cover_zone()

        async def move(domain, service, data, **kw):
            if data["entity_id"] == failing:
                raise RuntimeError("no answer")
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        return s

    def _first_command(self, **kw):
        s = self._boot(**kw)
        assert not s.diag(s.cycle(0)).manual_override_active
        assert s.calls_for("cover.a") == [50] and s.calls_for("cover.b") == [50]
        return s

    @staticmethod
    def _new_target(s, ha: int):
        s.coord.shade_position_defaults = ShadePositionDefaults(
            light_shade_position=ha, normal_shade_position=ha, strong_shade_position=ha)

    @staticmethod
    def _hold(s):
        s.coord._presence_uncertain = lambda: True
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)

    def test_a_new_target_in_normal_operation_is_no_override(self):
        s = self._first_command()
        self._new_target(s, 80)
        assert not s.diag(s.cycle(5)).manual_override_active

    def test_a_hold_right_after_the_command_is_no_override(self):
        s = self._first_command()
        self._hold(s)
        for minute in (5, 10):
            d = s.diag(s.cycle(minute))
            assert d.tier_decided_by == "PresenceUncertain:hold"
            assert not d.manual_override_active

    def test_the_failed_cover_that_stands_still_is_no_override(self):
        s = self._first_command(failing="cover.a")
        self._new_target(s, 80)
        assert not s.diag(s.cycle(5)).manual_override_active

    def test_a_safety_command_with_a_failing_sibling_is_no_override_afterwards(self):
        s = self._boot()
        for cover in ("cover.a", "cover.b"):
            s.set_cover_position(50, cover=cover)
        self._new_target(s, 50)
        s.cycle(0)
        s.set_wind(30)
        s.cycle(5)
        assert s.calls_for("cover.a") == [0]
        s.set_wind(0)
        for minute in range(10, 100, 5):
            assert not s.diag(s.cycle(minute)).manual_override_active
        assert s.calls_for("cover.a")[-1] == 50                 # normal operation resumed

    @pytest.mark.parametrize("during", ["new_target", "hold"])
    def test_a_move_by_hand_is_still_recognised(self, during):
        s = self._first_command()
        s.set_cover_position(20, cover="cover.a")
        if during == "hold":
            self._hold(s)
        else:
            self._new_target(s, 80)
        assert s.diag(s.cycle(5)).manual_override_active
        sent = len(s.calls_for("cover.a"))
        s.cycle(10)
        assert len(s.calls_for("cover.a")) == sent

    # -- what the other covers of the window may still receive -------------------

    def _morning(self, monkeypatch, *, failing: str | None = "cover.b",
                 unavailable: str | None = None):
        """Both covers closed at night; at the change to morning one command fails."""
        s = self._boot(failing=failing)
        if unavailable is not None:
            s.hass.states.set(unavailable, "unavailable")
        s.coord._lifecycle_config = replace(s.coord._lifecycle_config, morning_position=70)
        s.coord._current_states["w1"] = ShadingState.NIGHT_CLOSED
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        self.lifecycle = LifecycleState.MORNING
        monkeypatch.setattr(s.coord.lifecycle_engine, "get_lifecycle_state",
                            lambda *a, **k: self.lifecycle)
        assert s.diag(s.cycle(0)).tier_decided_by == "MorningEvaluator"
        self.lifecycle = LifecycleState.DAY
        return s

    @pytest.mark.parametrize("moved, failing", [("cover.a", "cover.b"), ("cover.b", "cover.a")])
    def test_the_moved_cover_keeps_the_morning_position_for_the_hold_time(
        self, monkeypatch, moved, failing,
    ):
        s = self._morning(monkeypatch, failing=failing)
        for minute in range(5, 60, 5):
            s.cycle(minute)
        assert s.calls_for(moved) == [70]
        assert len(s.calls_for(failing)) > 1                    # still served
        for minute in (60, 65, 70):
            s.cycle(minute)
        assert s.calls_for(moved) == [70, 100]                  # and not held any longer

    def test_the_hold_time_is_the_one_of_a_cycle_without_a_failure(self, monkeypatch):
        s = self._morning(monkeypatch, failing=None)
        for minute in range(5, 75, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == s.calls_for("cover.b") == [70, 100]

    def test_the_hold_survives_the_recovery_of_the_failed_cover(self, monkeypatch):
        s = self._morning(monkeypatch)

        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call.side_effect = move
        for minute in range(5, 60, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == [70]
        assert s.calls_for("cover.b") == [70, 70]

    def test_a_stronger_protection_ends_the_hold_of_the_morning_position(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)
        s.cycle(5)
        assert s.calls_for("cover.a") == [70, 50]

    def test_the_cooldown_applies_to_the_moved_cover_only(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)
        s.cycle(1)                                              # inside the 3 minutes
        assert s.calls_for("cover.a") == [70]
        assert s.calls_for("cover.b") == [70, 50]
        s.cycle(4)
        assert s.calls_for("cover.a") == [70, 50]

    def test_safety_is_neither_held_nor_throttled(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.set_wind(30)
        s.cycle(1)
        assert s.calls_for("cover.a") == [70, 0]
        assert s.calls_for("cover.b") == [70, 0]

    # -- the failed cover still gets its morning position ------------------------

    def _recover(self, s):
        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call.side_effect = move

    def test_the_failed_cover_gets_the_morning_position_first(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.cycle(5)
        assert s.calls_for("cover.b") == [70, 70]
        self._recover(s)
        for minute in range(10, 65, 5):
            s.cycle(minute)
        assert s.calls_for("cover.b") == [70, 70, 70]
        for minute in range(65, 80, 5):
            s.cycle(minute)
        assert s.calls_for("cover.b") == [70, 70, 70, 100]
        assert s.calls_for("cover.a") == [70, 100]

    @pytest.mark.parametrize("away", ["cover.a", "cover.b"])
    def test_an_unavailable_cover_gets_the_morning_position_first(self, monkeypatch, away):
        s = self._morning(monkeypatch, failing=None, unavailable=away)
        assert s.calls_for(away) == []
        s.cycle(5)
        s.set_cover_position(0, cover=away)
        for minute in range(10, 60, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == s.calls_for("cover.b") == [70]
        for minute in range(60, 80, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == s.calls_for("cover.b") == [70, 100]

    @pytest.mark.parametrize("why", ["failing", "unavailable"])
    def test_a_cover_that_stays_away_does_not_hold_the_others_back(self, monkeypatch, why):
        s = self._morning(monkeypatch, **{"failing": None, why: "cover.b"})
        for minute in range(5, 75, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == [70, 100]

    def test_a_protection_ends_the_retry_for_good(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)
        s.cycle(5)
        assert s.calls_for("cover.b") == [70, 50]
        self._recover(s)
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        for minute in range(10, 60, 5):
            s.cycle(minute)
        assert 70 not in s.calls_for("cover.b")[1:]

    def test_a_storm_during_the_retry_is_served_at_once(self, monkeypatch):
        s = self._morning(monkeypatch)
        s.cycle(5)
        s.set_wind(30)
        s.cycle(6)
        assert s.calls_for("cover.b") == [70, 70, 0]

    @pytest.mark.parametrize("mode", [None, WindowBehaviorMode.ABSENCE_AND_SCHEDULE])
    def test_a_single_failed_cover_gets_the_morning_position_first(self, monkeypatch, mode):
        s = _Scenario(ROLLER, cover_position=0)
        if mode is not None:
            s.coord.windows["w1"] = replace(s.coord.windows["w1"], behavior_mode=mode)
        s.coord._lifecycle_config = replace(s.coord._lifecycle_config, morning_position=70)
        s.coord._current_states["w1"] = ShadingState.NIGHT_CLOSED
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        lifecycle = LifecycleState.MORNING
        monkeypatch.setattr(s.coord.lifecycle_engine, "get_lifecycle_state",
                            lambda *a, **k: lifecycle)
        s.hass.services.async_call = AsyncMock(side_effect=RuntimeError("no answer"))
        s.cycle(0)
        lifecycle = LifecycleState.DAY
        self._recover(s)
        for minute in range(5, 60, 5):
            s.cycle(minute)
        assert s.position_calls == [70, 70]


class TestTheSunLeavingTheWindowEndsTheHoldTime:
    """Solar shading may be released before the hold time is over once the sun has
    geometrically left the window.  The evaluation allows it, so the check right before
    the command is sent must not take it back."""

    _SOLAR = "sensor.solar"

    def _shaded(self, *, covers=("cover.a",)):
        s = _Scenario(ROLLER, cover_position=100, covers=covers)
        s.coord._solar_radiation_sensor_id = self._SOLAR
        s.hass.states.set(self._SOLAR, "800")
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)

        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        s.cycle(0)
        for cover in covers:
            assert s.calls_for(cover) == [10]
        return s

    @staticmethod
    def _sun_leaves(s):
        s.hass.states.set("sun.sun", "above_horizon", azimuth=300.0, elevation=30.0)

    @pytest.mark.parametrize("covers", [("cover.a",), ("cover.a", "cover.b")])
    def test_every_cover_opens_without_waiting_for_the_hold_time(self, covers):
        s = self._shaded(covers=covers)
        self._sun_leaves(s)
        assert s.diag(s.cycle(10)).tier_decided_by == "TierOrchestrator:fallback"
        for cover in covers:
            assert s.calls_for(cover) == [10, 100]

    def test_less_sun_at_the_window_does_not_end_it(self):
        s = self._shaded()
        s.hass.states.set(self._SOLAR, "0")
        for minute in range(5, 60, 5):
            assert s.diag(s.cycle(minute)).tier_decided_by == "TierOrchestrator:fallback"
        assert s.calls_for("cover.a") == [10]
        s.cycle(60)
        assert s.calls_for("cover.a") == [10, 100]

    def test_the_cooldown_still_applies(self):
        s = self._shaded()
        self._sun_leaves(s)
        s.cycle(1)
        assert s.calls_for("cover.a") == [10]

    def test_a_storm_is_neither_held_nor_throttled(self):
        s = self._shaded()
        self._sun_leaves(s)
        s.set_wind(30)
        assert s.diag(s.cycle(1)).tier_decided_by == "StormEvaluator"
        assert s.calls_for("cover.a") == [10, 100]              # a shutter is raised


class TestAMoveByHandEndsTheHoldTime:
    """The hold time protects a cover that still stands where it was sent.  Once it was
    moved by hand and the override is over, the next decision goes out: the evaluation
    allows it, so the check right before the command is sent must not take it back."""

    _SOLAR = "sensor.solar"

    def _shaded(self, *, covers=("cover.a",)):
        s = _Scenario(ROLLER, cover_position=100, covers=covers)
        s.coord._override_release_strategy = OverrideReleaseStrategy.FIXED_TIME
        s.coord._override_fixed_until = _datetime.time(12, 30)
        s.coord._solar_radiation_sensor_id = self._SOLAR
        s.hass.states.set(self._SOLAR, "800")
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)

        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        s.cycle(0)
        s.cycle(5)
        for cover in covers:
            assert s.calls_for(cover) == [10]
        return s

    def _moved_and_override_over(self, s):
        s.set_cover_position(60, cover="cover.a")
        assert s.diag(s.cycle(10)).manual_override_active
        s.hass.states.set(self._SOLAR, "0")                     # nothing to shade any more
        s.cycle(20)
        assert s.calls_for("cover.a") == [10]                   # the override is respected

    def test_the_moved_cover_opens_without_waiting_for_the_hold_time(self):
        s = self._shaded()
        self._moved_and_override_over(s)
        for minute in (35, 40, 45):
            d = s.diag(s.cycle(minute))
        assert not d.manual_override_active
        assert s.calls_for("cover.a") == [10, 100]

    def test_a_cover_within_the_position_tolerance_was_not_moved(self):
        s = self._shaded()
        s.set_cover_position(12, cover="cover.a")
        s.hass.states.set(self._SOLAR, "0")
        for minute in range(10, 60, 5):
            s.cycle(minute)
        assert s.calls_for("cover.a") == [10]

    def test_a_cover_that_reports_late_was_not_moved(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _Scenario(ROLLER, cover_position=100)
        s.coord._solar_radiation_sensor_id = self._SOLAR
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)
        for minute, solar in ((0, "800"), (5, "300"), (10, "300")):
            s.hass.states.set(self._SOLAR, solar)
            assert not s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == [10]                         # 50 is held

    def test_a_cover_opened_by_hand_is_shaded_to_the_new_target(self):
        s = self._shaded()
        s.set_cover_position(100, cover="cover.a")
        assert s.diag(s.cycle(10)).manual_override_active
        s.hass.states.set(self._SOLAR, "300")
        s.cycle(20)
        assert s.calls_for("cover.a") == [10]
        s.cycle(35)
        assert s.calls_for("cover.a") == [10, 50]

    def test_every_cover_of_the_window_opens(self):
        s = self._shaded(covers=("cover.a", "cover.b"))
        self._moved_and_override_over(s)
        for minute in (35, 40, 45):
            s.cycle(minute)
        assert s.calls_for("cover.a") == [10, 100]
        assert s.calls_for("cover.b") == [10, 100]


class TestTheEndOfAnOverride:
    """Once an override has ended by time, the position it leaves behind is no new
    movement by hand, however many cycles the next command takes.  As soon as the cover
    has left that position, every movement by hand counts again."""

    _SOLAR = "sensor.solar"
    _BY_TIME = [OverrideReleaseStrategy.DURATION, OverrideReleaseStrategy.LIFECYCLE]

    def _moved_by_hand(self, monkeypatch, strategy, position):
        """Shaded to 10, moved by hand, then nothing to shade although the sun is still
        at the window: the opening has to be confirmed by a second cycle."""
        _fake_time_completion(monkeypatch)
        s = _Scenario(ROLLER, cover_position=100)
        s.coord._override_release_strategy = strategy
        s.coord._override_duration_min = 30
        s.coord._solar_radiation_sensor_id = self._SOLAR
        s.hass.states.set(self._SOLAR, "800")
        s.hass.states.set("sun.sun", "above_horizon", azimuth=180.0, elevation=45.0)

        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        s.cycle(0)
        s.cycle(5)
        assert s.position_calls == [10]
        s.set_cover_position(position)
        assert s.diag(s.cycle(10)).manual_override_active
        s.hass.states.set(self._SOLAR, "0")
        for minute in range(15, 40, 5):
            assert s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == [10]                         # held for its full time
        return s

    @pytest.mark.parametrize("strategy", _BY_TIME)
    def test_the_cover_opens_and_the_override_does_not_return(self, monkeypatch, strategy):
        s = self._moved_by_hand(monkeypatch, strategy, 60)
        for minute in range(40, 60, 5):
            assert not s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == [10, 100]

    @pytest.mark.parametrize("strategy", _BY_TIME)
    def test_a_later_target_is_no_override_either(self, monkeypatch, strategy):
        """The hand position equals the target when the override ends; the next target
        does not turn it into a movement by hand."""
        s = self._moved_by_hand(monkeypatch, strategy, 100)
        for minute in (40, 45, 50):
            assert not s.diag(s.cycle(minute)).manual_override_active
        s.hass.states.set(self._SOLAR, "800")
        assert not s.diag(s.cycle(55)).manual_override_active
        assert s.position_calls == [10, 10]

    @pytest.mark.parametrize("strategy", _BY_TIME)
    def test_the_same_position_chosen_again_is_a_new_override(self, monkeypatch, strategy):
        s = self._moved_by_hand(monkeypatch, strategy, 60)
        for minute in range(40, 60, 5):
            s.cycle(minute)
        assert s.position_calls == [10, 100]
        s.set_cover_position(60)
        for minute in (60, 65, 70):
            assert s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == [10, 100]                    # the user's choice stands


class TestAMorningBelowTheHorizon:
    """A morning may be configured to start while the sun is still below the horizon.
    From then on the day must last, in normal operation and after a reload."""

    START = _datetime.datetime(2026, 6, 30, 4, 0, 0, tzinfo=_UTC)

    def _zone(self, night_trigger, *, state: ShadingState, cover: int) -> "_Scenario":
        s = _Scenario(ROLLER, cover_position=cover, base_now=self.START)
        s.coord._lifecycle_config = replace(
            s.coord._lifecycle_config, morning_position=70, night_position=0,
            morning_trigger=MorningTrigger.SUN_ELEVATION, morning_sun_elevation_deg=-4.0,
            night_trigger=night_trigger, night_fixed_time=_datetime.time(22, 0))
        s.coord._current_states["w1"] = state

        async def move(domain, service, data, **kw):
            s.set_cover_position(data["position"], cover=data["entity_id"])

        s.hass.services.async_call = AsyncMock(side_effect=move)
        return s

    @staticmethod
    def _sun(s, elevation: float, *, rising: bool = True):
        s.hass.states.set(
            "sun.sun", "below_horizon", azimuth=10.0, elevation=elevation, rising=rising)

    @pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    def test_no_night_follows_in_normal_operation(self, night_trigger):
        s = self._zone(night_trigger, state=ShadingState.NIGHT_CLOSED, cover=0)
        s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, -5.0)
        s.cycle(0)
        assert s.coord._lifecycle_state is LifecycleState.NIGHT
        self._sun(s, -3.0)
        assert s.diag(s.cycle(5)).tier_decided_by == "MorningEvaluator"
        for minute in range(10, 35, 5):
            s.cycle(minute)
            assert s.coord._lifecycle_state is LifecycleState.DAY
        assert s.position_calls == [70]

    @pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    def test_a_reload_is_not_read_as_night(self, night_trigger):
        s = self._zone(night_trigger, state=ShadingState.OPEN, cover=70)
        s.coord._morning_last_processed["w1"] = self.START.date()
        self._sun(s, -3.0)
        s.cycle(0)
        assert s.coord._lifecycle_state is LifecycleState.DAY
        assert 0 not in s.position_calls

    @pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    @pytest.mark.parametrize("reload", [True, False], ids=["reload", "same_run"])
    def test_a_sun_still_setting_after_midnight_is_no_morning(self, night_trigger, reload):
        # In summer the sun can be above the morning elevation at midnight.
        s = self._zone(night_trigger, state=ShadingState.NIGHT_CLOSED, cover=0)
        if not reload:
            s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, -3.0, rising=False)
        for minute in range(-235, -210, 5):                    # from 00:05
            s.cycle(minute)
            assert s.coord._lifecycle_state is LifecycleState.NIGHT
        assert s.position_calls == []

    @pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    def test_a_reload_before_that_morning_is_still_night(self, night_trigger):
        s = self._zone(night_trigger, state=ShadingState.NIGHT_CLOSED, cover=0)
        self._sun(s, -5.0)
        s.cycle(0)
        assert s.coord._lifecycle_state is LifecycleState.NIGHT


class TestANightTimeAfterMidnight:
    """A fixed night time after midnight and the morning belong to the same calendar day.
    The night must end with that morning and start again only at its own time."""

    START = _datetime.datetime(2026, 6, 30, 0, 0, 0, tzinfo=_UTC)

    @pytest.mark.parametrize("night_trigger", [NightTrigger.FIXED_TIME, NightTrigger.BOTH])
    def test_it_closes_at_night_and_opens_in_the_morning_every_day(self, night_trigger):
        s = _Scenario(ROLLER, cover_position=100, base_now=self.START)
        s.coord._lifecycle_config = replace(
            s.coord._lifecycle_config, morning_position=70, night_position=0,
            morning_trigger=MorningTrigger.FIXED_TIME, morning_fixed_time=_datetime.time(7, 0),
            night_trigger=night_trigger, night_fixed_time=_datetime.time(1, 0),
            night_sun_elevation_deg=-30.0)

        async def move(domain, service, data, **kw):
            sent.append((minute, data["position"]))
            s.set_cover_position(data["position"], cover=data["entity_id"])

        sent: list[tuple[int, int]] = []
        s.hass.services.async_call = AsyncMock(side_effect=move)
        for minute in range(0, 2 * 24 * 60, 15):
            up = 5 * 60 <= minute % (24 * 60) < 21 * 60        # 10 deg: not at the window
            s.hass.states.set("sun.sun", "above_horizon" if up else "below_horizon",
                              azimuth=10.0, elevation=20.0 if up else -5.0)
            s.cycle(minute)
        day = 24 * 60
        assert [x for x in sent if x[0] < day] == [(60, 0), (420, 70), (480, 100)]
        assert [(m - day, p) for m, p in sent if m >= day] == [(60, 0), (420, 70), (480, 100)]


class TestTheMorningOpeningHappensOnce:
    """The morning may start by sun elevation before its fixed time.  When sun data goes
    missing in between, the fixed time alone reads as night again and a second change to
    morning follows.  The marker "already handled today" must hold for it -- after a
    reload and without one."""

    CONFIG = dict(
        morning_position=70, morning_trigger=MorningTrigger.BOTH, morning_sun_elevation_deg=3.0,
        morning_fixed_time=_datetime.time(7, 0), night_trigger=NightTrigger.BOTH,
        night_fixed_time=_datetime.time(22, 0))
    START = _datetime.datetime(2026, 6, 30, 5, 0, 0, tzinfo=_UTC)
    MOVED = 40                                                 # where the cover stands later

    def _zone(self, *, state: ShadingState, cover: int) -> "_Scenario":
        s = _Scenario(ROLLER, cover_position=cover, base_now=self.START)
        s.coord._lifecycle_config = replace(s.coord._lifecycle_config, **self.CONFIG)
        s.coord._current_states["w1"] = state
        return s

    @staticmethod
    def _sun(s, elevation: float | None):
        if elevation is None:
            s.hass.states.set("sun.sun", "unavailable")
        else:                                                  # 10 deg: not at the window
            s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=elevation)

    def _after_the_morning(self, *, reload: bool) -> "_Scenario":
        s = self._zone(state=ShadingState.NIGHT_CLOSED, cover=0)
        s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, 5.0)
        assert s.diag(s.cycle(0)).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == [70]
        s.set_cover_position(70)
        s.cycle(5)
        if not reload:
            return s
        new = self._zone(state=s.coord._current_states["w1"], cover=self.MOVED)
        new.coord._morning_last_processed = dict(s.coord._morning_last_processed)
        return new

    @pytest.mark.parametrize("reload", [True, False], ids=["reload", "same_run"])
    @pytest.mark.parametrize("sun_back_at", [110, 130], ids=["before_fixed_time", "after_fixed_time"])
    def test_no_second_morning(self, reload, sun_back_at):
        s = self._after_the_morning(reload=reload)
        self._sun(s, None)
        s.cycle(60)
        assert s.coord._lifecycle_state is LifecycleState.DAY    # no second night
        for minute in range(70, sun_back_at, 10):
            s.cycle(minute)
        before = len(s.position_calls)
        self._sun(s, 15.0)
        for minute in (sun_back_at, sun_back_at + 5):
            assert s.diag(s.cycle(minute)).tier_decided_by != "MorningEvaluator"
        assert 70 not in s.position_calls[before:]

    def test_a_second_change_to_morning_does_not_open_again(self):
        s = self._after_the_morning(reload=False)
        s.coord._lifecycle_state = LifecycleState.NIGHT
        assert s.diag(s.cycle(10)).tier_decided_by != "MorningEvaluator"
        assert s.position_calls == [70]

    def test_a_night_that_closed_the_cover_again_is_followed_by_a_morning(self):
        s = self._zone(state=ShadingState.NIGHT_CLOSED, cover=0)
        s.coord._morning_last_processed["w1"] = self.START.date()
        s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, 5.0)
        assert s.diag(s.cycle(0)).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == [70]

    def test_the_same_without_sun_data_at_the_change(self):
        s = self._zone(state=ShadingState.NIGHT_CLOSED, cover=0)
        s.coord._morning_last_processed["w1"] = self.START.date()
        s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, None)
        s.cycle(120)
        self._sun(s, 15.0)
        assert s.diag(s.cycle(125)).tier_decided_by == "MorningEvaluator"

    def test_a_marker_of_yesterday_does_not_count(self):
        s = self._zone(state=ShadingState.OPEN, cover=0)
        s.coord._morning_last_processed["w1"] = self.START.date() - timedelta(days=1)
        s.coord._lifecycle_state = LifecycleState.NIGHT
        self._sun(s, 5.0)
        assert s.diag(s.cycle(0)).tier_decided_by == "MorningEvaluator"

    # -- an override set by hand between the two morning times -------------------

    @pytest.mark.parametrize("reload", [True, False], ids=["reload", "same_run"])
    @pytest.mark.parametrize("sun_back_at", [110, 130], ids=["before_fixed_time", "after_fixed_time"])
    def test_a_position_set_by_hand_survives_the_gap(self, reload, sun_back_at):
        s = self._after_the_morning(reload=False)
        s.set_cover_position(self.MOVED)
        for minute in (50, 55):                                # lasts for 2 hours
            assert s.diag(s.cycle(minute)).manual_override_active
        if reload:
            old, s = s, self._zone(state=s.coord._current_states["w1"], cover=self.MOVED)
            s.coord._morning_last_processed = dict(old.coord._morning_last_processed)
            s.coord._override_detector = old.coord._override_detector
        before = len(s.position_calls)
        self._sun(s, None)
        for minute in range(60, sun_back_at, 10):
            s.cycle(minute)
        self._sun(s, 15.0)
        for minute in range(sun_back_at, sun_back_at + 30, 5):
            assert s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls[before:] == []

    def test_the_next_night_still_ends_the_override(self):
        s = self._after_the_morning(reload=False)
        s.set_cover_position(self.MOVED)
        s.cycle(10)
        assert s.diag(s.cycle(15)).manual_override_active
        self._sun(s, None)
        s.cycle(60)
        self._sun(s, -10.0)
        s.cycle(17 * 60)                                       # 22:00
        assert s.coord._lifecycle_state is LifecycleState.NIGHT
        s.cycle(17 * 60 + 5)
        assert s.position_calls[-1] == 0

    def test_a_restart_in_the_night_without_sun_data_is_still_night(self):
        s = self._zone(state=ShadingState.NIGHT_CLOSED, cover=0)
        s.coord._morning_last_processed["w1"] = self.START.date() - timedelta(days=1)
        self._sun(s, None)
        s.cycle(0)
        assert s.coord._lifecycle_state is LifecycleState.NIGHT


class TestMorningTransitionWithoutSunData:
    """The change from night to morning happens once.  When sun data is missing in that
    very cycle, the configured morning position must follow once the sun is back."""

    def _boot(self, monkeypatch, *, sun_at_start: bool = True, morning_enabled: bool = True,
              mode: WindowBehaviorMode | None = None):
        s = _Scenario(ROLLER, cover_position=0)
        s.coord._lifecycle_config = replace(
            s.coord._lifecycle_config, morning_position=70, morning_enabled=morning_enabled)
        if mode is not None:
            s.coord.windows["w1"] = replace(s.coord.windows["w1"], behavior_mode=mode)
        s.coord._current_states["w1"] = ShadingState.NIGHT_CLOSED
        self.lifecycle = LifecycleState.NIGHT
        monkeypatch.setattr(s.coord.lifecycle_engine, "get_lifecycle_state",
                            lambda *a, **k: self.lifecycle)
        if not sun_at_start:
            s.hass.states.set("sun.sun", "unavailable")
        s.cycle(0)
        s.hass.states.set("sun.sun", "unavailable")
        self.lifecycle = LifecycleState.MORNING
        s.cycle(5)
        self.lifecycle = LifecycleState.DAY
        s.cycle(10)
        assert s.position_calls == []
        return s

    @staticmethod
    def _sun_returns(s, *, azimuth: float = 10.0):            # 10 deg: not at the window
        s.hass.states.set("sun.sun", "above_horizon", azimuth=azimuth, elevation=20.0)

    @pytest.mark.parametrize("sun_at_start", [True, False])
    def test_the_morning_position_follows_when_the_sun_is_back(self, monkeypatch, sun_at_start):
        s = self._boot(monkeypatch, sun_at_start=sun_at_start)
        self._sun_returns(s)
        assert s.diag(s.cycle(15)).tier_decided_by == "MorningEvaluator"
        assert s.position_calls == [70]

    def test_a_protection_that_applies_by_then_wins(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._sun_returns(s, azimuth=180.0)
        assert s.diag(s.cycle(15)).tier_decided_by == "GlareEvaluator"
        assert len(s.position_calls) == 1 and s.position_calls[0] < 70

    def test_a_cover_moved_by_hand_meanwhile_is_respected(self, monkeypatch):
        s = self._boot(monkeypatch)
        s.set_cover_position(30)
        self._sun_returns(s)
        for minute in (15, 20):
            assert s.diag(s.cycle(minute)).manual_override_active
        assert s.position_calls == []

    def test_it_is_not_made_up_for_on_another_day(self, monkeypatch):
        s = self._boot(monkeypatch)
        self._sun_returns(s)
        assert s.diag(s.cycle(24 * 60)).tier_decided_by != "MorningEvaluator"

    @pytest.mark.parametrize("kw", [
        {"morning_enabled": False},
        {"mode": WindowBehaviorMode.ABSENCE_ONLY},
        {"mode": WindowBehaviorMode.DISABLED_AUTOMATIC},
    ], ids=["morning_off", "absence_only", "automatic_off"])
    def test_a_window_without_a_morning_opening_gets_none(self, monkeypatch, kw):
        s = self._boot(monkeypatch, **kw)
        self._sun_returns(s)
        assert s.diag(s.cycle(15)).tier_decided_by != "MorningEvaluator"
        assert 70 not in s.position_calls


class TestA6ReloadLifecycle:
    """Setup -> unload -> setup, repeated and parallel: nothing is left behind."""

    @staticmethod
    def _teardown_all(coord):
        coord.async_teardown_rain_listener()
        coord.async_teardown_ownership_listener()
        coord.async_teardown_wind_listener()
        coord.async_teardown_sun_listener()
        coord.async_teardown_presence_listeners()
        coord.async_teardown_contact_listeners()

    def test_repeated_setup_and_unload_leaves_no_listener_and_no_duplicate(self):
        bus = _FakeBus()
        for _ in range(4):
            s, _b = _listener_scenario()
            with patch.object(_coord_mod, "async_track_state_change_event", side_effect=bus.track):
                s.coord.async_setup_rain_listener(s.entry)
                s.coord.async_setup_rain_listener(s.entry)        # setup twice: still one
                assert bus.active(s.rain_entity) == 1, "setup is idempotent"
            asyncio.run(s.coord.async_shutdown())
            self._teardown_all(s.coord)
            assert bus.active(s.rain_entity) == 0
        assert bus.registered >= 4

    def test_shutdown_and_teardown_are_idempotent_and_may_run_in_parallel(self):
        s, bus = _listener_scenario()

        async def main():
            await asyncio.gather(*(s.coord.async_shutdown() for _ in range(3)))
            self._teardown_all(s.coord)
            self._teardown_all(s.coord)
            await s.coord.async_shutdown()

        asyncio.run(main())
        assert bus.active(s.rain_entity) == 0
        assert s.coord.lifecycle_diagnostics()["listeners_active"]["rain"] == 0

    def test_no_event_after_unload_causes_a_refresh_or_a_service_call(self):
        s, bus = _listener_scenario()
        asyncio.run(s.coord.async_shutdown())
        self._teardown_all(s.coord)
        _change_rain(s, bus, "on")
        assert _rain_refreshes(s) == 0 and s.calls == []

    def test_parallel_unload_of_two_zones_leaves_neither_a_task_nor_a_foreign_move(self, monkeypatch):
        TestA2CoordinatorGlobalSafetyPriority._real_completion(monkeypatch)
        a = _two_cover_zone()
        b = _Scenario(AWNING, covers=["cover.z"], cover_position=0, window_id="wz", zone_id="zz",
                      hass=a.hass, serial=a.serial)
        b.coord.shade_position_defaults = a.coord.shade_position_defaults

        async def main():
            before = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
            with a._clock(0):
                plan = asyncio.ensure_future(a.coord._async_update_data())
                await TestA2CoordinatorGlobalSafetyPriority._until(lambda: a.calls_for("cover.a") == [50])
                await asyncio.sleep(0.05)
                await asyncio.wait_for(asyncio.gather(a.coord.async_shutdown(), b.coord.async_shutdown()), 5)
                await asyncio.wait_for(plan, 5)
            await asyncio.sleep(0.1)
            return {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} - before

        leaked = asyncio.run(main())
        assert not [t for t in leaked if not t.done()], leaked
        assert b.calls_for("cover.z") == [] and a.calls_for("cover.b") == []
        assert a.coord.lifecycle_diagnostics()["running_cycles"] == 0

    def test_a_fresh_coordinator_starts_with_fresh_state_and_replays_nothing(self, monkeypatch):
        _fake_time_completion(monkeypatch)
        s = _two_cover_zone()
        s.cycle(0)
        sent = len(s.calls)
        asyncio.run(s.coord.async_shutdown())
        fresh = _two_cover_zone(hass=s.hass, serial=s.serial)
        assert fresh.coord._completion_downgraded == {} and fresh.coord._silent_cover_baseline == {}
        assert fresh.coord._lifecycle_stats["shutdowns"] == 0 and fresh.coord._dispatch_generation <= 1
        assert len(s.calls) == sent


class TestA6StuckCycleAtUnload:
    def test_a_cycle_that_ignores_the_cancellation_signal_is_waited_for_then_cancelled(self, monkeypatch):
        s = _two_cover_zone()
        monkeypatch.setattr(_coord_mod, "_SHUTDOWN_CYCLE_GRACE_S", 0.2)
        started = asyncio.Event()

        async def stuck_cycle():
            started.set()
            await asyncio.sleep(3600)          # never looks at the cancellation event

        s.coord._async_update_data_cycle = stuck_cycle

        async def main():
            plan = asyncio.ensure_future(s.coord._async_update_data())
            await started.wait()
            await asyncio.wait_for(s.coord.async_shutdown(), timeout=5)
            assert plan.done(), "unload returned with a cycle still running"
            return plan

        plan = asyncio.run(main())
        assert plan.cancelled()
        stats = s.coord.lifecycle_diagnostics()
        assert stats["running_cycles"] == 0
        assert stats["lifecycle"]["cycles_waited"] >= 1 and stats["lifecycle"]["cycles_hard_cancelled"] == 1


# ---------------------------------------------------------------------------
# STABLE-B1: an executable safety command for one cover must not starve the
# normal control of the other covers of the zone.
# ---------------------------------------------------------------------------
class TestSafetyDoesNotStarveNormalControl:
    @staticmethod
    def _mixed(**kw):
        return _Scenario(
            AWNING, cover_position=100, covers=["cover.awning"],
            extra=[_Win("w2", ROLLER, ["cover.roller"], cover_position=40)], **kw)

    def test_rain_retracts_awning_and_shades_the_roller_in_the_same_cycle(self):
        s = self._mixed()
        s.set_rain(True)
        s.cycle()
        assert s.calls_for("cover.awning") == [0]
        assert s.calls_for("cover.roller") == [10]

    def test_safety_is_dispatched_before_the_normal_command(self):
        s = self._mixed()
        s.set_rain(True)
        s.cycle()
        order = [ent for ent, _ in s.calls]
        assert order.index("cover.awning") < order.index("cover.roller")

    def test_persistent_rain_over_several_cycles_does_not_starve_normal(self):
        s = self._mixed()
        s.set_rain(True)
        s.cycle(0)
        # The awning is now retracted; the roller reached its shading target.
        s.set_cover_position(0, cover="cover.awning")
        s.set_cover_position(90, cover="cover.roller")   # 10 % internal -> HA 90
        for minutes in (5, 10, 15):
            s.cycle(minutes)
        assert set(s.calls_for("cover.awning")) == {0}    # protection never leaves 0
        assert s.calls_for("cover.roller")[0] == 10

    def test_repeated_safety_command_every_cycle_still_lets_normal_through(self):
        # The awning never reports the retracted position (hardware lag): the
        # safety command repeats every cycle, normal control must still run.
        s = self._mixed()
        s.set_rain(True)
        for minutes in (0, 5, 10):
            s.cycle(minutes)
        assert len(s.calls_for("cover.awning")) >= 2
        assert 10 in s.calls_for("cover.roller")

    def test_persistent_wind_protects_every_hardware_type_of_the_zone(self):
        # Wind is zone-wide Tier-1 safety: each cover gets its own protective
        # position (awning in, roller open); the dispatch stays intact.
        s = self._mixed()
        s.set_wind(_WIND_MS)
        s.cycle()
        assert s.calls_for("cover.awning") == [0]
        assert s.calls_for("cover.roller") == [100]

    def test_night_rain_awning_retracts_and_roller_follows_its_night_plan(self):
        s = self._mixed()
        s.night()
        s.set_rain(True)
        s.cycle()
        assert s.calls_for("cover.awning") == [0]
        night_roller = s.calls_for("cover.roller")
        s2 = self._mixed()
        s2.night()
        s2.cycle()
        assert night_roller == s2.calls_for("cover.roller")   # same as without rain

    def test_night_wind_keeps_the_hardware_specific_protective_positions(self):
        s = self._mixed()
        s.night()
        s.set_wind(_WIND_MS)
        s.cycle()
        assert s.calls_for("cover.awning") == [0]
        assert s.calls_for("cover.roller") == [100]

    def test_unavailable_wind_sensor_keeps_protection_and_normal_runs(self):
        s = self._mixed()
        s.set_wind(_WIND_MS)
        s.cycle(0)
        s.set_cover_position(0, cover="cover.awning")
        s.set_wind("unavailable")
        s.cycle(5)
        assert set(s.calls_for("cover.awning")) <= {0}
        assert set(s.calls_for("cover.roller")) == {100}    # hold: never leaves it

    def test_protection_release_returns_the_awning_to_normal_control(self):
        s = self._mixed()
        s.set_rain(True)
        s.cycle(0)
        s.set_cover_position(0, cover="cover.awning")
        s.set_rain(False)
        for minutes in (10, 20, 45, 60):
            s.cycle(minutes)
        assert s.calls_for("cover.awning")[0] == 0
        assert s.calls_for("cover.roller")[0] == 10

    def test_same_cover_never_gets_a_conflicting_normal_command(self):
        # Two windows share one physical awning: the safety target must win, no
        # normal command may be sent to that cover in the same cycle.
        s = _Scenario(
            AWNING, cover_position=100, covers=["cover.shared"],
            extra=[_Win("w2", AWNING, ["cover.shared"], cover_position=100,
                        rain_protection_enabled=False)])
        s.set_rain(True)
        for minutes in (0, 5):
            s.cycle(minutes)
        assert set(s.calls_for("cover.shared")) <= {0}

    def test_every_normal_window_of_the_zone_stays_eligible(self):
        s = _Scenario(
            AWNING, cover_position=100, covers=["cover.awning"],
            extra=[_Win("w2", ROLLER, ["cover.r1"], cover_position=40),
                   _Win("w3", ROLLER, ["cover.r2"], cover_position=40)])
        s.set_rain(True)
        s.cycle()
        assert s.calls_for("cover.r1") == [10]
        assert s.calls_for("cover.r2") == [10]

    def test_separate_zones_are_independent(self):
        hass = _make_hass()
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=1))
        a = _Scenario(AWNING, hass=hass, serial=serial, cover_position=100,
                      covers=["cover.a"], zone_id="za", entry_id="ea")
        b = _Scenario(ROLLER, hass=hass, serial=serial, cover_position=40,
                      covers=["cover.b"], window_id="wb", zone_id="zb", entry_id="eb")
        a.set_rain(True)
        a.cycle()
        b.cycle()
        assert a.calls_for("cover.a") == [0]
        assert b.calls_for("cover.b") == [10]

    def test_safety_stays_first_when_pacing_is_active(self):
        serial = GlobalSerialDispatch(min_interval=timedelta(milliseconds=150))
        s = self._mixed(serial=serial)
        s.set_rain(True)
        s.cycle()
        order = [ent for ent, _ in s.calls]
        assert order[0] == "cover.awning"

    def test_event_during_safety_dispatch_drops_the_stale_normal_plan(self):
        serial = _GenerationBumpingSerial(min_interval=timedelta(milliseconds=1))
        s = _Scenario(AWNING, serial=serial, cover_position=100, covers=["cover.awning"],
                      extra=[_Win("w2", ROLLER, ["cover.roller"])])
        serial.coordinator = s.coord
        s.set_rain(True)
        s.cycle()
        assert s.calls_for("cover.awning") == [0]
        assert s.calls_for("cover.roller") == []          # stale: decided afresh next cycle

    def test_filter_of_unaffected_windows_pure_function(self):
        ns = SimpleNamespace
        def st(wid, safety, cover):
            return wid, ns(is_safety=safety, window=ns(id=wid), exec_entity_id=cover)
        ordered = [st("a", True, "cover.x"), st("b", False, "cover.y"),
                   st("c", False, "Cover.X")]
        kept = _coord_mod._comfort_states_unaffected_by_safety(
            ordered, lambda w, safety: [{"a": "cover.x", "b": "cover.y", "c": "cover.x"}[w.id]])
        assert [w for w, _ in kept] == ["b"]


class TestRainDiagnosticsBelongToTheirWindow:
    """Rain state and remaining time are those of the window, not of the last one."""

    @pytest.mark.parametrize("first, second", [(AWNING, ROLLER), (ROLLER, AWNING)])
    def test_only_the_protected_window_reports_rain(self, first, second):
        s = _Scenario(first, extra=[_Win("w2", second, ["cover.second"])])
        protected, other = ("w1", "w2") if first is AWNING else ("w2", "w1")
        s.set_rain(True)
        data = s.cycle(0)
        assert s.state(data, protected) is ShadingState.RAIN_SAFE
        assert s.diag(data, protected).rain_safe_active is True
        assert s.diag(data, other).rain_safe_active is False
        s.set_rain(False)
        data = s.cycle(10)                                   # 30 min dry time
        assert s.diag(data, protected).rain_safe_active is True
        assert s.diag(data, protected).rain_release_remaining_s == 20 * 60
        assert s.diag(data, other).rain_safe_active is False
        assert s.diag(data, other).rain_release_remaining_s is None


class TestHoldsAreNamedInTheDiagnostics:
    """A hold is reported as what it is, not as a general block or a failed command."""

    @staticmethod
    def _behaviour(s):
        s.coord.windows["w1"].behavior_mode = _coord_mod.WindowBehaviorMode.DISABLED_AUTOMATIC

    @staticmethod
    def _presence(s):
        s.hass.states.set("sun.sun", "above_horizon", azimuth=10.0, elevation=20.0)
        s.coord._presence_uncertain = lambda: True

    @staticmethod
    def _startup(s):
        s.coord._startup_cycles_remaining = 3

    @staticmethod
    def _interval(s):
        s.cycle(0)                                           # sends; the next one is too early
        assert s.position_calls == [10]
        s.coord.windows["w1"].strong_shade_position = 60

    @pytest.mark.parametrize("prepare, reason, event, bucket", [
        ("_behaviour", "behavior_mode_hold", "behavior_hold", "behavior_hold"),
        ("_presence", "presence_uncertain", "presence_hold", "presence_hold"),
        ("_startup", "startup_grace", "startup_grace", None),
        ("_interval", "guard_action_interval", "min_interval", None),
    ])
    def test_reason_event_and_counter(self, prepare, reason, event, bucket):
        s = _Scenario(ROLLER)
        s.coord.zones["z1"].execution = ZoneExecutionConfig(
            learning_enabled=True, active_control_enabled=True)     # records decisions
        getattr(self, prepare)(s)
        sent = len(s.position_calls)
        s.cycle(1)
        assert len(s.position_calls) == sent
        recorded = s.coord._support_critical_events[-1]
        assert (recorded["reason"], recorded["event_type"]) == (reason, event)
        day = next(iter(s.coord._research_daily_buckets.values()))
        assert {k for k in ("behavior_hold", "presence_hold") if day[k]} == ({bucket} - {None})

        trace = [r for z in s.coord.decision_trace_snapshot().values() for r in z["records"]]
        assert trace[-1]["no_dispatch"]["primary_reason"] == reason
        assert resolve_dispatch_action(trace[-1]) != "failed"
