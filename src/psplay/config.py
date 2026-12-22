"""XDG paths, persistent preferences and terminal output helpers."""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from psplay import APP_ID

log = logging.getLogger("psplay")


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var, "").strip()
    return Path(value) if value and os.path.isabs(value) else Path.home() / default


class Paths:
    """All PSPlay locations, honouring XDG overrides."""

    def __init__(self) -> None:
        self.config = _xdg("XDG_CONFIG_HOME", ".config") / APP_ID
        self.cache = _xdg("XDG_CACHE_HOME", ".cache") / APP_ID
        self.state = _xdg("XDG_STATE_HOME", ".local/state") / APP_ID
        self.data = _xdg("XDG_DATA_HOME", ".local/share") / APP_ID
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if not os.path.isdir(runtime):
            runtime = str(self.cache / "run")
        self.runtime = Path(runtime) / APP_ID

    @property
    def config_file(self) -> Path:
        return self.config / "config.json"

    @property
    def modes_cache(self) -> Path:
        return self.cache / "modes.json"

    @property
    def log_file(self) -> Path:
        return self.state / "psplay.log"

    @property
    def lock_file(self) -> Path:
        return self.runtime / "session.lock"

    @property
    def state_file(self) -> Path:
        return self.runtime / "session.json"

    @property
    def mpv_socket(self) -> Path:
        return self.runtime / "mpv.sock"

    def resources(self) -> Path:
        """Installed resources dir, or the source tree's when running from a checkout."""
        installed = self.data / "resources"
        if installed.is_dir():
            return installed
        return Path(__file__).resolve().parents[2] / "resources"

    def ensure(self) -> None:
        for d in (self.config, self.cache, self.state):
            d.mkdir(parents=True, exist_ok=True)
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)


PATHS = Paths()

CHOICES = {"strategy": ("default", "quality", "performance"), "backend": ("mpv", "ffplay")}
RANGES = {"volume": (0, 150), "audio_delay_ms": (0, 1000), "audio_latency_ms": (1, 1000),
          "reconnect_timeout_s": (1, 86400)}


@dataclass
class Config:
    """User preferences persisted in config.json. All optional."""

    strategy: str = "default"          # default | quality | performance
    preferred_device: str | None = None  # stable hardware id of last verified card
    volume: int = 100                  # loopback stream volume, percent
    muted: bool = False
    audio_delay_ms: int = 0            # extra delay applied to the audio path
    audio_latency_ms: int = 20         # requested PipeWire loopback latency
    reconnect_timeout_s: int = 120     # how long to wait for a vanished card
    backend: str = "mpv"
    fullscreen: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        try:
            raw = json.loads(PATHS.config_file.read_text())
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable config %s: %s", PATHS.config_file, exc)
            return cls()
        if not isinstance(raw, dict):
            log.warning("Ignoring config %s: not a JSON object", PATHS.config_file)
            return cls()
        cfg = cls()
        for k, v in raw.items():
            if k not in cls.__dataclass_fields__:
                continue
            default = getattr(cfg, k)
            valid = v is None or isinstance(v, str) if k == "preferred_device" else type(v) is type(default)
            if k in CHOICES:
                valid = valid and v in CHOICES[k]
            if k in RANGES:
                valid = valid and RANGES[k][0] <= v <= RANGES[k][1]
            if valid:
                setattr(cfg, k, v)
            else:
                log.warning("Ignoring invalid config value %s=%r", k, v)
        return cfg

    def save(self) -> None:
        PATHS.config.mkdir(parents=True, exist_ok=True)
        tmp = PATHS.config_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n")
        tmp.replace(PATHS.config_file)


def setup_logging(debug: bool) -> None:
    PATHS.ensure()
    handlers: list[logging.Handler] = []
    fh = logging.FileHandler(PATHS.log_file)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    fh.setLevel(logging.DEBUG if debug else logging.INFO)
    handlers.append(fh)
    if debug:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("  debug: %(message)s"))
        sh.setLevel(logging.DEBUG)
        handlers.append(sh)
    root = logging.getLogger("psplay")
    root.handlers[:] = handlers
    root.setLevel(logging.DEBUG)
    _trim_log(PATHS.log_file)


def _trim_log(path: Path, limit: int = 2_000_000) -> None:
    try:
        if path.stat().st_size > limit:
            data = path.read_bytes()[-limit // 2:]
            path.write_bytes(data)
    except OSError:
        pass


class Term:
    """Minimal status printer with optional ANSI colour."""

    def __init__(self, color: bool | None = None) -> None:
        if color is None:
            color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
        self.color = color

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def rule(self) -> None:
        print(self._c("2", "─" * 46))

    def header(self, text: str) -> None:
        print(self._c("1", text))

    def ok(self, text: str) -> None:
        print(f"{self._c('32', '[OK]')}   {text}", flush=True)

    def warn(self, text: str) -> None:
        print(f"{self._c('33', '[WARN]')} {text}", flush=True)

    def fail(self, text: str) -> None:
        print(f"{self._c('31', '[FAIL]')} {text}", flush=True)

    def info(self, text: str) -> None:
        print(f"{self._c('36', '[..]')}   {text}", flush=True)

    def hint(self, text: str) -> None:
        print(f"       {self._c('2', text)}", flush=True)

    def plain(self, text: str = "") -> None:
        print(text, flush=True)
