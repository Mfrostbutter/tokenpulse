"""TOML configuration with defaults that already work on a fresh Pi."""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

try:
    import tomllib
except ImportError:  # 3.10 and earlier
    tomllib = None  # type: ignore[assignment]

LOG = logging.getLogger("tokenpulse.config")

DEFAULT_CONFIG_PATHS = (
    Path("/etc/tokenpulse/config.toml"),
    Path.home() / ".config" / "tokenpulse" / "config.toml",
    Path("config.toml"),
)

DEFAULTS: Dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8770,
        "serve_ui": True,
        "cors_origins": [],
        # Names a secret. When it resolves, write endpoints (refresh, backlight,
        # admin) require it as a bearer token from non-loopback clients.
        "api_token_secret": "API_TOKEN",
    },
    "store": {
        "path": "/var/lib/tokenpulse/history.db",
        "retention_days": 400,
        "bucket_sec": 900,
    },
    "secrets": {
        "file": "/etc/tokenpulse/secrets.env",
        "env_prefix": "TOKENPULSE_",
        "infisical": {
            "enabled": False,
            "api_url": "",
            "project_id": "",
            "env": "prod",
            "path": "/",
            "binary": "",
            # Universal-auth machine identity. These two name secrets that must
            # resolve from the environment or the secrets file, never from
            # Infisical itself.
            "client_id_secret": "INFISICAL_CLIENT_ID",
            "client_secret_secret": "INFISICAL_CLIENT_SECRET",
        },
    },
    "ingest": {
        "enabled": True,
        "token_secret": "INGEST_TOKEN",
        "max_body_bytes": 262144,
        "stale_after_sec": 180,
    },
    "mqtt": {
        "enabled": False,
        "host": "127.0.0.1",
        "port": 1883,
        "username_secret": "",
        "password_secret": "",
        "discovery_prefix": "homeassistant",
        "base_topic": "tokenpulse",
        "publish_interval_sec": 60,
    },
    "ui": {
        "title": "TokenPulse",
        "rotate_sec": 24,
        "rotate_enabled": True,
        "poll_sec": 5,
        "currency": "USD",
        "screen_off_start": "",
        "screen_off_end": "",
        "backlight_path": "/sys/class/backlight/10-0045/brightness",
        "backlight_max": 255,
    },
    "alerts": {
        "quota_warn_pct": 75.0,
        "quota_critical_pct": 90.0,
        "spend_daily_warn": 0.0,
        "stale_after_sec": 900,
    },
    "plugins": {
        "dir": "/etc/tokenpulse/plugins",
    },
    "logging": {
        "level": "INFO",
    },
    "providers": [],
}


@dataclass
class ProviderConfig:
    id: str
    type: str
    enabled: bool = True
    display_name: str = ""
    accent: str = ""
    interval_sec: Optional[int] = None
    options: Dict[str, Any] = field(default_factory=dict)

    def as_options(self) -> Dict[str, Any]:
        merged = dict(self.options)
        if self.display_name:
            merged["display_name"] = self.display_name
        if self.accent:
            merged["accent"] = self.accent
        if self.interval_sec is not None:
            merged["interval_sec"] = self.interval_sec
        return merged


@dataclass
class Config:
    raw: Dict[str, Any]
    source: Optional[Path] = None
    # Web-console overlay, persisted separately from the hand-edited TOML.
    overrides: Dict[str, Any] = field(default_factory=dict)

    def set_path(self, path: str, value: Any) -> None:
        node = self.raw
        parts = path.split(".")
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value

    def section(self, name: str) -> Dict[str, Any]:
        value = self.raw.get(name, {})
        return value if isinstance(value, dict) else {}

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return default if node is None else node

    @property
    def providers(self) -> List[ProviderConfig]:
        out: List[ProviderConfig] = []
        seen = set()
        for entry in self.raw.get("providers", []) or []:
            if not isinstance(entry, dict):
                LOG.warning("skipping non-table provider entry")
                continue
            provider_type = str(entry.get("type", "")).strip()
            if not provider_type:
                LOG.warning("skipping provider with no type: %r", entry.get("id"))
                continue
            provider_id = str(entry.get("id") or provider_type).strip()
            if provider_id in seen:
                LOG.warning("duplicate provider id %s, skipping the later one", provider_id)
                continue
            seen.add(provider_id)
            options = entry.get("options", {})
            interval = entry.get("interval_sec")
            enabled = bool(entry.get("enabled", True))
            override = self.overrides.get("providers", {}).get(provider_id, {})
            if isinstance(override, dict):
                if isinstance(override.get("enabled"), bool):
                    enabled = override["enabled"]
                if isinstance(override.get("interval_sec"), (int, float)):
                    interval = override["interval_sec"]
            out.append(ProviderConfig(
                id=provider_id,
                type=provider_type,
                enabled=enabled,
                display_name=str(entry.get("display_name", "")),
                accent=str(entry.get("accent", "")),
                interval_sec=int(interval) if isinstance(interval, (int, float)) else None,
                options=dict(options) if isinstance(options, dict) else {},
            ))
        return out


