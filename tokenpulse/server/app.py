"""HTTP surface: JSON API plus the static touch UI.

Stdlib ThreadingHTTPServer. Handlers only read an already-computed snapshot
map, so a request never blocks on a provider's network call.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import posixpath
import secrets as pysecrets
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..core import config as config_module
from ..core.hub import Hub
from ..providers.push import parse_payload
from ..providers.base import ProviderError

LOG = logging.getLogger("tokenpulse.server")

WEB_ROOT = Path(__file__).resolve().parent / "web"
API_PREFIX = "/api/v1"


class Api:
    """Route table. Kept separate from the handler so it is unit-testable."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        config = hub.config
        self.ingest_enabled = bool(config.get("ingest.enabled", True))
        self.ingest_max_body = int(config.get("ingest.max_body_bytes", 262144))
        self.ingest_token_secret = str(config.get("ingest.token_secret", "INGEST_TOKEN"))
        self.api_token_secret = str(config.get("server.api_token_secret", "API_TOKEN"))
        if self.ingest_enabled and not self._ingest_token():
            LOG.warning("ingest is enabled but %s resolves to nothing; "
                        "push endpoint will reject every request",
                        self.ingest_token_secret)
        self.push_ids = tuple(
            runner.provider_id for runner in hub.runners.values()
            if runner.provider.MODE == "push")
        self.backlight_path = str(config.get("ui.backlight_path", ""))
        self.backlight_max = int(config.get("ui.backlight_max", 255))

    # Tokens resolve per request so a rotation applies without a restart; the
    # resolver memoizes, so this costs a dict lookup.

    def _ingest_token(self) -> Optional[str]:
        return (self.hub.secrets.get(self.ingest_token_secret)
                if self.ingest_token_secret else None)

    def _api_token(self) -> Optional[str]:
        return (self.hub.secrets.get(self.api_token_secret)
                if self.api_token_secret else None)

    def write_allowed(self, client_ip: str, token: Optional[str]) -> bool:
        """Loopback is the panel itself and always may. Elsewhere, a configured
        API token is required; no token configured means open (LAN trust)."""
        if client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            return True
        expected = self._api_token()
        if not expected:
            return True
        return bool(token) and pysecrets.compare_digest(token, expected)

    # Read endpoints

    def state(self) -> Dict[str, Any]:
        now = time.time()
        return {
            "v": 1,
            "overview": self.hub.overview(),
            "providers": [s.as_dict(now) for s in self.hub.snapshots()],
            "ui": {
                "title": str(self.hub.config.get("ui.title", "TokenPulse")),
                "rotateSec": int(self.hub.config.get("ui.rotate_sec", 24)),
                "rotateEnabled": bool(self.hub.config.get("ui.rotate_enabled", True)),
                "pollSec": int(self.hub.config.get("ui.poll_sec", 5)),
                "currency": str(self.hub.config.get("ui.currency", "USD")),
                "warnPct": float(self.hub.config.get("alerts.quota_warn_pct", 75.0)),
                "criticalPct": float(self.hub.config.get("alerts.quota_critical_pct", 90.0)),
                "backlight": bool(self.backlight_path),
            },
        }

    def provider(self, provider_id: str) -> Optional[Dict[str, Any]]:
        snapshot = self.hub.snapshot(provider_id)
        return snapshot.as_dict() if snapshot else None

    def history(self, query: Dict[str, List[str]]) -> Dict[str, Any]:
        provider_id = _single(query, "provider")
        if not provider_id:
            raise ValueError("provider is required")
        days = _int(query, "days", 7, 1, 400)
        since = int(time.time()) - days * 86400
        scope = _single(query, "scope")
        window = _single(query, "window")
        result: Dict[str, Any] = {"providerId": provider_id, "days": days}
        if scope:
            result["quota"] = self.hub.store.quota_series(provider_id, scope, since)
        if window:
            result["spend"] = self.hub.store.spend_series(provider_id, window, since)
        if not scope and not window:
            raise ValueError("scope or window is required")
        return result

    def heatmap(self, query: Dict[str, List[str]]) -> Dict[str, Any]:
        provider_id = _single(query, "provider")
        scope = _single(query, "scope") or "weekly"
        if not provider_id:
            raise ValueError("provider is required")
        days = _int(query, "days", 140, 7, 400)
        return {
            "providerId": provider_id,
            "scope": scope,
            "endDay": time.strftime("%Y-%m-%d", time.localtime()),
            "days": self.hub.store.daily_peaks(provider_id, scope, days),
        }

    def spend_trend(self, query: Dict[str, List[str]]) -> Dict[str, Any]:
        window = _single(query, "window") or "today"
        days = _int(query, "days", 30, 1, 400)
        ids = [runner.provider_id for runner in self.hub.runners.values()]
        return {"window": window, "days": days,
                "today": time.strftime("%Y-%m-%d", time.localtime()),
                "series": self.hub.store.daily_spend(ids, window, days)}

    def system(self) -> Dict[str, Any]:
        info = self.hub.describe()
        info["events"] = self.hub.store.recent_events(30)
        info["host"] = _host_facts()
        return info

    # Write endpoints

    def ingest(self, body: bytes, token: Optional[str]) -> Tuple[int, Dict[str, Any]]:
        if not self.ingest_enabled:
            return HTTPStatus.NOT_FOUND, {"error": "ingest disabled"}
        expected = self._ingest_token()
        if not expected or not token or not pysecrets.compare_digest(token, expected):
            return HTTPStatus.UNAUTHORIZED, {"error": "bad or missing token"}
        if len(body) > self.ingest_max_body:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body too large"}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": "invalid JSON: {0}".format(exc)}

        entries = payload if isinstance(payload, list) else [payload]
        if len(entries) > 32:
            return HTTPStatus.BAD_REQUEST, {"error": "at most 32 snapshots per request"}
        accepted, rejected = [], []
        for entry in entries:
            try:
                snapshot = parse_payload(entry, self.push_ids)
            except ProviderError as exc:
                rejected.append(str(exc))
                continue
            if self.hub.ingest(snapshot):
                accepted.append(snapshot.provider_id)
            else:
                rejected.append("no push provider configured for {0}".format(
                    snapshot.provider_id))
        status = HTTPStatus.OK if accepted else HTTPStatus.BAD_REQUEST
        return status, {"accepted": accepted, "rejected": rejected}

    def admin_settings(self) -> Dict[str, Any]:
        config = self.hub.config
        settings = {}
        for path, spec in config_module.ADJUSTABLE.items():
            settings[path] = {
                "value": config.get(path),
                "kind": spec[0],
                "min": spec[1] if len(spec) > 2 else None,
                "max": spec[2] if len(spec) > 2 else None,
                "restart": path in config_module.RESTART_REQUIRED,
            }
        providers = []
        overrides = config.overrides.get("providers", {})
        for entry in config.providers:
            snapshot = self.hub.snapshot(entry.id)
            providers.append({
                "id": entry.id,
                "type": entry.type,
                "displayName": entry.display_name or entry.id,
                "enabled": entry.enabled,
                "intervalSec": entry.interval_sec,
                "health": snapshot.health if snapshot else "disabled",
                "overridden": entry.id in overrides,
            })
        return {
            "settings": settings,
            "providers": providers,
            "apiTokenConfigured": bool(self._api_token()),
            "overridesPath": str(config_module.overrides_path(config.raw)),
            "configSource": str(config.source) if config.source else None,
        }

    def admin_update(self, body: bytes) -> Tuple[int, Dict[str, Any]]:
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": "invalid JSON: {0}".format(exc)}
        if not isinstance(payload, dict):
            return HTTPStatus.BAD_REQUEST, {"error": "expected an object"}

        config = self.hub.config
        settings = payload.get("settings") or {}
        providers = payload.get("providers") or {}
        if not isinstance(settings, dict) or not isinstance(providers, dict):
            return HTTPStatus.BAD_REQUEST, {
                "error": "settings and providers must be objects"}

        # Validate everything before changing anything.
        clean_settings: Dict[str, Any] = {}
        clean_providers: Dict[str, Any] = {}
        known_ids = {entry.id for entry in config.providers}
        try:
            for path, value in settings.items():
                clean_settings[str(path)] = config_module.validate_setting(
                    str(path), value)
            for provider_id, override in providers.items():
                if provider_id not in known_ids:
                    raise ValueError("unknown provider: {0}".format(provider_id))
                clean_providers[str(provider_id)] = (
                    config_module.validate_provider_override(override))
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        if not clean_settings and not clean_providers:
            return HTTPStatus.BAD_REQUEST, {"error": "nothing to change"}

        stored_settings = config.overrides.setdefault("settings", {})
        stored_providers = config.overrides.setdefault("providers", {})
        restart_needed = []
        for path, value in clean_settings.items():
            stored_settings[path] = value
            config.set_path(path, value)
            if path in config_module.RESTART_REQUIRED:
                restart_needed.append(path)
        for provider_id, override in clean_providers.items():
            merged = dict(stored_providers.get(provider_id, {}))
            merged.update(override)
            stored_providers[provider_id] = merged
            restart_needed.append("providers.{0}".format(provider_id))
        try:
            config_module.save_overrides(config)
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "error": "could not persist: {0}".format(exc)}
        return HTTPStatus.OK, {
            "applied": sorted(clean_settings),
            "providers": sorted(clean_providers),
            "restartNeeded": sorted(set(restart_needed)),
        }

    def admin_restart(self) -> Tuple[int, Dict[str, Any]]:
        """Exit after the response flushes; systemd Restart=always brings the
        daemon back with the overlay applied."""
        def _die() -> None:
            time.sleep(0.5)
            LOG.warning("restart requested via the console")
            os._exit(75)
        threading.Thread(target=_die, daemon=True).start()
        return HTTPStatus.OK, {"restarting": True}

    def refresh(self, query: Dict[str, List[str]]) -> Dict[str, Any]:
        provider_id = _single(query, "provider")
        return {"woke": self.hub.refresh(provider_id)}

    def set_backlight(self, body: bytes) -> Tuple[int, Dict[str, Any]]:
        """Panel brightness. The kiosk user needs write access to the sysfs node."""
        if not self.backlight_path or not Path(self.backlight_path).exists():
            return HTTPStatus.NOT_FOUND, {"error": "no backlight on this host"}
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
            level = float(payload.get("level"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return HTTPStatus.BAD_REQUEST, {"error": "level (0-100) is required"}
        level = max(0.0, min(100.0, level))
        raw = int(round(level / 100.0 * self.backlight_max))
        try:
            Path(self.backlight_path).write_text("{0}\n".format(raw), encoding="ascii")
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
        return HTTPStatus.OK, {"level": level, "raw": raw}

    def get_backlight(self) -> Tuple[int, Dict[str, Any]]:
        # An absent sysfs node means this host has no panel, not a server fault.
        if not self.backlight_path or not Path(self.backlight_path).exists():
            return HTTPStatus.NOT_FOUND, {"error": "no backlight on this host"}
        try:
            raw = int(Path(self.backlight_path).read_text(encoding="ascii").strip())
        except (OSError, ValueError) as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
        return HTTPStatus.OK, {"raw": raw,
                               "level": round(raw / max(1, self.backlight_max) * 100, 1)}


def _single(query: Dict[str, List[str]], key: str) -> Optional[str]:
    values = query.get(key)
    return values[0] if values else None


def _int(query: Dict[str, List[str]], key: str, default: int,
         low: int, high: int) -> int:
    raw = _single(query, key)
    try:
        value = int(raw) if raw is not None else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def _host_facts() -> Dict[str, Any]:
    facts: Dict[str, Any] = {}
    try:
        with open("/proc/loadavg", encoding="ascii") as handle:
            facts["loadavg"] = handle.read().split()[:3]
    except OSError:
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", encoding="ascii") as handle:
            facts["cpuTempC"] = round(int(handle.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            info = {}
            for line in handle:
                key, _, rest = line.partition(":")
                info[key] = int(rest.strip().split()[0])
        total, available = info.get("MemTotal", 0), info.get("MemAvailable", 0)
        if total:
            facts["memUsedPct"] = round((total - available) / total * 100, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        facts["uptimeSec"] = int(float(open("/proc/uptime", encoding="ascii").read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    return facts


class Handler(BaseHTTPRequestHandler):
    server_version = "tokenpulse"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    api: Api = None  # type: ignore[assignment]
    serve_ui: bool = True
    cors_origins: Tuple[str, ...] = ()

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s %s", self.address_string(), fmt % args)

    # Plumbing

    def _send(self, status: int, payload: Any, content_type: str = "application/json",
              raw: Optional[bytes] = None, extra_headers: Optional[Dict[str, str]] = None
              ) -> None:
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            # Set when a request body was truncated: the unread remainder must
            # not be parsed as the next request on this connection.
            self.send_header("Connection", "close")
        origin = self.headers.get("Origin")
        if origin and (origin in self.cors_origins or "*" in self.cors_origins):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _bearer(self) -> Optional[str]:
        header = self.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return self.headers.get("X-TokenPulse-Token")

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return b""
        if length <= 0:
            return b""
        cap = self.api.ingest_max_body + 1
        if length > cap:
            # The remainder would be parsed as the next request on this
            # keep-alive connection. Close instead.
            self.close_connection = True
        return self.rfile.read(min(length, cap))

    # Verbs

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        origin = self.headers.get("Origin")
        if origin and (origin in self.cors_origins or "*" in self.cors_origins):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/healthz":
                self._send(HTTPStatus.OK, {"ok": True, "uptimeSec":
                                           int(time.time()) - self.api.hub.started_at})
            elif path == API_PREFIX + "/state":
                self._send(HTTPStatus.OK, self.api.state())
            elif path == API_PREFIX + "/providers":
                self._send(HTTPStatus.OK, {"providers": [
                    s.as_dict() for s in self.api.hub.snapshots()]})
            elif path.startswith(API_PREFIX + "/providers/"):
                provider_id = urllib.parse.unquote(path[len(API_PREFIX) + 11:])
                found = self.api.provider(provider_id)
                if found is None:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "unknown provider"})
                else:
                    self._send(HTTPStatus.OK, found)
            elif path == API_PREFIX + "/history":
                self._send(HTTPStatus.OK, self.api.history(query))
            elif path == API_PREFIX + "/heatmap":
                self._send(HTTPStatus.OK, self.api.heatmap(query))
            elif path == API_PREFIX + "/spend-trend":
                self._send(HTTPStatus.OK, self.api.spend_trend(query))
            elif path == API_PREFIX + "/system":
                self._send(HTTPStatus.OK, self.api.system())
            elif path == API_PREFIX + "/backlight":
                status, payload = self.api.get_backlight()
                self._send(status, payload)
            elif path == API_PREFIX + "/admin/settings":
                if not self.api.write_allowed(self.client_address[0], self._bearer()):
                    self._send(HTTPStatus.UNAUTHORIZED, {"error": "api token required"})
                else:
                    self._send(HTTPStatus.OK, self.api.admin_settings())
            elif self.serve_ui:
                self._serve_static(path)
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except ValueError as exc:
            self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except BrokenPipeError:
            pass
        except Exception as exc:  # a handler bug must not kill the server thread
            LOG.exception("GET %s failed", path)
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": repr(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == API_PREFIX + "/ingest":
                status, payload = self.api.ingest(self._body(), self._bearer())
                self._send(status, payload)
            elif path in (API_PREFIX + "/refresh", API_PREFIX + "/backlight",
                          API_PREFIX + "/admin/settings",
                          API_PREFIX + "/admin/restart"):
                if not self.api.write_allowed(self.client_address[0], self._bearer()):
                    self._send(HTTPStatus.UNAUTHORIZED, {"error": "api token required"})
                elif path == API_PREFIX + "/refresh":
                    self._send(HTTPStatus.OK, self.api.refresh(query))
                elif path == API_PREFIX + "/backlight":
                    status, payload = self.api.set_backlight(self._body())
                    self._send(status, payload)
                elif path == API_PREFIX + "/admin/settings":
                    status, payload = self.api.admin_update(self._body())
                    self._send(status, payload)
                else:
                    status, payload = self.api.admin_restart()
                    self._send(status, payload)
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception as exc:
            LOG.exception("POST %s failed", path)
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": repr(exc)})

    # Static UI

    def _serve_static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        # Normalize then confine: a traversal attempt resolves outside WEB_ROOT and is refused.
        clean = posixpath.normpath(urllib.parse.unquote(path)).lstrip("/")
        target = (WEB_ROOT / clean).resolve()
        try:
            target.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self._send(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return
        if not target.is_file():
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith(("json", "javascript")):
            content_type += "; charset=utf-8"
        try:
            body = target.read_bytes()
        except OSError:
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "unreadable"})
            return
        self._send(HTTPStatus.OK, None, content_type=content_type, raw=body)


def build_server(hub: Hub) -> Tuple[ThreadingHTTPServer, threading.Thread]:
    config = hub.config
    host = str(config.get("server.host", "0.0.0.0"))
    port = int(config.get("server.port", 8770))
    origins = tuple(str(o) for o in (config.get("server.cors_origins", []) or []))

    handler = type("BoundHandler", (Handler,), {
        "api": Api(hub),
        "serve_ui": bool(config.get("server.serve_ui", True)),
        "cors_origins": origins,
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="http", daemon=True)
    return server, thread
