"""Mock gateway: same API as ap_gateway.py, single viewer enforced, no camera."""

import json, math, os, re, select, struct, sys, threading, time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

H = os.path.dirname(os.path.abspath(__file__))
PAGE = sys.argv[2]
M = lambda n: open(f"{H}/media/{n}", "rb").read()
L = threading.Lock()
log = []
S = {}
OPS = []
CONF = []


def reset():
    now = datetime.now()
    S.update(
        live=0,
        busy=None,
        fail={},
        slow={},
        saved=0,
        audio_tone=0,
        talk_busy=0,
        talk_drop=0,
        talk_429=0,
        talk_bytes=0,
        talk_chunks=[],
        settings={
            "facewatch_enabled": True,
            "facewatch_interval_sec": 20.0,
            "motion_thresh": 10.0,
            "night_ir_mode": "off",
            "capture_mode": "clips",
            "capture_trigger": "both",
            "clip_sec": 10.0,
            "clip_cooldown_sec": 30.0,
            "telegram_enabled": False,
            "alert_start_hour": 0,
            "alert_end_hour": 5,
            "alert_cooldown_sec": 300.0,
            "snap_retention_days": 7.0,
            "ptz_step_ms": 200.0,
        },
    )
    S["shots"] = {}
    for ago, t, suf, ext, img in [
        (0, "211402", "-auto", "mp4", "p1"),
        (0, "205210", "-auto-face", "jpg", "p3"),
        (0, "193000", "-manual", "jpg", "empty"),
        (0, "180733", "", "mp4", "p2"),
        (0, "154118", "-auto", "jpg", "p4"),
        (0, "122004", "-auto-face", "jpg", "p5"),
        (0, "090345", "-manual", "jpg", "empty"),
        (1, "234812", "-auto", "mp4", "p2"),
        (1, "221055", "-auto", "mp4", "p4"),
        (1, "130209", "-auto-face", "jpg", "p3"),
        (1, "081600", "-manual", "jpg", "empty"),
        (2, "173500", "", "avi", "p5"),
        (2, "101010", "-auto", "jpg", "p1"),
    ]:
        d = (now - timedelta(days=ago)).strftime("%Y%m%d")
        S["shots"][f"ap-camera-{'sd-' if ext == 'avi' else ''}{d}-{t}{suf}.{ext}"] = img
    S["dates"] = [
        int((now - timedelta(days=i)).strftime("%Y%m%d")) for i in (0, 1, 2, 3, 5, 6, 8)
    ]
    log.clear()
    CONF.clear()
    # A stalled live stream stays open and sends nothing. noage: an older gateway.
    # sd_flaw: "-gaps" or "-part", what the next SD downloads come out as.
    S.update(sd_flaw="", stall=False, noage=False, framed=time.time())


reset()


def row(n):
    m = re.fullmatch(
        r"([A-Za-z0-9-]+)-(\d{8})-(\d{6})((?:-\d+|-part|-gaps|-face|-manual|-auto)*)\.(jpg|mp4|avi)",
        n,
    )
    _, d, t, x, e = m.groups()
    face = "-face" in x
    return {
        "name": n,
        "day": d,
        "time": f"{t[:2]}:{t[2:4]}:{t[4:]}",
        "kind": {"mp4": "video", "avi": "file"}.get(e, "shot"),
        "face": face,
        "src": "auto"
        if face or "-auto" in x
        else "manual"
        if "-manual" in x or (not x and e == "jpg")
        else None,
        "bytes": len(n) * 1000 + int(t),
    }


