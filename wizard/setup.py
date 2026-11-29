#!/usr/bin/env python3
"""Interactive setup for the Xiaomi / go2rtc offline refresher.

The wizard talks to a running go2rtc instance and does three things:

1. Logs the Xiaomi account into go2rtc, so go2rtc stores the account token
   in its own ``xiaomi:`` section. The password is never written to disk by
   this script.
2. Asks go2rtc which cameras the account can see, so the camera IP, device id
   and model do not have to be typed by hand.
3. Writes the refresher config (``config.json``) and installs the schedule.

Run it with no arguments for the interactive flow, or pass the answers as
flags for an unattended run.

    python3 wizard/setup.py
    python3 wizard/setup.py --api http://127.0.0.1:1984 \\
        --username 1234567890 --password secret --camera-ip 192.168.1.50

A Xiaomi login can be interrupted by a captcha image or by a verification
code sent to the phone or the mail. Both are handled: the captcha image is
written to a file and shown, and the verification step asks for the code.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG_DIR = os.path.expanduser("~/.config/xiaomi-go2rtc-offline")
CONFIG_NAME = "config.json"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def log(msg=""):
    print(msg, flush=True)


def fail(msg, code=1):
    print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def ask(prompt, default=None, secret=False):
    if default:
        prompt = f"{prompt} [{default}]"
    if secret:
        import getpass

        value = getpass.getpass(f"{prompt}: ")
    else:
        value = input(f"{prompt}: ").strip()
    if not value and default:
        return default
    return value


def http(method, url, data=None, timeout=30, headers=None):
    """Return (status, body). Never raises on HTTP status codes."""
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return f.status, f.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def api_json(method, url, data=None, timeout=30):
    status, body = http(method, url, data=data, timeout=timeout)
    if status is None:
        raise RuntimeError(body)
    try:
        return status, json.loads(body)
    except Exception:
        return status, body


# --------------------------------------------------------------------------
# step 1 - log the Xiaomi account into go2rtc
# --------------------------------------------------------------------------
def login(api, username, password):
    """Log into the Xiaomi cloud through go2rtc.

    go2rtc keeps the half-finished login state in memory, so the captcha
    and the verification code are posted to the same endpoint.
    """
    endpoint = f"{api}/api/xiaomi"
    status, body = api_json("POST", endpoint, {"username": username, "password": password})

    for _ in range(4):
        if status == 200:
            log("  登入成功")
            return True
        if status != 401:
            fail(f"小米登入失敗 (HTTP {status}): {body}")

        try:
            err = json.loads(body)
        except Exception:
            fail(f"小米登入失敗 (HTTP {status}): {body}")

        if err.get("captcha"):
            path = write_captcha(err["captcha"])
            log(f"  小米要求圖形驗證碼。圖片已存到: {path}")
            code = ask("請輸入圖片中的驗證碼")
            status, body = api_json("POST", endpoint, {"captcha": code})
            continue

        if err.get("verify_phone") or err.get("verify_email"):
            target = err.get("verify_phone") or err.get("verify_email")
            code = ask(f"請輸入送到 {target} 的驗證碼")
            status, body = api_json("POST", endpoint, {"verify": code})
            continue

        fail(f"小米登入失敗 (HTTP {status}): {body}")

    fail("小米登入失敗：驗證步驟太多次未成功")
    return False


def write_captcha(b64):
    """Save the captcha image so the user can open it."""
    path = os.path.join(tempfile.gettempdir(), "xiaomi-captcha.png")
    try:
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))
    except Exception as e:
        fail(f"無法儲存驗證碼圖片: {e}")
    return path


# --------------------------------------------------------------------------
# step 2 - list the cameras of that account
# --------------------------------------------------------------------------
def list_users(api):
    """Return the Xiaomi account ids go2rtc knows.

    go2rtc answers from a Go map, so the order is random. The account id
    is also the key of the ``xiaomi:`` section in the go2rtc config, which
    is the reliable way to find out which id the login just produced.
    """
    status, body = http("GET", f"{api}/api/config")
    if status == 200:
        ids = []
        in_xiaomi = False
        for line in body.split("\n"):
            if line and not line[0].isspace():
                in_xiaomi = line.strip().startswith("xiaomi:")
                continue
            if in_xiaomi and line.strip():
                key = line.strip().split(":")[0].strip().strip("'\"")
                if key:
                    ids.append(key)
        if ids:
            return ids
    status, body = api_json("GET", f"{api}/api/xiaomi")
    if status != 200 or not isinstance(body, list):
        return []
    return [str(u) for u in body]


def list_cameras(api, user_id):
    status, body = api_json("GET", f"{api}/api/xiaomi?id={urllib.parse.quote(user_id)}")
    if status != 200 or not isinstance(body, dict):
        return []
    out = []
    for src in body.get("sources") or []:
        url = src.get("url") or ""
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        host = urllib.parse.urlsplit(url).hostname
        if not host:
            continue
        out.append({
            "name": src.get("name") or "",
            "info": src.get("info") or "",
            "ip": host,
            "did": q.get("did", ""),
            "model": q.get("model", ""),
        })
    return out


def parse_selection(raw, cameras):
    """Turn the answer of the camera question into a list of cameras.

    The answer is a list of numbers, "1,3" for example, or "all" for every
    camera. Several cameras can be picked, because a Xiaomi account usually
    holds more than one camera and every camera needs its own signature.
    """
    raw = (raw or "").strip().lower()
    if raw in ("", "all", "a", "*"):
        return list(cameras)

    picked = []
    for part in raw.replace("，", ",").replace(" ", ",").split(","):
        if not part:
            continue
        try:
            index = int(part)
        except ValueError:
            fail(f"無效的選擇: {part}")
        if index < 1 or index > len(cameras):
            fail(f"無效的選擇: {part}")
        if cameras[index - 1] not in picked:
            picked.append(cameras[index - 1])
    if not picked:
        fail(f"無效的選擇: {raw}")
    return picked


def pick_cameras(cameras, wanted_ips):
    """Return the cameras the user wants to configure.

    ``wanted_ips`` is a list of addresses, either given on the command line
    or picked by number. Every camera of the list gets its own entry in the
    config, because each of them needs its own signature.
    """
    if wanted_ips:
        picked = []
        for wanted in wanted_ips:
            match = None
            for c in cameras:
                if c["ip"] == wanted:
                    match = c
                    break
            if match is None:
                # The camera is reachable on another address than the cloud
                # reports. Keep the cloud device id and model, but use the
                # local address.
                for c in cameras:
                    if c["did"] == wanted:
                        match = dict(c)
                        match["ip"] = wanted
                        break
            if match is None:
                log(f"  雲端清單裡沒有 {wanted}，將以手動輸入為準")
                continue
            if match not in picked:
                picked.append(match)
        return picked

    if not cameras:
        return []

    log("")
    log("  帳號下的攝影機:")
    for i, c in enumerate(cameras, 1):
        log(f"   {i}. {c['name'] or '(未命名)'}  ip={c['ip']}  did={c['did']}  model={c['model']}")
    log("")
    log("  可以複選：用逗號分隔編號（例如 1,3），或輸入 all 選全部。")
    raw = ask("要設定哪幾台（編號）", "all")
    return parse_selection(raw, cameras)


# --------------------------------------------------------------------------
# step 3 - write the refresher config
# --------------------------------------------------------------------------
def stream_name_for(cam):
    """Return the go2rtc stream name of one camera.

    The did is used, because a camera changes its IP over time and the name
    would follow it.
    """
    did = cam.get("did")
    if did:
        return f"xiaomi_cam{did}"
    ip = cam.get("ip") or ""
    tail = ip.rsplit(".", 1)[-1]
    return f"xiaomi_cam{tail}" if tail.isdigit() else "xiaomi_cam"


def build_config(cams, api, rtsp_base, streams):
    """Build the refresher config for the selected cameras.

    The multi-camera layout is used as soon as more than one camera is
    selected. The refresher reads both layouts, so an older config keeps
    working.
    """
    entries = []
    for cam, stream in zip(cams, streams):
        entries.append({
            "camera": {
                "ip": cam["ip"],
                "did": cam["did"],
                "model": cam["model"],
                "user_id": cam["user_id"],
                "transport": cam.get("transport", "tcp"),
            },
            "instances": [
                {
                    "name": "go2rtc-main",
                    "api": api,
                    "rtsp": rtsp_base,
                    "stream": stream,
                    "tutk_owner": True,
                }
            ],
        })

    if len(entries) == 1:
        entry = entries[0]
        return {
            "camera": entry["camera"],
            "instances": entry["instances"],
        }
    return {"cameras": entries}


def existing_streams_by_did(api):
    """Return the did of every camera go2rtc already serves.

    The name of a stream says nothing about which camera it serves, and a
    camera changes its IP over time. The did is the stable identity, so it is
    what the lookup is based on.
    """
    status, body = http("GET", f"{api}/api/config")
    if status != 200:
        return {}
    found = {}
    current = None
    for line in body.split("\n"):
        match = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
        if match:
            current = match.group(1)
            continue
        if not current or not line.strip().startswith("- "):
            continue
        did = re.search(r"[?&]did=(\d+)", line)
        if did and did.group(1) not in found:
            found[did.group(1)] = current
    return found


def ensure_stream(api, cam, stream):
    """Register the camera in go2rtc if it is not there yet.

    A camera go2rtc already serves keeps its stream. The existing stream may
    carry a resolved signature that another tool maintains, and rewriting it
    would throw that signature away. It would also open a second direct
    connection to a camera that only accepts one.
    """
    by_did = existing_streams_by_did(api)
    existing = by_did.get(cam.get("did"))
    if existing:
        log(f"  go2rtc 已有這台相機的 stream '{existing}'，沿用現有設定")
        return existing

    cloud = (f"xiaomi://{cam['user_id']}:cn@{cam['ip']}"
             f"?did={cam['did']}&model={cam['model']}")
    status, body = api_json(
        "PUT", f"{api}/api/streams",
        {"name": stream, "src": cloud},
    )
    if status == 200:
        log(f"  已在 go2rtc 建立 stream '{stream}'")
        return stream
    log(f"  建立 stream '{stream}' 失敗 (HTTP {status}): {body}")
    return stream


def check_log_level(api):
    status, body = http("GET", f"{api}/api/config")
    if status != 200:
        log("  無法讀取 go2rtc 設定，略過 log level 檢查")
        return
    level = ""
    in_log = False
    for line in body.split("\n"):
        if line and not line[0].isspace():
            in_log = line.strip().startswith("log:")
            continue
        if in_log and "level:" in line:
            level = line.split("level:", 1)[1].strip().strip("\"'")
            break
    if level.lower() in ("debug", "trace"):
        log(f"  go2rtc log level = {level}（可 harvest）")
    else:
        log("")
        log(f"  ⚠ go2rtc 的 log level 是 '{level}'，harvest 需要 debug 或 trace。")
        log("    請把 go2rtc.yaml 改成：")
        log("      log:")
        log("        level: debug")
        log("    然後重啟 go2rtc。")


# --------------------------------------------------------------------------
# step 4 - install the schedule
# --------------------------------------------------------------------------
def install_systemd(config_dir, repo_dir):
    unit_src = os.path.join(repo_dir, "systemd", "xiaomi-offline-refresh.service")
    timer_src = os.path.join(repo_dir, "systemd", "xiaomi-offline-refresh.timer")
    if not (os.path.exists(unit_src) and os.path.exists(timer_src)):
        log("  找不到 systemd unit 檔，略過排程安裝")
        return False
    dest = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(dest, exist_ok=True)
    for src in (unit_src, timer_src):
        shutil.copy(src, dest)
        # The unit points at the config path of this machine.
        text = open(src, encoding="utf-8").read()
        text = text.replace("%h/.config/xiaomi-go2rtc-offline", config_dir)
        text = text.replace("/root/.config/xiaomi-go2rtc-offline", config_dir)
        open(os.path.join(dest, os.path.basename(src)), "w", encoding="utf-8").write(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now",
                    "xiaomi-offline-refresh.timer"], check=False)
    log("  已安裝 systemd timer（每 15 分鐘）")
    return True


def install_crontab(config_dir, repo_dir):
    """Fallback schedule for hosts without systemd user services."""
    script = os.path.join(repo_dir, "scripts", "refresh_resolved.py")
    if not os.path.exists(script):
        log("  找不到 refresh_resolved.py，略過 crontab 安裝")
        return False
    line = (f"*/15 * * * * /usr/bin/python3 {script} "
            f"-c {config_dir}/{CONFIG_NAME} >> {config_dir}/refresh.log 2>&1")
    try:
        current = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    except Exception:
        current = ""
    lines = [ln for ln in current.split("\n")
             if "refresh_resolved.py" not in ln and ln.strip()]
    lines.append(line)
    proc = subprocess.run(["crontab", "-"], input="\n".join(lines),
                          text=True, capture_output=True)
    if proc.returncode == 0:
        log("  已安裝 crontab（每 15 分鐘）")
        return True
    log(f"  crontab 安裝失敗: {proc.stderr.strip()}")
    return False


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://127.0.0.1:1984",
                    help="go2rtc API 位址 (預設 http://127.0.0.1:1984)")
    ap.add_argument("--username", help="小米帳號")
    ap.add_argument("--password", help="小米密碼")
    ap.add_argument("--camera-ip", action="append", default=[],
                    help="攝影機 IP（雲端回報不同時用這個覆蓋）。可重複指定多台。")
    ap.add_argument("--rtsp", help="go2rtc RTSP 位址 (預設由 API 位址推導)")
    ap.add_argument("--stream", action="append", default=[],
                    help="go2rtc stream 名稱。可重複指定多台，對應 --camera-ip 的順序。")
    ap.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                    help=f"設定目錄 (預設 {DEFAULT_CONFIG_DIR})")
    ap.add_argument("--no-schedule", action="store_true", help="不安裝排程")
    ap.add_argument("--no-stream", action="store_true", help="不在 go2rtc 建立 stream")
    ap.add_argument("--detect-only", action="store_true",
                    help="只輸出偵測到的相機資訊（user_id/did/model），不做任何變更")
    args = ap.parse_args()

    api = args.api.rstrip("/")
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    log("== 小米攝影機 / go2rtc 本地化設定 ==")
    log(f"  go2rtc API: {api}")

    status, _ = http("GET", f"{api}/api/config")
    if status != 200:
        fail(f"連不上 go2rtc API ({api})，HTTP {status}")

    # --- detect only: report what go2rtc already knows ---
    if args.detect_only:
        users = list_users(api)
        if not users:
            fail("go2rtc 沒有任何小米帳號")
        user_id = users[-1]
        cams = list_cameras(api, user_id)
        picked = pick_cameras(cams, args.camera_ip) if (cams or args.camera_ip) else []
        print(f"user_id={user_id}")
        for cam in picked:
            print(f"did={cam['did']}")
            print(f"model={cam['model']}")
            print(f"ip={cam['ip']}")
        return 0

    # --- 1. account ---
    log("")
    log("-- 小米帳號 --")
    username = args.username or ask("小米帳號（手機號或信箱）")
    password = args.password or ask("小米密碼", secret=True)
    if not login(api, username, password):
        fail("小米登入失敗")

    users = list_users(api)
    if not users:
        fail("go2rtc 沒有列出任何小米帳號，請確認剛才的登入結果")
    if len(users) > 1:
        log(f"  go2rtc 已知帳號: {', '.join(users)}")
    # The account that was just logged in is the one go2rtc now knows.
    user_id = users[-1]
    log(f"  帳號 ID: {user_id}")

    # --- 2. cameras ---
    log("")
    log("-- 攝影機 --")
    cameras = list_cameras(api, user_id)
    picked = pick_cameras(cameras, args.camera_ip)

    if not picked and args.camera_ip:
        # The cloud list does not know the camera, so it is set up by hand.
        for ip in args.camera_ip:
            did = ask(f"裝置 ID (did) [{ip}]")
            model = ask(f"型號 (model，例如 chuangmi.camera.ipc019) [{ip}]")
            picked.append({"name": "", "ip": ip, "did": did, "model": model})

    if not picked:
        fail("沒有選到任何攝影機")

    for cam in picked:
        log(f"  選到: {cam['name'] or '(未命名)'}  ip={cam['ip']}  model={cam['model']}")
        cam["user_id"] = user_id

    rtsp_base = args.rtsp
    if not rtsp_base:
        host = urllib.parse.urlsplit(api).hostname or "127.0.0.1"
        port = urllib.parse.urlsplit(api).port or 1984
        rtsp_base = f"rtsp://{host}:{8554 if port == 1984 else port}"

    # --- 3. go2rtc side ---
    log("")
    log("-- go2rtc --")
    streams = []
    for index, cam in enumerate(picked):
        stream = args.stream[index] if index < len(args.stream) else stream_name_for(cam)
        if not args.no_stream:
            stream = ensure_stream(api, cam, stream)
        streams.append(stream)
    check_log_level(api)

    # --- 4. config ---
    config_dir = os.path.abspath(os.path.expanduser(args.config_dir))
    os.makedirs(config_dir, exist_ok=True)
    cfg_path = os.path.join(config_dir, CONFIG_NAME)
    cfg = build_config(picked, api, rtsp_base, streams)
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(cfg_path, 0o600)
    log("")
    log(f"  已寫入 {cfg_path}")

    # Copy the refresher next to the config so the schedule has a stable path.
    script_src = os.path.join(repo_dir, "scripts", "refresh_resolved.py")
    script_dst = os.path.join(config_dir, "refresh_resolved.py")
    if os.path.exists(script_src):
        shutil.copy(script_src, script_dst)
        os.chmod(script_dst, 0o700)

    # --- 5. schedule ---
    if not args.no_schedule:
        log("")
        log("-- 排程 --")
        if not install_systemd(config_dir, repo_dir):
            install_crontab(config_dir, repo_dir)

    log("")
    log("完成。試跑一次：")
    log(f"  python3 {config_dir}/refresh_resolved.py -c {cfg_path} --dry-run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
