"""The hub's failure ladder: backoff, stale re-serve, expiry, push staleness."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from tokenpulse.core.config import Config, DEFAULTS, _deep_merge
from tokenpulse.core.hub import Hub, ProviderRunner, _BACKOFF_STEPS
from tokenpulse.core.models import (
    HEALTH_ERROR,
    HEALTH_OK,
    HEALTH_STALE,
    HEALTH_UNCONFIGURED,
    Quota,
    SCOPE_WEEKLY,
    Spend,
    WINDOW_TODAY,
)
from tokenpulse.core.registry import Registry
from tokenpulse.core.store import Store
from tokenpulse.providers.base import ConfigError, MODE_PUSH, Provider, ProviderError


class FlakyProvider(Provider):
    """Scripted: pop the next behavior off a queue each fetch."""

    PROVIDER_ID = "flaky"
    DISPLAY_NAME = "Flaky"

    script: list = []

    def fetch(self):
        action = type(self).script.pop(0)
        if isinstance(action, Exception):
            raise action
        return self.snapshot(
            quotas=(Quota(scope=SCOPE_WEEKLY, label="WEEK", pct=action,
                          resets_at=int(time.time()) + 3600),),
            spend=(Spend(WINDOW_TODAY, 1.25),),
        )


class PushProvider(Provider):
    PROVIDER_ID = "pushy"
    DISPLAY_NAME = "Pushy"
    MODE = MODE_PUSH

    def fetch(self):
        raise AssertionError("push providers are never polled")


def build_hub(provider_cls, provider_id, raw_extra=None):
    raw = _deep_merge(DEFAULTS, raw_extra or {})
    raw["providers"] = [{"id": provider_id, "type": provider_cls.PROVIDER_ID}]
    registry = Registry()
    registry.register(provider_cls)
    tmp = tempfile.mkdtemp()
    raw["store"] = {"path": str(Path(tmp) / "history.db"),
                    "retention_days": 7, "bucket_sec": 900}
    config = Config(raw=raw)
    store = Store(Path(tmp) / "history.db")
    return Hub(config, registry=registry, store=store)


class TestFailureLadder(unittest.TestCase):
    def runner(self, script) -> ProviderRunner:
        FlakyProvider.script = list(script)
        hub = build_hub(FlakyProvider, "flaky")
        self.hub = hub
        return hub.runners["flaky"]

    def test_success_then_failure_reserves_stale_with_flagged_quotas(self):
        runner = self.runner([42.0, ProviderError("api down")])
        runner.poll_once()
        snapshot = runner.poll_once()
        self.assertEqual(snapshot.health, HEALTH_STALE)
        self.assertEqual(snapshot.error, "api down")
        self.assertTrue(all(q.stale for q in snapshot.quotas))
        self.assertEqual(snapshot.quotas[0].pct, 42.0)

    def test_failure_with_no_prior_success_is_an_error(self):
        runner = self.runner([ProviderError("cold fail")])
        snapshot = runner.poll_once()
        self.assertEqual(snapshot.health, HEALTH_ERROR)
        self.assertEqual(snapshot.quotas, ())

    def test_config_error_reads_as_unconfigured_not_broken(self):
        runner = self.runner([ConfigError("set one of: KEY")])
        self.assertEqual(runner.poll_once().health, HEALTH_UNCONFIGURED)

    def test_cache_past_the_stale_ceiling_is_not_reserved(self):
        runner = self.runner([42.0, ProviderError("down")])
        good = runner.poll_once()
        # Age the last good reading past the ceiling.
        aged = good.as_dict()  # noqa: F841 - exercised via _last_good below
        with runner._lock:
            runner._last_good = good.__class__(**{
                **{f: getattr(good, f) for f in (
                    "provider_id", "display_name", "health", "error", "quotas",
                    "spend", "counters", "meta", "accent", "kind")},
                "observed_at": int(time.time()) - self.hub.stale_ceiling_sec - 5,
            })
        self.assertEqual(runner.poll_once().health, HEALTH_ERROR)

    def test_cache_whose_quota_already_reset_is_not_reserved(self):
        FlakyProvider.script = [42.0, ProviderError("down")]
        hub = build_hub(FlakyProvider, "flaky")
        runner = hub.runners["flaky"]
        good = runner.poll_once()
        expired_quota = Quota(scope=SCOPE_WEEKLY, label="WEEK", pct=42.0,
                              resets_at=int(time.time()) - 10)
        with runner._lock:
            runner._last_good = good.__class__(**{
                **{f: getattr(good, f) for f in (
                    "provider_id", "display_name", "observed_at", "health",
                    "error", "spend", "counters", "meta", "accent", "kind")},
                "quotas": (expired_quota,),
            })
        self.assertEqual(runner.poll_once().health, HEALTH_ERROR)

    def test_backoff_multiplies_the_interval_and_caps(self):
        runner = self.runner([])
        interval = runner.provider.interval_sec
        for failures, step in [(1, 1), (3, 4), (6, 30), (99, 30)]:
            runner._failures = failures
            delay = runner._delay()
            expected = interval * _BACKOFF_STEPS[min(failures - 1,
                                                     len(_BACKOFF_STEPS) - 1)]
            self.assertEqual(step * interval, expected)
            self.assertTrue(expected * 0.85 <= delay <= expected * 1.15,
                            "failures={0}: {1} outside jitter of {2}".format(
                                failures, delay, expected))

    def test_recovery_resets_the_failure_count(self):
        runner = self.runner([ProviderError("x"), 10.0])
        runner.poll_once()
        self.assertEqual(runner._failures, 1)
        runner.poll_once()
        self.assertEqual(runner._failures, 0)


class TestPushStaleness(unittest.TestCase):
    def setUp(self):
        self.hub = build_hub(PushProvider, "pushy")
        self.runner = self.hub.runners["pushy"]

    def push(self, age_sec):
        provider = self.runner.provider
        self.runner.accept_push(provider.snapshot(
            observed_at=int(time.time()) - age_sec,
            spend=(Spend(WINDOW_TODAY, 9.0),),
            quotas=(Quota(scope=SCOPE_WEEKLY, label="W", pct=50.0),),
        ))

    def test_fresh_push_is_ok(self):
        self.push(age_sec=5)
        self.assertEqual(self.runner.current.health, HEALTH_OK)

    def test_a_dead_forwarder_reads_as_stale_not_ok(self):
        self.push(age_sec=self.hub.push_stale_sec + 60)
        snapshot = self.runner.current
        self.assertEqual(snapshot.health, HEALTH_STALE)
        self.assertIn("no push received", snapshot.error)
        self.assertTrue(all(q.stale for q in snapshot.quotas))

    def test_stale_push_never_enters_history(self):
        self.push(age_sec=self.hub.push_stale_sec + 60)
        # Reading it stale must not write; only the original ok publish did.
        _ = self.runner.current
        rows = self.hub.store.spend_series("pushy", WINDOW_TODAY,
                                           int(time.time()) - 86400)
        self.assertEqual(len(rows), 1)

    def test_ceiling_is_read_live_from_config(self):
        self.push(age_sec=100)
        self.assertEqual(self.runner.current.health, HEALTH_OK)
        self.hub.config.set_path("ingest.stale_after_sec", 30)
        self.assertEqual(self.runner.current.health, HEALTH_STALE)


class TestAlerts(unittest.TestCase):
    def test_daily_spend_alert_fires_over_the_line(self):
        FlakyProvider.script = [10.0]
        hub = build_hub(FlakyProvider, "flaky",
                        {"alerts": {"spend_daily_warn": 1.0}})
        hub.runners["flaky"].poll_once()
        titles = [a["title"] for a in hub.alerts()]
        self.assertTrue(any("Spend today" in t for t in titles), titles)

    def test_daily_spend_alert_silent_under_the_line(self):
        FlakyProvider.script = [10.0]
        hub = build_hub(FlakyProvider, "flaky",
                        {"alerts": {"spend_daily_warn": 100.0}})
        hub.runners["flaky"].poll_once()
        self.assertFalse([a for a in hub.alerts() if "Spend today" in a["title"]])

    def test_zero_threshold_means_disabled(self):
        FlakyProvider.script = [10.0]
        hub = build_hub(FlakyProvider, "flaky")
        hub.runners["flaky"].poll_once()
        self.assertFalse([a for a in hub.alerts() if "Spend today" in a["title"]])


class TestMoneyQuotaAlerts(unittest.TestCase):
    def test_credit_alert_carries_the_dollar_remainder(self):
        FlakyProvider.script = []
        hub = build_hub(FlakyProvider, "flaky")
        runner = hub.runners["flaky"]
        runner.accept_push(runner.provider.snapshot(quotas=(
            Quota(scope="credit", label="CREDITS", used=152.12, limit=200.0,
                  unit="credits"),
        )))
        alert = [a for a in hub.alerts() if "CREDITS" in a["title"]][0]
        self.assertIn("$47.88 left", alert["title"])

    def test_overview_worst_quota_reports_remaining_usd(self):
        FlakyProvider.script = []
        hub = build_hub(FlakyProvider, "flaky")
        runner = hub.runners["flaky"]
        runner.accept_push(runner.provider.snapshot(quotas=(
            Quota(scope="credit", label="CREDITS", used=152.12, limit=200.0,
                  unit="credits"),
        )))
        worst = hub.overview()["worstQuota"]
        self.assertEqual(worst["remainingUsd"], 47.88)

    def test_pct_quota_alert_has_no_dollar_suffix(self):
        FlakyProvider.script = [95.0]
        hub = build_hub(FlakyProvider, "flaky")
        hub.runners["flaky"].poll_once()
        alert = [a for a in hub.alerts() if "WEEK" in a["title"]][0]
        self.assertNotIn("left", alert["title"])


class TestConstruction(unittest.TestCase):
    def test_unknown_provider_type_lands_in_disabled_not_a_crash(self):
        raw = _deep_merge(DEFAULTS, {})
        raw["providers"] = [{"id": "mystery", "type": "does-not-exist"}]
        tmp = tempfile.mkdtemp()
        raw["store"]["path"] = str(Path(tmp) / "h.db")
        hub = Hub(Config(raw=raw), registry=Registry(),
                  store=Store(Path(tmp) / "h.db"))
        self.assertEqual(hub.runners, {})
        self.assertEqual(hub.disabled[0]["reason"], "unknown provider type")


if __name__ == "__main__":
    unittest.main()
