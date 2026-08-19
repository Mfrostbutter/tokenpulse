"""Ingest parsing. The forwarder authenticates; it is never trusted to behave."""

from __future__ import annotations

import time
import unittest

from tokenpulse.providers.base import ProviderError
from tokenpulse.providers.push import parse_payload

ALLOWED = ("claude-code",)


def body(**overrides):
    payload = {"providerId": "claude-code", "displayName": "Claude Code"}
    payload.update(overrides)
    return payload


class TestIdentity(unittest.TestCase):
    def test_missing_provider_id_rejected(self):
        with self.assertRaises(ProviderError):
            parse_payload({"displayName": "x"}, ALLOWED)

    def test_unknown_provider_id_rejected(self):
        with self.assertRaises(ProviderError):
            parse_payload(body(providerId="not-configured"), ALLOWED)

    def test_non_object_rejected(self):
        for value in ([], "x", 3, None):
            with self.assertRaises(ProviderError):
                parse_payload(value, ALLOWED)

    def test_empty_allowlist_accepts_any_id(self):
        snapshot = parse_payload(body(providerId="anything"), ())
        self.assertEqual(snapshot.provider_id, "anything")


class TestClockSkew(unittest.TestCase):
    def test_future_timestamp_is_pulled_back(self):
        far = int(time.time()) + 86400
        snapshot = parse_payload(body(observedAt=far), ALLOWED)
        self.assertLessEqual(snapshot.observed_at, int(time.time()) + 121)

    def test_negative_timestamp_floored(self):
        snapshot = parse_payload(body(observedAt=-5), ALLOWED)
        self.assertGreaterEqual(snapshot.observed_at, 0)

    def test_missing_timestamp_defaults_to_now(self):
        snapshot = parse_payload(body(), ALLOWED)
        self.assertAlmostEqual(snapshot.observed_at, int(time.time()), delta=3)


class TestQuotas(unittest.TestCase):
    def test_valid_quota_survives(self):
        snapshot = parse_payload(body(quotas=[{
            "scope": "weekly", "label": "WEEK", "pct": 61.5,
            "resetsAt": int(time.time()) + 3600,
        }]), ALLOWED)
        self.assertEqual(len(snapshot.quotas), 1)
        self.assertEqual(snapshot.quotas[0].pct, 61.5)

    def test_bad_scope_dropped_not_fatal(self):
        snapshot = parse_payload(body(quotas=[
            {"scope": "fortnightly", "pct": 10},
            {"scope": "weekly", "pct": 20},
        ]), ALLOWED)
        self.assertEqual([q.scope for q in snapshot.quotas], ["weekly"])

    def test_unknown_unit_falls_back_to_pct(self):
        snapshot = parse_payload(body(quotas=[
            {"scope": "weekly", "pct": 10, "unit": "bananas"},
        ]), ALLOWED)
        self.assertEqual(snapshot.quotas[0].unit, "pct")

    def test_quota_list_is_bounded(self):
        many = [{"scope": "weekly", "pct": 1} for _ in range(200)]
        snapshot = parse_payload(body(quotas=many), ALLOWED)
        self.assertLessEqual(len(snapshot.quotas), 8)

    def test_non_dict_entries_ignored(self):
        snapshot = parse_payload(body(quotas=["x", 5, None,
                                              {"scope": "weekly", "pct": 3}]), ALLOWED)
        self.assertEqual(len(snapshot.quotas), 1)


class TestSpendAndCounters(unittest.TestCase):
    def test_spend_requires_amount_and_window(self):
        snapshot = parse_payload(body(spend=[
            {"window": "today"},
            {"amount": 5},
            {"window": "today", "amount": 4.25},
        ]), ALLOWED)
        self.assertEqual(len(snapshot.spend), 1)
        self.assertEqual(snapshot.spend[0].amount, 4.25)

    def test_non_finite_amount_dropped(self):
        snapshot = parse_payload(body(spend=[
            {"window": "today", "amount": float("inf")},
        ]), ALLOWED)
        self.assertEqual(len(snapshot.spend), 0)

    def test_counters_bounded_and_validated(self):
        entries = [{"key": "k%d" % i, "value": i} for i in range(100)]
        entries.append({"key": "bad"})
        snapshot = parse_payload(body(counters=entries), ALLOWED)
        self.assertLessEqual(len(snapshot.counters), 24)
        self.assertTrue(all(c.value is not None for c in snapshot.counters))


class TestSanitizing(unittest.TestCase):
    def test_control_characters_stripped_from_strings(self):
        snapshot = parse_payload(body(displayName="Claude\x00\x07 Code"), ALLOWED)
        self.assertNotIn("\x00", snapshot.display_name)
        self.assertNotIn("\x07", snapshot.display_name)

    def test_long_strings_truncated(self):
        snapshot = parse_payload(body(displayName="n" * 500,
                                      error="e" * 900), ALLOWED)
        self.assertLessEqual(len(snapshot.display_name), 40)
        self.assertLessEqual(len(snapshot.error), 200)

    def test_accent_must_be_a_hex_colour(self):
        self.assertEqual(parse_payload(body(accent="#ff6d5a"), ALLOWED).accent, "#ff6d5a")
        for bad in ("red", "#12345", "javascript:alert(1)", 42, None):
            self.assertEqual(parse_payload(body(accent=bad), ALLOWED).accent, "#a78bfa")

    def test_meta_bounded_and_scalar_only(self):
        meta = {"k%d" % i: "v" for i in range(50)}
        meta["nested"] = {"no": "objects"}
        meta["num"] = 7
        snapshot = parse_payload(body(meta=meta), ALLOWED)
        self.assertLessEqual(len(snapshot.meta), 16)
        self.assertNotIn("nested", snapshot.meta)

    def test_unknown_health_normalized(self):
        self.assertEqual(parse_payload(body(health="weird"), ALLOWED).health, "ok")
        self.assertEqual(parse_payload(body(health="stale"), ALLOWED).health, "stale")


if __name__ == "__main__":
    unittest.main()
