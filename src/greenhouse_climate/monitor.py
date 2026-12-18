"""Debounced thermostat health alerts, autoreboot, and panel link watch."""

from __future__ import annotations

import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Protocol, Union, runtime_checkable

from greenhouse_climate.adapters.notifier import Notifier, NullNotifier
from greenhouse_climate.governor import TickResult
from greenhouse_climate.state_store import ControlState

log = logging.getLogger("greenhouse_climate.monitor")

KEY_FLOOR = "floor"
KEY_WRITE_HVAC = "write_hvac"
KEY_COLD = "cold"
KEY_AIR = "air"
REBOOT_KEYS = frozenset({KEY_FLOOR, KEY_WRITE_HVAC, KEY_AIR})

TextFn = Callable[[str], str]


@runtime_checkable
class PowerCycler(Protocol):
    def reboot(self) -> bool: ...

    def set_power(self, on: bool) -> bool: ...

    def power_is_on(self) -> Optional[bool]: ...


class NullPowerCycler:
    def reboot(self) -> bool:
        return False

    def set_power(self, on: bool) -> bool:
        return False

    def power_is_on(self) -> Optional[bool]:
        return None


@dataclass(frozen=True)
class MonitorParams:
    alert_after_s: float = 1800.0
    air_alert_after_s: float = 3600.0
    deadband_c: float = 0.5


@dataclass(frozen=True)
class RebootParams:
    enabled: bool = False
    cooldown_s: float = 7200.0
    max_per_day: int = 2


@dataclass(frozen=True)
class PanelLinkParams:
    after_s: float = 300.0


