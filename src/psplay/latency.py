"""Latency guard: keeps the live pipeline from holding stale frames.

mpv's `time-pos` for a V4L2 stream is the kernel capture timestamp (CLOCK_MONOTONIC), so
`now - time-pos` is the real age of the frame PSPlay is currently presenting, measured from the
moment the capture card's USB transfer began. (It cannot see the card's own internal delay, the
compositor or the panel.)

Measured on an MS2109 card, the pipeline normally runs at the transport floor (~1.2 frame
intervals), but roughly one launch in three starts with a frame stuck in mpv's demuxer or
decoder queue, and that offset then lasts for the whole session. Occasionally frames also back
up in the kernel queue. The guard detects both and flushes them (mpv `drop-buffers`, which
keeps the device open, so there is no re-sync blackout).

A transport backlog that survives flushing gets one pipeline restart. Session logs show that when
a restart does not cure it, further restarts do not either and only interrupt play, so if the
backlog returns soon after a restart the guard leaves it alone for a while.
"""

from __future__ import annotations

import statistics
import time
from collections import deque
from dataclasses import dataclass


@dataclass
class Sample:
    t: float
    shown_age_ms: float      # now - pts of the frame being presented
    newest_age_ms: float     # now - pts of the newest frame mpv has received
    @property
    def queued_ms(self) -> float:
        return self.shown_age_ms - self.newest_age_ms


class LatencyGuard:
    WINDOW_S = 2.0
    COOLDOWN_S = 4.0
    RELAPSE_S = 120.0     # backlog this soon after a restart: the restart did not help
    SUPPRESS_S = 600.0    # ... so take no further backlog action for this long

    def __init__(self, fps: float) -> None:
        self.interval_ms = 1000.0 / max(fps, 1.0)
        self.samples: deque[Sample] = deque()
        self.strikes = 0
        self.last_action = 0.0
        self.flushes = 0
        self.backlog_flushes: deque[float] = deque()
        self.last_restart = float("-inf")
        self.backlog_ignored_until = float("-inf")

    def reset(self, fps: float | None = None) -> None:
        if fps:
            self.interval_ms = 1000.0 / max(fps, 1.0)
        self.samples.clear()
        self.strikes = 0
        self.last_action = time.monotonic()

    def add(self, now_mono: float, shown_pts: float | None, newest_pts: float | None) -> None:
        if shown_pts is None or newest_pts is None:
            return
        t = time.monotonic()
        self.samples.append(Sample(t, (now_mono - shown_pts) * 1000, (now_mono - newest_pts) * 1000))
        while self.samples and t - self.samples[0].t > self.WINDOW_S:
            self.samples.popleft()

    def stats(self) -> tuple[float, float] | None:
        """(median on-screen frame age, min transport age) over the window, in ms."""
        if len(self.samples) < 4:
            return None
        return (statistics.median(s.shown_age_ms for s in self.samples),
                min(s.newest_age_ms for s in self.samples))

    def evaluate(self) -> str | None:
        """Call about once a second. Returns None, 'flush', 'restart' or 'give-up'."""
        if len(self.samples) < 6:
            return None
        now = time.monotonic()
        # min over the window: a single in-flight frame is normal, a frame that never leaves is not
        stuck = min(s.queued_ms for s in self.samples) > 0.5 * self.interval_ms
        # healthy transport floor is ~1.2 intervals; well beyond that means a kernel-side queue
        backlog = now >= self.backlog_ignored_until and \
            min(s.newest_age_ms for s in self.samples) > 2.5 * self.interval_ms + 5
        if not (stuck or backlog):
            self.strikes = 0
            return None
        self.strikes += 1
        if self.strikes < 2 or now - self.last_action < self.COOLDOWN_S:
            return None
        self.strikes = 0
        self.last_action = now
        self.samples.clear()
        if backlog and now - self.last_restart < self.RELAPSE_S:
            self.backlog_ignored_until = now + self.SUPPRESS_S
            self.backlog_flushes.clear()
            return "give-up"
        if backlog:
            self.backlog_flushes.append(now)
            while self.backlog_flushes and now - self.backlog_flushes[0] > 30:
                self.backlog_flushes.popleft()
            if len(self.backlog_flushes) > 2:
                self.backlog_flushes.clear()
                self.last_restart = now
                return "restart"
        self.flushes += 1
        return "flush"
