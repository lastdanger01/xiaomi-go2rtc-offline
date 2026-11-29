# xiaomi-go2rtc-offline

Make a Xiaomi camera work in go2rtc **without internet**, and keep it working
that way automatically.

Two problems are solved here:

1. **Video dies when the WAN drops.** go2rtc's normal Xiaomi source resolves the
   P2P signature against Xiaomi cloud on *every* dial, so the moment the uplink
   fails the camera is unreachable. A **resolved** source carries the signature
   inline and never touches the cloud.
2. **The signature expires.** A resolved source is not permanent, so it has to
   be refreshed on a timer. This repo ships a refresher and a systemd timer.

Two-way audio (backchannel) needs no separate mechanism: the speaker channel
rides the same session and the same shared key, so a refreshed signature keeps
talk working offline too.

## How it works

```
                 Xiaomi cloud (api.io.mi.com)
                        |  only used to mint a signature
                        v
   go2rtc instance  --->  xiaomi://ip?client_private=..&sign=..   [resolved]
        |                      ^ never touches the cloud
        |                      |
        |            refresh_resolved.py harvests it from the
        |            go2rtc debug log and pushes it straight back
        |
        +----> Xiaomi camera  (private TUTK P2P over UDP)
```

Source order is what makes this work. go2rtc tries the sources of a stream in
order and falls through on failure:

```yaml
streams:
  xiaomi_cam:
    - xiaomi://<ip>?client_private=..&sign=..&vendor=tutk   # resolved: offline capable
    - xiaomi://<user>:<region>@<ip>?did=..&model=..          # cloud: can mint a fresh signature
```

The **resolved** source must stay **first**. The cloud source is kept as a
later fallback because it can obtain a new signature once the WAN returns.

## Requirements

- go2rtc **1.9.13+** (the Xiaomi `miss` protocol and its backchannel landed in
  v1.9.13; tested on 1.9.15)
- `ffmpeg` and `ffprobe` on the host running go2rtc
  (the refresher falls back to a plain-socket RTSP `DESCRIBE` when `ffprobe`
  is missing, so a bare container still works)
- Python 3.8+
- The camera reachable on the LAN

## Quick start

The setup wizard does the whole thing: it logs the Xiaomi account into
go2rtc, lists the cameras of that account, writes the refresher config and
installs the schedule.

On a Linux host that runs go2rtc:

```bash
curl -fsSL https://raw.githubusercontent.com/lastdanger01/xiaomi-go2rtc-offline/master/deploy/install.sh | bash
```

The installer clones this repo, drops the refresher and the wizard into
`~/.config/xiaomi-go2rtc-offline/`, installs a systemd timer (or a crontab
entry) and then starts the wizard.

You will be asked for:

- the Xiaomi account and password
- which cameras to use

The camera's IP, device id and model are read back from go2rtc, so normally
you only have to pick the cameras from a list. **Several cameras can be
picked**: answer with the numbers separated by commas (`1,3`) or with `all`
for every camera of the account. If a camera is reachable on a different
address than the cloud reports, enter that address instead and the device id
and model are still filled in for you.

The password is only sent to go2rtc's own Xiaomi login endpoint. It is never
written to disk by the wizard.

Every camera gets its own config entry, because each of them needs its own
signature. The stream name is derived from the device id
(`xiaomi_cam<did>`), because a camera changes its IP over time and a name
built from the IP would follow it.

A camera that go2rtc already serves keeps its stream: the wizard finds it by
device id and leaves it alone, so no second direct connection is opened to a
camera that only accepts one.

### Inside Home Assistant

To install it on a Home Assistant host without touching the HA
configuration, run this from the SSH add-on:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/lastdanger01/xiaomi-go2rtc-offline/master/deploy/install_ha.sh)"
```

It writes `/config/xiaomi-go2rtc-offline/`, fills in the camera addressing
from the go2rtc add-on, and appends an automation to `/config/automations.yaml`
that runs the refresher every 15 minutes. The original `automations.yaml` is
backed up first.

Several cameras can be configured: give the addresses separated by spaces or
commas, and the installer fills in the device id and model of each one.

The add-on itself reads the `cameras` option, which holds a JSON list:

```json
[{"ip":"192.168.31.158","did":"309483277","model":"chuangmi.camera.ipc019","user_id":"1793992516"},
 {"ip":"192.168.31.161","did":"259917631","model":"mijia.camera.v3","user_id":"1793992516","stream":"xiaomi_cam161"}]
```

The single-camera options (`camera_ip`, `camera_did`, `camera_model`,
`camera_user_id`, `stream_name`) still work and are used when `cameras` is
empty.

## Manual setup

### 1. Point go2rtc at the camera

```yaml
# go2rtc.yaml
log:
  level: debug          # required so the refresher can harvest the resolved URL
api:
  listen: ":1984"
rtsp:
  listen: ":8554"
streams:
  xiaomi_cam: xiaomi://<user_id>:cn@<camera_ip>?did=<did>&model=<model>
xiaomi:
  <user_id>: V1:<passToken>
