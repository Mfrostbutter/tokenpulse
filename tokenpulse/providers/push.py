"""Push-mode provider.

Holds a slot the daemon never polls. A forwarder on a workstation POSTs to
/api/v1/ingest and the snapshot lands here. This is how usage that only exists
on a laptop, like Claude Code plan quota, reaches the panel.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    HEALTH_UNCONFIGURED,
    SCOPES,
    UNITS,
    Counter,
    Quota,
    Snapshot,
    Spend,
    error_snapshot,
)
from .base import (
    CAP_COUNTERS,
    CAP_PUSH,
    CAP_QUOTA,
    CAP_SPEND,
    MODE_PUSH,
    Provider,
    ProviderError,
)

MAX_QUOTAS = 8
MAX_SPEND = 8
MAX_COUNTERS = 24
MAX_META_KEYS = 16
MAX_STRING = 120


class PushProvider(Provider):
    PROVIDER_ID = "push"
    DISPLAY_NAME = "Pushed"
    KIND = "push"
    ACCENT = "#a78bfa"
    CAPABILITIES = (CAP_PUSH, CAP_QUOTA, CAP_SPEND, CAP_COUNTERS)
    MODE = MODE_PUSH
    DEFAULT_INTERVAL = 60

    def fetch(self) -> Snapshot:
        # Never called: MODE_PUSH keeps the scheduler off this provider.
        return error_snapshot(
            self.provider_id, self.display_name,
            "waiting for a push from the forwarder",
            kind=self.KIND, accent=self.accent, health=HEALTH_UNCONFIGURED)


def _clean_string(value: Any, limit: int = MAX_STRING) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = "".join(ch for ch in value if ch.isprintable()).strip()
    return stripped[:limit] or None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def parse_payload(payload: Any, allowed_ids: Tuple[str, ...],
                  max_future_sec: int = 120) -> Snapshot:
    """Turn an untrusted ingest body into a Snapshot, or raise ProviderError.

    Everything is bounded and re-validated here. A forwarder is trusted to
    authenticate, never to be well-behaved.
    """
    if not isinstance(payload, dict):
        raise ProviderError("body must be a JSON object")

    provider_id = _clean_string(payload.get("providerId"), 64)
    if not provider_id:
        raise ProviderError("providerId is required")
    if allowed_ids and provider_id not in allowed_ids:
        raise ProviderError("unknown providerId: {0}".format(provider_id))

    now = int(time.time())
    observed = payload.get("observedAt")
    observed_at = int(observed) if isinstance(observed, (int, float)) else now
    # A clock-skewed forwarder must not park a snapshot in the future.
    observed_at = min(max(0, observed_at), now + max_future_sec)

    quotas: List[Quota] = []
    for entry in (payload.get("quotas") or [])[:MAX_QUOTAS]:
        if not isinstance(entry, dict):
            continue
        scope = _clean_string(entry.get("scope"), 32)
        if scope not in SCOPES:
            continue
        unit = _clean_string(entry.get("unit"), 16) or "pct"
        if unit not in UNITS:
            unit = "pct"
        resets_at = entry.get("resetsAt")
        try:
            quotas.append(Quota(
                scope=scope,
                label=_clean_string(entry.get("label"), 40) or scope.upper(),
                pct=_number(entry.get("pct")),
                used=_number(entry.get("used")),
                limit=_number(entry.get("limit")),
                unit=unit,
                resets_at=int(resets_at) if isinstance(resets_at, (int, float)) else None,
                stale=bool(entry.get("stale", False)),
            ))
        except ValueError:
            continue

    spend: List[Spend] = []
    for entry in (payload.get("spend") or [])[:MAX_SPEND]:
        if not isinstance(entry, dict):
            continue
        amount = _number(entry.get("amount"))
        window = _clean_string(entry.get("window"), 16)
        if amount is None or not window:
            continue
        try:
            spend.append(Spend(window, amount,
                               _clean_string(entry.get("currency"), 8) or "USD",
                               bool(entry.get("estimated", False))))
        except ValueError:
            continue

    counters: List[Counter] = []
    for entry in (payload.get("counters") or [])[:MAX_COUNTERS]:
        if not isinstance(entry, dict):
            continue
        key = _clean_string(entry.get("key"), 40)
        value = _number(entry.get("value"))
        if not key or value is None:
            continue
        unit = _clean_string(entry.get("unit"), 16) or "tokens"
        try:
            counters.append(Counter(key, value, unit,
                                    _clean_string(entry.get("window"), 16) or "today"))
        except ValueError:
            continue

    meta: Dict[str, Any] = {}
    raw_meta = payload.get("meta")
    if isinstance(raw_meta, dict):
        for key, value in list(raw_meta.items())[:MAX_META_KEYS]:
            clean_key = _clean_string(key, 40)
            if not clean_key:
                continue
            if isinstance(value, bool) or isinstance(value, (int, float)):
                meta[clean_key] = value
            else:
                clean_value = _clean_string(value, MAX_STRING)
                if clean_value is not None:
                    meta[clean_key] = clean_value

    health = _clean_string(payload.get("health"), 16) or "ok"
    if health not in ("ok", "stale", "error", "disabled", "unconfigured"):
        health = "ok"

    return Snapshot(
        provider_id=provider_id,
        display_name=_clean_string(payload.get("displayName"), 40) or provider_id,
        observed_at=observed_at,
        health=health,
        error=_clean_string(payload.get("error"), 200),
        quotas=tuple(quotas),
        spend=tuple(spend),
        counters=tuple(counters),
        meta=meta,
        accent=_clean_accent(payload.get("accent")),
        kind=_clean_string(payload.get("kind"), 16) or "push",
    )


def _clean_accent(value: Any) -> str:
    text = _clean_string(value, 9) or ""
    if (len(text) in (4, 7) and text.startswith("#")
            and all(c in "0123456789abcdefABCDEF" for c in text[1:])):
        return text
    return "#a78bfa"
