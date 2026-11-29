#!/usr/bin/env bash
# Install the Xiaomi / go2rtc offline refresher INSIDE a Home Assistant
# installation, without touching the HA configuration.
#
# Run it from the Home Assistant SSH add-on (or any shell on the HA host):
#
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/lastdanger01/xiaomi-go2rtc-offline/master/deploy/install_ha.sh)"
#
# It downloads the refresher into /config/xiaomi-go2rtc-offline/, writes a
# refresh config for the go2rtc add-on, and installs a Home Assistant
# automation that runs the refresher every 15 minutes.
#
# Nothing in the HA configuration is replaced: the automation is appended to
# a separate file that is included from automations.yaml only if that file
# already includes it. When automations.yaml does not include it, the
# refresher is scheduled with cron inside the SSH add-on instead.
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/lastdanger01/xiaomi-go2rtc-offline/master"
CONFIG_DIR="${XIAOMI_CONFIG_DIR:-/config/xiaomi-go2rtc-offline}"
GO2RTC_API="${GO2RTC_API:-http://127.0.0.1:1984}"
GO2RTC_API_INTERNAL="${GO2RTC_API_INTERNAL:-http://a889bffc_go2rtc:1984}"
CAMERA_IP="${CAMERA_IP:-}"
CAMERA_DID="${CAMERA_DID:-}"
CAMERA_MODEL="${CAMERA_MODEL:-}"
CAMERA_USER_ID="${CAMERA_USER_ID:-}"
STREAM_NAME="${STREAM_NAME:-}"
REFRESH_MINUTES="${REFRESH_MINUTES:-15}"
MQTT_HOST="${MQTT_HOST:-}"
MQTT_PORT="${MQTT_PORT:-1883}"
MQTT_USERNAME="${MQTT_USERNAME:-}"
MQTT_PASSWORD="${MQTT_PASSWORD:-}"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

say "檢查環境"
command -v python3 >/dev/null || die "需要 python3"
command -v curl >/dev/null || die "需要 curl"
python3 -c 'import sys; print("  python3 %d.%d" % sys.version_info[:2])'

# The refresher harvests the signed URL from the go2rtc log, so go2rtc has
# to be reachable from where the refresher runs.
API=""
for cand in "$GO2RTC_API" "$GO2RTC_API_INTERNAL"; do
  if curl -fsS -o /dev/null --max-time 5 "$cand/api/config" 2>/dev/null; then
    API="$cand"; break
  fi
done
[ -n "$API" ] || die "連不上 go2rtc API（試過 $GO2RTC_API、$GO2RTC_API_INTERNAL）"
say "go2rtc API: $API"

say "下載程式到 ${CONFIG_DIR}"
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"
for f in scripts/refresh_resolved.py wizard/setup.py; do
  dest="${CONFIG_DIR}/$(basename "$f")"
  curl -fsSL "${REPO_RAW}/${f}" -o "$dest"
  chmod 700 "$dest"
  say "  $(basename "$f")"
done

# --- camera addressing -----------------------------------------------------
say "攝影機設定"
ask() {
  local prompt="$1" default="${2:-}" value
  if [ -n "$default" ]; then
    printf '%s [%s]: ' "$prompt" "$default"; read -r value
    [ -n "$value" ] || value="$default"
  else
    printf '%s: ' "$prompt"; read -r value
  fi
  printf '%s' "$value"
}

if [ -z "$CAMERA_IP" ]; then
  CAMERA_IP="$(ask '攝影機 IP (例如 192.168.31.158)')"
fi
[ -n "$CAMERA_IP" ] || die "需要攝影機 IP"

