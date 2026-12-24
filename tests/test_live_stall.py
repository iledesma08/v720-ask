"""A stalled video stream must be waited out, noticed or left cleanly.

Real _open_cam and netcl_tcp against a fake camera on 127.0.0.1.
"""
import http.client
import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ap_gateway as ag
import cmd_udp
from log import log
from prot_udp import prot_udp
from prot_json_udp import prot_json_udp

LIVE = "/dev/ap-camera/live"
SNAPSHOT = "/dev/ap-camera/snapshot"


def setUpModule():
    global _old_level
    _old_level = log.GLOBAL_LVL
    log.set_log_lvl(logging.WARNING)  # netcl_tcp dumps every packet


def tearDownModule():
    log.set_log_lvl(_old_level)


def _jpeg(tag):
    return b"\xff\xd8" + tag.encode() * 8 + b"\xff\xd9"


def _packets(tag):
    """One frame as two packets: the reader looks for EOI after SOI's."""
    img = _jpeg(tag)
    return [prot_udp(cmd=cmd_udp.P2P_UDP_CMD_JPEG,
                     payload=bytearray(part)).req()
            for part in (img[:10], img[10:])]


class Conn:
    def __init__(self, sock, number):
        self.sock = sock
        self.number = number
        self.closed = threading.Event()
        self._lock = threading.Lock()

    def raw(self, data):
        with self._lock:
            try:
                self.sock.sendall(data)
            except OSError:
                self.closed.set()

    def frame(self, tag):
        self.raw(b"".join(_packets(tag)))

    def stream(self, prefix, every=0.05):
        n = 0
        while not self.closed.is_set():
            n += 1
            self.frame(f"{prefix}{n};")
            time.sleep(every)


class FakeCamera:
    """Answers the handshake, then runs script(conn) on open-video."""

    def __init__(self, script):
        self.script = script
        self.conns = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.address = self.listener.getsockname()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        for s in [self.listener] + [c.sock for c in self.conns]:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def _accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            conn = Conn(sock, len(self.conns) + 1)
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        try:
            with conn.sock.makefile("rb") as rd:
                while True:
                    head = rd.read(20)
                    if len(head) < 20:
                        return
                    size = int.from_bytes(head[:4], "little")
                    self._answer(conn, prot_udp.resp(head + rd.read(size)))
        except (OSError, ValueError):
            pass
        finally:
            conn.closed.set()

    def _answer(self, conn, pkt):
        if pkt.cmd == cmd_udp.P2P_UDP_CMD_LIVE_MOTION:
            conn.raw(pkt.req())
        if pkt.cmd != cmd_udp.P2P_UDP_CMD_JSON:
            return
        msg = json.loads(bytes(pkt.payload))
        content = msg.get("content", {})
        if msg["code"] == cmd_udp.CODE_AP_CONNECT:
            conn.raw(prot_json_udp(json={"code": 501}).req())
        elif content.get("code") == cmd_udp.CODE_FORWARD_DEV_BASE_INFO:
            conn.raw(prot_json_udp(json={
                "code": 502, "content": {"version": "fake"}}).req())
        elif content.get("code") == cmd_udp.CODE_FORWARD_OPEN_A_OPEN_V:
            threading.Thread(target=self.script, args=(conn,),
                             daemon=True).start()


