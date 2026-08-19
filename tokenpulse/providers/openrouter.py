"""OpenRouter usage and remaining credit.

/api/v1/key works with an ordinary inference key and reports daily, weekly and
monthly spend FOR THAT KEY ONLY. /api/v1/credits and /api/v1/activity need a
management key and report the whole account.

The two scopes are never merged. Spend rows stay key-scoped; account figures
arrive as counters prefixed `account_`. activity covers the last 30 COMPLETED
UTC days, so it excludes today; meta.activityThrough carries the last date it
actually covers.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    WINDOW_30D,
    WINDOW_7D,
    WINDOW_MTD,
    WINDOW_TODAY,
    WINDOW_TOTAL,
    Counter,
    Quota,
    SCOPE_CREDIT,
    Spend,
    UNIT_CREDITS,
    UNIT_USD,
)
from .base import CAP_QUOTA, CAP_SPEND, Provider, ProviderError

KEY_URL = "https://openrouter.ai/api/v1/key"
CREDITS_URL = "https://openrouter.ai/api/v1/credits"
ACTIVITY_URL = "https://openrouter.ai/api/v1/activity"
MAX_ACTIVITY_ROWS = 5000


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class OpenRouterProvider(Provider):
    PROVIDER_ID = "openrouter"
    DISPLAY_NAME = "OpenRouter"
    KIND = "api"
    ACCENT = "#6467f2"
    CAPABILITIES = (CAP_SPEND, CAP_QUOTA)
    DEFAULT_INTERVAL = 300
    MIN_INTERVAL = 60

    def __init__(self, context) -> None:
        super().__init__(context)
        self.secret_names = self._secret_names()
        self.management_secrets = self._management_secret_names()
        self.include_byok = bool(context.option("include_byok", False))

    def _secret_names(self) -> Tuple[str, ...]:
        configured = self.context.option("secret_name", None)
        if isinstance(configured, str) and configured:
            return (configured,)
        if isinstance(configured, (list, tuple)):
            return tuple(str(n) for n in configured if n)
        return ("OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY")

    def _management_secret_names(self) -> Tuple[str, ...]:
        configured = self.context.option("management_secret_name", None)
        if isinstance(configured, str) and configured:
            return (configured,)
        if isinstance(configured, (list, tuple)):
            return tuple(str(n) for n in configured if n)
        # Tried silently. Absent management key just means no account figures.
        return ("OPENROUTER_MANAGEMENT_KEY", "OPEN_ROUTER_MGMT_KEY")

    def validate(self) -> None:
        self.context.require_secret(*self.secret_names)

    def _headers(self, *secret_names: str) -> Dict[str, str]:
        names = secret_names or self.secret_names
        key = self.context.require_secret(*names)
        return {"Authorization": "Bearer {0}".format(key)}

    def fetch(self):
        payload = self.context.http.get_json(KEY_URL, headers=self._headers())
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise ProviderError("unexpected /key response")
        data = payload["data"]

        def value(base: str) -> float:
            total = _number(data.get(base)) or 0.0
            if self.include_byok:
                total += _number(data.get("byok_" + base)) or 0.0
            return total

        spend: List[Spend] = [
            Spend(WINDOW_TODAY, value("usage_daily")),
            Spend(WINDOW_7D, value("usage_weekly")),
            Spend(WINDOW_MTD, value("usage_monthly")),
            Spend(WINDOW_TOTAL, value("usage")),
        ]

        quotas: List[Quota] = []
        limit = _number(data.get("limit"))
        remaining = _number(data.get("limit_remaining"))
        if limit and limit > 0:
            used = limit - remaining if remaining is not None else value("usage")
            quotas.append(Quota(
                scope=SCOPE_CREDIT,
                label="KEY LIMIT",
                used=max(0.0, used),
                limit=limit,
                unit=UNIT_USD,
                resets_at=_reset_epoch(data.get("limit_reset")),
            ))

        meta: Dict[str, Any] = {
            "label": str(data.get("label") or "")[:40],
            "freeTier": bool(data.get("is_free_tier", False)),
        }
        if remaining is not None:
            meta["limitRemaining"] = round(remaining, 4)

        counters: List[Counter] = []
        activity = self._activity()
        if activity is not None:
            counters.extend(activity.counters)
            meta.update(activity.meta)
        credits = self._credits()
        if credits is not None:
            purchased, used = credits
            counters.append(Counter("credits_purchased", purchased,
                                    unit="credits", window=WINDOW_TOTAL))
            counters.append(Counter("credits_used", used,
                                    unit="credits", window=WINDOW_TOTAL))
            if purchased > 0:
                quotas.append(Quota(
                    scope=SCOPE_CREDIT,
                    label="CREDITS",
                    used=used,
                    limit=purchased,
                    unit=UNIT_CREDITS,
                ))
            meta["creditsRemaining"] = round(purchased - used, 4)

        return self.snapshot(spend=tuple(spend), quotas=tuple(quotas),
                             counters=tuple(counters), meta=meta)

    def _activity(self) -> Optional["_Activity"]:
        """Account-wide usage for the last 30 completed UTC days, per day and
        model. Needs a management key. Silent when absent or unreadable."""
        if not self.management_secrets:
            return None
        try:
            payload = self.context.http.get_json(
                ACTIVITY_URL, headers=self._headers(*self.management_secrets))
        except Exception:
            return None
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return None

        spend = requests = prompt = completion = reasoning = 0.0
        per_model: Dict[str, float] = {}
        latest = ""
        for row in rows[:MAX_ACTIVITY_ROWS]:
            if not isinstance(row, dict):
                continue
            used = _number(row.get("usage")) or 0.0
            if self.include_byok:
                used += _number(row.get("byok_usage_inference")) or 0.0
            spend += used
            requests += _number(row.get("requests")) or 0.0
            prompt += _number(row.get("prompt_tokens")) or 0.0
            completion += _number(row.get("completion_tokens")) or 0.0
            reasoning += _number(row.get("reasoning_tokens")) or 0.0
            model = row.get("model") or row.get("model_permaslug")
            if isinstance(model, str) and model:
                per_model[model] = per_model.get(model, 0.0) + used
            date = row.get("date")
            if isinstance(date, str) and date:
                # Live responses carry "2026-08-17 00:00:00", not a bare date.
                # Fixed width, so a string compare still finds the max.
                day = date[:10]
                if day > latest:
                    latest = day

        if not rows:
            return None

        counters = [
            Counter("account_spend_30d", round(spend, 6), unit=UNIT_USD,
                    window=WINDOW_30D),
            Counter("account_requests_30d", requests, unit="requests",
                    window=WINDOW_30D),
            Counter("account_prompt_tokens_30d", prompt, unit="tokens",
                    window=WINDOW_30D),
            Counter("account_completion_tokens_30d", completion, unit="tokens",
                    window=WINDOW_30D),
        ]
        if reasoning:
            counters.append(Counter("account_reasoning_tokens_30d", reasoning,
                                    unit="tokens", window=WINDOW_30D))

        meta: Dict[str, Any] = {"accountModels": len(per_model)}
        if latest:
            # Names the last day actually covered, so nobody reads this as live.
            meta["activityThrough"] = latest
        if per_model:
            top = max(per_model.items(), key=lambda kv: kv[1])
            meta["accountTopModel"] = top[0][:48]
        return _Activity(tuple(counters), meta)

    def _credits(self) -> Optional[Tuple[float, float]]:
        """Account-wide credit balance. Silent when no management key is set."""
        if not self.management_secrets:
            return None
        try:
            payload = self.context.http.get_json(
                CREDITS_URL, headers=self._headers(*self.management_secrets))
        except Exception:
            # A missing or non-management key must not fail the whole provider.
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            return None
        data = payload["data"]
        purchased = _number(data.get("total_credits"))
        used = _number(data.get("total_usage"))
        if purchased is None or used is None:
            return None
        return purchased, used



class _Activity:
    """Parsed /activity rollup: counters plus meta."""

    __slots__ = ("counters", "meta")

    def __init__(self, counters, meta):
        self.counters = counters
        self.meta = meta


def _reset_epoch(limit_reset: Any) -> Optional[int]:
    """OpenRouter reports a reset cadence, not a timestamp. Project the next UTC boundary."""
    if not isinstance(limit_reset, str):
        return None
    now = dt.datetime.now(dt.timezone.utc)
    token = limit_reset.strip().lower()
    if token in ("daily", "day"):
        nxt = (now + dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
    elif token in ("weekly", "week"):
        nxt = (now + dt.timedelta(days=7 - now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
    elif token in ("monthly", "month"):
        nxt = (now.replace(day=28) + dt.timedelta(days=7)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return int(nxt.timestamp())
