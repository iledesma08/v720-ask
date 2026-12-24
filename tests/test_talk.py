"""Tests for talk-back (POST /dev/ap-camera/talk) and its A-law encoder.

Loopback only, no camera. Time is faked wherever pacing or limits matter.
"""
import http.client
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ap_gateway as ag
import cmd_udp
import g711
from log import log
from netcl_tcp import netcl_tcp
from prot_udp import prot_udp

TALK = f"/dev/{ag.UID}/talk"
OCTET = {"Content-Type": "application/octet-stream"}
HEADER = "<LHBB8sL"


def setUpModule():
    global _old_level
    _old_level = log.GLOBAL_LVL
    log.set_log_lvl(logging.WARNING)  # netcl_tcp dumps every packet


def tearDownModule():
    log.set_log_lvl(_old_level)


def pcm(samples):
    return struct.pack(f"<{len(samples)}h", *samples)


def chunk(packets=1, value=1000):
    """PCM that makes exactly `packets` talk packets."""
    return pcm([value] * (640 * packets))


def fields(packet):
    return struct.unpack_from(HEADER, packet)


class AlawTest(unittest.TestCase):
    def test_vendor_vectors(self):
        for sample, byte in ((0, 0xD5), (-1, 0x55), (1000, 0xFA),
                             (-32768, 0x2A)):
            self.assertEqual(g711.alaw_encode(pcm([sample])), bytes([byte]),
                             sample)

    def test_silence_constant_is_encoded_zero(self):
        self.assertEqual(g711.alaw_encode(pcm([0]))[0], g711.ALAW_SILENCE)

    def test_round_trip_error_is_bounded_for_every_sample(self):
        samples = list(range(-32768, 32768))
        decoded = struct.unpack(
            "<65536h", g711.alaw_decode(g711.alaw_encode(pcm(samples))))
        errors = [abs(a - b) for a, b in zip(samples, decoded)]
        self.assertLessEqual(max(errors), 512)
        self.assertLessEqual(
            max(e for s, e in zip(samples, errors) if abs(s) < 512), 8)

    def test_decode_vectors(self):
        self.assertEqual(g711.alaw_decode(b"\xfa\xd5\x55"),
                         pcm([1008, 8, -8]))

    def test_odd_length_is_rejected(self):
        with self.assertRaises(ValueError):
            g711.alaw_encode(b"\0\0\0")

    def test_constants(self):
        self.assertEqual(
            (g711.TALK_SAMPLE_RATE, g711.TALK_PCM_CHUNK,
             g711.TALK_ALAW_CHUNK, g711.TALK_PACKET_SEC, g711.ALAW_SILENCE),
            (8000, 1280, 640, 0.08, 0xD5))


class TalkPacketsTest(unittest.TestCase):
    def test_header_and_payload(self):
        packets = g711.pcm_to_talk_packets(chunk(2))
        self.assertEqual(len(packets), 2)
        for packet in packets:
            self.assertEqual(len(packet), 20 + 640)
            self.assertEqual(fields(packet),
                             (640, 4, 0, 0, b"00000000", 0))
            self.assertEqual(packet[20:], b"\xfa" * 640)

    def test_partial_tail_is_padded_with_silence(self):
        packets = g711.pcm_to_talk_packets(chunk(1) + pcm([1000] * 3))
        self.assertEqual(len(packets), 2)
        self.assertEqual(packets[1][20:], b"\xfa" * 3 + b"\xd5" * 637)
        self.assertEqual(fields(packets[1])[0], 640)

    def test_empty_or_odd_is_rejected(self):
        for bad in (b"", b"\0"):
            with self.assertRaises(ValueError):
                g711.pcm_to_talk_packets(bad)


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []
        self.on_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep()
        self.now += seconds


class FakeSock:
    """A live camera socket that records what is sent on it."""

    def __init__(self, clock=None, error=None):
        self.sent = []
        self.times = []
        self.clock = clock
        self.error = error
        self.on_send = None

    def send(self, data):
        if self.error is not None:
            raise self.error
        self.sent.append(data)
        if self.clock is not None:
            self.times.append(self.clock.now)
        if self.on_send is not None:
            self.on_send()


class _QuietHandler(ag.Handler):
    def log_message(self, format, *args):  # noqa: A002
        pass


