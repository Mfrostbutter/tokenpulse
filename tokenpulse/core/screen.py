"""Scheduled panel blanking.

Implements ui.screen_off_start / ui.screen_off_end: inside the window the
backlight goes to 0, on exit it is restored to what it was. Config is re-read
every cycle so the web console changes apply without a restart.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

LOG = logging.getLogger("tokenpulse.screen")

CHECK_SEC = 20


def parse_hhmm(text: str) -> Optional[int]:
    """'HH:MM' to minutes since midnight, None for empty or malformed."""
    parts = str(text or "").strip().split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    hours, minutes = int(parts[0]), int(parts[1])
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours * 60 + minutes


def in_window(now_min: int, start_min: int, end_min: int) -> bool:
    """True inside [start, end). A window may cross midnight."""
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


class ScreenController:
    """Owns the off-window transitions. Manual slider use stays untouched
    outside the window; inside it the panel is dark, full stop."""

    def __init__(self, config, backlight_path: Optional[str] = None) -> None:
        self.config = config
        self._path_override = backlight_path
        self._saved_level: Optional[int] = None
        self._off = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def _backlight(self) -> Optional[Path]:
        raw = self._path_override or str(self.config.get("ui.backlight_path", ""))
        path = Path(raw) if raw else None
        return path if path and path.exists() else None

    def _window(self):
        start = parse_hhmm(self.config.get("ui.screen_off_start", ""))
        end = parse_hhmm(self.config.get("ui.screen_off_end", ""))
        if start is None or end is None:
            return None
        return start, end

    def should_be_off(self, now: Optional[float] = None) -> bool:
        window = self._window()
        if window is None:
            return False
        moment = time.localtime(now if now is not None else time.time())
        return in_window(moment.tm_hour * 60 + moment.tm_min, *window)

    def tick(self, now: Optional[float] = None) -> None:
        path = self._backlight()
        if path is None:
            return
        want_off = self.should_be_off(now)
        if want_off and not self._off:
            try:
                self._saved_level = int(path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                self._saved_level = None
            try:
                path.write_text("0\n", encoding="ascii")
                self._off = True
                LOG.info("screen off (scheduled)")
            except OSError as exc:
                LOG.warning("could not blank the screen: %s", exc)
        elif not want_off and self._off:
            level = self._saved_level
            if not level or level <= 0:
                level = int(self.config.get("ui.backlight_max", 255))
            try:
                path.write_text("{0}\n".format(level), encoding="ascii")
                LOG.info("screen on (scheduled), level %d", level)
            except OSError as exc:
                LOG.warning("could not restore the screen: %s", exc)
            self._off = False
            self._saved_level = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="screen", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("screen schedule tick failed")
            self._stop.wait(CHECK_SEC)
