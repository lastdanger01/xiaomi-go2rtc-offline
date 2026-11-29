#!/usr/bin/with-contenv bashio
# Home Assistant add-on entry point for the Xiaomi go2rtc offline refresher.
#
# The add-on reads its settings from the supervisor options, writes the
# refresher config into /config/xiaomi-go2rtc-offline/config.json, and then
# runs the refresher on a loop.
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
REFRESH_MINUTES="$(bashio::config 'refresh_minutes')"
MQTT_HOST="$(bashio::config 'mqtt_host')"
MQTT_PORT="$(bashio::config 'mqtt_port')"
MQTT_USERNAME="$(bashio::config 'mqtt_username')"
MQTT_PASSWORD="$(bashio::config 'mqtt_password')"

if [ -z "${CAMERA_IP}" ] || [ -z "${CAMERA_DID}" ] || [ -z "${CAMERA_MODEL}" ] || [ -z "${CAMERA_USER_ID}" ]; then
  bashio::exit.nok "請先在 add-on 設定裡填寫 camera_ip、camera_did、camera_model、camera_user_id。"
fi

if [ -z "${STREAM_NAME}" ]; then
  STREAM_NAME="xiaomi_cam${CAMERA_IP##*.}"
fi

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

bashio::log.info "go2rtc API : ${GO2RTC_API}"
bashio::log.info "攝影機      : ${CAMERA_IP} (${CAMERA_MODEL}, did=${CAMERA_DID})"
bashio::log.info "stream     : ${STREAM_NAME}"
bashio::log.info "刷新週期    : ${REFRESH_MINUTES} 分鐘"

# Write the refresher config. It holds addressing only - the signed URL is
# harvested from the go2rtc log at runtime and never written to disk.
python3 - "$CONFIG_FILE" <<PY
import json, os, sys
path = sys.argv[1]
cfg = {
    "camera": {
        "ip": "${CAMERA_IP}",
        "did": "${CAMERA_DID}",
        "model": "${CAMERA_MODEL}",
        "user_id": "${CAMERA_USER_ID}",
    },
    "instances": [
        {
            "name": "go2rtc-ha",
            "api": "${GO2RTC_API}",
            "rtsp": "${RTSP_BASE}",
            "stream": "${STREAM_NAME}",
            "tutk_owner": True,
        }
    ],
}
if "${MQTT_HOST}":
    cfg["mqtt"] = {
        "host": "${MQTT_HOST}",
        "port": int("${MQTT_PORT}"),
        "username": "${MQTT_USERNAME}",
        "password": "${MQTT_PASSWORD}",
    }
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
os.chmod(path, 0o600)
PY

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
