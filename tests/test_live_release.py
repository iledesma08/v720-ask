"""The live handler must always give the camera back.

Uses only localhost loopback and no camera.
"""
import http.client
import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ap_gateway as ag

LIVE = "/dev/ap-camera/live"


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


class _ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)


class LiveReleaseTest(_ServerTestCase):
    def _patch(self, *args, **kwargs):
        patcher = patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _connect(self, rcvbuf=None):
        client = socket.socket()
        if rcvbuf:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.addCleanup(client.close)
        client.settimeout(5)
        client.connect(("127.0.0.1", self.port))
        client.sendall(f"GET {LIVE} HTTP/1.0\r\n\r\n".encode())
        return client

    def test_unreachable_camera_gives_up_and_frees_the_lock(self):
        opens = []

        def fail(*_args):
            opens.append(1)
            if len(opens) > 20:
                raise SystemExit  # stop a handler that never gives up
            raise TimeoutError("timed out")

        self._patch(ag, "_open_cam", side_effect=fail)
        self._patch(_QuietHandler, "_sleep_or_gone", return_value=False)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", LIVE)
        self.assertEqual(conn.getresponse().status, 502)
        self.assertTrue(_wait_free(2))
        self.assertEqual(len(opens), 6)

    def test_viewer_leaving_during_retries_frees_the_lock(self):
        opened = threading.Event()

        def fail(*_args):
            opened.set()
            raise TimeoutError("timed out")

        self._patch(ag, "_open_cam", side_effect=fail)
        client = self._connect()
        self.assertTrue(opened.wait(2))
        client.close()
        self.assertTrue(_wait_free(1.5))

    def test_frozen_viewer_loses_the_camera(self):
        streaming = threading.Event()

        def frames(_sock, stop):
            streaming.set()
            while not stop():
                yield b"x" * 200_000

        self._patch(ag, "_open_cam", return_value=object())
        self._patch(ag, "_open_video")
        self._patch(ag, "_close_cam")
        self._patch(ag, "_iter_jpegs", side_effect=frames)
        self._patch(ag, "_LIVE_WRITE_TIMEOUT", 0.3, create=True)
        self._connect(rcvbuf=4096)  # never reads
        self.assertTrue(streaming.wait(2))
        self.assertTrue(_wait_free(4))
        self.assertEqual(ag._open_cam.call_count, 1)


class VersionTest(_ServerTestCase):
    def _version(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/dev/list")
        return json.loads(conn.getresponse().read())[0]["version"]

    def test_list_reports_the_build(self):
        with patch.dict(os.environ, {"GATEWAY_VERSION": "abc1234-dirty"}):
            self.assertEqual(self._version(), "abc1234-dirty")

    def test_build_without_version_is_unknown(self):
        with patch.dict(os.environ, {"GATEWAY_VERSION": ""}):
            self.assertEqual(self._version(), "unknown")


if __name__ == "__main__":
    unittest.main()
