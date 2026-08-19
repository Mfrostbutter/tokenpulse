"""OpenRouter provider: key scope vs account scope must never blur together."""

from __future__ import annotations

import unittest

from tokenpulse.core.models import WINDOW_30D, WINDOW_TODAY
from tokenpulse.providers.base import ProviderContext
from tokenpulse.providers.openrouter import OpenRouterProvider


KEY_PAYLOAD = {
    "data": {
        "label": "panel",
        "usage": 40.0,
        "usage_daily": 1.0,
        "usage_weekly": 7.0,
        "usage_monthly": 30.0,
        "limit": 100.0,
        "limit_remaining": 60.0,
        "limit_reset": "monthly",
        "is_free_tier": False,
    }
}

ACTIVITY_ROWS = [
    {"date": "2026-08-15", "model": "anthropic/claude-opus-4", "usage": 10.0,
     "byok_usage_inference": 1.0, "requests": 5, "prompt_tokens": 100,
     "completion_tokens": 50, "reasoning_tokens": 25},
    {"date": "2026-08-16", "model": "openai/gpt-5", "usage": 4.0,
     "byok_usage_inference": 2.0, "requests": 3, "prompt_tokens": 30,
     "completion_tokens": 10, "reasoning_tokens": 0},
    {"date": "2026-08-16", "model": "anthropic/claude-opus-4", "usage": 6.0,
     "requests": 2, "prompt_tokens": 20, "completion_tokens": 5},
]


