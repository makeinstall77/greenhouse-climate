"""HTTP API + control loop (stdlib only)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlparse

from greenhouse_climate.adapters import (
    HaAirTemperature,
    HaDayNight,
    HaFloorThermostat,
    HaSunWeatherHint,
    HaTemperatureHistory,
    make_notifier,
    make_power_cycler,
)
from greenhouse_climate.config import Settings, load_env_file
from greenhouse_climate.delta_model import DeltaModel
from greenhouse_climate.governor import GovernorParams, SetpointGovernor
from greenhouse_climate.ha_rest import HaRest
from greenhouse_climate.monitor import (
    AlertMonitor,
    MonitorParams,
    PanelLinkMonitor,
    PanelLinkParams,
    RebootParams,
    SafetyGuard,
    SafetyParams,
)
from greenhouse_climate.state_store import StateStore

log = logging.getLogger("greenhouse_climate")


class Controller:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = StateStore(settings.state_path)
        self.store.load()
        self.ha = HaRest(settings.ha_url, settings.ha_token)
        self.air = HaAirTemperature(self.ha, settings.air_entity)
        self.floor = HaFloorThermostat(
            self.ha,
            settings.floor_climate_entity,
            dry_run=settings.dry_run,
            tuya_device_id=settings.floor_tuya_device_id,
            tuya_host=settings.floor_tuya_host,
            tuya_local_key=settings.floor_tuya_local_key,
            tuya_protocol=settings.floor_tuya_protocol,
            mode_dp=settings.floor_mode_dp,
            manual_dp_value=settings.floor_manual_dp_value,
        )
        self.day_night = HaDayNight(self.ha, settings.sun_entity)
        self.solar_hint = HaSunWeatherHint(
            self.ha, self.day_night, settings.weather_entity
        )
        history = HaTemperatureHistory(
            self.ha,
            air_entity=settings.air_entity,
            floor_climate_entity=settings.floor_climate_entity,
            sun_entity=settings.sun_entity,
        )
        self.delta = DeltaModel(
            history,
            hours=settings.delta_hours,
            refresh_s=settings.delta_refresh_s,
            ema_alpha=settings.delta_ema_alpha,
            steady_tol_c=settings.delta_steady_tol_c,
            default_delta_c=settings.default_delta_c,
            min_delta_c=settings.delta_min_c,
            max_delta_c=settings.delta_max_c,
            air_band_c=settings.delta_air_band_c,
            floor_max_c=settings.floor_max_c,
        )
        self.governor = SetpointGovernor(
            self.air,
            self.floor,
            self.day_night,
            self.delta,
            GovernorParams(
                deadband_c=settings.deadband_c,
                floor_min_c=settings.floor_min_c,
                floor_max_c=settings.floor_max_c,
                setpoint_step_c=settings.setpoint_step_c,
                min_write_interval_s=settings.min_write_interval_s,
                boost_day_c=settings.boost_day_c,
                boost_night_c=settings.boost_night_c,
                margin_c=settings.margin_c,
                solar_offset_c=settings.solar_offset_c,
                trend_fall_c=settings.trend_fall_c,
                trend_rise_c=settings.trend_rise_c,
                trend_window_s=settings.trend_window_s,
                trend_min_s=settings.trend_min_s,
                trend_max_s=settings.trend_max_s,
                falling_hold_band_c=settings.falling_hold_band_c,
                overshoot_cool_c=settings.overshoot_cool_c,
            ),
            solar_hint=self.solar_hint,
        )
        notifier = make_notifier(settings.notifier_url)
        self.power_cycler = make_power_cycler(
            self.ha,
            settings.reboot_entity,
            power_entity=settings.power_entity,
            dry_run=settings.dry_run,
        )
        self.monitor = AlertMonitor(
            notifier,
            MonitorParams(
                alert_after_s=settings.alert_after_s,
                air_alert_after_s=settings.air_alert_after_s,
                deadband_c=settings.deadband_c,
            ),
            power_cycler=self.power_cycler,
        )
        self.safety = SafetyGuard(
            notifier,
            SafetyParams(
                overheat_c=settings.overheat_c,
                unavail_cut_after_s=settings.unavail_cut_after_s,
                floor_min_c=settings.floor_min_c,
            ),
            power_cycler=self.power_cycler,
            floor=self.floor,
            dry_run=settings.dry_run,
        )
        self.panel_link = PanelLinkMonitor(
            notifier,
            entity_id=settings.panel_link_entity,
            get_state=self.ha.get_state,
            params=PanelLinkParams(after_s=settings.panel_link_after_s),
        )
        # Defaults match ha/helpers.yaml; overwritten each tick from HA.
        self._reboot_params = RebootParams(
            enabled=True, cooldown_s=7200.0, max_per_day=2
        )
        self._lock = threading.RLock()
        self._last_tick: Optional[dict[str, Any]] = None
        self._stop = threading.Event()

    def status(self) -> dict[str, Any]:
        with self._lock:
            st = self.store.state
            out = {
                "ok": True,
                "enabled": st.enabled,
                "target_c": st.target_c,
                "mode": st.mode,
                "delta_c": self.delta.effective_delta(st),
                "delta_samples": st.delta_samples,
                "delta_updated_at": st.delta_updated_at,
                "solar_guess": st.solar_guess,
                "falling_guess": st.falling_guess,
                "likely_sun": st.likely_sun,
                "degraded": list(st.degraded),
                "last_setpoint_c": st.last_setpoint_c,
                "dry_run": self.settings.dry_run,
                "autoreboot": self._reboot_params.enabled,
                "reboot_cooldown_s": self._reboot_params.cooldown_s,
                "reboot_max_per_day": self._reboot_params.max_per_day,
                "reboot_last_at": st.reboot_last_at or None,
                "reboot_count_day": st.reboot_count_day,
                "panel_link_alert": st.panel_link_alert_sent,
                "safety_latched": st.safety_latched,
                "safety_reason": st.safety_reason or None,
                "last_floor_c": st.last_floor_c,
                "last_tick": self._last_tick,
            }
            return out

    def set_control(self, *, enabled: Optional[bool] = None, target_c: Optional[float] = None) -> dict[str, Any]:
        with self._lock:
            st = self.store.state
            if enabled is not None:
                st.enabled = bool(enabled)
            if target_c is not None:
                st.target_c = float(target_c)
            self.store.save()
            self._push_helpers()
            return self.status()

    def sync_helpers_from_ha(self) -> None:
        """Pull control settings from HA input_* helpers (UI card)."""
        with self._lock:
            st = self.store.state
            try:
                en = self.ha.get_state(self.settings.helper_enabled)
                en_state = en.get("state")
                if en_state in {"on", "off"}:
                    st.enabled = en_state == "on"
                    st.helper_enabled_seen = en_state
                tgt = self.ha.get_state(self.settings.helper_target)
                tgt_val = float(tgt.get("state"))
                st.target_c = tgt_val
                st.helper_target_seen = tgt_val
            except Exception as exc:
                log.warning("helper sync failed: %s", exc)
            self._sync_reboot_helpers()

    def _sync_reboot_helpers(self) -> None:
        """Read autoreboot knobs from HA (fail soft → keep last params)."""
        enabled = self._reboot_params.enabled
        cooldown_min = self._reboot_params.cooldown_s / 60.0
        max_per_day = self._reboot_params.max_per_day
        try:
            en = self.ha.get_state(self.settings.helper_autoreboot)
            en_state = en.get("state")
            if en_state in {"on", "off"}:
                enabled = en_state == "on"
        except Exception as exc:
            log.warning("autoreboot helper sync failed: %s", exc)
        try:
            cd = self.ha.get_state(self.settings.helper_reboot_cooldown)
            cooldown_min = float(cd.get("state"))
        except Exception as exc:
            log.warning("reboot cooldown helper sync failed: %s", exc)
        try:
            mx = self.ha.get_state(self.settings.helper_reboot_max)
            max_per_day = int(float(mx.get("state")))
        except Exception as exc:
            log.warning("reboot max helper sync failed: %s", exc)
        self._reboot_params = RebootParams(
            enabled=enabled,
            cooldown_s=max(0.0, cooldown_min) * 60.0,
            max_per_day=max(0, max_per_day),
        )

    def _push_helpers(self) -> None:
        st = self.store.state
        try:
            en = "on" if st.enabled else "off"
            self.ha.call_service(
                "input_boolean",
                "turn_on" if st.enabled else "turn_off",
                {"entity_id": self.settings.helper_enabled},
            )
            self.ha.call_service(
                "input_number",
                "set_value",
                {"entity_id": self.settings.helper_target, "value": st.target_c},
            )
            st.helper_enabled_seen = en
            st.helper_target_seen = st.target_c
        except Exception as exc:
            log.warning("helper push failed: %s", exc)

    def loop_once(self) -> None:
        self.sync_helpers_from_ha()
        with self._lock:
            try:
                # Cut power before any heat/write if the floor is unsafe.
                self.safety.evaluate(self.store.state)
            except Exception:
                log.exception("safety guard failed")
            result = self.governor.tick(self.store.state)
            try:
                self.monitor.evaluate(
                    self.store.state,
                    result,
                    reboot=self._reboot_params,
                )
            except Exception:
                log.exception("alert monitor failed")
            try:
                self.panel_link.evaluate(self.store.state)
            except Exception:
                log.exception("panel link monitor failed")
            self._last_tick = {
                "mode": result.mode,
                "air_c": result.air_c,
                "floor_c": result.floor_c,
                "setpoint_c": result.setpoint_c,
                "desired_c": result.desired_c,
                "written": result.written,
                "solar_guess": result.solar_guess,
                "falling_guess": result.falling_guess,
                "likely_sun": result.likely_sun,
                "degraded": list(result.degraded),
                "is_day": result.is_day,
                "delta_c": result.delta_c,
                "ts": time.time(),
            }
            self.store.save()

    def run_loop(self) -> None:
        log.info("control loop started (interval=%.0fs dry_run=%s)", self.settings.loop_seconds, self.settings.dry_run)
        while not self._stop.is_set():
            try:
                self.loop_once()
            except Exception:
                log.exception("control loop tick failed")
            self._stop.wait(self.settings.loop_seconds)

    def stop(self) -> None:
        self._stop.set()


def make_handler(controller: Controller, api_key: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            log.debug("http: " + fmt, *args)

        def _auth_ok(self) -> bool:
            if not api_key:
                return True
            return self.headers.get("X-Api-Key") == api_key

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/health":
                self._send(200, {"ok": True})
                return
            if not self._auth_ok():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            if path == "/v1/status":
                self._send(200, controller.status())
                return
            if path == "/v1/control":
                self._send(200, controller.status())
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if not self._auth_ok():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            if path != "/v1/control":
                self._send(404, {"ok": False, "error": "not found"})
                return
            data = self._read_json()
            enabled = data.get("enabled")
            target = data.get("target_c", data.get("target"))
            if enabled is not None and not isinstance(enabled, bool):
                self._send(400, {"ok": False, "error": "enabled must be bool"})
                return
            if target is not None:
                try:
                    target = float(target)
                except (TypeError, ValueError):
                    self._send(400, {"ok": False, "error": "target_c must be number"})
                    return
            self._send(200, controller.set_control(enabled=enabled, target_c=target))

        def do_POST(self) -> None:  # noqa: N802
            # Allow POST as alias for PATCH /v1/control (TG bots often prefer POST)
            if urlparse(self.path).path == "/v1/control":
                self.do_PATCH()
                return
            self._send(404, {"ok": False, "error": "not found"})

    return Handler


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    env_path = os.environ.get("GREENHOUSE_CLIMATE_ENV", "/etc/greenhouse-climate.env")
    load_env_file(env_path)
    # Also allow local .env during development
    load_env_file(os.path.join(os.getcwd(), ".env"))

    settings = Settings.from_env()
    controller = Controller(settings)

    handler = make_handler(controller, settings.api_key)
    server = ThreadingHTTPServer((settings.listen, settings.port), handler)
    loop_thread = threading.Thread(target=controller.run_loop, name="control-loop", daemon=True)
    loop_thread.start()

    log.info("listening on %s:%s", settings.listen, settings.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        controller.stop()
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
