"""Synthetic provider for UI work and smoke tests.

Deterministic given a seed, so panel screenshots are reproducible. Never
enabled by default in a real config.
"""

from __future__ import annotations

import math
import random
import time
from typing import Any, Dict

from ..core.models import (
    SCOPE_MODEL_WEEKLY,
    SCOPE_SESSION,
    SCOPE_WEEKLY,
    WINDOW_MTD,
    WINDOW_TODAY,
    Counter,
    Quota,
    Spend,
)
from .base import CAP_COUNTERS, CAP_QUOTA, CAP_SPEND, Provider


class DemoProvider(Provider):
    PROVIDER_ID = "demo"
    DISPLAY_NAME = "Demo"
    KIND = "agent"
    ACCENT = "#22d3ee"
    CAPABILITIES = (CAP_QUOTA, CAP_SPEND, CAP_COUNTERS)
    DEFAULT_INTERVAL = 30
    MIN_INTERVAL = 5

    def __init__(self, context) -> None:
        super().__init__(context)
        self.seed = int(context.option("seed", 7))
        self.base_pct = float(context.option("base_pct", 42.0))
        self.rng = random.Random(self.seed)

    def fetch(self):
        now = time.time()
        # A slow sine plus jitter reads like real consumption without a network call.
        wave = (math.sin(now / 900.0) + 1.0) / 2.0
        session = min(100.0, self.base_pct * wave + self.rng.uniform(0, 8))
        weekly = min(100.0, self.base_pct + wave * 30 + self.rng.uniform(0, 4))
        model_weekly = min(100.0, weekly * 1.15)

        hour = 3600
        quotas = (
            Quota(SCOPE_SESSION, "SESSION", pct=session,
                  resets_at=int(now + 5 * hour - (now % (5 * hour)))),
            Quota(SCOPE_WEEKLY, "WEEK", pct=weekly,
                  resets_at=int(now + 3 * 86400)),
            Quota(SCOPE_MODEL_WEEKLY, "OPUS WEEK", pct=model_weekly,
                  resets_at=int(now + 3 * 86400)),
        )
        tokens = 12_000_000 + wave * 40_000_000
        spend = (
            Spend(WINDOW_TODAY, round(4.2 + wave * 18, 2), estimated=True),
            Spend(WINDOW_MTD, round(180 + wave * 90, 2), estimated=True),
        )
        counters = (
            Counter("total_tokens", round(tokens)),
            Counter("tokens_per_hour", round(tokens / 9)),
            Counter("sessions", float(2 + int(wave * 4)), unit="requests"),
        )
        meta: Dict[str, Any] = {"topModel": "claude-opus-5", "synthetic": True}
        return self.snapshot(quotas=quotas, spend=spend, counters=counters, meta=meta)
