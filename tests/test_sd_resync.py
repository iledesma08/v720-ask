"""SD downloads when the camera sends only part of a packet.

Made-up data and fake sockets only. No camera or network is ever contacted.
"""
import io
import json
import logging
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import netcl_tcp as netcl_tcp_mod
from netcl_tcp import HeartbeatSkip, netcl_tcp
from prot_json_udp import prot_json_udp
from prot_udp import prot_udp
from v720_ap import v720_ap
import ap_gateway as ag

FWD = b"ab12cd34"
SIZE = 200
PAUSE = socket.timeout("pause")
_prev_disable = None


def setUpModule():
    global _prev_disable
    _prev_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(_prev_disable)


def _pk(cmd, payload=b"", pkg_id=0, fwd=FWD):
    flags = (164, 38) if cmd == 7 else (0, 0)
    return struct.pack("<LHBB8sL", len(payload), cmd, *flags, fwd, pkg_id) + payload


def _data(pid, size=SIZE):
    return random.Random(pid).randbytes(size)


def _avi(pid, size=SIZE):
    return _pk(7, _data(pid, size), pid)


END = _pk(0, b'{"code":411,"status":200}', 77)
HB_ZERO = _pk(100, fwd=bytes(8))
HB_ASCII = _pk(100, fwd=b"0" * 8)
PING = _pk(101, fwd=b"0" * 8)


class _Raw:
    """Socket that plays `chunks`; then the peer closes, or stays quiet."""

    def __init__(self, chunks, quiet=False):
        self._chunks = list(chunks)[::-1]
        self._quiet = quiet
        self._timeout = 30.0
        self.sent = []

    def recv(self, n):
        if not self._chunks:
            if self._quiet:
                time.sleep(0.0002)
                raise socket.timeout("quiet")
            return b""
        item = self._chunks.pop()
        if isinstance(item, BaseException):
            raise item
        if len(item) > n:
            self._chunks.append(item[n:])
        return item[:n]

    def sendall(self, data):
        self.sent.append(bytes(data))

    def gettimeout(self):
        return self._timeout

    def settimeout(self, t):
        self._timeout = t

    def close(self):
        pass


def _client(chunks, quiet=False):
    c = netcl_tcp("127.0.0.1", 1)
    c._socket = _Raw(chunks, quiet)
    return c


def _read(chunks, quiet=False):
    """All frames up to the 411 (or the end), as (cmd, id, payload, length)."""
    c, out = _client(chunks, quiet), []
    for _ in range(20000):
        try:
            frame = c.recv_file()
        except HeartbeatSkip:
            out.append("hb")
            continue
        except socket.timeout:
            continue
        if not frame:
            return out
        p = prot_udp.resp(frame)
        assert len(frame) <= 20 + p._len, "more than was announced"
        if p.cmd == 0:
            return out + ["end"]
        out.append((p.cmd, p._pkg_id, bytes(p.payload), p._len))
    raise AssertionError("no end")


def _whole(pid, size=SIZE):
    return (7, pid, _data(pid, size), size)


def _short(pid, sent, size=SIZE):
    return (7, pid, _data(pid, size)[:sent], size)


def _pieces(stream, step=1, pauses=False):
    for i in range(0, len(stream), step):
        yield stream[i:i + step]
        if pauses:
            yield PAUSE


