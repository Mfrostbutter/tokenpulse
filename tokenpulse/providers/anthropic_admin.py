"""Anthropic organization spend and token volume via the Admin API.

Needs an admin key (sk-ant-admin...) or an org OAuth token. A plain sk-ant-api
key cannot read these endpoints.

Gotcha the docs bury: cost_report `amount` is a decimal STRING in the lowest
currency unit (cents). "123.78912" is $1.2378912.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    WINDOW_MTD,
    WINDOW_TODAY,
    Counter,
    Quota,
    SCOPE_MONTHLY,
    Spend,
    UNIT_USD,
)
from .base import CAP_COUNTERS, CAP_SPEND, Provider, ProviderError

API_ROOT = "https://api.anthropic.com/v1/organizations"
ANTHROPIC_VERSION = "2023-06-01"
MAX_PAGES = 12


def _rfc3339(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cents_to_units(raw: Any) -> Decimal:
    """cost_report amounts are decimal strings in cents."""
    try:
        return Decimal(str(raw)) / Decimal(100)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


class AnthropicAdminProvider(Provider):
    PROVIDER_ID = "anthropic_admin"
    DISPLAY_NAME = "Anthropic"
    KIND = "api"
    ACCENT = "#d97757"
    CAPABILITIES = (CAP_SPEND, CAP_COUNTERS)
    DEFAULT_INTERVAL = 900
    MIN_INTERVAL = 120

    def __init__(self, context) -> None:
        super().__init__(context)
        self.secret_names = self._secret_names()
        self.budget = self._float_option("monthly_budget", 0.0)
        self.include_tokens = bool(context.option("include_tokens", True))
        self.workspace_ids = list(context.option("workspace_ids", []) or [])

    def _secret_names(self) -> Tuple[str, ...]:
        configured = self.context.option("secret_name", None)
        if isinstance(configured, str) and configured:
            return (configured,)
        if isinstance(configured, (list, tuple)):
            return tuple(str(n) for n in configured if n)
        return ("ANTHROPIC_ADMIN_KEY", "ANTHROPIC_ADMIN_API_KEY")

    def _float_option(self, key: str, default: float) -> float:
        try:
            return float(self.context.option(key, default))
        except (TypeError, ValueError):
            return default

    def validate(self) -> None:
        self.context.require_secret(*self.secret_names)

    def _headers(self) -> Dict[str, str]:
        key = self.context.require_secret(*self.secret_names)
        headers = {"anthropic-version": ANTHROPIC_VERSION}
        # Admin keys authenticate with x-api-key; org OAuth tokens use Bearer.
        if key.startswith("sk-ant-"):
            headers["x-api-key"] = key
        else:
            headers["Authorization"] = "Bearer {0}".format(key)
        return headers

    def _paged(self, path: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        headers = self._headers()
        buckets: List[Dict[str, Any]] = []
        page: Optional[str] = None
        for _ in range(MAX_PAGES):
            query = dict(params)
            if page:
                query["page"] = page
            payload = self.context.http.get_json(
                "{0}/{1}".format(API_ROOT, path), headers=headers, params=query)
            if not isinstance(payload, dict):
                raise ProviderError("unexpected {0} response".format(path))
            buckets.extend(b for b in payload.get("data", []) if isinstance(b, dict))
            if not payload.get("has_more"):
                break
            page = payload.get("next_page")
            if not page:
                break
        return buckets

    def _month_start(self) -> dt.datetime:
        now = dt.datetime.now(dt.timezone.utc)
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def _today_start(self) -> dt.datetime:
        now = dt.datetime.now(dt.timezone.utc)
        return now.replace(hour=0, minute=0, second=0, microsecond=0)

    def fetch(self):
        month_start = self._month_start()
        today_start = self._today_start()
        params: Dict[str, Any] = {
            "starting_at": _rfc3339(month_start),
            "bucket_width": "1d",
            "limit": 31,
        }
        if self.workspace_ids:
            params["workspace_ids[]"] = self.workspace_ids

        buckets = self._paged("cost_report", params)

        month_total = Decimal(0)
        today_total = Decimal(0)
        currency = "USD"
        today_key = today_start.strftime("%Y-%m-%d")
        for bucket in buckets:
            bucket_day = str(bucket.get("starting_at", ""))[:10]
            for result in bucket.get("results", []):
                if not isinstance(result, dict):
                    continue
                amount = _cents_to_units(result.get("amount"))
                currency = str(result.get("currency") or currency)
                month_total += amount
                if bucket_day == today_key:
                    today_total += amount

        spend = [
            Spend(WINDOW_MTD, float(month_total), currency),
            Spend(WINDOW_TODAY, float(today_total), currency),
        ]

        counters: List[Counter] = []
        meta: Dict[str, Any] = {"buckets": len(buckets)}
        if self.include_tokens:
            counters, top_model = self._token_counters(today_start)
            if top_model:
                meta["topModel"] = top_model

        quotas: List[Quota] = []
        if self.budget > 0:
            quotas.append(Quota(
                scope=SCOPE_MONTHLY,
                label="MONTH BUDGET",
                used=float(month_total),
                limit=self.budget,
                unit=UNIT_USD,
                resets_at=int(_next_month(month_start).timestamp()),
            ))

        return self.snapshot(spend=tuple(spend), counters=tuple(counters),
                             quotas=tuple(quotas), meta=meta)

    def _token_counters(self, today_start: dt.datetime
                        ) -> Tuple[List[Counter], Optional[str]]:
        try:
            buckets = self._paged("usage_report/messages", {
                "starting_at": _rfc3339(today_start),
                "bucket_width": "1d",
                "limit": 2,
                "group_by[]": ["model"],
            })
        except ProviderError:
            return [], None

        totals = {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0}
        per_model: Dict[str, float] = {}
        for bucket in buckets:
            for result in bucket.get("results", []):
                if not isinstance(result, dict):
                    continue
                creation = result.get("cache_creation") or {}
                written = (float(creation.get("ephemeral_1h_input_tokens", 0) or 0)
                           + float(creation.get("ephemeral_5m_input_tokens", 0) or 0))
                inp = float(result.get("uncached_input_tokens", 0) or 0)
                out = float(result.get("output_tokens", 0) or 0)
                totals["input"] += inp
                totals["output"] += out
                totals["cache_read"] += float(result.get("cache_read_input_tokens", 0) or 0)
                totals["cache_write"] += written
                model = result.get("model")
                if model:
                    per_model[model] = per_model.get(model, 0.0) + inp + out

        counters = [
            Counter("input_tokens", totals["input"]),
            Counter("output_tokens", totals["output"]),
            Counter("cache_read_tokens", totals["cache_read"]),
            Counter("cache_write_tokens", totals["cache_write"]),
            Counter("total_tokens", sum(totals.values())),
        ]
        top_model = max(per_model, key=per_model.get) if per_model else None
        return counters, top_model


def _next_month(moment: dt.datetime) -> dt.datetime:
    return (moment.replace(day=28) + dt.timedelta(days=7)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
