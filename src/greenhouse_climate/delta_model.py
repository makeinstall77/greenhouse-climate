"""Learn typical floor−air delta from HA history (night + near-target steady).

Δ is a dusk/night inertia offset: floor setpoint ≈ air_target + Δ.
It must NOT be learned from actuator-saturated nights (floor at FLOOR_MAX while
air stays below target) — that creates a positive feedback loop (winter).
"""

from __future__ import annotations

import logging
import statistics
import time
from typing import Optional

from greenhouse_climate.ports import TemperatureHistorySource, TempPairSample
from greenhouse_climate.state_store import ControlState

log = logging.getLogger("greenhouse_climate.delta")


class DeltaModel:
    def __init__(
        self,
        history: TemperatureHistorySource,
        *,
        hours: float = 48.0,
        refresh_s: float = 1800.0,
        ema_alpha: float = 0.2,
        steady_tol_c: float = 1.0,
        default_delta_c: float = 4.0,
        min_delta_c: float = 1.5,
        max_delta_c: float = 8.0,
        air_band_c: float = 1.5,
        floor_max_c: float = 35.0,
    ) -> None:
        self.history = history
        self.hours = hours
        self.refresh_s = refresh_s
        self.ema_alpha = ema_alpha
        self.steady_tol_c = steady_tol_c
        self.default_delta_c = default_delta_c
        self.min_delta_c = min_delta_c
        self.max_delta_c = max_delta_c
        self.air_band_c = air_band_c
        self.floor_max_c = floor_max_c

    def effective_delta(self, state: ControlState) -> float:
        if state.delta_c is not None:
            return self._clamp_delta(state.delta_c)
        return self._clamp_delta(self.default_delta_c)

    def maybe_refresh(self, state: ControlState, *, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        if state.delta_updated_at and (now - state.delta_updated_at) < self.refresh_s:
            return False
        try:
            samples = self.history.fetch_pairs(hours=self.hours)
        except Exception as exc:
            log.warning("delta history fetch failed: %s", exc)
            return False

        estimate = estimate_delta(
            samples,
            target_c=state.target_c,
            steady_tol_c=self.steady_tol_c,
            air_band_c=self.air_band_c,
            floor_max_c=self.floor_max_c,
        )
        a = self.ema_alpha
        if estimate is None:
            # Winter / open door: no near-target unsaturated nights.
            # Decay poisoned Δ toward default instead of freezing a clamp artifact.
            n_raw = len(samples)
            if state.delta_c is None:
                state.delta_c = self.default_delta_c
            else:
                state.delta_c = (1.0 - a) * state.delta_c + a * self.default_delta_c
            state.delta_c = self._clamp_delta(state.delta_c)
            state.delta_samples = 0
            state.delta_updated_at = now
            log.info(
                "delta: no near-target unsaturated samples (%d raw) — "
                "decay toward default -> %.2f °C",
                n_raw,
                state.delta_c,
            )
            return False

        mean_delta, n = estimate
        if state.delta_c is None:
            state.delta_c = mean_delta
        else:
            state.delta_c = (1.0 - a) * state.delta_c + a * mean_delta
        state.delta_c = self._clamp_delta(state.delta_c)
        state.delta_samples = n
        state.delta_updated_at = now
        log.info(
            "delta updated: %.2f °C (n=%d, raw_mean=%.2f)",
            state.delta_c,
            n,
            mean_delta,
        )
        return True

    def _clamp_delta(self, value: float) -> float:
        return max(self.min_delta_c, min(self.max_delta_c, value))


def estimate_delta(
    samples: list[TempPairSample],
    *,
    target_c: Optional[float] = None,
    steady_tol_c: float = 1.0,
    air_band_c: float = 1.5,
    floor_max_c: float = 35.0,
) -> Optional[tuple[float, int]]:
    """Return (mean_delta, n) from night steady samples near the air target.

    Rejects floor-max saturation: those measure open-loop max heat, not the
    dusk inertia offset Δ is supposed to capture.
    """
    near_target: list[float] = []
    # Wider band, still unsaturated — only if near-target pool is empty.
    nearish: list[float] = []

    sat_cut = floor_max_c - 0.5
    wide_band = max(air_band_c * 2.0, air_band_c + 1.0)

    for s in samples:
        if s.is_day:
            continue
        if s.setpoint_c is None:
            continue
        if abs(s.floor_c - s.setpoint_c) > steady_tol_c:
            continue
        # Actuator saturated — learning here inflates Δ forever.
        if s.setpoint_c >= sat_cut:
            continue

        d = s.floor_c - s.air_c
        if target_c is None:
            near_target.append(d)
            continue

        air_err = abs(s.air_c - target_c)
        if air_err <= air_band_c:
            near_target.append(d)
        elif air_err <= wide_band:
            nearish.append(d)

    for pool in (near_target, nearish):
        if len(pool) >= 5:
            trimmed = _trim(pool)
            return statistics.fmean(trimmed), len(trimmed)
    return None


def _trim(values: list[float]) -> list[float]:
    if len(values) < 10:
        return values
    ordered = sorted(values)
    cut = max(1, len(ordered) // 10)
    return ordered[cut:-cut] or ordered