class Q(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, c, b, t="application/json", h=()):
        b = (
            b
            if isinstance(b, bytes)
            else (json.dumps(b) if t == "application/json" else b).encode()
        )
        self.send_response(c)
        self.send_header("Content-Type", t)
        self.send_header("Content-Length", str(len(b)))
        [self.send_header(*x) for x in h]
        self.end_headers()
        try:
            self.wfile.write(b)
        except OSError:
            pass

    def gone(self):
        return bool(select.select([self.connection], [], [], 0)[0])

    def talk(self, q, body):
        """Same checks and replies as the gateway's /talk; nothing is played."""
        h = self.headers
        kind = (h.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/octet-stream":
            return self.out(415, {"error": "bad-content-type"})
        if h.get("Sec-Fetch-Site") not in (None, "same-origin"):
            return self.out(403, {"error": "cross-site"})
        if h.get("Content-Length") is None:
            return self.out(411, {"error": "length-required"})
        n = len(body)
        if n > 16000:
            return self.out(413, {"error": "too-large"})
        if n % 2 or (not n and not (q.get("id") and q.get("end") == "1")):
            return self.out(400, {"error": "bad-length"})
        if n == 0 and q.get("end") == "1" and q.get("id"):
            return self.out(200, {"sent": 0, "dropped": 0, "ended": True})
        if not S["live"]:
            return self.out(409, {"error": "no-live"})
        if S["talk_busy"]:
            return self.out(503, {"error": "talk-busy"})
        if S["talk_429"]:
            return self.out(429, {"error": "too-long"})
        with L:
            S["talk_bytes"] += n
            S["talk_chunks"].append(
                {
                    "id": q.get("id"),
                    "bytes": n,
                    "end": q.get("end") == "1",
                    "peak": max(map(abs, struct.unpack(f"<{n // 2}h", body)), default=0),
                    "t": round(time.time() * 1000),
                }
            )
        packets = -(-n // 1280)
        if S["talk_drop"]:
            return self.out(200, {"sent": 0, "dropped": packets})
        return self.out(200, {"sent": packets, "dropped": 0})

    def camera(self, wait=2.0):
        end = time.time() + wait
        while S["live"] and time.time() < end:
            time.sleep(0.05)
        return not S["live"]

    def go(self):
        ex = next(
            (
                k
                for k in (
                    "/sd/dates",
                    "/sd/files",
                    "/sd/download",
                    "/clip",
                    "/alerts/test",
                )
                if k in self.path
            ),
            None,
        )
        if not ex:
            if "/live" in self.path and "audio" not in self.path and OPS:
                CONF.append(f"live during {OPS}")
            return self.go2()
        with L:
            if OPS:
                CONF.append(f"{ex} during {OPS}")
            OPS.append(ex)
        try:
            self.go2()
        finally:
            with L:
                OPS.remove(ex)
            log.append(
                {
                    "t": round(time.time() * 1000),
                    "m": "DONE",
                    "p": ex,
                    "q": {},
                    "live": S["live"],
                    "body": "",
                }
            )

    def go2(self):
        u = urlparse(self.path)
        r = u.path
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        m = self.command
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if r == "/_ctl":
            d = json.loads(body or b"{}")
            if d.get("reset"):
                reset()
            if "set" in d:
                S["settings"].update(d["set"])
            if "drop" in d:
                S["shots"].pop(d["drop"], None)
            for k in (
                "fail",
                "slow",
                "dates",
                "shots",
                "audio_tone",
                "sd_flaw",
                "talk_busy",
                "talk_drop",
                "talk_429",
            ):
                if k in d:
                    S[k] = d[k]
            if "add" in d:
                S["shots"][d["add"]] = "p1"
            if d.get("end"):
                S["end"] = S.get("end", 0) + 1
            for k in ("stall", "noage"):
                if k in d:
                    S[k] = d[k]
            if d.get("clear"):
                log.clear()
                CONF.clear()
                S.update(talk_bytes=0, talk_chunks=[])
            return self.out(
                200,
                {
                    "log": list(log),
                    "live": S["live"],
                    "settings": S["settings"],
                    "shots": list(S["shots"]),
                    "conflicts": list(CONF),
                    "talk_bytes": S["talk_bytes"],
                    "talk_chunks": list(S["talk_chunks"]),
                },
            )
        if r.startswith("/dev/"):
            log.append(
                {
                    "t": round(time.time() * 1000),
                    "m": m,
                    "p": r,
                    "q": q,
                    "live": S["live"],
                    # Talk bodies are audio: log their size only.
                    **(
                        {"body": "", "body_len": len(body)}
                        if r.endswith("/talk")
                        else {"body": body.decode("utf-8", "replace")}
                    ),
                }
            )
        for k, v in list(S["slow"].items()):
            if k in self.path:
                time.sleep(v)
        for k, v in list(S["fail"].items()):
            if k in self.path:
                return self.out(
                    v, "camera busy" if v == 503 else "mock failure", "text/plain"
                )
        if r == "/":
            return self.out(200, open(PAGE, "rb").read(), "text/html; charset=utf-8")
        if r == "/dev/list":
            age = round(time.time() - S["framed"], 1) if S["live"] else None
            return self.out(
                200,
                [
                    {
                        **({} if S["noage"] else {"frame_age": age}),
                        "uid": "ap-camera",
                        "host": "192.168.169.1",
                        "port": 6123,
                        "busy": "live" if S["live"] else S["busy"],
                        "busy_secs": 0,
                        "version": "abc1234",
                    }
                ],
            )
        if r == "/dev/ap-camera/live":
            end = time.time() + 1
            while S["live"] and time.time() < end:
                time.sleep(0.05)
            if S["live"]:
                return self.out(503, "camera busy", "text/plain")
            S["live"] += 1
            mine = S.get("end", 0)
            S["framed"] = time.time()
            self.close_connection = True
            try:
                self.send_response(200)
                self.send_header(
                    "Content-Type", "multipart/x-mixed-replace; boundary=jpgboundary"
                )
                self.end_headers()
                b = M("empty.jpg")
                while not self.gone() and S.get("end", 0) == mine:
                    if S["stall"]:
                        time.sleep(0.1)
                        continue
                    S["framed"] = time.time()
                    self.wfile.write(
                        b"--jpgboundary\r\nContent-type: image/jpeg\r\nContent-length: %d\r\n\r\n"
                        % len(b)
                        + b
                        + b"\r\n"
                    )
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            finally:
                S["live"] -= 1
            return
        if r == "/dev/ap-camera/audio-live":
            if not S["live"]:
                return self.out(409, {"error": "no-live"})

            tone = S.get("audio_tone") or 0
            sample_idx = 0
            pending = bytearray()
            next_tick = time.monotonic()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(
                    b"RIFF"
                    + struct.pack("<I", 0x7FFFFFFF)
                    + b"WAVEfmt "
                    + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
                    + b"data"
                    + struct.pack("<I", 0x7FFFFFFF)
                )
                while S["live"] and not self.gone():
                    if tone:
                        while len(pending) < 1601:
                            val = int(
                                round(
                                    30000
                                    * math.sin(2.0 * math.pi * tone * sample_idx / 8000.0)
                                )
                            )
                            pending.extend(struct.pack("<h", val))
                            sample_idx += 1
                        chunk = bytes(pending[:1601])
                        del pending[:1601]
                    else:
                        chunk = bytes(1601)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    next_tick += 0.1
                    delay = next_tick - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
            except OSError:
                pass
            log.append(
                {
                    "t": round(time.time() * 1000),
                    "m": "END",
                    "p": r,
                    "q": {},
                    "live": S["live"],
                    "body": "",
                }
            )
            return
        if r == "/dev/ap-camera/talk" and m == "POST":
            return self.talk(q, body)
        now = datetime.now().strftime("%Y%m%d-%H%M%S")
        if r == "/dev/ap-camera/snapshot":
            n = f"ap-camera-{now}-manual.jpg"
            S["shots"][n] = "empty"
            return self.out(200, {"saved": n})
        if r == "/dev/ap-camera/clip":
            if not self.camera():
                return self.out(503, "camera busy", "text/plain")
            S["busy"] = "clip"
            time.sleep(2)
            S["busy"] = None
            n = f"ap-camera-{now}.mp4"
            S["shots"][n] = "p1"
            return self.out(200, {"clip": n, "seconds": 10.0})
        if r == "/dev/alerts/test":
            return (
                self.out(200, {"sent": True, "decision": "disabled"})
                if self.camera()
                else self.out(
                    503, {"sent": False, "error": "no snapshot and camera busy"}
                )
            )
        if r == "/dev/settings":
            if m == "POST":
                S["settings"].update(json.loads(body))
            return self.out(200, S["settings"])
        if r == "/dev/ap-camera/ptz":
            return self.out(
                200,
                {
                    "moved": int(q["dir"]),
                    "ms": int(float(q.get("ms", 400))),
                    "via": "live",
                },
            )
        if r == "/dev/ap-camera/ir":
            return self.out(200, {"ir": int(q["on"]), "via": "live"})
        if r == "/dev/sd/dates":
            return (
                self.out(200, {"dates": S["dates"]})
                if self.camera(0)
                else self.out(503, "camera busy", "text/plain")
            )
        if r == "/dev/sd/files":
            if not self.camera():
                return self.out(503, "camera busy", "text/plain")
            k = int(q["date"]) % 3
            return self.out(
                200,
                {
                    "date": q["date"],
                    "files": [
                        {"hours": h, "minute": mi}
                        for h, mi in [
                            (8, 16),
                            (9, 40),
                            (13, 2),
                            (13, 3),
                            (17, 35),
                            (22, 10),
                            (23, 48),
                        ][k:]
                    ],
                },
            )
        if r == "/dev/sd/download":
            if not self.camera():
                return self.out(503, "camera busy", "text/plain")
            time.sleep(0.4)
            n = f"ap-camera-sd-{q['date']}-{int(q['hours']):02d}{int(q['minute']):02d}00{S['sd_flaw']}.mp4"
            S["shots"][n] = "p2"
            return self.out(200, {"file": n, "bytes": 1048576, "mp4": n, "missing": 4832 if S["sd_flaw"] else 0})
        if r == "/dev/shots":
            return self.out(
                200,
                sorted(
                    [row(n) for n in S["shots"] if not q.get("day") or q["day"] in n],
                    key=lambda s: s["name"],
                    reverse=True,
                ),
            )
        if r.startswith("/dev/shots/"):
            n = r.split("/")[3]
            if n not in S["shots"]:
                return self.out(404, "not found", "text/plain")
            if m == "DELETE":
                del S["shots"][n]
                return self.out(200, {"deleted": n})
            if n.endswith(".mp4"):
                return self.out(200, M("clip.mp4"), "video/mp4")
            if n.endswith(".avi") and not r.endswith("/thumb"):
                return self.out(200, b"RIFF", "video/x-msvideo")
            return self.out(200, M(S["shots"][n] + ".jpg"), "image/jpeg")
        self.out(404, "not found", "text/plain")

    do_GET = do_POST = do_DELETE = go


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Q).serve_forever()