```

`log.level: debug` is what makes the harvest possible - an instance at `info`
never logs the resolved URL.

### 2. Configure the refresher

```bash
mkdir -p ~/.config/xiaomi-go2rtc-offline
cp config.example.json ~/.config/xiaomi-go2rtc-offline/config.json
$EDITOR ~/.config/xiaomi-go2rtc-offline/config.json
```

The config holds **addressing only** - camera IP, device id, model, account id
and the go2rtc instances to update. It holds no secrets: the resolved URL is
harvested from the go2rtc debug log at runtime and pushed straight back into
the running instances, so it is never written to disk.

### Several cameras

For an account with more than one camera, use the list layout:

```bash
cp config.example.multi.json ~/.config/xiaomi-go2rtc-offline/config.json
```

```json
{
  "cameras": [
    {
      "camera": {"ip": "192.168.0.100", "did": "000000000",
                 "model": "chuangmi.camera.ipc019",
                 "user_id": "0000000000", "transport": "tcp"},
      "instances": [{"name": "go2rtc-main", "api": "http://127.0.0.1:1984",
                     "rtsp": "rtsp://127.0.0.1:8554",
                     "stream": "xiaomi_cam000000000", "tutk_owner": true}]
    },
    {
      "camera": {"ip": "192.168.0.101", "did": "111111111",
                 "model": "mijia.camera.v3",
                 "user_id": "0000000000", "transport": "udp"},
      "instances": [{"name": "go2rtc-main", "api": "http://127.0.0.1:1984",
                     "rtsp": "rtsp://127.0.0.1:8554",
                     "stream": "xiaomi_cam111111111", "tutk_owner": true}]
    }
  ]
}
```

Every camera carries its own `instances`, because each of them needs its own
signature. The single-camera layout above keeps working unchanged.

### 3. Run it once

```bash
python3 scripts/refresh_resolved.py --dry-run   # harvest only, write nothing
python3 scripts/refresh_resolved.py             # harvest and apply
```

You should see the resolved source land in front of the cloud source:

```
harvested resolved URL (len 425) from go2rtc-main, resolved at 2026-11-25 19:34:04
  go2rtc-main    xiaomi_cam           <- [resolved, cloud] : 200
```

### 4. Schedule it

Signature lifetime has been measured at **more than 4 hours**, so refreshing
every 30 minutes leaves a large margin.

```bash
cp systemd/xiaomi-go2rtc-refresh.service systemd/xiaomi-go2rtc-refresh.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now xiaomi-go2rtc-refresh.timer
systemctl --user list-timers | grep xiaomi
```

Verify that it really ran, rather than trusting the timer:

```bash
systemctl --user status xiaomi-go2rtc-refresh.service
journalctl --user -u xiaomi-go2rtc-refresh.service -n 50
```

## Verifying it is really offline capable

Do not trust "the picture works" - the cloud fallback would hide a broken
resolved source. Block the cloud endpoint and test again:

```bash
printf '127.0.0.1 api.io.mi.com\n' | sudo tee -a /etc/hosts   # remember to undo
curl -s -o /dev/null -w '%{http_code}\n' https://api.io.mi.com/app/device_list   # 000 = blocked
ffprobe -v error -rtsp_transport tcp -i "rtsp://<go2rtc>:8554/xiaomi_cam" \
  -show_entries stream=codec_name,width,height -of csv=p=0
```

Restore `/etc/hosts` afterwards.

## Two-way audio (backchannel)

```bash
# Safe test: digital silence, no audible sound
python3 scripts/talk.py --silence 3

# Play a real file
python3 scripts/talk.py /path/to/song.mp3
```

The push is a single API call:

```
POST /api/streams?dst=<stream>&src=ffmpeg:<url>#audio=pcma/8000#input=file
```

go2rtc decodes it with ffmpeg and pushes it into the camera's speaker channel
over the same P2P session that carries the video.

### Read this before trusting the output

- **`sendonly` is not proof of a speaker.** go2rtc declares a `sendonly` audio
  media on the Xiaomi producer unconditionally. Cameras without a speaker
  still advertise it. `talk.py` reports the bytes that actually reached the
  backchannel; if that counter stays at zero, the camera has no usable speaker
  no matter what the protocol claims.
- **Use `pcma/8000`.** go2rtc's Xiaomi backchannel hardcodes the frame size to
  `8000 * 0.040` bytes (an 8-bit 8 kHz assumption), while the camera's
  microphone may run at 16 kHz. go2rtc's ffmpeg producer lists `PCMA/16000`
  *before* `PCMA/8000` and media matching takes the first hit, so a 16 kHz
  camera receives 16 kHz content cut into 8 kHz frames - it plays back at half
  speed and sounds detuned. Forcing `pcma/8000` avoids that.
- **The camera must accept a raw audio-only source.** go2rtc's ffmpeg producer
  refuses sources with a video track or with more than one audio track, hence
  the `#audio=...#input=file` parameters.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `FAIL: no resolved URL available` | No instance at `log.level: debug`, or the camera did not dial. Check `journalctl` / go2rtc log for `xiaomi: dial`. |
| Cloud error `miss_get_vendor: connection refused` | That source is the cloud fallback and the WAN is down. Expected when offline; the resolved source above it should be serving. |
| Picture works but is not offline capable | The resolved source is not first, or was never applied. Run the refresher and check the stream order. |
| `backchannel bytes sent: 0` | No bytes reached the speaker channel. The camera may have no speaker, or the model may not implement the backchannel. |
| Talk sounds slow or detuned | Sample rate mismatch. Use `--audio pcma/8000` (the default). |
| Refreshed but the stream still fails | The camera moved (DHCP). Update `camera.ip` in the config. |

## Security notes

- The refresher stores **no credentials**. It reads the go2rtc debug log and
  writes back to the go2rtc API. The only local file is your own config, which
  contains addressing, not secrets.
- The go2rtc debug log contains the resolved signature. Treat the log as
  sensitive and keep log level `debug` only as long as it is needed - but note
  that harvesting requires it. If the log is exposed, the signature is exposed.
- `config.json` is git-ignored. Only `config.example.json` is committed.
- Run `python3 tools/scan_secrets.py` before publishing anything.

## License

MIT
