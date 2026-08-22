"""Secret resolution. Values are read, never logged, never served.

Order: process environment, then an env-format secrets file, then Infisical
when configured. Results are cached in memory only.

Infisical is reached over its HTTP API using a universal-auth machine
identity, because a systemd service has no ambient CLI login to inherit. The
CLI is still used when no identity is configured, which is the convenient case
on a developer machine.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Optional

from tokenpulse.core.http import require_http_url

LOG = logging.getLogger("tokenpulse.secrets")

_INFISICAL_TIMEOUT = 25
_HTTP_TIMEOUT = 20
# Renew a little before the server expires the token.
_TOKEN_SKEW_SEC = 300
# A miss is retried after this long, so a secret added later is picked up
# without a restart. Hits are cached for the life of the process.
_MISS_TTL_SEC = 300


def parse_env_file(path: Path) -> Dict[str, str]:
    """Parse KEY=VALUE lines. Supports export prefix, #, and quoted values."""
    values: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return values
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


class SecretResolver:
    def __init__(self, secrets_file: Optional[Path] = None,
                 infisical: Optional[Dict[str, str]] = None,
                 env_prefix: str = "TOKENPULSE_") -> None:
        self.env_prefix = env_prefix
        self._file_values = parse_env_file(secrets_file) if secrets_file else {}
        self._infisical = dict(infisical or {})
        self._cache: Dict[str, Optional[str]] = {}
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._token_expires = 0.0
        self._warned_no_identity = False
        if secrets_file:
            self._warn_on_loose_permissions(Path(secrets_file))

    @staticmethod
    def _warn_on_loose_permissions(path: Path) -> None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            return
        # 0640 root:tokenpulse is the intended install mode, so only flag what
        # is actually dangerous: any world access, or group write.
        if mode & 0o007 or mode & 0o020:
            LOG.warning("secrets file %s is mode %o; tighten to 0640 root:tokenpulse",
                        path, mode)

    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        now = time.time()
        with self._lock:
            if name in self._cache:
                value, missed_at = self._cache[name]
                if value is not None:
                    return value
                if now - missed_at < _MISS_TTL_SEC:
                    return default
        value = self._resolve(name)
        with self._lock:
            self._cache[name] = (value, now)
        return default if value is None else value

    def _resolve(self, name: str) -> Optional[str]:
        for candidate in (self.env_prefix + name, name):
            value = os.environ.get(candidate)
            if value:
                return value
        value = self._file_values.get(name)
        if value:
            return value
        return self._from_infisical(name)

    def _local_only(self, name: str) -> Optional[str]:
        """Environment and file only. Used for the Infisical identity itself,
        which obviously cannot come from Infisical."""
        for candidate in (self.env_prefix + name, name):
            value = os.environ.get(candidate)
            if value:
                return value
        return self._file_values.get(name) or None

    def _from_infisical(self, name: str) -> Optional[str]:
        config = self._infisical
        if not config.get("enabled"):
            return None
        client_id = self._local_only(str(config.get("client_id_secret") or ""))
        client_secret = self._local_only(str(config.get("client_secret_secret") or ""))
        if client_id and client_secret:
            return self._from_infisical_api(name, client_id, client_secret)
        if not shutil.which(config.get("binary") or "infisical"):
            # Warn once. Per-lookup noise buries the actual fix.
            if not self._warned_no_identity:
                self._warned_no_identity = True
                LOG.warning(
                    "infisical is enabled but unusable: set %s and %s in the "
                    "secrets file, or install the infisical CLI",
                    config.get("client_id_secret"), config.get("client_secret_secret"))
            return None
        return self._from_infisical_cli(name)

    def _api_root(self) -> str:
        return str(self._infisical.get("api_url") or "").rstrip("/")

    def _request(self, path: str, payload: Optional[dict] = None,
                 token: Optional[str] = None):
        """Returns (http_status, body). Status is None when the call never
        reached the server, so callers can tell auth failure from no answer."""
        url = require_http_url(self._api_root(), "infisical api_url") + path
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=body,
                                         method="POST" if body else "GET")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        if token:
            request.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Never log the body: it can echo the secret back.
            LOG.info("infisical %s returned HTTP %s", path.split("?")[0], exc.code)
            return exc.code, None
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
            LOG.warning("infisical request failed: %s", type(exc).__name__)
            return None, None

    def _access_token(self, client_id: str, client_secret: str,
                      force: bool = False) -> Optional[str]:
        now = time.time()
        with self._lock:
            if not force and self._token and now < self._token_expires:
                return self._token
        _, payload = self._request("/api/v1/auth/universal-auth/login",
                                   {"clientId": client_id, "clientSecret": client_secret})
        token = (payload or {}).get("accessToken")
        if not token:
            return None
        try:
            ttl = float((payload or {}).get("expiresIn") or 0)
        except (TypeError, ValueError):
            ttl = 0.0
        with self._lock:
            self._token = token
            self._token_expires = now + max(60.0, ttl - _TOKEN_SKEW_SEC)
        return token

    def _from_infisical_api(self, name: str, client_id: str,
                            client_secret: str) -> Optional[str]:
        config = self._infisical
        if not self._api_root() or not config.get("project_id"):
            LOG.warning("infisical needs both api_url and project_id")
            return None
        query = urllib.parse.urlencode({
            "workspaceId": str(config["project_id"]),
            "environment": str(config.get("env", "prod")),
            "secretPath": str(config.get("path", "/")),
        })
        path = "/api/v3/secrets/raw/%s?%s" % (urllib.parse.quote(name), query)
        for attempt in (0, 1):
            token = self._access_token(client_id, client_secret, force=bool(attempt))
            if not token:
                return None
            status, payload = self._request(path, token=token)
            if payload is not None:
                value = (payload.get("secret") or {}).get("secretValue")
                return str(value) if value else None
            # Only an auth failure is worth a second try. A 404 means the
            # secret is not there, and re-logging in will not conjure it.
            if status not in (401, 403):
                return None
        return None

    def _from_infisical_cli(self, name: str) -> Optional[str]:
        config = self._infisical
        binary = config.get("binary") or shutil.which("infisical")
        if not binary:
            LOG.warning("infisical enabled but the CLI is not on PATH")
            return None
        command = [
            binary, "secrets", "get", name,
            "--plain", "--silent",
            "--env", str(config.get("env", "prod")),
            "--path", str(config.get("path", "/")),
        ]
        project = config.get("project_id")
        if project:
            command += ["--projectId", str(project)]
        environment = dict(os.environ)
        if config.get("api_url"):
            environment["INFISICAL_API_URL"] = str(config["api_url"])
        try:
            result = subprocess.run(  # noqa: S603 - fixed argv, no shell
                command, capture_output=True, text=True,
                timeout=_INFISICAL_TIMEOUT, env=environment, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("infisical lookup for %s failed: %s", name, exc)
            return None
        if result.returncode != 0:
            # stderr can echo the request; log only the exit status.
            LOG.info("infisical has no usable value for %s (exit %s)",
                     name, result.returncode)
            return None
        value = (result.stdout or "").strip()
        return value or None

    def loaded_names(self) -> list:
        """Names known from the file, for diagnostics. Never the values."""
        return sorted(self._file_values)
