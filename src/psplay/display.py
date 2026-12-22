"""Monitor selection, display-GPU detection and Hyprland IPC helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from psplay import APP_ID

log = logging.getLogger("psplay.display")


@dataclass
class Monitor:
    name: str
    description: str
    width: int
    height: int
    refresh: float
    focused: bool
    internal: bool


@dataclass
class DisplayGpu:
    pci_slot: str            # 0000:06:00.0
    vendor: str              # 1002
    device: str              # 1636
    driver: str
    vulkan_name: str | None  # mpv --vulkan-device value


def hyprland_running() -> bool:
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")) and shutil.which("hyprctl") is not None


def _hyprctl_json(*args: str):
    try:
        out = subprocess.run(["hyprctl", "-j", *args], capture_output=True, text=True, timeout=3).stdout
        return json.loads(out)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def monitors() -> list[Monitor]:
    data = _hyprctl_json("monitors") if hyprland_running() else None
    mons = []
    for m in data or []:
        if m.get("disabled"):
            continue
        name = m.get("name", "")
        mons.append(Monitor(name, m.get("description", ""), m.get("width", 0), m.get("height", 0),
                            round(float(m.get("refreshRate", 0)), 2), bool(m.get("focused")),
                            name.startswith(("eDP", "LVDS", "DSI"))))
    return mons


def pick_monitor(override: str | None = None) -> Monitor | None:
    mons = monitors()
    if override:
        for m in mons:
            if override in (m.name, m.description):
                return m
        log.warning("monitor %r not found; using automatic choice", override)
    for m in mons:
        if m.focused:
            return m
    for m in mons:
        if m.internal:
            return m
    return mons[0] if mons else None


def gpu_for_connector(connector: str) -> DisplayGpu | None:
    """Map a DRM connector name (eDP-1, HDMI-A-1...) to the PCI GPU that scans it out."""
    for c in Path("/sys/class/drm").glob(f"card*-{connector}"):
        dev = (c.parent / c.name.split("-", 1)[0] / "device").resolve()
        try:
            vendor = (dev / "vendor").read_text().strip().removeprefix("0x")
            device = (dev / "device").read_text().strip().removeprefix("0x")
            driver = (dev / "driver").resolve().name
        except OSError:
            continue
        return DisplayGpu(dev.name, vendor, device, driver, vulkan_device_for(vendor, device))
    return None


def vulkan_device_for(vendor: str, device: str) -> str | None:
    try:
        out = subprocess.run(["mpv", "--no-config", "--vulkan-device=help"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        m = re.match(r"\s*'(.+)' \(GPU \d+, PCI ID ([0-9a-f]+):([0-9a-f]+)", line)
        if m and m.group(2).lower() == vendor.lower() and m.group(3).lower() == device.lower():
            return m.group(1)
    return None


def render_env(gpu: DisplayGpu | None) -> dict[str, str]:
    """Child environment that renders on the GPU driving the target display.

    Global PRIME-offload variables would otherwise push rendering onto the dGPU and add a
    cross-GPU copy for every frame. Only the child process is affected.
    """
    env = dict(os.environ)
    if gpu and gpu.driver != "nvidia":
        for k in ("__NV_PRIME_RENDER_OFFLOAD", "__NV_PRIME_RENDER_OFFLOAD_PROVIDER", "__GLX_VENDOR_LIBRARY_NAME",
                  "__VK_LAYER_NV_optimus", "DRI_PRIME", "LIBVA_DRIVER_NAME", "VDPAU_DRIVER", "NVD_BACKEND"):
            env.pop(k, None)
        # Only load the display GPU's Vulkan driver, so the dGPU is not initialised (or woken) at all.
        icd = icd_for_driver(gpu.driver)
        if icd and "VK_DRIVER_FILES" not in os.environ and "VK_ICD_FILENAMES" not in os.environ:
            env["VK_DRIVER_FILES"] = icd
        if gpu.driver == "amdgpu":
            env["LIBVA_DRIVER_NAME"] = "radeonsi"   # only used with --hwdec vaapi
    return env


ICD_PATTERNS = {"amdgpu": "radeon_icd", "i915": "intel_icd", "xe": "intel_icd", "radeon": "radeon_icd"}


def icd_for_driver(driver: str) -> str | None:
    pat = ICD_PATTERNS.get(driver)
    if not pat:
        return None
    for d in ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d"):
        for f in sorted(Path(d).glob(f"{pat}*.json")):
            return str(f)
    return None


def find_window() -> dict | None:
    clients = _hyprctl_json("clients") if hyprland_running() else None
    for c in clients or []:
        if c.get("class") == APP_ID or c.get("initialClass") == APP_ID:
            return c
    return None


def focus_window() -> bool:
    c = find_window()
    if not c:
        return False
    return hypr_dispatch(("focuswindow", f"address:{c['address']}"),
                         f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')


def hypr_dispatch(classic: tuple[str, ...], lua: str) -> bool:
    """Run a dispatcher, supporting both classic hyprlang and Lua-config (0.55+) syntax."""
    for args in (["hyprctl", "dispatch", *classic], ["hyprctl", "dispatch", lua]):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if r.returncode == 0 and r.stdout.strip().lower().startswith("ok"):
            return True
    return False
