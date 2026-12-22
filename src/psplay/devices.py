"""Capture-card discovery via sysfs + V4L2 ioctls (no hardcoded IDs or node numbers)."""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("psplay.devices")

SYS_V4L = Path("/sys/class/video4linux")
DEV_V4L = Path("/dev/v4l")

# --- V4L2 ABI constants (linux/videodev2.h) ---------------------------------
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_ENUM_FMT = 0xC0405602
VIDIOC_ENUM_FRAMESIZES = 0xC02C564A
VIDIOC_ENUM_FRAMEINTERVALS = 0xC034564B
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_META_CAPTURE = 0x00800000
V4L2_CAP_DEVICE_CAPS = 0x80000000
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_FRMSIZE_TYPE_DISCRETE = 1
V4L2_FRMIVAL_TYPE_DISCRETE = 1

PERMISSION_DENIED = "permission denied"

# Vendors that only make capture hardware (positive hint, never required).
CAPTURE_VENDORS = {
    "534d": "MacroSilicon", "345f": "MacroSilicon (MS2130)", "0fd9": "Elgato",
    "07ca": "AVerMedia", "1edb": "Blackmagic", "2935": "Magewell", "1164": "YUAN",
    "2b89": "Pengo/UGREEN", "32ed": "Ezcap", "1b80": "Afatech/Ezcap",
}
CAPTURE_WORDS = ("capture", "hdmi", "cam link", "grabber", "game", "uvc video", "ms2109", "ms2130", "usb3. 0")
WEBCAM_WORDS = ("webcam", "camera", "integrated", "facetime", "user facing", "ir cam", "hd cam")


def fourcc_str(code: int) -> str:
    return struct.pack("<I", code).decode("ascii", "replace").strip()


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("utf-8", "replace").strip()


@dataclass(frozen=True)
class Mode:
    fourcc: str     # e.g. MJPG, YUYV
    width: int
    height: int
    fps: float

    @property
    def label(self) -> str:
        return f"{self.width}x{self.height} @ {self.fps:g} FPS ({format_name(self.fourcc)})"

    @property
    def key(self) -> str:
        return f"{self.fourcc}:{self.width}x{self.height}@{self.fps:g}"


def format_name(fourcc: str) -> str:
    return {"MJPG": "MJPEG"}.get(fourcc, fourcc)


def ffmpeg_input_format(fourcc: str) -> str | None:
    """Map V4L2 fourcc to ffmpeg's v4l2 `input_format` name."""
    return {
        "MJPG": "mjpeg", "JPEG": "mjpeg", "YUYV": "yuyv422", "UYVY": "uyvy422",
        "NV12": "nv12", "YU12": "yuv420p", "H264": "h264", "RGB3": "rgb24", "BGR3": "bgr24",
    }.get(fourcc)


@dataclass
class VideoNode:
    node: str               # /dev/videoN (volatile)
    stable_path: str        # /dev/v4l/by-id/... preferred, else by-path, else node
    driver: str
    card: str
    bus_info: str
    capture: bool
    metadata_only: bool
    modes: list[Mode] = field(default_factory=list)
    error: str | None = None


@dataclass
class UsbInfo:
    sysfs: str
    vid: str
    pid: str
    manufacturer: str
    product: str
    serial: str
    port: str               # e.g. 1-1  (topology path)
    speed_mbps: int
    removable: str          # removable | fixed | unknown
    interface_classes: list[str]


@dataclass
class CaptureDevice:
    """One physical device (USB or otherwise) with one or more V4L2 capture nodes."""

    usb: UsbInfo | None
    nodes: list[VideoNode]
    score: int
    reasons: list[str]

    @property
    def primary(self) -> VideoNode:
        return next((n for n in self.nodes if n.capture), self.nodes[0])

    @property
    def usable(self) -> bool:
        """False when no node could be opened as a capture node (e.g. permission denied)."""
        return any(n.capture for n in self.nodes)

    @property
    def stable_id(self) -> str:
        if self.usb:
            serial = self.usb.serial or "noserial"
            return f"usb:{self.usb.vid}:{self.usb.pid}:{serial}:{self.usb.product}"
        return f"v4l:{self.primary.card}:{self.primary.bus_info}"

    @property
    def location_id(self) -> str:
        return f"{self.stable_id}@{self.usb.port if self.usb else self.primary.bus_info}"

    @property
    def name(self) -> str:
        if self.usb:
            return f"{self.usb.manufacturer} {self.usb.product}".strip()
        return self.primary.card

    @property
    def is_capture_card(self) -> bool:
        return self.score > 0


