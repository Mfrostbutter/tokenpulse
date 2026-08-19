"""Provider plugins: config handling, parsing, and the mappings that bite."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tokenpulse.core.registry import Registry
from tokenpulse.providers.base import ConfigError, Provider, ProviderContext
from tokenpulse.providers.http_json import HttpJsonProvider, dig


class FakeHttp:
    """Stands in for HttpClient. Records calls, returns queued payloads."""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def _json(self, method, url, headers=None, params=None, **kwargs):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}), "params": dict(params or {})})
        if not self.payloads:
            raise AssertionError("no queued payload for {0}".format(url))
        return self.payloads.pop(0)

    def get_json(self, url, **kwargs):
        return self._json("GET", url, **kwargs)


def context(provider_id, options, secrets=None, http=None):
    store = dict(secrets or {})
    return ProviderContext(
        provider_id=provider_id,
        options=options,
        secret=lambda name, default=None: store.get(name, default),
        http=http,
    )


class TestRegistry(unittest.TestCase):
    def test_builtins_discovered(self):
        registry = Registry()
        registry.load_builtin()
        for expected in ("anthropic_admin", "openai_admin", "openrouter",
                         "http_json", "push", "claude_code_local", "demo"):
            self.assertIn(expected, registry.types())

    def test_plugin_directory_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "custom.py").write_text(
                "from tokenpulse.providers.base import Provider\n"
                "class MyProvider(Provider):\n"
                "    PROVIDER_ID = 'my_custom'\n"
                "    def fetch(self):\n"
                "        return self.snapshot()\n",
                encoding="utf-8")
            registry = Registry()
            registry.load_directory(Path(tmp))
            self.assertIn("my_custom", registry.types())

    def test_broken_plugin_is_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "broken.py").write_text("import does_not_exist\n", encoding="utf-8")
            registry = Registry()
            registry.load_directory(Path(tmp))
            self.assertTrue(registry.load_errors)


class TestProviderBase(unittest.TestCase):
    class Dummy(Provider):
        PROVIDER_ID = "dummy"
        DISPLAY_NAME = "Dummy"
        DEFAULT_INTERVAL = 300
        MIN_INTERVAL = 60

        def fetch(self):
            return self.snapshot()

    def test_interval_floor_enforced(self):
        provider = self.Dummy(context("dummy", {"interval_sec": 1}))
        self.assertEqual(provider.interval_sec, 60)

    def test_interval_override_respected(self):
        provider = self.Dummy(context("dummy", {"interval_sec": 900}))
        self.assertEqual(provider.interval_sec, 900)

    def test_garbage_interval_falls_back_to_default(self):
        provider = self.Dummy(context("dummy", {"interval_sec": "soon"}))
        self.assertEqual(provider.interval_sec, 300)

    def test_require_secret_names_what_to_set(self):
        provider = self.Dummy(context("dummy", {}))
        with self.assertRaises(ConfigError) as caught:
            provider.context.require_secret("A_KEY", "B_KEY")
        self.assertIn("A_KEY", str(caught.exception))
        self.assertIn("B_KEY", str(caught.exception))

    def test_first_resolvable_secret_wins(self):
        provider = self.Dummy(context("dummy", {}, secrets={"B_KEY": "v"}))
        self.assertEqual(provider.context.require_secret("A_KEY", "B_KEY"), "v")


class TestDig(unittest.TestCase):
    def test_walks_dicts_and_lists(self):
        payload = {"data": {"buckets": [{"amount": 4}, {"amount": 9}]}}
        self.assertEqual(dig(payload, "data.buckets.0.amount"), 4)
        self.assertEqual(dig(payload, "data.buckets.1.amount"), 9)

    def test_missing_path_is_none(self):
        self.assertIsNone(dig({"a": 1}, "a.b.c"))
        self.assertIsNone(dig({"a": 1}, "nope"))
        self.assertIsNone(dig({"a": [1]}, "a.5"))
        self.assertIsNone(dig(None, "a"))
        self.assertIsNone(dig({"a": 1}, ""))


class TestHttpJson(unittest.TestCase):
    def _provider(self, options, payload, secrets=None):
        http = FakeHttp([payload])
        provider = HttpJsonProvider(context("x", options, secrets, http))
        return provider, http

    def test_quota_from_used_and_limit(self):
        options = {
            "url": "https://api.example.com/sub",
            "quotas": [{"scope": "monthly", "label": "CHARS",
                        "used_path": "character_count",
                        "limit_path": "character_limit",
                        "unit": "requests"}],
        }
        provider, _ = self._provider(
            options, {"character_count": 250, "character_limit": 1000})
        snapshot = provider.fetch()
        self.assertEqual(snapshot.quotas[0].pct, 25.0)

    def test_quota_from_limit_and_remaining(self):
        options = {
            "url": "https://api.example.com/k",
            "quotas": [{"scope": "credit", "label": "CREDIT",
                        "limit_path": "limit", "remaining_path": "left",
                        "unit": "usd"}],
        }
        provider, _ = self._provider(options, {"limit": 50, "left": 20})
        self.assertEqual(provider.fetch().quotas[0].pct, 60.0)

    def test_root_path_and_scale(self):
        options = {
            "url": "https://api.example.com/c",
            "root_path": "data.0",
            "spend": [{"window": "mtd", "path": "cents", "scale": 0.01}],
        }
        provider, _ = self._provider(options, {"data": [{"cents": 12345}]})
        self.assertAlmostEqual(provider.fetch().spend[0].amount, 123.45)

    def test_numeric_strings_are_parsed(self):
        options = {
            "url": "https://api.example.com/c",
            "spend": [{"window": "today", "path": "amount"}],
        }
        provider, _ = self._provider(options, {"amount": "$1,234.50"})
        self.assertAlmostEqual(provider.fetch().spend[0].amount, 1234.5)

    def test_auth_modes_place_the_key_correctly(self):
        base = {"url": "https://api.example.com/x", "secret_name": "K",
                "counters": [{"key": "n", "path": "n"}]}
        secrets = {"K": "s3cret"}

        provider, http = self._provider(dict(base, auth="bearer"), {"n": 1}, secrets)
        provider.fetch()
        self.assertEqual(http.calls[0]["headers"]["Authorization"], "Bearer s3cret")

        provider, http = self._provider(
            dict(base, auth="header", auth_header="xi-api-key"), {"n": 1}, secrets)
        provider.fetch()
        self.assertEqual(http.calls[0]["headers"]["xi-api-key"], "s3cret")

        provider, http = self._provider(
            dict(base, auth="query", auth_query="api_key"), {"n": 1}, secrets)
        provider.fetch()
        self.assertEqual(http.calls[0]["params"]["api_key"], "s3cret")

    def test_validate_requires_url_and_a_mapping(self):
        with self.assertRaises(ConfigError):
            HttpJsonProvider(context("x", {"counters": [{"key": "n", "path": "n"}]})).validate()
        with self.assertRaises(ConfigError):
            HttpJsonProvider(context("x", {"url": "https://e.com"})).validate()
        with self.assertRaises(ConfigError):
            HttpJsonProvider(context("x", {"url": "ftp://e.com",
                                           "counters": [{"key": "n", "path": "n"}]})).validate()

    def test_validate_rejects_a_bad_scope_up_front(self):
        provider = HttpJsonProvider(context("x", {
            "url": "https://e.com",
            "quotas": [{"scope": "fortnightly", "used_path": "a", "limit_path": "b"}],
        }))
        with self.assertRaises(ConfigError):
            provider.validate()


class TestAnthropicCostParsing(unittest.TestCase):
    def test_cost_amount_is_cents_as_a_string(self):
        from tokenpulse.providers.anthropic_admin import _cents_to_units

        # The docs specify lowest currency units: "123.45" in USD is $1.2345.
        self.assertAlmostEqual(float(_cents_to_units("123.45")), 1.2345)
        self.assertAlmostEqual(float(_cents_to_units("0")), 0.0)

    def test_unparseable_amount_is_zero_not_a_crash(self):
        from tokenpulse.providers.anthropic_admin import _cents_to_units

        for bad in (None, "", "abc", {}, []):
            self.assertEqual(float(_cents_to_units(bad)), 0.0)


class TestClaudeCodeLocal(unittest.TestCase):
    def _write(self, root, name, records):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
        return path

    def _record(self, message_id, request_id, inp=100, out=50,
                model="claude-opus-5", session="s1"):
        # Generated, not hardcoded: a literal date silently leaves the "today"
        # window the day after the test is written.
        import datetime as dt
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "type": "assistant",
            "sessionId": session,
            "requestId": request_id,
            "timestamp": stamp,
            "message": {"id": message_id, "model": model,
                        "usage": {"input_tokens": inp, "output_tokens": out,
                                  "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}},
        }

    def test_missing_directory_fails_validation_with_guidance(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        provider = ClaudeCodeLocalProvider(
            context("cc", {"projects_dir": "/nonexistent/path/xyz"}))
        with self.assertRaises(Exception) as caught:
            provider.validate()
        self.assertIn("projects_dir", str(caught.exception))

    def test_duplicate_messages_counted_once(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "proj/a.jsonl", [
                self._record("m1", "r1"),
                self._record("m1", "r1"),   # a resumed session replays this line
                self._record("m2", "r2"),
            ])
            provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
            provider.validate()
            snapshot = provider.fetch()
            totals = {c.key: c.value for c in snapshot.counters}
            # Two unique messages at 150 tokens each.
            self.assertEqual(totals["input_tokens"], 200)
            self.assertEqual(totals["output_tokens"], 100)

    def test_incremental_read_picks_up_appends_only(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "proj/a.jsonl", [self._record("m1", "r1")])
            provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
            provider.validate()
            first = {c.key: c.value for c in provider.fetch().counters}
            self.assertEqual(first["input_tokens"], 100)

            self._write(tmp, "proj/a.jsonl", [self._record("m2", "r2")])
            second = {c.key: c.value for c in provider.fetch().counters}
            self.assertEqual(second["input_tokens"], 200)

    def test_malformed_lines_are_skipped(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proj" / "a.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(
                "not json\n"
                + json.dumps({"no": "message"}) + "\n"
                + json.dumps({"message": {"id": "x"}}) + "\n"
                + json.dumps(self._record("m1", "r1")) + "\n",
                encoding="utf-8")
            provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
            provider.validate()
            totals = {c.key: c.value for c in provider.fetch().counters}
            self.assertEqual(totals["input_tokens"], 100)

    def test_cost_estimated_from_the_price_table(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "proj/a.jsonl", [
                self._record("m1", "r1", inp=1_000_000, out=1_000_000,
                             model="claude-opus-5"),
            ])
            provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
            provider.validate()
            snapshot = provider.fetch()
            today = [s for s in snapshot.spend if s.window == "today"][0]
            # Opus: $15 input + $75 output per million.
            self.assertAlmostEqual(today.amount, 90.0, places=2)
            self.assertTrue(today.estimated)

    def test_unknown_model_costs_nothing_rather_than_guessing(self):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "proj/a.jsonl", [
                self._record("m1", "r1", inp=1_000_000, out=1_000_000,
                             model="some-unreleased-model"),
            ])
            provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
            provider.validate()
            today = [s for s in provider.fetch().spend if s.window == "today"][0]
            self.assertEqual(today.amount, 0.0)


if __name__ == "__main__":
    unittest.main()


class TestBurnRate(unittest.TestCase):
    """The trailing-hour rate must survive clock boundaries and restarts."""

    def _write(self, root, name, records):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")

    def _record(self, message_id, when, tokens=1000):
        import datetime as dt
        stamp = dt.datetime.fromtimestamp(when, dt.timezone.utc).isoformat()
        return {
            "sessionId": "s1", "requestId": message_id, "timestamp": stamp,
            "message": {"id": message_id, "model": "claude-sonnet-5",
                        "usage": {"input_tokens": tokens, "output_tokens": 0,
                                  "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}},
        }

    def _rate(self, tmp):
        from tokenpulse.providers.claude_code_local import ClaudeCodeLocalProvider
        provider = ClaudeCodeLocalProvider(context("cc", {"projects_dir": tmp}))
        provider.validate()
        counters = {c.key: c.value for c in provider.fetch().counters}
        return counters["tokens_per_hour"]

    def test_recent_usage_counts_even_just_after_the_hour_turns(self):
        import time as _time
        now = _time.time()
        with tempfile.TemporaryDirectory() as tmp:
            # 10 minutes ago. Under a "last complete clock hour" rule this
            # would report zero right after :00; a trailing window must not.
            self._write(tmp, "p/a.jsonl", [self._record("m1", now - 600, 5000)])
            self.assertEqual(self._rate(tmp), 5000)

    def test_usage_older_than_an_hour_is_excluded(self):
        import time as _time
        now = _time.time()
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "p/a.jsonl", [
                self._record("old", now - 7200, 9000),   # 2 hours ago
                self._record("new", now - 300, 1500),    # 5 minutes ago
            ])
            self.assertEqual(self._rate(tmp), 1500)

    def test_idle_reports_zero_not_a_guess(self):
        import time as _time
        now = _time.time()
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "p/a.jsonl", [self._record("old", now - 10800, 9000)])
            self.assertEqual(self._rate(tmp), 0)
