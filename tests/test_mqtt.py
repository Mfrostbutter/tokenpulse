"""Hand-rolled MQTT: wire framing and the discovery bridge's cleanup."""

from __future__ import annotations

import json
import struct
import time
import unittest

from tokenpulse.core.models import Counter, Quota, SCOPE_WEEKLY, Snapshot, Spend
from tokenpulse.core.mqtt import (
    CONNACK,
    HomeAssistantBridge,
    MqttClient,
    PUBLISH,
    _encode_length,
    _encode_string,
)


class TestFraming(unittest.TestCase):
    def test_remaining_length_encoding(self):
        # The four boundary cases from the MQTT 3.1.1 spec, table 2.4.
        self.assertEqual(_encode_length(0), b"\x00")
        self.assertEqual(_encode_length(127), b"\x7f")
        self.assertEqual(_encode_length(128), b"\x80\x01")
        self.assertEqual(_encode_length(16383), b"\xff\x7f")
        self.assertEqual(_encode_length(16384), b"\x80\x80\x01")

    def test_string_encoding_is_length_prefixed_utf8(self):
        self.assertEqual(_encode_string("ab"), b"\x00\x02ab")
        self.assertEqual(_encode_string(""), b"\x00\x00")


class FakeSocket:
    """Accepts a CONNECT, answers CONNACK, records everything sent."""

    def __init__(self):
        self.sent = b""

    def settimeout(self, _):
        pass

    def sendall(self, data):
        self.sent += data

    def recv(self, _n):
        return bytes([CONNACK << 4, 2, 0, 0])

    def close(self):
        pass


def decode_publishes(raw: bytes):
    """Walk a byte stream and yield (topic, payload, retain) for each PUBLISH."""
    out = []
    i = 0
    while i < len(raw):
        packet_type = raw[i] >> 4
        retain = bool(raw[i] & 0x01)
        i += 1
        length, shift = 0, 0
        while True:
            byte = raw[i]
            i += 1
            length |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        body = raw[i:i + length]
        i += length
        if packet_type == PUBLISH:
            topic_len = struct.unpack("!H", body[:2])[0]
            topic = body[2:2 + topic_len].decode("utf-8")
            payload = body[2 + topic_len:].decode("utf-8")
            out.append((topic, payload, retain))
    return out


class TestClient(unittest.TestCase):
    def build(self):
        client = MqttClient("broker.test")
        fake = FakeSocket()
        client._connect = lambda: None
        client._sock = fake
        client._last_activity = time.time()
        return client, fake

    def test_publish_frames_a_retained_message(self):
        client, fake = self.build()
        self.assertTrue(client.publish("a/b", "hello", retain=True))
        publishes = decode_publishes(fake.sent)
        self.assertEqual(publishes, [("a/b", "hello", True)])

    def test_publish_without_retain(self):
        client, fake = self.build()
        client.publish("a/b", "x")
        self.assertEqual(decode_publishes(fake.sent)[0][2], False)


class RecordingClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload, retain))
        return True

    def close(self):
        pass


class FakeHub:
    def __init__(self, snapshots):
        self._snapshots = snapshots

    def snapshots(self):
        return self._snapshots

    def overview(self):
        return {"spend": {"today": 1.0, "mtd": 2.0}, "providerCount": 1,
                "healthyCount": 1, "alerts": [], "worstQuota": None}

    class secrets:  # noqa: N801 - matches the attribute the bridge reads
        @staticmethod
        def get(_name):
            return None


def snapshot(counters=(), quotas=()):
    return Snapshot(provider_id="prov", display_name="Prov",
                    observed_at=int(time.time()),
                    spend=(Spend("today", 1.0),),
                    counters=counters, quotas=quotas)


def config_stub():
    from tokenpulse.core.config import Config, DEFAULTS, _deep_merge
    return Config(raw=_deep_merge(DEFAULTS, {"mqtt": {"enabled": True}}))


class TestBridgeCleanup(unittest.TestCase):
    def test_removed_metric_gets_its_retained_config_cleared(self):
        first = snapshot(counters=(Counter("total_tokens", 10.0),
                                   Counter("sessions", 1.0, unit="requests")))
        second = snapshot(counters=(Counter("total_tokens", 12.0),))
        hub = FakeHub([first])
        bridge = HomeAssistantBridge(hub, config_stub())
        bridge.client = RecordingClient()

        bridge.publish_all()
        hub._snapshots = [second]
        bridge.publish_all()

        cleared = [t for t, payload, retain in bridge.client.published
                   if payload == "" and retain and t.endswith("/config")]
        self.assertEqual(cleared, ["homeassistant/sensor/prov/counter_sessions/config"])

    def test_unchanged_keys_announce_once(self):
        hub = FakeHub([snapshot(counters=(Counter("total_tokens", 10.0),))])
        bridge = HomeAssistantBridge(hub, config_stub())
        bridge.client = RecordingClient()
        bridge.publish_all()
        bridge.publish_all()
        configs = [t for t, _p, _r in bridge.client.published
                   if "/counter_total_tokens/config" in t]
        self.assertEqual(len(configs), 1)

    def test_quota_fields_publish_pct_and_reset(self):
        hub = FakeHub([snapshot(quotas=(Quota(scope=SCOPE_WEEKLY, label="W",
                                              pct=61.0),))])
        bridge = HomeAssistantBridge(hub, config_stub())
        bridge.client = RecordingClient()
        bridge.publish_all()
        states = [json.loads(p) for t, p, _r in bridge.client.published
                  if t == "tokenpulse/prov/state"]
        self.assertEqual(states[0]["quota_weekly_pct"], 61.0)


if __name__ == "__main__":
    unittest.main()
