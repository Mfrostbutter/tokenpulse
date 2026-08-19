"""SQLite history.

Two tables: quota samples (percent per window over time) and spend samples
(money per window over time). Both are downsampled on write and pruned on a
retention window, so the file stays small enough for an SD card or NVMe on a Pi.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .models import Snapshot

LOG = logging.getLogger("tokenpulse.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_sample (
    provider_id TEXT NOT NULL,
    scope       TEXT NOT NULL,
    bucket_ts   INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    pct         REAL,
    used        REAL,
    lim         REAL,
    unit        TEXT NOT NULL,
    resets_at   INTEGER,
    PRIMARY KEY (provider_id, scope, bucket_ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS spend_sample (
    provider_id TEXT NOT NULL,
    window      TEXT NOT NULL,
    bucket_ts   INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    amount      REAL NOT NULL,
    currency    TEXT NOT NULL,
    estimated   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider_id, window, bucket_ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS provider_event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id TEXT NOT NULL,
    at          INTEGER NOT NULL,
    health      TEXT NOT NULL,
    detail      TEXT
);

CREATE INDEX IF NOT EXISTS quota_sample_ts ON quota_sample (bucket_ts);
CREATE INDEX IF NOT EXISTS spend_sample_ts ON spend_sample (bucket_ts);
CREATE INDEX IF NOT EXISTS provider_event_at ON provider_event (at);
"""


