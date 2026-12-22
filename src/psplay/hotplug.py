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
    denied_since: float | None = None
    while timeout is None or time.monotonic() - start < timeout:
        snap = _snapshot()
        if snap != last or denied_since is not None:
            if snap != last:
                last = snap
                denied_since = None
                # udev needs a moment to create /dev nodes, symlinks and ACLs after the kernel adds them
                time.sleep(0.8)
            found = [d for d in capture_cards() if match(d)]
            for dev in found:
                if dev.usable:
                    return dev
            if not found:
                denied_since = None
            elif denied_since is None:
                denied_since = time.monotonic()
            elif time.monotonic() - denied_since > 3:
                return found[0]   # the ACL is not coming: let the caller report the permission problem
        if tick:
            tick(time.monotonic() - start)
        time.sleep(interval)
    return None
