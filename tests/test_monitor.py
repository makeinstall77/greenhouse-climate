from __future__ import annotations

from dataclasses import dataclass, field

from greenhouse_climate.governor import TickResult
from greenhouse_climate.monitor import (
    KEY_AIR,
    KEY_COLD,
    KEY_FLOOR,
    KEY_WRITE_HVAC,
    AlertMonitor,
    MonitorParams,
    PanelLinkMonitor,
    PanelLinkParams,
    RebootParams,
    SafetyGuard,
    SafetyParams,
)
from greenhouse_climate.state_store import ControlState


@dataclass
class FakeNotifier:
    messages: list[dict] = field(default_factory=list)
    fail: bool = False

    def send(
        self,
        text: str,
        *,
        event: str = "",
        dedup_key: str = "",
        priority: int = 50,
    ) -> bool:
        if self.fail:
            return False
        self.messages.append(
            {
                "text": text,
                "event": event,
                "dedup_key": dedup_key,
                "priority": priority,
            }
        )
        return True


@dataclass
class FakeCycler:
    calls: int = 0
    ok: bool = True
    power_on: bool | None = True
    power_sets: list[bool] = field(default_factory=list)
    power_ok: bool = True

    def reboot(self) -> bool:
        self.calls += 1
        return self.ok

    def set_power(self, on: bool) -> bool:
        self.power_sets.append(on)
        if self.power_ok:
            self.power_on = on
        return self.power_ok

    def power_is_on(self) -> bool | None:
        return self.power_on


def _tick(
    *,
    air_c: float | None = 22.0,
    degraded: list[str] | None = None,
    mode: str = "hold",
) -> TickResult:
    return TickResult(
        mode=mode,
        air_c=air_c,
        floor_c=26.0,
        setpoint_c=26.0,
        desired_c=26.0,
        written=False,
        solar_guess=False,
        falling_guess=False,
        likely_sun=None,
        is_day=False,
        delta_c=4.0,
        degraded=list(degraded or []),
    )


def _mon(
    after: float = 1800.0,
    *,
    air_after: float = 3600.0,
    cycler: FakeCycler | None = None,
) -> tuple[AlertMonitor, FakeNotifier, ControlState, FakeCycler]:
    notifier = FakeNotifier()
    cycler = cycler or FakeCycler()
    mon = AlertMonitor(
        notifier,
        MonitorParams(
            alert_after_s=after,
            air_alert_after_s=air_after,
            deadband_c=0.5,
        ),
        power_cycler=cycler,
    )
    state = ControlState(enabled=True, target_c=22.0)
    return mon, notifier, state, cycler


def _reboot(**kwargs) -> RebootParams:
    base = dict(enabled=True, cooldown_s=7200.0, max_per_day=2)
    base.update(kwargs)
    return RebootParams(**base)


def test_flap_under_threshold_sends_nothing():
    mon, notifier, state, _ = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 600, reboot=_reboot())
    mon.evaluate(state, _tick(), now=t0 + 700, reboot=_reboot())  # recovered early
    assert notifier.messages == []
    assert KEY_FLOOR not in state.alert_fault_since


def test_continuous_floor_fault_sends_once():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1799, reboot=_reboot())
    assert notifier.messages == []
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot())
    assert len(notifier.messages) == 1
    assert notifier.messages[0]["event"] == "floor_down"
    assert "недоступен" in notifier.messages[0]["text"]
    assert "запрошен reboot" in notifier.messages[0]["text"]
    assert cycler.calls == 1
    # subsequent ticks: no duplicate
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 2000, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 3000, reboot=_reboot())
    assert len(notifier.messages) == 1
    assert cycler.calls == 1


def test_recovery_sends_up():
    mon, notifier, state, _ = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot())
    mon.evaluate(state, _tick(), now=t0 + 1900, reboot=_reboot())
    assert len(notifier.messages) == 2
    assert notifier.messages[1]["event"] == "floor_up"
    assert "снова доступен" in notifier.messages[1]["text"]
    assert KEY_FLOOR not in state.alert_sent


def test_write_hvac_and_cold_are_separate_events():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    cold_tick = _tick(air_c=18.0, degraded=["hvac", "write"])
    mon.evaluate(state, cold_tick, now=t0, reboot=_reboot())
    mon.evaluate(state, cold_tick, now=t0 + 1800, reboot=_reboot())
    events = {m["event"] for m in notifier.messages}
    assert events == {"write_hvac_down", "cold_down"}
    assert any("HVAC не heat" in m["text"] for m in notifier.messages)
    assert any("запись уставки" in m["text"] for m in notifier.messages)
    assert any("18.0°C" in m["text"] for m in notifier.messages)
    # cold must not reboot; write_hvac does once
    assert cycler.calls == 1
    assert any("запрошен reboot" in m["text"] for m in notifier.messages)
    assert all(
        "запрошен reboot" not in m["text"]
        for m in notifier.messages
        if m["event"] == "cold_down"
    )


