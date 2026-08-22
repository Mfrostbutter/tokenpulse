"""Minimal stdlib HTTP client shared by providers.

Deliberately small: timeouts, JSON in/out, and errors that carry the status
without ever carrying the credential.
"""

from __future__ import annotations

import gzip
import json
import logging
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Mapping, Optional, Tuple

LOG = logging.getLogger("tokenpulse.http")

DEFAULT_TIMEOUT = 20.0
MAX_BODY_BYTES = 8 * 1024 * 1024
USER_AGENT = "tokenpulse/1.0 (+https://github.com/Mfrostbutter)"

# Header names whose values must never reach a log line or an API response.
_REDACT = frozenset({
    "authorization", "x-api-key", "api-key", "x-goog-api-key",
    "cookie", "proxy-authorization", "x-auth-token",
})


class HttpError(Exception):
    """Non-2xx response, or a transport failure."""

    def __init__(self, message: str, status: Optional[int] = None,
                 body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body[:1000]

    @property
    def retryable(self) -> bool:
        if self.status is None:
            return True
        return self.status == 429 or 500 <= self.status < 600


def redact_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Header map safe to log."""
    return {k: ("<redacted>" if k.lower() in _REDACT else v)
            for k, v in headers.items()}


class HttpClient:
    def __init__(self, timeout: float = DEFAULT_TIMEOUT,
                 verify_tls: bool = True) -> None:
        self.timeout = timeout
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        opener_args = [urllib.request.HTTPSHandler(context=context)]
        self._opener = urllib.request.build_opener(*opener_args)

    def request(self, method: str, url: str,
                headers: Optional[Mapping[str, str]] = None,
                params: Optional[Mapping[str, Any]] = None,
                json_body: Any = None,
                timeout: Optional[float] = None) -> Tuple[int, Dict[str, str], bytes]:
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                separator = "&" if urllib.parse.urlparse(url).query else "?"
                url = "{0}{1}{2}".format(url, separator, urllib.parse.urlencode(clean, doseq=True))

        sent = {"User-Agent": USER_AGENT, "Accept": "application/json",
                "Accept-Encoding": "gzip"}
        if headers:
            sent.update(headers)

        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            sent.setdefault("Content-Type", "application/json")

        request = urllib.request.Request(url, data=data, method=method.upper())
        for key, value in sent.items():
            request.add_header(key, value)

        started = time.monotonic()
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read(MAX_BODY_BYTES + 1)
                status = response.status
                got = {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read(MAX_BODY_BYTES + 1) if exc.fp else b""
            got = {k.lower(): v for k, v in (exc.headers or {}).items()}
            body = _decode(raw, got)
            raise HttpError("{0} {1}".format(exc.code, exc.reason), exc.code, body) from exc
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as exc:
            raise HttpError("transport: {0}".format(exc)) from exc

        if len(raw) > MAX_BODY_BYTES:
            raise HttpError("response body over {0} bytes".format(MAX_BODY_BYTES), status)

        LOG.debug("%s %s -> %s in %.0fms", method.upper(),
                  _safe_url(url), status, (time.monotonic() - started) * 1000)
        return status, got, raw

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self._json("GET", url, **kwargs)

    def post_json(self, url: str, **kwargs: Any) -> Any:
        return self._json("POST", url, **kwargs)

    def _json(self, method: str, url: str, **kwargs: Any) -> Any:
        status, headers, raw = self.request(method, url, **kwargs)
        body = _decode(raw, headers)
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise HttpError("non-JSON response: {0}".format(exc), status, body) from exc

    def head_headers(self, url: str, **kwargs: Any) -> Dict[str, str]:
        """Fetch just the response headers. Used for rate-limit probes."""
        _status, headers, _raw = self.request("GET", url, **kwargs)
        return headers


def _decode(raw: bytes, headers: Mapping[str, str]) -> str:
    if headers.get("content-encoding", "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            pass
    return raw.decode("utf-8", errors="replace")


def _safe_url(url: str) -> str:
    """Strip query values so a key smuggled into a query string never logs."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def require_http_url(url: str, what: str = "url") -> str:
    """Reject anything but an absolute http(s) URL with a host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("{0} must be an absolute http(s) URL".format(what))
    return url
