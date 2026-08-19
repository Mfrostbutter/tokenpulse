"""Scheduled screen blanking: window math and backlight transitions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tokenpulse.core.config import Config, DEFAULTS, _deep_merge
from tokenpulse.core.screen import ScreenController, in_window, parse_hhmm


class TestParse(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_hhmm("00:00"), 0)
        self.assertEqual(parse_hhmm("23:59"), 23 * 60 + 59)
        self.assertEqual(parse_hhmm("6:05"), 365)

    def test_invalid_is_none_not_a_crash(self):
        for bad in ("", "24:00", "12:60", "noon", "12", "12:3x", None):
            self.assertIsNone(parse_hhmm(bad), bad)


class TestWindow(unittest.TestCase):
    def minutes(self, hhmm):
        return parse_hhmm(hhmm)

    def test_same_day_window(self):
        start, end = self.minutes("09:00"), self.minutes("17:00")
        self.assertFalse(in_window(self.minutes("08:59"), start, end))
        self.assertTrue(in_window(self.minutes("09:00"), start, end))
        self.assertTrue(in_window(self.minutes("16:59"), start, end))
        self.assertFalse(in_window(self.minutes("17:00"), start, end))

    def test_window_crossing_midnight(self):
        start, end = self.minutes("23:00"), self.minutes("06:30")
        self.assertTrue(in_window(self.minutes("23:30"), start, end))
        self.assertTrue(in_window(self.minutes("02:00"), start, end))
        self.assertTrue(in_window(self.minutes("06:29"), start, end))
        self.assertFalse(in_window(self.minutes("06:30"), start, end))
        self.assertFalse(in_window(self.minutes("12:00"), start, end))

    def test_equal_start_and_end_is_never_off(self):
        mark = self.minutes("12:00")
        self.assertFalse(in_window(mark, mark, mark))
        self.assertFalse(in_window(self.minutes("13:00"), mark, mark))


class TestController(unittest.TestCase):
    def build(self, start, end, level=200):
        tmp = tempfile.mkdtemp()
        backlight = Path(tmp) / "brightness"
        backlight.write_text("{0}\n".format(level), encoding="ascii")
        raw = _deep_merge(DEFAULTS, {"ui": {
            "screen_off_start": start,
            "screen_off_end": end,
            "backlight_max": 255,
        }})
        config = Config(raw=raw)
        controller = ScreenController(config, backlight_path=str(backlight))
        return controller, backlight

    @staticmethod
    def at(hhmm):
        """An epoch whose localtime is today at hhmm."""
        import time
        parts = hhmm.split(":")
        now = time.localtime()
        return time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                            int(parts[0]), int(parts[1]), 0,
                            0, 0, -1))

    def test_blanks_inside_the_window_and_restores_after(self):
        controller, backlight = self.build("23:00", "06:30")
        controller.tick(now=self.at("23:30"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "0")
        controller.tick(now=self.at("07:00"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "200")

    def test_saved_zero_restores_to_max_not_darkness(self):
        controller, backlight = self.build("23:00", "06:30", level=0)
        controller.tick(now=self.at("23:30"))
        controller.tick(now=self.at("07:00"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "255")

    def test_no_window_configured_never_touches_the_backlight(self):
        controller, backlight = self.build("", "")
        controller.tick(now=self.at("23:30"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "200")

    def test_half_configured_window_is_disabled(self):
        controller, backlight = self.build("23:00", "")
        controller.tick(now=self.at("23:30"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "200")

    def test_missing_backlight_node_is_a_noop(self):
        controller, backlight = self.build("23:00", "06:30")
        backlight.unlink()
        controller.tick(now=self.at("23:30"))  # must not raise

    def test_console_change_applies_without_restart(self):
        controller, backlight = self.build("", "")
        controller.tick(now=self.at("23:30"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "200")
        controller.config.set_path("ui.screen_off_start", "23:00")
        controller.config.set_path("ui.screen_off_end", "06:30")
        controller.tick(now=self.at("23:30"))
        self.assertEqual(backlight.read_text(encoding="ascii").strip(), "0")


if __name__ == "__main__":
    unittest.main()
