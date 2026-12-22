#!/usr/bin/env python3
"""Run in the desktop terminal to route PSPlay to connected Bluetooth audio."""

import json
import subprocess
import sys


def pactl(*args):
    result = subprocess.run(["pactl", *map(str, args)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "pactl failed")
    return result.stdout.strip()


def psplay_streams():
    streams = json.loads(pactl("-f", "json", "list", "sink-inputs"))
    return [s for s in streams if
            s.get("properties", {}).get("application.id") == "psplay" or
            s.get("properties", {}).get("application.name") == "PSPlay" or
            s.get("properties", {}).get("node.group", "").startswith("psplay-audio-")]


def main():
    sinks = json.loads(pactl("-f", "json", "list", "sinks"))
    headphones = [s for s in sinks if s["name"].startswith("bluez_output.")]
    if not headphones:
        raise RuntimeError("No Bluetooth audio output is available. Connect the headphones first.")
    if len(headphones) == 1:
        target = headphones[0]
    else:
        for i, sink in enumerate(headphones, 1):
            print(f"{i}. {sink.get('description', sink['name'])}")
        choice = input("Choose the headphones to use: ").strip()
        if not choice.isdigit() or not 1 <= int(choice) <= len(headphones):
            raise RuntimeError("No valid selection; audio settings were left unchanged.")
        target = headphones[int(choice) - 1]

    streams = psplay_streams()
    pactl("set-default-sink", target["name"])
    pactl("set-sink-mute", target["name"], "0")
    for stream in streams:
        pactl("move-sink-input", stream["index"], target["name"])
        pactl("set-sink-input-mute", stream["index"], "0")

    if pactl("get-default-sink") != target["name"]:
        raise RuntimeError("The default output did not change to the headphones.")
    current = {s["index"]: s for s in psplay_streams()}
    if any(s["index"] not in current or
           str(current[s["index"]]["sink"]) != str(target["index"]) for s in streams):
        raise RuntimeError("Headphones selected, but the PSPlay stream route could not be verified.")
    print(f"Output selected: {target.get('description', target['name'])}")
    print("PSPlay audio routed to headphones." if streams else "Start PSPlay to use the selected output.")
    print("Play audio on the console to check that sound is audible.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, EOFError) as exc:
        print(f"Audio routing failed: {exc}", file=sys.stderr)
        sys.exit(1)
