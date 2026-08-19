"""TokenPulse integration for Home Assistant.

Reads AI provider spend and quota from a TokenPulse daemon on the LAN and
exposes them as sensors.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_REFRESH,
    CONF_HOST,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import TokenPulseCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

type TokenPulseConfigEntry = ConfigEntry[TokenPulseCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: TokenPulseConfigEntry) -> bool:
    coordinator = TokenPulseCoordinator(
        hass,
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        token=entry.data.get(CONF_TOKEN) or None,
        scan_interval=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    if not hass.services.has_service(DOMAIN, "refresh"):
        async def _refresh(call: ServiceCall) -> None:
            """Ask every configured daemon to poll early, then re-read.

            Resolved per call, not captured at registration: with several
            entries the service must reach all of them, and must survive the
            registering entry being removed."""
            provider = call.data.get("provider")
            session = async_get_clientsession(hass)
            for loaded in hass.config_entries.async_loaded_entries(DOMAIN):
                coord: TokenPulseCoordinator = loaded.runtime_data
                url = f"{coord.base_url}{API_REFRESH}"
                if provider:
                    url = f"{url}?provider={provider}"
                try:
                    async with session.post(url, headers=coord.headers) as response:
                        response.raise_for_status()
                except Exception as err:  # noqa: BLE001 - surfaced as a log line
                    _LOGGER.warning("TokenPulse refresh failed for %s: %s",
                                    coord.base_url, err)
                    continue
                await coord.async_request_refresh()

        hass.services.async_register(DOMAIN, "refresh", _refresh)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: TokenPulseConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and not hass.config_entries.async_loaded_entries(DOMAIN):
        hass.services.async_remove(DOMAIN, "refresh")
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: TokenPulseConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
