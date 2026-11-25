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

It runs every 30 minutes from a systemd timer. The signature has been observed
to stay valid for well over 4 hours, so 30 minutes is a comfortable margin.

## Two-way talk

Talk-back rides the same P2P session and the same session key as the video, so
it becomes offline-capable at the same time - no extra work needed.

`scripts/talk.py` pushes a WAV file to the camera speaker over the go2rtc
backchannel.

**Note:** the Xiaomi microphone is PCMA at 16 kHz, while go2rtc 1.9.15's
`pkg/xiaomi/miss/backchannel.go` hardcodes 8 kHz (320 bytes per frame). Feeding
16 kHz audio into that path can play at the wrong speed - expect pitch or speed
distortion until the frame size is corrected. Resample to 8 kHz before playing.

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
