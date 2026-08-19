"""Binary sensors: the things worth writing an automation against."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TokenPulseConfigEntry
from .entity import TokenPulseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TokenPulseConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([
        TokenPulseAlertSensor(coordinator),
        TokenPulseCriticalSensor(coordinator),
    ])


class TokenPulseAlertSensor(TokenPulseEntity, BinarySensorEntity):
    """On whenever any provider is over the warn threshold or unhealthy."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:alert-outline"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "overview", "TokenPulse", "alert")
        self._attr_name = "Alert"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.overview().get("alerts"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        alerts = self.coordinator.overview().get("alerts", []) or []
        return {
            "count": len(alerts),
            "titles": [a.get("title") for a in alerts[:10]],
            "worst_level": alerts[0].get("level") if alerts else None,
        }


class TokenPulseCriticalSensor(TokenPulseEntity, BinarySensorEntity):
    """On only for critical quota, so an automation can act without noise."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:gauge-full"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "overview", "TokenPulse", "critical")
        self._attr_name = "Quota critical"

    @property
    def is_on(self) -> bool:
        alerts = self.coordinator.overview().get("alerts", []) or []
        return any(a.get("level") == "critical" for a in alerts)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        worst = self.coordinator.overview().get("worstQuota") or {}
        return {
            "provider": worst.get("provider"),
            "label": worst.get("label"),
            "pct": worst.get("pct"),
            "resets_in_sec": worst.get("resetsInSec"),
        }
