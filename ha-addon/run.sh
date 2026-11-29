#!/usr/bin/with-contenv bashio
# Home Assistant add-on entry point for the Xiaomi go2rtc offline refresher.
#
# The add-on reads its settings from the supervisor options, writes the
# refresher config into /config/xiaomi-go2rtc-offline/config.json, and then
# runs the refresher on a loop.
#
# Several cameras can be configured. The "cameras" option holds a JSON list:
#
#   [{"ip":"192.168.31.158","did":"309483277","model":"chuangmi.camera.ipc019",
#     "user_id":"1793992516","stream":"xiaomi_cam158"}]
#
# The single-camera options (camera_ip, camera_did, camera_model,
# camera_user_id, stream_name) still work and are used when "cameras" is
# empty.
set -euo pipefail

CONFIG_DIR="/config/xiaomi-go2rtc-offline"
CONFIG_FILE="${CONFIG_DIR}/config.json"
LOG_FILE="${CONFIG_DIR}/refresh.log"
REFRESHER="/opt/xiaomi-go2rtc-offline/refresh_resolved.py"

GO2RTC_API="$(bashio::config 'go2rtc_api')"
CAMERA_IP="$(bashio::config 'camera_ip')"
CAMERA_DID="$(bashio::config 'camera_did')"
CAMERA_MODEL="$(bashio::config 'camera_model')"
CAMERA_USER_ID="$(bashio::config 'camera_user_id')"
STREAM_NAME="$(bashio::config 'stream_name')"
CAMERAS_JSON="$(bashio::config 'cameras')"
REFRESH_MINUTES="$(bashio::config 'refresh_minutes')"
MQTT_HOST="$(bashio::config 'mqtt_host')"
MQTT_PORT="$(bashio::config 'mqtt_port')"
MQTT_USERNAME="$(bashio::config 'mqtt_username')"
MQTT_PASSWORD="$(bashio::config 'mqtt_password')"

mkdir -p "${CONFIG_DIR}"
chmod 700 "${CONFIG_DIR}"

# The refresher needs the RTSP base of the go2rtc instance. Derive it from
# the API address: the API listens on 1984 and RTSP on 8554 by default.
API_HOST="$(python3 -c "
import sys, urllib.parse
u = urllib.parse.urlsplit('${GO2RTC_API}')
print(u.hostname or '127.0.0.1')
")"
RTSP_BASE="rtsp://${API_HOST}:8554"

# Build the camera list and write the refresher config. The single-camera
# options are the fallback when the "cameras" option is empty.
#
# The config holds addressing only - the signed URL is harvested from the
# go2rtc log at runtime and never written to disk.
python3 - "$CONFIG_FILE" "$CAMERAS_JSON" "$CAMERA_IP" "$CAMERA_DID" \
    "$CAMERA_MODEL" "$CAMERA_USER_ID" "$STREAM_NAME" "$GO2RTC_API" \
    "$RTSP_BASE" "$MQTT_HOST" "$MQTT_PORT" "$MQTT_USERNAME" "$MQTT_PASSWORD" <<'PY' \
  || bashio::exit.nok "設定有問題，請檢查 add-on 的選項。"
import json
import os
import sys

(path, cameras_json, camera_ip, camera_did, camera_model, camera_user_id,
 stream_name, api, rtsp_base, mqtt_host, mqtt_port, mqtt_username,
 mqtt_password) = sys.argv[1:14]

cameras = []
if cameras_json.strip():
    try:
        cameras = json.loads(cameras_json)
    except ValueError as e:
        print(f"ERROR: the cameras option is not valid JSON: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(cameras, list):
        print("ERROR: the cameras option has to be a JSON list", file=sys.stderr)
        sys.exit(1)
elif camera_ip and camera_did and camera_model and camera_user_id:
    cameras = [{
        "ip": camera_ip,
        "did": camera_did,
        "model": camera_model,
        "user_id": camera_user_id,
    }]

if not cameras:
    print("ERROR: no camera configured. Fill in the cameras option, or the "
          "camera_ip, camera_did, camera_model and camera_user_id options.",
          file=sys.stderr)
    sys.exit(1)

entries = []
for camera in cameras:
    ip = (camera.get("ip") or "").strip()
    did = (camera.get("did") or "").strip()
    model = (camera.get("model") or "").strip()
    user_id = (camera.get("user_id") or "").strip()
    if not (ip and did and model and user_id):
        print(f"ERROR: a camera is missing ip, did, model or user_id: {camera}",
              file=sys.stderr)
        sys.exit(1)

    # The stream name defaults to the did, because a camera changes its IP
    # over time and the name would follow it.
    stream = (camera.get("stream") or "").strip()
    if not stream:
        stream = f"xiaomi_cam{did}"

    entry = {
        "camera": {
            "ip": ip,
            "did": did,
            "model": model,
            "user_id": user_id,
            "transport": (camera.get("transport") or "tcp").strip(),
        },
        "instances": [
            {
                "name": "go2rtc-ha",
                "api": api,
                "rtsp": rtsp_base,
                "stream": stream,
                "tutk_owner": True,
            }
        ],
    }
    if camera.get("h264_source"):
        entry["instances"][0]["h264_source"] = camera["h264_source"]
        entry["instances"][0]["h264_stream"] = camera.get("h264_stream")
    entries.append(entry)

# One camera uses the flat layout, several use the list layout. The refresher
# reads both.
if len(entries) == 1:
    cfg = {
        "camera": entries[0]["camera"],
        "instances": entries[0]["instances"],
    }
else:
    cfg = {"cameras": entries}

if mqtt_host:
    cfg["mqtt"] = {
        "host": mqtt_host,
        "port": int(mqtt_port or 1883),
        "username": mqtt_username,
        "password": mqtt_password,
    }

with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
os.chmod(path, 0o600)
print(f"  {len(entries)} camera(s)")
PY

bashio::log.info "go2rtc API : ${GO2RTC_API}"
bashio::log.info "相機數量    : $(python3 -c "
import json
d = json.load(open('${CONFIG_FILE}'))
print(len(d.get('cameras') or [d]))
" 2>/dev/null || echo '?')"
bashio::log.info "刷新週期    : ${REFRESH_MINUTES} 分鐘"
bashio::log.info "已寫入 ${CONFIG_FILE}"

# Wait for go2rtc to answer before the first run.
for _ in $(seq 1 30); do
  if curl -fsS -o /dev/null --max-time 3 "${GO2RTC_API}/api/config"; then
    break
  fi
  sleep 2
done

while true; do
  bashio::log.info "執行簽章刷新..."
  if python3 "${REFRESHER}" -c "${CONFIG_FILE}" >> "${LOG_FILE}" 2>&1; then
    bashio::log.info "簽章刷新完成"
  else
    bashio::log.warning "簽章刷新失敗，詳見 ${LOG_FILE}"
  fi
  tail -n 20 "${LOG_FILE}" || true
  sleep "$((REFRESH_MINUTES * 60))"
done
