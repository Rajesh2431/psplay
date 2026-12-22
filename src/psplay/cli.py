"""Command-line interface."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import sys
import time

from psplay import __version__, diagnostics
from psplay.config import PATHS, Config, Term, setup_logging
from psplay.session import Options, Session, active_session


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="psplay",
        description="Turn this laptop into a low-latency monitor for a console on a USB HDMI capture card.",
        epilog="With no options PSPlay requests 1920x1080 at 30 FPS without lower-mode fallback. In the window: H shows the controls.",
    )
    g = p.add_argument_group("playback")
    g.add_argument("--windowed", action="store_true", help="launch in a normal window")
    s = g.add_mutually_exclusive_group()
    s.add_argument("--performance", action="store_true", help="prioritise frame rate (e.g. 720p60)")
    s.add_argument("--quality", action="store_true", help="prioritise resolution")
    r = g.add_mutually_exclusive_group()
    r.add_argument("--1080p", dest="p1080", action="store_true", help="request a supported 1080p mode")
    r.add_argument("--720p", dest="p720", action="store_true", help="request a supported 720p mode")
    r.add_argument("--resolution", metavar="WxH", help="request a specific resolution")
    g.add_argument("--fps", type=float, help="request a specific capture frame rate")
    g.add_argument("--format", dest="fourcc", metavar="FMT", help="pixel format: MJPEG, YUYV, NV12 ...")
    g.add_argument("--no-audio", action="store_true", help="video only")
    g.add_argument("--wait", nargs="?", const=-1, type=float, metavar="SECONDS",
                   help="wait for the capture card to be connected (optionally with a timeout)")
    g.add_argument("--select", action="store_true", help="choose between several capture cards")

    o = p.add_argument_group("manual overrides (never needed normally)")
    o.add_argument("--device", metavar="PATH", help="video device (e.g. /dev/v4l/by-id/...)")
    o.add_argument("--audio-device", metavar="NODE", help="PipeWire source node name or id")
    o.add_argument("--monitor", metavar="NAME", help="Hyprland monitor name, e.g. eDP-1")
    o.add_argument("--backend", choices=("mpv", "ffplay"), help="playback backend (default mpv)")
    o.add_argument("--hwdec", default="no", metavar="API", help="mpv hwdec (default: no; software MJPEG decode)")
    o.add_argument("--audio-latency", type=int, metavar="MS", help="requested audio loopback latency")
    o.add_argument("--audio-delay", type=int, metavar="MS", help="extra audio delay (also Left/Right keys)")

    c = p.add_argument_group("commands")
    c.add_argument("--list-devices", action="store_true", help="list detected capture devices")
    c.add_argument("--list-modes", action="store_true", help="list supported capture modes")
    c.add_argument("--doctor", action="store_true", help="diagnose hardware and software issues")
    c.add_argument("--benchmark", action="store_true", help="measure capture/playback statistics")
    c.add_argument("--status", action="store_true", help="show the running session")
    c.add_argument("--restart", action="store_true", help="restart the running session's capture pipeline")
    c.add_argument("--stop", action="store_true", help="stop the running session")
    c.add_argument("--reset", action="store_true", help="reset preferences and measured-mode cache")
    c.add_argument("--uninstall", action="store_true", help="remove PSPlay safely")
    c.add_argument("--debug", action="store_true", help="verbose logging to the terminal")
    c.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    c.add_argument("--version", action="version", version=f"PSPlay {__version__}")
    return p


def cmd_status(term: Term) -> int:
    st = active_session()
    if not st:
        term.plain("No PSPlay session is running.")
        return 1
    up = time.time() - st.get("started", time.time())
    term.header(f"PSPlay session (pid {st['pid']}, up {int(up // 60)}m{int(up % 60):02d}s, state: {st.get('state', '?')})")
    for k, label in (("device", "Capture card"), ("video_path", "Video device"), ("mode", "Mode"),
                     ("delivered_fps", "Measured fps"), ("audio_source", "HDMI audio"), ("audio_output", "Audio output"),
                     ("volume", "Volume %"), ("muted", "Muted"), ("audio_delay_ms", "Audio delay ms"),
                     ("monitor", "Monitor"), ("backend", "Backend"), ("player_pid", "Player pid"), ("loopback_pid", "Audio pid")):
        if st.get(k) is not None:
            term.plain(f"  {label:14s} {st[k]}")
    return 0


def cmd_signal(term: Term, sig: int, verb: str) -> int:
    st = active_session()
    if not st:
        term.plain("No PSPlay session is running.")
        return 1
    os.kill(st["pid"], sig)
    if sig == signal.SIGTERM:
        for _ in range(50):
            if not active_session():
                term.ok("PSPlay stopped")
                return 0
            time.sleep(0.1)
        term.warn("Session did not stop within 5 s")
        return 1
    term.ok(f"Sent {verb} to PSPlay (pid {st['pid']})")
    return 0


def cmd_reset(term: Term) -> int:
    if active_session():
        term.fail("Stop the running session first (psplay --stop)")
        return 1
    for f in (PATHS.config_file, PATHS.modes_cache):
        if f.exists():
            f.unlink()
            term.ok(f"Removed {f}")
    term.ok("Preferences reset")
    return 0


def cmd_uninstall(term: Term) -> int:
    script = PATHS.data / "uninstall.sh"
    if not script.exists():
        term.fail(f"{script} not found (PSPlay is not installed by install.sh?)")
        return 1
    os.execv("/usr/bin/env", ["env", "bash", str(script)])
    return 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    term = Term(False if args.no_color else None)
    setup_logging(args.debug)
    cfg = Config.load()

    if args.status:
        return cmd_status(term)
    if args.stop:
        return cmd_signal(term, signal.SIGTERM, "stop")
    if args.restart:
        return cmd_signal(term, signal.SIGUSR1, "restart")
    if args.reset:
        return cmd_reset(term)
    if args.uninstall:
        return cmd_uninstall(term)
    if args.list_devices:
        return diagnostics.list_devices(term)
    if args.list_modes:
        return diagnostics.list_modes(term)
    if args.doctor:
        return diagnostics.doctor(term)
    if args.benchmark:
        return diagnostics.benchmark(term)

    missing = diagnostics.check_deps(Term(term.color)) if not all(shutil.which(c) for c, _, req in diagnostics.DEPS if req) else []
    if missing:
        term.hint(f"Install with: sudo pacman -S --needed {' '.join(sorted(set(missing)))}")
        return 1

    opts = Options(
        fullscreen=not args.windowed and cfg.fullscreen,
        strategy="performance" if args.performance else "quality" if args.quality else cfg.strategy,
        no_audio=args.no_audio, wait=args.wait is not None,
        wait_timeout=None if args.wait in (None, -1) else args.wait,
        video_device=args.device, audio_device=args.audio_device, monitor=args.monitor,
        backend=args.backend or cfg.backend, audio_latency_ms=args.audio_latency, audio_delay_ms=args.audio_delay,
        hwdec=args.hwdec, debug=args.debug, select=args.select, fps=args.fps, fourcc=args.fourcc,
    )
    if args.p1080:
        opts.height = 1080
    elif args.p720:
        opts.height = 720
    elif args.resolution:
        m = re.fullmatch(r"(\d+)[xX](\d+)", args.resolution)
        if not m:
            term.fail("--resolution must look like 1920x1080")
            return 2
        opts.width, opts.height = int(m.group(1)), int(m.group(2))
    if args.audio_delay is not None:
        cfg.audio_delay_ms = max(0, args.audio_delay)
    return Session(opts, cfg, term).run()


if __name__ == "__main__":
    sys.exit(main())
