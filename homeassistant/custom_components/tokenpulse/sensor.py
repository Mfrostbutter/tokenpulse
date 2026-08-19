"""TokenPulse sensors.

Entities are built from whatever the daemon reports, so adding a provider to
config.toml surfaces it in Home Assistant after a reload; nothing here needs
to know the provider list up front.
"""

from __future__ import annotations

from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TokenPulseConfigEntry
from .coordinator import TokenPulseCoordinator
from .entity import TokenPulseEntity

SPEND_WINDOW_LABELS = {
    "today": "Spend today",
    "mtd": "Spend month to date",
    "7d": "Spend 7 days",
    "30d": "Spend 30 days",
    "total": "Spend total",
}

COUNTER_LABELS = {
    "input_tokens": "Input tokens",
    "output_tokens": "Output tokens",
    "cache_read_tokens": "Cache read tokens",
    "cache_write_tokens": "Cache write tokens",
    "cached_tokens": "Cached tokens",
    "total_tokens": "Total tokens",
    "tokens_per_hour": "Tokens per hour",
    "requests": "Requests",
    "sessions": "Sessions",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TokenPulseConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _discover() -> None:
        new: list[SensorEntity] = []
        for entity in _build(coordinator):
            if entity.unique_id not in known:
                known.add(entity.unique_id)
                new.append(entity)
        if new:
            async_add_entities(new)

    _discover()
    # A provider added to the daemon later shows up without restarting HA.
    entry.async_on_unload(coordinator.async_add_listener(_discover))


def _build(coordinator: TokenPulseCoordinator) -> list[SensorEntity]:
    entities: list[SensorEntity] = []

    overview = coordinator.overview()
    if overview:
        currency = overview.get("currency", "USD")
        entities.extend([
            TokenPulseOverviewSensor(
                coordinator, "spend_today", "Spend today",
                lambda o: o.get("spend", {}).get("today"),
                unit=currency, device_class=SensorDeviceClass.MONETARY,
                state_class=SensorStateClass.TOTAL, icon="mdi:cash-clock"),
            TokenPulseOverviewSensor(
                coordinator, "spend_mtd", "Spend month to date",
                lambda o: o.get("spend", {}).get("mtd"),
                unit=currency, device_class=SensorDeviceClass.MONETARY,
                state_class=SensorStateClass.TOTAL, icon="mdi:cash-multiple"),
            TokenPulseOverviewSensor(
                coordinator, "worst_quota", "Highest quota used",
                lambda o: (o.get("worstQuota") or {}).get("pct"),
                unit=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
                icon="mdi:gauge-full"),
            TokenPulseOverviewSensor(
                coordinator, "alert_count", "Active alerts",
                lambda o: len(o.get("alerts", []) or []),
                state_class=SensorStateClass.MEASUREMENT, icon="mdi:alert"),
            TokenPulseOverviewSensor(
                coordinator, "healthy_sources", "Healthy sources",
                lambda o: o.get("healthyCount"),
                state_class=SensorStateClass.MEASUREMENT, icon="mdi:check-network"),
        ])

    for provider in coordinator.providers():
        provider_id = provider.get("providerId")
        name = provider.get("displayName") or provider_id
        if not provider_id:
            continue

        for entry in provider.get("spend", []) or []:
            window = entry.get("window")
            if not window:
                continue
            entities.append(TokenPulseSpendSensor(
                coordinator, provider_id, name, window,
                entry.get("currency", "USD")))

        for quota in provider.get("quotas", []) or []:
            scope = quota.get("scope")
            if not scope:
                continue
            entities.append(TokenPulseQuotaSensor(
                coordinator, provider_id, name, scope, quota.get("label", scope)))
            if quota.get("resetsAt") is not None:
                entities.append(TokenPulseQuotaResetSensor(
                    coordinator, provider_id, name, scope, quota.get("label", scope)))

        for counter in provider.get("counters", []) or []:
            key = counter.get("key")
            if not key:
                continue
            entities.append(TokenPulseCounterSensor(
                coordinator, provider_id, name, key, counter.get("unit", "tokens")))

        entities.append(TokenPulseHealthSensor(coordinator, provider_id, name))

    return entities


class TokenPulseOverviewSensor(TokenPulseEntity, SensorEntity):
    """A rollup across every provider."""

    def __init__(self, coordinator: TokenPulseCoordinator, key: str, name: str,
                 extract: Callable[[dict[str, Any]], Any], unit: str | None = None,
                 device_class: SensorDeviceClass | None = None,
                 state_class: SensorStateClass | None = None,
                 icon: str | None = None) -> None:
        super().__init__(coordinator, "overview", "TokenPulse", key)
        self._extract = extract
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_icon = icon

    @property
    def native_value(self) -> Any:
        return self._extract(self.coordinator.overview())


class TokenPulseSpendSensor(TokenPulseEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_icon = "mdi:cash"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str, window: str, currency: str) -> None:
        super().__init__(coordinator, provider_id, provider_name, f"spend_{window}")
        self._window = window
        self._attr_name = SPEND_WINDOW_LABELS.get(window, f"Spend {window}")
        self._attr_native_unit_of_measurement = currency

    @property
    def native_value(self) -> float | None:
        for entry in (self._provider or {}).get("spend", []) or []:
            if entry.get("window") == self._window:
                return entry.get("amount")
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        for entry in (self._provider or {}).get("spend", []) or []:
            if entry.get("window") == self._window:
                return {"estimated": entry.get("estimated", False)}
        return {}


class TokenPulseQuotaSensor(TokenPulseEntity, SensorEntity):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:gauge"
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str, scope: str, label: str) -> None:
        super().__init__(coordinator, provider_id, provider_name, f"quota_{scope}")
        self._scope = scope
        self._attr_name = f"{label.title()} used"

    def _quota(self) -> dict[str, Any] | None:
        for quota in (self._provider or {}).get("quotas", []) or []:
            if quota.get("scope") == self._scope:
                return quota
        return None

    @property
    def native_value(self) -> float | None:
        quota = self._quota()
        return quota.get("pct") if quota else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        quota = self._quota() or {}
        return {
            "used": quota.get("used"),
            "limit": quota.get("limit"),
            "unit": quota.get("unit"),
            "stale": quota.get("stale", False),
        }


class TokenPulseQuotaResetSensor(TokenPulseEntity, SensorEntity):
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str, scope: str, label: str) -> None:
        super().__init__(coordinator, provider_id, provider_name, f"reset_{scope}")
        self._scope = scope
        self._attr_name = f"{label.title()} resets in"

    @property
    def native_value(self) -> int | None:
        for quota in (self._provider or {}).get("quotas", []) or []:
            if quota.get("scope") == self._scope:
                return quota.get("resetsInSec")
        return None


class TokenPulseCounterSensor(TokenPulseEntity, SensorEntity):
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str, key: str, unit: str) -> None:
        super().__init__(coordinator, provider_id, provider_name, f"counter_{key}")
        self._counter_key = key
        self._attr_name = COUNTER_LABELS.get(key, key.replace("_", " ").capitalize())
        self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self) -> float | None:
        for counter in (self._provider or {}).get("counters", []) or []:
            if counter.get("key") == self._counter_key:
                return counter.get("value")
        return None


class TokenPulseHealthSensor(TokenPulseEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ok", "stale", "error", "disabled", "unconfigured"]
    _attr_icon = "mdi:heart-pulse"

    def __init__(self, coordinator: TokenPulseCoordinator, provider_id: str,
                 provider_name: str) -> None:
        super().__init__(coordinator, provider_id, provider_name, "health")
        self._attr_name = "Health"

    @property
    def available(self) -> bool:
        # Health must report even when the provider itself is failing.
        return self.coordinator.last_update_success and self._provider is not None

    @property
    def native_value(self) -> str | None:
        return (self._provider or {}).get("health")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        provider = self._provider or {}
        return {"error": provider.get("error"), "age_sec": provider.get("ageSec")}
