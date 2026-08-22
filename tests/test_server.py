"""HTTP surface: routing, static confinement, auth, and the admin API."""

from __future__ import annotations

import http.client
import json
import tempfile
import unittest
from pathlib import Path

from tokenpulse.core.config import Config, DEFAULTS, _deep_merge
from tokenpulse.core.hub import Hub
from tokenpulse.core.registry import Registry
from tokenpulse.core.store import Store
from tokenpulse.server.app import Api, build_server

# Test-only fixture tokens, never real credentials.
FIXTURE_INGEST = "ingest-fixture"
FIXTURE_ADMIN = "admin-fixture"


def make_hub(tmp, raw_extra=None):
    raw = _deep_merge(DEFAULTS, raw_extra or {})
    raw["server"]["port"] = 0
    raw["server"]["host"] = "127.0.0.1"
    raw["store"]["path"] = str(Path(tmp) / "history.db")
    raw["secrets"]["file"] = str(Path(tmp) / "secrets.env")
    raw["providers"] = [{"id": "claude-code", "type": "push",
                         "display_name": "Claude Code"}]
    Path(tmp, "secrets.env").write_text(
        "INGEST_TOKEN={0}\nAPI_TOKEN={1}\n".format(FIXTURE_INGEST, FIXTURE_ADMIN),
        encoding="utf-8")
    config = Config(raw=raw)
    return Hub(config, registry=Registry().load_all(None),
               store=Store(Path(tmp) / "history.db"))


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hub = make_hub(cls.tmp)
        cls.server, cls.thread = build_server(cls.hub)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.hub.store.close()

    def request(self, method, path, body=None, headers=None, raw_path=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            if raw_path:
                # putrequest skips urllib's path normalization, so a traversal
                # attempt reaches the server verbatim.
                conn.putrequest(method, path, skip_host=True)
                conn.putheader("Host", "127.0.0.1")
                for key, value in (headers or {}).items():
                    conn.putheader(key, value)
                conn.endheaders(body)
            else:
                conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            payload = response.read()
            return response.status, payload, dict(response.getheaders())
        finally:
            conn.close()

    def get_json(self, path, headers=None):
        status, payload, _ = self.request("GET", path, headers=headers)
        return status, json.loads(payload)


class TestReads(ServerCase):
    def test_healthz(self):
        status, body = self.get_json("/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_state_shape(self):
        status, body = self.get_json("/api/v1/state")
        self.assertEqual(status, 200)
        self.assertIn("overview", body)
        self.assertEqual(body["providers"][0]["providerId"], "claude-code")

    def test_spend_trend_carries_the_server_day(self):
        status, body = self.get_json("/api/v1/spend-trend")
        self.assertEqual(status, 200)
        self.assertRegex(body["today"], r"^\d{4}-\d{2}-\d{2}$")

    def test_unknown_provider_404s(self):
        status, _ = self.get_json("/api/v1/providers/nope")
        self.assertEqual(status, 404)

    def test_index_serves(self):
        status, payload, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"TokenPulse", payload)
        self.assertIn("text/html", headers.get("Content-Type", ""))

    def test_admin_page_serves(self):
        status, payload, _ = self.request("GET", "/admin.html")
        self.assertEqual(status, 200)
        self.assertIn(b"CONSOLE", payload)

    def test_path_traversal_is_confined(self):
        for attempt in ("/../../../etc/passwd", "/..%2f..%2fetc%2fpasswd",
                        "/%2e%2e/%2e%2e/etc/passwd"):
            status, payload, _ = self.request("GET", attempt, raw_path=True)
            self.assertIn(status, (403, 404), attempt)
            self.assertNotIn(b"root:", payload, attempt)


class TestIngestAuth(ServerCase):
    PAYLOAD = json.dumps({"providerId": "claude-code",
                          "spend": [{"window": "today", "amount": 1.0}]})

    def test_no_token_401(self):
        status, _, _ = self.request("POST", "/api/v1/ingest", body=self.PAYLOAD,
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 401)

    def test_wrong_token_401(self):
        status, _, _ = self.request(
            "POST", "/api/v1/ingest", body=self.PAYLOAD,
            headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)

    def test_good_token_accepts(self):
        status, payload, _ = self.request(
            "POST", "/api/v1/ingest", body=self.PAYLOAD,
            headers={"Authorization": "Bearer " + FIXTURE_INGEST})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["accepted"], ["claude-code"])

    def test_oversized_body_413_and_closes(self):
        big = b"x" * (self.hub.config.get("ingest.max_body_bytes") + 100)
        status, _, headers = self.request(
            "POST", "/api/v1/ingest", body=big,
            headers={"Authorization": "Bearer " + FIXTURE_INGEST})
        self.assertEqual(status, 413)
        self.assertEqual(headers.get("Connection", "").lower(), "close")


