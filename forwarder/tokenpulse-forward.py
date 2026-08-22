#!/usr/bin/env python3
"""Push local agent usage from a workstation to a TokenPulse daemon.

Claude Code plan usage only exists in logs on the machine that ran it, so the
Pi cannot poll for it. This runs where the work happens and pushes a snapshot.

Only aggregate counters and estimated cost leave the machine. Prompts,
responses, file contents, commands, and project paths never do.

    python3 forwarder/tokenpulse-forward.py \
        --url http://192.168.1.50:8770 \
        --provider claude-code \
        --token "$TOKENPULSE_INGEST_TOKEN"

Run it from the repo root so the tokenpulse package is importable, or set
PYTHONPATH to the directory containing it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from tokenpulse.core.http import require_http_url
    from tokenpulse.providers.base import ProviderContext
    from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider
except ImportError as exc:  # pragma: no cover - operator-facing message
    sys.exit(
        "cannot import the tokenpulse package ({0}).\n"
        "Run this from the repo root, or set PYTHONPATH to the directory "
        "containing tokenpulse/.".format(exc)
    )

LOG = logging.getLogger("tokenpulse.forward")

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"

# The usage endpoint's limits[] kinds, mapped to TokenPulse quota scopes.
_LIMIT_SCOPES = {
    "session": "session",
    "weekly_all": "weekly",
    "weekly_scoped": "model_weekly",
}


def read_oauth_token(path: Path = CREDENTIALS_PATH):
    """The Claude Code OAuth token, or None. Never logged, never persisted."""
    try:
        creds = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    oauth = creds.get("claudeAiOauth") or {}
    token = oauth.get("accessToken")
    return token if isinstance(token, str) and token else None


def _iso_to_epoch(text):
    if not isinstance(text, str) or not text:
        return None
    try:
        import datetime as _dt
        return int(_dt.datetime.fromisoformat(text).timestamp())
    except ValueError:
        return None


def limits_to_quotas(payload):
    """Map the usage endpoint's normalized limits[] to ingest quota dicts.

    Only limits[] is read; the endpoint's other fields are unstable
    experiments (nulls with codenames) and the dollar fields are null on
    plan subscriptions.
    """
    quotas = []
    for limit in (payload or {}).get("limits") or []:
        if not isinstance(limit, dict):
            continue
        scope = _LIMIT_SCOPES.get(limit.get("kind"))
        pct = limit.get("percent")
        if scope is None or not isinstance(pct, (int, float)):
            continue
        if limit.get("kind") == "session":
            label = "SESSION"
        elif limit.get("kind") == "weekly_all":
            label = "WEEK ALL"
        else:
            model = (((limit.get("scope") or {}).get("model") or {})
                     .get("display_name")) or "MODEL"
            label = "WEEK {0}".format(str(model).upper()[:12])
        quotas.append({
            "scope": scope,
            "label": label,
            "pct": float(pct),
            "unit": "pct",
            "resetsAt": _iso_to_epoch(limit.get("resets_at")),
        })
    return quotas


class PlanQuotaSource:
    """Plan quotas on their own cadence, with a bounded cache.

    Polling the usage endpoint at the push interval earned a 429 overnight.
    Plan percentages move slowly, so fetch every FETCH_SEC and re-serve the
    last good answer up to CACHE_MAX_SEC; past that, report nothing rather
    than something old.
    """

    FETCH_SEC = 300
    CACHE_MAX_SEC = 1800

    def __init__(self):
        self.quotas = None
        self.fetched_at = 0.0
        self.next_try = 0.0

    def get(self, now=None):
        moment = time.time() if now is None else now
        if moment >= self.next_try:
            self.next_try = moment + self.FETCH_SEC
            fresh = fetch_plan_quotas()
            if fresh:
                self.quotas = fresh
                self.fetched_at = moment
        if self.quotas and moment - self.fetched_at <= self.CACHE_MAX_SEC:
            return self.quotas
        return None


def fetch_plan_quotas(timeout: float = 15.0):
    """Plan quotas via the local OAuth session, or None when unavailable.

    A failure here must never block the spend push: the token may be expired
    (Claude Code refreshes it while running) or the endpoint may change.
    """
    token = read_oauth_token()
    if not token:
        return None
    request = urllib.request.Request(USAGE_URL)
    request.add_header("Authorization", "Bearer {0}".format(token))
    request.add_header("anthropic-beta", "oauth-2025-04-20")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        LOG.info("plan usage endpoint returned HTTP %s; pushing without quotas",
                 exc.code)
        return None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        LOG.info("plan usage unavailable (%s); pushing without quotas",
                 type(exc).__name__)
        return None
    quotas = limits_to_quotas(payload)
    return quotas or None


def build_provider(projects_dir: str, prices_file: str, display_name: str,
                   accent: str) -> ClaudeCodeLocalProvider:
    context = ProviderContext(
        provider_id="local",
        options={
            "projects_dir": projects_dir,
            "prices_file": prices_file,
            "display_name": display_name,
            "accent": accent,
        },
        secret=lambda name, default=None: default,
        http=None,
        log=LOG,
        state_dir=None,
    )
    provider = ClaudeCodeLocalProvider(context)
    provider.validate()
    return provider


def to_payload(snapshot, provider_id: str, display_name: str, accent: str,
               plan_quotas=None) -> dict:
    """Shape a Snapshot into the ingest contract."""
    quotas = [
        {
            "scope": q.scope, "label": q.label, "pct": q.pct,
            "used": q.used, "limit": q.limit, "unit": q.unit,
            "resetsAt": q.resets_at, "stale": q.stale,
        }
        for q in snapshot.quotas
    ]
    if plan_quotas:
        quotas.extend(plan_quotas)
    return {
        "providerId": provider_id,
        "displayName": display_name,
        "accent": accent,
        "kind": "agent",
        "observedAt": snapshot.observed_at,
        "health": snapshot.health,
        "error": snapshot.error,
        "quotas": quotas,
        "spend": [
            {"window": s.window, "amount": s.amount,
             "currency": s.currency, "estimated": s.estimated}
            for s in snapshot.spend
        ],
        "counters": [
            {"key": c.key, "value": c.value, "unit": c.unit, "window": c.window}
            for c in snapshot.counters
        ],
        "meta": {"host": os.uname().nodename if hasattr(os, "uname") else "workstation"},
    }


def push(url: str, token: str, payload: dict, timeout: float = 15.0) -> bool:
    body = json.dumps(payload).encode("utf-8")
    base = require_http_url(url.rstrip("/"), "--url")
    request = urllib.request.Request(
        base + "/api/v1/ingest", data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", "Bearer {0}".format(token))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200] if exc.fp else ""
        LOG.error("ingest rejected: %s %s %s", exc.code, exc.reason, detail)
        return False
    except (urllib.error.URLError, OSError) as exc:
        LOG.warning("cannot reach TokenPulse: %s", exc)
        return False
    if result.get("rejected"):
        LOG.error("daemon rejected the snapshot: %s", result["rejected"])
        return False
    LOG.info("pushed %s", ",".join(result.get("accepted", [])) or "nothing")
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("TOKENPULSE_URL", ""),
                        help="daemon base URL, e.g. http://192.168.1.50:8770")
    parser.add_argument("--provider", default="claude-code",
                        help="push provider id configured on the daemon")
    parser.add_argument("--token", default=os.environ.get("TOKENPULSE_INGEST_TOKEN", ""),
                        help="shared ingest secret (or set TOKENPULSE_INGEST_TOKEN)")
    parser.add_argument("--projects-dir", default="~/.claude/projects",
                        help="Claude Code session log root")
    parser.add_argument("--prices-file", default="",
                        help="optional JSON price overrides, per million tokens")
    parser.add_argument("--display-name", default="Claude Code")
    parser.add_argument("--accent", default="#d97757")
    parser.add_argument("--interval", type=int, default=60,
                        help="seconds between pushes")
    parser.add_argument("--no-plan-quotas", action="store_true",
                        help="skip reading plan limits via the Claude Code "
                             "OAuth session")
    parser.add_argument("--once", action="store_true",
                        help="push a single snapshot and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the payload instead of sending it")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        # stdout, not stderr: PowerShell treats a native command's stderr as a
        # failure even on exit 0, which turns routine log lines into errors.
        stream=sys.stdout)

    if not args.dry_run:
        if not args.url:
            parser.error("--url is required (or set TOKENPULSE_URL)")
        if not args.token:
            parser.error("--token is required (or set TOKENPULSE_INGEST_TOKEN)")

    try:
        provider = build_provider(args.projects_dir, args.prices_file,
                                  args.display_name, args.accent)
    except Exception as exc:
        LOG.error("%s", exc)
        return 2

    plan_source = PlanQuotaSource()

    stopping = False

    def _stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError, AttributeError):
            pass

    interval = max(15, args.interval)
    while not stopping:
        try:
            snapshot = provider.fetch()
            plan_quotas = None if args.no_plan_quotas else plan_source.get()
            payload = to_payload(snapshot, args.provider,
                                 args.display_name, args.accent,
                                 plan_quotas=plan_quotas)
        except Exception:
            LOG.exception("scan failed")
            payload = None

        if payload is not None:
            if args.dry_run:
                print(json.dumps(payload, indent=2))
            else:
                push(args.url, args.token, payload)

        if args.once or args.dry_run:
            break
        for _ in range(interval):
            if stopping:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