# --- low-level V4L2 queries ---------------------------------------------------

def query_caps(fd: int) -> tuple[str, str, str, int]:
    buf = bytearray(104)
    fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf)
    driver, card, bus = _cstr(buf[0:16]), _cstr(buf[16:48]), _cstr(buf[48:80])
    _ver, caps, dcaps = struct.unpack_from("<III", buf, 80)
    return driver, card, bus, dcaps if caps & V4L2_CAP_DEVICE_CAPS else caps


def enum_modes(fd: int) -> list[Mode]:
    modes: list[Mode] = []
    fi = 0
    while True:
        buf = bytearray(64)
        struct.pack_into("<II", buf, 0, fi, V4L2_BUF_TYPE_VIDEO_CAPTURE)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FMT, buf)
        except OSError:
            break
        fourcc = fourcc_str(struct.unpack_from("<I", buf, 44)[0])
        fi += 1
        si = 0
        while True:
            sbuf = bytearray(44)
            pixfmt = struct.unpack_from("<I", buf, 44)[0]
            struct.pack_into("<II", sbuf, 0, si, pixfmt)
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, sbuf)
            except OSError:
                break
            si += 1
            stype = struct.unpack_from("<I", sbuf, 8)[0]
            if stype != V4L2_FRMSIZE_TYPE_DISCRETE:
                # stepwise/continuous: offer the common sizes inside the range
                min_w, max_w, _, min_h, max_h, _ = struct.unpack_from("<6I", sbuf, 12)
                sizes = [(w, h) for w, h in ((1920, 1080), (1280, 720)) if min_w <= w <= max_w and min_h <= h <= max_h]
            else:
                sizes = [struct.unpack_from("<II", sbuf, 12)]
            for w, h in sizes:
                ii = 0
                while True:
                    ibuf = bytearray(52)
                    struct.pack_into("<IIII", ibuf, 0, ii, pixfmt, w, h)
                    try:
                        fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, ibuf)
                    except OSError:
                        break
                    ii += 1
                    itype = struct.unpack_from("<I", ibuf, 16)[0]
                    num, den = struct.unpack_from("<II", ibuf, 20)
                    if itype == V4L2_FRMIVAL_TYPE_DISCRETE and num:
                        modes.append(Mode(fourcc, w, h, round(den / num, 3)))
                    else:
                        # stepwise: min interval is first fraction -> max fps
                        if num:
                            modes.append(Mode(fourcc, w, h, round(den / num, 3)))
                        break
            if stype != V4L2_FRMSIZE_TYPE_DISCRETE:
                break
    return modes


def stable_path_for(node: str) -> str:
    target = os.path.realpath(node)
    for sub in ("by-id", "by-path"):
        d = DEV_V4L / sub
        try:
            links = sorted(d.iterdir())
        except OSError:
            continue
        for link in links:
            # by-path has both usb- and usbv2- aliases; prefer the plain one
            if sub == "by-path" and "usbv2" in link.name:
                continue
            if os.path.realpath(link) == target:
                return str(link)
    return node


def probe_node(name: str) -> VideoNode:
    node = f"/dev/{name}"
    vn = VideoNode(node, stable_path_for(node), "", "", "", False, False)
    try:
        fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
    except OSError as exc:
        vn.error = PERMISSION_DENIED if exc.errno in (errno.EACCES, errno.EPERM) else exc.strerror
        # fall back to sysfs name so we can still report it
        try:
            vn.card = (SYS_V4L / name / "name").read_text().strip()
        except OSError:
            pass
        return vn
    try:
        vn.driver, vn.card, vn.bus_info, caps = query_caps(fd)
        vn.capture = bool(caps & V4L2_CAP_VIDEO_CAPTURE)
        vn.metadata_only = bool(caps & V4L2_CAP_META_CAPTURE) and not vn.capture
        if vn.capture:
            vn.modes = enum_modes(fd)
    except OSError as exc:
        vn.error = exc.strerror
    finally:
        os.close(fd)
    return vn


# --- sysfs / USB topology -----------------------------------------------------

def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def usb_device_dir(video_name: str) -> Path | None:
    """Walk up from the V4L2 node to the USB *device* (dir containing idVendor)."""
    try:
        p = (SYS_V4L / video_name / "device").resolve()
    except OSError:
        return None
    for cand in (p, *p.parents):
        if (cand / "idVendor").exists():
            return cand
        if cand == Path("/sys/devices"):
            break
    return None


