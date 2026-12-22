"""Playback session: single-instance lock, pipeline lifecycle, controls, reconnection."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from psplay import __version__, audio, devices, display, hotplug, video
from psplay.latency import LatencyGuard
from psplay.config import PATHS, Config, Term
from psplay.devices import CaptureDevice, Mode

log = logging.getLogger("psplay.session")

HELP_LINES = [
    ("Esc / Q", "quit"), ("F", "toggle fullscreen"), ("M", "mute / unmute"), ("Up / Down", "volume"),
    ("Left / Right", "audio delay -/+ 10 ms"), ("I", "performance info"), ("R", "restart capture"),
    ("S", "screenshot (~/Pictures/PSPlay)"), ("H", "this help"),
]
HELP_ASS = "{\\an5\\fs24\\bord3\\3c&H000000&\\1c&HFFFFFF&}{\\b1\\fs30}PSPlay controls{\\b0\\fs24}\\N\\N" + "\\N".join(
    f"{{\\b1}}{k}{{\\b0}}   {v}" for k, v in HELP_LINES)


# --- single instance ------------------------------------------------------------

class SessionLock:
    """flock()-based lock: released by the kernel if PSPlay dies, so it can never go stale."""

    def __init__(self) -> None:
        self.fd: int | None = None

    def acquire(self) -> bool:
        PATHS.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(PATHS.lock_file, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        # 'psplay --status' takes a shared lock for an instant; don't mistake that for a session
        for attempt in range(4):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 3:
                    os.close(fd)
                    return False
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self.fd = fd
        # any state file present now belongs to a dead session
        PATHS.state_file.unlink(missing_ok=True)
        return True

    def release(self) -> None:
        if self.fd is not None:
            PATHS.state_file.unlink(missing_ok=True)
            # the lock file itself stays: unlinking it would let two sessions lock different inodes
            os.close(self.fd)
            self.fd = None


def active_session() -> dict | None:
    """State of a live session owned by this user, verified by lock + /proc, else None."""
    if not PATHS.lock_file.exists():
        return None
    try:
        fd = os.open(PATHS.lock_file, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            # we got the lock -> nobody holds it -> stale leftovers
            PATHS.state_file.unlink(missing_ok=True)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return None
        except BlockingIOError:
            pass
    finally:
        os.close(fd)
    try:
        state = json.loads(PATHS.state_file.read_text())
    except (OSError, ValueError):
        state = {}
    try:
        pid = int(state.get("pid") or PATHS.lock_file.read_text().strip())
    except (OSError, ValueError):
        return None
    if not _owned_psplay(pid):
        return None
    state["pid"] = pid
    return state


def _owned_psplay(pid: int) -> bool:
    try:
        st = os.stat(f"/proc/{pid}")
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return st.st_uid == os.getuid() and b"psplay" in cmd


# --- process statistics -------------------------------------------------------------

class ProcStats:
    def __init__(self) -> None:
        self.prev: dict[int, tuple[float, float]] = {}
        self.tick = os.sysconf("SC_CLK_TCK")

    def sample(self, pids: list[int]) -> tuple[float | None, float | None]:
        """(cpu % of one core, RSS MiB) summed over pids; None when unmeasurable."""
        now = time.monotonic()
        cpu, rss, ok = 0.0, 0.0, False
        for pid in pids:
            try:
                fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                ticks = int(fields[11]) + int(fields[12])
                rss += int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 2**20
            except (OSError, IndexError, ValueError):
                continue
            ok = True
            if pid in self.prev:
                t0, k0 = self.prev[pid]
                if now > t0:
                    cpu += (ticks - k0) / self.tick / (now - t0) * 100
            self.prev[pid] = (now, ticks)
        return (round(cpu, 1) if ok else None, round(rss, 1) if ok else None)


def gpu_busy(gpu: display.DisplayGpu | None) -> int | None:
    if not gpu:
        return None
    try:
        return int(Path(f"/sys/bus/pci/devices/{gpu.pci_slot}/gpu_busy_percent").read_text())
    except (OSError, ValueError):
        return None


# --- options ----------------------------------------------------------------------------

@dataclass
class Options:
    fullscreen: bool = True
    strategy: str = "default"
    height: int | None = None
    width: int | None = None
    fps: float | None = None
    fourcc: str | None = None
    no_audio: bool = False
    wait: bool = False
    wait_timeout: float | None = None
    video_device: str | None = None
    audio_device: str | None = None
    monitor: str | None = None
    backend: str = "mpv"
    audio_latency_ms: int | None = None
    audio_delay_ms: int | None = None
    hwdec: str = "no"
    debug: bool = False
    select: bool = False
    extra: dict = field(default_factory=dict)


class Fatal(Exception):
    def __init__(self, msg: str, hints: list[str] | None = None, code: int = 1, kind: str = "") -> None:
        super().__init__(msg)
        self.kind = kind
        self.hints = hints or []
        self.code = code


# --- device selection ------------------------------------------------------------------

def choose_device(opts: Options, cfg: Config, term: Term) -> CaptureDevice | None:
    if opts.video_device:
        real = os.path.realpath(opts.video_device)
        for d in devices.discover():
            if any(os.path.realpath(n.node) == real for n in d.nodes):
                return d
        raise Fatal(f"video device {opts.video_device} is not a V4L2 capture device")
    cards = devices.capture_cards()
    if not cards:
        return None
    if len(cards) == 1 and not opts.select:
        return cards[0]
    if cfg.preferred_device and not opts.select:
        same = [c for c in cards if c.stable_id == cfg.preferred_device]
        if len(same) == 1:
            return same[0]
    if len(cards) > 1 and (opts.select or cards[0].score == cards[1].score):
        if not (os.isatty(0) and os.isatty(1)):
            term.warn("Several capture cards found; using the highest-ranked one (run 'psplay --select' in a terminal to choose)")
            return cards[0]
        term.plain("Several capture cards are connected:")
        for i, c in enumerate(cards, 1):
            term.plain(f"  {i}) {c.name}  [{c.primary.stable_path}]")
        while True:
            try:
                ans = input(f"Select capture card [1-{len(cards)}]: ").strip()
            except EOFError:
                return cards[0]
            if ans.isdigit() and 1 <= int(ans) <= len(cards):
                return cards[int(ans) - 1]
    return cards[0]


def mode_candidates(dev: CaptureDevice, opts: Options) -> list[Mode]:
    # Plain psplay keeps the requested 1080p30 target even after a reconnect.
    # Explicit strategy/resolution/FPS overrides retain automatic mode selection.
    if opts.strategy == "default" and all(v is None for v in (opts.height, opts.width, opts.fps)):
        return video.filter_modes(dev.primary.modes, height=1080, width=1920, fps=30, fourcc=opts.fourcc)
    return video.filter_modes(dev.primary.modes, height=opts.height, width=opts.width, fps=opts.fps, fourcc=opts.fourcc)


# --- session ------------------------------------------------------------------------------

class Session:
    def __init__(self, opts: Options, cfg: Config, term: Term) -> None:
        self.opts = opts
        self.cfg = cfg
        self.term = term
        self.lock = SessionLock()
        self.dev: CaptureDevice | None = None
        self.sel: video.Selection | None = None
        self.source: audio.AudioSource | None = None
        self.sink: audio.Sink | None = None
        self.loop: audio.Loopback | None = None
        self.monitor: display.Monitor | None = None
        self.gpu: display.DisplayGpu | None = None
        self.player = None
        self.state = "starting"
        self.stop_requested = False
        self.restart_requested = False
        self.overlay_on = False
        self.stats = ProcStats()
        self.restart_times: list[float] = []
        self.last_progress = (time.monotonic(), None)
        self.signal_lost_since: float | None = None
        self.loop_failures = 0
        self.loop_started = 0.0
        self.loop_retry_at = 0.0
        self.crash_times: list[float] = []
        self.wait_started = 0.0
        self.failed_since = 0.0
        self.started_wall = time.time()
        self.help_until = 0.0
        self.guard = LatencyGuard(30.0)

    # -- signals ---------------------------------------------------------------
    def _on_signal(self, signum, _frame) -> None:
        if signum == signal.SIGUSR1:
            self.restart_requested = True
        else:
            self.stop_requested = True

    def install_signals(self) -> None:
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, self._on_signal)
        signal.signal(signal.SIGUSR1, self._on_signal)
        # a closed IPC socket must surface as an exception, never kill the session
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    # -- state file ------------------------------------------------------------
    def write_state(self) -> None:
        mode = self.sel.mode if self.sel else None
        st = {
            "pid": os.getpid(), "version": __version__, "state": self.state, "started": self.started_wall,
            "device": self.dev.name if self.dev else None,
            "device_id": self.dev.stable_id if self.dev else None,
            "video_path": self.dev.primary.stable_path if self.dev else None,
            "video_node": self.dev.primary.node if self.dev else None,
            "mode": mode.label if mode else None,
            "delivered_fps": self.sel.result.delivered_fps if self.sel else None,
            "audio_source": self.source.description if self.source else None,
            "audio_output": audio.sink_label(self.sink) if self.loop else None,
            "audio_delay_ms": self.cfg.audio_delay_ms, "volume": self.cfg.volume, "muted": self.cfg.muted,
            "monitor": self.monitor.name if self.monitor else None,
            "backend": self.player.name if self.player else None,
            "player_pid": self.player.proc.pid if self.player and self.player.alive else None,
            "loopback_pid": self.loop.proc.pid if self.loop and self.loop.alive else None,
        }
        tmp = PATHS.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(PATHS.state_file)

    # -- setup -------------------------------------------------------------------
    def run(self) -> int:
        if not self.lock.acquire():
            st = active_session()
            if display.focus_window():
                self.term.ok("PSPlay is already running - focused its window")
            else:
                self.term.warn(f"PSPlay is already running (pid {st.get('pid') if st else '?'})")
                self.term.hint("Use 'psplay --stop' or 'psplay --restart'.")
            return 0
        self.install_signals()
        try:
            n = audio.cleanup_stale()
            if n:
                log.info("removed %d stale PSPlay loopback(s)", n)
            return self._run()
        except Fatal as exc:
            self.term.fail(str(exc))
            for h in exc.hints:
                self.term.hint(h)
            if not os.isatty(1):
                _notify(str(exc), exc.hints[0] if exc.hints else "")
            return exc.code
        except KeyboardInterrupt:
            return 130
        except Exception:  # noqa: BLE001 - never show a raw traceback; keep it in the log
            log.exception("unexpected error")
            self.term.fail(f"PSPlay hit an unexpected error; details in {PATHS.log_file}")
            return 1
        finally:
            self.shutdown()

    def _run(self) -> int:
        t = self.term
        t.header(f"PSPlay v{__version__}")
        t.rule()
        dev = choose_device(self.opts, self.cfg, t)
        if dev is None:
            if not self.opts.wait and not os.isatty(0):
                raise Fatal("No capture card detected", ["Connect the HDMI capture card, or run 'psplay --wait'."])
            t.info("No capture card detected - waiting for it to be plugged in (Ctrl+C to cancel)")
            def tick(_elapsed: float) -> None:
                if self.stop_requested:
                    raise KeyboardInterrupt
            dev = hotplug.wait_for_card(self.opts.wait_timeout if self.opts.wait else 300, tick=tick)
            if dev is None:
                raise Fatal("No capture card was connected", ["Check the USB cable and run 'psplay --doctor'."])
        self.dev = dev
        t.ok(f"Capture card detected: {dev.name} (USB {dev.usb.vid}:{dev.usb.pid}, {dev.usb.speed_mbps} Mb/s)" if dev.usb else f"Capture card detected: {dev.name}")
        node = dev.primary
        if node.error == devices.PERMISSION_DENIED:
            raise Fatal(f"Permission denied opening {node.node}",
                        ["Your login session should get access automatically (uaccess).",
                         "Otherwise add yourself to the 'video' group: sudo usermod -aG video $USER, then log in again."])
        t.ok(f"Video endpoint: {node.stable_path}")
        if dev.usb and dev.usb.speed_mbps and dev.usb.speed_mbps < 480:
            t.warn(f"Card is connected at {dev.usb.speed_mbps} Mb/s - use a USB 2.0/3.x port directly, not a hub")

        self.select_mode()
        self.setup_display()
        if not self.opts.no_audio:
            self.setup_audio()
        else:
            t.info("Audio disabled (--no-audio)")

        self.cfg.preferred_device = dev.stable_id
        self.cfg.save()

        self.start_player()
        t.rule()
        t.plain("Console display running. Press H in the window for controls, Esc to exit.")
        return self.main_loop()

    def select_mode(self, quiet: bool = False) -> None:
        cands = mode_candidates(self.dev, self.opts)
        if not cands:
            raise Fatal("The requested capture mode is not supported by this card",
                        ["Run 'psplay --list-modes' to see what the card offers.",
                         "'psplay --quality' or 'psplay --performance' picks the best mode that works."])
        probing = (lambda m: self.term.info(f"Verifying {m.label} ...")) if self.opts.debug and not quiet else None
        try:
            self.sel = video.select_mode(self.dev, self.opts.strategy, cands, on_probe=probing)
        except video.ModeError as exc:
            hints = {
                "busy": ["The capture card is in use by another application (OBS, a browser, another player).",
                         *[f"In use by: {name} (pid {pid})" for pid, name in devices.node_holders(self.dev.primary.node)],
                         "PSPlay never closes other applications; quit that one and retry."],
                "permission": ["Add yourself to the 'video' group or check the device ACL (psplay --doctor)."],
                "bandwidth": ["USB bandwidth exhausted: unplug other USB video devices or use another port.",
                              "Try 'psplay --720p'."],
            }.get(exc.kind, ["Reconnect the capture card and run 'psplay --doctor'."])
            raise Fatal(f"Video initialization failed: {exc}", hints, kind=exc.kind) from None
        if quiet:
            return
        m, r = self.sel.mode, self.sel.result
        delivered = f"{r.delivered_fps:.1f}" if r.delivered_fps else "n/a"
        self.term.ok(f"Video mode: {m.width}x{m.height} @ {self.sel.effective_fps:g} FPS (measured {delivered} fps delivered)")
        self.term.ok(f"Pixel format: {devices.format_name(m.fourcc)}")
        for bad, why in self.sel.rejected:
            self.term.hint(f"skipped {bad.label}: {why}")
        known_fake = video.ModeCache().data.get(self.dev.stable_id, {})
        for key, res in known_fake.items():
            if res.get("error") == "corrupt" and self.opts.debug:
                self.term.hint(f"{key} is advertised but delivers corrupt frames on this card")

    def setup_display(self) -> None:
        self.monitor = display.pick_monitor(self.opts.monitor)
        if self.monitor:
            self.gpu = display.gpu_for_connector(self.monitor.name)
            kind = "Internal monitor" if self.monitor.internal else "External monitor"
            self.term.ok(f"Display: {kind} {self.monitor.name} ({self.monitor.width}x{self.monitor.height} @ {self.monitor.refresh:g} Hz)")
            if self.gpu:
                self.term.ok(f"Renderer: Vulkan on {self.gpu.vulkan_name or self.gpu.driver} (drives {self.monitor.name})")
        elif not os.environ.get("WAYLAND_DISPLAY"):
            raise Fatal("No Wayland session found", ["Run psplay from inside your Hyprland session."])
        else:
            self.term.warn("Could not query monitors; mpv will choose the output")

    def setup_audio(self) -> None:
        self.source = audio.find_source(self.dev, self.opts.audio_device)
        if not self.source:
            self.term.warn("No HDMI audio endpoint on this capture card - continuing video-only")
            return
        if not self.source.node_name:
            self.term.warn(f"HDMI audio ({self.source.description}) is not exposed by PipeWire - continuing video-only")
            self.term.hint("Check 'wpctl status'; restarting WirePlumber usually fixes this.")
            self.source = None
            return
        self.term.ok(f"HDMI audio detected: {self.source.description} ({self.source.rate} Hz, {self.source.channels} ch)")
        self.sink = audio.default_sink()
        self.term.ok(f"Audio output: {audio.sink_label(self.sink)} (follows your default output)")
        if self.sink and self.sink.bluetooth:
            self.term.warn("Bluetooth output adds roughly 100-250 ms of audio latency; wired/speakers are best for gaming")
        if audio.default_sink_muted():
            self.term.warn("Your system audio output is muted - unmute it to hear the console (PSPlay leaves it unchanged)")

    # -- pipeline ------------------------------------------------------------------
    def make_player(self):
        env = display.render_env(self.gpu)
        if self.opts.backend == "ffplay":
            from psplay.backends.ffplay import FfplayPlayer
            return FfplayPlayer(fullscreen=self.opts.fullscreen, env=env, debug=self.opts.debug)
        from psplay.backends.mpv import MpvPlayer
        shots = Path(_pictures_dir()) / "PSPlay"
        return MpvPlayer(fullscreen=self.opts.fullscreen, monitor=self.monitor.name if self.monitor else None,
                         vulkan_device=self.gpu.vulkan_name if self.gpu else None, env=env, debug=self.opts.debug,
                         screenshot_dir=shots, hwdec=self.opts.hwdec)

    def start_player(self) -> None:
        self.player = self.make_player()
        try:
            self.player.start()
        except RuntimeError as exc:
            raise Fatal(f"{self.player.name} failed to start: {exc}",
                        ["Run 'psplay --doctor', or try 'psplay --backend ffplay'."]) from None
        try:
            self.start_pipeline(first=True)
        except (RuntimeError, OSError) as exc:
            if not self.player_gone():
                raise Fatal(f"{self.player.name} did not accept the video stream: {exc}",
                            ["See ~/.local/state/psplay/mpv.log"]) from None
            log.info("player closed during startup (%s)", exc)

    def player_gone(self) -> bool:
        """True once the player process has exited (mpv closes its IPC slightly before that)."""
        if self.player.proc is None:
            return True
        try:
            self.player.proc.wait(3)
        except subprocess.TimeoutExpired:
            return False
        return True

    def relaunch_player(self) -> None:
        try:
            self.player.start()
            self.start_pipeline()
        except (RuntimeError, OSError) as exc:
            if self.player.alive and not self.player_gone():
                raise Fatal(f"{self.player.name} could not be restarted: {exc}",
                            ["See ~/.local/state/psplay/mpv.log"]) from None
            log.warning("player went away while restarting: %s", exc)

    def count_crash(self, rc: int) -> None:
        now = time.monotonic()
        self.crash_times = [t for t in self.crash_times if now - t < 600] + [now]
        if len(self.crash_times) > 3:
            raise Fatal(f"{self.player.name} keeps crashing (exit {rc})", ["See ~/.local/state/psplay/mpv.log"])

    def start_pipeline(self, first: bool = False) -> bool:
        self.player.load(self.dev.primary.stable_path, self.sel.mode)
        if first:
            self.term.ok("Low-latency pipeline initialized")
        if self.player.ipc:
            dt = self.player.wait_first_frame()
            if dt is None:
                log.warning("no first frame within timeout")
                if first:
                    self.term.warn("Video window opened, but no frame has arrived yet")
            else:
                log.info("first frame after %.2fs", dt)
        if self.source and not self.opts.no_audio:
            self.loop = self.loop or audio.Loopback(
                self.source, latency_ms=self.opts.audio_latency_ms or self.cfg.audio_latency_ms,
                delay_ms=self.opts.audio_delay_ms if self.opts.audio_delay_ms is not None else self.cfg.audio_delay_ms,
                volume=self.cfg.volume, muted=self.cfg.muted)
            self.loop.source = self.source
            try:
                self.loop.start()
                self.loop_started = time.monotonic()
            except RuntimeError as exc:
                self.term.warn(f"Audio routing failed: {exc}")
                self.osd("Audio routing failed - video only")
        self.state = "playing"
        self.last_progress = (time.monotonic(), None)
        self.guard.reset(self.sel.effective_fps if self.sel else None)
        self.write_state()
        return True

    def stop_pipeline(self) -> None:
        if self.loop:
            self.loop.stop()
        if self.player:
            self.player.unload()

    def osd(self, text: str, ms: int = 1800) -> None:
        if self.player and self.player.ipc and self.player.alive:
            self.player.ipc.osd(text, ms)

    def can_restart(self) -> bool:
        now = time.monotonic()
        self.restart_times = [t for t in self.restart_times if now - t < 120]
        return len(self.restart_times) < 5

    def enter_failed(self, message: str) -> None:
        """Not final: periodic() keeps watching the card and retries by itself."""
        self.state = "failed"
        self.failed_since = time.monotonic()
        self.osd(f"{message} - retrying soon (R: retry now, Esc: quit)", 6000)
        self.write_state()

    def pause(self, seconds: float) -> bool:
        """Sleep, but return False at once if the user quits meanwhile."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop_requested or (self.player.ipc and not self.player.alive):
                return False
            time.sleep(0.1)
        return not self.stop_requested

    def restart_pipeline(self, reason: str) -> None:
        if not self.can_restart():
            self.term.warn(f"Too many restarts ({reason}); retrying later, or press R")
            self.enter_failed("Capture keeps failing")
            return
        delay = min(2 ** len(self.restart_times), 8) if self.restart_times else 0
        self.restart_times.append(time.monotonic())
        log.info("restarting pipeline (%s), backoff %ss", reason, delay)
        self.osd(f"Restarting capture ({reason})...")
        self.stop_pipeline()
        if not self.pause(delay):
            return
        # look the card up first: after a replug the old port and /dev/videoN may be gone for good
        if not self.refresh_device():
            self.enter_waiting()
            return
        try:
            self.select_mode(quiet=True)
            self.start_pipeline()
        except Fatal as exc:
            log.warning("restart failed: %s", exc)
            if exc.kind == "disconnected":
                self.enter_waiting()
            else:
                self.enter_failed("Capture could not be restarted")
        except (RuntimeError, OSError) as exc:
            # usually the user closed the window during the restart; main_loop handles the exit
            log.info("player unavailable during restart: %s", exc)
            if not self.player_gone():
                self.enter_failed("Capture could not be restarted")

    def refresh_device(self) -> bool:
        """Re-resolve the same physical card (its port and /dev/videoN may have changed)."""
        found = devices.find_again(self.dev)
        if not found:
            return False
        self.dev = found
        self.refresh_source()
        return True

    def refresh_source(self) -> None:
        if self.source and not self.opts.no_audio and not self.opts.audio_device:
            new = audio.find_source(self.dev)
            self.source = new if new and new.node_name else self.source

    def enter_waiting(self) -> None:
        self.stop_pipeline()
        if self.state == "waiting":
            return   # still the same outage: keep the original deadline
        self.state = "waiting"
        self.wait_started = time.monotonic()
        self.term.warn("Capture card disconnected - waiting for it to come back")
        self.osd(f"Capture card disconnected - waiting up to {self.cfg.reconnect_timeout_s}s (Esc to quit)", 4000)
        self.write_state()

    # -- controls ---------------------------------------------------------------------
    def handle_command(self, cmd: str, arg: str | None) -> None:
        if cmd == "mute":
            self.cfg.muted = not self.cfg.muted
            if self.loop:
                self.loop.muted = self.cfg.muted
                self.loop.apply_volume()
                self.osd("Muted" if self.cfg.muted else f"Unmuted - volume {self.cfg.volume}%")
            else:
                self.osd("No audio stream")
        elif cmd == "volume":
            self.cfg.volume = max(0, min(150, self.cfg.volume + int(arg or 0)))
            if self.loop:
                self.loop.volume = self.cfg.volume
                if self.cfg.muted and int(arg or 0) > 0:
                    self.cfg.muted = self.loop.muted = False
                self.loop.apply_volume()
            self.osd(f"Volume {self.cfg.volume}%" + (" (muted)" if self.cfg.muted else ""))
        elif cmd == "delay":
            self.cfg.audio_delay_ms = max(0, min(500, self.cfg.audio_delay_ms + int(arg or 0)))
            if self.loop:
                self.loop.set_delay(self.cfg.audio_delay_ms)
            self.osd(f"Audio delay +{self.cfg.audio_delay_ms} ms" + ("  (audio already as early as possible)" if self.cfg.audio_delay_ms == 0 else ""))
        elif cmd == "info":
            self.overlay_on = not self.overlay_on
            if not self.overlay_on:
                self.player.overlay(None)
            else:
                self.update_overlay()
        elif cmd == "restart":
            self.restart_times.clear() if self.state == "failed" else None
            self.restart_pipeline("manual")
        elif cmd == "screenshot":
            try:
                self.player.ipc.command("screenshot", "video")
            except Exception as exc:  # noqa: BLE001 - report any mpv failure on screen
                self.osd(f"Screenshot failed: {exc}")
        elif cmd == "help":
            if self.help_until:
                self.help_until = 0.0
                self.player.overlay(None, 2)
            else:
                self.help_until = time.monotonic() + 6
                self.player.overlay(HELP_ASS, 2)
        self.cfg.save()
        self.write_state()

    def update_overlay(self) -> None:
        if not (self.overlay_on and self.player and self.player.ipc):
            return
        ipc = self.player.ipc
        m = self.sel.mode if self.sel else None
        vf = ipc.get("estimated-vf-fps")
        drops = ipc.get("frame-drop-count")
        ddrops = ipc.get("decoder-frame-drop-count")
        pids = self.player.pids() + ([self.loop.proc.pid] if self.loop and self.loop.alive else [])
        cpu, rss = self.stats.sample(pids)
        gb = gpu_busy(self.gpu)
        lat = self.guard.stats()
        na = "{\\c&H808080&}n/a{\\c&HFFFFFF&}"

        def val(x, fmt="{}"):
            return fmt.format(x) if x is not None else na

        lines = [
            "{\\b1}PSPlay{\\b0}  software-observable stats (not input-to-display latency)",
            f"Capture: {m.width}x{m.height} {devices.format_name(m.fourcc)}  negotiated {self.sel.effective_fps:g} fps" if m else "Capture: none",
            f"Delivered: {val(vf, '{:.1f}')} fps (mpv)   probe: {self.sel.result.delivered_fps:.1f} fps" if self.sel else "",
            f"Dropped: {val(drops)} output / {val(ddrops)} decoder",
            (f"Frame age capture->player: {lat[0]:.0f} ms (USB transfer {lat[1]:.0f} ms)  stale-frame flushes: {self.guard.flushes}"
             if lat else f"Frame age: {na}"),
            f"Backend: {self.player.name}  VO: {val(ipc.get('current-vo'))}  GPU: {self.gpu.vulkan_name if self.gpu and self.gpu.vulkan_name else 'auto'}",
            f"Decoder: {val(ipc.get('video-codec'))}  hwdec: {val(ipc.get('hwdec-current'))}",
            f"Audio: {audio.sink_label(self.sink) if self.loop else 'off'}  {self.source.rate if self.source else '-'} Hz  "
            f"latency req. {self.loop.latency_ms if self.loop else '-'} ms  delay +{self.cfg.audio_delay_ms} ms",
            f"CPU: {val(cpu, '{}%')} (player+audio)   RSS: {val(rss, '{} MiB')}   GPU busy: {val(gb, '{}%')}",
        ]
        self.player.overlay("{\\an7\\fs16\\bord1.5}" + "\\N".join(l for l in lines if l))

    # -- main loop ----------------------------------------------------------------------
    def main_loop(self) -> int:
        last_slow = 0.0
        last_sink = self.sink.name if self.sink else None
        while not self.stop_requested:
            # ffplay has no idle window: while waiting for the card there is no process at all
            idle = self.player.name == "ffplay" and self.player.proc is None and self.state in ("waiting", "failed")
            if not self.player.alive and not idle:
                rc = self.player.proc.returncode if self.player.proc else 0
                if rc in (0, None):
                    log.info("player exited (rc=%s)", rc)
                    return 0
                if self.player.name == "ffplay" and not devices.device_present(self.dev):
                    self.enter_waiting()
                    continue
                self.count_crash(rc)
                self.term.warn(f"{self.player.name} crashed (exit {rc}); restarting")
                self.stop_pipeline()
                self.relaunch_player()
                continue
            try:
                events = self.player.ipc.poll_events(0.25) if self.player.ipc else (time.sleep(0.25) or [])
            except (ConnectionError, OSError) as exc:
                # mpv closes its IPC socket slightly before the process exits (Esc/Q/window close):
                # wait for it, then let the top of the loop handle a normal exit or a crash.
                log.info("player IPC closed (%s); waiting for player to exit", exc)
                try:
                    self.player.proc.wait(3)
                except subprocess.TimeoutExpired:
                    log.warning("player alive without IPC; restarting it")
                    self.count_crash(-1)
                    self.player.stop()
                    self.player.proc = None
                    self.relaunch_player()
                continue
            for ev in events:
                name = ev.get("event")
                if name == "client-message":
                    args = ev.get("args") or []
                    if len(args) >= 2 and args[0] == "psplay":
                        self.handle_command(args[1], args[2] if len(args) > 2 else None)
                elif name == "end-file" and ev.get("reason") == "error" and self.state == "playing":
                    log.warning("playback ended with error: %s", ev.get("file_error"))
                    if devices.device_present(self.dev):
                        self.restart_pipeline("stream error")
                    else:
                        self.enter_waiting()
                elif name == "shutdown":
                    return 0
            if self.restart_requested:
                self.restart_requested = False
                self.restart_times.clear()
                self.restart_pipeline("requested")
            now = time.monotonic()
            self.sample_latency()
            if self.help_until and now > self.help_until:
                self.help_until = 0.0
                self.player.overlay(None, 2)
            if now - last_slow < 1.0:
                continue
            last_slow = now
            self.periodic(now)
            self.check_latency()
            if self.loop and self.sink is not None:
                s = audio.default_sink()
                if s and s.name != last_sink:
                    last_sink = s.name
                    self.sink = s
                    self.osd(f"Audio output: {audio.sink_label(s)}")
                    self.term.info(f"Audio output changed: {audio.sink_label(s)}")
                    if s.bluetooth:
                        self.osd("Bluetooth audio adds noticeable latency", 3000)
                    self.write_state()
            self.update_overlay()
        return 0

    def sample_latency(self) -> None:
        if self.state != "playing" or not (self.player and self.player.ipc):
            return
        ipc = self.player.ipc
        shown = ipc.get("time-pos")
        cache = ipc.get("demuxer-cache-state") or {}
        self.guard.add(time.clock_gettime(time.CLOCK_MONOTONIC), shown, cache.get("cache-end"))

    def check_latency(self) -> None:
        if self.state != "playing" or not (self.player and self.player.ipc):
            return
        st = self.guard.stats()   # before evaluate(), which clears the window when it acts
        ages = f"frame age {st[0]:.0f} ms, transport {st[1]:.0f} ms" if st else "no samples"
        action = self.guard.evaluate()
        if action == "flush":
            log.info("latency guard: stale frames queued; flushing player buffers (flush #%d; %s)",
                     self.guard.flushes, ages)
            try:
                self.player.ipc.command("drop-buffers")
            except (RuntimeError, TimeoutError, ConnectionError, OSError) as exc:
                log.warning("drop-buffers failed: %s", exc)
        elif action == "restart":
            if not self.can_restart():
                return   # late video is better than no video
            log.warning("latency guard: capture backlog persists; restarting pipeline (%s)", ages)
            self.restart_pipeline("capture backlog")
        elif action == "give-up":
            log.warning("latency guard: restarting did not cure the backlog; leaving playback alone for %d min (%s)",
                        self.guard.SUPPRESS_S // 60, ages)

    def periodic(self, now: float) -> None:
        if self.state == "waiting":
            if now - self.wait_started > self.cfg.reconnect_timeout_s:
                self.osd("Capture card did not come back - exiting", 2500)
                time.sleep(2)
                raise Fatal("Capture card was not reconnected in time", ["Run 'psplay' again once it is plugged in."])
            if devices.find_again(self.dev):
                time.sleep(0.8)  # let udev finish symlinks/ACLs
                self.restart_times.clear()
                self.restart_pipeline("reconnected")
                if self.state == "playing":
                    self.term.ok("Capture card reconnected")
            return
        if self.state not in ("playing", "failed"):
            return
        if not devices.device_present(self.dev):
            self.enter_waiting()
            return
        if self.state == "failed":
            pos = self.player.ipc.get("time-pos") if self.player.ipc else None
            if pos is not None and self.last_progress[1] is not None and pos != self.last_progress[1]:
                log.info("frames are flowing again")
                self.state = "playing"
                self.last_progress = (now, pos)
                self.write_state()
            elif now - self.failed_since > 10 and self.can_restart():
                self.restart_pipeline("automatic retry")
            return
        # stall detection: frames stopped although the card is still attached
        if self.player.ipc:
            pos = self.player.ipc.get("time-pos")
            t0, p0 = self.last_progress
            if pos is not None and pos != p0:
                self.last_progress = (now, pos)
            elif now - t0 > 6:
                self.restart_pipeline("no frames for 6 s")
                return
        if self.loop and self.loop.alive:
            if self.loop_failures and now - self.loop_started > 60:
                self.loop_failures = 0
        elif self.loop and self.source and now >= self.loop_retry_at:
            self.loop_failures += 1
            log.warning("audio loopback died; restarting")
            if self.loop_failures == 6:
                self.osd("Audio keeps failing - video continues, retrying every 30 s", 4000)
            if self.loop_failures > 5:
                self.loop_retry_at = now + 30
            self.refresh_source()   # the PipeWire node may have been recreated
            self.loop.source = self.source
            try:
                self.loop.start()
                self.loop_started = now
            except RuntimeError as exc:
                log.warning("loopback restart failed: %s", exc)

    # -- teardown ---------------------------------------------------------------------------
    def shutdown(self) -> None:
        for step in (lambda: self.loop and self.loop.stop(), lambda: self.player and self.player.stop()):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - cleanup must continue
                log.warning("cleanup step failed: %s", exc)
        try:
            self.cfg.save()
        except OSError:
            pass
        self.lock.release()
        log.info("session ended")


def _pictures_dir() -> str:
    try:
        out = subprocess.run(["xdg-user-dir", "PICTURES"], capture_output=True, text=True, timeout=2).stdout.strip()
        if out and out != str(Path.home()):
            return out
    except (OSError, subprocess.TimeoutExpired):
        pass
    return str(Path.home() / "Pictures")


def _notify(summary: str, body: str) -> None:
    """Only used when launched without a terminal (desktop launcher), where errors are otherwise invisible."""
    try:
        subprocess.run(["notify-send", "-a", "PSPlay", "-i", "psplay", f"PSPlay: {summary}", body], timeout=3,
                       capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass
