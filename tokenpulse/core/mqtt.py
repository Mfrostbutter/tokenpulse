"""Minimal MQTT 3.1.1 publisher and a Home Assistant discovery bridge.

Hand-rolled so the daemon keeps zero runtime dependencies. Publish-only, QoS 0,
which is all a sensor feed needs; the broker on this box is local.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .models import Snapshot

LOG = logging.getLogger("tokenpulse.mqtt")

CONNECT, CONNACK, PUBLISH, PINGREQ, PINGRESP, DISCONNECT = 1, 2, 3, 12, 13, 14
KEEPALIVE_SEC = 60


def _encode_length(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length:
            byte |= 0x80
        out.append(byte)
        if not length:
            break
    return bytes(out)


def _encode_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


class MqttClient:
    """Just enough MQTT to publish. Reconnects on demand, never blocks a caller long."""

    def __init__(self, host: str, port: int = 1883,
                 username: Optional[str] = None, password: Optional[str] = None,
                 client_id: str = "tokenpulse", timeout: float = 10.0) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.client_id = client_id
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._last_activity = 0.0

    def _connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)

        flags = 0x02  # clean session
        payload = _encode_string(self.client_id)
        if self.username:
            flags |= 0x80
            payload += _encode_string(self.username)
            if self.password:
                flags |= 0x40
                payload += _encode_string(self.password)
        variable = _encode_string("MQTT") + bytes([4, flags]) + struct.pack("!H", KEEPALIVE_SEC)
        packet = bytes([CONNECT << 4]) + _encode_length(len(variable + payload)) + variable + payload
        sock.sendall(packet)

        header = sock.recv(4)
        if len(header) < 4 or header[0] >> 4 != CONNACK:
            sock.close()
            raise OSError("no CONNACK from {0}:{1}".format(self.host, self.port))
        if header[3] != 0:
            sock.close()
            raise OSError("broker refused connection, code {0}".format(header[3]))
        self._sock = sock
        self._last_activity = time.time()

    def _ensure(self) -> socket.socket:
        if self._sock is None:
            self._connect()
        elif time.time() - self._last_activity > KEEPALIVE_SEC - 10:
            try:
                self._sock.sendall(bytes([PINGREQ << 4, 0]))
                self._last_activity = time.time()
            except OSError:
                self.close()
                self._connect()
        if self._sock is None:
            raise ConnectionError("mqtt socket unavailable after connect")
        return self._sock

    def publish(self, topic: str, payload: str, retain: bool = False) -> bool:
        body = _encode_string(topic) + payload.encode("utf-8")
        header = bytes([(PUBLISH << 4) | (0x01 if retain else 0x00)])
        packet = header + _encode_length(len(body)) + body
        with self._lock:
            for attempt in (0, 1):
                try:
                    self._ensure().sendall(packet)
                    self._last_activity = time.time()
                    return True
                except OSError as exc:
                    self.close()
                    if attempt:
                        LOG.warning("mqtt publish to %s failed: %s", topic, exc)
                        return False
        return False

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.sendall(bytes([DISCONNECT << 4, 0]))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(value).lower()).strip("_") or "x"


class HomeAssistantBridge:
    """Publishes each provider as HA sensors via MQTT discovery.

    One state topic per provider carrying a JSON object; every sensor reads a
    field out of it with a value_template. That is one message per provider per
    cycle instead of one per metric.
    """

    def __init__(self, hub, config) -> None:
        self.hub = hub
        self.enabled = bool(config.get("mqtt.enabled", False))
        self.base = str(config.get("mqtt.base_topic", "tokenpulse")).strip("/")
        self.prefix = str(config.get("mqtt.discovery_prefix", "homeassistant")).strip("/")
        self.interval = max(15, int(config.get("mqtt.publish_interval_sec", 60)))
        username = config.get("mqtt.username_secret", "")
        password = config.get("mqtt.password_secret", "")
        self.client = MqttClient(
            host=str(config.get("mqtt.host", "127.0.0.1")),
            port=int(config.get("mqtt.port", 1883)),
            username=hub.secrets.get(str(username)) if username else None,
            password=hub.secrets.get(str(password)) if password else None,
            client_id="tokenpulse-{0}".format(int(time.time()) % 100000),
        )
        # node -> set of announced state keys, so removed metrics get cleaned up.
        self._announced: Dict[str, set] = {}
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._run, name="mqtt", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self.hub.stopping.is_set():
            try:
                self.publish_all()
            except Exception:
                LOG.exception("mqtt cycle failed")
            self.hub.stopping.wait(self.interval)
        self.client.close()

    def publish_all(self) -> int:
        published = 0
        for snapshot in self.hub.snapshots():
            if self._publish_provider(snapshot):
                published += 1
        overview = self.hub.overview()
        self.client.publish("{0}/overview/state".format(self.base),
                            json.dumps({
                                "spend_today": overview["spend"]["today"],
                                "spend_mtd": overview["spend"]["mtd"],
                                "providers": overview["providerCount"],
                                "healthy": overview["healthyCount"],
                                "alerts": len(overview["alerts"]),
                                "worst_pct": (overview["worstQuota"] or {}).get("pct"),
                            }), retain=True)
        self._announce_overview()
        return published

    def _publish_provider(self, snapshot: Snapshot) -> bool:
        node = _slug(snapshot.provider_id)
        state: Dict[str, Any] = {"health": snapshot.health,
                                 "age_sec": max(0, int(time.time() - snapshot.observed_at))}
        for quota in snapshot.quotas:
            state["quota_{0}_pct".format(_slug(quota.scope))] = quota.pct
            state["quota_{0}_resets_in".format(_slug(quota.scope))] = quota.resets_in_seconds()
        for entry in snapshot.spend:
            state["spend_{0}".format(_slug(entry.window))] = entry.amount
        for counter in snapshot.counters:
            state["counter_{0}".format(_slug(counter.key))] = counter.value

        ok = self.client.publish("{0}/{1}/state".format(self.base, node),
                                 json.dumps(state), retain=True)
        if ok:
            self._announce_provider(snapshot, node, state)
        return ok

    def _device(self, node: str, name: str) -> Dict[str, Any]:
        return {
            "identifiers": ["tokenpulse_{0}".format(node)],
            "name": "TokenPulse {0}".format(name),
            "manufacturer": "TokenPulse",
            "model": "TokenPulse",
        }

    def _announce_provider(self, snapshot: Snapshot, node: str,
                           state: Dict[str, Any]) -> None:
        keys = set(state)
        previous = self._announced.get(node)
        if previous == keys:
            return
        # A retained discovery config outlives its metric; publish an empty
        # payload so HA drops the ghost sensor instead of showing unavailable.
        for gone in sorted((previous or set()) - keys):
            self.client.publish(
                "{0}/sensor/{1}/{2}/config".format(self.prefix, node, gone),
                "", retain=True)
        self._announced[node] = keys
        topic = "{0}/{1}/state".format(self.base, node)
        device = self._device(node, snapshot.display_name)
        for key in state:
            if key == "health":
                config = {"icon": "mdi:heart-pulse"}
            elif key.endswith("_pct"):
                config = {"unit_of_measurement": "%", "state_class": "measurement",
                          "icon": "mdi:gauge"}
            elif key.startswith("spend_"):
                config = {"unit_of_measurement": "USD", "device_class": "monetary",
                          "state_class": "total", "icon": "mdi:cash"}
            elif key.endswith("_resets_in") or key == "age_sec":
                config = {"unit_of_measurement": "s", "device_class": "duration",
                          "icon": "mdi:timer-outline"}
            else:
                config = {"state_class": "measurement", "icon": "mdi:counter"}
            unique = "tokenpulse_{0}_{1}".format(node, key)
            self.client.publish(
                "{0}/sensor/{1}/{2}/config".format(self.prefix, node, key),
                json.dumps({
                    "name": "{0} {1}".format(snapshot.display_name,
                                             key.replace("_", " ")),
                    "unique_id": unique,
                    "object_id": unique,
                    "state_topic": topic,
                    "value_template": "{{{{ value_json.{0} }}}}".format(key),
                    "availability_topic": topic,
                    "availability_template": "{{ 'online' if value_json.health "
                                             "in ['ok','stale'] else 'offline' }}",
                    "device": device,
                    **config,
                }), retain=True)

    def _announce_overview(self) -> None:
        if "overview" in self._announced:
            return
        self._announced["overview"] = set()
        topic = "{0}/overview/state".format(self.base)
        device = self._device("overview", "Overview")
        sensors: List[Tuple[str, Dict[str, Any]]] = [
            ("spend_today", {"unit_of_measurement": "USD", "device_class": "monetary",
                             "state_class": "total", "icon": "mdi:cash-clock"}),
            ("spend_mtd", {"unit_of_measurement": "USD", "device_class": "monetary",
                           "state_class": "total", "icon": "mdi:cash-multiple"}),
            ("worst_pct", {"unit_of_measurement": "%", "state_class": "measurement",
                           "icon": "mdi:gauge-full"}),
            ("alerts", {"state_class": "measurement", "icon": "mdi:alert"}),
            ("healthy", {"state_class": "measurement", "icon": "mdi:check-network"}),
            ("providers", {"state_class": "measurement", "icon": "mdi:server"}),
        ]
        for key, config in sensors:
            unique = "tokenpulse_overview_{0}".format(key)
            self.client.publish(
                "{0}/sensor/tokenpulse/{1}/config".format(self.prefix, key),
                json.dumps({
                    "name": "TokenPulse {0}".format(key.replace("_", " ")),
                    "unique_id": unique,
                    "object_id": unique,
                    "state_topic": topic,
                    "value_template": "{{{{ value_json.{0} }}}}".format(key),
                    "device": device,
                    **config,
                }), retain=True)
