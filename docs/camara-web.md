# Web camera passthrough — Pi HOWTO (one page)

Goal: view the camera in the browser via the `:8090` gateway + this page
(`static/index.html`): live view with sound, snapshots, clips, recordings,
PTZ, event capture and Telegram alerts. Primary deployment is Docker
(`docker-compose.yml`); the manual venv run below is for debugging.

Conventions: `<cam-domain>` (e.g. `camara.lan`), `<pi-lan-ip>` (the Pi's
LAN address).

## 1. Requirements

- Pi with free `wlan0` and camera in AP mode (`Nax_*`).
- Gateway: `scripts/ap_gateway.py` (port **8090**, see `docs/gateway-8090.md`).
- Nginx Proxy Manager (NPM) on host network, ports 80/443, as front end.
- The gateway serves the page at `/` itself (`static/index.html`). The page
  and `/dev/*` come from the **same origin** through NPM.

## 2. Associate `wlan0` with the camera and verify

```bash
# Associate (adjust interface/SSID for your Pi)
sudo iw dev wlan0 connect 'Nax_XXXX'
ip addr show wlan0            # expect something like 192.168.169.100
nc -vz 192.168.169.1 6123    # the camera should respond
```

If `nc` fails: re-associate `wlan0`, check that no other profile
(NetworkManager) is stealing the interface and retry once.

## 3. Bring up the `:8090` gateway

```bash
PYTHONPATH=src /tmp/v720fp/bin/python scripts/ap_gateway.py --port 8090
curl -s http://127.0.0.1:8090/dev/list   # → [{"uid":"ap-camera",...}]
```

## 4. NPM + AdGuard front end (same recipe validated in `docs/npm-cam-route.md`)

1. AdGuard > DNS rewrites: `<cam-domain>` → `<pi-lan-ip>`
   (the PC must use AdGuard as DNS; otherwise a hosts entry)
2. NPM Proxy Host `<cam-domain>` → `<pi-lan-ip>:8090` with Access List
   (auth). No custom locations: `/` (page) and `/dev/*` (API) both
   come from the gateway.

The page uses **relative** URLs (`dev/list`, `dev/<uid>/live`,
`dev/<uid>/snapshot`): it works as long as `/` and `/dev/*` share the
same origin, which is exactly what this recipe sets up.

A reverse proxy in front must not buffer live audio. In NPM, set
`proxy_buffering off` for this proxy host. If the proxy buffers
`/dev/ap-camera/audio-live`, sound arrives late.

SD downloads (`POST /dev/sd/download`) hold the HTTP response until the
transfer and ffmpeg transcode finish, so also set `proxy_read_timeout 960s;`
in NPM to avoid `504` errors at Nginx's 60 s default.

## 5. Test

```bash
curl -s http://<cam-domain>/dev/list
curl -o s.jpg http://<cam-domain>/dev/ap-camera/snapshot && file s.jpg  # → JPEG
```

In the browser (PC on LAN): open `http://<cam-domain>/`. The page has three
tabs: Live, Recordings and SD card. Screenshots in this section use drawn
scenes from a simulated camera.

### Live

![Live tab with the camera feed, Save snapshot and Record 10 s buttons, sound, Reload live and Settings icon buttons, and the movement pad](images/live.png)

The Live tab shows the live MJPEG feed. Save snapshot stores a JPEG.
Record 10 s records a clip. The icon buttons turn sound on and off, reload
the live feed, and open settings. Settings open as a side panel.

![Settings side panel open next to the Live feed, with Automatic capture, Camera and Telegram alerts sections](images/settings.png)

Tap or hold a movement pad button to move the camera. Arrow keys also move
the camera when the pad has focus. The middle button runs the camera's
calibration routine once; it does not return to a saved position. Sound shares the live session. It works
only while the live feed runs, and it is off until you turn it on. If the
gateway ends the feed, the page notices within a few seconds and
reconnects. If video from the camera stops for more than about 2 seconds,
the last picture stays on screen, the status changes from Live to "Picture
paused" and a caption counts the time. Most pauses end on their own. After
12 seconds without video the gateway reconnects to the camera; if the camera
stays away, it keeps trying for several minutes. If the page cannot connect, it retries three times quickly, then about every 10 seconds while the camera is free. Reload live tries at once.

Reduce noise, under Live sound in Settings, is on by default. It removes the
deep rumble and the ticking of the camera's own Wi-Fi radio (below about
300 Hz) and turns down steady noise such as hiss. Steady real sounds, like a
fan or rain, also get quieter. Turn it off to hear everything the camera
sends. The choice applies at once and is kept on that device; recordings are
not filtered.

Talk volume, in the same place, sets how loud your voice is sent to the
camera. Its small speaker distorts easily: if you sound harsh, try a lower
level. It applies from the next time you hold the microphone button and is
kept on that device.

Hold the microphone button (or hold Space/Enter when it has focus) while
live video is running to talk through the camera's speaker over the existing
live session. Live sound mutes locally while you talk and resumes shortly
after you release; a countdown shows the time left, up to 30 s per hold. The
microphone closes automatically when you release, hide the tab, blur the
window, switch tabs, or live video stops. On plain HTTP
(`http://<cam-domain>`) the button stays visible and explains why talking is
unavailable; use HTTPS (see `docs/npm-cam-route.md`) or
`http://localhost:8090/` via an SSH tunnel to enable the microphone.

