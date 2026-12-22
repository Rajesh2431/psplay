"""Capture-mode probing (real frame delivery) and mode selection strategies."""

from __future__ import annotations

import json
import logging
import re
import statistics
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from psplay.config import PATHS
from psplay.devices import CaptureDevice, Mode, ffmpeg_input_format

log = logging.getLogger("psplay.video")

RAW_FORMATS = {"YUYV", "UYVY", "NV12", "YU12"}
CACHE_TTL = 30 * 86400
THUMB_W, THUMB_H = 64, 36
# Fake modes (e.g. MS2109 "1080p60") break most frames; genuine modes occasionally drop one,
# which the player discards (fflags=+discardcorrupt) without visible effect.
CORRUPT_LIMIT = 0.15


def capture_failure(detail: str) -> str:
    """Transport/access failures describe this attempt, not a mode's capabilities."""
    low = detail.lower()
    if "busy" in low:
        return "busy"
    if "permission denied" in low:
        return "permission"
    if "no space left on device" in low:
        return "bandwidth"
    if "no such device" in low or "no such file or directory" in low:
        return "disconnected"
    if "input/output error" in low or "error during demuxing" in low:
        return "other"
    return ""


@dataclass
class ProbeResult:
    mode_key: str
    ok: bool
    frames: int = 0
    delivered_fps: float = 0.0
    decode_errors: int = 0
    unique_frames: int = 0
    luma_mean: float = -1.0
    luma_stddev: float = -1.0
    negotiated_note: str = ""
    error: str = ""          # access/transport failure | incomplete | no-frames | corrupt | other
    detail: str = ""
    ts: float = 0.0

    @property
    def corrupt_ratio(self) -> float:
        return self.decode_errors / max(self.frames, 1)

    @property
    def looks_like_no_signal(self) -> bool:
        """A frozen, uniform image. Not proof of a disconnected console."""
        return self.ok and self.unique_frames <= 1 and 0 <= self.luma_stddev < 3.0

    def effective_fps(self, nominal: float) -> float:
        if not self.ok:
            return 0.0
        return nominal if self.delivered_fps >= nominal * 0.9 else round(self.delivered_fps, 1)


def probe(path: str, mode: Mode, seconds: float = 2.0) -> ProbeResult:
    """Stream `mode` from the device for `seconds` and measure what really arrives."""
    fmt = ffmpeg_input_format(mode.fourcc)
    res = ProbeResult(mode.key, False, ts=time.time())
    if not fmt:
        res.error, res.detail = "other", f"format {mode.fourcc} unsupported by ffmpeg backend"
        return res
    PATHS.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    thumb = PATHS.runtime / f"probe-{mode.width}x{mode.height}.gray"
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-f", "v4l2", "-input_format", fmt, "-video_size", f"{mode.width}x{mode.height}",
        "-framerate", f"{mode.fps:g}", "-t", f"{seconds:g}", "-i", path,
        "-map", "0:v", "-c:v", "copy", "-f", "framemd5", "pipe:1",
        "-map", "0:v", "-vf", f"scale={THUMB_W}:{THUMB_H},format=gray", "-f", "rawvideo", "-y", str(thumb),
    ]
    log.debug("probe: %s", cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds + 8)
    except subprocess.TimeoutExpired:
        res.error, res.detail = "timeout", "capture produced no data before timeout"
        return res
    err = p.stderr
    res.detail = err.strip()[-400:]
    low = err.lower()
    pts, hashes = [], set()
    for line in p.stdout.splitlines():
        if line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 6:
            pts.append(int(parts[2]))
            hashes.add(parts[5])
    res.frames = len(pts)
    res.unique_frames = len(hashes)
    # one broken packet logs several lines ("No JPEG data" + "Error submitting packet"): count packets once
    res.decode_errors = low.count("error submitting packet") or len(
        re.findall(r"no jpeg data|corrupt|invalid data|overread|error while decoding", low))
    m = re.search(r"changed the time per frame from (\d+/\d+) to (\d+/\d+)", err)
    if m:
        res.negotiated_note = f"driver changed frame interval {m.group(1)} -> {m.group(2)}"
    duration = (pts[-1] - pts[0]) / 1e6 if len(pts) >= 2 else 0.0
    if len(pts) >= 3 and duration > 0:
        # v4l2 packets carry microsecond timestamps
        res.delivered_fps = round((len(pts) - 1) / duration, 2)
    failure = capture_failure(err)
    if failure:
        res.error = failure
    elif p.returncode != 0:
        res.error = "other"
    elif res.frames == 0:
        res.error = "no-frames"
    elif res.frames < 3 or duration < seconds * 0.75:
        # A handful of frames before an early EOF cannot establish sustained FPS.
        res.error = "incomplete"
    elif res.corrupt_ratio > CORRUPT_LIMIT:
        res.error = "corrupt"
    else:
        res.ok = True
    try:
        data = thumb.read_bytes()
        frame = data[-THUMB_W * THUMB_H:]
        if len(frame) == THUMB_W * THUMB_H:
            res.luma_mean = round(statistics.fmean(frame), 1)
            res.luma_stddev = round(statistics.pstdev(frame), 2)
    except OSError:
        pass
    finally:
        thumb.unlink(missing_ok=True)
    return res


