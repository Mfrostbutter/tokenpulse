"""Constants for the TokenPulse integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "tokenpulse"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"
CONF_SCAN_INTERVAL = "scan_interval"

DEFAULT_PORT = 8770
DEFAULT_SCAN_INTERVAL = 60
MIN_SCAN_INTERVAL = 10

# The daemon polls providers on its own schedule; this only controls how often
# Home Assistant re-reads the already-computed state.
UPDATE_INTERVAL = timedelta(seconds=DEFAULT_SCAN_INTERVAL)

API_STATE = "/api/v1/state"
API_HEALTH = "/healthz"
API_REFRESH = "/api/v1/refresh"

MANUFACTURER = "TokenPulse"

HEALTH_OK = "ok"
HEALTH_STALE = "stale"
