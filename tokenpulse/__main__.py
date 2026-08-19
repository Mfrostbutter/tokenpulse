"""Entry point: python3 -m tokenpulse"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .core import config as config_module
from .core.hub import Hub
from .core.mqtt import HomeAssistantBridge
from .core.screen import ScreenController
from .core.registry import Registry
from .server.app import build_server

LOG = logging.getLogger("tokenpulse")


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tokenpulse",
        description="Pluggable AI provider usage tracking for a touchscreen Pi.")
    parser.add_argument("--config", type=Path, default=None,
                        help="path to config.toml (default: search standard locations)")
    parser.add_argument("--host", default=None, help="override server.host")
    parser.add_argument("--port", type=int, default=None, help="override server.port")
    parser.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the daemon (default)")
    sub.add_parser("list-providers", help="print discovered provider types and exit")
    check = sub.add_parser("check", help="poll every provider once and print the result")
    check.add_argument("--provider", default=None, help="only this provider id")
    check.add_argument("--json", action="store_true", help="raw JSON output")
    return parser


def _load(args) -> config_module.Config:
    cfg = config_module.load(args.config)
    if args.host:
        cfg.raw.setdefault("server", {})["host"] = args.host
    if args.port:
        cfg.raw.setdefault("server", {})["port"] = args.port
    if args.log_level:
        cfg.raw.setdefault("logging", {})["level"] = args.log_level
    return cfg


def command_list_providers(cfg: config_module.Config) -> int:
    plugin_dir = cfg.get("plugins.dir")
    registry = Registry().load_all(Path(plugin_dir) if plugin_dir else None)
    rows = registry.describe()
    width = max((len(str(r["type"])) for r in rows), default=4)
    print("{0}  {1}".format("TYPE".ljust(width), "CAPABILITIES"))
    for row in rows:
        print("{0}  {1}  ({2}, every {3}s)".format(
            str(row["type"]).ljust(width),
            ",".join(row["capabilities"]),
            row["mode"], row["defaultIntervalSec"]))
    for name, error in registry.load_errors.items():
        print("load error: {0}: {1}".format(name, error), file=sys.stderr)
    return 0


def command_check(cfg: config_module.Config, only: Optional[str], as_json: bool) -> int:
    hub = Hub(cfg)
    failures = 0
    results = []
    for provider_id, runner in hub.runners.items():
        if only and provider_id != only:
            continue
        if runner.provider.MODE == "push":
            print("{0}: push provider, nothing to poll".format(provider_id))
            continue
        snapshot = runner.poll_once()
        results.append(snapshot.as_dict())
        if snapshot.health not in ("ok", "stale"):
            failures += 1
        if not as_json:
            print("{0}: {1}{2}".format(
                provider_id, snapshot.health,
                " ({0})".format(snapshot.error) if snapshot.error else ""))
            for quota in snapshot.quotas:
                print("    quota {0:<14} {1}".format(
                    quota.label,
                    "-" if quota.pct is None else "{0:.1f}%".format(quota.pct)))
            for entry in snapshot.spend:
                print("    spend {0:<14} {1} {2:.4f}{3}".format(
                    entry.window, entry.currency, entry.amount,
                    " (est)" if entry.estimated else ""))
            for counter in snapshot.counters:
                print("    count {0:<14} {1:,.0f} {2}".format(
                    counter.key, counter.value, counter.unit))
    for entry in hub.disabled:
        print("{0}: not started ({1})".format(entry["id"], entry["reason"]))
    if as_json:
        print(json.dumps(results, indent=2))
    hub.store.close()
    return 1 if failures else 0


def command_serve(cfg: config_module.Config) -> int:
    hub = Hub(cfg)
    if not hub.runners:
        LOG.warning("no providers are configured; the panel will be empty")
    hub.start()

    bridge = HomeAssistantBridge(hub, cfg)
    bridge.start()

    screen = ScreenController(cfg)
    screen.start()

    server, thread = build_server(hub)
    thread.start()
    LOG.info("listening on http://%s:%s",
             cfg.get("server.host"), cfg.get("server.port"))

    stop = threading.Event()

    def _shutdown(signum, _frame):
        LOG.info("signal %s, shutting down", signum)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass

    try:
        while not stop.is_set():
            stop.wait(1.0)
    finally:
        hub.stop()
        screen.stop()
        server.shutdown()
        server.server_close()
        bridge.client.close()
        hub.store.maybe_prune(force=True)
        hub.store.close()
        LOG.info("stopped")
    return 0


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        cfg = _load(args)
    except FileNotFoundError as exc:
        print("config error: {0}".format(exc), file=sys.stderr)
        return 2
    _setup_logging(cfg.get("logging.level", "INFO"))
    if cfg.source:
        LOG.info("config: %s", cfg.source)
    else:
        LOG.info("config: built-in defaults (no config.toml found)")

    command = args.command or "serve"
    try:
        if command == "list-providers":
            return command_list_providers(cfg)
        if command == "check":
            return command_check(cfg, args.provider, args.json)
        return command_serve(cfg)
    except PermissionError as exc:
        print("permission denied: {0}\n"
              "the store lives at {1}; run as the tokenpulse user, or point"
              " --config at a config whose store.path you can write".format(
                  exc, cfg.get("store.path")), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
