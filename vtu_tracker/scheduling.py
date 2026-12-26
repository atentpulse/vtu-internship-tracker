"""Monotonic, non-overlapping start-to-start scheduling and timing diagnostics."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger("vtu_tracker.scheduling")


@dataclass(frozen=True)
class CycleStart:
    expected: datetime
    actual: datetime
    monotonic: float
    drift: float
    wall_drift: float


class CycleScheduler:
    def __init__(self, interval: float, *, monotonic: Callable[[], float] = time.monotonic,
                 wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 warning_threshold: float = 10.0):
        self.interval = interval
        self.monotonic = monotonic
        self.wall = wall
        self.warning_threshold = warning_threshold
        self.target = monotonic()
        self.expected = wall()

    def start(self) -> CycleStart:
        mono, wall = self.monotonic(), self.wall()
        drift = mono - self.target
        wall_drift = (wall - self.expected).total_seconds()
        divergence = wall_drift - drift
        if drift > self.warning_threshold or abs(divergence) > self.warning_threshold:
            logger.warning("Abnormal scheduling delay: expected=%s actual=%s drift=%.2fs wall_drift=%.2fs; "
                           "possible suspend, process starvation or clock adjustment; no catch-up cycles.",
                           self.expected.isoformat(), wall.isoformat(), drift, wall_drift)
        logger.info("Cycle timing: expected=%s actual=%s drift=%.2fs wall_drift=%.2fs",
                    self.expected.isoformat(), wall.isoformat(), drift, wall_drift)
        return CycleStart(self.expected, wall, mono, drift, wall_drift)

    def duration(self, start: CycleStart) -> float:
        return max(0.0, self.monotonic() - start.monotonic)

    def schedule_next(self, start: CycleStart, retry_after: Optional[float] = None) -> None:
        finish, wall = self.monotonic(), self.wall()
        wall_elapsed = (wall - start.actual).total_seconds()
        mono_elapsed = finish - start.monotonic
        if abs(wall_elapsed - mono_elapsed) > self.warning_threshold:
            logger.warning("Cycle wall/monotonic duration diverged: wall=%.2fs monotonic=%.2fs; possible suspension/clock adjustment.",
                           wall_elapsed, mono_elapsed)
        self.target = start.monotonic + self.interval
        if self.target <= finish:
            # An overrun must not produce consecutive catch-up cycles.
            self.target = finish + self.interval
            logger.warning("Cycle exceeded polling interval; starting fresh cadence after completion.")
        if retry_after is not None:
            self.target = max(self.target, finish + max(0.0, retry_after))
        self.expected = wall + timedelta(seconds=self.target - finish)

    def wait(self, interruptible_wait: Callable[[float], bool]) -> bool:
        """Return True on shutdown. Recheck monotonic deadline, not wall clock."""
        while True:
            remaining = self.target - self.monotonic()
            if remaining <= 0:
                return False
            if interruptible_wait(min(remaining, 30.0)):
                return True
