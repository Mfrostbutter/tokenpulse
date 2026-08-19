#!/usr/bin/env python3
"""Print the shape of OpenRouter's /activity response. No key material printed.

The provider parses this endpoint from published field names. Run this once
against a real management key to confirm the names match before trusting the
account figures on the panel.

    OPEN_ROUTER_MGMT_KEY=... python3 tools/probe-openrouter-activity.py

IN: OPEN_ROUTER_MGMT_KEY in the environment.
OUT: row count, field names, date range, totals for the fields the provider reads.
ON FAILURE: prints the HTTP status and exits non-zero.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

URL = "https://openrouter.ai/api/v1/activity"
FIELDS = ("usage", "byok_usage_inference", "requests", "prompt_tokens",
          "completion_tokens", "reasoning_tokens")


def _diagnose(key: str) -> str:
    """Tell a wrong key apart from a right key of the wrong type."""
    request = urllib.request.Request("https://openrouter.ai/api/v1/credits")
    request.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(request, timeout=20):
            return ("The key authenticates but cannot read /activity. Confirm it "
                    "was created at openrouter.ai/settings/management-keys "
                    "rather than the normal API keys page.")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return ("/credits also returns 401, so this is not a management key. "
                    "Create one at openrouter.ai/settings/management-keys. A "
                    "normal sk-or-v1 inference key cannot read either endpoint.")
        return "/credits returned HTTP %s." % exc.code
    except Exception:
        return "Could not reach /credits to narrow this down."


def main() -> int:
    key = os.environ.get("OPEN_ROUTER_MGMT_KEY") or os.environ.get("OPENROUTER_MANAGEMENT_KEY")
    if not key:
        print("set OPEN_ROUTER_MGMT_KEY", file=sys.stderr)
        return 2
    if key.strip(".") == "" or key.strip() in ("...", "<key>", "KEY"):
        print("OPEN_ROUTER_MGMT_KEY is a placeholder (%r), not a key." % key,
              file=sys.stderr)
        return 2

    request = urllib.request.Request(URL)
    request.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print("HTTP %s from /activity" % exc.code, file=sys.stderr)
        if exc.code == 401:
            print(_diagnose(key), file=sys.stderr)
        return 1

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        print("unexpected top level: %s" % type(payload).__name__)
        print(json.dumps(payload, indent=1)[:600])
        return 1

    print("rows: %d" % len(rows))
    if not rows:
        print("no activity in the window")
        return 0

    print("fields present: %s" % ", ".join(sorted(rows[0])))
    missing = [f for f in FIELDS if f not in rows[0]]
    print("fields the provider reads that are MISSING: %s" % (missing or "none"))

    dates = sorted({r.get("date") for r in rows if isinstance(r, dict) and r.get("date")})
    if dates:
        print("date range: %s .. %s (%d distinct days)" % (dates[0], dates[-1], len(dates)))

    for field in FIELDS:
        total = sum(float(r.get(field) or 0) for r in rows if isinstance(r, dict))
        print("  %-26s %s" % (field, round(total, 6)))

    models = {r.get("model") for r in rows if isinstance(r, dict) and r.get("model")}
    print("distinct models: %d" % len(models))
    return 0


if __name__ == "__main__":
    sys.exit(main())