class CameraSocketTest(unittest.TestCase):
    def test_small_packets_are_not_held_back(self):
        import socket

        from netcl_tcp import netcl_tcp

        with socket.create_server(("127.0.0.1", 0)) as server:
            cam = netcl_tcp(*server.getsockname())
            cam.open()
            self.addCleanup(cam.close)
            self.assertTrue(cam._socket.getsockopt(socket.IPPROTO_TCP,
                                                   socket.TCP_NODELAY))


class _TalkServer(unittest.TestCase):
    """The real handler and _Talk, with fake time and a fake live socket."""

    def setUp(self):
        self.clock = FakeClock()
        self.lines = []
        self.outq = 0
        self.playing_on = False     # True: talk() returns while it plays
        self.install()
        self.sock = FakeSock(self.clock)
        ag._live_register(self.sock)
        for name in ("_cam_acquire", "_open_cam"):
            patcher = patch.object(
                ag, name, side_effect=AssertionError("talk opened a camera"))
            self.addCleanup(patcher.stop)
            setattr(self, name.strip("_"), patcher.start())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(ag._live_register, None)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def install(self, **overrides):
        hooks = {"clock": self.clock, "sleep": self.clock.sleep,
                 "outq_fn": lambda sock: self.outq,
                 "log_fn": self.lines.append}
        hooks.update(overrides)
        patcher = patch.object(ag, "_talk", ag._Talk(**hooks))
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, method="POST", path=TALK, body=None, headers=OCTET):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5.0)
        try:
            conn.putrequest(method, path)
            headers = dict(headers)
            if body is not None:
                headers.setdefault("Content-Length", str(len(body)))
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders(body)
            resp = conn.getresponse()
            raw = resp.read()
            self.last_headers = resp.headers
            for key in resp.headers.keys():
                self.assertFalse(key.lower().startswith("access-control-"))
            if resp.getheader("Content-type") != "application/json":
                return resp.status, raw
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def talk(self, talk_id="a", body=None, end=False, headers=OCTET):
        query = f"?id={talk_id}" if talk_id else "?"
        if end:
            query += "&end=1"
        reply = self.request(path=TALK + query,
                             body=chunk() if body is None else body,
                             headers=headers)
        # A piece that is not the last is answered before it plays.
        with ag._talk._lock:
            self.assertTrue(ag._talk._lock.wait_for(
                lambda: not ag._talk._in_flight or self.playing_on, 5.0))
        return reply