def _deep_merge(base: Dict[str, Any], overlay: Mapping[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _apply_env_overrides(data: Dict[str, Any]) -> Dict[str, Any]:
    """TOKENPULSE_SERVER_PORT=9000 overrides [server].port. Ints and bools coerced."""
    for name, raw in os.environ.items():
        if not name.startswith("TOKENPULSE_CFG_"):
            continue
        path = name[len("TOKENPULSE_CFG_"):].lower().split("__")
        if len(path) < 2:
            continue
        node = data
        for part in path[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                break
        else:
            leaf = path[-1]
            current = node.get(leaf)
            node[leaf] = _coerce(raw, current)
    return data


def _coerce(raw: str, current: Any) -> Any:
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            return current
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError:
            return current
    return raw


# Settings the web console may change. Everything else stays TOML-only.
# spec: (kind, low, high) for numbers, (kind,) otherwise.
ADJUSTABLE: Dict[str, tuple] = {
    "ui.title": ("str", 40),
    "ui.rotate_sec": ("int", 5, 600),
    "ui.rotate_enabled": ("bool",),
    "ui.poll_sec": ("int", 2, 120),
    "ui.currency": ("str", 8),
    "ui.screen_off_start": ("hhmm",),
    "ui.screen_off_end": ("hhmm",),
    "alerts.quota_warn_pct": ("float", 1.0, 100.0),
    "alerts.quota_critical_pct": ("float", 1.0, 100.0),
    "alerts.spend_daily_warn": ("float", 0.0, 1000000.0),
    "alerts.stale_after_sec": ("int", 60, 86400),
    "ingest.stale_after_sec": ("int", 30, 86400),
    "mqtt.publish_interval_sec": ("int", 15, 3600),
}
# Adjustable but only picked up by a daemon restart.
RESTART_REQUIRED = frozenset({"mqtt.publish_interval_sec"})


def validate_setting(path: str, value: Any) -> Any:
    """Coerce and range-check one console setting. Raises ValueError."""
    spec = ADJUSTABLE.get(path)
    if spec is None:
        raise ValueError("not adjustable: {0}".format(path))
    kind = spec[0]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("{0} must be true or false".format(path))
        return value
    if kind in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("{0} must be a number".format(path))
        number = int(value) if kind == "int" else float(value)
        if not spec[1] <= number <= spec[2]:
            raise ValueError("{0} must be between {1} and {2}".format(path, spec[1], spec[2]))
        return number
    if kind == "hhmm":
        text = str(value).strip()
        if text == "":
            return ""
        parts = text.split(":")
        if (len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit()
                or not 0 <= int(parts[0]) <= 23 or not 0 <= int(parts[1]) <= 59):
            raise ValueError("{0} must be HH:MM or empty".format(path))
        return "{0:02d}:{1:02d}".format(int(parts[0]), int(parts[1]))
    text = str(value).strip()
    if len(text) > spec[1]:
        raise ValueError("{0} is longer than {1} chars".format(path, spec[1]))
    return text


def validate_provider_override(value: Any) -> Dict[str, Any]:
    """{'enabled': bool, 'interval_sec': int>=30}, both optional."""
    if not isinstance(value, dict):
        raise ValueError("provider override must be an object")
    out: Dict[str, Any] = {}
    if "enabled" in value:
        if not isinstance(value["enabled"], bool):
            raise ValueError("enabled must be true or false")
        out["enabled"] = value["enabled"]
    if "interval_sec" in value:
        raw = value["interval_sec"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 30:
            raise ValueError("interval_sec must be a number >= 30")
        out["interval_sec"] = int(raw)
    if not out:
        raise ValueError("nothing to change")
    return out


def overrides_path(raw: Dict[str, Any]) -> Path:
    """Overlay lives next to the history db: the one place the service can write."""
    store = raw.get("store", {}).get("path", "/var/lib/tokenpulse/history.db")
    return Path(store).parent / "overrides.json"


def apply_overrides(config: Config) -> None:
    """Push stored settings into the live raw tree. Provider overrides apply
    lazily in Config.providers."""
    for path, value in config.overrides.get("settings", {}).items():
        try:
            config.set_path(path, validate_setting(path, value))
        except ValueError as exc:
            LOG.warning("ignoring stored override: %s", exc)


def load_overrides(config: Config) -> None:
    target = overrides_path(config.raw)
    try:
        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        LOG.warning("overrides file %s unreadable: %s", target, exc)
        return
    if isinstance(data, dict):
        config.overrides = {
            "settings": dict(data.get("settings") or {}),
            "providers": dict(data.get("providers") or {}),
        }
        apply_overrides(config)


def save_overrides(config: Config) -> None:
    """Atomic write so a power cut cannot leave half a JSON file."""
    target = overrides_path(config.raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(config.overrides, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")
    os.replace(temp, target)


def load(path: Optional[Path] = None) -> Config:
    candidates = [Path(path)] if path else list(DEFAULT_CONFIG_PATHS)
    chosen: Optional[Path] = None
    data: Dict[str, Any] = {}
    for candidate in candidates:
        if candidate and candidate.is_file():
            if tomllib is None:
                raise RuntimeError("Python 3.11+ is required to read config.toml")
            with candidate.open("rb") as handle:
                data = tomllib.load(handle)
            chosen = candidate
            break
    if chosen is None and path:
        raise FileNotFoundError("config not found: {0}".format(path))
    merged = _apply_env_overrides(_deep_merge(DEFAULTS, data))
    config = Config(raw=merged, source=chosen)
    load_overrides(config)
    return config
