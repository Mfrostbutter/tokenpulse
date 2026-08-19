"""Forwarder plan-quota mapping, loaded from the script file."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "forwarder" / "tokenpulse-forward.py"
spec = importlib.util.spec_from_file_location("tokenpulse_forward", SCRIPT)
forward = importlib.util.module_from_spec(spec)
sys.modules["tokenpulse_forward"] = forward
spec.loader.exec_module(forward)


USAGE_PAYLOAD = {
    "limits": [
        {"kind": "session", "group": "session", "percent": 34,
         "severity": "normal", "resets_at": "2026-08-18T19:19:59+00:00",
         "scope": None, "is_active": False},
        {"kind": "weekly_all", "group": "weekly", "percent": 84,
         "severity": "warning", "resets_at": "2026-08-20T00:59:59+00:00",
         "scope": None, "is_active": False},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 92,
         "severity": "critical", "resets_at": "2026-08-20T00:59:59+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"},
                   "surface": None}, "is_active": True},
    ],
}


class TestLimitsMapping(unittest.TestCase):
    def test_all_three_kinds_map_to_their_scopes(self):
        quotas = forward.limits_to_quotas(USAGE_PAYLOAD)
        by_scope = {q["scope"]: q for q in quotas}
        self.assertEqual(by_scope["session"]["pct"], 34.0)
        self.assertEqual(by_scope["session"]["label"], "SESSION")
        self.assertEqual(by_scope["weekly"]["pct"], 84.0)
        self.assertEqual(by_scope["weekly"]["label"], "WEEK ALL")
        self.assertEqual(by_scope["model_weekly"]["pct"], 92.0)
        self.assertEqual(by_scope["model_weekly"]["label"], "WEEK FABLE")

    def test_reset_timestamps_become_epochs(self):
        quotas = forward.limits_to_quotas(USAGE_PAYLOAD)
        for quota in quotas:
            self.assertIsInstance(quota["resetsAt"], int)
            self.assertGreater(quota["resetsAt"], 1_700_000_000)

    def test_unknown_kinds_and_junk_rows_are_skipped(self):
        payload = {"limits": [
            {"kind": "tangelo", "percent": 50},
            {"kind": "session"},                      # no percent
            {"kind": "weekly_all", "percent": "high"},  # non-numeric
            "garbage",
            None,
        ]}
        self.assertEqual(forward.limits_to_quotas(payload), [])

    def test_missing_model_name_still_produces_a_label(self):
        payload = {"limits": [{"kind": "weekly_scoped", "percent": 10,
                               "scope": {}}]}
        self.assertEqual(forward.limits_to_quotas(payload)[0]["label"],
                         "WEEK MODEL")

    def test_empty_or_absent_limits_is_empty_not_a_crash(self):
        self.assertEqual(forward.limits_to_quotas({}), [])
        self.assertEqual(forward.limits_to_quotas(None), [])
        self.assertEqual(forward.limits_to_quotas({"limits": None}), [])

    def test_quotas_ride_along_in_the_payload(self):
        class Empty:
            quotas = ()
            spend = ()
            counters = ()
            observed_at = 1700000000
            health = "ok"
            error = None

        payload = forward.to_payload(
            Empty(), "claude-code", "Claude Code", "#d97757",
            plan_quotas=forward.limits_to_quotas(USAGE_PAYLOAD))
        self.assertEqual(len(payload["quotas"]), 3)
        self.assertEqual(payload["quotas"][0]["scope"], "session")

    def test_bad_credentials_file_reads_as_none(self):
        self.assertIsNone(forward.read_oauth_token(Path("does/not/exist.json")))


class TestPlanQuotaSource(unittest.TestCase):
    def source(self, results):
        src = forward.PlanQuotaSource()
        calls = []

        def fake_fetch(timeout=15.0):
            calls.append(1)
            return results.pop(0) if results else None

        self._orig = forward.fetch_plan_quotas
        forward.fetch_plan_quotas = fake_fetch
        self.addCleanup(lambda: setattr(forward, "fetch_plan_quotas", self._orig))
        src._calls = calls
        return src

    def test_fetches_are_spaced_not_per_push(self):
        src = self.source([[{"scope": "weekly"}]])
        self.assertEqual(src.get(now=1000.0), [{"scope": "weekly"}])
        for tick in range(60, 300, 60):
            src.get(now=1000.0 + tick)
        self.assertEqual(len(src._calls), 1)
        src.get(now=1000.0 + src.FETCH_SEC + 1)
        self.assertEqual(len(src._calls), 2)

    def test_transient_failure_reserves_the_cache(self):
        src = self.source([[{"scope": "weekly"}], None])
        self.assertIsNotNone(src.get(now=1000.0))
        # Next window: the fetch 429s (None) but the cache is fresh enough.
        self.assertEqual(src.get(now=1000.0 + src.FETCH_SEC + 1),
                         [{"scope": "weekly"}])

    def test_cache_past_the_bound_reports_nothing(self):
        src = self.source([[{"scope": "weekly"}]])
        src.get(now=1000.0)
        self.assertIsNone(src.get(now=1000.0 + src.CACHE_MAX_SEC + 301))

    def test_failure_does_not_retry_until_the_next_window(self):
        src = self.source([])
        src.get(now=1000.0)
        src.get(now=1010.0)
        self.assertEqual(len(src._calls), 1)


class TestParsePayloadAcceptsTheMapping(unittest.TestCase):
    """The daemon side must accept exactly what the forwarder now sends."""

    def test_round_trip_through_ingest_validation(self):
        from tokenpulse.providers.push import parse_payload
        payload = forward.to_payload(
            type("S", (), {"quotas": (), "spend": (), "counters": (),
                           "observed_at": 1700000000, "health": "ok",
                           "error": None})(),
            "claude-code", "Claude Code", "#d97757",
            plan_quotas=forward.limits_to_quotas(USAGE_PAYLOAD))
        snapshot = parse_payload(payload, ("claude-code",))
        scopes = {q.scope: q for q in snapshot.quotas}
        self.assertEqual(scopes["model_weekly"].pct, 92.0)
        self.assertEqual(scopes["weekly"].label, "WEEK ALL")
        self.assertIsNotNone(scopes["session"].resets_at)


if __name__ == "__main__":
    unittest.main()
