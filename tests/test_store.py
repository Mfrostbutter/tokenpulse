"""History storage: downsampling, retention, and what must never be written."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from tokenpulse.core.models import (
    HEALTH_ERROR,
    SCOPE_WEEKLY,
    Quota,
    Snapshot,
    Spend,
)
from tokenpulse.core.store import Store


def snapshot(pct=50.0, amount=1.0, at=None, stale=False, health="ok",
             provider_id="p"):
    return Snapshot(
        provider_id=provider_id,
        display_name="P",
        observed_at=int(at if at is not None else time.time()),
        health=health,
        quotas=(Quota(SCOPE_WEEKLY, "WEEK", pct=pct, stale=stale),),
        spend=(Spend("today", amount),),
    )


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "h.db", bucket_sec=900,
                           retention_days=400)

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def since(self):
        return int(time.time()) - 86400


class TestWriting(StoreTestCase):
    def test_records_quota_and_spend(self):
        self.store.record(snapshot(pct=42.0, amount=3.5))
        quotas = self.store.quota_series("p", SCOPE_WEEKLY, self.since())
        spend = self.store.spend_series("p", "today", self.since())
        self.assertEqual(len(quotas), 1)
        self.assertEqual(quotas[0]["pct"], 42.0)
        self.assertEqual(spend[0]["amount"], 3.5)

    def test_same_bucket_updates_in_place(self):
        # Align to a bucket start: a bare time.time() flakes whenever now + 60
        # happens to cross the 15 minute boundary.
        now = (time.time() // 900) * 900
        self.store.record(snapshot(pct=10.0, at=now))
        self.store.record(snapshot(pct=20.0, at=now + 60))
        rows = self.store.quota_series("p", SCOPE_WEEKLY, self.since())
        # Both land in the same 15 minute bucket, so the later value wins.
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pct"], 20.0)

    def test_different_buckets_are_separate_rows(self):
        now = time.time()
        self.store.record(snapshot(pct=10.0, at=now))
        self.store.record(snapshot(pct=20.0, at=now + 1000))
        self.assertEqual(len(self.store.quota_series("p", SCOPE_WEEKLY, self.since())), 2)

    def test_stale_quota_never_becomes_history(self):
        # A cached reading re-served as stale is not an observation.
        self.store.record(snapshot(pct=99.0, stale=True))
        self.assertEqual(self.store.quota_series("p", SCOPE_WEEKLY, self.since()), [])

    def test_unhealthy_snapshot_logs_an_event_not_a_sample(self):
        self.store.record(Snapshot("p", "P", int(time.time()),
                                   health=HEALTH_ERROR, error="boom"))
        self.assertEqual(self.store.quota_series("p", SCOPE_WEEKLY, self.since()), [])
        events = self.store.recent_events()
        self.assertEqual(events[0]["health"], HEALTH_ERROR)
        self.assertEqual(events[0]["detail"], "boom")


class TestEvents(StoreTestCase):
    def test_repeated_identical_events_are_collapsed(self):
        for _ in range(5):
            self.store.record_event("p", "error", "same")
        self.assertEqual(len(self.store.recent_events()), 1)

    def test_transitions_are_kept(self):
        self.store.record_event("p", "error", "a")
        self.store.record_event("p", "ok", None)
        self.store.record_event("p", "error", "a")
        self.assertEqual(len(self.store.recent_events()), 3)


class TestAggregates(StoreTestCase):
    def test_daily_peak_takes_the_max(self):
        now = time.time()
        for pct, offset in ((10.0, 0), (85.0, 1000), (30.0, 2000)):
            self.store.record(snapshot(pct=pct, at=now + offset))
        peaks = self.store.daily_peaks("p", SCOPE_WEEKLY, days=7)
        self.assertEqual(max(row["peak"] for row in peaks), 85.0)

    def test_daily_spend_uses_last_value_per_day(self):
        now = time.time()
        # A cumulative window must not be summed across the day's samples.
        self.store.record(snapshot(amount=1.0, at=now))
        self.store.record(snapshot(amount=7.0, at=now + 1000))
        rows = self.store.daily_spend(["p"], "today", days=2)
        self.assertEqual(sum(r["amount"] for r in rows), 7.0)

    def test_daily_spend_sums_across_providers(self):
        now = time.time()
        self.store.record(snapshot(amount=2.0, at=now, provider_id="a"))
        self.store.record(snapshot(amount=3.0, at=now, provider_id="b"))
        rows = self.store.daily_spend(["a", "b"], "today", days=2)
        self.assertEqual(sum(r["amount"] for r in rows), 5.0)

    def test_daily_spend_with_no_providers(self):
        self.assertEqual(self.store.daily_spend([], "today"), [])


class TestRetention(StoreTestCase):
    def test_prune_drops_rows_past_the_window(self):
        old = time.time() - 500 * 86400
        self.store.record(snapshot(at=old))
        self.store.record(snapshot())
        self.store.maybe_prune(force=True)
        stats = self.store.stats()
        self.assertEqual(stats["quotaSamples"], 1)


class TestStats(StoreTestCase):
    def test_stats_report_counts_and_size(self):
        self.store.record(snapshot())
        stats = self.store.stats()
        self.assertEqual(stats["quotaSamples"], 1)
        self.assertEqual(stats["spendSamples"], 1)
        self.assertGreater(stats["bytes"], 0)
        self.assertEqual(stats["bucketSec"], 900)


if __name__ == "__main__":
    unittest.main()
