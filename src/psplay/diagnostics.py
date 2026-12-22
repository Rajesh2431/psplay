"""--doctor, --benchmark, --list-devices, --list-modes."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from psplay import audio, devices, display, video
from psplay.config import PATHS, Config, Term
from psplay.session import ProcStats, active_session, gpu_busy

DEPS = [  # (command, pacman package, required)
    ("python3", "python", True), ("mpv", "mpv", True), ("ffmpeg", "ffmpeg", True), ("ffplay", "ffmpeg", False),
    ("v4l2-ctl", "v4l-utils", False), ("pw-loopback", "pipewire", True), ("pw-dump", "pipewire", True),
    ("wpctl", "wireplumber", True), ("pactl", "libpulse", False), ("hyprctl", "hyprland", False),
    ("lsusb", "usbutils", False), ("arecord", "alsa-utils", False),
]


def _ver(cmd: list[str]) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        return out.splitlines()[0].strip() if out else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def check_deps(term: Term) -> list[str]:
    missing = []
    for cmd, pkg, req in DEPS:
        if shutil.which(cmd):
            continue
        (term.fail if req else term.warn)(f"Missing {cmd} (package: {pkg})")
        if req:
            missing.append(pkg)
    return missing


def list_devices(term: Term) -> int:
    devs = devices.discover()
    if not devs:
        term.warn("No V4L2 video capture devices found")
        return 1
    for d in devs:
        kind = "capture card" if d.is_capture_card else "camera / not a capture card"
        term.header(f"{d.name}  [{kind}, score {d.score}]")
        if d.usb:
            term.plain(f"  USB {d.usb.vid}:{d.usb.pid}  port {d.usb.port}  {d.usb.speed_mbps} Mb/s  {d.usb.removable}")
        term.plain(f"  id: {d.stable_id}")
        for n in d.nodes:
            role = "video capture" if n.capture else ("metadata (ignored)" if n.metadata_only else "other")
            term.plain(f"  {n.node:12s} {role:20s} {n.stable_path}{'  ERROR: ' + n.error if n.error else ''}")
        for card, cid in audio.alsa_cards_for(d):
            term.plain(f"  audio: ALSA card {card} ({cid})")
        term.plain(f"  why: {', '.join(d.reasons) or '-'}")
    return 0


def list_modes(term: Term) -> int:
    cards = devices.capture_cards()
    if not cards:
        term.warn("No capture card connected")
        return 1
    cache = video.ModeCache()
    for d in cards:
        term.header(f"{d.name} ({d.primary.stable_path})")
        if d.primary.error:
            term.fail(f"Cannot open {d.primary.node}: {d.primary.error} (see 'psplay --doctor')")
        for m in d.primary.modes:
            r = cache.get(d.stable_id, m)
            if r is None:
                note = "advertised (not yet measured)"
            elif r.ok:
                note = f"verified: {r.delivered_fps:.1f} fps delivered"
            else:
                note = f"REJECTED: {r.error} ({r.delivered_fps:.1f} fps, {r.decode_errors} decode errors)"
            mark = "" if devices.ffmpeg_input_format(m.fourcc) else "  (unsupported by backend)"
            term.plain(f"  {devices.format_name(m.fourcc):6s} {m.width:>4}x{m.height:<4} @ {m.fps:>5g} fps  {note}{mark}")
    term.hint("Measured with 'psplay --benchmark' or automatically on launch.")
    return 0


def doctor(term: Term) -> int:
    problems = 0
    term.header("PSPlay doctor")
    term.rule()
    # environment
    term.ok(f"Kernel {os.uname().release}")
    if os.environ.get("WAYLAND_DISPLAY"):
        term.ok(f"Wayland session ({os.environ['WAYLAND_DISPLAY']})")
    else:
        term.fail("Not running inside a Wayland session")
        problems += 1
    if display.hyprland_running():
        term.ok(_ver(["hyprctl", "version"]) or "Hyprland")
    missing = check_deps(term)
    if missing:
        problems += 1
        term.hint(f"Install with: sudo pacman -S --needed {' '.join(sorted(set(missing)))}")
    else:
        term.ok(f"Dependencies present ({_ver(['mpv', '--version']).split(' Copyright')[0]}, {_ver(['ffmpeg', '-version']).split(' Copyright')[0]})")
    # audio server
    info = _ver(["pactl", "info"]) and subprocess.run(["pactl", "info"], capture_output=True, text=True).stdout
    if info and "PipeWire" in info:
        term.ok("PipeWire audio server running (pulse compatibility active)")
    elif shutil.which("pw-cli") and subprocess.run(["pw-cli", "info", "0"], capture_output=True).returncode == 0:
        term.ok("PipeWire running")
    else:
        term.fail("PipeWire is not running - audio cannot be routed")
        problems += 1
    sink = audio.default_sink()
    term.ok(f"Default audio output: {audio.sink_label(sink)}") if sink else term.warn("No default audio output")
    if sink and sink.bluetooth:
        term.warn("Bluetooth output adds latency")
    if sink and audio.default_sink_muted():
        term.warn("Default audio output is muted (PSPlay will be silent until you unmute it)")
    # display
    mon = display.pick_monitor()
    if mon:
        gpu = display.gpu_for_connector(mon.name)
        term.ok(f"Target display {mon.name} {mon.width}x{mon.height}@{mon.refresh:g}Hz on {gpu.vulkan_name if gpu else 'unknown GPU'}")
        if gpu and gpu.driver != "nvidia" and os.environ.get("__NV_PRIME_RENDER_OFFLOAD"):
            term.hint("Global NVIDIA PRIME offload variables are set; PSPlay overrides them for its player only.")
    # session
    st = active_session()
    if st:
        term.info(f"A PSPlay session is running (pid {st['pid']}) - capture tests skipped")
    # capture card
    cards = devices.capture_cards()
    others = [d for d in devices.discover() if not d.is_capture_card]
    for o in others:
        term.ok(f"Ignoring camera: {o.name} ({', '.join(o.reasons)})")
    if not cards:
        term.fail("No HDMI capture card detected")
        term.hint("Plug the card directly into a laptop USB port; check 'lsusb' shows it.")
        return 1
    d = cards[0]
    term.ok(f"Capture card: {d.name} ({d.primary.stable_path})")
    if d.usb:
        if d.usb.speed_mbps < 480:
            term.warn(f"USB link is only {d.usb.speed_mbps} Mb/s (USB 1.x) - frame rate will suffer")
            problems += 1
        else:
            term.ok(f"USB link {d.usb.speed_mbps} Mb/s")
    node = d.primary
    if node.error == devices.PERMISSION_DENIED or not os.access(node.node, os.R_OK | os.W_OK):
        term.fail(f"No permission for {node.node}")
        term.hint("Fix: sudo usermod -aG video $USER (then re-login). Never chmod 777 device nodes.")
        problems += 1
    else:
        term.ok(f"Device access OK ({node.node})")
    holders = [h for h in devices.node_holders(node.node) if not st or h[0] not in (st.get("player_pid"),)]
    if holders and not st:
        term.warn("Card is busy: " + ", ".join(f"{n} (pid {p})" for p, n in holders))
        problems += 1
    src = audio.find_source(d)
    if src and src.node_name:
        term.ok(f"HDMI audio input: {src.description} ({src.rate} Hz, {src.channels} ch)")
    elif src:
        term.warn(f"Card has ALSA audio ({src.description}) but PipeWire does not expose it")
        problems += 1
    else:
        term.warn("Card has no audio endpoint (video-only)")
    if st or holders:
        return 1 if problems else 0
    # live signal check (longer sample: MS2109-class cards send ~2 s of black after stream start)
    mode = next((m for m in node.modes if m.width == 1920 and m.height == 1080 and m.fps == 30 and m.fourcc == "MJPG"), None) \
        or next((m for m in node.modes if devices.ffmpeg_input_format(m.fourcc)), None)
    if mode:
        term.info(f"Sampling {mode.label} for 4 s ...")
        r = video.probe(node.stable_path, mode, seconds=4)
        if not r.ok:
            term.fail(f"Capture failed: {r.error} {r.detail[-160:]}")
            problems += 1
        else:
            term.ok(f"Frames received: {r.frames} ({r.delivered_fps:.1f} fps, {r.decode_errors} decode errors)")
            if r.looks_like_no_signal:
                term.warn("The picture is a static, uniform image - most likely no HDMI signal")
                term.hint("Check: console powered on (not in rest mode), HDMI cable seated in the card's HDMI IN port.")
                term.hint("If the console is on but the picture stays black, disable HDCP on it:")
                term.hint("  PS5: Settings -> System -> HDMI -> Enable HDCP: Off")
                term.hint("  PS4: Settings -> System -> Enable HDCP: unchecked")
                term.hint("Console settings cannot be changed from a USB capture card; this must be done on the console.")
                term.hint("PSPlay never attempts to bypass HDCP.")
            else:
                term.ok(f"Live picture detected (mean luma {r.luma_mean:.0f}, variation {r.luma_stddev:.0f})")
    term.rule()
    if problems:
        term.warn(f"{problems} problem(s) found")
    else:
        term.ok("Everything looks good - run 'psplay'")
    return 1 if problems else 0


def benchmark(term: Term, seconds: float = 10.0) -> int:
    """Software-observable statistics only. Not controller-to-display latency."""
    from psplay.backends.mpv import MpvPlayer
    if active_session():
        term.fail("Stop the running PSPlay session first (psplay --stop)")
        return 1
    cards = devices.capture_cards()
    if not cards:
        term.fail("No capture card connected")
        return 1
    d = cards[0]
    cache = video.ModeCache()
    term.header(f"PSPlay benchmark - {d.name}")
    term.plain("These are software-observable numbers. They do NOT measure controller-to-display latency.")
    term.rule()
    term.header("1. Capture delivery (3 s per mode, 16:9 modes >= 30 fps)")
    for m in [m for m in d.primary.modes if video.is_16x9(m) and m.fps >= 30 and devices.ffmpeg_input_format(m.fourcc)]:
        r = video.probe(d.primary.stable_path, m, seconds=3)
        cache.put(d.stable_id, r)
        status = "OK " if r.ok else "BAD"
        term.plain(f"  {status} {m.label:34s} delivered {r.delivered_fps:5.1f} fps  frames {r.frames:3d}  "
                   f"decode errors {r.decode_errors:3d}  {r.error}")
    cache.save()
    try:
        sel = video.select_mode(d, "default", video.filter_modes(d.primary.modes), cache=cache)
    except video.ModeError as exc:
        term.fail(f"No usable capture mode: {exc}")
        term.hint("Run 'psplay --doctor'.")
        return 1
    term.rule()
    term.header(f"2. Playback in mpv, {sel.mode.label}, {seconds:g} s each (windowed)")
    mon = display.pick_monitor()
    gpu = display.gpu_for_connector(mon.name) if mon else None
    variants = [("software decode", "no", {})]
    if gpu and gpu.driver == "amdgpu":
        variants.append(("VA-API (AMD iGPU)", "vaapi", {"LIBVA_DRIVER_NAME": "radeonsi"}))
    for label, hwdec, extra_env in variants:
        env = dict(display.render_env(gpu), **extra_env)
        p = MpvPlayer(fullscreen=False, monitor=mon.name if mon else None, vulkan_device=gpu.vulkan_name if gpu else None,
                      env=env, debug=False, screenshot_dir=PATHS.cache, hwdec=hwdec)
        t0 = time.monotonic()
        try:
            p.start()
            p.load(d.primary.stable_path, sel.mode)
            first = p.wait_first_frame(10)
            launch_to_frame = time.monotonic() - t0
            stats = ProcStats()
            stats.sample(p.pids())
            time.sleep(seconds)
            cpu, rss = stats.sample(p.pids())
            fps = p.ipc.get("estimated-vf-fps")
            drops = p.ipc.get("frame-drop-count")
            ddrops = p.ipc.get("decoder-frame-drop-count")
            hw = p.ipc.get("hwdec-current")
            gb = gpu_busy(gpu)
        finally:
            p.stop()
        startup = f"{launch_to_frame:.2f} s" if first is not None else "no frame"
        term.plain(f"  {label:20s} player launch -> first decoded frame: {startup}")
        term.plain(f"  {'':20s} fps {fps if fps is None else round(fps, 1)}  dropped {drops}/{ddrops} (vo/dec)  hwdec={hw}  "
                   f"CPU {cpu}%  RSS {rss} MiB  GPU busy {gb if gb is not None else 'n/a'}%")
    term.rule()
    term.plain("CPU % is of one core, averaged over the run. GPU busy is an instantaneous amdgpu sample.")
    return 0