class ResyncTests(unittest.TestCase):
    def check(self, stream, want, every_pause=True):
        """Same result however the bytes arrive, wherever the link pauses."""
        self.assertEqual(_read([stream]), want, "in one chunk")
        self.assertEqual(_read([stream], quiet=True), want, "no close")
        step = 1 if every_pause else 7
        self.assertEqual(_read(_pieces(stream, step)), want, "tiny pieces")
        self.assertEqual(_read(_pieces(stream, step, True)), want, "and pauses")
        self.assertEqual(_read(_pieces(stream, 37, True)), want, "small pieces")
        if every_pause:
            # Pauses before this point are covered byte by byte above.
            for at in range(SIZE // 2, len(stream)):
                self.assertEqual(
                    _read([stream[:at], PAUSE, PAUSE, stream[at:]], quiet=True),
                    want, f"pause at {at}")

    def test_intact_stream(self):
        self.check(_avi(1) + _avi(2) + HB_ZERO + _avi(3, 90) + END,
                   [_whole(1), _whole(2), "hb", _whole(3, 90), "end"])

    def test_cut_in_the_middle(self):
        self.check(_avi(1) + _avi(2)[:100] + _avi(3) + _avi(4) + END,
                   [_whole(1), _short(2, 80), _whole(3), _whole(4), "end"])

    def test_cut_anywhere_even_when_the_next_header_straddles_the_end(self):
        # 181..199 sent: the next header overlaps the announced end by 19..1.
        for sent in range(SIZE):
            with self.subTest(sent=sent):
                self.check(
                    _avi(1) + _avi(2)[:20 + sent] + _avi(3) + _avi(4) + END,
                    [_whole(1), _short(2, sent), _whole(3), _whole(4), "end"],
                    every_pause=sent in (0, 181, 190, 199))

    def test_first_packet_of_the_file_cut(self):
        self.check(_avi(1)[:70] + _avi(2) + _avi(3) + END,
                   [_short(1, 50), _whole(2), _whole(3), "end"], False)

    def test_control_packets_after_the_cut_are_not_file_data(self):
        for ctl in (HB_ZERO, HB_ASCII, HB_ZERO + HB_ASCII + HB_ZERO):
            with self.subTest(n=len(ctl) // 20):
                self.check(_avi(1) + _avi(2)[:100] + ctl + _avi(3) + _avi(4) + END,
                           [_whole(1), _short(2, 80)] + ["hb"] * (len(ctl) // 20)
                           + [_whole(3), _whole(4), "end"])
        got = _read([_avi(1)[:100] + PING + _avi(2) + _avi(3) + END])
        self.assertEqual(got, [_short(1, 80), (101, 0, b"", 0),
                               _whole(2), _whole(3), "end"])

    def test_end_message_directly_after_the_cut(self):
        for sent in (0, 80, 160, 199):  # 80: less than announced in all
            with self.subTest(sent=sent):
                self.check(_avi(1) + _avi(2)[:20 + sent] + END,
                           [_whole(1), _short(2, sent), "end"])

    def test_two_cuts_in_a_row(self):
        self.check(_avi(1)[:60] + _avi(2)[:130] + _avi(3) + _avi(4) + END,
                   [_short(1, 40), _short(2, 110), _whole(3), _whole(4), "end"])
        self.check(_avi(1) + _avi(2)[:60] + _avi(3)[:40] + END,
                   [_whole(1), _short(2, 40), _short(3, 20), "end"])

    def test_shredded_header_loses_only_its_own_packet(self):
        for n in range(1, 20):
            with self.subTest(bytes_sent=n):
                self.check(_avi(1) + _avi(2)[:n] + _avi(3) + _avi(4) + END,
                           [_whole(1), _whole(3), _whole(4), "end"], n in (1, 10, 19))
        self.check(_avi(1) + HB_ZERO + _avi(2)[:9] + HB_ZERO + _avi(3) + END,
                   [_whole(1), "hb", "hb", _whole(3), "end"])

    def test_shredded_header_after_a_cut(self):
        # Nothing marks where packet 1 stops, so the 7 stray bytes join it.
        got = _read([_avi(1)[:120] + _avi(2)[:7] + _avi(3) + _avi(4) + END])
        self.assertEqual(got, [(7, 1, _data(1)[:100] + _avi(2)[:7], SIZE),
                               _whole(3), _whole(4), "end"])

    def test_other_packet_sizes(self):
        self.check(_avi(1, 7168) + _avi(2, 7168)[:2356] + _avi(3, 7168)
                   + _avi(4, 7168) + END,
                   [_whole(1, 7168), _short(2, 2336, 7168), _whole(3, 7168),
                    _whole(4, 7168), "end"], False)

    def test_lookalikes_inside_the_video_do_not_split_an_intact_packet(self):
        fakes = {
            "next header": _avi(3)[:20],
            "next packet, complete": _avi(3, 20),
            "wrong forward id": _pk(7, b"x" * 9, 3, b"zz12cd34"),
            "far id": _pk(7, b"x" * 9, 99),
            "heartbeats": HB_ZERO + HB_ASCII,
            "zeros": bytes(150),
        }
        for name, fake in fakes.items():
            for at in (0, 31, SIZE - len(fake)):
                with self.subTest(fake=name, at=at):
                    pay = _data(2)[:at] + fake
                    pay += _data(2)[len(pay):]
                    self.check(_avi(1) + _pk(7, pay, 2) + _avi(3) + END,
                               [_whole(1), (7, 2, pay, SIZE), _whole(3), "end"])
                    # Also as the last packet before the connection closes.
                    self.assertEqual(
                        _read([_avi(1) + _pk(7, pay, 2)]),
                        [_whole(1), (7, 2, pay, SIZE)])

    def test_weak_lookalikes_do_not_mislead_the_search_in_a_cut_packet(self):
        for fake in (_pk(7, b"x" * 9, 3, b"zz12cd34"), _pk(7, b"x" * 9, 99),
                     _pk(7, b"", 3), HB_ZERO, bytes(60)):
            with self.subTest(fake=fake[:20]):
                part = _data(2)[:31] + fake + b"tail"
                stream = (_avi(1) + _pk(7, part.ljust(SIZE), 2)[:20 + len(part)]
                          + _avi(3) + _avi(4) + END)
                self.check(stream, [_whole(1), (7, 2, part, SIZE), _whole(3),
                                    _whole(4), "end"], False)

    def test_zeros_where_the_header_should_be_are_not_a_header(self):
        # Packet 2 is cut and packet 3 is zeros just where 2 was to end.
        for fwd in (FWD, bytes(8)):
            with self.subTest(fwd=fwd):
                one, two, four = (_pk(7, _data(n), n, fwd) for n in (1, 2, 4))
                three = _pk(7, bytes(SIZE), 3, fwd)
                self.check(one + two[:100] + three + four + END,
                           [_whole(1), _short(2, 80), (7, 3, bytes(SIZE), SIZE),
                            _whole(4), "end"])

    def test_repeated_id_is_still_a_header(self):
        self.check(_avi(1) + _avi(2) + _avi(2) + _avi(1) + _avi(3) + END,
                   [_whole(1), _whole(2), _whole(2), _whole(1), _whole(3), "end"])

    def test_long_pause_inside_a_packet_is_not_a_cut(self):
        with patch.object(netcl_tcp, "FILE_LOST_SECONDS", 0.0):
            two = _avi(2)
            chunks = [_avi(1) + two[:150]] + [PAUSE] * 30 + [two[150:] + END]
            self.assertEqual(_read(chunks), [_whole(1), _whole(2), "end"])

    def test_pause_raises_and_keeps_the_bytes(self):
        c = _client([_avi(1), PAUSE, _avi(2)])
        with self.assertRaises(socket.timeout):
            c.recv_file()
        self.assertEqual(c.recv_file(), _avi(1))

    def test_close_gives_the_complete_packets_then_nothing(self):
        self.assertEqual(_read([_avi(1) + _avi(2)]), [_whole(1), _whole(2)])
        self.assertEqual(_read([_avi(1) + _avi(2)[:90]]), [_whole(1)])
        self.assertEqual(_read([_avi(1)[:90] + _avi(2)]), [_short(1, 70), _whole(2)])

    def test_cut_settles_when_the_stream_ends_just_past_the_announced_end(self):
        # The next packet has fully arrived, but ends 1..19 bytes later.
        for extra in range(1, 20):
            with self.subTest(extra=extra):
                self.assertEqual(
                    _read([_avi(1)[:170] + _avi(2, 30 + extra)]),
                    [_short(1, 150), _whole(2, 30 + extra)])
                # An intact packet stays whole; the scrap after it is dropped.
                self.assertEqual(_read([_avi(1) + _avi(2)[:extra]]), [_whole(1)])

    def test_repeated_id_after_a_cut_is_a_header_too(self):
        for again in (1, 2):
            self.check(_avi(1) + _avi(2)[:120] + _avi(again) + _avi(3) + END,
                       [_whole(1), _short(2, 100), _whole(again), _whole(3), "end"])

    def test_impossible_control_message_and_media_headers_are_skipped(self):
        for bad in (_pk(100, b"z" * 50000, fwd=b"0" * 8)[:20],
                    _pk(0, b"\xff" * 60000)[:20], _pk(0, b"\xff" * 50),
                    _pk(1, b"z" * 50000)[:20]):
            with self.subTest(bad=bad[:20]):
                self.assertEqual(_read([_avi(1) + bad + _avi(2) + END]),
                                 [_whole(1), _whole(2), "end"])

    def test_state_is_forgotten_on_close_and_new_file(self):
        for reset in ("close", "start_file"):
            c = _client([_avi(500) + END])
            c.recv_file()
            getattr(c, reset)()
            c._rxbuf.clear()
            c._socket = _Raw([_pk(7, b"new", 1, b"other-id") + END])
            self.assertEqual(c.recv_file(), _pk(7, b"new", 1, b"other-id"))

    def test_impossible_header_gives_up_after_the_time_limit(self):
        for stream in (_avi(1) + _pk(100, b"z" * 50000)[:400],
                       _pk(0, b"\xff" * 60000)[:400],
                       _avi(1) + bytes(400), _avi(1) + HB_ZERO + b"\xff" * 400):
            with patch.object(netcl_tcp, "FILE_LOST_SECONDS", 0.1):
                c = _client([stream], quiet=True)
                t0 = time.monotonic()
                with self.assertRaises(netcl_tcp_mod.LostPlace) as ctx:
                    for _ in range(5000):
                        try:
                            c.recv_file()
                        except (socket.timeout, HeartbeatSkip):
                            pass
                self.assertTrue(0.09 < time.monotonic() - t0 < 0.6)
        self.assertRegex(str(ctx.exception), r"240\b.*4294967295.*65535")
        self.assertEqual(netcl_tcp.FILE_LOST_SECONDS, 5.0)

    def test_impossible_header_gives_up_after_64_kb(self):
        c = _client([_avi(1)] + [b"\xff" * 1024] * 200)
        with self.assertRaises(netcl_tcp_mod.LostPlace):
            c.recv_file()
        left = len(c._socket._chunks)
        self.assertTrue(134 <= left <= 137, left)

    def test_heartbeat_is_answered(self):
        c = _client([HB_ZERO])
        with self.assertRaises(HeartbeatSkip):
            c.recv_file()
        self.assertEqual(prot_udp.resp(c._socket.sent[0]).cmd, 100)

    def test_recv_still_trusts_the_length_and_holds_nothing(self):
        c = _client([_avi(1)[:120] + _avi(2)], quiet=True)
        self.assertEqual(c.recv(), (_avi(1)[:120] + _avi(2))[:220])
        c = _client([_avi(1)], quiet=True)
        self.assertEqual(c.recv(), _avi(1))


class GetFileTests(unittest.TestCase):
    START = _pk(0, b'{"code":407,"status":200}')

    def get(self, stream, quiet=True, **kw):
        c = _client([self.START, stream], quiet)
        cam = v720_ap(c)
        seen = []
        _, data = cam.get_file(20260101, 1, 2, lambda i, n: seen.append((i, n)), **kw)
        return cam, bytes(data), seen, c._socket

    def test_cut_tail_becomes_zeros_and_its_id_is_confirmed(self):
        with patch.object(v720_ap, "SD_CONFIRM_INTERVAL", 0.0):
            cam, data, seen, raw = self.get(
                _avi(1) + _avi(2)[:100] + _avi(3) + _avi(4) + END)
        self.assertEqual(data, _data(1) + _data(2)[:80] + bytes(120)
                         + _data(3) + _data(4))
        self.assertEqual(cam.last_file_lost, 120)
        self.assertEqual(cam.last_file_status, "end_411")
        self.assertEqual(seen, [(1, 200), (2, 80), (3, 200), (4, 200)])
        ids = [struct.unpack("<L", s[20:24])[0] for s in raw.sent
               if prot_udp.resp(s).cmd == 605]
        self.assertEqual(ids, [1, 2, 3, 4])

    def test_missing_ids_become_zeros(self):
        cam, data, _, _ = self.get(_avi(1) + _avi(4) + _avi(5, 30) + END)
        self.assertEqual(data, _data(1) + bytes(400) + _data(4) + _data(5, 30))
        self.assertEqual(cam.last_file_lost, 400)

    def test_repeated_ids_are_ignored(self):
        cam, data, _, _ = self.get(
            _avi(1) + _avi(2) + _avi(2) + _avi(1) + _avi(3) + END)
        self.assertEqual(data, _data(1) + _data(2) + _data(3))
        self.assertEqual(cam.last_file_lost, 0)

    def test_each_file_starts_afresh_on_the_same_connection(self):
        cam, _, _, _ = self.get(_avi(1) + _avi(3) + END)
        self.assertEqual(cam.last_file_lost, 200)
        cam._socket._socket = _Raw([self.START, _pk(7, b"new", 1, b"other-id") + END])
        _, data = cam.get_file(20260101, 1, 3)
        self.assertEqual(data, b"new")
        self.assertEqual(cam.last_file_lost, 0)

    def test_lost_place_ends_with_bad_header_and_a_reason(self):
        with patch.object(netcl_tcp, "FILE_LOST_SECONDS", 0.05), \
                patch.object(netcl_tcp, "warn") as warn:
            t0 = time.monotonic()
            cam, data, _, raw = self.get(_avi(1) + _avi(2) + b"\xff" * 300)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(cam.last_file_status, "bad_header")
        self.assertEqual(data, _data(1))
        self.assertIn("4294967295", str(warn.call_args))
        self.assertEqual(raw.gettimeout(), 30.0)

    def test_end_message_already_received_counts_when_time_runs_out(self):
        now = [0.0]

        def tick():
            now[0] += 1.0
            return now[0]
        c = _client([self.START, _avi(1) + _avi(2) + END], quiet=True)
        cam = v720_ap(c)
        with patch.object(cam, "_wait_sd_start",
                          side_effect=lambda _t: prot_json_udp.resp(c.recv())), \
                patch("v720_ap.time.monotonic", side_effect=tick):
            _, data = cam.get_file(20261223, 10, 5, total_timeout=3.5)
        self.assertEqual(data, _data(1) + _data(2))
        self.assertEqual(cam.last_file_status, "end_411")

    def test_giving_up_keeps_what_was_held(self):
        cam, data, _, _ = self.get(_avi(1) + _avi(2), idle_timeout=0.05)
        self.assertEqual((cam.last_file_status, data),
                         ("timeout", _data(1) + _data(2)))
        cam, data, _, _ = self.get(_avi(1)[:90] + _avi(2)[:90], idle_timeout=0.05)
        self.assertEqual(data, _data(1)[:70] + bytes(130))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        p = patch.object(ag, "SNAP_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def download(self, size, lost, want, status="end_411"):
        cam = types.SimpleNamespace(
            last_file_status=status, last_file_lost=lost,
            avi_file_info=lambda *_: {"fileSize": want},
            get_file=lambda *_: ({}, None if size is None else b"x" * size))
        web = types.SimpleNamespace(wfile=io.BytesIO(), codes=[])
        web._send = lambda code, *_: web.codes.append(code)
        with patch.object(ag, "_sd_call", side_effect=lambda fn: fn(cam)), \
                patch.object(ag, "_transcode_sd", return_value=None), \
                patch.object(ag, "log") as log:
            ag.Handler._sd_download(
                web, {"date": ["20260101"], "hours": ["1"], "minute": ["2"]})
        log.assert_called_once_with("ap-gateway")
        calls = log.return_value.method_calls
        self.assertEqual(len(calls), 1, calls)
        level, args, _ = calls[0]
        return (web.codes[0], web.wfile.getvalue().decode(), level,
                args[0] % args[1:])

    def test_whole(self):
        code, body, level, line = self.download(300000, 0, 300000)
        self.assertEqual(json.loads(body), {
            "file": "ap-camera-sd-20260101-010200.avi", "bytes": 300000,
            "mp4": None, "missing": 0})
        self.assertEqual((code, level), (200, "info"))
        for part in ("ap-camera-sd-20260101-010200", "end_411", "300000 of 300000"):
            self.assertIn(part, line)

    def test_full_length_with_holes_is_called_gaps(self):
        for want in (300000, -1):
            with self.subTest(want=want):
                _, body, level, line = self.download(300000, 5000, want)
                res = json.loads(body)
                self.assertEqual(res["file"], "ap-camera-sd-20260101-010200-gaps.avi")
                self.assertEqual(res["missing"], 5000)
                self.assertEqual(level, "warn")
                self.assertRegex(line, r"295000 of .*\b5000\b")
        self.assertEqual([s["name"] for s in ag._list_shots()], [res["file"]])
        self.assertEqual(ag._list_shots()[0]["kind"], "file")

    def test_short_wins_over_gaps(self):
        _, body, level, line = self.download(300000, 5000, 400000, "timeout")
        res = json.loads(body)
        self.assertEqual(res["file"], "ap-camera-sd-20260101-010200-part.avi")
        self.assertEqual(res["missing"], 105000)
        self.assertEqual(level, "warn")
        self.assertRegex(line, r"timeout.*295000 of 400000.*105000")

    def test_stub_limit_and_message_count_received_bytes_only(self):
        code, body, level, _ = self.download(270000, 20000, 400000, "eof")
        self.assertEqual((code, level), (502, "warn"))
        self.assertIn("camera sent 250000 of 400000 bytes", body)
        self.assertEqual(os.listdir(self.dir), [])

    def test_nothing_received_is_logged_too(self):
        for size in (None, 0):
            code, _, level, line = self.download(size, 0, 400000, "rejected")
            self.assertEqual((code, level), (502, "warn"))
            self.assertRegex(line, "rejected.*0 of 400000.*400000")

    def test_only_holes_is_not_kept(self):
        code, _, _, _ = self.download(300000, 300000, 300000)
        self.assertEqual((code, os.listdir(self.dir)), (502, []))

    def test_made_up_recording_plays_past_the_damage(self):
        src = os.path.join(self.dir, "src.avi")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "testsrc=s=320x240:r=10:d=6", "-f", "lavfi", "-i",
             "sine=r=8000:d=6", "-c:v", "mjpeg", "-c:a", "pcm_s16le", src],
            check=True, timeout=60)
        with open(src, "rb") as fh:
            avi = fh.read()
        packets = [_pk(7, avi[i:i + 7168], n)
                   for n, i in enumerate(range(0, len(avi), 7168), 1)]
        hit = len(packets) // 3
        packets[hit] = packets[hit][:2356]
        cam = v720_ap(_client([GetFileTests.START, b"".join(packets) + END], True))
        _, data = cam.get_file(20260101, 1, 2)
        self.assertEqual((len(data), cam.last_file_lost), (len(avi), 4832))
        path = os.path.join(self.dir, "x-gaps.avi")
        with open(path, "wb") as fh:
            fh.write(data)
        self.assertEqual(ag._transcode_sd(path), "x-gaps.mp4")
        out = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:frame=media_type,pts_time", "-of", "json",
             path[:-4] + ".mp4"],
            check=True, timeout=60, capture_output=True).stdout)
        self.assertAlmostEqual(float(out["format"]["duration"]), 6.0, delta=0.3)
        for kind, least in (("video", 35), ("audio", 26)):
            late = [f for f in out["frames"] if f["media_type"] == kind
                    and float(f["pts_time"]) >= 2.4]
            self.assertGreaterEqual(len(late), least, kind)
        # The last pictures are the real ones, not a frozen or grey repeat.
        psnr = subprocess.run(
            ["ffmpeg", "-v", "info", "-ss", "4", "-i", src, "-ss", "4", "-i",
             path[:-4] + ".mp4", "-lavfi", "[0:v]format=yuv420p[a];[a][1:v]psnr",
             "-f", "null", "-"],
            check=True, timeout=60, capture_output=True, text=True).stderr
        self.assertGreater(float(psnr.split("min:")[1].split()[0]), 25.0)


if __name__ == "__main__":
    unittest.main()
