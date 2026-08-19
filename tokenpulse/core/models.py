"""Normalized usage model. Every provider maps into these shapes."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

# Quota scopes. Windows stay semantically distinct so a named model quota can
# never silently stand in for the general plan quota.
SCOPE_SESSION = "session"
SCOPE_WEEKLY = "weekly"
SCOPE_MODEL_WEEKLY = "model_weekly"
SCOPE_MONTHLY = "monthly"
SCOPE_DAILY = "daily"
SCOPE_CREDIT = "credit"
SCOPES = frozenset({
    SCOPE_SESSION, SCOPE_WEEKLY, SCOPE_MODEL_WEEKLY,
    SCOPE_MONTHLY, SCOPE_DAILY, SCOPE_CREDIT,
})

UNIT_PCT = "pct"
UNIT_TOKENS = "tokens"
UNIT_REQUESTS = "requests"
UNIT_USD = "usd"
UNIT_CREDITS = "credits"
UNITS = frozenset({UNIT_PCT, UNIT_TOKENS, UNIT_REQUESTS, UNIT_USD, UNIT_CREDITS})

# Spend windows.
WINDOW_TODAY = "today"
WINDOW_MTD = "mtd"
WINDOW_7D = "7d"
WINDOW_30D = "30d"
WINDOW_TOTAL = "total"

HEALTH_OK = "ok"
HEALTH_STALE = "stale"
HEALTH_ERROR = "error"
HEALTH_DISABLED = "disabled"
HEALTH_UNCONFIGURED = "unconfigured"
HEALTH_STATES = frozenset({
    HEALTH_OK, HEALTH_STALE, HEALTH_ERROR, HEALTH_DISABLED, HEALTH_UNCONFIGURED,
})


def _finite(value: Any) -> bool:
    """True for a real, non-bool, finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def clamp_pct(value: Any) -> Optional[float]:
    """Coerce to a 0-100 percentage, or None when not honestly known."""
    if not _finite(value):
        return None
    return round(min(100.0, max(0.0, float(value))), 2)


def _epoch(value: Any) -> Optional[int]:
    if not _finite(value):
        return None
    number = int(value)
    return number if number >= 0 else None


@dataclass(frozen=True)
class Quota:
    """A consumption window: how much of an allowance is gone, and when it resets."""

    scope: str
    label: str
    pct: Optional[float] = None
    used: Optional[float] = None
    limit: Optional[float] = None
    unit: str = UNIT_PCT
    resets_at: Optional[int] = None
    stale: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "pct", clamp_pct(self.pct))
        object.__setattr__(self, "used", float(self.used) if _finite(self.used) else None)
        object.__setattr__(self, "limit", float(self.limit) if _finite(self.limit) else None)
        object.__setattr__(self, "resets_at", _epoch(self.resets_at))
        object.__setattr__(self, "stale", bool(self.stale))
        if self.scope not in SCOPES:
            raise ValueError("unknown quota scope: {0!r}".format(self.scope))
        if self.unit not in UNITS:
            raise ValueError("unknown quota unit: {0!r}".format(self.unit))
        # Derive a percentage when the provider reported absolutes instead.
        if self.pct is None and self.used is not None and self.limit:
            object.__setattr__(self, "pct", clamp_pct(self.used / self.limit * 100.0))

    def resets_in_seconds(self, now: Optional[float] = None) -> Optional[int]:
        """Seconds until reset, recomputed per read so cached values keep ticking down."""
        if self.resets_at is None:
            return None
        return max(0, int(self.resets_at - (time.time() if now is None else now)))

    def expired(self, now: Optional[float] = None) -> bool:
        remaining = self.resets_in_seconds(now)
        return remaining is not None and remaining <= 0

    def as_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "label": self.label,
            "pct": self.pct,
            "used": self.used,
            "limit": self.limit,
            "unit": self.unit,
            "resetsAt": self.resets_at,
            "resetsInSec": self.resets_in_seconds(now),
            "stale": self.stale,
        }