class TestWriteAuth(unittest.TestCase):
    """Non-loopback callers need the API token. Exercised at the Api layer
    because every test connection here originates from loopback."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hub = make_hub(cls.tmp)
        cls.api = Api(cls.hub)

    @classmethod
    def tearDownClass(cls):
        cls.hub.store.close()

    def test_loopback_never_needs_a_token(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(self.api.write_allowed(ip, None))

    def test_lan_needs_the_token_when_configured(self):
        self.assertFalse(self.api.write_allowed("10.0.0.5", None))
        self.assertFalse(self.api.write_allowed("10.0.0.5", "wrong"))
        self.assertTrue(self.api.write_allowed("10.0.0.5", FIXTURE_ADMIN))

    def test_lan_is_open_when_no_token_is_configured(self):
        tmp = tempfile.mkdtemp()
        hub = make_hub(tmp)
        Path(tmp, "secrets.env").write_text("INGEST_TOKEN=x\n", encoding="utf-8")
        hub.secrets._file_values.pop("API_TOKEN", None)
        hub.secrets._cache.clear()
        api = Api(hub)
        try:
            self.assertTrue(api.write_allowed("10.0.0.5", None))
        finally:
            hub.store.close()


class TestAdminApi(ServerCase):
    AUTH = {"Authorization": "Bearer " + FIXTURE_ADMIN,
            "Content-Type": "application/json"}

    def test_settings_lists_the_whitelist(self):
        status, body = self.get_json("/api/v1/admin/settings", headers=self.AUTH)
        self.assertEqual(status, 200)
        self.assertIn("ui.rotate_sec", body["settings"])
        self.assertEqual(body["providers"][0]["id"], "claude-code")
        self.assertTrue(body["apiTokenConfigured"])

    def test_update_applies_live_and_persists(self):
        status, payload, _ = self.request(
            "POST", "/api/v1/admin/settings",
            body=json.dumps({"settings": {"ui.rotate_sec": 42}}),
            headers=self.AUTH)
        self.assertEqual(status, 200)
        self.assertEqual(self.hub.config.get("ui.rotate_sec"), 42)
        overlay = json.loads(
            (Path(self.tmp) / "overrides.json").read_text(encoding="utf-8"))
        self.assertEqual(overlay["settings"]["ui.rotate_sec"], 42)

    def test_update_rejects_paths_off_the_whitelist(self):
        status, payload, _ = self.request(
            "POST", "/api/v1/admin/settings",
            body=json.dumps({"settings": {"server.host": "0.0.0.0"}}),
            headers=self.AUTH)
        self.assertEqual(status, 400)
        self.assertIn("not adjustable", json.loads(payload)["error"])

    def test_update_rejects_out_of_range(self):
        status, _, _ = self.request(
            "POST", "/api/v1/admin/settings",
            body=json.dumps({"settings": {"ui.poll_sec": 0}}),
            headers=self.AUTH)
        self.assertEqual(status, 400)

    def test_provider_override_flags_restart(self):
        status, payload, _ = self.request(
            "POST", "/api/v1/admin/settings",
            body=json.dumps({"providers": {"claude-code": {"enabled": False}}}),
            headers=self.AUTH)
        self.assertEqual(status, 200)
        self.assertIn("providers.claude-code",
                      json.loads(payload)["restartNeeded"])
        self.assertFalse(self.hub.config.providers[0].enabled)

    def test_unknown_provider_rejected(self):
        status, _, _ = self.request(
            "POST", "/api/v1/admin/settings",
            body=json.dumps({"providers": {"ghost": {"enabled": False}}}),
            headers=self.AUTH)
        self.assertEqual(status, 400)


class TestOverlaySurvivesReload(unittest.TestCase):
    def test_saved_overrides_apply_on_next_load(self):
        from tokenpulse.core import config as config_module
        tmp = tempfile.mkdtemp()
        raw = _deep_merge(DEFAULTS, {})
        raw["store"]["path"] = str(Path(tmp) / "history.db")
        config = Config(raw=raw)
        config.overrides = {"settings": {"ui.rotate_sec": 99}, "providers": {}}
        config_module.save_overrides(config)

        fresh = Config(raw=_deep_merge(DEFAULTS, {
            "store": {"path": str(Path(tmp) / "history.db")}}))
        config_module.load_overrides(fresh)
        self.assertEqual(fresh.get("ui.rotate_sec"), 99)

    def test_invalid_stored_value_is_dropped_not_fatal(self):
        from tokenpulse.core import config as config_module
        tmp = tempfile.mkdtemp()
        raw = _deep_merge(DEFAULTS, {"store": {"path": str(Path(tmp) / "h.db")}})
        (Path(tmp) / "overrides.json").write_text(
            json.dumps({"settings": {"ui.poll_sec": 99999,
                                     "ui.rotate_sec": 30}}), encoding="utf-8")
        config = Config(raw=raw)
        config_module.load_overrides(config)
        self.assertEqual(config.get("ui.poll_sec"), 5)
        self.assertEqual(config.get("ui.rotate_sec"), 30)


if __name__ == "__main__":
    unittest.main()
