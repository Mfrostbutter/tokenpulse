"""Shared entity base for TokenPulse."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import TokenPulseCoordinator


class TokenPulseEntity(CoordinatorEntity[TokenPulseCoordinator]):
    """Base entity. One HA device per tracked provider, plus one for the daemon."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str, key: str) -> None:
        super().__init__(coordinator)
        self._provider_id = provider_id
        self._provider_name = provider_name
        self._key = key
        self._attr_unique_id = f"{coordinator.base_url}_{provider_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.base_url}_{provider_id}")},
            name=provider_name,
            manufacturer=MANUFACTURER,
            model="Usage source" if provider_id != "overview" else "Daemon",
            configuration_url=coordinator.base_url,
        )

    @property
    def _provider(self) -> dict[str, Any] | None:
        return self.coordinator.provider(self._provider_id)

    @property
    def available(self) -> bool:
        if not self.coordinator.last_update_success:
            return False
        if self._provider_id == "overview":
            return True
        provider = self._provider
        # A provider the daemon cannot read is unavailable, not zero. Reporting
        # zero spend for a broken key would quietly look like a cheap day.
        return provider is not None and provider.get("health") in ("ok", "stale")
