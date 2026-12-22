"""Waiting for capture cards to appear (sysfs polling; no extra daemons or deps)."""

from __future__ import annotations

import time
from typing import Callable

from psplay.devices import CaptureDevice, SYS_V4L, capture_cards


def _snapshot() -> frozenset[str]:
    try:
        return frozenset(p.name for p in SYS_V4L.iterdir())
    except OSError:
        return frozenset()


def wait_for_card(timeout: float | None, match: Callable[[CaptureDevice], bool] = lambda d: True,
                  interval: float = 0.5, tick: Callable[[float], None] | None = None) -> CaptureDevice | None:
    """Block until a matching capture card exists (or timeout). Cheap sysfs polling between scans."""
    start = time.monotonic()
    last = None
    while timeout is None or time.monotonic() - start < timeout:
        snap = _snapshot()
        if snap != last:
            last = snap
            # udev needs a moment to create /dev nodes, symlinks and ACLs after the kernel adds them
            time.sleep(0.8)
            for dev in capture_cards():
                if match(dev):
                    return dev
        if tick:
            tick(time.monotonic() - start)
        time.sleep(interval)
    return None