class AccessTest(_TalkServer):
    def test_get_is_not_found(self):
        self.assertEqual(self.request(method="GET")[0], 404)

    def test_one_shot_reply(self):
        self.assertEqual(self.talk(None, chunk(2)),
                         (200, {"sent": 2, "dropped": 0}))
        self.assertEqual(self.last_headers["Cache-Control"], "no-store")
        self.assertEqual(self.last_headers["Connection"], "close")
        self.assertEqual(self.sock.sent, g711.pcm_to_talk_packets(chunk(2)))

    def test_sounding_from_the_first_packet_until_the_camera_is_done(self):
        during = []
        real = self.sock.send
        self.sock.send = lambda data: (during.append(ag._talk.sounding()),
                                       real(data))
        self.assertFalse(ag._talk.sounding())
        self.talk(None, chunk(2))
        self.assertEqual(during, [True, True])
        self.assertTrue(ag._talk.sounding())  # it plays about 0.5 s late
        self.clock.sleep(ag._TALK_IDLE_SEC)
        self.assertFalse(ag._talk.sounding())

    def test_content_type_must_be_octet_stream(self):
        for headers in ({}, {"Content-Type": "text/plain"},
                        {"Content-Type":
                         "application/x-www-form-urlencoded"}):
            self.assertEqual(self.talk(headers=headers),
                             (415, {"error": "bad-content-type"}), headers)
            self.assertEqual(self.last_headers["Cache-Control"], "no-store")
            self.assertEqual(self.last_headers["Connection"], "close")
        self.assertEqual(self.sock.sent, [])

    def test_content_type_parameters_are_accepted(self):
        headers = {"Content-Type": "Application/Octet-Stream; charset=binary"}
        self.assertEqual(self.talk(headers=headers)[0], 200)

    def test_fetch_site(self):
        for site in ("cross-site", "same-site", "none"):
            self.assertEqual(
                self.talk(headers={**OCTET, "Sec-Fetch-Site": site}),
                (403, {"error": "cross-site"}), site)
        self.assertEqual(self.sock.sent, [])
        self.assertEqual(self.talk(
            headers={**OCTET, "Sec-Fetch-Site": "same-origin"})[0], 200)

    def test_length_is_required(self):
        for headers in (OCTET, {**OCTET, "Content-Length": "abc"}):
            self.assertEqual(self.request(headers=headers),
                             (411, {"error": "length-required"}))

    def test_bad_lengths(self):
        for body in (b"", b"\0\0\0"):
            self.assertEqual(self.talk(body=body),
                             (400, {"error": "bad-length"}), len(body))
        self.assertEqual(self.request(body=b"", path=TALK + "?end=1"),
                         (400, {"error": "bad-length"}))
        self.assertEqual(
            self.request(headers={**OCTET, "Content-Length": "-2"}),
            (400, {"error": "bad-length"}))

    def test_body_limit(self):
        self.assertEqual(self.talk(body=bytes(16002)),
                         (413, {"error": "too-large"}))
        self.assertEqual(self.sock.sent, [])
        self.assertEqual(self.talk(None, bytes(16000))[1],
                         {"sent": 13, "dropped": 0})

    def test_stalled_body_times_out(self):
        with patch.object(ag, "_TALK_READ_TIMEOUT", 0.1):
            status, obj = self.request(
                headers={**OCTET, "Content-Length": "100"})
        self.assertEqual((status, obj), (408, {"error": "timeout"}))
        self.assertEqual(self.sock.sent, [])

    def test_short_body_is_refused(self):
        with socket.create_connection(self.server.server_address,
                                      timeout=5.0) as conn:
            conn.sendall(f"POST {TALK} HTTP/1.1\r\nHost: x\r\n"
                         "Content-Type: application/octet-stream\r\n"
                         "Content-Length: 100\r\n\r\n".encode() + bytes(10))
            conn.shutdown(socket.SHUT_WR)
            reply = b""
            while part := conn.recv(4096):
                reply += part
        self.assertTrue(reply.startswith(b"HTTP/1.1 400 "), reply)
        self.assertEqual(self.sock.sent, [])


class LiveSessionTest(_TalkServer):
    def test_no_live_never_opens_the_camera(self):
        ag._live_register(None)
        self.assertEqual(self.talk(), (409, {"error": "no-live"}))
        self.cam_acquire.assert_not_called()
        self.open_cam.assert_not_called()

    def test_reconnected_session_ends_the_talk(self):
        self.assertEqual(self.talk()[0], 200)
        other = FakeSock()
        ag._live_register(other)
        self.assertEqual(self.talk(), (409, {"error": "no-live"}))
        self.assertEqual(other.sent, [])
        # The state is gone, so the next press starts afresh.
        self.assertEqual(self.talk()[0], 200)
        self.assertEqual(len(other.sent), 1)

    def test_stale_run_from_dead_session_does_not_block_a_new_talker(self):
        self.assertEqual(self.talk("a")[0], 200)
        other = FakeSock()
        ag._live_register(other)
        # Within _TALK_IDLE_SEC and without end=1, the dead session's run is
        # stale: a different talker claims the new session at once...
        self.assertEqual(self.talk("b")[0], 200)
        self.assertEqual(len(other.sent), 1)
        # ...while the owner of a stale run is told there is no live session.
        third = FakeSock()
        ag._live_register(third)
        self.assertEqual(self.talk("b"), (409, {"error": "no-live"}))
        self.assertEqual(third.sent, [])
        # The state is gone, so the next press starts afresh.
        self.assertEqual(self.talk("a")[0], 200)
        self.assertEqual(len(third.sent), 1)

    def test_live_ending_mid_request_stops_the_sending(self):
        self.sock.on_send = lambda: ag._live_register(None)
        self.assertEqual(self.talk(None, body=chunk(5)),
                         (409, {"error": "no-live"}))
        self.assertEqual(len(self.sock.sent), 1)
        self.assertEqual(len(self.lines), 1)
        self.assertIn("sent=1", self.lines[0])

    def test_live_replaced_during_a_pacing_sleep(self):
        other = FakeSock()
        self.clock.on_sleep = lambda: ag._live_register(other)
        self.assertEqual(self.talk(None, body=chunk(5)),
                         (409, {"error": "no-live"}))
        self.assertEqual((len(self.sock.sent), other.sent), (1, []))

    def test_send_error_clears_the_dead_socket(self):
        for error in (OSError("broken"), socket.timeout("slow")):
            dead = FakeSock(error=error)
            ag._live_register(dead)
            with patch.object(ag, "_live_clear_if",
                              wraps=ag._live_clear_if) as clear:
                self.install()
                self.assertEqual(self.talk(None),
                                 (409, {"error": "no-live"}))
            clear.assert_called_once_with(dead)
            self.assertIsNone(ag._live_get())

    def test_client_gone_stops_the_sending(self):
        out = ag._Talk(clock=self.clock, sleep=self.clock.sleep,
                       log_fn=self.lines.append)
        result = out.play("a", chunk(5), lambda: len(self.sock.sent) >= 2)
        self.assertEqual(result, {"sent": 2, "dropped": 0})
        self.assertEqual(out.play("b", chunk(), lambda: False)["sent"], 1)


