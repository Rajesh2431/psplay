"""ffplay fallback backend (no IPC: only built-in ffplay keys work)."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from psplay import APP_ID
from psplay.audio import _set_pdeathsig
from psplay.devices import Mode, ffmpeg_input_format

log = logging.getLogger("psplay.ffplay")


class FfplayPlayer:
    name = "ffplay"
    ipc = None

    def __init__(self, *, fullscreen: bool, env: dict[str, str], debug: bool, **_ignored) -> None:
        self.fullscreen = fullscreen
        self.env = dict(env, SDL_VIDEODRIVER="wayland", SDL_VIDEO_WAYLAND_WMCLASS=APP_ID)
        self.debug = debug
        self.proc: subprocess.Popen | None = None

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        """ffplay has no idle mode; the process is created in load()."""

    def load(self, path: str, mode: Mode) -> None:
        self.unload()
        cmd = ["ffplay", "-hide_banner", "-loglevel", "warning" if self.debug else "error",
               "-f", "v4l2", "-input_format", ffmpeg_input_format(mode.fourcc) or "mjpeg",
               "-video_size", f"{mode.width}x{mode.height}", "-framerate", f"{mode.fps:g}",
               "-fflags", "nobuffer", "-flags", "low_delay", "-framedrop", "-sync", "ext",
               "-an", "-noborder", "-window_title", "PSPlay", "-infbuf"]
        if self.fullscreen:
            cmd.append("-fs")
        cmd.append(path)
        log.info("starting ffplay: %s", cmd)
        self.proc = subprocess.Popen(cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=None if self.debug else subprocess.DEVNULL, preexec_fn=_set_pdeathsig)

    def unload(self) -> None:
        if self.alive:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def wait_first_frame(self, timeout: float = 8.0) -> float | None:
        return None

    stop = unload

    def pids(self) -> list[int]:
        return [self.proc.pid] if self.alive else []

    def overlay(self, text: str | None, oid: int = 1) -> None:
        pass
