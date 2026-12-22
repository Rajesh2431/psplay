# PSPlay

Turn a Linux laptop into a low-latency monitor for a PS5, PS4 (or any HDMI source) on a USB HDMI capture card.
Plug the card in and run `psplay`. The default requests **1920x1080 at 30 FPS**, without falling back to 25 FPS or a lower resolution. The capture device, its HDMI audio, the display, the GPU and the audio output are detected automatically. Explicit options such as `--performance` or `--720p` override the default mode.

Built for Arch Linux + Hyprland (Wayland) + PipeWire. Python standard library only. Uses mpv for video and a PSPlay-owned `pw-loopback` for audio. Works fully offline.

## Install / uninstall

```sh
./install.sh            # idempotent; installs to ~/.local only, never edits Hyprland config
psplay --uninstall      # or ~/.local/share/psplay/uninstall.sh [--purge]
```

| What | Where |
|---|---|
| Command | `~/.local/bin/psplay` |
| Program + resources | `~/.local/share/psplay/` |
| Preferences | `~/.config/psplay/config.json` |
| Measured-mode cache | `~/.cache/psplay/modes.json` |
| Logs | `~/.local/state/psplay/psplay.log`, `mpv.log` |
| Lock, state, mpv socket | `$XDG_RUNTIME_DIR/psplay/` |
| Screenshots | `~/Pictures/PSPlay/` |

The installer only changes a shell rc file if `~/.local/bin` is missing from PATH. In that case it backs the file up first and appends one marked line. Uninstall removes only the files listed in the install manifest.

## Commands

| Command | Purpose |
|---|---|
| `psplay` | Fullscreen 1920x1080 at 30 FPS, with automatic device detection |
| `psplay --windowed` | Normal window |
| `psplay --performance` / `--quality` | Prefer frame rate / resolution |
| `psplay --1080p` / `--720p` / `--resolution WxH` / `--fps N` / `--format MJPEG` | Request a mode (only verified modes are used) |
| `psplay --no-audio` | Video only |
| `psplay --wait [SECONDS]` | Wait for the card to be plugged in |
| `psplay --select` | Choose between several capture cards (remembered) |
| `psplay --list-devices` / `--list-modes` | Inspect hardware and measured modes |
| `psplay --doctor` | Diagnose problems with fixes |
| `psplay --benchmark` | Software-observable performance statistics |
| `psplay --status` / `--restart` / `--stop` | Control the running session |
| `psplay --reset` | Forget preferences and measured modes |
| `psplay --debug` | Verbose logging |
| Overrides | `--device`, `--audio-device`, `--monitor`, `--backend mpv\|ffplay`, `--hwdec`, `--audio-latency MS`, `--audio-delay MS` |

## Keys (only while the PSPlay window is focused)

| Key | Action |
|---|---|
| Esc / Q | Quit |
| F (or double-click) | Toggle fullscreen |
| M | Mute / unmute console audio |
| Up / Down | Volume ±5 % (console stream only) |
| Left / Right | Audio delay ∓/± 10 ms |
| I | Performance overlay |
| R | Restart capture pipeline |
| S | Screenshot |
| H | Show controls |

## How it works

- **Detection:** V4L2 ioctls (`QUERYCAP`, `ENUM_FMT/FRAMESIZES/FRAMEINTERVALS`) combined with the sysfs USB topology. Metadata nodes are ignored. Webcams are excluded using vendor, name, built-in-port and interface heuristics. The card is identified by USB vendor/product/serial/product name, not by `/dev/videoN`, and opened through `/dev/v4l/by-id`.
- **Mode negotiation:** candidate modes are ranked by strategy and then *verified by streaming them*. PSPlay measures the delivered frame rate and counts undecodable frames. Modes the card advertises but can't really deliver are rejected, and results are cached. Disconnected, failed, or incomplete probes cannot replace verified results. Previously slow modes are rechecked on the next launch before choosing a lower mode; old cache entries containing USB errors are ignored automatically.
- **Video:** mpv runs with `--no-config`, so your mpv config is never read, plus `--untimed`, no cache and minimal queues. Decode is single-threaded software MJPEG (measured fastest here) and output is `gpu-next` on Vulkan, pinned to the GPU that scans out the chosen monitor. Global NVIDIA PRIME offload variables are removed for the player process only.
- **Audio:** the card's ALSA device is found under the same USB device as the video node, then its PipeWire source is found. A `pw-loopback` is pinned to that source with `dont-fallback`, so it can never pick up the laptop mic. Its output has no target, so it follows your default sink (speakers, headphones, Bluetooth). Volume, mute and delay apply to the PSPlay stream only.
- **Session:** a `flock` lock in `$XDG_RUNTIME_DIR` ensures a single instance and can never go stale. Child processes get `PR_SET_PDEATHSIG`, so they die with PSPlay even on `kill -9`. Shutdown removes only PSPlay's own processes and files. mpv's Wayland idle inhibitor keeps the screen on while the window is visible.
- **Reconnection:** if the USB device vanishes, the pipeline stops and PSPlay waits (default 120 s) for the same card, then resumes even if its USB port or `/dev/videoN` changed. Stalls trigger bounded restarts (max 5 per 2 minutes, with backoff); after that PSPlay keeps retrying at a slower pace, and R retries immediately.
- **Latency guard:** frames stuck in a queue are flushed. If a capture backlog survives flushing, the pipeline is restarted once; if that does not help, PSPlay leaves playback alone for 10 minutes instead of interrupting it again. Measured frame ages are written to `psplay.log`. Black frames alone are never treated as a disconnection.

## Black screen?

1. Check that the console is on (not in rest mode) and connected to the card's **HDMI IN**.
2. Disable HDCP on the console. PS5: **Settings → System → HDMI → Enable HDCP → Off**. PS4: **Settings → System → Enable HDCP → unchecked**. (It must be turned off on the console itself. A USB capture card cannot change console settings, and PSPlay never attempts to bypass HDCP.)
3. Run `psplay --doctor`. It samples 4 s of video and reports whether a live picture is arriving.

MS2109-based cards send about 2 s of black after every stream start; this is normal.

## PS4

PSPlay only sees an HDMI signal, so a PS4, PS4 Slim or PS4 Pro works the same way as a PS5. Disable HDCP as above. If the picture or sound is missing or wrong, set the output to 1080p and the audio format to Linear PCM in the PS4's **Settings → Sound and Screen**. On a PS4 Pro, also turn HDR off. Media apps such as Netflix need HDCP and will not work while it is off.

## Bluetooth headphones

Audio follows the default output. If it stays on the speakers after connecting headphones, run `python3 tools/route_bluetooth.py` from this source tree (needs `pactl`). It makes the headphones the default output, unmutes them and moves the running PSPlay stream there.

## Hyprland keybinding (optional, not installed automatically)

On the machine PSPlay was developed on, Super+Alt+P was already used inside a submap, and the config is the Lua-based format (Hyprland ≥ 0.55). If you want a launcher key, add one yourself in the config of each profile you use, for example:

```lua
hl.bind("SUPER + ALT + P", hl.dsp.exec_cmd("psplay"), { description = "PSPlay" })
```

Running `psplay` while a session is active focuses the existing window instead of starting a second pipeline.

## Tests

```sh
python3 -m unittest discover -s tests -v   # mocked hardware; no capture card needed
```
