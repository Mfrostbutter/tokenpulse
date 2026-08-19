"""Generic JSON provider.

Point it at any endpoint that returns JSON and describe where the numbers live
with dotted paths. This covers a new provider without writing code; drop a
Python plugin in plugins.dir only when the mapping is not expressible here.

    [[providers]]
    id = "elevenlabs"
    type = "http_json"
    display_name = "ElevenLabs"
    [providers.options]
    url = "https://api.elevenlabs.io/v1/user/subscription"
    secret_name = "ELEVENLABS_API_KEY"
    auth = "header"
    auth_header = "xi-api-key"
    [[providers.options.quotas]]
    scope = "monthly"
    label = "CHARACTERS"
    used_path = "character_count"
    limit_path = "character_limit"
    unit = "requests"
    resets_at_path = "next_character_count_reset_unix"
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from ..core.models import (
    SCOPES,
    UNITS,
    Counter,
    Quota,
    Spend,
)
from .base import (
    CAP_COUNTERS,
    CAP_QUOTA,
    CAP_SPEND,
    ConfigError,
    Provider,
    ProviderError,
)


def dig(payload: Any, path: str) -> Any:
    """Resolve a dotted path. Numeric segments index into lists.

    'data.buckets.0.amount' walks dict, dict, list, dict.
    """
    if not path:
        return None
    node = payload
    for segment in str(path).split("."):
        if node is None:
            return None
        if isinstance(node, dict):
            node = node.get(segment)
        elif isinstance(node, (list, tuple)):
            try:
                node = node[int(segment)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return node


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "").lstrip("$"))
        except ValueError:
            return None
    return None


class HttpJsonProvider(Provider):
    PROVIDER_ID = "http_json"
    DISPLAY_NAME = "HTTP JSON"
    KIND = "api"
    ACCENT = "#38bdf8"
    CAPABILITIES = (CAP_QUOTA, CAP_SPEND, CAP_COUNTERS)
    DEFAULT_INTERVAL = 300
    MIN_INTERVAL = 30

    def __init__(self, context) -> None:
        super().__init__(context)
        self.url = str(context.option("url", "")).strip()
        self.method = str(context.option("method", "GET")).upper()
        self.secret_name = str(context.option("secret_name", "")).strip()
        self.auth = str(context.option("auth", "bearer")).lower()
        self.auth_header = str(context.option("auth_header", "Authorization"))
        self.auth_query = str(context.option("auth_query", "api_key"))
        self.extra_headers = dict(context.option("headers", {}) or {})
        self.params = dict(context.option("params", {}) or {})
        self.root_path = str(context.option("root_path", ""))
        self.scale = self._number_option("scale", 1.0)
        self.quota_specs: Sequence[Dict[str, Any]] = list(context.option("quotas", []) or [])
        self.spend_specs: Sequence[Dict[str, Any]] = list(context.option("spend", []) or [])
        self.counter_specs: Sequence[Dict[str, Any]] = list(context.option("counters", []) or [])
        self.meta_specs: Dict[str, Any] = dict(context.option("meta", {}) or {})

    def _number_option(self, key: str, default: float) -> float:
        try:
            return float(self.context.option(key, default))
        except (TypeError, ValueError):
            return default

    def validate(self) -> None:
        if not self.url:
            raise ConfigError("options.url is required")
        if not self.url.lower().startswith(("http://", "https://")):
            raise ConfigError("options.url must be http(s)")
        if not (self.quota_specs or self.spend_specs or self.counter_specs):
            raise ConfigError("declare at least one of quotas, spend, or counters")
        for spec in self.quota_specs:
            scope = str(spec.get("scope", ""))
            if scope not in SCOPES:
                raise ConfigError("quota scope {0!r} must be one of: {1}".format(
                    scope, ", ".join(sorted(SCOPES))))
        if self.secret_name:
            self.context.require_secret(self.secret_name)

    def _auth(self) -> Dict[str, Any]:
        headers = dict(self.extra_headers)
        params = dict(self.params)
        if not self.secret_name:
            return {"headers": headers, "params": params}
        key = self.context.require_secret(self.secret_name)
        if self.auth == "bearer":
            headers["Authorization"] = "Bearer {0}".format(key)
        elif self.auth == "header":
            headers[self.auth_header] = key
        elif self.auth == "query":
            params[self.auth_query] = key
        elif self.auth == "basic":
            import base64
            token = base64.b64encode(key.encode("utf-8")).decode("ascii")
            headers["Authorization"] = "Basic {0}".format(token)
        elif self.auth != "none":
            raise ConfigError("unknown auth mode: {0}".format(self.auth))
        return {"headers": headers, "params": params}

    def fetch(self):
        auth = self._auth()
        payload = self.context.http._json(  # noqa: SLF001 - deliberate reuse
            self.method, self.url, headers=auth["headers"], params=auth["params"])
        root = dig(payload, self.root_path) if self.root_path else payload
        if root is None:
            raise ProviderError("root_path {0!r} not found in response".format(self.root_path))

        quotas: List[Quota] = []
        for spec in self.quota_specs:
            unit = str(spec.get("unit", "pct"))
            if unit not in UNITS:
                unit = "pct"
            pct = _as_number(dig(root, spec.get("pct_path", "")))
            used = _as_number(dig(root, spec.get("used_path", "")))
            limit = _as_number(dig(root, spec.get("limit_path", "")))
            remaining = _as_number(dig(root, spec.get("remaining_path", "")))
            if used is None and limit is not None and remaining is not None:
                used = max(0.0, limit - remaining)
            if pct is None and used is None:
                continue
            try:
                quotas.append(Quota(
                    scope=str(spec.get("scope")),
                    label=str(spec.get("label", spec.get("scope", ""))).upper()[:40],
                    pct=pct,
                    used=used,
                    limit=limit,
                    unit=unit,
                    resets_at=_as_number(dig(root, spec.get("resets_at_path", ""))),
                ))
            except ValueError as exc:
                raise ProviderError("bad quota spec: {0}".format(exc)) from exc

        spend: List[Spend] = []
        for spec in self.spend_specs:
            amount = _as_number(dig(root, spec.get("path", "")))
            if amount is None:
                continue
            spend.append(Spend(
                window=str(spec.get("window", "today")),
                amount=amount * float(spec.get("scale", self.scale)),
                currency=str(spec.get("currency", "USD")),
                estimated=bool(spec.get("estimated", False)),
            ))

        counters: List[Counter] = []
        for spec in self.counter_specs:
            value = _as_number(dig(root, spec.get("path", "")))
            if value is None:
                continue
            counters.append(Counter(
                key=str(spec.get("key", "value"))[:40],
                value=value,
                unit=str(spec.get("unit", "tokens")),
                window=str(spec.get("window", "today")),
            ))

        meta: Dict[str, Any] = {}
        for name, path in self.meta_specs.items():
            value = dig(root, str(path))
            if isinstance(value, (str, int, float, bool)):
                meta[str(name)[:40]] = value if not isinstance(value, str) else value[:120]

        if not quotas and not spend and not counters:
            raise ProviderError("response matched no configured path")

        return self.snapshot(quotas=tuple(quotas), spend=tuple(spend),
                             counters=tuple(counters), meta=meta)
