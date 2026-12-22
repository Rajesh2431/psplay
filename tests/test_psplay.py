"""Mocked-hardware tests. Run: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# isolate every XDG location before importing psplay
_TMP = tempfile.mkdtemp(prefix="psplay-test-")
for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
    os.environ[var] = os.path.join(_TMP, var.lower())
    os.makedirs(os.environ[var], exist_ok=True)

from psplay import audio, cli, config, devices, display, session, video  # noqa: E402
from psplay.devices import CaptureDevice, Mode, UsbInfo, VideoNode  # noqa: E402

MS2109_MODES = [Mode("MJPG", w, h, f) for (w, h) in ((1920, 1080), (1280, 720), (1600, 1200)) for f in (60, 30)] + [
    Mode("YUYV", 1920, 1080, 5), Mode("YUYV", 640, 480, 30)]


def usb(vid="534d", pid="2109", product="USB3. 0 capture", manu="MACROSILICON", removable="removable", classes=("01", "03", "0e"), port="1-1"):
    return UsbInfo(f"/sys/fake/{port}", vid, pid, manu, product, "", port, 480, removable, list(classes))


def node(card="USB3. 0 capture", modes=None, path="/dev/v4l/by-id/usb-cap-video-index0", n="/dev/video0", capture=True):
    return VideoNode(n, path, "uvcvideo", card, "usb-0000:06:00.3-1", capture, not capture, list(modes or []))


def card_device(**kw):
    nodes = [node(modes=MS2109_MODES), node(capture=False, n="/dev/video1", path="/dev/v4l/by-id/usb-cap-video-index1")]
    u = usb(**kw)
    score, why = devices.score_device(u, nodes)
    return CaptureDevice(u, nodes, score, why)


class DetectionTests(unittest.TestCase):
    def test_capture_card_scores_positive(self):
        d = card_device()
        self.assertTrue(d.is_capture_card, d.reasons)
        self.assertEqual(d.primary.node, "/dev/video0")   # metadata node never chosen

    def test_integrated_webcam_excluded(self):
        u = usb(vid="13d3", pid="56ff", product="Integrated Camera", manu="Azurewave", removable="fixed", classes=("0e",))
        nodes = [node(card="Integrated Camera: Integrated C", modes=[Mode("MJPG", 1280, 720, 30)])]
        score, why = devices.score_device(u, nodes)
        self.assertLessEqual(score, 0, why)

    def test_usb_webcam_with_mic_excluded(self):
        u = usb(vid="046d", pid="085e", product="BRIO 4K Stream Edition", manu="Logitech", classes=("01", "0e"))
        nodes = [node(card="Logitech BRIO webcam", modes=[Mode("MJPG", 1920, 1080, 30)])]
        score, why = devices.score_device(u, nodes)
        self.assertLessEqual(score, 0, why)

    def test_unknown_vendor_capture_card_detected_by_name(self):
        u = usb(vid="1234", pid="5678", product="HDMI Video Capture", manu="Generic", classes=("01", "0e"))
        nodes = [node(card="HDMI Video Capture", modes=[Mode("MJPG", 1920, 1080, 30)])]
        self.assertGreater(devices.score_device(u, nodes)[0], 0)

    def test_stable_id_independent_of_video_number(self):
        a, b = card_device(), card_device()
        b.nodes[0].node = "/dev/video4"
        self.assertEqual(a.stable_id, b.stable_id)

    def test_fourcc_mapping(self):
        self.assertEqual(devices.ffmpeg_input_format("MJPG"), "mjpeg")
        self.assertEqual(devices.ffmpeg_input_format("YUYV"), "yuyv422")
        self.assertIsNone(devices.ffmpeg_input_format("ZZZZ"))


def fake_probe(results):
    """results: mode.key -> (ok, delivered_fps, error)."""
    calls = []

    def _probe(path, mode, seconds=2.0):
        calls.append(mode.key)
        ok, fps, err = results.get(mode.key, (True, mode.fps, ""))
        return video.ProbeResult(mode.key, ok, frames=int(fps * seconds), delivered_fps=fps,
                                 decode_errors=0 if ok else 100, error=err, unique_frames=10, ts=9e12)
    return _probe, calls


MS2109_REALITY = {
    "MJPG:1920x1080@60": (False, 58.0, "corrupt"),
    "MJPG:1600x1200@60": (False, 57.0, "corrupt"),
}


class ModeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.dev = card_device()
        self.cache = video.ModeCache(Path(_TMP) / f"modes-{self._testMethodName}.json")

    def select(self, strategy, reality=MS2109_REALITY, **flt):
        probe, calls = fake_probe(reality)
        with mock.patch.object(video, "probe", probe):
            sel = video.select_mode(self.dev, strategy, video.filter_modes(self.dev.primary.modes, **flt), cache=self.cache)
        return sel, calls

    def test_default_is_1080p30_without_probing_60(self):
        sel, calls = self.select("default")
        self.assertEqual((sel.mode.width, sel.mode.height, sel.mode.fps), (1920, 1080, 30))
        self.assertNotIn("MJPG:1920x1080@60", calls)

    def test_quality_rejects_fake_1080p60(self):
        sel, calls = self.select("quality")
        self.assertEqual(sel.mode.key, "MJPG:1920x1080@30")
        self.assertIn("MJPG:1920x1080@60", calls)

    def test_performance_prefers_genuine_720p60(self):
        sel, _ = self.select("performance")
        self.assertEqual(sel.mode.key, "MJPG:1280x720@60")
        self.assertEqual(sel.effective_fps, 60)

    def test_performance_never_reports_60_when_card_delivers_30(self):
        reality = {k: (True, 30.0, "") for k in ("MJPG:1920x1080@60", "MJPG:1280x720@60", "MJPG:1600x1200@60")}
        sel, _ = self.select("performance", reality)
        self.assertLessEqual(sel.effective_fps, 30)

    def test_720p_request(self):
        sel, _ = self.select("default", height=720)
        self.assertEqual(sel.mode.height, 720)

    def test_fallback_when_1080p30_fails(self):
        reality = dict(MS2109_REALITY, **{"MJPG:1920x1080@30": (False, 0, "no-frames")})
        sel, _ = self.select("default", reality)
        self.assertEqual(sel.mode.height, 720)

    def test_busy_device_raises(self):
        with self.assertRaises(video.ModeError) as cm:
            self.select("default", {"MJPG:1920x1080@30": (False, 0, "busy")})
        self.assertEqual(cm.exception.kind, "busy")

    def test_unsupported_request(self):
        with self.assertRaises(video.ModeError):
            self.select("default", height=2160)

    def test_cache_marks_bad_modes(self):
        self.select("quality")
        self.assertFalse(self.cache.get(self.dev.stable_id, Mode("MJPG", 1920, 1080, 60)).ok)

    def test_no_signal_heuristic(self):
        r = video.ProbeResult("k", True, frames=60, unique_frames=1, luma_stddev=0.5)
        self.assertTrue(r.looks_like_no_signal)
        r.unique_frames = 40
        self.assertFalse(r.looks_like_no_signal)

    def test_old_slow_probe_does_not_permanently_demote_1080p30(self):
        modes = [Mode("MJPG", 1920, 1080, 30), Mode("MJPG", 1920, 1080, 25),
                 Mode("MJPG", 1360, 768, 25)]
        self.cache.put(self.dev.stable_id, video.ProbeResult(
            modes[0].key, True, frames=30, delivered_fps=17.86, ts=time.time()))
        probe, calls = fake_probe({})
        with mock.patch.object(video, "probe", probe):
            sel = video.select_mode(self.dev, "default", modes, cache=self.cache)
        self.assertEqual(sel.mode.key, "MJPG:1920x1080@30")
        self.assertEqual(calls[0], "MJPG:1920x1080@30")

    def test_disconnection_aborts_selection_without_trying_lower_modes(self):
        probe, calls = fake_probe({"MJPG:1920x1080@30": (False, 17.86, "disconnected")})
        with mock.patch.object(video, "probe", probe), self.assertRaises(video.ModeError) as cm:
            video.select_mode(self.dev, "default", self.dev.primary.modes, cache=self.cache)
        self.assertEqual(cm.exception.kind, "disconnected")
        self.assertEqual(calls, ["MJPG:1920x1080@30"])


class ProbeReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.mode = Mode("MJPG", 1920, 1080, 30)

    def run_probe(self, timestamps, stderr="", returncode=0):
        output = "#tb 0: 1/1000000\n" + "\n".join(
            f"0, {pts}, {pts}, 33333, 1000, hash{i}" for i, pts in enumerate(timestamps))
        result = subprocess.CompletedProcess([], returncode, output, stderr)
        with mock.patch.object(video.subprocess, "run", return_value=result):
            return video.probe("/dev/fake-video", self.mode, seconds=1)

    def test_partial_capture_with_usb_disconnect_is_not_successful(self):
        # Replays the saved 1080p30 result: three frames, then the USB card vanished.
        r = self.run_probe([0, 56000, 112000], "ioctl(VIDIOC_DQBUF): No such device")
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "disconnected")

    def test_missing_video_path_is_disconnected_not_unsupported_mode(self):
        r = self.run_probe([], "Cannot open video device /dev/fake-video: No such file or directory", 1)
        self.assertEqual(r.error, "disconnected")

    def test_nonzero_exit_with_valid_frames_is_not_successful(self):
        r = self.run_probe(range(0, 1000000, 33333), "Error during demuxing: Input/output error", 1)
        self.assertFalse(r.ok)

    def test_short_sample_cannot_poison_fps_measurement(self):
        r = self.run_probe([0, 56000, 112000])
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "incomplete")

    def test_complete_30fps_probe_remains_usable(self):
        r = self.run_probe(range(0, 1000000, 33333))
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.delivered_fps, 30, places=1)

    def test_complete_slow_stream_reports_real_fps(self):
        r = self.run_probe(range(0, 1000000, 40000))
        self.assertTrue(r.ok)
        self.assertEqual(r.delivered_fps, 25)

    def test_transient_failures_do_not_replace_verified_mode(self):
        for error in ("disconnected", "incomplete", "no-frames", "bandwidth", "other"):
            with self.subTest(error=error):
                cache = video.ModeCache(Path(_TMP) / "transient-cache.json")
                cache.put("card", video.ProbeResult(self.mode.key, True, delivered_fps=30, ts=time.time()))
                cache.put("card", video.ProbeResult(self.mode.key, False, error=error, ts=time.time()))
                self.assertTrue(cache.get("card", self.mode).ok)

    def test_legacy_disconnect_and_no_frames_cache_entries_are_ignored(self):
        for ok, error, detail in ((True, "", "ioctl(VIDIOC_DQBUF): No such device"),
                                  (False, "no-frames", "No such file or directory")):
            with self.subTest(ok=ok):
                path = Path(_TMP) / "legacy-cache.json"
                path.write_text(json.dumps({"card": {self.mode.key: asdict(video.ProbeResult(
                    self.mode.key, ok, frames=3, delivered_fps=17.86, error=error,
                    detail=detail, ts=time.time()))}}))
                self.assertIsNone(video.ModeCache(path).get("card", self.mode))


def pw_fixture(bt=False):
    sink = "bluez_output.AA_BB.1" if bt else "alsa_output.pci-0000_06_00.6.analog-stereo"
    return [
        {"id": 104, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Audio/Source", "node.name": "alsa_input.pci-0000_06_00.6.analog-stereo",
            "alsa.card": 2, "node.description": "Laptop microphone"}}},
        {"id": 92, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Audio/Source", "node.name": "alsa_input.usb-MACROSILICON-02.analog-stereo",
            "api.alsa.pcm.card": 3, "alsa.card": 3, "node.description": "USB3. 0 capture Analog Stereo"}}},
        {"id": 138, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Audio/Sink", "node.name": sink, "node.description": "Speakers",
            "device.api": "bluez5" if bt else "alsa"}}},
        {"id": 40, "type": "PipeWire:Interface:Metadata", "info": {"props": {"metadata.name": "default"}},
         "metadata": [{"key": "default.audio.sink", "value": {"name": sink}}]},
    ]


class AudioTests(unittest.TestCase):
    def test_matches_card_by_usb_topology_not_laptop_mic(self):
        dev = card_device()
        with mock.patch.object(audio, "alsa_cards_for", return_value=[(3, "MS2109")]):
            src = audio.find_source(dev, dump=pw_fixture())
        self.assertEqual(src.node_name, "alsa_input.usb-MACROSILICON-02.analog-stereo")

    def test_card_without_audio_endpoint(self):
        with mock.patch.object(audio, "alsa_cards_for", return_value=[]):
            self.assertIsNone(audio.find_source(card_device(), dump=pw_fixture()))

    def test_never_falls_back_to_other_source(self):
        # card has ALSA audio but PipeWire hasn't exposed it: must not pick the mic
        with mock.patch.object(audio, "alsa_cards_for", return_value=[(7, "X")]):
            src = audio.find_source(card_device(), dump=pw_fixture())
        self.assertIsNone(src.node_name)

    def test_default_sink_and_bluetooth(self):
        self.assertFalse(audio.default_sink(pw_fixture()).bluetooth)
        self.assertTrue(audio.default_sink(pw_fixture(bt=True)).bluetooth)

    def test_loopback_command_is_pinned_and_unique(self):
        src = audio.AudioSource(3, "MS2109", "alsa_input.usb-X", "cap", 48000, 2)
        lb = audio.Loopback(src, latency_ms=20, delay_ms=30, volume=80, muted=False)
        with mock.patch.object(audio.subprocess, "Popen") as popen, mock.patch.object(lb, "playback_id", return_value=1), \
                mock.patch.object(audio.subprocess, "run"):
            popen.return_value.poll.return_value = None
            lb.start()
        cmd = popen.call_args[0][0]
        self.assertIn(f"psplay-audio-{os.getpid()}", cmd)
        cap = cmd[cmd.index("-i") + 1]
        self.assertIn('target.object = "alsa_input.usb-X"', cap)
        self.assertIn("node.dont-fallback = true", cap)
        self.assertNotIn("target.object", cmd[cmd.index("-o") + 1])  # playback follows the default sink
        self.assertEqual(cmd[cmd.index("-d") + 1], "0.030")

    def test_stale_loopback_detection_ignores_foreign_processes(self):
        # pw-loopback for a dead PSPlay pid -> stale; unrelated loopbacks are never touched
        fake = {"100": [b"pw-loopback", b"-n", b"psplay-audio-999999"], "101": [b"pw-loopback", b"-n", b"my-own-loop"]}
        with mock.patch.object(audio.os, "listdir", return_value=list(fake)), \
                mock.patch.object(audio.os, "stat", return_value=mock.Mock(st_uid=os.getuid())), \
                mock.patch.object(audio.Path, "read_bytes", autospec=True,
                                  side_effect=lambda p: b"\0".join(fake[p.parts[2]]) if p.parts[2] in fake else b""):
            self.assertEqual(audio.stale_loopbacks(), [100])


class SessionTests(unittest.TestCase):
    def test_default_session_only_accepts_1080p30(self):
        dev = card_device()
        dev.primary.modes += [Mode("MJPG", 1920, 1080, 25), Mode("MJPG", 1360, 768, 25)]
        candidates = session.mode_candidates(dev, session.Options())
        self.assertTrue(candidates)
        self.assertEqual({(m.width, m.height, m.fps) for m in candidates}, {(1920, 1080, 30)})

    def test_explicit_modes_override_default_session_target(self):
        dev = card_device()
        for opts, expected in ((session.Options(strategy="performance"), "MJPG:1280x720@60"),
                               (session.Options(height=720), "MJPG:1280x720@30"),
                               (session.Options(width=640, height=480, fourcc="YUYV"), "YUYV:640x480@30")):
            with self.subTest(opts=opts), tempfile.TemporaryDirectory() as tmp:
                probe, _ = fake_probe(MS2109_REALITY)
                with mock.patch.object(video, "probe", probe):
                    sel = video.select_mode(dev, opts.strategy, session.mode_candidates(dev, opts),
                                            cache=video.ModeCache(Path(tmp) / "modes.json"))
                self.assertEqual(sel.mode.key, expected)

    def test_lock_is_exclusive_and_recovers_after_death(self):
        code = ("import sys,time; sys.path.insert(0,%r); from psplay.session import SessionLock; "
                "l=SessionLock(); print(l.acquire(), flush=True); time.sleep(30)") % str(ROOT / "src")
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=os.environ)
        try:
            self.assertEqual(p.stdout.readline().strip(), "True")
            self.assertFalse(session.SessionLock().acquire())
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
        lock = session.SessionLock()   # holder was SIGKILLed: lock must be free (no stale lock)
        self.assertTrue(lock.acquire())
        lock.release()

    def test_active_session_ignores_stale_files(self):
        config.PATHS.runtime.mkdir(parents=True, exist_ok=True)
        config.PATHS.lock_file.write_text("12345")
        config.PATHS.state_file.write_text(json.dumps({"pid": 12345}))
        self.assertIsNone(session.active_session())
        self.assertFalse(config.PATHS.state_file.exists())

    def test_proc_stats_measures_self(self):
        st = session.ProcStats()
        st.sample([os.getpid()])
        sum(i * i for i in range(200000))
        cpu, rss = st.sample([os.getpid()])
        self.assertIsNotNone(cpu)
        self.assertGreater(rss, 1)
        self.assertEqual(st.sample([999999999]), (None, None))


class ConfigTests(unittest.TestCase):
    def test_roundtrip_and_xdg(self):
        self.assertTrue(str(config.PATHS.config).startswith(_TMP))
        c = config.Config(volume=70, audio_delay_ms=40, preferred_device="usb:534d:2109")
        c.save()
        d = config.Config.load()
        self.assertEqual((d.volume, d.audio_delay_ms, d.preferred_device), (70, 40, "usb:534d:2109"))

    def test_corrupt_config_falls_back(self):
        config.PATHS.config.mkdir(parents=True, exist_ok=True)
        config.PATHS.config_file.write_text("{nope")
        self.assertEqual(config.Config.load().volume, 100)

    def test_invalid_values_are_ignored_individually(self):
        config.PATHS.config.mkdir(parents=True, exist_ok=True)
        config.PATHS.config_file.write_text('{"volume": "loud", "backend": "vlc", "audio_delay_ms": 40}')
        c = config.Config.load()
        self.assertEqual((c.volume, c.backend, c.audio_delay_ms), (100, "mpv", 40))
        config.PATHS.config_file.write_text("[]")
        self.assertEqual(config.Config.load().volume, 100)

    def test_term_without_color(self):
        t = config.Term(color=False)
        self.assertEqual(t._c("32", "x"), "x")


class DisplayTests(unittest.TestCase):
    def test_render_env_strips_nvidia_offload_for_igpu(self):
        gpu = display.DisplayGpu("0000:06:00.0", "1002", "1636", "amdgpu", "AMD")
        with mock.patch.dict(os.environ, {"__NV_PRIME_RENDER_OFFLOAD": "1", "__GLX_VENDOR_LIBRARY_NAME": "nvidia", "LIBVA_DRIVER_NAME": "nvidia"}):
            env = display.render_env(gpu)
        self.assertNotIn("__NV_PRIME_RENDER_OFFLOAD", env)
        self.assertEqual(env.get("LIBVA_DRIVER_NAME"), "radeonsi")

    def test_render_env_keeps_vars_for_nvidia_display(self):
        gpu = display.DisplayGpu("0000:01:00.0", "10de", "25a0", "nvidia", "NV")
        with mock.patch.dict(os.environ, {"__NV_PRIME_RENDER_OFFLOAD": "1"}):
            self.assertIn("__NV_PRIME_RENDER_OFFLOAD", display.render_env(gpu))

    def test_pick_monitor_prefers_focused_then_internal(self):
        mons = [display.Monitor("HDMI-A-1", "", 1920, 1080, 60, False, False),
                display.Monitor("eDP-1", "", 1920, 1080, 144, False, True)]
        with mock.patch.object(display, "monitors", return_value=mons):
            self.assertEqual(display.pick_monitor().name, "eDP-1")
            mons[0].focused = True
            self.assertEqual(display.pick_monitor().name, "HDMI-A-1")
            self.assertEqual(display.pick_monitor("eDP-1").name, "eDP-1")


class MpvBackendTests(unittest.TestCase):
    def test_args_isolated_and_low_latency(self):
        from psplay.backends.mpv import MpvPlayer, lavf_opts
        p = MpvPlayer(fullscreen=True, monitor="eDP-1", vulkan_device="AMD Radeon", env={}, debug=False,
                      screenshot_dir=Path(_TMP))
        a = p.args()
        for want in ("--no-config", "--wayland-app-id=psplay", "--fullscreen", "--no-audio", "--hwdec=no",
                     "--vulkan-device=AMD Radeon", "--fs-screen-name=eDP-1"):
            self.assertIn(want, a)
        self.assertNotIn("--hwdec-codecs=all", a)
        o = lavf_opts(Mode("MJPG", 1920, 1080, 30))
        self.assertIn("input_format=mjpeg", o)
        self.assertIn("framerate=30", o)

    def test_resources_valid(self):
        conf = (ROOT / "resources" / "input.conf").read_text()
        for key in ("ESC", "f ", "m ", "UP", "DOWN", "LEFT", "RIGHT", "i ", "r ", "s ", "h ", "q "):
            self.assertIn(key, conf)


class CliTests(unittest.TestCase):
    def test_all_documented_flags_parse(self):
        p = cli.build_parser()
        for flags in (["--windowed"], ["--performance"], ["--quality"], ["--1080p"], ["--720p"], ["--no-audio"],
                      ["--wait"], ["--wait", "30"], ["--list-devices"], ["--list-modes"], ["--doctor"], ["--benchmark"],
                      ["--status"], ["--restart"], ["--stop"], ["--debug"], ["--reset"], ["--uninstall"],
                      ["--device", "/dev/video0"], ["--audio-device", "x"], ["--monitor", "eDP-1"],
                      ["--resolution", "1280x720"], ["--fps", "60"], ["--format", "MJPEG"], ["--backend", "ffplay"],
                      ["--audio-latency", "10"], ["--audio-delay", "40"]):
            p.parse_args(flags)

    def test_conflicting_flags_rejected(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.build_parser().parse_args(["--performance", "--quality"])

    def test_status_without_session(self):
        with mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["--status", "--no-color"]), 1)


class QuitRaceTests(unittest.TestCase):
    """Esc: mpv closes its IPC socket before its process has exited (regression)."""

    def _session(self, proc):
        ipc = mock.Mock()
        ipc.poll_events.side_effect = ConnectionError("mpv IPC closed")
        player = mock.Mock(name="player", ipc=ipc, proc=proc)
        player.name = "mpv"
        type(player).alive = mock.PropertyMock(side_effect=lambda: proc.poll() is None)
        s = session.Session(session.Options(), config.Config(), config.Term(color=False))
        s.player = player
        return s

    def test_ipc_close_then_clean_exit_returns_zero(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
        self.assertEqual(self._session(proc).main_loop(), 0)

    def test_unexpected_error_is_reported_not_raised(self):
        s = session.Session(session.Options(), config.Config(), config.Term(color=False))
        with mock.patch.object(s, "_run", side_effect=ValueError("boom")), mock.patch("sys.stdout"):
            self.assertEqual(s.run(), 1)


class ReconnectTests(unittest.TestCase):
    """Replug, failed-state recovery and restart races."""

    def setUp(self):
        config.PATHS.ensure()
        s = self.s = session.Session(session.Options(no_audio=True), config.Config(), config.Term(color=False))
        self.old, self.new = card_device(port="1-1"), card_device(port="1-2")
        self.new.nodes[0].node = "/dev/video4"
        s.dev = self.old
        s.player = mock.Mock(alive=True)
        s.player.name = "mpv"
        s.player.proc.pid = 1
        s.player.ipc.get.return_value = None
        self.attached = [self.new]
        for p in (mock.patch.object(devices, "discover", lambda: self.attached),
                  mock.patch.object(devices, "device_present", lambda d: d in self.attached),
                  mock.patch.object(session.time, "sleep"), mock.patch("builtins.print"),
                  mock.patch.object(s, "select_mode")):
            p.start()
            self.addCleanup(p.stop)

    def started(self):
        return mock.patch.object(self.s, "start_pipeline", side_effect=lambda: setattr(self.s, "state", "playing"))

    def test_resumes_on_another_port_and_node(self):
        self.s.enter_waiting()
        with self.started() as start:
            self.s.periodic(time.monotonic())
        start.assert_called_once()
        self.assertIs(self.s.dev, self.new)
        self.assertEqual(self.s.state, "playing")

    def test_original_port_preferred_among_identical_cards(self):
        self.attached = [self.new, self.old]
        self.assertIs(devices.find_again(self.old), self.old)

    def test_deadline_survives_failed_reconnects(self):
        self.s.enter_waiting()
        self.s.select_mode.side_effect = session.Fatal("gone", kind="disconnected")
        began = self.s.wait_started
        self.s.periodic(time.monotonic())
        self.assertEqual((self.s.state, self.s.wait_started), ("waiting", began))
        with self.assertRaises(session.Fatal):
            self.s.periodic(began + self.s.cfg.reconnect_timeout_s + 1)

    def test_disconnect_during_restart_waits_instead_of_failing(self):
        self.s.state = "playing"
        self.s.select_mode.side_effect = session.Fatal("gone", kind="disconnected")
        self.s.restart_pipeline("stream error")
        self.assertEqual(self.s.state, "waiting")

    def test_failed_state_retries_and_notices_unplug(self):
        self.s.dev = self.new
        self.s.enter_failed("x")
        with self.started() as start:
            self.s.periodic(self.s.failed_since + 5)
            start.assert_not_called()
            self.s.periodic(self.s.failed_since + 11)
            start.assert_called_once()
        self.s.enter_failed("x")
        self.attached = []
        self.s.periodic(time.monotonic())
        self.assertEqual(self.s.state, "waiting")

    def test_quit_during_restart_is_not_an_error(self):
        self.s.state = "playing"
        with mock.patch.object(self.s, "start_pipeline", side_effect=ConnectionError("closed")):
            self.s.restart_pipeline("manual")
        self.assertEqual(self.s.state, "playing")   # main_loop sees the exited player and returns 0

    def test_restart_limit(self):
        self.s.dev = self.new
        self.s.restart_times = [time.monotonic()] * 5
        with self.started() as start:
            self.s.restart_pipeline("stall")
        start.assert_not_called()
        self.assertEqual(self.s.state, "failed")

    def test_backlog_never_pushes_a_playing_session_into_failed(self):
        self.s.state = "playing"
        self.s.restart_times = [time.monotonic()] * 5
        with mock.patch.object(self.s.guard, "evaluate", return_value="restart"):
            self.s.check_latency()
        self.assertEqual(self.s.state, "playing")

    def test_ffplay_waits_for_the_card_without_a_process(self):
        self.s.player = mock.Mock(alive=False, proc=None, ipc=None)
        self.s.player.name = "ffplay"
        self.s.state = "waiting"
        with mock.patch.object(self.s, "periodic", side_effect=lambda now: setattr(self.s, "stop_requested", True)) as per:
            self.assertEqual(self.s.main_loop(), 0)
        per.assert_called_once()

    def test_audio_failures_reset_and_retry_slowly(self):
        s = self.s
        s.dev, s.state = self.new, "playing"
        s.source = mock.Mock()
        s.loop = mock.Mock(alive=False)
        now = time.monotonic()
        s.last_progress = (now + 1000, None)
        for i in range(8):
            s.periodic(now + i)
        self.assertEqual(s.loop.start.call_count, 6)
        s.periodic(now + 40)
        self.assertEqual(s.loop.start.call_count, 7)
        s.loop.alive = True
        s.periodic(now + 120)
        self.assertEqual(s.loop_failures, 0)


class PermissionTests(unittest.TestCase):
    def test_unopenable_card_is_reported_not_hidden(self):
        vn = VideoNode("/dev/video2", "/dev/video2", "", "USB3. 0 capture", "", False, False, error=devices.PERMISSION_DENIED)
        entry = mock.Mock()
        entry.name = "video2"
        with mock.patch.object(devices, "SYS_V4L") as sysfs, mock.patch.object(devices, "probe_node", return_value=vn), \
                mock.patch.object(devices, "usb_device_dir", return_value=Path("/sys/fake/1-1")), \
                mock.patch.object(devices, "usb_info", return_value=usb()):
            sysfs.iterdir.return_value = [entry]
            cards = devices.capture_cards()
            self.assertIsNone(devices.find_again(cards[0]))   # not usable for reconnecting
        self.assertEqual(cards[0].primary.error, devices.PERMISSION_DENIED)
        s = session.Session(session.Options(), config.Config(), config.Term(color=False))
        with mock.patch.object(session, "choose_device", return_value=cards[0]), mock.patch("builtins.print"), \
                self.assertRaisesRegex(session.Fatal, "Permission denied"):
            s._run()


class LatencyGuardTests(unittest.TestCase):
    """Numbers taken from real MS2109 measurements (1080p30: floor ~40 ms, stuck frame +32 ms)."""

    def feed(self, g, shown_age, newest_age, n=8):
        from psplay import latency
        for i in range(n):
            g.add(1000.0, 1000.0 - shown_age / 1000 - (i % 3) * 0.004, 1000.0 - newest_age / 1000 - (i % 3) * 0.004)

    def guard(self, fps=30):
        from psplay.latency import LatencyGuard
        g = LatencyGuard(fps)
        g.last_action = -1e9
        return g

    def test_healthy_pipeline_is_left_alone(self):
        g = self.guard()
        for _ in range(5):
            self.feed(g, 52, 52)
            self.assertIsNone(g.evaluate())

    def test_stuck_frame_flushed_after_two_checks(self):
        g = self.guard()
        self.feed(g, 84, 52)
        self.assertIsNone(g.evaluate())          # one strike: could be a transient
        self.feed(g, 84, 52)
        self.assertEqual(g.evaluate(), "flush")
        self.assertEqual(g.flushes, 1)

    def test_kernel_backlog_flush_then_restart(self):
        g = self.guard()
        actions = []
        for _ in range(12):
            self.feed(g, 265, 197)
            a = g.evaluate()
            if a:
                actions.append(a)
                g.last_action = -1e9   # skip cooldown for the test
        self.assertEqual(actions[:3], ["flush", "flush", "restart"])

    def test_backlog_restart_that_does_not_help_is_not_repeated(self):
        g = self.guard()
        actions = []
        for _ in range(40):
            self.feed(g, 265, 197)
            a = g.evaluate()
            if a:
                actions.append(a)
                g.last_action = -1e9
        self.assertEqual(actions, ["flush", "flush", "restart", "give-up"] + ["flush"] * (len(actions) - 4))
        # the backlog alone (nothing stuck in mpv) triggers nothing at all any more
        g.samples.clear()
        for _ in range(5):
            self.feed(g, 200, 197)
            self.assertIsNone(g.evaluate())

    def test_60fps_thresholds(self):
        g = self.guard(60)
        self.feed(g, 25, 20); self.assertIsNone(g.evaluate())
        g.samples.clear()   # in real use the 2 s window rolls over
        self.feed(g, 42, 26); g.evaluate(); self.feed(g, 42, 26)
        self.assertEqual(g.evaluate(), "flush")


if __name__ == "__main__":
    unittest.main()
