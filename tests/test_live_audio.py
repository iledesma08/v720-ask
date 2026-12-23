"""Tests for live audio streaming (GET /dev/ap-camera/audio-live).

Uses only localhost loopback and no camera.
"""
import http.client
import io
import json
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


class _QuietHandler(ag.Handler):
    on_audio_done = None
    on_audio_write = None

    def log_message(self, format, *args):  # noqa: A002
        pass

    def _audio_live(self):
        done = type(self).on_audio_done
        hook = type(self).on_audio_write
        if hook is not None:
            real_wfile = self.wfile

            class _ProxyWfile:
                def write(self, data):
                    hook(data)
                    return real_wfile.write(data)

                @property
                def closed(self):
                    return real_wfile.closed

                def __getattr__(self, name):
                    return getattr(real_wfile, name)

            self.wfile = _ProxyWfile()
        try:
            return super()._audio_live()
        finally:
            if done is not None:
                done.set()


class _LiveAudioTestBase(unittest.TestCase):
    def setUp(self):
        _QuietHandler.on_audio_done = None
        _QuietHandler.on_audio_write = None
        ag._live_register(None)
        with ag._live_audio_cond:
            del ag._audio_chunks[:]
            ag._live_audio_log.clear()
            ag._live_audio_seq[0] = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.server_thread.start()

    def tearDown(self):
        ag._live_register(None)
        _QuietHandler.on_audio_done = None
        _QuietHandler.on_audio_write = None
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2.0)
        with ag._live_audio_cond:
            del ag._audio_chunks[:]
            ag._live_audio_log.clear()
            ag._live_audio_seq[0] = 0

    def _connect(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4.0)
        conn.request("GET", f"/dev/{ag.UID}/audio-live")
        return conn, conn.getresponse()

    def _read_exact(self, resp, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = resp.read(n - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)


class WavHeaderTest(unittest.TestCase):
    def test_wav_header_fields(self):
        hdr = ag._wav_header_s16le_8k_mono()
        self.assertEqual(len(hdr), 44)
        riff, riff_size, wave = struct.unpack("<4sI4s", hdr[0:12])
        fmt_id, fmt_size, audio_fmt, channels, sample_rate, byte_rate, \
            block_align, bits = struct.unpack("<4sIHHIIHH", hdr[12:36])
        data_id, data_size = struct.unpack("<4sI", hdr[36:44])

        self.assertEqual(riff, b"RIFF")
        self.assertEqual(wave, b"WAVE")
        self.assertEqual(fmt_id, b"fmt ")
        self.assertEqual(fmt_size, 16)
        self.assertEqual(audio_fmt, 1)
        self.assertEqual(channels, 1)
        self.assertEqual(sample_rate, 8000)
        self.assertEqual(byte_rate, 16000)
        self.assertEqual(block_align, 2)
        self.assertEqual(bits, 16)
        self.assertEqual(data_id, b"data")
        self.assertEqual(data_size, 0x7FFFFFFF)
        self.assertEqual(riff_size, 36 + data_size)


class AudioLiveEndpointTest(_LiveAudioTestBase):
    def test_returns_409_without_live(self):
        conn, resp = self._connect()
        try:
            body = resp.read()
            self.assertEqual(resp.status, 409)
            self.assertEqual(
                resp.getheader("Content-type"), "application/json")
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertEqual(json.loads(body.decode()), {"error": "no-live"})
        finally:
            conn.close()

    def test_streams_wav_header_then_live_edge_and_fresh_chunks(self):
        ag._live_register(object())
        ag._push_audio(b"OLD1")
        ag._push_audio(b"OLD2")
        ag._push_audio(b"EDGE")

        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-type"), "audio/wav")
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")

            hdr = self._read_exact(resp, 44)
            self.assertEqual(hdr, ag._wav_header_s16le_8k_mono())

            primed = self._read_exact(resp, 4)
            self.assertEqual(primed, b"EDGE")

            def push_later():
                time.sleep(0.05)
                ag._push_audio(b"NEW1")
                ag._push_audio(b"NEW2")
                time.sleep(0.05)
                ag._live_register(None)

            pusher = threading.Thread(target=push_later, daemon=True)
            pusher.start()
            tail = resp.read()
            pusher.join(timeout=2.0)

            self.assertNotIn(b"OLD1", primed + tail)
            self.assertNotIn(b"OLD2", primed + tail)
            self.assertEqual(tail, b"NEW1NEW2")
        finally:
            conn.close()

    def test_stream_ends_promptly_when_live_ends(self):
        ag._live_register(object())
        with patch.object(ag, "_AUDIO_WAIT_TIMEOUT", 2.0):
            conn, resp = self._connect()
            try:
                self.assertEqual(resp.status, 200)
                hdr = self._read_exact(resp, 44)
                self.assertEqual(len(hdr), 44)

                done = threading.Event()
                t0 = time.monotonic()

                def read_until_eof():
                    resp.read()
                    done.set()

                reader = threading.Thread(target=read_until_eof, daemon=True)
                reader.start()
                time.sleep(0.1)
                ag._live_register(None)
                self.assertTrue(
                    done.wait(timeout=0.5),
                    "audio-live stream stayed open waiting after live ended")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
            finally:
                conn.close()

    def test_clearing_clip_audio_preserves_live_log(self):
        ag._live_register(object())
        ag._push_audio(b"AAAA")
        ag._push_audio(b"BBBB")
        with ag._live_audio_cond:
            seq_before = ag._live_audio_seq[0]

        with ag._audio_lock:
            del ag._audio_chunks[:]

        with ag._live_audio_cond:
            self.assertEqual(list(ag._live_audio_log), [b"AAAA", b"BBBB"])
            self.assertEqual(ag._live_audio_seq[0], seq_before)

        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self._read_exact(resp, 44)
            primed = self._read_exact(resp, 4)
            self.assertEqual(primed, b"BBBB")
            ag._live_register(None)
            self.assertEqual(resp.read(), b"")
        finally:
            conn.close()

    def test_idle_listener_thread_exits_after_client_disconnect(self):
        done = threading.Event()
        _QuietHandler.on_audio_done = done
        ag._live_register(object())
        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self._read_exact(resp, 44)
        finally:
            resp.close()
            conn.close()
        self.assertTrue(
            done.wait(timeout=1.2),
            "handler thread outlived disconnected idle listener")

    def test_new_session_clears_previous_audio_before_listener_reads(self):
        ag._push_audio(b"PAST")
        ag._live_register(object())
        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self._read_exact(resp, 44)
            ag._push_audio(b"NOW!")
            got = self._read_exact(resp, 4)
            self.assertEqual(got, b"NOW!")
            ag._live_register(None)
            self.assertEqual(resp.read(), b"")
        finally:
            conn.close()

    def test_listener_from_session_a_stops_when_session_b_registers(self):
        done_a = threading.Event()
        _QuietHandler.on_audio_done = done_a
        ag._live_register(object())
        ag._push_audio(b"A111")

        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self._read_exact(resp, 44)
            self.assertEqual(self._read_exact(resp, 4), b"A111")

            # Publish session B without an intervening None registration.
            ag._live_register(object())
            ag._push_audio(b"B222")

            self.assertTrue(
                done_a.wait(timeout=1.0),
                "session A listener stayed alive into session B")
            tail = resp.read()
            self.assertNotIn(b"B222", tail)
            self.assertEqual(tail, b"")
        finally:
            conn.close()

    def test_ptz_dead_socket_ends_listener_promptly(self):
        done = threading.Event()
        _QuietHandler.on_audio_done = done
        ag._live_register(object())

        with patch.object(ag, "_AUDIO_WAIT_TIMEOUT", 2.0):
            conn, resp = self._connect()
            try:
                self.assertEqual(resp.status, 200)
                self._read_exact(resp, 44)

                handler = object.__new__(_QuietHandler)
                handler.wfile = io.BytesIO()
                handler._send = lambda *a: None
                with patch.object(ag, "_ptz_repeat",
                                  side_effect=OSError("dead socket")), \
                     patch.object(ag, "_cam_acquire", return_value=False):
                    handler._ptz({"dir": ["1"], "ms": ["200"]})

                self.assertFalse(ag._live_session()[0])
                self.assertTrue(
                    done.wait(timeout=0.5),
                    "listener stayed alive after _ptz dead-socket clear")
                self.assertEqual(resp.read(), b"")
            finally:
                conn.close()

    def test_ir_dead_socket_ends_listener_promptly(self):
        done = threading.Event()
        _QuietHandler.on_audio_done = done
        ag._live_register(object())

        with patch.object(ag, "_AUDIO_WAIT_TIMEOUT", 2.0):
            conn, resp = self._connect()
            try:
                self.assertEqual(resp.status, 200)
                self._read_exact(resp, 44)

                handler = object.__new__(_QuietHandler)
                handler.wfile = io.BytesIO()
                handler._send = lambda *a: None
                with patch.object(ag, "_send_pkt",
                                  side_effect=OSError("dead socket")), \
                     patch.object(ag, "_cam_acquire", return_value=False):
                    handler._ir({"on": ["1"]})

                self.assertFalse(ag._live_session()[0])
                self.assertTrue(
                    done.wait(timeout=0.5),
                    "listener stayed alive after _ir dead-socket clear")
                self.assertEqual(resp.read(), b"")
            finally:
                conn.close()

    def test_stalled_client_write_times_out(self):
        done = threading.Event()
        _QuietHandler.on_audio_done = done
        ag._live_register(object())
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        payload = b"X" * 65536
        stop_push = threading.Event()

        def flood():
            while not stop_push.is_set() and not done.is_set():
                ag._push_audio(payload)
                time.sleep(0.005)

        pusher = threading.Thread(target=flood, daemon=True)
        try:
            with patch.object(ag, "_AUDIO_WRITE_TIMEOUT", 0.25, create=True):
                sock.sendall(
                    f"GET /dev/{ag.UID}/audio-live HTTP/1.1\r\n"
                    "Host: 127.0.0.1\r\n\r\n".encode()
                )
                pusher.start()
                self.assertTrue(
                    done.wait(timeout=2.0),
                    "stalled client blocked handler thread")
        finally:
            stop_push.set()
            ag._live_register(None)
            pusher.join(timeout=1.0)
            sock.close()

    def test_more_than_64_chunks_between_reads(self):
        paused = threading.Event()
        resume = threading.Event()
        lock_free = []

        def pause_after_prime(data):
            if data == b"INIT":
                acquired = ag._audio_lock.acquire(blocking=False)
                lock_free.append(acquired)
                if acquired:
                    ag._audio_lock.release()
                paused.set()
                resume.wait(timeout=2.0)

        _QuietHandler.on_audio_write = pause_after_prime
        ag._live_register(object())
        ag._push_audio(b"INIT")

        conn, resp = self._connect()
        try:
            self.assertEqual(resp.status, 200)
            self._read_exact(resp, 44)
            self.assertTrue(paused.wait(timeout=1.0))
            self.assertEqual(lock_free, [True],
                             "network write held _audio_lock")

            for i in range(80):
                ag._push_audio(f"C{i:03d}".encode())
            resume.set()

            self.assertEqual(self._read_exact(resp, 4), b"INIT")
            got = self._read_exact(resp, 64 * 4)
            expected = b"".join(f"C{i:03d}".encode() for i in range(16, 80))
            self.assertEqual(got, expected)

            ag._live_register(None)
            self.assertEqual(resp.read(), b"")
        finally:
            resume.set()
            conn.close()


if __name__ == "__main__":
    unittest.main()