def usb_info(dev: Path) -> UsbInfo:
    classes = sorted({_read(i / "bInterfaceClass") for i in dev.glob(f"{dev.name}:*") if (i / "bInterfaceClass").exists()})
    return UsbInfo(
        sysfs=str(dev),
        vid=_read(dev / "idVendor"),
        pid=_read(dev / "idProduct"),
        manufacturer=_read(dev / "manufacturer"),
        product=_read(dev / "product"),
        serial=_read(dev / "serial"),
        port=dev.name,
        speed_mbps=int(_read(dev / "speed") or 0),
        removable=_read(dev / "removable") or "unknown",
        interface_classes=classes,
    )


def score_device(usb: UsbInfo | None, nodes: list[VideoNode]) -> tuple[int, list[str]]:
    """Positive = HDMI capture card, <=0 = webcam / unknown."""
    score, why = 0, []
    text = " ".join([n.card for n in nodes] + ([usb.manufacturer, usb.product] if usb else [])).lower()
    if usb and usb.vid in CAPTURE_VENDORS:
        score += 3
        why.append(f"capture vendor {CAPTURE_VENDORS[usb.vid]}")
    if any(w in text for w in CAPTURE_WORDS):
        score += 2
        why.append("capture-like product name")
    if any(w in text for w in WEBCAM_WORDS):
        score -= 3
        why.append("webcam-like product name")
    if usb and usb.removable == "fixed":
        score -= 3
        why.append("built-in (non-removable) USB port")
    if usb and "01" in usb.interface_classes and "0e" in usb.interface_classes:
        score += 1
        why.append("has USB audio + video interfaces")
    modes = [m for n in nodes for m in n.modes]
    if any(m.width >= 1920 and m.height >= 1080 and m.fps >= 30 for m in modes):
        score += 1
        why.append("offers 1080p30+")
    if modes and not any(m.width >= 1280 for m in modes):
        score -= 2
        why.append("no HD modes")
    if any(n.driver and n.driver != "uvcvideo" for n in nodes if n.capture):
        # vivid / loopback / ISP nodes are never a capture card
        if any(n.driver in ("v4l2 loopback", "vivid", "v4l2loopback") for n in nodes):
            score -= 10
            why.append("virtual device")
    return score, why


def discover() -> list[CaptureDevice]:
    """Return all physical video-capture devices, best capture-card first."""
    try:
        names = sorted((p.name for p in SYS_V4L.iterdir() if p.name.startswith("video")),
                       key=lambda n: (len(n), n))   # video2 before video10
    except OSError:
        return []
    groups: dict[str, tuple[UsbInfo | None, list[VideoNode]]] = {}
    for name in names:
        vn = probe_node(name)
        dev = usb_device_dir(name)
        key = str(dev) if dev else (vn.bus_info or name)
        if key not in groups:
            groups[key] = (usb_info(dev) if dev else None, [])
        groups[key][1].append(vn)
        log.debug("node %s card=%r capture=%s meta=%s modes=%d err=%s", vn.node, vn.card, vn.capture, vn.metadata_only, len(vn.modes), vn.error)
    devices = []
    for usb, nodes in groups.values():
        # keep devices we may not open, so the user is told about permissions instead of "no card"
        if not any(n.capture or n.error == PERMISSION_DENIED for n in nodes):
            continue
        score, why = score_device(usb, nodes)
        devices.append(CaptureDevice(usb, nodes, score, why))
    devices.sort(key=lambda d: d.score, reverse=True)
    return devices


def capture_cards() -> list[CaptureDevice]:
    return [d for d in discover() if d.is_capture_card]


def find_again(dev: CaptureDevice) -> CaptureDevice | None:
    """The same physical card as it is attached now; its USB port and /dev/videoN may have changed."""
    same = [d for d in discover() if d.usable and d.stable_id == dev.stable_id]
    # identical cards often have no serial number: prefer the one on the original port
    return next((d for d in same if d.location_id == dev.location_id), same[0] if same else None)


def device_present(dev: CaptureDevice) -> bool:
    """Cheap check (no ioctls) that the same physical card is still attached."""
    if dev.usb:
        p = Path(dev.usb.sysfs)
        return p.exists() and _read(p / "idVendor") == dev.usb.vid and _read(p / "idProduct") == dev.usb.pid and Path(dev.primary.node).exists()
    return Path(dev.primary.node).exists()


def node_holders(node: str) -> list[tuple[int, str]]:
    """Processes (visible to us) that currently have the device open."""
    target = os.path.realpath(node)
    holders = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                if os.path.realpath(f"/proc/{pid}/fd/{fd}") == target:
                    holders.append((int(pid), _read(Path(f"/proc/{pid}/comm"))))
                    break
        except OSError:
            continue
    return holders