Some actions pause live video. Recording a clip, SD card work, a test
alert, and leaving the Live tab stop live video and sound first. Clip
recording and a test alert start live video again when they finish. SD card
work and leaving the Live tab stay paused until you return to Live.
Snapshots, live sound, camera movement, and night vision changes do not
pause live video.

A browser tab left in the background gives the camera back after a minute,
unless sound is on, so automatic recording can run. Live video returns when
you come back to the tab. The end of the settings panel shows which version
of the code is running.

### Recordings

![Recordings tab with All, Faces, Clips, Photos, Manual, Automatic and From SD filters, a day filter, sort, and recording tiles grouped by day](images/recordings.png)

The Recordings tab lists saved shots, clips and SD files from the Pi,
grouped by day. Use the filters, the day filter, and sort to narrow the
list. Click a tile to open it. Tick the checkbox on a tile to select it.
The selection bar then offers download and delete.

### SD card

![SD card tab with a month calendar and the minute-file list for the selected day](images/sd-card.png)

The SD card tab shows a month calendar. Days with recordings are enabled.
Pick a day to list its minute-files. New recordings, on the card and on the
Pi, use Córdoba time (UTC-3). Files from before that change keep their UTC
names. Save to Pi downloads a file to the Pi and transcodes the AVI to a playable mp4 when transcoding
succeeds.

The camera sometimes leaves out part of a file while sending it. A download
ends in one of three ways, and the page says which. A whole file reads "Saved
to Pi". A file of full length with small holes gets `-gaps` in its name and
reads "Saved with gaps": the lost bytes are zeros, so the picture or sound may
break for a moment. To try again, delete that copy first. A file that stopped
early gets `-part` in its name, and its Save to Pi button stays. The message
after a download gives the missing KB, and the gateway log has one line per
transfer.

### Phone

![Live, settings, recordings and SD card on a phone](images/phone.png)

On phones the tabs move to the bottom, the movement pad sits below the
picture, and settings fill the screen.

## 6. Ports in use on this Pi (do not step on)

| Port      | Service               |
|-----------|-----------------------|
| 80/443    | nginx-proxy-manager   |
| 53        | AdGuard               |
| **8090**  | **camera gateway**    |
| others    | your own services (`ss -tlnp` to check) |

## 7. Notes

- **One viewer at a time:** a second `/live` responds `503 camera busy`.
  The page shows "Live feed unavailable"; the picture starts by itself within about 10 seconds of it being freed.
- Each session closes video (`code 0`) when the client drops (see #10); if you see
  `502 no frame in time`: physical camera reset + one retry.
- **AdGuard (port 53) reserved** for the future STA mode (see #8):
  do not expose or move 53; the web front end stays on NPM (80/443).
- Recordings: live in the page (shots, auto/manual clips, SD card
  tab) and in `GET /dev/shots`; the Recordings tab refreshes itself
  ~10s after auto-captures land.
- **WiFi link (validated 2026-09-11, #25):** `wlan0` camera-only, -41dBm,
  0% loss idle and under 10s-clip load, no TX retry growth, no gateway
  errors. Occasional ~150ms ping outliers persist with `power_save off` —
  camera-SoC scheduling, harmless for buffered MJPEG; no code tuning
  indicated. `sudo iw dev wlan0 set power_save off` still recommended
  (resets on reassoc).

## 8. Runtime settings (settings side panel on the Live tab, #27)

- `GET /dev/settings` reads, `POST /dev/settings` validates + persists to
  `snapshots/settings.json` (same volume, survives restarts).
- Keys (ranges enforced, same table as `readme.md`):
  `facewatch_enabled` (bool), `capture_mode` (shots/clips),
  `capture_trigger` (motion/faces/both), `facewatch_interval_sec` (2–300),
  `motion_thresh` (1–100), `clip_sec` (3–60, clips mode only),
  `clip_cooldown_sec` (5–300, clips mode only), `telegram_enabled` (bool),
  `alert_start_hour`/`alert_end_hour` (0–23, Córdoba, overnight wrap),
  `alert_cooldown_sec` (30–3600), `snap_retention_days` (0–365, 0 = forever,
  default 7), `night_ir_mode` (off/on; the camera's On is
  already automatic), `ptz_step_ms` (80–1000, default 200),
  `camera_keepalive` (bool, default false; not on the page). Experimental:
  probes the camera connection every second. It has not been shown to help.
  It applies to the next connection, so reload the live feed after changing it.
- Workers re-read the file every loop — no restart needed.
- Saving `night_ir_mode` on/off also drives the IR LED immediately
  (`POST /dev/ap-camera/ir?on=0|1`, #28 phase 1).
- First boot seeds the file from CLI/env (`FACE_WATCH_SEC`,
  `SNAP_RETENTION_DAYS`); afterwards the file is the source of truth.
- Telegram secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) do **not**
  go through settings: they live in `docker/telegram.env` (git-ignored,
  wired via `env_file`), read from the environment at event time.
  `POST /dev/alerts/test` sends a test photo reusing the notifier path.

## 9. Camera reset procedure (beep-loop)

On (re)boot this firmware may sit in a beep-loop instead of joining:
press the **physical reset button once** — it then associates normally.
Observed with and without SD present; a spontaneous reboot into this state
happened once (2026-09-11, cause unknown — worker idle at the time, so not
our traffic; no undervoltage). While beeping, check
`nc -vz 192.168.169.1 6123` before pressing reset: closed port confirms
the loop versus a network issue.
