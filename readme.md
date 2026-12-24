# V720 / Naxclow IP cameras — local Raspberry Pi gateway

Use a Naxclow-family Wi-Fi camera (V720 app, `Nax_*` AP) **without the cloud
app**: a Raspberry Pi 5 joins the camera's own Wi-Fi AP and serves a local
page with live view, snapshots, clips, PTZ and event capture on your LAN.
Tested with a PTZ 1080p model, FW `202509111709`, streaming 640x480 MJPEG +
snapshots over `192.168.169.1:6123`.

## What it does

- **Live + snapshots + sound**: MJPEG live view, one-click JPEG save, 10s manual
  H.264 clips, and live sound (`scripts/ap_gateway.py` on LAN port `8090`).
  Sound is off until you turn it on. It shares the live session, so it needs
  no second camera connection.
  Reduce noise in Settings (on by default) filters what you hear, not recordings.
- **Hold-to-talk**: hold the microphone button on the Live tab to speak
  through the camera's speaker over the active live session (requires HTTPS
  or localhost; see [`docs/npm-cam-route.md`](docs/npm-cam-route.md)).
- **Event capture** (facewatch): motion gate + YuNet face detection, saving
  **shots** (best-of-burst) or recording **clips** per event, or off.
  Trigger on motion, faces, or both, all tunable live from the page.
- **Telegram alerts**: motion photo to your phone inside a night window
  (default 00–05 Córdoba) with cooldown anti-spam and a test button
- **Recordings**: saved shots, clips and SD files grouped by day, with labels.
  Filters are All, Faces, Clips, Photos, Manual, Automatic and From SD, plus
  a day filter and sort. Click a tile to open it. Tick its checkbox to select
  it for download or delete. The list refreshes on its own about every 10
  seconds when nothing is selected.
- **PTZ + night vision**: D-pad controls with a settable move step, manual IR
  LED, and keyboard movement. With the pad focused, the arrow keys
  move the camera.
- **SD card**: pick a day on the month calendar, list its minute-files, and
  save a file to the Pi (transcoded to playable mp4 when transcoding succeeds)
- **Robustness**: single viewer at a time (every session closes video on
  release), auto-reconnect with backoff, drain-resync against wedged control,
  retransmission confirms every ~100 ms, orphan temp-file sweep on boot.
  Live view retries three times quickly, then about every 10 seconds while the
  camera is free, so the picture comes back by itself.
  A frozen viewer loses the camera after 15 seconds, and a background tab
  gives it back after a minute unless sound is on.
- systemd unit + Nginx Proxy Manager route with auth (e.g. `http://camara.lan/`)
- No cloud, no app, no DNS hijack needed in AP-direct mode

## Screenshots

Screenshots use drawn scenes from a simulated camera. Design rules for the
page are in [`DESIGN.md`](DESIGN.md).

![Live view with Save snapshot, Record 10 s, sound, Reload live and Settings buttons, and the movement pad over the lower right corner of the picture](docs/images/live.png)

| Recordings | Settings side panel |
|---|---|
| ![Recordings tab with All, Faces, Clips, Photos, Manual, Automatic and From SD filters, a day filter, sort, and tiles grouped by day](docs/images/recordings.png) | ![Settings side panel open next to the Live view, with Automatic capture, Camera and Telegram alerts sections](docs/images/settings.png) |

![SD card tab with a month calendar for the current month and the file list for the selected day](docs/images/sd-card.png)

![Live, settings, recordings and SD card on a phone](docs/images/phone.png)

## Deploy (Docker, recommended)

