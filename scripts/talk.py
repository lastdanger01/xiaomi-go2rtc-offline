#!/usr/bin/env python3
"""Push an audio file to a Xiaomi camera speaker through go2rtc backchannel.

How it works
------------
go2rtc exposes a `sendonly` audio media on the Xiaomi producer
(`pkg/xiaomi/miss/backchannel.go`). To feed it you POST a source with
`dst=<stream>`:

    POST /api/streams?dst=xiaomi_cam158&src=ffmpeg:<url>#audio=pcma/8000#input=file

go2rtc then ffmpeg-decodes the file to PCMA and pushes it into the camera's
speaker channel over the same P2P session that carries the video. No cloud
access is involved, so this works offline just like the video stream.

Sample rate caveat
------------------
go2rtc's Xiaomi backchannel hardcodes the frame size to `8000 * 0.040` bytes
(an 8-bit 8 kHz assumption). The camera's own microphone may run at 16 kHz.
go2rtc's ffmpeg producer lists `PCMA/16000` BEFORE `PCMA/8000`, and media
matching takes the first match - so a 16 kHz camera gets 16 kHz content cut
into 8 kHz frames, which plays back at half speed (audibly detuned).

This script therefore forces `pcma/8000` explicitly, which is what the camera
speaker expects regardless of what the microphone uses.

Speaker capability
------------------
`sendonly` is a go2rtc capability declaration, NOT proof that the camera has a
physical speaker. Xiaomi cameras that have no speaker still advertise it.
Only an actual listening test can confirm the speaker exists. Use
`--silence` for that test: it produces no audible sound.

Secrets
-------
Nothing secret is stored in this file; the config file holds only addressing.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG = os.path.expanduser("~/.config/xiaomi-go2rtc-offline/config.json")


def load_camera_set(cfg):
    """Return a list of {"camera": {...}, "instances": [...]}.

    A single camera uses the flat legacy layout:
        {"camera": {...}, "instances": [...]}
    Several cameras use:
        {"cameras": [{"camera": {...}, "instances": [...]}, ...]}
    """
    if cfg.get("cameras"):
        return [
            {"camera": e["camera"], "instances": e.get("instances") or []}
            for e in cfg["cameras"]
        ]
    return [{"camera": cfg["camera"], "instances": cfg.get("instances") or []}]


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def http(method, url, timeout=25):
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return f.status, f.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:120]}"


def make_silence(seconds=3, rate=8000):
    """Build a silent PCMA/8000 wav. Safe for testing: no audible sound."""
    path = os.path.join(tempfile.gettempdir(), "go2rtc_silence.wav")
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"anullsrc=r={rate}:cl=mono",
            "-t", str(seconds),
            "-c:a", "pcm_alaw", "-ar:a", str(rate), "-ac:a", "1",
            path,
        ],
        check=True,
    )
    return path


def push(api, stream, src):
    """Attach an audio source to the camera stream."""
    q = urllib.parse.urlencode({"dst": stream, "src": src})
    return http("POST", f"{api}/api/streams?{q}")


def detach(api, stream):
    """Remove all pushed audio sources from the camera stream."""
    q = urllib.parse.urlencode({"dst": stream, "src": ""})
    return http("POST", f"{api}/api/streams?{q}")


def backchannel_bytes(api, stream):
    """Total bytes go2rtc has pushed into the camera's speaker channel."""
    _, body = http("GET", f"{api}/api/streams")
    try:
        data = json.loads(body)
    except Exception:
        return None
    total = 0
    found = False
    for name, st in (data or {}).items():
        if name != stream:
            continue
        for producer in (st.get("producers") or []):
            for sender in (producer.get("senders") or []):
                total += int(sender.get("bytes_send") or 0)
                found = True
    return total if found else None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("file", nargs="?", help="audio file to play on the camera")
    ap.add_argument("--silence", type=float, metavar="SECONDS",
                    help="push digital silence instead of a file (safe test)")
    ap.add_argument("--instance", help="instance name from the config")
    ap.add_argument("--camera", help="相機的 IP 或 did（多相機時用來指定）")
    ap.add_argument("--audio", default="pcma/8000",
                    help="go2rtc audio codec/rate (default pcma/8000)")
    ap.add_argument("--keep", action="store_true",
                    help="do not detach the source after playback")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 2

    entries = load_camera_set(cfg)

    if args.camera:
        picked = [
            e for e in entries
            if args.camera in (e["camera"].get("ip"), e["camera"].get("did"))
        ]
        if not picked:
            print(f"FAIL: unknown camera {args.camera!r}", file=sys.stderr)
            return 2
        entries = picked
    elif len(entries) > 1:
        print("這個設定有多台相機，請用 --camera 指定其中一台：")
        for e in entries:
            cam = e["camera"]
            print(f"  --camera {cam.get('ip')}   ({cam.get('did')})")
        return 2

    instances = entries[0]["instances"]
    if args.instance:
        instances = [i for i in instances if i.get("name") == args.instance]
        if not instances:
            print(f"FAIL: unknown instance {args.instance!r}", file=sys.stderr)
            return 2
    inst = instances[0]

    api = inst["api"]
    stream = inst["stream"]

    if args.silence:
        path = make_silence(args.silence)
        print(f"pushing {args.silence}s of digital silence (no audible sound)")
    elif args.file:
        path = os.path.abspath(args.file)
        if not os.path.isfile(path):
            print(f"FAIL: no such file: {path}", file=sys.stderr)
            return 2
        print(f"pushing {path}")
    else:
        print("FAIL: give a file or --silence SECONDS", file=sys.stderr)
        return 2

    # The source URL is what go2rtc fetches. A local file path works because
    # go2rtc runs on the same host as ffmpeg in the common setup; for a remote
    # go2rtc, host the file over HTTP and pass its URL here instead.
    src = f"ffmpeg:{path}#audio={args.audio}#input=file"

    before = backchannel_bytes(api, stream)
    status, body = push(api, stream, src)
    print(f"  push   -> {status}")
    if status != 200:
        print(f"  {body}", file=sys.stderr)
        return 1

    # Let the file play out.
    duration = args.silence or 0
    if not duration:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                capture_output=True, text=True, timeout=15,
            )
            duration = float(out.stdout.strip() or 0)
        except Exception:
            duration = 0
    time.sleep(max(duration, 1) + 1.5)

    after = backchannel_bytes(api, stream)
    if before is not None and after is not None:
        delta = after - before
        print(f"  backchannel bytes sent: {delta}")
        if delta <= 0:
            print("  WARNING: no bytes reached the camera speaker channel.",
                  file=sys.stderr)
            print("  The camera may have no speaker, or the model may not "
                  "support the backchannel.", file=sys.stderr)
    else:
        print("  backchannel byte counter not available "
              "(no sender reported for this stream)")

    if not args.keep:
        status, _ = detach(api, stream)
        print(f"  detach -> {status}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
