"""Provider discovery.

Three sources, in order: built-in modules under tokenpulse.providers, any
.py dropped into the plugin directory, and installed packages exposing the
'tokenpulse.providers' entry point group.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import pkgutil
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Type

from ..providers.base import Provider

LOG = logging.getLogger("tokenpulse.registry")

ENTRY_POINT_GROUP = "tokenpulse.providers"


class Registry:
    """Maps provider type name to Provider subclass."""

    def __init__(self) -> None:
        self._classes: Dict[str, Type[Provider]] = {}
        self._load_errors: Dict[str, str] = {}

    # Registration

    def register(self, cls: Type[Provider]) -> None:
        provider_id = getattr(cls, "PROVIDER_ID", "")
        if not provider_id:
            raise ValueError("{0} has no PROVIDER_ID".format(cls.__name__))
        existing = self._classes.get(provider_id)
        if existing is not None and existing is not cls:
            LOG.warning("provider %s re-registered by %s (was %s)",
                        provider_id, cls.__module__, existing.__module__)
        self._classes[provider_id] = cls

    def _harvest(self, module) -> int:
        found = 0
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (issubclass(obj, Provider) and obj is not Provider
                    and getattr(obj, "PROVIDER_ID", "")
                    and not inspect.isabstract(obj)):
                self.register(obj)
                found += 1
        return found

    # Discovery

    def load_builtin(self) -> None:
        from .. import providers as package

        for info in pkgutil.iter_modules(package.__path__):
            if info.name.startswith("_") or info.name == "base":
                continue
            name = "{0}.{1}".format(package.__name__, info.name)
            try:
                self._harvest(importlib.import_module(name))
            except Exception as exc:  # a bad plugin must not kill the daemon
                self._load_errors[name] = repr(exc)
                LOG.exception("failed to load built-in provider %s", name)

    def load_directory(self, directory: Optional[Path]) -> None:
        if not directory:
            return
        path = Path(directory)
        if not path.is_dir():
            return
        for entry in sorted(path.glob("*.py")):
            if entry.name.startswith("_"):
                continue
            module_name = "tokenpulse_plugin_{0}".format(entry.stem)
            try:
                spec = importlib.util.spec_from_file_location(module_name, entry)
                if spec is None or spec.loader is None:
                    raise ImportError("no loader for {0}".format(entry))
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                self._harvest(module)
            except Exception as exc:
                self._load_errors[str(entry)] = repr(exc)
                LOG.exception("failed to load plugin %s", entry)

    def load_entry_points(self) -> None:
        try:
            from importlib.metadata import entry_points
        except ImportError:
            return
        try:
            selected: Iterable = entry_points(group=ENTRY_POINT_GROUP)
        except TypeError:  # older selection API
            selected = entry_points().get(ENTRY_POINT_GROUP, [])
        for entry in selected:
            try:
                loaded = entry.load()
            except Exception as exc:
                self._load_errors[entry.name] = repr(exc)
                LOG.exception("failed to load entry point %s", entry.name)
                continue
            if inspect.isclass(loaded) and issubclass(loaded, Provider):
                self.register(loaded)
            else:
                self._harvest(loaded)

    def load_all(self, plugin_dir: Optional[Path] = None) -> "Registry":
        self.load_builtin()
        self.load_directory(plugin_dir)
        self.load_entry_points()
        return self

    # Lookup

    def get(self, provider_type: str) -> Optional[Type[Provider]]:
        return self._classes.get(provider_type)

    def types(self) -> List[str]:
        return sorted(self._classes)

    @property
    def load_errors(self) -> Dict[str, str]:
        return dict(self._load_errors)

    def describe(self) -> List[Dict[str, object]]:
        out = []
        for name in self.types():
            cls = self._classes[name]
            out.append({
                "type": name,
                "displayName": getattr(cls, "DISPLAY_NAME", name),
                "kind": getattr(cls, "KIND", "api"),
                "capabilities": list(getattr(cls, "CAPABILITIES", ())),
                "mode": getattr(cls, "MODE", "poll"),
                "defaultIntervalSec": getattr(cls, "DEFAULT_INTERVAL", 300),
                "module": cls.__module__,
            })
        return out
