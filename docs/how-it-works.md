# How it works

## The problem

`go2rtc`'s built-in `xiaomi://` source resolves the camera's P2P (TUTK) address
against the Xiaomi cloud **every time a client connects**. If the WAN is down, or
the Xiaomi cloud is unreachable, the camera cannot be reached at all - even from
inside your own LAN. That defeats the point of having a local camera.

## The trick: the signed URL already contains everything

When go2rtc successfully resolves a Xiaomi camera, it prints a "resolved" URL
into its debug log:

```
xiaomi://<camera_ip>?client_private=<hex>&sign=<hex>&vendor=tutk
```

That URL carries the camera address **and** the pre-computed session key. It does
not need the cloud to work - it is a complete, self-contained description of how
to talk to the camera over local P2P/UDP.

So: harvest the resolved URL once, keep it, and push it back into go2rtc
whenever it expires.

## The source chain

go2rtc tries the sources of a stream in order and uses the first one that works:

```yaml
xiaomi_cam:
  - xiaomi://<ip>?client_private=..&sign=..&vendor=tutk   # resolved - offline capable
  - xiaomi://<user>:<region>@<ip>?did=..&model=..          # cloud - can mint a fresh signature
  - rtsp://<bridge>:8555/xiaomi_cam_tcp                    # bridge - another host's go2rtc
```

- **resolved** - works with the WAN unplugged. This is the offline path.
- **cloud** - the normal go2rtc source. Kept as a fallback so the camera keeps
  working after the WAN comes back (and so a fresh signature can be minted).
- **bridge** - a second go2rtc instance on another host, used as a last resort.

Because the resolved source comes first, the cloud is never contacted in normal
operation. That is also why the "is it really offline?" test works: point
`api.io.mi.com` at `127.0.0.1` and confirm the camera still streams.

## The refresher

`scripts/refresh_resolved.py` does the whole cycle:

1. Ask the cloud for a fresh signed URL (via the configured Xiaomi account).
2. Write that URL into every configured go2rtc instance through its HTTP API
   (`PUT /api/streams`).
3. Publish a status payload to MQTT so Home Assistant can show whether the
   offline path is currently healthy.

It runs every 15 minutes from a systemd timer.

**The signature lives about two hours, not four.** A signature minted at 19:01
still worked at 20:43 and was dead by 21:33; the next one worked immediately.
A 30 minute refresh interval is too close to the edge, so use 15 minutes.

**Measure the age of the signature, not the age of the last dial.** go2rtc logs
the same signature again on every reconnect, so "time since the last dial" is
always zero. Track the first time each signature appeared in the log instead
(group by `client_private`).

### The deadlock, and the self-heal

Harvesting the signature depends on go2rtc successfully dialling the camera.
When the signature dies, the dial fails, so no fresh signature ever appears in
the log, so the harvest stays empty. The camera is then dark for hours and the
only symptom is "no picture" - the refresher cannot tell a dead signature from
a broken setup.

The refresher therefore falls back to the **cloud** source when the harvested
signature is missing or older than 90 minutes. The cloud source mints a fresh
signature by itself, so the camera comes back and the next round harvests the
new signature normally.

The status sensor reports three states:

| state   | meaning                                                       |
|---------|---------------------------------------------------------------|
| `ok`    | the signature is fresh and every instance accepted the write  |
| `warn`  | the signature is healing (cloud fallback) or is about to die   |
| `error` | an instance rejected the write, or a preload could not be set |

`warn` appears **before** the camera goes dark, so a signature that is about
to expire is visible in Home Assistant instead of showing up later as a
mysterious outage.

### One TUTK owner

The camera accepts a single TUTK session. Only the instance marked
`"tutk_owner": true` may dial it directly; every other instance pulls the
picture over RTSP from that owner. Two direct dials fight each other for the
camera and both end up failing.

### The config file is written back by go2rtc

`PUT /api/streams` does not only change the running stream: go2rtc also
**patches its own YAML config** through `pkg/yaml.Patch`. That patcher cannot
handle a sequence whose items sit at the same indent as their key:

```yaml
streams:
  xiaomi_cam:        # <-- this form breaks the patcher
  - rtsp://...
```

With that layout every `PUT /api/streams` fails with
`yaml: line N: did not find expected key` and the stream can never be
updated. Indent the sequence items by two extra spaces:

```yaml
streams:
  xiaomi_cam:
    - rtsp://...
```

go2rtc rewrites the file on every write, so the indentation has to be right
from the start.

## Two-way talk

Talk-back rides the same P2P session and the same session key as the video, so
it becomes offline-capable at the same time - no extra work needed.

`scripts/talk.py` pushes a WAV file to the camera speaker over the go2rtc
backchannel.

**Two things bite here, and one of them is an upstream crash.**

1. The clock rate has to match the camera. `chuangmi.camera.ipc019` has a
   **PCMA/16000** backchannel, while the Home Assistant `media_player` setting
   `audio: pcma` makes ffmpeg use `-ar:a 8000`. A clock rate mismatch is
   rejected by go2rtc with `can't find consumer`. Use `audio: pcma/16000` for
   this camera; the Tapo cameras are 8 kHz and stay on `pcma`.

2. go2rtc 1.9.15 **panics** when PCMA audio is pushed to a Xiaomi camera
   (upstream is unfixed, `pkg/tutk/session16.go` and `master` are identical):

   ```
   panic: runtime error: slice bounds out of range [6:0]
     pkg/tutk.(*Session16).SessionWrite
     pkg/xiaomi/miss.(*Client).WriteAudio
     pkg/xiaomi/miss.(*Producer).AddTrack.func2
   ```

   `pkg/xiaomi/miss/backchannel.go` hardcodes 320 bytes per frame (as if 8 kHz),
   but a 16 kHz camera needs 640. The wrong frame length makes the outgoing
   message too short, and `SessionWrite` writes `buf[6:]` out of range.

   The symptom is the whole go2rtc instance dying (`Exited (2)`, port 1984
   refusing connections) while the supervisor keeps restarting it - so it looks
   like the camera works intermittently. Every camera behind that go2rtc goes
   down with it, not just the Xiaomi one.

   The fix is to build a patched go2rtc image: compute the frame size from
   `track.Codec.ClockRate` in the PCMA branch, and add a length guard in
   `SessionWrite`. Until that is in place, do not push audio to this camera -
   one push takes down go2rtc.

## Home Assistant

The refresher publishes a status sensor over MQTT discovery. Two details that
bite:

- Home Assistant only creates the entity if it receives **both** the discovery
  config and a state payload.
- The MQTT state payload has a **255 character** limit; longer payloads are
  silently dropped. Keep the state payload short and put the detail in the
  attributes.

## Safety

Talk-back makes noise in your home. Only run `talk.py` when you actually want
the camera speaker to play something.