# --- probe cache ---------------------------------------------------------------

class ModeCache:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or PATHS.modes_cache
        try:
            self.data: dict = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, dev_id: str, mode: Mode) -> ProbeResult | None:
        raw = self.data.get(dev_id, {}).get(mode.key)
        if not raw or time.time() - raw.get("ts", 0) > CACHE_TTL:
            return None
        try:
            result = ProbeResult(**raw)
        except TypeError:
            return None
        # Also reject legacy entries that incorrectly called partial captures "ok".
        if capture_failure(result.detail) or (not result.ok and result.error != "corrupt"):
            return None
        return result

    def put(self, dev_id: str, result: ProbeResult) -> None:
        # transient failures are not properties of the mode; don't remember them
        if capture_failure(result.detail) or (not result.ok and result.error != "corrupt"):
            return
        self.data.setdefault(dev_id, {})[result.mode_key] = asdict(result)

    def drop(self, dev_id: str, mode: Mode | None = None) -> None:
        if mode is None:
            self.data.pop(dev_id, None)
        else:
            self.data.get(dev_id, {}).pop(mode.key, None)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1))


# --- selection -----------------------------------------------------------------

def is_16x9(m: Mode) -> bool:
    return abs(m.width / m.height - 16 / 9) < 0.02


@dataclass
class Selection:
    mode: Mode
    result: ProbeResult
    effective_fps: float
    rejected: list[tuple[Mode, str]]


class ModeError(RuntimeError):
    def __init__(self, msg: str, kind: str = "other", rejected: list | None = None) -> None:
        super().__init__(msg)
        self.kind = kind
        self.rejected = rejected or []


def filter_modes(modes: list[Mode], *, height: int | None = None, width: int | None = None,
                 fps: float | None = None, fourcc: str | None = None) -> list[Mode]:
    out = [m for m in modes if ffmpeg_input_format(m.fourcc)]
    if height:
        out = [m for m in out if m.height == height]
    if width:
        out = [m for m in out if m.width == width]
    if fps:
        out = [m for m in out if abs(m.fps - fps) < 0.5]
    if fourcc:
        fc = {"MJPEG": "MJPG", "YUYV422": "YUYV"}.get(fourcc.upper(), fourcc.upper())
        out = [m for m in out if m.fourcc == fc]
    return out


def rank_key(strategy: str, m: Mode, eff: float):
    raw = 1 if m.fourcc in RAW_FORMATS else 0
    usable = 1 if eff >= 20 else 0
    if strategy == "performance":
        return (usable, is_16x9(m), round(eff), m.width * m.height, raw)
    if strategy == "quality":
        return (usable, is_16x9(m), m.width * m.height, round(eff), raw)
    # default: 1080p30 target -> resolution first, fps capped at 30, prefer genuine 30 over "60"
    return (usable, is_16x9(m), m.width * m.height, min(round(eff), 30), raw, -m.fps)


def select_mode(dev: CaptureDevice, strategy: str, candidates: list[Mode], *, cache: ModeCache | None = None,
                verify_seconds: float = 1.0, max_probes: int = 8, on_probe=None) -> Selection:
    """Lazily verify candidates in ranked order until the best *verified* mode wins."""
    cache = cache or ModeCache()
    dev_id = dev.stable_id
    path = dev.primary.stable_path
    known: dict[str, ProbeResult] = {}
    fresh: set[str] = set()
    rejected: list[tuple[Mode, str]] = []
    probes = 0
    if not candidates:
        raise ModeError("no capture modes match the request", "unsupported")
    for m in candidates:
        r = cache.get(dev_id, m)
        if r:
            known[m.key] = r

    def eff(m: Mode) -> float:
        r = known.get(m.key)
        # Recheck a previously slow mode before demoting it for another whole session.
        # A cached corruption result still avoids retrying known fake modes first.
        return r.effective_fps(m.fps) if r and (m.key in fresh or not r.ok) else m.fps

    pool = list(candidates)
    while pool:
        pool.sort(key=lambda m: rank_key(strategy, m, eff(m)), reverse=True)
        best = pool[0]
        r = known.get(best.key)
        if r is None or best.key not in fresh:
            # cached-good modes still get a short "valid frames" check before launch
            if probes >= max_probes:
                break
            if on_probe:
                on_probe(best)
            r = probe(path, best, seconds=verify_seconds if r else max(verify_seconds, 1.5))
            probes += 1
            fresh.add(best.key)
            known[best.key] = r
            cache.put(dev_id, r)
            if r.error in ("busy", "permission", "bandwidth", "disconnected", "timeout", "incomplete", "other"):
                cache.save()
                raise ModeError(r.detail or r.error, r.error, rejected)
            continue  # re-rank with measured fps
        if r.ok and eff(best) >= 1:
            cache.save()
            return Selection(best, r, eff(best), rejected)
        rejected.append((best, r.error or "failed"))
        pool.pop(0)
    cache.save()
    raise ModeError("no capture mode produced valid frames", "no-frames", rejected)