class AlertMonitor:
    def __init__(
        self,
        notifier: Notifier,
        params: MonitorParams,
        *,
        power_cycler: Optional[PowerCycler] = None,
    ) -> None:
        self.notifier = notifier or NullNotifier()
        self.params = params
        self.power_cycler: PowerCycler = power_cycler or NullPowerCycler()

    def evaluate(
        self,
        state: ControlState,
        result: TickResult,
        *,
        now: Optional[float] = None,
        reboot: Optional[RebootParams] = None,
    ) -> None:
        now = time.time() if now is None else now
        reboot = reboot or RebootParams()
        if state.safety_latched:
            # Cutoff owns the heater; do not reboot (that would restore power).
            return

        if not state.enabled:
            # Drop timers while disabled so re-enable starts a fresh window.
            for key in (KEY_FLOOR, KEY_WRITE_HVAC, KEY_COLD, KEY_AIR):
                self._clear_quiet(state, key)
            return

        degraded = set(result.degraded or [])
        self._track(
            state,
            KEY_AIR,
            bad="air" in degraded,
            now=now,
            after_s=self.params.air_alert_after_s,
            down_text=lambda dur: (
                f"🔴 greenhouse: датчик воздуха недоступен {dur}"
            ),
            up_text="🟢 greenhouse: датчик воздуха снова доступен",
            event="air_down",
            up_event="air_up",
            detail=result,
            reboot=reboot,
        )
        self._track(
            state,
            KEY_FLOOR,
            bad="floor" in degraded,
            now=now,
            down_text=lambda dur: (
                f"🔴 greenhouse: термостат недоступен {dur} "
                f"(нет чтения пола)"
            ),
            up_text="🟢 greenhouse: термостат снова доступен",
            event="floor_down",
            up_event="floor_up",
            detail=result,
            reboot=reboot,
        )

        reasons: list[str] = []
        if "write" in degraded:
            reasons.append("запись уставки")
        if "hvac" in degraded:
            reasons.append("HVAC не heat")
        reason_s = ", ".join(reasons) if reasons else "управление"
        self._track(
            state,
            KEY_WRITE_HVAC,
            bad="write" in degraded or "hvac" in degraded,
            now=now,
            down_text=lambda dur: (
                f"🔴 greenhouse: термостат не управляется {dur} ({reason_s})"
            ),
            up_text="🟢 greenhouse: управление термостатом восстановилось",
            event="write_hvac_down",
            up_event="write_hvac_up",
            detail=result,
            reboot=reboot,
        )

        cold = (
            result.air_c is not None
            and result.air_c < state.target_c - self.params.deadband_c
        )
        air_s = f"{result.air_c:.1f}" if result.air_c is not None else "?"
        target_s = f"{state.target_c:.1f}"
        self._track(
            state,
            KEY_COLD,
            bad=cold,
            now=now,
            down_text=lambda dur: (
                f"🔴 greenhouse: воздух {html.escape(air_s)}°C при цели "
                f"{html.escape(target_s)}°C уже {dur}"
            ),
            up_text=(
                f"🟢 greenhouse: воздух снова у цели "
                f"({html.escape(air_s)}°C / {html.escape(target_s)}°C)"
            ),
            event="cold_down",
            up_event="cold_up",
            detail=result,
            reboot=reboot,
        )

    def _clear_quiet(self, state: ControlState, key: str) -> None:
        state.alert_fault_since.pop(key, None)
        state.alert_sent.pop(key, None)

    def _track(
        self,
        state: ControlState,
        key: str,
        *,
        bad: bool,
        now: float,
        down_text: Union[str, TextFn],
        up_text: str,
        event: str,
        up_event: str,
        detail: TickResult,
        reboot: RebootParams,
        after_s: Optional[float] = None,
    ) -> None:
        since_map = state.alert_fault_since
        sent_map = state.alert_sent
        threshold = self.params.alert_after_s if after_s is None else after_s

        if bad:
            if key not in since_map:
                since_map[key] = now
            since = since_map[key]
            elapsed = now - since
            if elapsed >= threshold:
                reboot_note = ""
                if key in REBOOT_KEYS and (
                    not sent_map.get(key) or self._reboot_due(state, reboot, now=now)
                ):
                    reboot_note = self._maybe_reboot(state, reboot, now=now)
                if not sent_map.get(key):
                    dur = _fmt_duration(elapsed)
                    text = down_text(dur) if callable(down_text) else down_text
                    if reboot_note:
                        text = f"{text} {reboot_note}"
                    ok = self.notifier.send(
                        text,
                        event=event,
                        dedup_key=f"greenhouse-climate:{key}:down",
                        priority=50,
                    )
                    if ok:
                        sent_map[key] = True
                        log.warning(
                            "alert %s after %.0fs degraded=%s air=%s",
                            key,
                            elapsed,
                            detail.degraded,
                            detail.air_c,
                        )
                    else:
                        log.warning("alert %s enqueue failed (will retry)", key)
                elif reboot_note.startswith("+"):
                    # First attempt was skipped (cooldown/limit); retry later.
                    self.notifier.send(
                        f"🔁 greenhouse: повторный {reboot_note.lstrip('+ ').strip()} "
                        f"после продолжающегося отказа ({key})",
                        event=f"{event}_reboot_retry",
                        dedup_key=f"greenhouse-climate:{key}:reboot-retry",
                        priority=50,
                    )
            return

        if sent_map.get(key):
            ok = self.notifier.send(
                up_text,
                event=up_event,
                dedup_key=f"greenhouse-climate:{key}:up",
                priority=50,
            )
            if ok:
                log.info("alert %s cleared", key)
            else:
                log.warning("alert %s recovery enqueue failed", key)
        since_map.pop(key, None)
        sent_map.pop(key, None)

    def _reboot_due(
        self,
        state: ControlState,
        reboot: RebootParams,
        *,
        now: float,
    ) -> bool:
        if not reboot.enabled or reboot.max_per_day <= 0:
            return False
        day = _utc_day(now)
        count = 0 if state.reboot_day != day else state.reboot_count_day
        if count >= reboot.max_per_day:
            return False
        if state.reboot_last_at and (now - state.reboot_last_at) < reboot.cooldown_s:
            return False
        return True

    def _maybe_reboot(
        self,
        state: ControlState,
        reboot: RebootParams,
        *,
        now: float,
    ) -> str:
        if not reboot.enabled or reboot.max_per_day <= 0:
            return ""
        day = _utc_day(now)
        if state.reboot_day != day:
            state.reboot_day = day
            state.reboot_count_day = 0
        if state.reboot_count_day >= reboot.max_per_day:
            log.info("autoreboot skipped: max_per_day=%s", reboot.max_per_day)
            return "(reboot: лимит/сутки)"
        if state.reboot_last_at and (now - state.reboot_last_at) < reboot.cooldown_s:
            log.info("autoreboot skipped: cooldown")
            return "(reboot: cooldown)"
        if not self.power_cycler.reboot():
            log.warning("autoreboot request failed")
            return "(reboot: ошибка запроса)"
        state.reboot_last_at = now
        state.reboot_count_day += 1
        return "+ запрошен reboot"


