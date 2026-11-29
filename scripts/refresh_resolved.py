#!/usr/bin/env python3
"""Keep a Xiaomi camera offline-capable in go2rtc, and publish status to MQTT.

What it does
------------
1. Refreshes go2rtc's **resolved** source for the camera, so the camera keeps
   working when the WAN is down. go2rtc's normal Xiaomi source resolves the P2P
   signature against Xiaomi cloud on every dial, so an uplink failure makes the
   camera unreachable. A resolved source carries the signature inline and never
   touches the cloud.

2. Publishes the result to MQTT with Home Assistant's discovery format, so a
   status sensor appears in Home Assistant on its own - no config edit and no
   Home Assistant restart.

Source order is what makes the offline behaviour work. go2rtc tries a stream's
sources in order and falls through on failure:

    xiaomi://<ip>?client_private=..&sign=..   # resolved: offline capable
    xiaomi://<user>:cn@<ip>?did=..&model=..    # cloud: can mint a fresh signature

The resolved source must stay FIRST. The cloud source is kept as a later
fallback because it can obtain a new signature once the WAN returns.

Two-way audio needs no separate mechanism: the speaker channel rides the same
session and the same shared key, so a refreshed signature keeps talk working
offline too.

Harvesting
----------
A go2rtc instance at log level `debug` logs `xiaomi: dial <resolved url>`
whenever it re-resolves. Whichever resolved most recently wins. An instance at
log level `info` cannot be harvested from - at least one instance needs `debug`.

Secrets
-------
Nothing secret is stored in this file or written to disk. The resolved URL is
harvested from the go2rtc debug log at runtime and pushed straight back into
the running go2rtc instances. The published status never contains the
signature.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG = os.path.expanduser("~/.config/xiaomi-go2rtc-offline/config.json")

# MQTT discovery
DISCOVERY_TOPIC = "homeassistant/sensor/xiaomi_offline_stat/config"
STATE_TOPIC = "homeassistant/sensor/xiaomi_offline_stat/state"
STATUS_TOPIC = "xiaomi-offline/status"

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_ERROR = "error"

# The camera signature is minted by the Xiaomi cloud and lives ~2 to 2.5
# hours. Measured on this camera: a signature minted at 19:01 still worked
# at 20:43 and was dead by 21:33.
SIGNATURE_WARN_MINUTES = 60
SIGNATURE_MAX_MINUTES = 90


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def load_camera_set(cfg):
    """Return a list of {"camera": {...}, "instances": [...]}.

    A single camera uses the flat legacy layout:
        {"camera": {...}, "instances": [...]}
    Several cameras use:
        {"cameras": [{"camera": {...}, "instances": [...]}, ...]}
    Every camera owns its own TUTK/CS2 session, so the cameras never
    compete with each other - only two direct consumers of the SAME
    camera would.
    """
    if cfg.get("cameras"):
        out = []
        for entry in cfg["cameras"]:
            out.append({
                "camera": entry["camera"],
                "instances": entry.get("instances") or [],
            })
        return out
    return [{"camera": cfg["camera"], "instances": cfg.get("instances") or []}]


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    for entry in load_camera_set(cfg):
        cam = entry["camera"]
        for key in ("ip", "did", "model", "user_id"):
            if not cam.get(key):
                raise ValueError(f"config: camera.{key} is required")
        if not entry["instances"]:
            raise ValueError(f"config: camera {cam['ip']} needs at least one instance")
        for inst in entry["instances"]:
            for key in ("name", "api", "stream"):
                if not inst.get(key):
                    raise ValueError(
                        f"config: instance {inst.get('name')!r} missing {key}")
            # "rtsp" is only needed to trigger a direct dial, so only the
            # TUTK/CS2 owner must provide it.
            if inst.get("tutk_owner") and not inst.get("rtsp"):
                raise ValueError(
                    f"config: owner instance {inst.get('name')!r} missing rtsp")
    return cfg


def cloud_source(cam, transport=None):
    """The cloud source: needs the WAN, but can mint a fresh signature."""
    if transport is None:
        transport = cam.get("transport", "tcp")
    return (
        f"xiaomi://{cam['user_id']}:cn@{cam['ip']}"
        f"?did={cam['did']}&model={cam['model']}&transport={transport}"
    )


# --------------------------------------------------------------------------
# tiny http helper
# --------------------------------------------------------------------------
def http(method, url, timeout=25):
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return f.status, f.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:200]
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:120]}"


def current_sources(api, name):
    """Return the source list go2rtc currently has for a stream."""
    status, body = http("GET", f"{api}/api/streams")
    if status != 200:
        return None
    try:
        data = json.loads(body)
    except Exception:
        return None
    item = data.get(name)
    if item is None:
        return None
    out = []
    for prod in item.get("producers") or []:
        url = prod.get("url") or ""
        if url:
            out.append(url)
    return out or None


def put_stream_if_changed(api, name, sources):
    """Only rewrite a stream when its source list really changed.

    Every PUT rebuilds the stream object, which detaches the running
    producer. The ffmpeg transcode then loses its input and needs a full
    timeout to recover, so the picture hiccups on every refresh even when
    the signature is still perfectly good.
    """
    cur = current_sources(api, name)
    if cur is not None and set(cur) == set(sources):
        return 200, "unchanged"
    return put_stream(api, name, sources)


def put_stream(api, name, sources, retries=4):
    """Replace a stream's source list. Repeated src= params, not | separated.

    go2rtc rewrites its own YAML file on every stream change, and that
    rewrite races with the next write. When the two collide, the API
    answers 400 with "yaml: line 10: did not find expected key" even
    though the config on disk is fine. A short retry clears it.
    """
    q = "name=" + urllib.parse.quote(name)
    for s in sources:
        q += "&src=" + urllib.parse.quote(s, safe="")
    url = f"{api}/api/streams?{q}"
    last = (None, "")
    for attempt in range(retries):
        status, body = http("PUT", url)
        if status == 200:
            return status, body
        last = (status, body)
        if status != 400:
            break
        time.sleep(1.5 * (attempt + 1))
    return last


# --------------------------------------------------------------------------
# harvest
# --------------------------------------------------------------------------
def have_ffprobe():
    """Is ffprobe available? Not every host has it (a bare container does
    not), and the refresher must still be able to pull the stream."""
    return shutil.which("ffprobe") is not None


def rtsp_describe(rtsp_base, stream, timeout=15):
    """DESCRIBE an RTSP stream with plain sockets and return (status, sdp).

    This is the fallback for hosts without ffprobe. Pulling the stream is
    what makes go2rtc dial the camera, and a DESCRIBE is enough to do that
    - the media does not have to flow.
    """
    parts = urllib.parse.urlsplit(rtsp_base)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 554
    path = f"/{stream}"
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except Exception:
        return None, ""
    try:
        sock.settimeout(timeout)
        req = (
            f"DESCRIBE rtsp://{host}:{port}{path} RTSP/1.0\r\n"
            "CSeq: 1\r\n"
            "Accept: application/sdp\r\n"
            "User-Agent: xiaomi-go2rtc-offline\r\n\r\n"
        )
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        m = re.search(rb"Content-Length:\s*(\d+)", head, re.I)
        want = int(m.group(1)) if m else 0
        body = rest
        while len(body) < want:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body += chunk
        status = head.decode(errors="replace").split("\r\n")[0]
        return status, body[:want].decode(errors="replace")
    except Exception:
        return None, ""
    finally:
        try:
            sock.close()
        except Exception:
            pass


def sdp_codecs(sdp):
    """Return the codec names listed in an SDP body."""
    return re.findall(r"a=rtpmap:\d+\s+([^/]+)/\d+", sdp or "")


def trigger_dial(rtsp_base, stream, timeout=45, settle=10):
    """Pull the stream so go2rtc resolves a fresh signature and logs it.

    ``settle`` is how long to wait after starting the pull. Set it to 0
    when the caller polls for the result itself.
    """

    def pull():
        if have_ffprobe():
            try:
                subprocess.run(
                    [
                        "ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                        "-i", f"{rtsp_base}/{stream}",
                        "-show_entries", "stream=codec_name",
                        "-of", "csv=p=0",
                    ],
                    timeout=timeout,
                    capture_output=True,
                )
                return
            except Exception:
                pass
        # No ffprobe on this host: pull the stream with plain sockets.
        rtsp_describe(rtsp_base, stream, timeout=timeout)

    threading.Thread(target=pull, daemon=True).start()
    if settle:
        time.sleep(settle)


def harvest(api, cam=None):
    """Return (resolved_url, timestamp_ms, first_seen_ms) from the go2rtc log.

    The go2rtc log is shared by every stream on the instance, so it can
    contain "xiaomi: dial" lines for a DIFFERENT camera. Taking the last
    line blindly mixes credentials between cameras (a cs2 signature from
    one camera injected into another camera's stream -> no signal).
    """
    _, log = http("GET", f"{api}/api/log")
    best = None
    first_seen = {}
    for line in log.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        msg = str(d.get("message", ""))
        if "xiaomi: dial" in msg and "client_private" in msg:
            raw = msg.split("xiaomi: dial ", 1)[1].strip()
            if cam:
                parts0 = urllib.parse.urlsplit(raw)
                if parts0.hostname != cam["ip"]:
                    continue  # belongs to another camera
                qd = {k: v[0] for k, v in urllib.parse.parse_qs(parts0.query).items()}
                if qd.get("did") not in (None, "", cam.get("did")):
                    continue  # credentials of another device
            ts = d.get("time", 0)
            key = raw.split("client_private=", 1)[-1].split("&", 1)[0]
            first_seen.setdefault(key, ts)
            best = (ts, raw)
    if not best:
        return None, None, None

    ts, raw = best
    key = raw.split("client_private=", 1)[-1].split("&", 1)[0]
    parts = urllib.parse.urlsplit(raw)
    q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
    q["transport"] = "tcp"
    url = f"xiaomi://{parts.hostname}?{urllib.parse.urlencode(q)}"
    return url, ts, first_seen.get(key, ts)


def normalize_resolved(url, cam):
    """Keep the resolved URL pointing at the camera we are configured for."""
    transport = cam.get("transport", "tcp")
    parts = urllib.parse.urlsplit(url)
    if parts.hostname and parts.hostname != cam["ip"]:
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        q["transport"] = transport
        return f"xiaomi://{cam['ip']}?{urllib.parse.urlencode(q)}"
    if parts.hostname == cam["ip"]:
        # The harvested signature carries whatever transport the last dial
        # used. A cs2 camera only answers over UDP, so force the right one.
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        if q.get("transport") != transport:
            q["transport"] = transport
            return f"xiaomi://{cam['ip']}?{urllib.parse.urlencode(q)}"
    return url


def signature_age_ok(resolved_at_ms, max_age_minutes=SIGNATURE_MAX_MINUTES):
    """A signed URL is good for roughly two hours.

    Measured on this camera: a signature minted at 19:01 still worked at
    20:43 and was dead by 21:33; the next one worked immediately. So the
    real lifetime is around 2 to 2.5 hours - shorter than the 4 hours
    assumed at first. 90 minutes is a safe cut-off.
    """
    if not resolved_at_ms:
        return True
    age_min = (time.time() * 1000 - resolved_at_ms) / 60000.0
    return age_min < max_age_minutes


def probe_stream(cfg, camera_index=0):
    """Check that the camera actually delivers a stream right now."""
    entries = load_camera_set(cfg)
    entry = entries[camera_index] if camera_index < len(entries) else entries[0]
    inst = entry["instances"][0]
    if have_ffprobe():
        try:
            out = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                    "-i", f"{inst['rtsp']}/{inst['stream']}",
                    "-show_entries", "stream=codec_name,width,height",
                    "-of", "csv=p=0",
                ],
                timeout=45, capture_output=True, text=True,
            )
            streams = [s for s in out.stdout.strip().split("\n") if s]
            return "; ".join(streams) or None
        except Exception:
            return None
    status, sdp = rtsp_describe(inst["rtsp"], inst["stream"], timeout=20)
    if not status or "200" not in status:
        return None
    codecs = sdp_codecs(sdp)
    return "; ".join(codecs) or None


# --------------------------------------------------------------------------
# refresh
# --------------------------------------------------------------------------
def refresh(cfg, dry_run=False):
    """Refresh every configured camera and merge the results."""
    camera_set = load_camera_set(cfg)
    payloads = []
    for entry in camera_set:
        payloads.append(refresh_camera(entry["camera"], entry["instances"], cfg,
                                        dry_run=dry_run))

    states = [p["state"] for p in payloads]
    if STATUS_ERROR in states:
        state = STATUS_ERROR
    elif STATUS_WARN in states:
        state = STATUS_WARN
    else:
        state = STATUS_OK

    payload = {
        "state": state,
        "message": " | ".join(p["message"] for p in payloads),
        "instances": ", ".join(p.get("instances", "") for p in payloads),
        "cameras": [
            {
                "camera_ip": p.get("camera_ip"),
                "state": p.get("state"),
                "message": p.get("message"),
                "resolved_at": p.get("resolved_at"),
                "age_minutes": p.get("age_minutes"),
                "instances": p.get("instances"),
            }
            for p in payloads
        ],
    }
    if len(payloads) == 1:
        payload.update({k: v for k, v in payloads[0].items()
                        if k not in ("state", "message", "instances")})
    return payload


def heal_and_reharvest(cam, instances):
    """Force a fresh signature and harvest it within the same round.

    go2rtc logs a resolved URL only when it actually dials the camera.
    Writing the cloud source is what makes it dial again, and the fresh
    signature shows up in the log only AFTER that dial. Harvesting before
    the write therefore finds the stale signature, and the camera is left
    with the cloud source alone - which needs the WAN - until the next
    timer round. That is how .158 lost its offline capability.

    The dial is not instant: writing the source and having go2rtc resolve
    and log the new URL took over 15 seconds in practice, while a single
    harvest looks at the log once. Reading it too early means the fresh
    signature is missed and the camera stays degraded. So the harvest is
    repeated until a signature NEWER than the write shows up.
    """
    cloud = cloud_source(cam)
    for inst in instances:
        if not inst.get("tutk_owner"):
            continue
        # Force the write. A conditional write would skip the rebuild that
        # makes go2rtc dial again, and without that dial no fresh
        # signature is ever minted.
        status, _ = put_stream(inst["api"], inst["stream"], [cloud])
        if status != 200:
            print(f"  (heal: writing the cloud source to {inst['name']} "
                  f"failed: {status})")
            return None

    written_at = int(time.time() * 1000)

    # Pull the stream, so go2rtc dials the camera now rather than later.
    for inst in instances:
        if inst.get("tutk_owner"):
            trigger_dial(inst["rtsp"], inst["stream"], settle=0)

    # Wait for a signature that is newer than the write. The dial can take
    # 15-20 seconds, so poll instead of reading the log once.
    deadline = time.time() + 90
    best = (0, None, None, 0)
    while time.time() < deadline:
        best = (0, None, None, 0)
        for inst in instances:
            resolved, ts, seen = harvest(inst["api"], cam=cam)
            if resolved and ts and ts > best[0]:
                best = (ts, resolved, inst["name"], seen)
        ts, resolved, label, first_seen = best
        if resolved and ts and ts >= written_at and signature_age_ok(first_seen):
            return resolved, ts, first_seen, label
        time.sleep(5)

    print("  (heal: no fresh signature in the log yet)")
    return None


def refresh_camera(cam, instances, cfg, dry_run=False):
    best = (0, None, None, 0)
    for inst in instances:
        # Only the TUTK owner may open a direct TUTK connection to the
        # camera. The camera accepts a single TUTK session, so a second
        # direct dial would fight the owner for it.
        if inst.get("tutk_owner"):
            trigger_dial(inst["rtsp"], inst["stream"])
        resolved, ts, seen = harvest(inst["api"], cam=cam)
        if resolved and ts and ts > best[0]:
            best = (ts, resolved, inst["name"], seen)

    ts, resolved, label, first_seen = best

    # Self-heal: when the harvested signature is missing or too old, the
    # camera cannot be dialled at all, so no fresh signature can ever be
    # harvested - a deadlock that leaves the camera dark for hours with
    # only a vague symptom. The Xiaomi cloud source mints a fresh signature
    # on its own, so write that one and let the next round harvest it.
    cloud = cloud_source(cam)
    healing = False

    if not resolved:
        resolved = cloud
        healing = True
        first_seen = None
    elif not signature_age_ok(first_seen):
        resolved = cloud
        healing = True
        first_seen = None

    if healing:
        print(f"  (harvested signature unusable, falling back to the cloud "
              f"source to mint a fresh one)")
        # The cloud source is written further down, and go2rtc only logs a
        # resolved URL when it dials the camera. So the fresh signature
        # appears AFTER that write. Harvest once more here, otherwise the
        # camera keeps only the cloud source - which needs the WAN - and
        # the offline capability is lost until the next timer round.
        if not dry_run:
            healed = heal_and_reharvest(cam, instances)
            if healed:
                resolved, ts, first_seen, label = healed
                healing = False
                print(f"  (healed: fresh signature harvested at "
                      f"{time.strftime('%H:%M:%S', time.localtime(first_seen / 1000))})")

    resolved = normalize_resolved(resolved, cam)
    if first_seen:
        resolved_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(first_seen / 1000))
        age_min = round((time.time() * 1000 - first_seen) / 60000.0, 1)
    else:
        resolved_at = None
        age_min = None

    payload = {
        "state": STATUS_OK,
        "message": f"簽名已刷新 ({resolved_at})",
        "resolved_at": resolved_at,
        "age_minutes": age_min,
        "harvested_from": label,
        "camera_ip": cam["ip"],
        "source_order": "resolved -> cloud" + (" -> bridge" if cfg.get("bridge_source") else ""),
    }

    if healing:
        payload["message"] = "簽名已失效，已改用雲端來源重新簽章"
        payload["state"] = STATUS_WARN
        payload["healed"] = True
    elif age_min is not None and age_min >= SIGNATURE_WARN_MINUTES:
        # The signature still works but will die soon. Say so before the
        # camera goes dark instead of after.
        payload["state"] = STATUS_WARN
        payload["message"] = f"簽名即將過期 ({age_min:.0f} 分鐘)，等待新簽名"

    if dry_run:
        payload["message"] += " (dry-run, nothing written)"
        return payload

    bridge = cfg.get("bridge_source")
    results = []
    ok = True
    for inst in instances:
        if inst.get("tutk_owner"):
            # The owner dials the camera directly and also transcodes the
            # HEVC source to H264, so browsers can decode the picture.
            # Only ONE direct TUTK source. The camera accepts a single
            # TUTK session, so a second direct dial (the cloud source)
            # fights the owner for the camera connection.
            # The H264 transcode source must live in its OWN stream.
            # Pointing it at the same stream it is a source of creates a
            # self-referencing loop (ffmpeg reads the stream it writes),
            # which makes go2rtc re-dial the camera every few seconds and
            # kick the live producer off - the picture stutters.
            #
            # The cloud source stays as a SECOND source, not as a
            # replacement. go2rtc dials the sources in order and only moves
            # on to the next one when the previous one fails. So the
            # resolved (signed) source is still the one that is used, and
            # the cloud source is only reached when the signature has
            # expired and the camera rejects the auth.
            #
            # Without the cloud fallback the camera goes dark for good: a
            # rejected signature can never be harvested again (harvesting
            # needs a successful dial), so nothing can ever replace it.
            # That deadlock is what left .158 black on 2026-11-29.
            sources = [resolved]
            if cloud and cloud != resolved:
                sources.append(cloud)
            h264 = inst.get("h264_source")
            if h264:
                h264_name = inst.get("h264_stream") or (inst["stream"] + "_h264")
                status, body = put_stream_if_changed(inst["api"], h264_name, [h264])
                results.append(f"{h264_name}:{status}")
                if status != 200:
                    ok = False
        else:
            # Every other instance pulls the picture from the owner over
            # RTSP. It must not dial the camera itself.
            sources = [inst.get("pull_from") or resolved]
            h264 = inst.get("h264_source")
            if h264:
                h264_name = inst.get("h264_stream") or (inst["stream"] + "_h264")
                status, body = put_stream_if_changed(inst["api"], h264_name, [h264])
                results.append(f"{h264_name}:{status}")
                if status != 200:
                    ok = False
        status, body = put_stream_if_changed(inst["api"], inst["stream"], sources)
        results.append(f"{inst['name']}:{status}")
        if status != 200:
            ok = False
            payload["message"] = f"部分實例寫入失敗 ({', '.join(results)})"

        # PUT /api/streams rebuilds the stream object, which detaches the
        # preload consumer that was keeping the camera warm. Re-apply the
        # preload right after the write, otherwise the next browser view
        # has to pay the full TUTK dial + probe cost again.
        preload = inst.get("preload") or {}
        for pstream, pquery in preload.items():
            q = urllib.parse.urlencode(pquery, doseq=True)
            url = f"{inst['api']}/api/preload?src={urllib.parse.quote(pstream)}&{q}"
            st, _ = http("PUT", url)
            if st != 200:
                # The preload consumer attaches to a producer that the
                # previous PUT just rebuilt, so it can fail with 500 while
                # the producer is still starting. One short retry is enough.
                time.sleep(2)
                st, _ = http("PUT", url)
            if st != 200:
                # A preload is only a warm-up optimisation: it keeps the
                # camera dialed so the first viewer does not pay the
                # TUTK/CS2 handshake. Failing to preload is not fatal -
                # the stream still works, it just costs a dial on demand.
                payload.setdefault("preload_warnings", []).append(
                    f"{inst['name']}/{pstream}:{st}")
                payload["message"] = (
                    f"preload 套用失敗 ({inst['name']}/{pstream}:{st})")

    if not ok:
        payload["state"] = STATUS_ERROR
    elif payload["state"] != STATUS_WARN:
        payload["state"] = STATUS_OK
    payload["instances"] = ", ".join(results)
    return payload


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------
def _new_mqtt_client():
    """paho-mqtt 1.x and 2.x have different constructor signatures."""
    import paho.mqtt.client as mqtt

    version = getattr(mqtt, "CallbackAPIVersion", None)
    if version is not None:
        return mqtt.Client(version.VERSION2)
    return mqtt.Client()


def publish_mqtt(cfg, payload, probe=True):
    mqtt_cfg = cfg.get("mqtt") or {}
    host = mqtt_cfg.get("host") or os.environ.get("MQTT_HOST")
    if not host:
        print("  (no MQTT host configured, skipping publish)")
        return False

    import paho.mqtt.client as mqtt

    port = int(mqtt_cfg.get("port") or os.environ.get("MQTT_PORT") or 1883)
    user = mqtt_cfg.get("username") or os.environ.get("MQTT_USERNAME") or None
    password = mqtt_cfg.get("password") or os.environ.get("MQTT_PASSWORD") or None

    client = _new_mqtt_client()
    if user:
        client.username_pw_set(user, password)
    try:
        client.connect(host, port, keepalive=60)
    except Exception as e:
        print(f"  (MQTT connect failed: {e})")
        return False
    client.loop_start()

    if probe:
        payload["stream"] = probe_stream(cfg)

    client.publish(STATUS_TOPIC, json.dumps(payload, ensure_ascii=False), qos=1)

    discovery = {
        "name": "本地化狀態",
        "unique_id": "xiaomi_offline_stat",
        "state_topic": STATE_TOPIC,
        "json_attributes_topic": STATE_TOPIC,
        # Without a value_template Home Assistant uses the whole JSON payload as
        # the state. The template splits it into a plain state plus attributes.
        "value_template": "{{ value_json.state }}",
        "icon": {
            STATUS_OK: "mdi:cloud-check-outline",
            STATUS_WARN: "mdi:cloud-alert-outline",
        }.get(payload.get("state"), "mdi:cloud-alert-outline"),
        "device": {
            "identifiers": ["xiaomi_offline"],
            "name": "小米攝影機",
            "manufacturer": "go2rtc",
            "model": "xiaomi-offline-refresher",
        },
    }
    client.publish(DISCOVERY_TOPIC, json.dumps(discovery, ensure_ascii=False),
                   qos=1, retain=True)

    # Home Assistant only creates the entity when a state payload arrives too.
    # HA caps the STATE string at 255 characters and drops the payload if it is
    # longer, so the attributes have to stay short. Everything verbose goes
    # into the separate status topic instead.
    attributes = {
        "message": payload.get("message"),
        "resolved_at": payload.get("resolved_at"),
        "age_minutes": payload.get("age_minutes"),
        "instances": payload.get("instances"),
        "camera_ip": payload.get("camera_ip"),
    }
    state_json = json.dumps(
        {"state": payload.get("state"), "attributes": attributes},
        ensure_ascii=False,
    )
    if len(state_json) > 250:
        # Drop the least important attributes until it fits.
        for key in ("instances", "camera_ip", "age_minutes", "resolved_at"):
            attributes.pop(key, None)
            state_json = json.dumps(
                {"state": payload.get("state"), "attributes": attributes},
                ensure_ascii=False,
            )
            if len(state_json) <= 250:
                break

    client.publish(STATE_TOPIC, state_json, qos=1, retain=True)

    # One extra topic per camera, so a multi-camera setup can be watched
    # per device instead of only as a merged summary.
    for cam_info in payload.get("cameras") or []:
        ip = cam_info.get("camera_ip")
        if not ip:
            continue
        cam_state = json.dumps(
            {
                "state": cam_info.get("state"),
                "attributes": {
                    "message": cam_info.get("message"),
                    "resolved_at": cam_info.get("resolved_at"),
                    "age_minutes": cam_info.get("age_minutes"),
                    "instances": cam_info.get("instances"),
                    "camera_ip": ip,
                },
            },
            ensure_ascii=False,
        )
        if len(cam_state) > 250:
            cam_state = json.dumps(
                {
                    "state": cam_info.get("state"),
                    "attributes": {
                        "message": cam_info.get("message"),
                        "camera_ip": ip,
                    },
                },
                ensure_ascii=False,
            )
        client.publish(f"{STATE_TOPIC}/camera/{ip}", cam_state, qos=1, retain=True)

    time.sleep(1)
    client.disconnect()
    return True


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("--dry-run", action="store_true",
                    help="harvest and report, but do not write to go2rtc")
    ap.add_argument("--no-mqtt", action="store_true", help="do not publish to MQTT")
    ap.add_argument("--watch", action="store_true",
                    help="keep running, refreshing every REFRESH_SECONDS")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 2

    interval = int((cfg.get("mqtt") or {}).get("refresh_seconds")
                   or os.environ.get("REFRESH_SECONDS") or 1800)

    def once():
        payload = refresh(cfg, dry_run=args.dry_run)
        if not args.no_mqtt and not args.dry_run:
            publish_mqtt(cfg, payload)
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] "
              f"{payload['state']}: {payload['message']}"
              f" | instances={payload.get('instances')}", flush=True)
        return payload

    once()
    if not args.watch:
        return 0

    while True:
        time.sleep(interval)
        try:
            once()
        except Exception as e:
            print(f"ERROR: {e}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