def test_disabled_clears_timers_without_alert():
    mon, notifier, state, _ = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"], air_c=10.0), now=t0, reboot=_reboot())
    assert KEY_FLOOR in state.alert_fault_since
    state.enabled = False
    mon.evaluate(
        state, _tick(degraded=["floor"], air_c=10.0), now=t0 + 1800, reboot=_reboot()
    )
    assert notifier.messages == []
    assert KEY_FLOOR not in state.alert_fault_since
    assert KEY_COLD not in state.alert_fault_since


def test_enqueue_failure_retries_next_tick():
    mon, notifier, state, _ = _mon()
    notifier.fail = True
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot())
    assert notifier.messages == []
    assert not state.alert_sent.get(KEY_FLOOR)
    notifier.fail = False
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1810, reboot=_reboot())
    assert len(notifier.messages) == 1
    assert state.alert_sent.get(KEY_FLOOR) is True


def test_cold_not_triggered_inside_deadband():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    # target 22, deadband 0.5 → 21.6 is still ok
    mon.evaluate(state, _tick(air_c=21.6), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(air_c=21.6), now=t0 + 1800, reboot=_reboot())
    assert notifier.messages == []
    assert KEY_COLD not in state.alert_fault_since
    assert KEY_WRITE_HVAC not in state.alert_fault_since
    assert cycler.calls == 0


def test_autoreboot_disabled_skips_cycler():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot(enabled=False))
    mon.evaluate(
        state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot(enabled=False)
    )
    assert cycler.calls == 0
    assert "запрошен reboot" not in notifier.messages[0]["text"]


def test_autoreboot_cooldown():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot())
    assert cycler.calls == 1
    # recover then fault again within cooldown
    mon.evaluate(state, _tick(), now=t0 + 1900, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 2000, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 3800, reboot=_reboot())
    assert cycler.calls == 1
    assert any("cooldown" in m["text"] for m in notifier.messages)


def test_autoreboot_retries_after_cooldown_while_still_down():
    """Skipped cooldown must not freeze the fault episode forever."""
    mon, notifier, state, cycler = _mon()
    t0 = 10_000.0
    state.reboot_last_at = t0
    state.reboot_count_day = 1
    state.reboot_day = "1970-01-01"
    rb = _reboot(cooldown_s=7200.0, max_per_day=2)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=rb)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=rb)
    assert cycler.calls == 0
    assert any("cooldown" in m["text"] for m in notifier.messages)
    # still down after cooldown → retry reboot without waiting for recovery
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 7200, reboot=rb)
    assert cycler.calls == 1
    assert any(m["event"] == "floor_down_reboot_retry" for m in notifier.messages)


def _safety(
    *,
    overheat_c: float = 35.0,
    unavail_cut_after_s: float = 3600.0,
    cycler: FakeCycler | None = None,
) -> tuple[SafetyGuard, FakeNotifier, ControlState, FakeCycler]:
    notifier = FakeNotifier()
    cycler = cycler or FakeCycler()
    guard = SafetyGuard(
        notifier,
        SafetyParams(
            overheat_c=overheat_c,
            unavail_cut_after_s=unavail_cut_after_s,
            restore_wait_s=600.0,
        ),
        power_cycler=cycler,
    )
    return guard, notifier, ControlState(enabled=True, target_c=22.0), cycler


def test_overheat_cuts_power_immediately():
    guard, notifier, state, cycler = _safety()
    guard.evaluate(state, _tick(), now=1_000.0)
    hot = _tick()
    hot.floor_c = 35.5
    guard.evaluate(state, hot, now=1_090.0)
    assert state.safety_latched is True
    assert state.safety_reason == "overheat"
    assert cycler.power_sets == [False]
    assert notifier.messages[0]["priority"] == 0
    assert "питание термостата снято" in notifier.messages[0]["text"]


def test_floor_at_limit_does_not_cut():
    guard, notifier, state, cycler = _safety()
    tick = _tick()
    tick.floor_c = 35.0
    guard.evaluate(state, tick, now=1_000.0)
    assert state.safety_latched is False
    assert cycler.power_sets == []
    assert notifier.messages == []


def test_unavail_hour_cuts_power():
    guard, notifier, state, cycler = _safety()
    lost = _tick(degraded=["floor"])
    lost.floor_c = None
    guard.evaluate(state, lost, now=1_000.0)
    guard.evaluate(state, lost, now=1_000.0 + 3599)
    assert cycler.power_sets == []
    guard.evaluate(state, lost, now=1_000.0 + 3600)
    assert state.safety_latched is True
    assert state.safety_reason == "unavail"
    assert cycler.power_sets == [False]


def test_unavail_does_not_cut_if_power_already_off():
    cycler = FakeCycler(power_on=False)
    guard, notifier, state, cycler = _safety(cycler=cycler)
    lost = _tick(degraded=["floor"])
    lost.floor_c = None
    guard.evaluate(state, lost, now=1_000.0)
    guard.evaluate(state, lost, now=1_000.0 + 3600)
    assert state.safety_latched is False
    assert cycler.power_sets == []