@dataclass(frozen=True)
class SafetyParams:
    overheat_c: float = 35.0
    unavail_cut_after_s: float = 3600.0
    restore_wait_s: float = 600.0
    floor_min_c: float = 15.0


class SafetyGuard:
    """Hard heater cutoff: floor above thermostat max, or hung climate.

    Runs even when comfort control is disabled. A hung thermostat can keep
    the relay closed with no cloud reading, so power must be removed at the SSR.
    """

    def __init__(
        self,
        notifier: Notifier,
        params: SafetyParams,
        *,
        power_cycler: Optional[PowerCycler] = None,
        floor: Optional[object] = None,
        dry_run: bool = False,
    ) -> None:
        self.notifier = notifier or NullNotifier()
        self.params = params
        self.power_cycler: PowerCycler = power_cycler or NullPowerCycler()
        self.floor = floor
        self.dry_run = dry_run

    def evaluate(
        self,
        state: ControlState,
        result: Optional[TickResult] = None,
        *,
        now: Optional[float] = None,
    ) -> None:
        now = time.time() if now is None else now
        floor_c = self._read_floor(result)
        if floor_c is not None:
            state.last_floor_c = floor_c
            state.last_floor_at = now
            state.safety_floor_missing_since = None
        elif state.safety_floor_missing_since is None:
            state.safety_floor_missing_since = now

        if state.safety_latched:
            self._hold_or_release(state, floor_c, now=now)
            return

        if floor_c is not None and floor_c > self.params.overheat_c:
            self._trip(
                state,
                reason="overheat",
                now=now,
                text=(
                    f"🛑 greenhouse: пол {floor_c:.1f}°C выше лимита "
                    f"{self.params.overheat_c:.1f}°C — питание термостата снято"
                ),
            )
            return

        if (
            floor_c is None
            and state.last_floor_c is not None
            and state.last_floor_c > self.params.overheat_c
        ):
            self._trip(
                state,
                reason="overheat_lost",
                now=now,
                text=(
                    f"🛑 greenhouse: связь с термостатом пропала при поле "
                    f"{state.last_floor_c:.1f}°C (лимит {self.params.overheat_c:.1f}°C) "
                    f"— питание снято"
                ),
            )
            return

        missing_since = state.safety_floor_missing_since
        if floor_c is None and missing_since is not None:
            power_on = self.power_cycler.power_is_on()
            if power_on is False:
                return
            elapsed = now - missing_since
            if elapsed >= self.params.unavail_cut_after_s:
                self._trip(
                    state,
                    reason="unavail",
                    now=now,
                    text=(
                        f"🛑 greenhouse: термостат недоступен "
                        f"{_fmt_duration(elapsed)} — питание снято, "
                        f"чтобы пол не грелся без контроля"
                    ),
                )

    def _hold_or_release(
        self,
        state: ControlState,
        floor_c: Optional[float],
        *,
        now: float,
    ) -> None:
        power_on = self.power_cycler.power_is_on()
        if power_on is not True:
            state.safety_restore_at = 0.0
            if power_on is None:
                self.power_cycler.set_power(False)
            return

        # Power is back on (manual restore). Keep off again if still unsafe.
        if state.safety_restore_at <= 0:
            state.safety_restore_at = now
        if floor_c is not None and floor_c > self.params.overheat_c:
            self._trip(
                state,
                reason="overheat",
                now=now,
                text=(
                    f"🛑 greenhouse: пол всё ещё {floor_c:.1f}°C выше лимита "
                    f"{self.params.overheat_c:.1f}°C — питание снова снято"
                ),
            )
            return
        if floor_c is None:
            if now - state.safety_restore_at >= self.params.restore_wait_s:
                self._trip(
                    state,
                    reason="unavail",
                    now=now,
                    text=(
                        "🛑 greenhouse: после включения термостат снова недоступен "
                        "— питание снято"
                    ),
                )
            return
        if floor_c <= self.params.overheat_c:
            state.safety_latched = False
            state.safety_reason = ""
            state.safety_restore_at = 0.0
            state.safety_alert_sent = False
            log.warning("safety latch cleared: floor=%.1f", floor_c)
            self.notifier.send(
                f"🟢 greenhouse: пол {floor_c:.1f}°C, защита снята, управление возвращено",
                event="safety_clear",
                dedup_key="greenhouse-climate:safety:clear",
                priority=50,
            )

    def _trip(
        self,
        state: ControlState,
        *,
        reason: str,
        now: float,
        text: str,
    ) -> None:
        self._shed_heat()
        cut_ok = self.power_cycler.set_power(False)
        state.safety_latched = True
        state.safety_reason = reason
        state.safety_cut_at = now
        state.safety_restore_at = 0.0
        log.error("safety trip %s cut_ok=%s", reason, cut_ok)
        note = "" if cut_ok else " (SSR: ошибка отключения)"
        if not state.safety_alert_sent:
            ok = self.notifier.send(
                text + note,
                event="safety_cut",
                dedup_key="greenhouse-climate:safety:cut",
                priority=0,
            )
            if ok:
                state.safety_alert_sent = True

    def _read_floor(self, result: Optional[TickResult]) -> Optional[float]:
        if self.floor is not None:
            try:
                return float(self.floor.read_current_c())
            except Exception as exc:
                log.warning("safety floor read failed: %s", exc)
                return None
        if result is None:
            return None
        return result.floor_c

    def _shed_heat(self) -> None:
        floor = self.floor
        if floor is None or self.dry_run:
            return
        try:
            floor.set_hvac_mode("off")
        except Exception as exc:
            log.warning("safety hvac off failed: %s", exc)
        try:
            floor.write_setpoint_c(self.params.floor_min_c)
        except Exception as exc:
            log.warning("safety setpoint min failed: %s", exc)


