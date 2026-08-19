"""The hub: builds providers, polls them, and holds the one view the UI reads.

Every provider gets its own thread so a slow API cannot stall the panel. The
HTTP layer only ever reads an immutable snapshot map, so a request never waits
on a network call.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..providers.base import (
    MODE_PUSH,
    ConfigError,
    Provider,
    ProviderContext,
    ProviderError,
)
from .config import Config, ProviderConfig
from .http import HttpClient
from .models import (
    HEALTH_DISABLED,
    HEALTH_ERROR,
    HEALTH_OK,
    HEALTH_STALE,
    HEALTH_UNCONFIGURED,
    Snapshot,
    error_snapshot,
    total_spend,
)
from .registry import Registry
from .secrets import SecretResolver
from .store import Store

LOG = logging.getLogger("tokenpulse.hub")

# Backoff ladder applied on consecutive failures, in multiples of the interval.
_BACKOFF_STEPS = (1, 2, 4, 8, 15, 30)


def _money_remaining(quota) -> Optional[float]:
    """Dollars left on a money-denominated quota. OpenRouter credits are USD."""
    if quota.unit not in ("usd", "credits"):
        return None
    if quota.used is None or quota.limit is None:
        return None
    return round(max(0.0, quota.limit - quota.used), 2)


def _age_text(seconds: float) -> str:
    if seconds >= 3600:
        return "{0:.1f}h".format(seconds / 3600)
    return "{0}m".format(int(seconds // 60)) if seconds >= 60 else "{0}s".format(int(seconds))


class ProviderRunner:
    """One provider, its thread, its last good result, and its failure state."""

    def __init__(self, provider: Provider, hub: "Hub") -> None:
        self.provider = provider
        self.hub = hub
        self.provider_id = provider.provider_id
        self._lock = threading.Lock()
        self._last_good: Optional[Snapshot] = None
        self._current: Snapshot = error_snapshot(
            provider.provider_id, provider.display_name,
            "waiting for first poll", kind=provider.KIND,
            accent=provider.accent, health=HEALTH_UNCONFIGURED)
        self._failures = 0
        self._next_due = 0.0
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self.last_duration_ms: Optional[int] = None

    @property
    def current(self) -> Snapshot:
        with self._lock:
            snapshot = self._current
        # A push provider is never polled, so nothing else re-evaluates its
        # health. A forwarder that died must not keep reading as fresh.
        if self.provider.MODE == MODE_PUSH and snapshot.health == HEALTH_OK:
            ceiling = self.hub.push_stale_sec
            age = time.time() - snapshot.observed_at
            if ceiling and age > ceiling:
                return snapshot.marked_stale(
                    "no push received for {0}".format(_age_text(age)))
        return snapshot

    def _publish(self, snapshot: Snapshot) -> None:
        with self._lock:
            self._current = snapshot
            if snapshot.health == HEALTH_OK:
                self._last_good = snapshot
        self.hub.on_snapshot(snapshot)

    def accept_push(self, snapshot: Snapshot) -> None:
        """Feed a snapshot in from outside, e.g. a workstation forwarder."""
        self._failures = 0
        self._publish(snapshot)

    def poll_once(self) -> Snapshot:
        started = time.monotonic()
        try:
            snapshot = self.provider.fetch()
            self.last_duration_ms = int((time.monotonic() - started) * 1000)
            if not isinstance(snapshot, Snapshot):
                raise ProviderError("fetch() returned {0}".format(type(snapshot).__name__))
            self._failures = 0
            self._publish(snapshot)
            return snapshot
        except ConfigError as exc:
            self.last_duration_ms = int((time.monotonic() - started) * 1000)
            self._failures += 1
            snapshot = error_snapshot(
                self.provider_id, self.provider.display_name, str(exc),
                kind=self.provider.KIND, accent=self.provider.accent,
                health=HEALTH_UNCONFIGURED)
            self._publish(snapshot)
            return snapshot
        except Exception as exc:  # a provider must never take the daemon down
            self.last_duration_ms = int((time.monotonic() - started) * 1000)
            self._failures += 1
            detail = str(exc) or exc.__class__.__name__
            LOG.warning("provider %s failed (%d in a row): %s",
                        self.provider_id, self._failures, detail)
            # Prior values may be re-served, but only flagged stale, never as fresh.
            with self._lock:
                previous = self._last_good
            if previous is not None and not self._expired(previous):
                snapshot = previous.marked_stale(detail)
            else:
                snapshot = error_snapshot(
                    self.provider_id, self.provider.display_name, detail,
                    kind=self.provider.KIND, accent=self.provider.accent,
                    health=HEALTH_ERROR)
            self._publish(snapshot)
            return snapshot

    def _expired(self, snapshot: Snapshot) -> bool:
        """A cached reading dies at its own reset, or at the configured ceiling."""
        now = time.time()
        ceiling = self.hub.stale_ceiling_sec
        if ceiling and now - snapshot.observed_at > ceiling:
            return True
        return any(q.expired(now) for q in snapshot.quotas if q.resets_at is not None)

    def _delay(self) -> float:
        interval = self.provider.interval_sec
        if self._failures:
            step = _BACKOFF_STEPS[min(self._failures - 1, len(_BACKOFF_STEPS) - 1)]
            interval *= step
        # Jitter keeps several providers from waking in lockstep after a restart.
        return interval * (0.85 + random.random() * 0.3)

    def start(self) -> None:
        if self.provider.MODE == MODE_PUSH:
            return
        self._thread = threading.Thread(
            target=self._run, name="poll-{0}".format(self.provider_id), daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        # Stagger cold start so a dozen providers do not all fire at second zero.
        self._wake.wait(random.random() * 2.0)
        while not self.hub.stopping.is_set():
            self._wake.clear()
            self.poll_once()
            delay = self._delay()
            self._next_due = time.time() + delay
            self._wake.wait(delay)

    def describe(self) -> Dict[str, Any]:
        info = self.provider.describe()
        info.update({
            "failures": self._failures,
            "nextDueAt": int(self._next_due) or None,
            "lastDurationMs": self.last_duration_ms,
        })
        return info


class Hub:
    def __init__(self, config: Config, registry: Optional[Registry] = None,
                 store: Optional[Store] = None) -> None:
        self.config = config
        self.stopping = threading.Event()
        self.started_at = int(time.time())

        secrets_file = config.get("secrets.file")
        self.secrets = SecretResolver(
            secrets_file=Path(secrets_file) if secrets_file else None,
            infisical=config.get("secrets.infisical", {}),
            env_prefix=str(config.get("secrets.env_prefix", "TOKENPULSE_")),
        )
        self.http = HttpClient()
        self.store = store if store is not None else Store(
            Path(config.get("store.path", "/var/lib/tokenpulse/history.db")),
            bucket_sec=int(config.get("store.bucket_sec", 900)),
            retention_days=int(config.get("store.retention_days", 400)),
        )
        self.registry = registry or Registry().load_all(
            Path(config.get("plugins.dir")) if config.get("plugins.dir") else None)

        self.runners: Dict[str, ProviderRunner] = {}
        self.disabled: List[Dict[str, str]] = []
        self._listeners: List[Callable[[Snapshot], None]] = []
        self._build_providers()

    # Ceilings read live so a console change applies without a restart.

    @property
    def stale_ceiling_sec(self) -> int:
        return int(self.config.get("alerts.stale_after_sec", 900) or 0)

    @property
    def push_stale_sec(self) -> int:
        return int(self.config.get("ingest.stale_after_sec", 180) or 0)

    # Construction

    def _build_providers(self) -> None:
        state_dir = Path(self.config.get("store.path", "/var/lib/tokenpulse/history.db")).parent
        for entry in self.config.providers:
            if not entry.enabled:
                self.disabled.append({"id": entry.id, "type": entry.type,
                                      "reason": "disabled in config"})
                continue
            cls = self.registry.get(entry.type)
            if cls is None:
                LOG.error("unknown provider type %r for id %r (known: %s)",
                          entry.type, entry.id, ", ".join(self.registry.types()))
                self.disabled.append({"id": entry.id, "type": entry.type,
                                      "reason": "unknown provider type"})
                continue
            context = ProviderContext(
                provider_id=entry.id,
                options=entry.as_options(),
                secret=self.secrets.get,
                http=self.http,
                log=logging.getLogger("tokenpulse.provider.{0}".format(entry.id)),
                state_dir=state_dir,
            )
            try:
                provider = cls(context)
                provider.validate()
            except ConfigError as exc:
                LOG.warning("provider %s is not configured: %s", entry.id, exc)
                self.disabled.append({"id": entry.id, "type": entry.type,
                                      "reason": str(exc)})
                continue
            except Exception as exc:
                LOG.exception("provider %s failed to construct", entry.id)
                self.disabled.append({"id": entry.id, "type": entry.type,
                                      "reason": repr(exc)})
                continue
            self.runners[entry.id] = ProviderRunner(provider, self)

    # Lifecycle

    def start(self) -> None:
        for runner in self.runners.values():
            runner.start()
        LOG.info("hub started with %d provider(s): %s",
                 len(self.runners), ", ".join(sorted(self.runners)) or "none")

    def stop(self) -> None:
        self.stopping.set()
        for runner in self.runners.values():
            runner.wake()

    def refresh(self, provider_id: Optional[str] = None) -> int:
        """Wake pollers early. Returns how many were nudged."""
        targets = ([self.runners[provider_id]] if provider_id in self.runners
                   else list(self.runners.values()) if provider_id is None else [])
        for runner in targets:
            runner.wake()
        return len(targets)

    # Events

    def add_listener(self, callback: Callable[[Snapshot], None]) -> None:
        self._listeners.append(callback)

    def on_snapshot(self, snapshot: Snapshot) -> None:
        try:
            self.store.record(snapshot)
        except Exception:
            LOG.exception("store rejected a snapshot from %s", snapshot.provider_id)
        for callback in list(self._listeners):
            try:
                callback(snapshot)
            except Exception:
                LOG.exception("snapshot listener failed")

    def ingest(self, snapshot: Snapshot) -> bool:
        """Route a pushed snapshot to its runner. False when the id is unknown."""
        runner = self.runners.get(snapshot.provider_id)
        if runner is None:
            return False
        runner.accept_push(snapshot)
        return True

    # Read views

    def snapshots(self) -> List[Snapshot]:
        return [runner.current for runner in self.runners.values()]

    def snapshot(self, provider_id: str) -> Optional[Snapshot]:
        runner = self.runners.get(provider_id)
        return runner.current if runner else None

    def alerts(self) -> List[Dict[str, Any]]:
        """Threshold and health conditions worth putting on the panel."""
        warn = float(self.config.get("alerts.quota_warn_pct", 75.0))
        critical = float(self.config.get("alerts.quota_critical_pct", 90.0))
        out: List[Dict[str, Any]] = []
        for snapshot in self.snapshots():
            if snapshot.health == HEALTH_ERROR:
                out.append({"level": "error", "providerId": snapshot.provider_id,
                            "title": "{0} unreachable".format(snapshot.display_name),
                            "detail": snapshot.error})
            elif snapshot.health == HEALTH_STALE:
                out.append({"level": "warn", "providerId": snapshot.provider_id,
                            "title": "{0} data is stale".format(snapshot.display_name),
                            "detail": snapshot.error})
            for quota in snapshot.quotas:
                if quota.pct is None:
                    continue
                level = ("critical" if quota.pct >= critical
                         else "warn" if quota.pct >= warn else None)
                if level:
                    title = "{0} {1} at {2:.0f}%".format(
                        snapshot.display_name, quota.label, quota.pct)
                    remaining = _money_remaining(quota)
                    if remaining is not None:
                        # A percentage of an unknown-sized wallet says little.
                        title += " (${0:,.2f} left)".format(remaining)
                    out.append({
                        "level": level,
                        "providerId": snapshot.provider_id,
                        "title": title,
                        "detail": None,
                        "resetsInSec": quota.resets_in_seconds(),
                    })
        daily_warn = float(self.config.get("alerts.spend_daily_warn", 0.0) or 0.0)
        if daily_warn > 0:
            today = total_spend(self.snapshots(), "today")
            if today >= daily_warn:
                out.append({
                    "level": "warn",
                    "providerId": None,
                    "title": "Spend today ${0:,.2f} over ${1:,.2f}".format(
                        today, daily_warn),
                    "detail": None,
                })
        order = {"critical": 0, "error": 1, "warn": 2}
        out.sort(key=lambda item: order.get(item["level"], 9))
        return out

    def overview(self) -> Dict[str, Any]:
        now = time.time()
        snapshots = self.snapshots()
        healthy = sum(1 for s in snapshots if s.health == HEALTH_OK)
        worst = None
        for snapshot in snapshots:
            for quota in snapshot.quotas:
                if quota.pct is None:
                    continue
                candidate = (quota.pct, snapshot.display_name, quota.label,
                             quota.resets_in_seconds(now),
                             _money_remaining(quota))
                if worst is None or candidate[0] > worst[0]:
                    worst = candidate
        return {
            "v": 1,
            "now": int(now),
            "startedAt": self.started_at,
            "uptimeSec": int(now) - self.started_at,
            "providerCount": len(snapshots),
            "healthyCount": healthy,
            "spend": {
                "today": total_spend(snapshots, "today"),
                "mtd": total_spend(snapshots, "mtd"),
                "30d": total_spend(snapshots, "30d"),
            },
            "currency": str(self.config.get("ui.currency", "USD")),
            "worstQuota": None if worst is None else {
                "pct": worst[0], "provider": worst[1],
                "label": worst[2], "resetsInSec": worst[3],
                "remainingUsd": worst[4],
            },
            "alerts": self.alerts(),
        }

    def describe(self) -> Dict[str, Any]:
        return {
            "providers": [r.describe() for r in self.runners.values()],
            "disabled": list(self.disabled),
            "availableTypes": self.registry.describe(),
            "loadErrors": self.registry.load_errors,
            "store": self.store.stats(),
            "configSource": str(self.config.source) if self.config.source else None,
        }
