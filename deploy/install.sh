#!/usr/bin/env bash
# Install the Xiaomi / go2rtc offline refresher on a Linux host.
#
#   curl -fsSL https://raw.githubusercontent.com/lastdanger01/xiaomi-go2rtc-offline/main/deploy/install.sh | bash
#
# or, to install into a chosen directory:
#
#   deploy/install.sh /opt/xiaomi-go2rtc-offline
#
# The script installs the refresher, its schedule and the setup wizard.
# It never writes the Xiaomi password anywhere: the account is logged in
# through go2rtc's own API.
set -euo pipefail

REPO="https://github.com/lastdanger01/xiaomi-go2rtc-offline.git"
BRANCH="main"
DEFAULT_BRANCH="master"
INSTALL_DIR="${1:-$HOME/.local/share/xiaomi-go2rtc-offline}"
CONFIG_DIR="${XIAOMI_CONFIG_DIR:-$HOME/.config/xiaomi-go2rtc-offline}"
GO2RTC_API="${GO2RTC_API:-http://127.0.0.1:1984}"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

say "檢查環境"
command -v python3 >/dev/null || die "需要 python3"
command -v git >/dev/null || die "需要 git"
PYV=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
say "python3 $PYV"

# The refresher harvests the signed URL from the go2rtc debug log, so
# go2rtc has to be reachable and running.
if ! curl -fsS -o /dev/null --max-time 5 "$GO2RTC_API/api/config"; then
  die "連不上 go2rtc API ($GO2RTC_API)。先確認 go2rtc 在跑，或用 GO2RTC_API 環境變數指定。"
fi
say "go2rtc API: $GO2RTC_API"

say "取得程式碼"
mkdir -p "$INSTALL_DIR"
if [ -d "$INSTALL_DIR/.git" ]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  # The default branch is "master". Only fall back to "main" if that is
  # what the remote actually has.
  if git ls-remote --exit-code --heads "$REPO" "$DEFAULT_BRANCH" >/dev/null 2>&1; then
    git clone --depth=1 --branch "$DEFAULT_BRANCH" "$REPO" "$INSTALL_DIR"
  else
    git clone --depth=1 --branch "$BRANCH" "$REPO" "$INSTALL_DIR"
  fi
fi

say "安裝設定精靈與刷新腳本"
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"
install -m 0755 "$INSTALL_DIR/scripts/refresh_resolved.py" "$CONFIG_DIR/refresh_resolved.py"
install -m 0755 "$INSTALL_DIR/wizard/setup.py" "$CONFIG_DIR/setup.py"

say "安裝排程"
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  sed "s|%h/.config/xiaomi-go2rtc-offline|$CONFIG_DIR|g" \
      "$INSTALL_DIR/systemd/xiaomi-offline-refresh.service" \
      > "$HOME/.config/systemd/user/xiaomi-offline-refresh.service"
  cp "$INSTALL_DIR/systemd/xiaomi-offline-refresh.timer" \
     "$HOME/.config/systemd/user/xiaomi-offline-refresh.timer"
  systemctl --user daemon-reload
  systemctl --user enable --now xiaomi-offline-refresh.timer
  say "systemd timer 已啟用（每 15 分鐘）"
elif command -v crontab >/dev/null; then
  warn "沒有 systemd user service，改用 crontab"
  LINE="*/15 * * * * /usr/bin/python3 $CONFIG_DIR/refresh_resolved.py -c $CONFIG_DIR/config.json >> $CONFIG_DIR/refresh.log 2>&1"
  { crontab -l 2>/dev/null | grep -v 'refresh_resolved.py' || true; echo "$LINE"; } | crontab -
  say "crontab 已安裝（每 15 分鐘）"
else
  warn "找不到 systemd 與 crontab，請自行安排排程："
  echo "  python3 $CONFIG_DIR/refresh_resolved.py -c $CONFIG_DIR/config.json"
fi

say "接著執行設定精靈（輸入小米帳號／密碼、選擇攝影機）"
echo
python3 "$CONFIG_DIR/setup.py" --api "$GO2RTC_API" --config-dir "$CONFIG_DIR"
RC=$?

echo
if [ "$RC" -eq 0 ]; then
  say "安裝完成"
  echo "  設定:   $CONFIG_DIR/config.json"
  echo "  腳本:   $CONFIG_DIR/refresh_resolved.py"
  echo "  查看狀態: journalctl --user -u xiaomi-offline-refresh.service -n 50"
  echo "  手動刷新: python3 $CONFIG_DIR/refresh_resolved.py -c $CONFIG_DIR/config.json"
else
  warn "設定精靈未完成，稍後可單獨執行："
  echo "  python3 $CONFIG_DIR/setup.py --api $GO2RTC_API --config-dir $CONFIG_DIR"
fi