The gateway runs as a container with host networking (it must reach the
camera AP subnet `192.168.169.0/24` through the host's `wlan0`):

```bash
# 1. Join the camera AP with wlan0, keep eth0 on your LAN
iw dev wlan0 link            # expect SSID Nax_*
ping -c3 192.168.169.1 && nc -vz 192.168.169.1 6123

# 2. Optional secrets (Telegram alerts need these, nothing else does)
printf 'TELEGRAM_BOT_TOKEN=<from BotFather>\nTELEGRAM_CHAT_ID=<from getUpdates>\n' > docker/telegram.env
# docker/telegram.env is git-ignored; the stack works without it

# 3. Build + run (code is COPYed into the image: rebuild after every change)
#    The version ends in -dirty when tracked files have uncommitted changes.
sudo GATEWAY_VERSION=$(git describe --always --dirty --exclude '*') \
  docker compose -f docker-compose.yml build 2>&1 | tail -1
sudo docker compose -f docker-compose.yml up -d
curl -s http://127.0.0.1:8090/dev/list
```

Message your bot once, then get the chat id with:

```bash
curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates"
```

Full Pi setup (AdGuard DNS rewrite, NPM with auth): [`docs/camara-web.md`](docs/camara-web.md)
and [`docs/npm-cam-route.md`](docs/npm-cam-route.md).

## Manual run (no Docker)

```bash
python3 -m venv /tmp/v720fp && /tmp/v720fp/bin/pip install -r requirements-min.txt
PYTHONPATH=src /tmp/v720fp/bin/python scripts/v720_check.py --frames 3 --out /tmp
file /tmp/frame*.jpg        # expect 640x480 JPEGs
PYTHONPATH=src /tmp/v720fp/bin/python scripts/ap_gateway.py --port 8090
```

## Settings reference

All live-tunable from the settings side panel on the Live tab, no restart.
Persisted to `snapshots/settings.json`.

| Key | Range | Default | What |
|---|---|---|---|
| `facewatch_enabled` | on/off | on | Master switch for event capture |
| `capture_mode` | shots/clips | shots | Save burst shots, record clips, or nothing (off lives in the switch above) |
| `capture_trigger` | motion/faces/both | both | What counts as an event (motion-only skips face detection entirely) |
| `facewatch_interval_sec` | 2–300 | 20 | Seconds between checks |
| `motion_thresh` | 1–100 | 10 | Lower = more sensitive |
| `snap_retention_days` | 0–365 | 7 | Delete saved files older than this. 0 keeps files forever |
| `clip_sec` | 3–60 | 10 | Seconds per auto-clip (clips mode only) |
| `clip_cooldown_sec` | 5–300 | 30 | Min gap between auto-clips |
| `telegram_enabled` | on/off | off | Phone alerts |
| `alert_start_hour` / `alert_end_hour` | 0–23 | 0–5 | Alert window, Córdoba time, overnight wrap |
| `alert_cooldown_sec` | 30–3600 | 300 | Min gap between alerts |
| `night_ir_mode` | off/on | off | IR LED, manual |
| `ptz_step_ms` | 80–1000 | 200 | Milliseconds per D-pad move step |
| `camera_keepalive` | true/false | false | Experimental: 1 s TCP keepalive on the camera connection. Not on the page, applies to the next connection, not shown to help |

## API cheatsheet

Base `http://<pi>:8090`. Recordings auto-refresh; all JSON except media.

- `GET /dev/list` — camera presence and the running `version` (also the docker healthcheck; public)
- `GET /dev/ap-camera/live` — MJPEG stream (single viewer; a second viewer gets `503 camera busy`)
- `GET /dev/ap-camera/audio-live` — live sound as WAV (s16le, 8 kHz mono) from the active live session; `409 {"error":"no-live"}` when nobody watches live
- `POST /dev/ap-camera/talk` — hold-to-talk audio over the active live session: `Content-Type: application/octet-stream`, 8 kHz mono s16le PCM up to 1 s per chunk; requires an active live session and a single talker, 60 s cap; the gateway encodes G.711 A-law (640 B packets, cmd 4)
- `GET /dev/ap-camera/snapshot?save=1` — JPEG, optionally stored
- `POST /dev/ap-camera/clip?seconds=10` — manual 3–60s H.264 recording
- `GET /dev/shots[?day=YYYYMMDD]` — saved recordings list
- `GET /dev/shots/<name>` (+ `/thumb`) — file download
- `DELETE /dev/shots/<name>` — delete a file
- `GET/POST /dev/settings` — runtime config JSON
- `POST /dev/ap-camera/ptz?dir=N&ms=M` — D-pad move; `dir=0` calibrates once
- `POST /dev/ap-camera/ir?on=0|1` — IR LED
- `POST /dev/alerts/test` — Telegram test photo (never changes settings)
- `GET /dev/sd/dates`, `/dev/sd/files`, `POST /dev/sd/download` — SD card

## Tests

Pure-function unit tests, no camera or network needed (HTTP is mocked):

```bash
python3 -m unittest discover -s tests -v
```

Covers alert schedule/cooldown/decision/validation/send-retry, boot sweep,
model-download timeout, live audio streaming, releasing the camera, and `ptz_step_ms` validation
and clamping for the move step. Hardware behavior (burst selection, clip mux,
recording labels) is validated on the Pi per issue acceptance criteria.

Browser checks drive `static/index.html` in headless Chromium against a
simulated camera, never the real one (Node 22+, Chromium, no packages to
install). Name one or two groups to keep a small machine responsive:

```bash
node tests/browser/check.mjs static/index.html              # everything
node tests/browser/check.mjs static/index.html live,retry   # some groups
```

## Layout

| Path | What |
|---|---|
| `scripts/ap_gateway.py` | Gateway: HTTP API + workers (this fork) |
| `scripts/v720_check.py` | Headless camera check (this fork) |
| `scripts/face_probe.py` | YuNet probe over snapshots |
| `src/` | Original reverse-engineered protocol code, **untouched** |
| `static/index.html` | Web page (Live, Recordings, SD card, settings side panel) |
| `DESIGN.md` | Page design rules for `static/index.html` |
| `tests/` | Stdlib unit tests |
| `docker/` | Gateway image + compose stack + (git-ignored) secrets env |
| `systemd/` | Alternative non-Docker unit |
| `docs/` | HOWTOs, protocol notes, research, captures |
| `requirements-min.txt` | Minimal pins for check + gateway |
| `requirements.txt` | Legacy full stack (opencv viewer) |

## Protocol in 30 seconds

TCP `192.168.169.1:6123` with a 20-byte LE framing header, JSON control
(`501` connect, `502` commands like `4` baseinfo / `3` open video / `0` close)
and fragmented JPEG (`250/251/252`) + G.711 audio. The camera stops pushing
unless the client sends retransmission confirms (`605`) every ~100 ms, and a
live cut without `close` wedges control until a camera reset — the gateway
handles both. Details: [`fake_server.md`](fake_server.md) (STA/cloud mode),
[`docs/`](docs/) (fingerprinting, feasibility).

Known quirks of newer firmware (e.g. `202509111709`): only port `6123` open
(no HTTP/RTSP), Wi-Fi scan (`211`) unanswered, SD delete (`412`) and
record-toggle (`209`) ineffective, no-SD boot beep-loop until reset, cold
boot beep-loop until reset. STA/cloud fake-server is a low-priority
follow-up, not part of this setup.

## Troubleshooting

- **Beep-loop after (re)boot**: press the physical reset button once; the
  camera then joins normally. A spontaneous reboot was observed once
  (2026-09-11, cause unknown, with SD present) — the loop itself is the
  known quirk, the reboot is not yet explained.
- **Busy / 503s**: single-session camera. A second live viewer gets
  `503 camera busy` straight away. Live, clips, grabs and SD downloads
  serialize on one lock; whoever arrives second waits, or skips with a log
  line. Close other viewers/tabs first. If live video does
  not start, the page keeps trying about every 10 seconds; Reload live tries
  at once.
- **No live sound**: sound needs an active live feed. Press Reload live, then
  turn sound on. If the page says audio needs live, the live feed is not
  running.
- **Hold-to-talk unavailable / microphone blocked**: browsers only allow the
  microphone on a secure page (`https://` or `http://localhost`), so plain
  `http://<cam-domain>` blocks talking while live view and sound still work.
  Open the HTTPS address (or `http://localhost:8090/` via SSH tunnel) instead;
  see [`docs/npm-cam-route.md`](docs/npm-cam-route.md).
- **Video freezes for seconds and comes back**: usually a weak Wi-Fi link
  (`iw dev wlan0 link` near -65 dBm or worse). If neither end can move, see
  [`docs/usb-wifi-adapter.md`](docs/usb-wifi-adapter.md).
- **Live cut wedges control**: the gateway drains and resyncs automatically;
  a manual camera reset is the last resort.
- **Telegram silent**: check the token/chat in `docker/telegram.env`
  (recreate the container after editing), the alert window/cooldown in
  settings, and use the Send photo button under Test alert — it reports ok/error inline.
- **Recordings empty after auto-capture**: the Recordings tab refreshes
  every ~10s on its own; check the filters (All) and the day filter.

## Credits

Reverse engineering, protocol code in `src/`, APK analysis, `fake_server.md`
and the original README: **intx82 and contributors** —
[github.com/intx82/a9-v720](https://github.com/intx82/a9-v720).
This fork adapts that work to a different same-brand PTZ camera and adds the
headless check, the MJPEG gateway, event capture, clips, Telegram alerts,
the recordings page, PTZ, systemd/Docker integration and docs.
Camera hardware and the V720 app belong to their vendor (Naxclow).
