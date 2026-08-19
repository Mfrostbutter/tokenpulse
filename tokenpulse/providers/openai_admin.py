"""OpenAI organization spend and token volume via the Admin API.

Needs an admin key (sk-admin-...). Costs come back in dollars under
amount.value, unlike Anthropic which reports cents as a string.
"""

from __future__ import annotations

import datetime as dt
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

COSTS_URL = "https://api.openai.com/v1/organization/costs"
COMPLETIONS_URL = "https://api.openai.com/v1/organization/usage/completions"
MAX_PAGES = 12


class OpenAIAdminProvider(Provider):
    PROVIDER_ID = "openai_admin"
    DISPLAY_NAME = "OpenAI"
    KIND = "api"
    ACCENT = "#10a37f"
    CAPABILITIES = (CAP_SPEND, CAP_COUNTERS)
    DEFAULT_INTERVAL = 900
    MIN_INTERVAL = 120

    def __init__(self, context) -> None:
        super().__init__(context)
        self.secret_names = self._secret_names()
        self.budget = self._float_option("monthly_budget", 0.0)
        self.include_tokens = bool(context.option("include_tokens", True))
        self.project_ids = list(context.option("project_ids", []) or [])

    def _secret_names(self) -> Tuple[str, ...]:
        configured = self.context.option("secret_name", None)
        if isinstance(configured, str) and configured:
            return (configured,)
        if isinstance(configured, (list, tuple)):
            return tuple(str(n) for n in configured if n)
        return ("OPENAI_ADMIN_KEY", "OPENAI_API_KEY")

    def _float_option(self, key: str, default: float) -> float:
        try:
            return float(self.context.option(key, default))
        except (TypeError, ValueError):
            return default

    def validate(self) -> None:
        self.context.require_secret(*self.secret_names)

    def _headers(self) -> Dict[str, str]:
        key = self.context.require_secret(*self.secret_names)
        return {"Authorization": "Bearer {0}".format(key)}

    def _paged(self, url: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        headers = self._headers()
        buckets: List[Dict[str, Any]] = []
        page: Optional[str] = None
        for _ in range(MAX_PAGES):
            query = dict(params)
            if page:
                query["page"] = page
            payload = self.context.http.get_json(url, headers=headers, params=query)
            # The API wraps buckets in a page object; some SDK docs show the bare list.
            if isinstance(payload, list):
                buckets.extend(b for b in payload if isinstance(b, dict))
                break
            if not isinstance(payload, dict):
                raise ProviderError("unexpected response from {0}".format(url))
            buckets.extend(b for b in payload.get("data", []) if isinstance(b, dict))
            if not payload.get("has_more"):
                break
            page = payload.get("next_page")
            if not page:
                break
        return buckets

    @staticmethod
    def _month_start_epoch() -> int:
        now = dt.datetime.now(dt.timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return int(start.timestamp())

    @staticmethod
    def _today_start_epoch() -> int:
        now = dt.datetime.now(dt.timezone.utc)
        return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def fetch(self):
        month_start = self._month_start_epoch()
        today_start = self._today_start_epoch()

        params: Dict[str, Any] = {
            "start_time": month_start,
            "bucket_width": "1d",
            "limit": 31,
        }
        if self.project_ids:
            params["project_ids[]"] = self.project_ids

        buckets = self._paged(COSTS_URL, params)

        month_total = 0.0
        today_total = 0.0
        currency = "USD"
        for bucket in buckets:
            bucket_start = int(bucket.get("start_time", 0) or 0)
            for result in bucket.get("results", []):
                if not isinstance(result, dict):
                    continue
                amount = result.get("amount") or {}
                value = float(amount.get("value", 0) or 0)
                currency = str(amount.get("currency") or currency).upper()
                month_total += value
                if bucket_start >= today_start:
                    today_total += value

        spend = [
            Spend(WINDOW_MTD, month_total, currency),
            Spend(WINDOW_TODAY, today_total, currency),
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
                used=month_total,
                limit=self.budget,
                unit=UNIT_USD,
                resets_at=_next_month_epoch(),
            ))

        return self.snapshot(spend=tuple(spend), counters=tuple(counters),
                             quotas=tuple(quotas), meta=meta)

    def _token_counters(self, today_start: int) -> Tuple[List[Counter], Optional[str]]:
        try:
            buckets = self._paged(COMPLETIONS_URL, {
                "start_time": today_start,
                "bucket_width": "1d",
                "limit": 2,
                "group_by[]": ["model"],
            })
        except ProviderError:
            return [], None

        totals = {"input": 0.0, "output": 0.0, "cached": 0.0, "requests": 0.0}
        per_model: Dict[str, float] = {}
        for bucket in buckets:
            for result in bucket.get("results", []):
                if not isinstance(result, dict):
                    continue
                inp = float(result.get("input_tokens", 0) or 0)
                out = float(result.get("output_tokens", 0) or 0)
                totals["input"] += inp
                totals["output"] += out
                totals["cached"] += float(result.get("input_cached_tokens", 0) or 0)
                totals["requests"] += float(result.get("num_model_requests", 0) or 0)
                model = result.get("model")
                if model:
                    per_model[model] = per_model.get(model, 0.0) + inp + out

        counters = [
            Counter("input_tokens", totals["input"]),
            Counter("output_tokens", totals["output"]),
            Counter("cached_tokens", totals["cached"]),
            Counter("requests", totals["requests"], unit="requests"),
            Counter("total_tokens", totals["input"] + totals["output"]),
        ]
        top_model = max(per_model, key=per_model.get) if per_model else None
        return counters, top_model


def _next_month_epoch() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    nxt = (now.replace(day=28) + dt.timedelta(days=7)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp())
