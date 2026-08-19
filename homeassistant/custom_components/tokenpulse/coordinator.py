"""Polling coordinator for the TokenPulse daemon."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import API_STATE, DOMAIN

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 15


class TokenPulseCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Reads /api/v1/state and hands the payload to every entity."""

    def __init__(self, hass: HomeAssistant, host: str, port: int,
                 token: str | None, scan_interval: int) -> None:
        self.base_url = f"http://{host}:{port}"
        self.token = token
        self._session: aiohttp.ClientSession = async_get_clientsession(hass)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._session.get(
                    f"{self.base_url}{API_STATE}", headers=self.headers
                ) as response:
                    if response.status == 401:
                        raise UpdateFailed("TokenPulse rejected the token")
                    response.raise_for_status()
                    payload = await response.json()
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"cannot reach TokenPulse: {err}") from err
        except TimeoutError as err:
            raise UpdateFailed("TokenPulse timed out") from err

        if not isinstance(payload, dict) or "providers" not in payload:
            raise UpdateFailed("unexpected response from TokenPulse")
        return payload

    def providers(self) -> list[dict[str, Any]]:
        data = self.data or {}
        return [p for p in data.get("providers", []) if isinstance(p, dict)]

    def provider(self, provider_id: str) -> dict[str, Any] | None:
        for entry in self.providers():
            if entry.get("providerId") == provider_id:
                return entry
        return None

    def overview(self) -> dict[str, Any]:
        return (self.data or {}).get("overview", {}) or {}
