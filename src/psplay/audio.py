"""HDMI audio discovery (USB-topology matched) and PSPlay-owned PipeWire loopback."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from psplay.devices import CaptureDevice

log = logging.getLogger("psplay.audio")

LOOPBACK_PREFIX = "psplay-audio"


@dataclass
class AudioSource:
    alsa_card: int
    alsa_id: str
    node_name: str | None     # PipeWire source node.name (None -> ALSA fallback)
    description: str
    rate: int
    channels: int


@dataclass
class Sink:
    node_id: int
    name: str
    description: str
    bluetooth: bool


def _set_pdeathsig() -> None:
    """Child dies with PSPlay even on SIGKILL, so no orphaned loopbacks/players."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except OSError:
        pass


def pw_dump() -> list[dict]:
    try:
        out = subprocess.run(["pw-dump", "--no-colors"], capture_output=True, text=True, timeout=5).stdout
        return json.loads(out or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        log.debug("pw-dump failed: %s", exc)
        return []


def _props(obj: dict) -> dict:
    return (obj.get("info") or {}).get("props") or {}


def _node_card(p: dict) -> str | None:
    """ALSA card number of a node (property name differs between Node and Device objects)."""
    for k in ("api.alsa.pcm.card", "alsa.card", "api.alsa.card"):
        if p.get(k) is not None:
            return str(p[k])
    return None


def alsa_cards_for(dev: CaptureDevice) -> list[tuple[int, str]]:
    """ALSA cards that live on the same physical USB device as the video node."""
    if not dev.usb:
        return []
    cards = []
    for snd in Path(dev.usb.sysfs).glob("*:*/sound/card*"):
        try:
            num = int(snd.name[4:])
            cid = (snd / "id").read_text().strip()
        except (ValueError, OSError):
            continue
        cards.append((num, cid))
    return sorted(cards)


def _stream_params(card: int) -> tuple[int, int]:
    """Parse /proc/asound/cardN/stream0 capture rates/channels (defaults 48k stereo)."""
    rate, ch = 48000, 2
    try:
        txt = Path(f"/proc/asound/card{card}/stream0").read_text()
        cap = txt.split("Capture:", 1)[1]
        for line in cap.splitlines():
            line = line.strip()
            if line.startswith("Channels:"):
                ch = int(line.split()[1])
            elif line.startswith("Rates:"):
                vals = [int(x) for x in line.replace(",", " ").replace("-", " ").split()[1:] if x.isdigit()]
                if vals:
                    rate = 48000 if 48000 in vals or (min(vals) <= 48000 <= max(vals)) else max(vals)
    except (OSError, IndexError, ValueError):
        pass
    return rate, ch


def find_source(dev: CaptureDevice, override: str | None = None, dump: list[dict] | None = None) -> AudioSource | None:
    """HDMI audio input of *this* card. Never falls back to another source."""
    dump = dump if dump is not None else pw_dump()
    if override:
        for o in dump:
            p = _props(o)
            if p.get("media.class") == "Audio/Source" and override in (p.get("node.name"), str(o.get("id"))):
                return AudioSource(int(_node_card(p) or -1), "", p["node.name"], p.get("node.description", override), 48000, 2)
        log.warning("audio override %r not found", override)
        return None
    cards = alsa_cards_for(dev)
    if not cards:
        return None
    card, cid = cards[0]
    rate, ch = _stream_params(card)
    nodes = []
    for o in dump:
        p = _props(o)
        if o.get("type") != "PipeWire:Interface:Node" or p.get("media.class") != "Audio/Source":
            continue
        # card number was derived from the video node's USB parent, so this cannot be the laptop mic
        if _node_card(p) == str(card):
            nodes.append(p)
    # second pass: match by USB vid/pid on the card's bus path if card number lookup failed
    if not nodes and dev.usb:
        for o in dump:
            p = _props(o)
            if p.get("media.class") == "Audio/Source" and str(p.get("device.vendor.id", "")).lower() == f"0x{dev.usb.vid}" \
                    and str(p.get("device.product.id", "")).lower() == f"0x{dev.usb.pid}" and _node_card(p) == str(card):
                nodes.append(p)
    if nodes:
        p = nodes[0]
        return AudioSource(card, cid, p["node.name"], p.get("node.description", cid), int(p.get("audio.rate", rate) or rate), ch)
    return AudioSource(card, cid, None, f"ALSA hw:{cid}", rate, ch)


def default_sink(dump: list[dict] | None = None) -> Sink | None:
    dump = dump if dump is not None else pw_dump()
    name = None
    for o in dump:
        if o.get("type") == "PipeWire:Interface:Metadata" and _props(o).get("metadata.name") == "default":
            for entry in o.get("metadata") or []:
                if entry.get("key") == "default.audio.sink":
                    val = entry.get("value")
                    name = val.get("name") if isinstance(val, dict) else None
    for o in dump:
        p = _props(o)
        if o.get("type") == "PipeWire:Interface:Node" and p.get("media.class") == "Audio/Sink" and (name is None or p.get("node.name") == name):
            return Sink(o["id"], p.get("node.name", ""), p.get("node.description", p.get("node.name", "")),
                        p.get("device.api") == "bluez5" or str(p.get("node.name", "")).startswith("bluez_"))
    return None


def default_sink_muted() -> bool:
    """True if the system default output is muted (PSPlay only reports this, never changes it)."""
    try:
        out = subprocess.run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "MUTED" in out


def sink_label(s: Sink | None) -> str:
    if not s:
        return "unavailable"
    return s.description + (" (Bluetooth)" if s.bluetooth else "")


class Loopback:
    """A single pw-loopback child owned by this PSPlay process."""

    def __init__(self, source: AudioSource, *, latency_ms: int, delay_ms: int, volume: int, muted: bool) -> None:
        self.source = source
        self.latency_ms = latency_ms
        self.delay_ms = max(0, delay_ms)
        self.volume = volume
        self.muted = muted
        self.proc: subprocess.Popen | None = None
        self.name = f"{LOOPBACK_PREFIX}-{os.getpid()}"
        self.restarts = 0

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.alive:
            return
        src = self.source
        if not src.node_name:
            raise RuntimeError("no PipeWire node for capture audio")
        capture_props = (
            "{ node.description = \"PSPlay capture\" "
            f"target.object = \"{src.node_name}\" node.dont-fallback = true node.dont-reconnect = true "
            "node.dont-move = true stream.dont-remix = true node.passive = false "
            f"audio.rate = {src.rate} }}"
        )
        playback_props = (
            "{ node.description = \"Console (PSPlay)\" media.role = \"Game\" application.name = \"PSPlay\" "
            "application.id = \"psplay\" state.restore-props = false state.restore-target = false }"
        )
        cmd = ["pw-loopback", "-n", self.name, "-g", self.name, "-c", str(src.channels),
               "-l", str(self.latency_ms), "-i", capture_props, "-o", playback_props]
        if self.delay_ms:
            cmd += ["-d", f"{self.delay_ms / 1000:.3f}"]
        log.info("starting loopback: %s", cmd)
        # a file, not a pipe: nobody reads stderr during play, and a full pipe would block the audio
        errfile = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=errfile, preexec_fn=_set_pdeathsig)
            self._wait_ready(errfile)
        except OSError as exc:
            raise RuntimeError(f"cannot run pw-loopback: {exc}") from exc
        finally:
            errfile.close()

    def _wait_ready(self, errfile) -> None:
        # wait until the playback node appears, then apply volume/mute
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not self.alive:
                errfile.seek(0)
                err = errfile.read().decode(errors="replace")
                raise RuntimeError(f"pw-loopback exited: {err.strip()[:300]}")
            if self.playback_id() is not None:
                self.apply_volume()
                return
            time.sleep(0.1)
        log.warning("loopback playback node not visible yet")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(2)
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def _node_ids(self) -> dict[str, int]:
        ids = {}
        for o in pw_dump():
            p = _props(o)
            if o.get("type") != "PipeWire:Interface:Node" or p.get("node.group") != self.name:
                continue
            if self.proc and str(p.get("application.process.id")) not in (str(self.proc.pid), "None"):
                continue
            ids[p.get("media.class", "")] = o["id"]
        return ids

    def playback_id(self) -> int | None:
        return self._node_ids().get("Stream/Output/Audio")

    def apply_volume(self) -> None:
        nid = self.playback_id()
        if nid is None:
            return
        try:
            subprocess.run(["wpctl", "set-volume", str(nid), f"{self.volume / 100:.2f}"], capture_output=True, timeout=3)
            subprocess.run(["wpctl", "set-mute", str(nid), "1" if self.muted else "0"], capture_output=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("could not set stream volume: %s", exc)

    def set_delay(self, delay_ms: int) -> None:
        self.delay_ms = max(0, min(delay_ms, 1000))
        if self.alive:
            self.restart()

    def connected_sink(self) -> str | None:
        """node.name of the sink the playback stream is linked to (follows the default)."""
        dump = pw_dump()
        pid = self.playback_id()
        if pid is None:
            return None
        nodes = {o["id"]: _props(o) for o in dump if o.get("type") == "PipeWire:Interface:Node"}
        for o in dump:
            if o.get("type") == "PipeWire:Interface:Link":
                info = o.get("info") or {}
                if info.get("output-node-id") == pid:
                    return nodes.get(info.get("input-node-id"), {}).get("node.name")
        return None


def stale_loopbacks() -> list[int]:
    """PIDs of our user's pw-loopback processes created by a PSPlay that no longer exists."""
    stale = []
    uid = os.getuid()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if not argv or not argv[0].endswith(b"pw-loopback"):
            continue
        for i, a in enumerate(argv):
            if a == b"-n" and i + 1 < len(argv) and argv[i + 1].startswith(LOOPBACK_PREFIX.encode() + b"-"):
                owner = argv[i + 1].decode().rsplit("-", 1)[-1]
                if owner.isdigit() and not _is_psplay(int(owner)):
                    stale.append(int(pid))
    return stale


def _is_psplay(pid: int) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"psplay" in cmd


def cleanup_stale() -> int:
    n = 0
    for pid in stale_loopbacks():
        try:
            os.kill(pid, signal.SIGTERM)
            n += 1
        except OSError:
            pass
    return n
