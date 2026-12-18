from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from greenhouse_climate.delta_model import DeltaModel, estimate_delta
from greenhouse_climate.governor import GovernorParams, SetpointGovernor
from greenhouse_climate.ports import TempPairSample
from greenhouse_climate.state_store import ControlState


@dataclass
class FakeAir:
    value: float
    fail: bool = False

    def read_c(self) -> float:
        if self.fail:
            raise RuntimeError("air unavailable")
        return self.value


@dataclass
class FakeFloor:
    current: float
    setpoint: float
    mode: str = "heat"
    writes: list[float] = field(default_factory=list)
    ensure_manual_calls: int = 0
    program: bool = False
    fail_current: bool = False
    fail_write: bool = False
    fail_hvac_set: bool = False

    def read_current_c(self) -> float:
        if self.fail_current:
            raise RuntimeError("floor unavailable")
        return self.current

    def read_setpoint_c(self) -> Optional[float]:
        return self.setpoint

    def write_setpoint_c(self, temperature: float) -> None:
        if self.fail_write:
            raise RuntimeError("write failed")
        self.writes.append(temperature)
        self.setpoint = temperature

    def read_hvac_mode(self) -> Optional[str]:
        return self.mode

    def set_hvac_mode(self, mode: str) -> None:
        if self.fail_hvac_set:
            raise RuntimeError("hvac set failed")
        self.mode = mode
        if mode in {"heat", "heat_cool"}:
            self.ensure_manual()

    def ensure_manual(self) -> None:
        self.ensure_manual_calls += 1
        self.program = False


@dataclass
class FakeDay:
    day: bool = True
    fail: bool = False

    def is_day(self) -> bool:
        if self.fail:
            raise RuntimeError("sun unavailable")
        return self.day


@dataclass
class FakeHistory:
    samples: list[TempPairSample] = field(default_factory=list)

    def fetch_pairs(self, *, hours: float) -> list[TempPairSample]:
        return list(self.samples)


@dataclass
class FakeSolarHint:
    value: Optional[bool] = None
    fail: bool = False

    def likely_sun(self) -> Optional[bool]:
        if self.fail:
            raise RuntimeError("weather unavailable")
        return self.value


def _gov(
    air: float,
    floor: float,
    sp: float,
    *,
    day: bool = False,
    delta: float = 4.0,
    target: float = 22.0,
    solar_hint: Optional[FakeSolarHint] = None,
    air_src: Optional[FakeAir] = None,
    floor_dev: Optional[FakeFloor] = None,
    day_src: Optional[FakeDay] = None,
) -> tuple[SetpointGovernor, ControlState, FakeFloor]:
    floor_dev = floor_dev or FakeFloor(current=floor, setpoint=sp)
    history = FakeHistory()
    delta_model = DeltaModel(history, refresh_s=1e9, default_delta_c=delta)
    gov = SetpointGovernor(
        air_src or FakeAir(air),
        floor_dev,
        day_src or FakeDay(day),
        delta_model,
        GovernorParams(
            min_write_interval_s=0.0,
            setpoint_step_c=0.5,
            trend_min_s=120.0,
            trend_window_s=1200.0,
            trend_fall_c=0.1,
            trend_rise_c=0.8,
        ),
        solar_hint=solar_hint,
    )
    state = ControlState(enabled=True, target_c=target, delta_c=delta)
    return gov, state, floor_dev


def test_heat_raises_setpoint_when_air_cold():
    gov, state, floor = _gov(air=18.0, floor=20.0, sp=20.0, day=False)
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "heat"
    assert floor.writes
    assert floor.writes[-1] > 20.0


def test_hold_near_target_uses_delta():
    gov, state, floor = _gov(air=22.0, floor=26.0, sp=26.0, day=False, delta=4.0)
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert result.desired_c == 26.0


def test_disabled_does_not_write():
    gov, state, floor = _gov(air=10.0, floor=20.0, sp=20.0)
    state.enabled = False
    floor.mode = "off"
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "disabled"
    assert floor.writes == []
    assert floor.mode == "off"


