# NPM + AdGuard recipe for camera web (validated 2026-09-07)

Conventions: `<cam-domain>` (e.g. `camara.lan`), `<pi-lan-ip>` (the Pi's
LAN address, e.g. `192.168.0.204`).

Goal: `http://<cam-domain>/` serves `static/index.html` and
`http://<cam-domain>/dev/*` hits the AP-directo gateway (`:8090`),
both behind NPM auth. Gateway owns camera reconnect retries (see #13);
this doc is only the frontal recipe.

## 0. DNS rewrite in AdGuard Home (port 3000)

Filters > DNS rewrites > Add: Domain `<cam-domain>`, Answer `<pi-lan-ip>`.
The browsing PC must use AdGuard as its DNS (else add
`<pi-lan-ip> <cam-domain>` to the PC hosts file). Verify from the PC:
`nslookup <cam-domain>` → `<pi-lan-ip>`.

## 1. Static server for the page (:8000)

```bash
cd <repo>
python3 -m http.server 8000 --directory static
```

(Manual for now; a second systemd unit is future work, not #12.)

## 2. Proxy Host recipe (NPM UI, port 81)

Hosts > Proxy Hosts > Add Proxy Host (edit the existing `<cam-domain>` host):

- Details tab:
  - Domain Names: `<cam-domain>`
  - Scheme: `http`
  - Forward Hostname / IP: `<pi-lan-ip>`
  - Forward Port: `8090` (page + API now come from the gateway alone)
  - Cache Assets: off
  - Block Common Exploits: on
  - Websockets Support: off (not needed — MJPEG over plain HTTP)

- Custom Locations tab: **remove** the old `/dev` location (obsolete —
  `/` and `/dev/*` both come from :8090 now).

- SSL tab: as per your LAN policy (page works over plain http).

- Access tab:
  - Access List: the list enforcing auth (create under Access Lists;
    do not leave as Publicly Accessible).

- Advanced tab:
  - Set `proxy_buffering off;` so live audio (`/dev/ap-camera/audio-live`)
    is not delayed by proxy buffering.
  - Set `proxy_read_timeout 960s;` so SD downloads (`POST /dev/sd/download`)
    do not fail with `504 Gateway Time-out` at Nginx's 60 s default while
    the transfer and ffmpeg transcode finish.

Paths end up fused same-origin, e.g.:

- `http://<cam-domain>/` (static page from :8000)
- `http://<cam-domain>/dev/list` (gateway via custom location)
- `http://<cam-domain>/dev/ap-camera/live`
- `http://<cam-domain>/dev/ap-camera/snapshot`

## 3. HTTPS for talk-back (microphone access)

Live view, live sound and PTZ work over plain `http://<cam-domain>/`, but
hold-to-talk needs the browser microphone API
(`navigator.mediaDevices.getUserMedia`). Browsers only expose that API in a
Secure Context: an `https://` page, or `http://localhost`. On plain
`http://<cam-domain>` the microphone button stays visible, but talking is
unavailable and the page explains why. Use one of the routes below to talk.

| Option | Setup effort | Phones | Trade-offs |
|---|---|---|---|
| **Tailscale HTTPS (`tailscale serve`) — recommended** | Low: enable HTTPS in the Tailscale admin console, run one `tailscale serve` command on the Pi, install Tailscale on each device | Yes | Tailnet-only and no NPM changes, but connecting devices must join the tailnet; the machine/tailnet name appears in public certificate transparency logs; connects directly to `:8090`, bypassing the NPM Access List (tailnet membership replaces it) |
| Own domain + Let's Encrypt DNS-01 in NPM + AdGuard rewrite | High: need your own domain, DNS API token for the DNS-01 challenge, a second NPM Proxy Host and an AdGuard DNS rewrite | Yes, nothing to install | Works LAN-wide for anyone who can resolve the name via AdGuard, and keeps the NPM Access List; most setup, and the domain appears in public certificate logs |
| Private CA in NPM | Medium-high: create a private CA, load it in NPM, trust it on each device | Yes, with extra steps | No public certificate logs, but every device must trust the CA (on iPhone this takes a second trust step); a leaked CA key could impersonate any site to devices that trust it |
| SSH tunnel to localhost | Low: one command on a desktop each time | No (desktop only) | Instant fallback with no certificate or proxy changes; only works from a computer that can SSH to the Pi |
| Self-signed certificate (avoid) | Low to set up in NPM | Unreliable | Browsers warn on every visit and may not allow the microphone after a warning is bypassed; avoid |

### Recommended: Tailscale HTTPS (`tailscale serve`)

1. On the Pi, check the existing serve entries:
   `tailscale serve status` — look for an `https://<tailnet-host>:8449`
   entry forwarding to `http://127.0.0.1:8090`, tailnet-only.
2. If it is not set up yet, enable Tailscale HTTPS in the Tailscale admin
   console, then on the Pi run:
   `tailscale serve --bg --https=8449 http://127.0.0.1:8090`.
   **Never use `tailscale funnel`**: the gateway has no built-in login, so
   `funnel` would expose the camera page and API to the public internet.
   Note that Tailscale HTTPS publishes the machine/tailnet name in public
   certificate transparency logs.
3. On each PC or phone that needs to talk, join the same tailnet, turn
   Tailscale on, and open `https://<tailnet-host>:8449/`. Bookmark it.
   Hold the mic button once and accept the browser permission prompt, then
   hold it again to talk.
4. Security trade-off: this route connects directly to `:8090` and bypasses
   the NPM Access List from §2; tailnet membership replaces that password.

### Desktop-only instant fallback (SSH tunnel)

On a PC, run `ssh -L 8090:127.0.0.1:8090 <user>@<pi-lan-ip>`, then open
`http://localhost:8090/`. `localhost` is a Secure Context, so the
microphone works with no certificate setup. This is desktop-only.

### LAN-wide alternative (without Tailscale): own domain + Let's Encrypt

For users without Tailscale who still need to talk from any LAN device:

1. Use a domain you own (public certificate authorities cannot issue
   certificates for `.lan` names).
2. In NPM, add a Let's Encrypt certificate using the DNS-01 challenge with
   your DNS provider's token.
3. Add a second Proxy Host, e.g. `camera.<your-domain>`, forwarding to
   `<pi-lan-ip>:8090`, with the same Access List as §2 and the same
   Advanced settings (`proxy_buffering off;` and `proxy_read_timeout 960s;`).
   Keep the existing `<cam-domain>` host as it is.
4. In AdGuard, add a DNS rewrite of `camera.<your-domain>` to `<pi-lan-ip>`,
   as in §0, then open `https://camera.<your-domain>/` to talk.

## Notes

- Direct fallback (no NPM): `http://<pi-lan-ip>:8090/dev/ap-camera/live`
- Gateway command (reference): `PYTHONPATH=src /tmp/v720fp/bin/python scripts/ap_gateway.py --port 8090`
  (defaults: `--camera 192.168.169.1:6123 --listen 0.0.0.0`; see `docs/gateway-8090.md`)
- Port 8090 needs no CAP_NET_BIND and no interactive root to bind.
- Camera reboots: gateway retry handling is owned by #13.