class RoutingHttp:
    """Answers by URL rather than by call order, and records what was asked."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get_json(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": dict(headers or {})})
        for fragment, payload in self.routes.items():
            if fragment in url:
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise AssertionError("unrouted url {0}".format(url))


def build(routes, secrets, options=None):
    http = RoutingHttp(routes)
    store = dict(secrets)
    context = ProviderContext(
        provider_id="openrouter",
        options=dict(options or {}),
        secret=lambda name, default=None: store.get(name, default),
        http=http,
    )
    return OpenRouterProvider(context), http


def counters(snapshot):
    return {c.key: c.value for c in snapshot.counters}


class TestAccountActivity(unittest.TestCase):
    ROUTES = {"/key": KEY_PAYLOAD, "/activity": {"data": ACTIVITY_ROWS},
              "/credits": {"data": {"total_credits": 200.0, "total_usage": 120.0}}}
    SECRETS = {"OPENROUTER_API_KEY": "sk-or-v1-x", "OPEN_ROUTER_MGMT_KEY": "mgmt"}

    def test_account_totals_sum_every_row(self):
        provider, _ = build(self.ROUTES, self.SECRETS)
        got = counters(provider.fetch())
        self.assertAlmostEqual(got["account_spend_30d"], 20.0)
        self.assertEqual(got["account_requests_30d"], 10.0)
        self.assertEqual(got["account_prompt_tokens_30d"], 150.0)
        self.assertEqual(got["account_completion_tokens_30d"], 65.0)
        self.assertEqual(got["account_reasoning_tokens_30d"], 25.0)

    def test_account_counters_are_scoped_to_30d(self):
        provider, _ = build(self.ROUTES, self.SECRETS)
        for counter in provider.fetch().counters:
            if counter.key.startswith("account_"):
                self.assertEqual(counter.window, WINDOW_30D)

    def test_key_scoped_spend_is_untouched_by_account_data(self):
        """The panel must not show account money in a key-scoped row."""
        provider, _ = build(self.ROUTES, self.SECRETS)
        spend = {s.window: s.amount for s in provider.fetch().spend}
        self.assertEqual(spend[WINDOW_TODAY], 1.0)

    def test_activity_through_names_the_last_covered_day(self):
        provider, _ = build(self.ROUTES, self.SECRETS)
        self.assertEqual(provider.fetch().meta["activityThrough"], "2026-08-16")

    def test_timestamp_dates_are_trimmed_to_the_day(self):
        """Live rows carry '2026-08-17 00:00:00', not a bare date."""
        rows = [dict(r, date=r["date"] + " 00:00:00") for r in ACTIVITY_ROWS]
        routes = dict(self.ROUTES, **{"/activity": {"data": rows}})
        provider, _ = build(routes, self.SECRETS)
        self.assertEqual(provider.fetch().meta["activityThrough"], "2026-08-16")

    def test_top_model_is_by_spend_not_row_count(self):
        provider, _ = build(self.ROUTES, self.SECRETS)
        meta = provider.fetch().meta
        self.assertEqual(meta["accountTopModel"], "anthropic/claude-opus-4")
        self.assertEqual(meta["accountModels"], 2)

    def test_byok_is_excluded_unless_asked_for(self):
        provider, _ = build(self.ROUTES, self.SECRETS, {"include_byok": True})
        self.assertAlmostEqual(counters(provider.fetch())["account_spend_30d"], 23.0)


class TestDegradation(unittest.TestCase):
    KEY_ONLY = {"OPENROUTER_API_KEY": "sk-or-v1-x"}

    def test_without_a_management_key_nothing_account_wide_is_requested(self):
        provider, http = build({"/key": KEY_PAYLOAD}, self.KEY_ONLY)
        snapshot = provider.fetch()
        self.assertEqual([c["url"] for c in http.calls].count("https://openrouter.ai/api/v1/key"), 1)
        self.assertEqual(len(http.calls), 1)
        self.assertFalse([c for c in snapshot.counters if c.key.startswith("account_")])
        self.assertNotIn("activityThrough", snapshot.meta)

    def test_activity_failure_does_not_fail_the_provider(self):
        routes = {"/key": KEY_PAYLOAD, "/activity": RuntimeError("502"),
                  "/credits": RuntimeError("502")}
        provider, _ = build(routes, {"OPENROUTER_API_KEY": "k",
                                     "OPEN_ROUTER_MGMT_KEY": "mgmt"})
        snapshot = provider.fetch()
        self.assertEqual({s.window: s.amount for s in snapshot.spend}[WINDOW_TODAY], 1.0)
        self.assertFalse([c for c in snapshot.counters if c.key.startswith("account_")])

    def test_unexpected_activity_shape_is_ignored(self):
        for payload in ({"data": "nope"}, {"data": []}, [], "garbage"):
            routes = {"/key": KEY_PAYLOAD, "/activity": payload,
                      "/credits": RuntimeError("no")}
            provider, _ = build(routes, {"OPENROUTER_API_KEY": "k",
                                         "OPEN_ROUTER_MGMT_KEY": "mgmt"})
            snapshot = provider.fetch()
            self.assertFalse(
                [c for c in snapshot.counters if c.key.startswith("account_")],
                "payload {0!r} should produce no account counters".format(payload))

    def test_non_dict_rows_are_skipped(self):
        routes = {"/key": KEY_PAYLOAD,
                  "/activity": {"data": [None, "x", ACTIVITY_ROWS[0]]},
                  "/credits": RuntimeError("no")}
        provider, _ = build(routes, {"OPENROUTER_API_KEY": "k",
                                     "OPEN_ROUTER_MGMT_KEY": "mgmt"})
        self.assertAlmostEqual(counters(provider.fetch())["account_spend_30d"], 10.0)


class TestSecretNames(unittest.TestCase):
    def test_configured_management_name_overrides_the_defaults(self):
        routes = {"/key": KEY_PAYLOAD, "/activity": {"data": ACTIVITY_ROWS},
                  "/credits": RuntimeError("no")}
        provider, http = build(routes,
                               {"OPENROUTER_API_KEY": "k", "CUSTOM_MGMT": "mgmt"},
                               {"management_secret_name": "CUSTOM_MGMT"})
        provider.fetch()
        activity = [c for c in http.calls if "/activity" in c["url"]]
        self.assertEqual(activity[0]["headers"]["Authorization"], "Bearer mgmt")

    def test_management_key_is_not_used_for_the_key_endpoint(self):
        routes = {"/key": KEY_PAYLOAD, "/activity": {"data": ACTIVITY_ROWS},
                  "/credits": RuntimeError("no")}
        provider, http = build(routes, {"OPENROUTER_API_KEY": "sk-or-v1-x",
                                        "OPEN_ROUTER_MGMT_KEY": "mgmt"})
        provider.fetch()
        key_call = [c for c in http.calls if c["url"].endswith("/key")][0]
        self.assertEqual(key_call["headers"]["Authorization"], "Bearer sk-or-v1-x")


if __name__ == "__main__":
    unittest.main()