class Store:
    """Thread-safe history. One connection guarded by a lock; write volume is tiny."""

    def __init__(self, path: Path, bucket_sec: int = 900,
                 retention_days: int = 400) -> None:
        self.path = Path(path)
        self.bucket_sec = max(60, int(bucket_sec))
        self.retention_days = max(1, int(retention_days))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self._last_prune = 0.0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _bucket(self, timestamp: int) -> int:
        return int(timestamp) // self.bucket_sec * self.bucket_sec

    def record(self, snapshot: Snapshot) -> None:
        """Persist one snapshot. Stale readings are never written as history."""
        if snapshot.health not in ("ok",):
            self.record_event(snapshot.provider_id, snapshot.health, snapshot.error)
            return
        bucket = self._bucket(snapshot.observed_at)
        quota_rows = [
            (snapshot.provider_id, q.scope, bucket, snapshot.observed_at,
             q.pct, q.used, q.limit, q.unit, q.resets_at)
            for q in snapshot.quotas if not q.stale
        ]
        spend_rows = [
            (snapshot.provider_id, s.window, bucket, snapshot.observed_at,
             s.amount, s.currency, 1 if s.estimated else 0)
            for s in snapshot.spend
        ]
        if not quota_rows and not spend_rows:
            return
        with self._lock:
            try:
                if quota_rows:
                    self._conn.executemany(
                        "INSERT INTO quota_sample (provider_id, scope, bucket_ts,"
                        " observed_at, pct, used, lim, unit, resets_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(provider_id, scope, bucket_ts) DO UPDATE SET"
                        " observed_at=excluded.observed_at, pct=excluded.pct,"
                        " used=excluded.used, lim=excluded.lim,"
                        " unit=excluded.unit, resets_at=excluded.resets_at",
                        quota_rows)
                if spend_rows:
                    self._conn.executemany(
                        "INSERT INTO spend_sample (provider_id, window, bucket_ts,"
                        " observed_at, amount, currency, estimated)"
                        " VALUES (?,?,?,?,?,?,?)"
                        " ON CONFLICT(provider_id, window, bucket_ts) DO UPDATE SET"
                        " observed_at=excluded.observed_at, amount=excluded.amount,"
                        " currency=excluded.currency, estimated=excluded.estimated",
                        spend_rows)
                self._conn.commit()
            except sqlite3.Error:
                LOG.exception("failed writing history for %s", snapshot.provider_id)
                self._conn.rollback()
        self.maybe_prune()

    def record_event(self, provider_id: str, health: str,
                     detail: Optional[str]) -> None:
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT health, detail FROM provider_event"
                    " WHERE provider_id=? ORDER BY id DESC LIMIT 1",
                    (provider_id,)).fetchone()
                # Log transitions, not states. A bad week is a few rows, not thousands.
                if row is not None and row["health"] == health and row["detail"] == detail:
                    return
                self._conn.execute(
                    "INSERT INTO provider_event (provider_id, at, health, detail)"
                    " VALUES (?,?,?,?)",
                    (provider_id, int(time.time()), health, (detail or "")[:400] or None))
                self._conn.commit()
            except sqlite3.Error:
                LOG.exception("failed writing event for %s", provider_id)
                self._conn.rollback()

    def quota_series(self, provider_id: str, scope: str,
                     since: int, limit: int = 2000) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT bucket_ts, pct, used, lim, unit FROM quota_sample"
                " WHERE provider_id=? AND scope=? AND bucket_ts>=?"
                " ORDER BY bucket_ts ASC LIMIT ?",
                (provider_id, scope, int(since), int(limit))).fetchall()
        return [{"t": r["bucket_ts"], "pct": r["pct"], "used": r["used"],
                 "limit": r["lim"], "unit": r["unit"]} for r in rows]

    def spend_series(self, provider_id: str, window: str,
                     since: int, limit: int = 2000) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT bucket_ts, amount, currency FROM spend_sample"
                " WHERE provider_id=? AND window=? AND bucket_ts>=?"
                " ORDER BY bucket_ts ASC LIMIT ?",
                (provider_id, window, int(since), int(limit))).fetchall()
        return [{"t": r["bucket_ts"], "amount": r["amount"],
                 "currency": r["currency"]} for r in rows]

    def daily_peaks(self, provider_id: str, scope: str, days: int = 140
                    ) -> List[Dict[str, Any]]:
        """Highest observed percent per local day. Feeds the heatmap page."""
        since = int(time.time()) - days * 86400
        with self._lock:
            rows = self._conn.execute(
                "SELECT date(bucket_ts, 'unixepoch', 'localtime') AS day,"
                " MAX(pct) AS peak, COUNT(*) AS samples"
                " FROM quota_sample WHERE provider_id=? AND scope=?"
                " AND bucket_ts>=? AND pct IS NOT NULL"
                " GROUP BY day ORDER BY day ASC",
                (provider_id, scope, since)).fetchall()
        return [{"day": r["day"], "peak": r["peak"], "samples": r["samples"]}
                for r in rows]

    def daily_spend(self, provider_ids: Sequence[str], window: str,
                    days: int = 60) -> List[Dict[str, Any]]:
        """Last value seen per local day, which is the correct read for a
        cumulative window like month-to-date."""
        if not provider_ids:
            return []
        since = int(time.time()) - days * 86400
        marks = ",".join("?" for _ in provider_ids)
        query = (
            "SELECT day, SUM(amount) AS amount FROM ("
            "  SELECT date(bucket_ts,'unixepoch','localtime') AS day,"
            "         provider_id,"
            "         amount,"
            "         ROW_NUMBER() OVER (PARTITION BY provider_id,"
            "             date(bucket_ts,'unixepoch','localtime')"
            "             ORDER BY bucket_ts DESC) AS rank"
            "  FROM spend_sample"
            "  WHERE window=? AND bucket_ts>=? AND provider_id IN ({0})"
            ") WHERE rank=1 GROUP BY day ORDER BY day ASC"
        ).format(marks)
        with self._lock:
            rows = self._conn.execute(
                query, [window, since, *provider_ids]).fetchall()
        return [{"day": r["day"], "amount": r["amount"]} for r in rows]

    def recent_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider_id, at, health, detail FROM provider_event"
                " ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [{"providerId": r["provider_id"], "at": r["at"],
                 "health": r["health"], "detail": r["detail"]} for r in rows]

    def maybe_prune(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_prune < 3600:
            return
        self._last_prune = now
        cutoff = int(now) - self.retention_days * 86400
        with self._lock:
            try:
                self._conn.execute("DELETE FROM quota_sample WHERE bucket_ts<?", (cutoff,))
                self._conn.execute("DELETE FROM spend_sample WHERE bucket_ts<?", (cutoff,))
                self._conn.execute("DELETE FROM provider_event WHERE at<?", (cutoff,))
                self._conn.commit()
            except sqlite3.Error:
                LOG.exception("prune failed")
                self._conn.rollback()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            quotas = self._conn.execute("SELECT COUNT(*) FROM quota_sample").fetchone()[0]
            spends = self._conn.execute("SELECT COUNT(*) FROM spend_sample").fetchone()[0]
            events = self._conn.execute("SELECT COUNT(*) FROM provider_event").fetchone()[0]
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        return {"quotaSamples": quotas, "spendSamples": spends,
                "events": events, "bytes": size,
                "retentionDays": self.retention_days,
                "bucketSec": self.bucket_sec}
