"""Claude Code token volume from local session logs.

Scans ~/.claude/projects/**/*.jsonl incrementally: it remembers a per-file
offset so a re-poll reads only what was appended. Tokens are deduped on
message id plus request id, so a resumed session is not counted twice.

Reads only usage metadata. Prompts, responses, file contents, and commands are
never parsed out, stored, or served.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from ..core.models import (
    WINDOW_MTD,
    WINDOW_TODAY,
    Counter,
    Spend,
)
from .base import CAP_COUNTERS, CAP_SPEND, Provider, ProviderError

LOG = logging.getLogger("tokenpulse.claude_code_local")

# Read ceilings so a huge historical log cannot blow up memory or a poll.
MAX_LINE_BYTES = 1 * 1024 * 1024
MAX_READ_PER_FILE = 4 * 1024 * 1024
MAX_FILES_PER_POLL = 400
MAX_DEDUPE_KEYS = 200_000

# Per million tokens. Override with a prices file; unknown models cost nothing
# rather than being guessed at.
DEFAULT_PRICES: Dict[str, Dict[str, float]] = {
    "opus": {"input": 15.0, "output": 75.0, "cache_write": 18.75, "cache_read": 1.5},
    "fable": {"input": 15.0, "output": 75.0, "cache_write": 18.75, "cache_read": 1.5},
    "sonnet": {"input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.3},
    "haiku": {"input": 0.8, "output": 4.0, "cache_write": 1.0, "cache_read": 0.08},
}


def _price_for(model: str) -> Optional[Dict[str, float]]:
    lowered = (model or "").lower()
    for family, prices in DEFAULT_PRICES.items():
        if family in lowered:
            return prices
    return None


def _parse_timestamp(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


class _FileCursor:
    """Where we stopped reading one log, and how to tell it was rewritten."""

    __slots__ = ("offset", "inode", "size", "partial")

    def __init__(self) -> None:
        self.offset = 0
        self.inode: Optional[int] = None
        self.size = 0
        self.partial = b""


class ClaudeCodeLocalProvider(Provider):
    PROVIDER_ID = "claude_code_local"
    DISPLAY_NAME = "Claude Code"
    KIND = "agent"
    ACCENT = "#d97757"
    CAPABILITIES = (CAP_COUNTERS, CAP_SPEND)
    DEFAULT_INTERVAL = 60
    MIN_INTERVAL = 15

    def __init__(self, context) -> None:
        super().__init__(context)
        self.root = Path(os.path.expanduser(
            str(context.option("projects_dir", "~/.claude/projects"))))
        self.price_by_model = self._load_prices()
        self.lock = threading.Lock()
        self.cursors: Dict[str, _FileCursor] = {}
        self.seen_keys: Set[str] = set()
        # Per-minute token tallies keyed by epoch minute, for the burn rate.
        # Minute resolution so the trailing hour is exact across clock
        # boundaries and across a restart, instead of jumping at :00.
        self.minutely: Dict[int, float] = {}
        self.day_totals: Dict[str, Dict[str, float]] = {}
        self.sessions_today: Set[str] = set()
        self.models_today: Dict[str, float] = {}
        self.first_scan = True

    def _load_prices(self) -> Dict[str, Dict[str, float]]:
        path = self.context.option("prices_file", "")
        if not path:
            return dict(DEFAULT_PRICES)
        try:
            data = json.loads(Path(os.path.expanduser(str(path))).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            LOG.warning("prices file unreadable, using defaults: %s", exc)
            return dict(DEFAULT_PRICES)
        if not isinstance(data, dict):
            return dict(DEFAULT_PRICES)
        merged = dict(DEFAULT_PRICES)
        for family, prices in data.items():
            if isinstance(prices, dict):
                merged[str(family).lower()] = {
                    k: float(v) for k, v in prices.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
        return merged

    def validate(self) -> None:
        if not self.root.is_dir():
            raise ProviderError(
                "no Claude Code logs at {0}; set projects_dir".format(self.root))

    # Scanning

    def _candidate_files(self) -> List[Path]:
        try:
            files = sorted(self.root.rglob("*.jsonl"),
                           key=lambda p: _safe_mtime(p), reverse=True)
        except OSError as exc:
            raise ProviderError("cannot read {0}: {1}".format(self.root, exc)) from exc
        return files[:MAX_FILES_PER_POLL]

    def _read_new(self, path: Path) -> Iterable[bytes]:
        key = str(path)
        cursor = self.cursors.setdefault(key, _FileCursor())
        try:
            stat = path.stat()
        except OSError:
            return []
        # A shrink or inode change means rotation: restart the file cleanly.
        if cursor.inode is not None and (stat.st_ino != cursor.inode
                                         or stat.st_size < cursor.size):
            cursor.offset = 0
            cursor.partial = b""
        cursor.inode = stat.st_ino
        cursor.size = stat.st_size
        if cursor.offset >= stat.st_size:
            return []
        try:
            with path.open("rb") as handle:
                handle.seek(cursor.offset)
                chunk = handle.read(MAX_READ_PER_FILE)
        except OSError:
            return []
        cursor.offset += len(chunk)
        buffer = cursor.partial + chunk
        lines = buffer.split(b"\n")
        # The last element is an incomplete line unless the chunk ended on \n.
        cursor.partial = lines.pop() if lines else b""
        if len(cursor.partial) > MAX_LINE_BYTES:
            cursor.partial = b""  # a pathological line; resync at the next newline
        return lines

    def _ingest_line(self, raw: bytes, now: float) -> None:
        if not raw or len(raw) > MAX_LINE_BYTES:
            return
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(record, dict):
            return
        message = record.get("message")
        if not isinstance(message, dict):
            return
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return

        dedupe = "{0}|{1}".format(message.get("id") or "", record.get("requestId") or "")
        if dedupe != "|":
            if dedupe in self.seen_keys:
                return
            if len(self.seen_keys) < MAX_DEDUPE_KEYS:
                self.seen_keys.add(dedupe)

        stamp = _parse_timestamp(record.get("timestamp")) or now
        day = dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")
        counts = {
            "input": float(usage.get("input_tokens", 0) or 0),
            "output": float(usage.get("output_tokens", 0) or 0),
            "cache_write": float(usage.get("cache_creation_input_tokens", 0) or 0),
            "cache_read": float(usage.get("cache_read_input_tokens", 0) or 0),
        }
        total = sum(counts.values())
        if total <= 0:
            return

        bucket = self.day_totals.setdefault(day, {
            "input": 0.0, "output": 0.0, "cache_write": 0.0,
            "cache_read": 0.0, "cost": 0.0})
        for key, value in counts.items():
            bucket[key] += value

        model = str(message.get("model") or "")
        prices = _price_for(model) if model else None
        if prices:
            bucket["cost"] += (
                counts["input"] / 1e6 * prices.get("input", 0.0)
                + counts["output"] / 1e6 * prices.get("output", 0.0)
                + counts["cache_write"] / 1e6 * prices.get("cache_write", 0.0)
                + counts["cache_read"] / 1e6 * prices.get("cache_read", 0.0))

        today = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if day == today:
            minute = int(stamp) // 60
            self.minutely[minute] = self.minutely.get(minute, 0.0) + total
            session = record.get("sessionId")
            if isinstance(session, str) and session:
                self.sessions_today.add(session)
            if model:
                self.models_today[model] = self.models_today.get(model, 0.0) + total

    def _prune(self, now: float) -> None:
        cutoff_minute = int(now) // 60 - 180
        for minute in [m for m in self.minutely if m < cutoff_minute]:
            del self.minutely[minute]
        keep_from = (dt.datetime.fromtimestamp(now) - dt.timedelta(days=62)
                     ).strftime("%Y-%m-%d")
        for day in [d for d in self.day_totals if d < keep_from]:
            del self.day_totals[day]
        # A new local day resets the per-day rollups that only describe today.
        today = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if getattr(self, "_rollup_day", None) != today:
            self._rollup_day = today
            self.sessions_today.clear()
            self.models_today.clear()

    def fetch(self):
        now = time.time()
        with self.lock:
            self._prune(now)
            scanned = 0
            for path in self._candidate_files():
                for line in self._read_new(path):
                    self._ingest_line(line, now)
                scanned += 1

            today = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            month_prefix = today[:7]
            day = self.day_totals.get(today, {})
            month = {"input": 0.0, "output": 0.0, "cache_write": 0.0,
                     "cache_read": 0.0, "cost": 0.0}
            for key, bucket in self.day_totals.items():
                if key.startswith(month_prefix):
                    for field, value in bucket.items():
                        month[field] += value

            # Trailing 60 minutes of real consumption, not an extrapolation.
            # Zero means genuinely paused, which the panel shows as IDLE.
            this_minute = int(now) // 60
            last_hour_tokens = sum(
                value for minute, value in self.minutely.items()
                if this_minute - 60 < minute <= this_minute)
            this_hour_tokens = sum(
                value for minute, value in self.minutely.items()
                if minute // 60 == this_minute // 60)

            day_total = sum(v for k, v in day.items() if k != "cost")
            top_model = (max(self.models_today, key=self.models_today.get)
                         if self.models_today else None)
            sessions = len(self.sessions_today)
            first = self.first_scan
            self.first_scan = False

        counters = [
            Counter("input_tokens", day.get("input", 0.0)),
            Counter("output_tokens", day.get("output", 0.0)),
            Counter("cache_write_tokens", day.get("cache_write", 0.0)),
            Counter("cache_read_tokens", day.get("cache_read", 0.0)),
            Counter("total_tokens", day_total),
            Counter("tokens_per_hour", last_hour_tokens),
            Counter("tokens_this_hour", this_hour_tokens),
            Counter("sessions", float(sessions), unit="requests"),
        ]
        spend = [
            Spend(WINDOW_TODAY, day.get("cost", 0.0), estimated=True),
            Spend(WINDOW_MTD, month.get("cost", 0.0), estimated=True),
        ]
        meta: Dict[str, Any] = {
            "filesTracked": len(self.cursors),
            "filesScanned": scanned,
            "backfill": first,
        }
        if top_model:
            meta["topModel"] = top_model
        return self.snapshot(counters=tuple(counters), spend=tuple(spend), meta=meta)


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
