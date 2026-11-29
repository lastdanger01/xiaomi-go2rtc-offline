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
# Several cameras can be configured. The lists hold one entry per camera, in
# the same order, separated by spaces or commas.
CAMERA_IPS="${CAMERA_IPS:-$CAMERA_IP}"
CAMERA_DIDS="${CAMERA_DIDS:-$CAMERA_DID}"
CAMERA_MODELS="${CAMERA_MODELS:-$CAMERA_MODEL}"
CAMERA_USER_IDS="${CAMERA_USER_IDS:-$CAMERA_USER_ID}"
STREAM_NAMES="${STREAM_NAMES:-$STREAM_NAME}"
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

# The camera list can be given up front as a list, otherwise the user is
# asked for the addresses. Every address gets its own did, model and stream.
if [ -z "$CAMERA_IPS" ]; then
  CAMERA_IPS="$(ask '攝影機 IP，可以有多台，用空白或逗號分隔 (例如 192.168.31.158 192.168.31.161)')"
fi
[ -n "$CAMERA_IPS" ] || die "需要攝影機 IP"

# Split the lists into one entry per camera.
split_list() {
  printf '%s' "$1" | tr ',;' '\n\n' | tr -s ' \t\n' '\n' | grep -v '^$' || true
}

IPS=()
while IFS= read -r line; do IPS+=("$line"); done < <(split_list "$CAMERA_IPS")
[ "${#IPS[@]}" -gt 0 ] || die "需要攝影機 IP"

DIDS=()
while IFS= read -r line; do DIDS+=("$line"); done < <(split_list "$CAMERA_DIDS")
MODELS=()
while IFS= read -r line; do MODELS+=("$line"); done < <(split_list "$CAMERA_MODELS")
USER_IDS=()
while IFS= read -r line; do USER_IDS+=("$line"); done < <(split_list "$CAMERA_USER_IDS")
STREAMS=()
while IFS= read -r line; do STREAMS+=("$line"); done < <(split_list "$STREAM_NAMES")

say "  要設定 ${#IPS[@]} 台相機"

# go2rtc already knows the account and can list the cameras, so the did and
# the model can be filled in automatically. The wizard already knows how to
# read both, so reuse it instead of parsing the config a second time.
NEED_DETECT=0
for i in "${!IPS[@]}"; do
  [ -z "${DIDS[$i]:-}" ] || [ -z "${MODELS[$i]:-}" ] || [ -z "${USER_IDS[$i]:-}" ] && NEED_DETECT=1
done
if [ "$NEED_DETECT" = "1" ]; then
  DETECTED="$(python3 "${CONFIG_DIR}/setup.py" --api "$API" \
      $(printf -- '--camera-ip %s ' "${IPS[@]}") \
      --no-schedule --no-stream --detect-only 2>/dev/null || true)"
  if [ -n "$DETECTED" ]; then
    DET_USER="$(printf '%s' "$DETECTED" | sed -nE 's/^user_id=(.*)$/\1/p' | head -1)"
    DET_DIDS=()
    while IFS= read -r line; do DET_DIDS+=("$line"); done < <(printf '%s' "$DETECTED" | sed -nE 's/^did=(.*)$/\1/p')
    DET_MODELS=()
    while IFS= read -r line; do DET_MODELS+=("$line"); done < <(printf '%s' "$DETECTED" | sed -nE 's/^model=(.*)$/\1/p')
    say "  從 go2rtc 找到小米帳號 ID: $DET_USER"
    for i in "${!IPS[@]}"; do
      [ -n "${DIDS[$i]:-}" ]   || DIDS[$i]="${DET_DIDS[$i]:-}"
      [ -n "${MODELS[$i]:-}" ] || MODELS[$i]="${DET_MODELS[$i]:-}"
      [ -n "${USER_IDS[$i]:-}" ] || USER_IDS[$i]="$DET_USER"
      [ -n "${DIDS[$i]:-}" ]   && say "  ${IPS[$i]}: did=${DIDS[$i]}"
      [ -n "${MODELS[$i]:-}" ] && say "  ${IPS[$i]}: model=${MODELS[$i]}"
    done
  fi
fi

for i in "${!IPS[@]}"; do
  [ -n "${DIDS[$i]:-}" ]     || DIDS[$i]="$(ask "裝置 ID (did) [${IPS[$i]}]")"
  [ -n "${MODELS[$i]:-}" ]   || MODELS[$i]="$(ask "型號 (model，例如 chuangmi.camera.ipc019) [${IPS[$i]}]")"
  [ -n "${USER_IDS[$i]:-}" ] || USER_IDS[$i]="$(ask "小米帳號 ID (不是手機號) [${IPS[$i]}]")"
  # The stream name defaults to the did, because a camera changes its IP over
  # time and the name would follow it.
  [ -n "${STREAMS[$i]:-}" ] || STREAMS[$i]="xiaomi_cam${DIDS[$i]}"
done

# --- config ----------------------------------------------------------------
say "寫入設定"
API_HOST="$(python3 -c "
import urllib.parse
u = urllib.parse.urlsplit('${API}')
print(u.hostname or '127.0.0.1')
")"
RTSP_BASE="rtsp://${API_HOST}:8554"

python3 - "$CONFIG_DIR/config.json" "$API" "$RTSP_BASE" \
    "$MQTT_HOST" "$MQTT_PORT" "$MQTT_USERNAME" "$MQTT_PASSWORD" \
    "${IPS[@]}" "${DIDS[@]}" "${MODELS[@]}" "${USER_IDS[@]}" "${STREAMS[@]}" <<'PY'
import json, os, sys

args = sys.argv[1:]
path, api, rtsp_base = args[0], args[1], args[2]
mqtt_host, mqtt_port, mqtt_username, mqtt_password = args[3:7]

# The lists come in as one argument each, in the order ips, dids, models,
# user ids, streams. A missing entry is an empty string.
rest = args[7:]
count = len(rest) // 5
ips, dids, models, user_ids, streams = rest[:count], rest[count:count * 2], \
    rest[count * 2:count * 3], rest[count * 3:count * 4], rest[count * 4:]

entries = []
for index in range(count):
    ip = ips[index].strip()
    did = dids[index].strip()
    model = models[index].strip()
    user_id = user_ids[index].strip()
    if not (ip and did and model and user_id):
        print(f"ERROR: a camera is missing ip, did, model or user_id: {ip!r}",
              file=sys.stderr)
        sys.exit(1)
    stream = streams[index].strip() or f"xiaomi_cam{did}"
    entries.append({
        "camera": {
            "ip": ip,
            "did": did,
            "model": model,
            "user_id": user_id,
            "transport": "tcp",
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
    })

# One camera uses the flat layout, several use the list layout. The refresher
# reads both.
if len(entries) == 1:
    cfg = {"camera": entries[0]["camera"], "instances": entries[0]["instances"]}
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
print("  " + path)
print(f"  {len(entries)} camera(s)")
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