class OwnershipTest(_TalkServer):
    def test_second_talker_is_refused(self):
        self.assertEqual(self.talk("a")[0], 200)
        self.assertEqual(self.talk("b"), (503, {"error": "talk-busy"}))
        self.assertEqual(self.talk(None), (503, {"error": "talk-busy"}))
        self.assertEqual(self.talk("a")[0], 200)

    def test_busy_reply_does_not_wait_for_the_pacing(self):
        sleeping, resume = threading.Event(), threading.Event()

        def hold():
            sleeping.set()
            resume.wait(5.0)

        self.clock.on_sleep = hold
        first = []
        thread = threading.Thread(
            target=lambda: first.append(self.talk("a", chunk(2))))
        self.playing_on = True
        thread.start()
        try:
            self.assertTrue(sleeping.wait(5.0))
            started = time.monotonic()
            for talk_id in ("b", None):
                self.assertEqual(self.talk(talk_id),
                                 (503, {"error": "talk-busy"}), talk_id)
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            resume.set()
            thread.join(5.0)
        self.assertEqual(first, [(200, {"sent": 0, "dropped": 0})])
        with ag._talk._lock:
            ag._talk._lock.wait_for(lambda: not ag._talk._in_flight, 5.0)
        self.assertEqual(len(self.sock.sent), 2)

    def pause(self):
        """Hold the talk inside its first pacing sleep. (sleeping, resume)"""
        sleeping, resume = threading.Event(), threading.Event()

        def hold():
            sleeping.set()
            resume.wait(5.0)

        self.clock.on_sleep = hold
        self.addCleanup(resume.set)
        self.playing_on = True
        return sleeping, resume

    def later(self, *args, **kwargs):
        out = []
        thread = threading.Thread(
            target=lambda: out.append(self.talk(*args, **kwargs)), daemon=True)
        thread.start()
        return thread, out

    def test_next_piece_can_travel_while_one_plays(self):
        sleeping, resume = self.pause()
        self.assertEqual(self.talk("a", chunk(3)),
                         (200, {"sent": 0, "dropped": 0}))
        self.assertTrue(sleeping.wait(5.0))
        second, reply = self.later("a", chunk(3), end=True)
        second.join(0.3)
        self.assertEqual(reply, [])  # it waits for its turn
        resume.set()
        second.join(5.0)
        self.assertEqual(reply, [(200, {"sent": 3, "dropped": 0})])
        gaps = [b - a for a, b in zip(self.sock.times, self.sock.times[1:])]
        self.assertEqual([round(g, 6) for g in gaps], [0.08] * 5)

    def test_reply_counts_the_piece_before(self):
        self.talk("a", chunk(3))
        self.assertEqual(self.talk("a"), (200, {"sent": 3, "dropped": 0}))

    def test_new_talk_waits_for_the_last_piece_of_an_ended_one(self):
        sleeping, resume = self.pause()
        self.talk("a", chunk(3))
        self.assertTrue(sleeping.wait(5.0))
        self.talk("a", b"", end=True)
        second, reply = self.later("b")
        second.join(0.3)
        self.assertEqual(reply, [])
        resume.set()
        second.join(5.0)
        self.assertEqual(reply[0][0], 200)

    def test_piece_cancelled_while_waiting_is_not_played(self):
        sleeping, resume = self.pause()
        self.talk("a", chunk(3))
        self.assertTrue(sleeping.wait(5.0))
        body = chunk(3, 77)
        with socket.create_connection(self.server.server_address) as conn:
            conn.sendall(f"POST {TALK}?id=a HTTP/1.1\r\nHost: x\r\n"
                         "Content-Type: application/octet-stream\r\n"
                         f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            time.sleep(0.2)
        self.talk("a", b"", end=True)
        resume.set()
        self.playing_on = False
        self.assertEqual(self.talk("b")[0], 200)  # not held by the old talk
        self.assertNotIn(g711.pcm_to_talk_packets(chunk(1, 77))[0],
                         self.sock.sent)

    def test_idle_talker_loses_the_lock(self):
        self.talk("a")
        self.clock.now += 0.9
        self.assertEqual(self.talk("b")[0], 503)
        self.clock.now += 0.2
        self.assertEqual(self.talk("b")[0], 200)
        self.assertEqual(len(self.lines), 1)

    def test_empty_end_releases_at_once(self):
        self.talk("a")
        self.assertEqual(self.talk("a", b"", end=True),
                         (200, {"sent": 0, "dropped": 0, "ended": True}))
        self.assertEqual(len(self.lines), 1)
        self.assertEqual(self.talk("b")[0], 200)

    def test_empty_end_is_idempotent_and_needs_no_live(self):
        ag._live_register(None)
        for _ in range(2):
            self.assertEqual(self.talk("a", b"", end=True),
                             (200, {"sent": 0, "dropped": 0, "ended": True}))

    def test_empty_end_cannot_release_another_talker(self):
        self.talk("a")
        self.assertEqual(self.talk("b", b"", end=True),
                         (200, {"sent": 0, "dropped": 0, "ended": False}))
        self.assertEqual(self.talk("b")[0], 503)

    def test_end_on_the_last_chunk_releases(self):
        self.assertEqual(self.talk("a", end=True),
                         (200, {"sent": 1, "dropped": 0}))
        self.assertEqual(self.talk("b")[0], 200)

    def test_end_while_the_last_chunk_is_still_playing(self):
        ended = []
        self.clock.on_sleep = lambda: ended.append(ag._talk.end("a"))
        self.talk("a", chunk(2))
        self.assertEqual(len(self.sock.sent), 2)
        self.clock.on_sleep = None
        self.assertTrue(ended and all(ended))
        self.assertEqual(self.talk("b")[0], 200)

    def test_long_ids_are_cut(self):
        self.talk("x" * 70)
        self.assertEqual(self.talk("x" * 64)[0], 200)

    def test_summary_line(self):
        self.talk("a", chunk(2))
        self.assertEqual(self.lines, [])
        self.talk("a", end=True)
        self.assertEqual(self.lines, ["talk: 0.2s, sent=3, dropped=0"])


class LimitTest(_TalkServer):
    def test_talk_is_capped_and_followed_by_a_cooldown(self):
        start = self.clock.now
        for _ in range(100):
            status, obj = self.talk("a", bytes(16000))
            if status != 200:
                break
        self.assertEqual((status, obj), (429, {"error": "too-long"}))
        self.assertAlmostEqual(self.clock.now - start, 60.0, delta=0.1)
        self.assertLessEqual(len(self.sock.sent), 751)
        self.assertLess(self.sock.times[-1] - start, 60.0)
        self.assertEqual(len(self.lines), 1)
        tripped = self.clock.now
        self.clock.now = tripped + 4.9
        for talk_id in ("a", "b", None):
            self.assertEqual(self.talk(talk_id),
                             (429, {"error": "too-long"}), talk_id)
        self.clock.now = tripped + 5.0
        self.assertEqual(self.talk("b")[0], 200)

    def test_cap_reached_between_requests(self):
        self.talk("a")
        for _ in range(80):
            self.clock.now += 0.8
            status, _obj = self.talk("a")
            if status != 200:
                break
        self.assertEqual(status, 429)
        self.assertEqual(self.talk("b")[0], 429)


class PacingTest(_TalkServer):
    def test_packets_leave_80_ms_apart_without_holding_the_send_lock(self):
        locked = []
        self.clock.on_sleep = lambda: locked.append(ag._send_lock.locked())
        self.talk("a", chunk(3))
        self.talk("a", chunk(2))
        gaps = [b - a for a, b in zip(self.sock.times, self.sock.times[1:])]
        self.assertEqual(len(gaps), 4)
        for gap in gaps:
            self.assertAlmostEqual(gap, 0.08)
        self.assertTrue(locked)
        self.assertNotIn(True, locked)

    def test_a_late_chunk_is_not_sent_in_a_burst(self):
        self.talk("a")
        self.clock.now += 0.5
        self.talk("a", chunk(2))
        self.assertAlmostEqual(self.sock.times[2] - self.sock.times[1], 0.08)

    def test_backlog_drops_packets(self):
        self.outq = 4097
        self.talk("a", chunk(3))
        self.assertEqual(self.talk("a", chunk(2))[1],
                         {"sent": 0, "dropped": 3})
        self.assertEqual(self.sock.sent, [])
        self.outq = 4096
        self.assertEqual(self.talk("a", end=True)[1],
                         {"sent": 1, "dropped": 0})
        self.assertIn("sent=1, dropped=5", self.lines[0])


class OutqTest(unittest.TestCase):
    def test_unreadable_sockets_count_as_empty(self):
        self.assertEqual(ag._socket_outq(object()), 0)
        closed = netcl_tcp("127.0.0.1", 1)
        self.assertEqual(ag._socket_outq(closed), 0)
        closed._socket = socket.socket()
        closed._socket.close()
        self.assertEqual(ag._socket_outq(closed), 0)

    def test_counts_bytes_the_peer_has_not_taken(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            client = netcl_tcp(*server.getsockname())
            client.open()
            peer, _ = server.accept()
            try:
                client._socket.setblocking(False)
                try:
                    while True:
                        client._socket.send(bytes(65536))
                except BlockingIOError:
                    pass
                self.assertGreater(ag._socket_outq(client),
                                   ag._TALK_MAX_OUTQ)
            finally:
                peer.close()
                client.close()


class SharedSocketTest(_TalkServer):
    """Talk beside video, 605 confirms and PTZ on one real TCP socket."""

    def test_camera_gets_whole_packets_and_video_keeps_coming(self):
        # Real clock and default hooks: only the camera is fake.
        self.install(clock=time.monotonic, sleep=time.sleep,
                     outq_fn=ag._socket_outq)
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        client = netcl_tcp(*server.getsockname())
        client.open()
        camera, _ = server.accept()
        self.addCleanup(camera.close)
        self.addCleanup(client.close)
        ag._live_register(client)
        got, done = bytearray(), threading.Event()

        def read():
            while part := camera.recv(65536):
                got.extend(part)

        def push():
            while not done.is_set():
                for part in (b"\xff\xd8video", b"frame\xff\xd9"):
                    camera.sendall(prot_udp(
                        cmd=cmd_udp.P2P_UDP_CMD_JPEG,
                        payload=bytearray(part)).req())
                time.sleep(0.02)

        frames = []

        def watch():
            for frame in ag._iter_jpegs(client, done.is_set,
                                        confirm_interval=0.05):
                frames.append(frame)

        threads = [threading.Thread(target=f, daemon=True)
                   for f in (read, push, watch)]
        for thread in threads:
            thread.start()
        try:
            talked = []
            talker = threading.Thread(
                target=lambda: talked.append(self.talk("a", chunk(6), True)))
            talker.start()
            time.sleep(0.1)
            before = len(frames)
            status, obj = self.request(
                path=f"/dev/{ag.UID}/ptz?dir=1&ms=80", body=b"")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(obj)["via"]
                             if isinstance(obj, bytes) else obj["via"], "live")
            talker.join(5.0)
            self.assertEqual(talked, [(200, {"sent": 6, "dropped": 0})])
            self.assertGreater(len(frames), before + 5)
        finally:
            done.set()
            threads[1].join(2.0)
            threads[2].join(2.0)
            client._socket.shutdown(socket.SHUT_WR)
            threads[0].join(2.0)

        packets = []
        while got:
            size = struct.unpack_from("<L", got)[0]
            self.assertGreaterEqual(len(got), 20 + size)
            packets.append(bytes(got[:20 + size]))
            del got[:20 + size]
        self.assertEqual([p for p in packets if fields(p)[1] == 4],
                         g711.pcm_to_talk_packets(chunk(6)))
        self.assertTrue(any(b"motorState" in p for p in packets))


if __name__ == "__main__":
    unittest.main()