class PanelLinkMonitor:
    """Watch ESPHome/HA entity availability for the panel SSR block."""

    def __init__(
        self,
        notifier: Notifier,
        *,
        entity_id: str,
        get_state: Callable[[str], dict],
        params: Optional[PanelLinkParams] = None,
    ) -> None:
        self.notifier = notifier or NullNotifier()
        self.entity_id = (entity_id or "").strip()
        self.get_state = get_state
        self.params = params or PanelLinkParams()

    def evaluate(
        self,
        state: ControlState,
        *,
        now: Optional[float] = None,
    ) -> None:
        if not self.entity_id:
            return
        now = time.time() if now is None else now
        try:
            payload = self.get_state(self.entity_id)
            raw = str(payload.get("state") or "").strip().lower()
        except Exception as exc:
            log.warning("panel link state failed: %s", exc)
            raw = "unavailable"

        bad = raw in {"unavailable", "unknown", ""}
        if bad:
            if state.panel_link_fault_since is None:
                state.panel_link_fault_since = now
            elapsed = now - state.panel_link_fault_since
            if elapsed >= self.params.after_s and not state.panel_link_alert_sent:
                ok = self.notifier.send(
                    "🔴 panel: нет связи с блоком реле",
                    event="panel_link_down",
                    dedup_key="panel:link:down",
                    priority=50,
                )
                if ok:
                    state.panel_link_alert_sent = True
                    log.warning("panel link down after %.0fs", elapsed)
                else:
                    log.warning("panel link down enqueue failed")
            return

        if state.panel_link_alert_sent:
            ok = self.notifier.send(
                "🟢 panel: блок реле снова в сети",
                event="panel_link_up",
                dedup_key="panel:link:up",
                priority=50,
            )
            if ok:
                log.info("panel link recovered")
            else:
                log.warning("panel link up enqueue failed")
                return
        state.panel_link_fault_since = None
        state.panel_link_alert_sent = False


def _utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours = minutes // 60
    rem = minutes % 60
    if rem == 0:
        return f"{hours} ч"
    return f"{hours} ч {rem} мин"
