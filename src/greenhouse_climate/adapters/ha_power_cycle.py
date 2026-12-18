"""Home Assistant button.press power cycler and SSR switch control."""

from __future__ import annotations

import logging
from typing import Optional

from greenhouse_climate.ha_rest import HaRest

log = logging.getLogger("greenhouse_climate.power_cycle")


class NullPowerCycler:
    def reboot(self) -> bool:
        return False

    def set_power(self, on: bool) -> bool:
        return False

    def power_is_on(self) -> Optional[bool]:
        return None


class HaPowerCycler:
    """Press an ESPHome/HA ``button.*`` entity to start a reboot script."""

    def __init__(
        self,
        ha: HaRest,
        entity_id: str,
        *,
        power_entity: str = "",
        dry_run: bool = False,
    ) -> None:
        self.ha = ha
        self.entity_id = (entity_id or "").strip()
        self.power_entity = (power_entity or "").strip()
        self.dry_run = dry_run

    def reboot(self) -> bool:
        if not self.entity_id:
            return False
        if self.dry_run:
            log.info("dry_run: would press %s", self.entity_id)
            return True
        try:
            self.ha.call_service(
                "button",
                "press",
                {"entity_id": self.entity_id},
            )
            log.warning("power cycle requested via %s", self.entity_id)
            return True
        except Exception as exc:
            log.warning("power cycle failed (%s): %s", self.entity_id, exc)
            return False

    def set_power(self, on: bool) -> bool:
        if not self.power_entity:
            return False
        service = "turn_on" if on else "turn_off"
        if self.dry_run:
            log.info("dry_run: would %s %s", service, self.power_entity)
            return True
        try:
            self.ha.call_service(
                "switch",
                service,
                {"entity_id": self.power_entity},
            )
            log.warning("power %s via %s", "on" if on else "OFF", self.power_entity)
            return True
        except Exception as exc:
            log.warning("power %s failed (%s): %s", service, self.power_entity, exc)
            return False

    def power_is_on(self) -> Optional[bool]:
        if not self.power_entity:
            return None
        try:
            payload = self.ha.get_state(self.power_entity)
            raw = str(payload.get("state") or "").strip().lower()
        except Exception as exc:
            log.warning("power state failed (%s): %s", self.power_entity, exc)
            return None
        if raw == "on":
            return True
        if raw == "off":
            return False
        return None


def make_power_cycler(
    ha: HaRest,
    entity_id: Optional[str],
    *,
    power_entity: Optional[str] = None,
    dry_run: bool = False,
) -> HaPowerCycler | NullPowerCycler:
    reboot_id = str(entity_id or "").strip()
    switch_id = str(power_entity or "").strip()
    if not reboot_id and not switch_id:
        return NullPowerCycler()
    return HaPowerCycler(
        ha, reboot_id, power_entity=switch_id, dry_run=dry_run
    )