@dataclass(frozen=True)
class Spend:
    """Money burned in a window."""

    window: str
    amount: float
    currency: str = "USD"
    estimated: bool = False

    def __post_init__(self) -> None:
        if not _finite(self.amount):
            raise ValueError("spend amount must be a finite number")
        object.__setattr__(self, "amount", round(float(self.amount), 6))
        object.__setattr__(self, "currency", str(self.currency).upper()[:8])
        object.__setattr__(self, "estimated", bool(self.estimated))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "window": self.window,
            "amount": self.amount,
            "currency": self.currency,
            "estimated": self.estimated,
        }


@dataclass(frozen=True)
class Counter:
    """A raw tally: tokens, requests, minutes, whatever the provider meters."""

    key: str
    value: float
    unit: str = UNIT_TOKENS
    window: str = WINDOW_TODAY

    def __post_init__(self) -> None:
        if not _finite(self.value):
            raise ValueError("counter value must be a finite number")
        object.__setattr__(self, "value", float(self.value))

    def as_dict(self) -> Dict[str, Any]:
        return {"key": self.key, "value": self.value,
                "unit": self.unit, "window": self.window}


@dataclass(frozen=True)
class Snapshot:
    """One provider at one instant. The only shape the UI ever renders."""

    provider_id: str
    display_name: str
    observed_at: int
    health: str = HEALTH_OK
    error: Optional[str] = None
    quotas: Tuple[Quota, ...] = ()
    spend: Tuple[Spend, ...] = ()
    counters: Tuple[Counter, ...] = ()
    meta: Mapping[str, Any] = field(default_factory=dict)
    accent: str = "#38bdf8"
    kind: str = "api"

    def __post_init__(self) -> None:
        object.__setattr__(self, "quotas", tuple(self.quotas))
        object.__setattr__(self, "spend", tuple(self.spend))
        object.__setattr__(self, "counters", tuple(self.counters))
        object.__setattr__(self, "meta", dict(self.meta))
        if self.health not in HEALTH_STATES:
            raise ValueError("unknown health: {0!r}".format(self.health))

    def quota(self, scope: str) -> Optional[Quota]:
        for item in self.quotas:
            if item.scope == scope:
                return item
        return None

    def spend_for(self, window: str) -> Optional[Spend]:
        for item in self.spend:
            if item.window == window:
                return item
        return None

    def counter_for(self, key: str) -> Optional[Counter]:
        for item in self.counters:
            if item.key == key:
                return item
        return None

    def marked_stale(self, error: Optional[str] = None) -> "Snapshot":
        """Re-serve prior values honestly flagged, never as a fresh reading."""
        return replace(
            self,
            health=HEALTH_STALE,
            error=error or self.error,
            quotas=tuple(replace(q, stale=True) for q in self.quotas),
        )

    def as_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        moment = time.time() if now is None else now
        return {
            "providerId": self.provider_id,
            "displayName": self.display_name,
            "kind": self.kind,
            "accent": self.accent,
            "observedAt": self.observed_at,
            "ageSec": max(0, int(moment - self.observed_at)),
            "health": self.health,
            "error": self.error,
            "quotas": [q.as_dict(moment) for q in self.quotas],
            "spend": [s.as_dict() for s in self.spend],
            "counters": [c.as_dict() for c in self.counters],
            "meta": dict(self.meta),
        }


def error_snapshot(provider_id: str, display_name: str, message: str,
                   kind: str = "api", accent: str = "#38bdf8",
                   health: str = HEALTH_ERROR) -> Snapshot:
    """A failed poll is a first-class result, not an exception the UI must guess about."""
    return Snapshot(
        provider_id=provider_id,
        display_name=display_name,
        observed_at=int(time.time()),
        health=health,
        error=(message or "")[:400] or None,
        kind=kind,
        accent=accent,
    )


def total_spend(snapshots: Sequence[Snapshot], window: str) -> float:
    """Sum one window across providers. Missing data contributes zero, never a guess."""
    total = 0.0
    for snapshot in snapshots:
        entry = snapshot.spend_for(window)
        if entry is not None:
            total += entry.amount
    return round(total, 6)