def test_lost_link_after_overheat_cuts_immediately():
    guard, notifier, state, cycler = _safety()
    hot = _tick()
    hot.floor_c = 36.0
    # seed last reading without tripping this path: write last then lose link
    state.last_floor_c = 36.0
    lost = _tick(degraded=["floor"])
    lost.floor_c = None
    guard.evaluate(state, lost, now=2_000.0)
    assert state.safety_latched is True
    assert state.safety_reason == "overheat_lost"
    assert cycler.power_sets == [False]


def test_manual_restore_clears_latch_when_floor_safe():
    guard, notifier, state, cycler = _safety()
    hot = _tick()
    hot.floor_c = 39.5
    guard.evaluate(state, hot, now=1_000.0)
    assert cycler.power_on is False
    cycler.power_on = True
    cool = _tick()
    cool.floor_c = 34.0
    guard.evaluate(state, cool, now=1_200.0)
    assert state.safety_latched is False
    assert any(m["event"] == "safety_clear" for m in notifier.messages)


def test_latched_monitor_does_not_reboot():
    mon, notifier, state, cycler = _mon()
    state.safety_latched = True
    t0 = 1_000.0
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=_reboot())
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=_reboot())
    assert cycler.calls == 0
    assert notifier.messages == []


def test_autoreboot_max_per_day():
    mon, notifier, state, cycler = _mon()
    t0 = 1_700_000_000.0  # fixed unix
    rb = _reboot(max_per_day=1, cooldown_s=0)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0, reboot=rb)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 1800, reboot=rb)
    assert cycler.calls == 1
    mon.evaluate(state, _tick(), now=t0 + 1900, reboot=rb)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 2000, reboot=rb)
    mon.evaluate(state, _tick(degraded=["floor"]), now=t0 + 3800, reboot=rb)
    assert cycler.calls == 1
    assert any("лимит" in m["text"] for m in notifier.messages)


def test_panel_link_down_and_up():
    notifier = FakeNotifier()
    states = {"switch.panel_ssr_thermostat_power": {"state": "unavailable"}}

    def get_state(entity_id: str) -> dict:
        return states[entity_id]

    mon = PanelLinkMonitor(
        notifier,
        entity_id="switch.panel_ssr_thermostat_power",
        get_state=get_state,
        params=PanelLinkParams(after_s=300),
    )
    state = ControlState()
    t0 = 1_000.0
    mon.evaluate(state, now=t0)
    mon.evaluate(state, now=t0 + 299)
    assert notifier.messages == []
    mon.evaluate(state, now=t0 + 300)
    assert len(notifier.messages) == 1
    assert notifier.messages[0]["event"] == "panel_link_down"
    mon.evaluate(state, now=t0 + 400)
    assert len(notifier.messages) == 1
    states["switch.panel_ssr_thermostat_power"] = {"state": "on"}
    mon.evaluate(state, now=t0 + 500)
    assert len(notifier.messages) == 2
    assert notifier.messages[1]["event"] == "panel_link_up"
    assert state.panel_link_alert_sent is False


def test_panel_link_empty_entity_noop():
    notifier = FakeNotifier()
    mon = PanelLinkMonitor(
        notifier,
        entity_id="",
        get_state=lambda _e: {"state": "unavailable"},
        params=PanelLinkParams(after_s=1),
    )
    state = ControlState()
    mon.evaluate(state, now=1_000.0)
    mon.evaluate(state, now=1_010.0)
    assert notifier.messages == []


def test_air_sensor_under_hour_no_alert():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    tick = _tick(air_c=None, degraded=["air"])
    mon.evaluate(state, tick, now=t0, reboot=_reboot())
    mon.evaluate(state, tick, now=t0 + 3599, reboot=_reboot())
    assert notifier.messages == []
    assert cycler.calls == 0
    assert KEY_AIR in state.alert_fault_since


def test_air_sensor_hour_alerts_and_reboots():
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    tick = _tick(air_c=None, degraded=["air"])
    mon.evaluate(state, tick, now=t0, reboot=_reboot())
    mon.evaluate(state, tick, now=t0 + 3600, reboot=_reboot())
    assert len(notifier.messages) == 1
    assert notifier.messages[0]["event"] == "air_down"
    assert "датчик воздуха недоступен" in notifier.messages[0]["text"]
    assert "запрошен reboot" in notifier.messages[0]["text"]
    assert cycler.calls == 1
    mon.evaluate(state, _tick(air_c=22.0), now=t0 + 3700, reboot=_reboot())
    assert notifier.messages[1]["event"] == "air_up"
    assert KEY_AIR not in state.alert_sent


def test_air_uses_longer_threshold_than_floor():
    """Air stays quiet at 30 min; floor would already fire."""
    mon, notifier, state, cycler = _mon()
    t0 = 1_000.0
    mon.evaluate(
        state, _tick(air_c=None, degraded=["air"]), now=t0, reboot=_reboot()
    )
    mon.evaluate(
        state,
        _tick(air_c=None, degraded=["air"]),
        now=t0 + 1800,
        reboot=_reboot(),
    )
    assert notifier.messages == []
    assert cycler.calls == 0
