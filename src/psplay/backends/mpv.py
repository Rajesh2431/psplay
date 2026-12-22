"""mpv playback backend: process management + JSON IPC."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
from pathlib import Path

from psplay import APP_ID
from psplay.audio import _set_pdeathsig
from psplay.config import PATHS
from psplay.devices import Mode, ffmpeg_input_format

log = logging.getLogger("psplay.mpv")


def lavf_opts(mode: Mode) -> str:
    return ",".join([
        f"input_format={ffmpeg_input_format(mode.fourcc)}",
        f"video_size={mode.width}x{mode.height}",
        f"framerate={mode.fps:g}",
        "fflags=+nobuffer+discardcorrupt",
        "flags=low_delay",
    ])


class IPC:
    """Tiny synchronous mpv JSON-IPC client with an event queue."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sock: socket.socket | None = None
        self.buf = b""
        self.events: list[dict] = []
        self.req = 0
        self._pending: list[dict] = []

    def connect(self, timeout: float = 10.0, alive=lambda: True) -> bool:
        self.close()
        self.buf, self.events, self._pending = b"", [], []   # nothing from a previous player may leak in
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and alive():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(self.path))
                s.setblocking(False)
                self.sock = s
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _send(self, payload: dict) -> None:
        if not self.sock:
            raise ConnectionError("mpv IPC not connected")
        self.sock.setblocking(True)
        try:
            self.sock.sendall(json.dumps(payload).encode() + b"\n", socket.MSG_NOSIGNAL)
        finally:
            self.sock.setblocking(False)

    def _read(self, wait: float) -> None:
        if not self.sock:
            return
        self.sock.settimeout(wait)
        try:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("mpv IPC closed")
            self.buf += chunk
        except (socket.timeout, BlockingIOError):
            pass
        finally:
            if self.sock:
                self.sock.setblocking(False)
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self._pending.append(msg)

    def command(self, *args, timeout: float = 2.0):
        self.req += 1
        rid = self.req
        self._pending = []
        self._send({"command": list(args), "request_id": rid})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._read(0.05)
            for msg in self._pending:
                if msg.get("request_id") == rid:
                    self.events.extend(m for m in self._pending if "event" in m)
                    if msg.get("error") not in ("success", None):
                        raise RuntimeError(f"mpv: {args[0]}: {msg.get('error')}")
                    return msg.get("data")
            self.events.extend(m for m in self._pending if "event" in m)
            self._pending = []
        raise TimeoutError(f"mpv IPC timeout for {args[0]}")

    def get(self, prop: str, default=None):
        try:
            return self.command("get_property", prop)
        except (RuntimeError, TimeoutError, ConnectionError, OSError):
            return default

    def poll_events(self, wait: float) -> list[dict]:
        self._pending = []
        self._read(wait)
        self.events.extend(m for m in self._pending if "event" in m)
        self._pending = []
        out, self.events = self.events, []
        return out

    def osd(self, text: str, ms: int = 1800) -> None:
        try:
            self.command("show-text", text, ms)
        except (RuntimeError, TimeoutError, ConnectionError, OSError):
            pass


class MpvPlayer:
    name = "mpv"

    def __init__(self, *, fullscreen: bool, monitor: str | None, vulkan_device: str | None,
                 env: dict[str, str], debug: bool, screenshot_dir: Path, hwdec: str = "no") -> None:
        self.fullscreen = fullscreen
        self.monitor = monitor
        self.vulkan_device = vulkan_device
        self.env = env
        self.debug = debug
        self.screenshot_dir = screenshot_dir
        self.hwdec = hwdec
        self.proc: subprocess.Popen | None = None
        self.ipc = IPC(PATHS.mpv_socket)
        self.started_at = 0.0

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def args(self) -> list[str]:
        res = PATHS.resources()
        a = [
            "mpv", "--no-config", f"--include={res / 'mpv.conf'}", f"--input-conf={res / 'input.conf'}",
            f"--input-ipc-server={PATHS.mpv_socket}", f"--wayland-app-id={APP_ID}", "--title=PSPlay",
            "--no-audio", f"--hwdec={self.hwdec}", "--vo=gpu-next",
            # mpv's default hwdec codec list excludes MJPEG; allow it when hwdec is requested
            *(["--hwdec-codecs=all"] if self.hwdec != "no" else []),
            f"--screenshot-directory={self.screenshot_dir}",
            "--fullscreen" if self.fullscreen else "--no-fullscreen",
            # --log-file always logs at debug level (tens of MB per session), so it is only used with
            # --debug; otherwise start() redirects mpv's terminal output to the log.
            *(["--msg-level=all=v", f"--log-file={PATHS.state / 'mpv.log'}"] if self.debug else
              ["--terminal=yes", "--input-terminal=no", "--msg-color=no", "--msg-level=all=v,statusline=no"]),
        ]
        if self.vulkan_device:
            a += ["--gpu-api=vulkan", "--gpu-context=waylandvk", f"--vulkan-device={self.vulkan_device}"]
        if self.monitor:
            a += [f"--fs-screen-name={self.monitor}", f"--screen-name={self.monitor}"]
        if not self.fullscreen:
            a += ["--autofit=70%", "--border=yes"]
        return a

    def start(self) -> None:
        PATHS.mpv_socket.unlink(missing_ok=True)
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        cmd = self.args()
        log.info("starting mpv: %s", cmd)
        # keep the previous output when restarting after a crash
        mode = "ab" if self.started_at else "wb"
        self.started_at = time.monotonic()
        if self.debug:
            self.proc = subprocess.Popen(cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         preexec_fn=_set_pdeathsig)
        else:
            PATHS.state.mkdir(parents=True, exist_ok=True)
            with open(PATHS.state / "mpv.log", mode) as out:
                self.proc = subprocess.Popen(cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT, preexec_fn=_set_pdeathsig)
        if not self.ipc.connect(10, lambda: self.alive):
            raise RuntimeError("mpv did not start (see ~/.local/state/psplay/mpv.log)")

    def load(self, path: str, mode: Mode) -> None:
        self.ipc.command("set_property", "demuxer-lavf-o", lavf_opts(mode))
        self.ipc.command("loadfile", f"av://v4l2:{path}", "replace")

    def unload(self) -> None:
        try:
            self.ipc.command("stop")
        except (RuntimeError, TimeoutError, ConnectionError, OSError):
            pass

    def wait_first_frame(self, timeout: float = 8.0) -> float | None:
        """Seconds until the VO has video params, or None."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout and self.alive:
            # video-out-params is set for the idle window too; require a decoded frame
            vp = self.ipc.get("video-params") or {}
            if vp.get("w") and self.ipc.get("time-pos") is not None:
                return time.monotonic() - t0
            time.sleep(0.05)
        return None

    def stop(self) -> None:
        if self.alive:
            try:
                self.ipc.command("quit", timeout=1)
            except (RuntimeError, TimeoutError, ConnectionError, OSError):
                pass
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        self.ipc.close()
        PATHS.mpv_socket.unlink(missing_ok=True)
        self.proc = None

    def pids(self) -> list[int]:
        return [self.proc.pid] if self.alive else []

    def overlay(self, text: str | None, oid: int = 1) -> None:
        """Persistent top-left ASS overlay (id 1); None removes it."""
        try:
            if text is None:
                self.ipc.command("osd-overlay", oid, "none", "")
            else:
                self.ipc.command("osd-overlay", oid, "ass-events", text)
        except (RuntimeError, TimeoutError, ConnectionError, OSError):
            pass