class Viewer:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.sendall(f"GET {LIVE} HTTP/1.0\r\n\r\n".encode())
        self.rd = self.sock.makefile("rb")

    def frame(self):
        length = None
        while True:
            line = self.rd.readline()
            if not line:
                raise AssertionError("live stream ended")
            if line.startswith(b"Content-length:"):
                length = int(line.split(b":")[1])
            elif line == b"\r\n" and length is not None:
                return self.rd.read(length)

    def until(self, prefix, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            img = self.frame()
            if img[2:].startswith(prefix.encode()):
                return img
        raise AssertionError(f"no frame {prefix!r} in {timeout}s")

    def close(self):
        self.rd.close()
        self.sock.close()


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def having(self, text):
        return [line for line in self.lines if text in line]


class _QuietHandler(ag.Handler):
    def log_message(self, format, *args):  # noqa: A002
        pass


def _wait_free(timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if ag._cam_holder["what"] is None:
            return True
        time.sleep(0.02)
    return False


class _Case(unittest.TestCase):
    def patch(self, *args, **kwargs):
        patcher = patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def timeouts(self, first, stall):
        self.patch(ag, "_FIRST_FRAME_TIMEOUT", first)
        self.patch(ag, "_STALL_TIMEOUT", stall)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.patch(ag, "SNAP_DIR", self.tmp)
        self.patch(ag, "SETTINGS_PATH", os.path.join(self.tmp, "s.json"))
        self.patch(ag, "print", create=True)
        self.patch(ag, "_latest_img", None)
        self.patch(ag, "_latest_ts", 0.0)
        self.logs = _Records()
        logger = logging.getLogger("ap-gateway")
        logger.addHandler(self.logs)
        self.addCleanup(logger.removeHandler, self.logs)

    def camera(self, script):
        cam = FakeCamera(script)
        self.addCleanup(cam.close)
        self.patch(ag, "CAMERA", cam.address)
        return cam

    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # Runs after the viewers close: no handler may leak into a later test.
        self.addCleanup(_wait_free, 10)
        self.port = server.server_address[1]

    def viewer(self):
        viewer = Viewer(self.port)
        self.addCleanup(viewer.close)
        return viewer

    def get(self, path, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=timeout)
        self.addCleanup(conn.close)
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()

    def later(self, delay, fn, *args):
        timer = threading.Timer(delay, fn, args)
        self.addCleanup(timer.cancel)
        timer.start()

    def one_frame_then_silence(self):
        def script(conn):
            conn.frame(f"a{conn.number};")

        return self.camera(script)


class StallTest(_Case):
    def test_short_stall_resumes_on_the_same_connection(self):
        def script(conn):
            conn.frame("a;")
            time.sleep(0.8)
            conn.stream("b")

        self.timeouts(0.4, 2.0)  # the stall outlasts the first-frame wait
        cam = self.camera(script)
        self.serve()
        viewer = self.viewer()
        self.assertEqual(viewer.frame(), _jpeg("a;"))
        self.assertEqual(viewer.frame(), _jpeg("b1;"))
        self.assertEqual(len(cam.conns), 1)

    def test_no_first_frame_gives_up_sooner_than_a_stall(self):
        self.timeouts(0.4, 4.0)
        cam = self.camera(lambda conn: None)
        sock = ag._open_cam(*cam.address)
        self.addCleanup(ag._close_cam, sock)
        ag._open_video(sock)
        start = time.monotonic()
        self.assertEqual(list(ag._iter_jpegs(sock, lambda: False)), [])
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(self.logs.having("video stalled"), [])

    def test_no_confirms_while_the_camera_plays_a_talk(self):
        talking = threading.Event()
        self.patch(ag._talk, "sounding", talking.is_set)
        cam = self.camera(lambda conn: conn.stream("a", every=0.01))
        confirms = []
        answer = cam._answer

        def spy(conn, pkt):
            if pkt.cmd == cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM:
                confirms.append(len(pkt.payload) // 4)
            answer(conn, pkt)

        cam._answer = spy
        self.serve()
        viewer = self.viewer()

        def confirms_in(seconds):
            before, end = len(confirms), time.monotonic() + seconds
            while time.monotonic() < end:
                self.assertTrue(viewer.frame())  # the video never stops
            return len(confirms) - before

        self.assertGreater(confirms_in(0.6), 1)
        talking.set()
        confirms_in(0.2)  # one may be on its way
        self.assertEqual(confirms_in(0.6), 0)
        talking.clear()
        self.assertGreater(confirms_in(0.6), 1)
        self.assertLess(max(confirms), 50)  # no pile-up from the talk

    def test_stall_inside_a_header_or_a_packet_keeps_the_framing(self):
        def script(conn):
            conn.frame("a;")
            first, second = _packets("b;")
            conn.raw(first[:7])  # inside the 20 byte header
            time.sleep(0.4)
            conn.raw(first[7:])
            conn.raw(second[:25])  # inside the payload
            time.sleep(0.4)
            conn.raw(second[25:])
            conn.stream("c")

        self.timeouts(1.5, 8.0)
        cam = self.camera(script)
        socks = []
        real_open = ag._open_cam

        def spy(*args):
            socks.append(real_open(*args))
            return socks[-1]

        self.patch(ag, "_open_cam", spy)
        self.serve()
        viewer = self.viewer()
        self.assertEqual(viewer.frame(), _jpeg("a;"))
        # A recv timeout drops the half-read packet.
        self.assertGreaterEqual(socks[0]._socket.gettimeout(),
                                ag._STALL_TIMEOUT + ag._LIVE_WRITE_TIMEOUT)
        for tag in ("b;", "c1;", "c2;"):
            self.assertEqual(viewer.frame(), _jpeg(tag))
        self.assertEqual(len(cam.conns), 1)

    def test_long_stall_reconnects_and_the_viewer_keeps_receiving(self):
        def script(conn):
            conn.frame("a;")
            if conn.number > 1:
                conn.stream("b")

        self.timeouts(1.0, 0.8)
        cam = self.camera(script)
        self.patch(_QuietHandler, "_sleep_or_gone", return_value=False)
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        start = time.monotonic()
        viewer.until("b", 3)
        self.assertGreaterEqual(time.monotonic() - start, 0.7)
        self.assertEqual(len(cam.conns), 2)
        self.assertEqual(len(self.logs.having("live video stalled")), 1)

    def test_camera_closing_is_noticed_before_the_give_up(self):
        def script(conn):
            if conn.number > 1:
                return conn.stream("b")
            conn.frame("a;")
            conn.sock.shutdown(socket.SHUT_RDWR)

        self.timeouts(5.0, 8.0)
        self.camera(script)
        self.patch(_QuietHandler, "_sleep_or_gone", return_value=False)
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        viewer.until("b", 2)
        self.assertEqual(self.logs.having("live video stalled"), [])

    def test_half_closed_camera_is_noticed_before_the_give_up(self):
        # Our 605 sends still work here, so only the read shows the end.
        def script(conn):
            conn.frame("a;")
            conn.sock.shutdown(socket.SHUT_WR)

        self.timeouts(5.0, 8.0)
        cam = self.camera(script)
        sock = ag._open_cam(*cam.address)
        self.addCleanup(ag._close_cam, sock)
        ag._open_video(sock)
        start = time.monotonic()
        self.assertEqual(list(ag._iter_jpegs(sock, lambda: False)),
                         [_jpeg("a;")])
        self.assertLess(time.monotonic() - start, 2.0)

    def test_time_spent_by_the_consumer_is_not_a_stall(self):
        go = threading.Event()

        def script(conn):
            conn.frame("a;")
            go.wait(5)
            conn.frame("b;")

        self.timeouts(1.0, 0.5)
        cam = self.camera(script)
        sock = ag._open_cam(*cam.address)
        self.addCleanup(ag._close_cam, sock)
        ag._open_video(sock)
        frames = ag._iter_jpegs(sock, lambda: False)
        self.addCleanup(frames.close)
        self.assertEqual(next(frames), _jpeg("a;"))
        time.sleep(0.8)
        self.later(0.1, go.set)
        self.assertEqual(next(frames, None), _jpeg("b;"))


class ViewerLeftTest(_Case):
    def test_leaving_during_a_stall_frees_the_camera_at_once(self):
        self.timeouts(2.0, 4.0)
        cam = self.one_frame_then_silence()
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        viewer.close()
        start = time.monotonic()
        self.assertTrue(_wait_free(1.0))
        # The camera must see the end too, not only our lock.
        self.assertTrue(cam.conns[0].closed.wait(1.0))
        self.assertLess(time.monotonic() - start, 1.5)
        time.sleep(0.1)
        self.assertEqual(len(cam.conns), 1)
        self.assertEqual(self.logs.having("stream died"), [])
        self.assertEqual(self.logs.having("live video stalled"), [])

    def test_sd_call_gets_the_camera_once_the_viewer_leaves(self):
        self.timeouts(2.0, 4.0)
        self.one_frame_then_silence()
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        self.later(0.2, viewer.close)
        start = time.monotonic()
        self.assertEqual(ag._sd_call(lambda _cam: "ok"), "ok")
        self.assertLess(time.monotonic() - start, 2.0)


class SnapshotTest(_Case):
    def setUp(self):
        super().setUp()
        self.patch(ag, "LATEST_MAX_AGE", 0.3)

    def hold(self, what):
        self.assertTrue(ag._cam_acquire(what))
        self.addCleanup(ag._cam_release)

    def test_during_a_live_stall_waits_for_the_next_frame(self):
        go = threading.Event()

        def script(conn):
            conn.frame("a;")
            go.wait(5)
            conn.frame("b;")

        self.timeouts(2.0, 4.0)
        self.camera(script)
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        time.sleep(0.4)
        self.later(0.3, go.set)
        self.assertEqual(self.get(SNAPSHOT), (200, _jpeg("b;")))

    def test_503_after_the_bound_when_no_frame_comes(self):
        self.timeouts(0.5, 0.6)
        self.serve()
        self.hold("live")
        start = time.monotonic()
        self.assertEqual(self.get(SNAPSHOT)[0], 503)
        self.assertGreaterEqual(time.monotonic() - start, 0.5)

    def test_other_holders_get_503_at_once(self):
        self.timeouts(2.0, 4.0)
        self.serve()
        self.hold("clip")
        start = time.monotonic()
        self.assertEqual(self.get(SNAPSHOT)[0], 503)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_takes_the_camera_when_the_viewer_lets_go(self):
        self.timeouts(2.0, 4.0)
        self.one_frame_then_silence()
        self.serve()
        self.assertTrue(ag._cam_acquire("live"))
        self.later(0.3, ag._cam_release)
        self.assertEqual(self.get(SNAPSHOT), (200, _jpeg("a1;")))

    def test_stops_waiting_when_the_requester_leaves(self):
        self.timeouts(2.0, 4.0)
        self.serve()
        self.hold("live")
        done = threading.Event()
        real = _QuietHandler._snapshot

        def spy(handler):
            real(handler)
            done.set()

        self.patch(_QuietHandler, "_snapshot", spy)
        client = socket.create_connection(("127.0.0.1", self.port))
        client.sendall(f"GET {SNAPSHOT} HTTP/1.0\r\n\r\n".encode())
        time.sleep(0.2)
        client.close()
        self.assertTrue(done.wait(1.0))


class ClipTest(_Case):
    def setUp(self):
        super().setUp()
        self.muxed = []
        stubs = {
            "numpy": types.SimpleNamespace(
                uint8=None, frombuffer=lambda data, dtype: data),
            "cv2": types.SimpleNamespace(
                IMREAD_COLOR=None,
                imdecode=lambda data, flag: types.SimpleNamespace(
                    data=data, shape=(2, 2, 3))),
        }
        modules = patch.dict(sys.modules, stubs)
        modules.start()
        self.addCleanup(modules.stop)

        def mux(dec, tmp, *_args):
            self.muxed.extend(d.data for d in dec)
            open(tmp, "wb").close()
            return True

        self.patch(ag, "_mux_ffmpeg", mux)

    def test_ends_on_time_in_the_middle_of_a_stall(self):
        self.timeouts(2.0, 4.0)
        self.one_frame_then_silence()
        start = time.monotonic()
        self.assertIsNotNone(ag._record_clip(0.5))
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(self.muxed, [_jpeg("a1;")])

    def test_a_stalled_clip_is_not_logged_as_live(self):
        self.timeouts(2.0, 0.4)
        self.one_frame_then_silence()
        self.assertTrue(ag._cam_acquire("clip"))
        self.addCleanup(ag._cam_release)
        ag._record_clip(3.0)
        self.assertEqual(self.logs.having("live video stalled"), [])
        self.assertEqual(len(self.logs.having("clip video stalled")), 1)

    def test_first_frame_after_the_end_is_still_recorded(self):
        def script(conn):
            time.sleep(0.8)
            conn.stream("a")

        self.timeouts(3.0, 4.0)
        self.camera(script)
        self.assertIsNotNone(ag._record_clip(0.3))
        self.assertEqual(self.muxed, [_jpeg("a1;")])


class FrameAgeTest(_Case):
    def age(self):
        return json.loads(self.get("/dev/list")[1])[0]["frame_age"]

    def test_null_unless_a_live_viewer_holds_the_camera(self):
        self.serve()
        self.assertIsNone(self.age())
        self.assertTrue(ag._cam_acquire("live"))
        self.addCleanup(ag._cam_release)
        self.assertIsNone(self.age())  # no frame has ever arrived
        self.patch(ag, "_latest_img", b"x")
        self.patch(ag, "_latest_ts", time.monotonic() - 2)
        self.assertAlmostEqual(self.age(), 2.0, delta=0.3)
        ag._cam_holder["what"] = "clip"
        self.assertIsNone(self.age())

    def test_grows_across_reconnects_and_resets_with_video(self):
        go = threading.Event()

        def script(conn):
            if conn.number == 1:
                return conn.frame("a;")
            go.wait(5)
            conn.stream("b")

        self.timeouts(4.0, 0.5)
        cam = self.camera(script)
        self.patch(_QuietHandler, "_sleep_or_gone", return_value=False)
        self.serve()
        viewer = self.viewer()
        viewer.frame()
        time.sleep(1.0)
        self.assertEqual(len(cam.conns), 2)
        self.assertGreaterEqual(self.age(), 0.9)
        go.set()
        viewer.until("b", 2)
        self.assertLess(self.age(), 0.4)


class KeepaliveTest(_Case):
    OPTIONS = ("TCP_KEEPIDLE", "TCP_KEEPINTVL", "TCP_KEEPCNT")

    def options(self, keepalive):
        with open(ag.SETTINGS_PATH, "w") as fh:
            json.dump({"camera_keepalive": keepalive}, fh)
        cam = self.one_frame_then_silence()
        sock = ag._open_cam(*cam.address)
        self.addCleanup(sock.close)
        return [sock._socket.getsockopt(socket.IPPROTO_TCP,
                                        getattr(socket, name))
                for name in self.OPTIONS]

    def defaults(self):
        with socket.socket() as sock:
            return [sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name))
                    for name in self.OPTIONS]

    def test_off_leaves_the_system_values(self):
        self.assertEqual(self.options(False), self.defaults())

    def test_on_sets_them_on_the_camera_socket(self):
        self.assertEqual(self.options(True), [1, 1, 30])

    def test_a_refused_option_does_not_break_the_connection(self):
        with open(ag.SETTINGS_PATH, "w") as fh:
            json.dump({"camera_keepalive": True}, fh)
        cam = self.one_frame_then_silence()
        with patch.object(socket, "TCP_KEEPCNT", 9999):
            sock = ag._open_cam(*cam.address, attempts=1)
        self.addCleanup(sock.close)
        # A 1 s probe with the default count would cut a stall short.
        self.assertEqual([sock._socket.getsockopt(socket.IPPROTO_TCP,
                                                  getattr(socket, name))
                          for name in self.OPTIONS], self.defaults())

    def test_setting_is_validated(self):
        self.assertIs(ag.DEFAULT_SETTINGS["camera_keepalive"], False)
        for value, expected in ((True, True), (0, False), (1, True)):
            cleaned, err = ag._validate_settings({"camera_keepalive": value})
            self.assertIsNone(err)
            self.assertIs(cleaned["camera_keepalive"], expected)
        for value in ("true", 2, None):
            self.assertIsNotNone(
                ag._validate_settings({"camera_keepalive": value})[1])
        for value, expected in ((True, True), (1, True), (2, False),
                                ("yes", False), (None, False)):
            with open(ag.SETTINGS_PATH, "w") as fh:
                json.dump({"camera_keepalive": value}, fh)
            self.assertIs(ag._load_settings()["camera_keepalive"], expected,
                          value)


class DefaultsTest(unittest.TestCase):
    def test_give_up_times(self):
        self.assertGreater(ag._STALL_TIMEOUT, 10.3)  # longest measured stall
        self.assertLessEqual(ag._STALL_TIMEOUT, 15)  # page snapshot timeout
        self.assertGreater(ag._STALL_TIMEOUT, ag._FIRST_FRAME_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
