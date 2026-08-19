"""Model invariants: honest nulls, the stale contract, and derived percentages."""

from __future__ import annotations

import time
import unittest

from tokenpulse.core.models import (
    HEALTH_OK,
    HEALTH_STALE,
    SCOPE_SESSION,
    SCOPE_WEEKLY,
    UNIT_TOKENS,
    UNIT_USD,
    Counter,
    Quota,
    Snapshot,
    Spend,
    clamp_pct,
    error_snapshot,
    total_spend,
)


class TestClampPct(unittest.TestCase):
    def test_out_of_range_is_clamped(self):
        self.assertEqual(clamp_pct(-5), 0.0)
        self.assertEqual(clamp_pct(140), 100.0)

    def test_non_numbers_are_none_not_zero(self):
        # None must mean "not known". Coercing to 0 would render an empty gauge
        # that looks like real, reassuring data.
        for value in (None, "72", float("nan"), float("inf"), True, [], {}):
            self.assertIsNone(clamp_pct(value), value)


class TestQuota(unittest.TestCase):
    def test_pct_derived_from_used_and_limit(self):
        quota = Quota(SCOPE_WEEKLY, "WEEK", used=25, limit=200, unit=UNIT_USD)
        self.assertEqual(quota.pct, 12.5)

    def test_explicit_pct_wins_over_derivation(self):
        quota = Quota(SCOPE_WEEKLY, "WEEK", pct=90, used=1, limit=100)
        self.assertEqual(quota.pct, 90.0)

    def test_zero_limit_does_not_divide_by_zero(self):
        quota = Quota(SCOPE_WEEKLY, "WEEK", used=5, limit=0, unit=UNIT_USD)
        self.assertIsNone(quota.pct)

    def test_reset_countdown_recomputes_each_read(self):
        quota = Quota(SCOPE_SESSION, "SESSION", pct=10,
                      resets_at=int(time.time()) + 600)
        self.assertAlmostEqual(quota.resets_in_seconds(), 600, delta=2)
        later = time.time() + 300
        self.assertAlmostEqual(quota.resets_in_seconds(later), 300, delta=2)

    def test_expired_at_reset_time(self):
        past = Quota(SCOPE_SESSION, "S", pct=10, resets_at=int(time.time()) - 1)
        future = Quota(SCOPE_SESSION, "S", pct=10, resets_at=int(time.time()) + 60)
        never = Quota(SCOPE_SESSION, "S", pct=10)
        self.assertTrue(past.expired())
        self.assertFalse(future.expired())
        self.assertFalse(never.expired())

    def test_unknown_scope_and_unit_rejected(self):
        with self.assertRaises(ValueError):
            Quota("fortnightly", "X", pct=1)
        with self.assertRaises(ValueError):
            Quota(SCOPE_WEEKLY, "X", pct=1, unit="bananas")


class TestSpendAndCounter(unittest.TestCase):
    def test_currency_normalized(self):
        self.assertEqual(Spend("today", 1.5, "usd").currency, "USD")

    def test_non_finite_amount_rejected(self):
        with self.assertRaises(ValueError):
            Spend("today", float("nan"))
        with self.assertRaises(ValueError):
            Counter("tokens", float("inf"))


class TestSnapshot(unittest.TestCase):
    def _snapshot(self, **kwargs):
        base = dict(
            provider_id="p", display_name="P", observed_at=int(time.time()),
            quotas=(Quota(SCOPE_WEEKLY, "WEEK", pct=40),),
            spend=(Spend("today", 3.0), Spend("mtd", 90.0)),
            counters=(Counter("total_tokens", 12345, UNIT_TOKENS),),
        )
        base.update(kwargs)
        return Snapshot(**base)

    def test_marked_stale_flags_every_quota(self):
        fresh = self._snapshot()
        self.assertEqual(fresh.health, HEALTH_OK)
        self.assertFalse(any(q.stale for q in fresh.quotas))

        stale = fresh.marked_stale("api down")
        self.assertEqual(stale.health, HEALTH_STALE)
        self.assertTrue(all(q.stale for q in stale.quotas))
        self.assertEqual(stale.error, "api down")
        # The values themselves are preserved; only their honesty label changes.
        self.assertEqual(stale.quotas[0].pct, 40.0)
        # And the original is untouched.
        self.assertFalse(fresh.quotas[0].stale)

    def test_lookup_helpers(self):
        snapshot = self._snapshot()
        self.assertEqual(snapshot.spend_for("mtd").amount, 90.0)
        self.assertIsNone(snapshot.spend_for("7d"))
        self.assertEqual(snapshot.quota(SCOPE_WEEKLY).pct, 40.0)
        self.assertIsNone(snapshot.quota(SCOPE_SESSION))
        self.assertEqual(snapshot.counter_for("total_tokens").value, 12345)

    def test_as_dict_shape(self):
        payload = self._snapshot().as_dict()
        self.assertEqual(payload["providerId"], "p")
        self.assertIn("ageSec", payload)
        self.assertEqual(payload["quotas"][0]["pct"], 40.0)
        self.assertIn("resetsInSec", payload["quotas"][0])

    def test_unknown_health_rejected(self):
        with self.assertRaises(ValueError):
            self._snapshot(health="grumpy")


class TestTotals(unittest.TestCase):
    def test_missing_window_contributes_nothing(self):
        a = Snapshot("a", "A", int(time.time()), spend=(Spend("today", 2.0),))
        b = Snapshot("b", "B", int(time.time()), spend=(Spend("mtd", 50.0),))
        self.assertEqual(total_spend([a, b], "today"), 2.0)
        self.assertEqual(total_spend([a, b], "mtd"), 50.0)
        self.assertEqual(total_spend([a, b], "30d"), 0.0)


class TestErrorSnapshot(unittest.TestCase):
    def test_message_truncated_and_health_set(self):
        snapshot = error_snapshot("p", "P", "x" * 900)
        self.assertEqual(snapshot.health, "error")
        self.assertEqual(len(snapshot.error), 400)

    def test_empty_message_becomes_none(self):
        self.assertIsNone(error_snapshot("p", "P", "").error)


if __name__ == "__main__":
    unittest.main()
