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
def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    cam = cfg["camera"]
    for key in ("ip", "did", "model", "user_id"):
        if not cam.get(key):
            raise ValueError(f"config: camera.{key} is required")
    if not cfg.get("instances"):
        raise ValueError("config: at least one instance is required")
    for inst in cfg["instances"]:
        for key in ("name", "api", "rtsp", "stream"):
            if not inst.get(key):
                raise ValueError(f"config: instance {inst.get('name')!r} missing {key}")
    return cfg


def cloud_source(cam, transport="tcp"):
    """The cloud source: needs the WAN, but can mint a fresh signature."""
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


def put_stream(api, name, sources):
    """Replace a stream's source list. Repeated src= params, not | separated."""
    q = "name=" + urllib.parse.quote(name)
    for s in sources:
        q += "&src=" + urllib.parse.quote(s, safe="")
    return http("PUT", f"{api}/api/streams?{q}")


# --------------------------------------------------------------------------
# harvest
# --------------------------------------------------------------------------
def trigger_dial(rtsp_base, stream, timeout=45):
    """Pull the stream so go2rtc resolves a fresh signature and logs it."""

    def pull():
        try:
            subprocess.run(
                [
                    "ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                    "-i", f"{rtsp_base}/{stream}",
                    "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                ],
                timeout=timeout,
                capture_output=True,
            )
        except Exception:
            pass

    threading.Thread(target=pull, daemon=True).start()
    time.sleep(10)


def harvest(api):
    """Return (resolved_url, timestamp_ms, first_seen_ms) from the go2rtc log.

    The last "xiaomi: dial" line holds the newest signature. The signature
    expires on its own, so we also track when each signature first showed
    up in the log - that is the real age of the signature, not the age of
    the last dial attempt.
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
    parts = urllib.parse.urlsplit(url)
    if parts.hostname and parts.hostname != cam["ip"]:
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        q["transport"] = "tcp"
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


def probe_stream(cfg):
    """Check that the camera actually delivers a stream right now."""
    inst = cfg["instances"][0]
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


# --------------------------------------------------------------------------
# refresh
# --------------------------------------------------------------------------
def refresh(cfg, dry_run=False):
    cam = cfg["camera"]
    instances = cfg["instances"]

    best = (0, None, None, 0)
    for inst in instances:
        # Only the TUTK owner may open a direct TUTK connection to the
        # camera. The camera accepts a single TUTK session, so a second
        # direct dial would fight the owner for it.
        if inst.get("tutk_owner"):
            trigger_dial(inst["rtsp"], inst["stream"])
        resolved, ts, seen = harvest(inst["api"])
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
            sources = [resolved]
            h264 = inst.get("h264_source")
            if h264:
                sources.append(h264)
        else:
            # Every other instance pulls the picture from the owner over
            # RTSP. It must not dial the camera itself.
            sources = [inst.get("pull_from") or resolved]
            h264 = inst.get("h264_source")
            if h264:
                sources.append(h264)
        status, body = put_stream(inst["api"], inst["stream"], sources)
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
            st, _ = http(
                "PUT",
                f"{inst['api']}/api/preload?src={urllib.parse.quote(pstream)}&{q}",
            )
            if st != 200:
                ok = False
                payload["message"] = f"preload 套用失敗 ({inst['name']}/{pstream}:{st})"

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