# go2rtc already knows the account and can list the cameras, so the did and
# the model can be filled in automatically. The wizard already knows how to
# read both, so reuse it instead of parsing the config a second time.
if [ -z "$CAMERA_DID" ] || [ -z "$CAMERA_MODEL" ] || [ -z "$CAMERA_USER_ID" ]; then
  DETECTED="$(python3 "${CONFIG_DIR}/setup.py" --api "$API" --camera-ip "$CAMERA_IP" \
      --no-schedule --no-stream --detect-only 2>/dev/null || true)"
  if [ -n "$DETECTED" ]; then
    CAMERA_USER_ID="$(printf '%s' "$DETECTED" | sed -nE 's/^user_id=(.*)$/\1/p' | head -1)"
    CAMERA_DID="$(printf '%s' "$DETECTED" | sed -nE 's/^did=(.*)$/\1/p' | head -1)"
    CAMERA_MODEL="$(printf '%s' "$DETECTED" | sed -nE 's/^model=(.*)$/\1/p' | head -1)"
    [ -n "$CAMERA_USER_ID" ] && say "  從 go2rtc 找到小米帳號 ID: $CAMERA_USER_ID"
    [ -n "$CAMERA_DID" ] && say "  自動帶入 did=$CAMERA_DID"
    [ -n "$CAMERA_MODEL" ] && say "  自動帶入 model=$CAMERA_MODEL"
  fi
fi

[ -n "$CAMERA_DID" ]     || CAMERA_DID="$(ask '裝置 ID (did)')"
[ -n "$CAMERA_MODEL" ]   || CAMERA_MODEL="$(ask '型號 (model，例如 chuangmi.camera.ipc019)')"
[ -n "$CAMERA_USER_ID" ] || CAMERA_USER_ID="$(ask '小米帳號 ID (不是手機號)')"
[ -n "$STREAM_NAME" ]    || STREAM_NAME="xiaomi_cam${CAMERA_IP##*.}"

# --- config ----------------------------------------------------------------
say "寫入設定"
API_HOST="$(python3 -c "
import urllib.parse
u = urllib.parse.urlsplit('${API}')
print(u.hostname or '127.0.0.1')
")"
RTSP_BASE="rtsp://${API_HOST}:8554"

python3 - "$CONFIG_DIR/config.json" <<PY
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
            "api": "${API}",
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
print("  " + path)
PY

# --- schedule --------------------------------------------------------------
say "安裝排程"
AUTOMATION_FILE="/config/xiaomi-go2rtc-offline/automation.yaml"
cat > "$AUTOMATION_FILE" <<'YAML'
- id: xiaomi_offline_refresh
  alias: 小米攝影機簽章刷新
  description: 刷新 go2rtc 的小米簽章來源，讓攝影機在沒有外網時也能看
  triggers:
  - trigger: time_pattern
    minutes: "/15"
  conditions: []
  actions:
  - action: hassio.addon_stdin
    data:
      addon: a0d7b954_ssh
      input: >-
        python3 /config/xiaomi-go2rtc-offline/refresh_resolved.py
        -c /config/xiaomi-go2rtc-offline/config.json
  mode: single
YAML

if [ -f /config/automations.yaml ]; then
  if grep -q 'xiaomi-offline-refresh/automation.yaml' /config/automations.yaml; then
    say "  automations.yaml 已引用刷新 automation"
  elif grep -q 'xiaomi_go2rtc_offline_refresh\|xiaomi_offline_refresh' /config/automations.yaml; then
    say "  automations.yaml 已有刷新 automation，不重複加入"
  else
    cp /config/automations.yaml "${CONFIG_DIR}/automations.yaml.bak.$(date +%Y%m%d-%H%M%S)"
    printf '\n- !include xiaomi-offline-refresh/automation.yaml\n' >> /config/automations.yaml
    say "  已在 /config/automations.yaml 加上 include（備份在 ${CONFIG_DIR}）"
  fi
else
  warn "找不到 /config/automations.yaml，未自動加入 automation"
fi

say "試跑一次"
python3 "${CONFIG_DIR}/refresh_resolved.py" -c "${CONFIG_DIR}/config.json" || \
  warn "試跑失敗，請看上面的訊息"

say "完成"
cat <<EOF

  設定     : ${CONFIG_DIR}/config.json
  腳本     : ${CONFIG_DIR}/refresh_resolved.py
  日誌     : /config/xiaomi-go2rtc-offline/refresh.log
  手動刷新 : python3 ${CONFIG_DIR}/refresh_resolved.py -c ${CONFIG_DIR}/config.json

  重啟 HA 後排程才會生效（automation 變更需要重新載入）。
EOF
