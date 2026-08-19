"""Provider plugin contract.

A provider is anything that can report usage. Subclass Provider, declare a
PROVIDER_ID, and implement fetch(). The registry finds it automatically.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from ..core.models import (
    HEALTH_UNCONFIGURED,
    Snapshot,
    error_snapshot,
)

# What a provider can report. Declared up front so the UI can lay out a tile
# before the first poll ever lands.
CAP_QUOTA = "quota"
CAP_SPEND = "spend"
CAP_COUNTERS = "counters"
CAP_PUSH = "push"

# Providers polled by the scheduler vs. fed by an external push.
MODE_POLL = "poll"
MODE_PUSH = "push"


class ProviderError(Exception):
    """A poll failed in a way worth showing the user."""


class ConfigError(ProviderError):
    """The provider is present but not usably configured."""


@dataclass
class ProviderContext:
    """Everything a provider gets handed at construction time."""

    provider_id: str
    options: Mapping[str, Any] = field(default_factory=dict)
    secret: Callable[[str, Optional[str]], Optional[str]] = lambda name, default=None: default
    http: Any = None
    log: Any = None
    state_dir: Any = None

    def option(self, key: str, default: Any = None) -> Any:
        value = self.options.get(key, default)
        return default if value is None else value

    def require_secret(self, *names: str) -> str:
        """First resolvable secret wins. Raises ConfigError naming what to set."""
        for name in names:
            value = self.secret(name, None)
            if value:
                return value
        raise ConfigError("set one of: {0}".format(", ".join(names)))


class Provider(abc.ABC):
    """Base class for every usage source."""

    PROVIDER_ID: str = ""
    DISPLAY_NAME: str = ""
    KIND: str = "api"
    ACCENT: str = "#38bdf8"
    CAPABILITIES: Sequence[str] = (CAP_SPEND,)
    MODE: str = MODE_POLL
    # Seconds between polls. Providers that cost money to query should be slow.
    DEFAULT_INTERVAL: int = 300
    # Minimum the operator is allowed to configure, so a typo cannot hammer an API.
    MIN_INTERVAL: int = 30

    def __init__(self, context: ProviderContext) -> None:
        self.context = context
        self.provider_id = context.provider_id or self.PROVIDER_ID
        self.display_name = str(context.option("display_name", self.DISPLAY_NAME
                                               or self.PROVIDER_ID))
        self.accent = str(context.option("accent", self.ACCENT))
        self.log = context.log
        self._interval = self._resolve_interval()

    def _resolve_interval(self) -> int:
        raw = self.context.option("interval_sec", self.DEFAULT_INTERVAL)
        try:
            wanted = int(raw)
        except (TypeError, ValueError):
            wanted = self.DEFAULT_INTERVAL
        return max(self.MIN_INTERVAL, wanted)

    @property
    def interval_sec(self) -> int:
        return self._interval

    def validate(self) -> None:
        """Raise ConfigError when the provider cannot possibly work. Optional."""

    @abc.abstractmethod
    def fetch(self) -> Snapshot:
        """Return a fresh Snapshot, or raise ProviderError."""

    # Helpers subclasses use to build results without repeating boilerplate.

    def snapshot(self, **kwargs: Any) -> Snapshot:
        kwargs.setdefault("provider_id", self.provider_id)
        kwargs.setdefault("display_name", self.display_name)
        kwargs.setdefault("observed_at", int(time.time()))
        kwargs.setdefault("kind", self.KIND)
        kwargs.setdefault("accent", self.accent)
        return Snapshot(**kwargs)

    def unconfigured(self, message: str) -> Snapshot:
        return error_snapshot(self.provider_id, self.display_name, message,
                              kind=self.KIND, accent=self.accent,
                              health=HEALTH_UNCONFIGURED)

    def describe(self) -> Dict[str, Any]:
        return {
            "providerId": self.provider_id,
            "displayName": self.display_name,
            "kind": self.KIND,
            "accent": self.accent,
            "capabilities": list(self.CAPABILITIES),
            "mode": self.MODE,
            "intervalSec": self.interval_sec,
        }