def test_turns_thermostat_on_when_off_even_without_setpoint_write():
    # Hold near target: desired SP matches current → no write, but heat must enable.
    # Cloud Tuya prefers heat_cool; FakeFloor accepts the first successful set.
    floor = FakeFloor(current=26.0, setpoint=26.0, mode="off")
    gov, state, _ = _gov(
        air=22.0, floor=26.0, sp=26.0, day=False, delta=4.0, floor_dev=floor
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert floor.writes == []
    assert floor.mode == "heat_cool"


def test_leaves_schedule_auto_for_heat_manual_even_without_setpoint_write():
    # Program/schedule (HA auto) ignores set_temperature until manual/heat.
    floor = FakeFloor(current=26.0, setpoint=26.0, mode="auto")
    gov, state, _ = _gov(
        air=22.0, floor=26.0, sp=26.0, day=False, delta=4.0, floor_dev=floor
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert floor.writes == []
    assert floor.mode == "heat_cool"


def test_accepts_cloud_heat_cool_as_already_on():
    floor = FakeFloor(current=26.0, setpoint=26.0, mode="heat_cool")
    gov, state, _ = _gov(
        air=22.0, floor=26.0, sp=26.0, day=False, delta=4.0, floor_dev=floor
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert floor.mode == "heat_cool"


def test_forces_manual_even_when_cloud_already_heat_cool():
    # Physical program switch: cloud stays heat_cool, schedule ignores SP.
    floor = FakeFloor(
        current=26.0, setpoint=34.0, mode="heat_cool", program=True
    )
    gov, state, _ = _gov(
        air=22.0, floor=26.0, sp=34.0, day=False, delta=4.0, floor_dev=floor
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert floor.mode == "heat_cool"
    assert floor.ensure_manual_calls >= 1
    assert floor.program is False


def test_cool_lowers_setpoint():
    gov, state, floor = _gov(air=25.0, floor=28.0, sp=28.0, day=False, delta=4.0)
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "cool"
    assert floor.writes
    assert floor.writes[-1] < 28.0


def test_falling_blocks_cool_and_keeps_setpoint():
    # User scenario: air 25.9 → falling toward 25, floor sp 33.
    gov, state, floor = _gov(
        air=25.9, floor=30.0, sp=33.0, day=False, delta=4.0, target=25.0
    )
    state.last_air_c = 26.2
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.falling_guess is True
    assert result.mode == "hold"
    assert floor.writes == []
    assert result.desired_c == 33.0


def test_falling_hysteresis_stops_cool_hold_setpoint_chatter():
    """Near target + near -trend_fall_c: hysteresis avoids cool↔hold SP chatter."""
    floor = FakeFloor(current=28.5, setpoint=29.0)
    air = FakeAir(25.4)
    history = FakeHistory()
    delta_model = DeltaModel(history, refresh_s=1e9, default_delta_c=4.0)
    gov = SetpointGovernor(
        air,
        floor,
        FakeDay(False),
        delta_model,
        GovernorParams(
            min_write_interval_s=180.0,
            setpoint_step_c=0.5,
            floor_max_c=35.0,
            margin_c=1.0,
            trend_min_s=600.0,
            trend_window_s=1200.0,
            trend_fall_c=0.1,
            trend_fall_exit_c=0.15,
            falling_hold_band_c=1.5,
        ),
    )
    state = ControlState(enabled=True, target_c=25.0, delta_c=4.0)
    t0 = 1_000_000.0
    # Slow fall ~0.12 °C/h within hold band — enters falling hold.
    state.air_history = [[t0 - 1200.0, 25.4 + 0.04], [t0 - 600.0, 25.4 + 0.02]]
    state.last_air_c = 25.4 + 0.02
    state.last_air_at = t0 - 600.0
    state.falling_guess = False
    now = t0
    result = gov.tick(state, now=now)
    assert result.falling_guess is True
    assert result.mode == "hold"
    assert floor.setpoint == 29.0
    # Near-flat rate (~0 °C/h): still falling until exit threshold.
    air.value = 25.4
    state.air_history = [[now - 1200.0, 25.4], [now - 600.0, 25.4]]
    now += 90
    result = gov.tick(state, now=now)
    assert result.falling_guess is True
    assert result.mode == "hold"
    assert floor.writes == []
    assert floor.setpoint == 29.0


def test_small_setpoint_flip_respects_min_write_interval():
    """Mild cool near target must not bypass min_write_interval for 1 °C step."""
    floor = FakeFloor(current=28.5, setpoint=29.0)
    gov, state, _ = _gov(
        air=25.6, floor=28.5, sp=29.0, day=False, delta=4.0, target=25.0, floor_dev=floor
    )
    # Force params with real interval (helper uses 0).
    gov.params = GovernorParams(
        min_write_interval_s=180.0,
        setpoint_step_c=0.5,
        floor_max_c=35.0,
        margin_c=1.0,
        trend_min_s=120.0,
        trend_window_s=1200.0,
        trend_fall_c=0.1,
        overshoot_cool_c=2.0,
    )
    state.last_write_at = 1_000.0
    state.last_setpoint_c = 29.0
    # err=0.6 < overshoot → mild cool wants 25+4-1=28; within interval.
    result = gov.tick(state, now=1_090.0)
    assert result.mode == "cool"
    assert result.desired_c == 28.0
    assert floor.writes == []


def test_overshoot_cools_despite_falling():
    """Sun/open-door: air 30 falling but far above target → cool, do not hold SP."""
    gov, state, floor = _gov(
        air=30.0, floor=33.5, sp=35.0, day=True, delta=4.0, target=24.0
    )
    state.last_air_c = 30.3
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.falling_guess is True
    assert result.mode == "cool"
    assert floor.writes
    assert floor.writes[-1] < 35.0
    # Overshoot path sheds toward ~target, not target+Δ.
    assert result.desired_c is not None
    assert result.desired_c <= 24.0


def test_poisoned_delta_does_not_keep_floor_max_when_hot():
    """Even with stale Δ=12, overshoot cool must not command FLOOR_MAX."""
    gov, state, floor = _gov(
        air=29.9, floor=33.5, sp=35.0, day=True, delta=12.0, target=24.0
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "cool"
    assert result.desired_c is not None
    assert result.desired_c < 30.0
    assert floor.writes
    assert floor.writes[-1] < 35.0


def test_slow_overnight_fall_does_not_lower_setpoint():
    """~1 °C/h overnight fall must keep floor SP (old per-tick Δ=0.2 missed this)."""
    floor = FakeFloor(current=30.0, setpoint=33.0)
    air = FakeAir(26.5)
    history = FakeHistory()
    delta_model = DeltaModel(history, refresh_s=1e9, default_delta_c=5.0)
    gov = SetpointGovernor(
        air,
        floor,
        FakeDay(False),
        delta_model,
        GovernorParams(
            min_write_interval_s=180.0,
            setpoint_step_c=0.5,
            trend_min_s=600.0,
            trend_window_s=1200.0,
            trend_fall_c=0.1,
        ),
    )
    state = ControlState(enabled=True, target_c=25.0, delta_c=5.0)
    # Warm start: 20 min of prior slow fall already in history.
    t0 = 1_000_000.0
    state.air_history = [
        [t0 - 1200.0, 26.5 + 1200.0 * (0.025 / 90.0)],
        [t0 - 600.0, 26.5 + 600.0 * (0.025 / 90.0)],
    ]
    state.last_air_c = state.air_history[-1][1]
    state.last_air_at = state.air_history[-1][0]
    now = t0
    falling_hits = 0
    for _ in range(160):  # 4 h @ 90 s
        result = gov.tick(state, now=now)
        assert result.falling_guess is True
        falling_hits += 1
        assert floor.setpoint == 33.0
        assert result.desired_c == 33.0
        assert floor.writes == []
        air.value -= 0.025  # 1 °C/h
        now += 90
    assert falling_hits == 160


def test_daytime_solar_cool_after_rise_still_works():
    """After air stops falling and sun is likely, cool+solar may lower SP."""
    hint = FakeSolarHint(value=True)
    gov, state, floor = _gov(
        air=26.0, floor=29.0, sp=30.0, day=True, delta=5.0, target=25.0, solar_hint=hint
    )
    # Rising ~2 °C/h over 20 min — not falling.
    state.air_history = [[1_000.0, 25.3], [1_600.0, 25.6]]
    state.last_air_c = 25.6
    state.last_air_at = 1_600.0
    result = gov.tick(state, now=2_200.0)
    assert result.falling_guess is False
    assert result.mode == "cool"
    assert floor.writes
    assert floor.writes[-1] < 30.0


def test_cool_without_falling_still_lowers():
    gov, state, floor = _gov(
        air=25.6, floor=30.0, sp=33.0, day=False, delta=4.0, target=25.0
    )
    state.last_air_c = 25.5
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.falling_guess is False
    assert result.mode == "cool"
    assert floor.writes
    assert floor.writes[-1] < 33.0


def test_heat_when_cold_even_if_falling():
    gov, state, floor = _gov(
        air=24.0, floor=28.0, sp=28.0, day=False, delta=4.0, target=25.0
    )
    state.last_air_c = 24.5
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.falling_guess is True
    assert result.mode == "heat"
    assert floor.writes
    assert floor.writes[-1] >= 28.0


def test_trend_solar_beats_cloudy_weather():
    hint = FakeSolarHint(value=False)  # weather says cloudy
    gov, state, floor = _gov(
        air=23.0, floor=26.0, sp=26.0, day=True, delta=4.0, target=22.0, solar_hint=hint
    )
    # +0.5 °C / 200 s ≈ 9 °C/h → solar_guess; above deadband → cool + offset.
    state.last_air_c = 22.5
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.solar_guess is True
    assert result.likely_sun is False
    assert result.mode == "cool"
    # cool + solar: 22+4-1-1.5 = 23.5; without solar would be 25.0
    assert result.desired_c is not None
    assert result.desired_c <= 24.0


def test_falling_beats_sunny_weather():
    hint = FakeSolarHint(value=True)
    gov, state, floor = _gov(
        air=25.9, floor=30.0, sp=33.0, day=True, delta=4.0, target=25.0, solar_hint=hint
    )
    state.last_air_c = 26.5
    state.last_air_at = 1_000.0
    result = gov.tick(state, now=1_200.0)
    assert result.falling_guess is True
    assert result.likely_sun is True
    assert result.mode == "hold"
    assert floor.writes == []
    assert result.desired_c == 33.0


def test_weather_early_hint_without_trend():
    hint = FakeSolarHint(value=True)
    gov, state, floor = _gov(
        air=23.0, floor=28.0, sp=28.0, day=True, delta=4.0, target=22.0, solar_hint=hint
    )
    # No prior air sample → no trend; likely_sun True + air above target → soft hint.
    result = gov.tick(state, now=1_000.0)
    assert result.solar_guess is False
    assert result.likely_sun is True
    assert result.mode == "cool"
    # cool + solar: 22+4-1-1.5 = 23.5
    assert result.desired_c == 23.5


def test_degraded_when_air_missing():
    air = FakeAir(20.0, fail=True)
    gov, state, floor = _gov(
        air=20.0, floor=24.0, sp=24.0, air_src=air
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "degraded"
    assert "air" in result.degraded
    assert floor.writes == []


def test_safety_latch_skips_heat_and_write():
    gov, state, floor = _gov(air=20.0, floor=24.0, sp=24.0)
    state.safety_latched = True
    state.safety_reason = "overheat"
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "safety"
    assert result.written is False
    assert floor.writes == []
    assert floor.ensure_manual_calls == 0
    assert floor.mode == "heat"


def test_degraded_when_floor_missing():
    floor = FakeFloor(current=24.0, setpoint=24.0, fail_current=True)
    gov, state, _ = _gov(air=20.0, floor=24.0, sp=24.0, floor_dev=floor)
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "degraded"
    assert "floor" in result.degraded
    assert floor.writes == []


def test_weather_failure_does_not_abort_tick():
    hint = FakeSolarHint(fail=True)
    gov, state, floor = _gov(
        air=18.0, floor=20.0, sp=20.0, day=False, solar_hint=hint
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "heat"
    assert "weather" in result.degraded
    assert floor.writes


def test_write_failure_does_not_abort_tick():
    floor = FakeFloor(current=20.0, setpoint=20.0, fail_write=True)
    gov, state, _ = _gov(air=18.0, floor=20.0, sp=20.0, floor_dev=floor)
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "heat"
    assert result.written is False
    assert "write" in result.degraded


def test_hvac_stuck_off_marks_degraded():
    floor = FakeFloor(
        current=26.0, setpoint=26.0, mode="off", fail_hvac_set=True
    )
    gov, state, _ = _gov(
        air=22.0, floor=26.0, sp=26.0, day=False, delta=4.0, floor_dev=floor
    )
    result = gov.tick(state, now=1_000.0)
    assert result.mode == "hold"
    assert "hvac" in result.degraded
    assert floor.mode == "off"


def test_sun_failure_assumes_night_boost():
    day = FakeDay(day=True, fail=True)
    gov, state, floor = _gov(
        air=18.0, floor=20.0, sp=20.0, day_src=day, delta=4.0, target=22.0
    )
    result = gov.tick(state, now=1_000.0)
    assert result.is_day is False
    assert "sun" in result.degraded
    assert result.mode == "heat"
    assert floor.writes


def test_estimate_delta_prefers_night_near_target_unsaturated():
    samples = [
        TempPairSample(1, 24.0, 28.0, 28.0, False),
        TempPairSample(2, 24.2, 28.5, 28.0, False),
        TempPairSample(3, 23.8, 28.0, 28.0, False),
        TempPairSample(4, 24.1, 28.2, 28.0, False),
        TempPairSample(5, 24.0, 28.1, 28.0, False),
        # Day / saturated clamp must not dominate.
        TempPairSample(6, 28.0, 34.0, 35.0, True),
        TempPairSample(7, 22.0, 34.5, 35.0, False),
        TempPairSample(8, 22.2, 34.0, 35.0, False),
        TempPairSample(9, 22.1, 34.2, 35.0, False),
        TempPairSample(10, 22.0, 34.1, 35.0, False),
        TempPairSample(11, 22.3, 34.0, 35.0, False),
    ]
    est = estimate_delta(samples, target_c=24.0, floor_max_c=35.0)
    assert est is not None
    mean, n = est
    assert n >= 5
    assert 3.5 < mean < 5.0


def test_estimate_delta_rejects_clamp_only_nights():
    """Winter: floor stuck at max, air below target → no learnable Δ."""
    samples = [
        TempPairSample(i, 22.0, 34.0, 35.0, False) for i in range(20)
    ]
    assert estimate_delta(samples, target_c=24.0, floor_max_c=35.0) is None
