"""Unit and loopback simulation tests for SD downloads and AP TCP framing.

Uses only localhost loopback sockets and temporary directories. No camera or
external network is ever contacted.
"""
import hashlib
import http.client
import json
import logging
import os
import socket
import struct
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

import cmd_udp
import netcl_tcp as netcl_tcp_mod
from netcl_tcp import netcl_tcp
from prot_udp import prot_udp
from v720_ap import v720_ap
import ap_gateway as ag

_prev_disable = None


def setUpModule():
    global _prev_disable
    _prev_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)


def tearDownModule():
    if _prev_disable is not None:
        logging.disable(_prev_disable)


def _pk(cmd, payload=b"", pkg_id=0, msg_flag=0, deal_flag=0, fwd=b"00000000"):
    return struct.pack(
        "<LHBB8sL", len(payload), cmd, msg_flag, deal_flag, fwd, pkg_id
    ) + bytes(payload)


def _parse_605_ids(payload):
    return [
        struct.unpack_from("<L", payload, off)[0]
        for off in range(0, len(payload) - (len(payload) % 4), 4)
    ]


def _make_loopback_server(handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    errors = []

    def runner():
        try:
            conn, _ = srv.accept()
            try:
                handler(conn)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
        except OSError:
            pass
        except BaseException as exc:  # pragma: no cover - surfaced in test
            errors.append(exc)
        finally:
            try:
                srv.close()
            except OSError:
                pass

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    return port, t, errors


class _QuietHandler(ag.Handler):
    def log_message(self, format, *args):  # noqa: A002
        pass


class _FakeRawSocket:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.sent = []
        self.closed = False
        self._timeout = 30.0

    def recv(self, _n):
        if not self._chunks:
            return b""
        item = self._chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def sendall(self, data):
        self.sent.append(bytes(data))

    def gettimeout(self):
        return self._timeout

    def settimeout(self, t):
        self._timeout = t

    def close(self):
        self.closed = True


class NetclTcpFramingTests(unittest.TestCase):
    def _open_client(self, handler, timeout=1.0):
        port, t, errors = _make_loopback_server(handler)
        c = netcl_tcp("127.0.0.1", port)
        c.open()
        c._socket.settimeout(timeout)
        self.addCleanup(c.close)
        self.addCleanup(lambda: (t.join(timeout=2.0), self.assertEqual(errors, [])))
        return c

    def test_heartbeat_skip_is_ioerror_subclass(self):
        self.assertTrue(hasattr(netcl_tcp_mod, "HeartbeatSkip"))
        self.assertTrue(issubclass(netcl_tcp_mod.HeartbeatSkip, IOError))

    def test_fragmented_header_three_chunks_and_fragmented_payload(self):
        payload = bytes(range(250))
        frame = _pk(cmd_udp.P2P_UDP_CMD_AVI, payload, pkg_id=42)

        def srv(conn):
            conn.sendall(frame[:6])
            time.sleep(0.02)
            conn.sendall(frame[6:12])
            time.sleep(0.02)
            conn.sendall(frame[12:20])
            time.sleep(0.02)
            for off in range(20, len(frame), 37):
                conn.sendall(frame[off : off + 37])
                time.sleep(0.01)

        c = self._open_client(srv, timeout=1.0)
        got = c.recv()
        self.assertEqual(got, frame)

    def test_mid_header_timeout_resumes_without_losing_bytes(self):
        payload = b"hello-mid-header"
        frame = _pk(cmd_udp.P2P_UDP_CMD_AVI, payload, pkg_id=7)

        def srv(conn):
            conn.sendall(frame[:7])
            time.sleep(0.25)
            conn.sendall(frame[7:])

        c = self._open_client(srv, timeout=0.1)
        with self.assertRaises(socket.timeout):
            c.recv()
        c._socket.settimeout(1.0)
        self.assertEqual(c.recv(), frame)

    def test_mid_payload_timeout_resumes_and_keeps_next_packet_intact(self):
        p1 = b"A" * 500
        p2 = b"B" * 120
        f1 = _pk(cmd_udp.P2P_UDP_CMD_AVI, p1, pkg_id=1)
        f2 = _pk(cmd_udp.P2P_UDP_CMD_AVI, p2, pkg_id=2)

        def srv(conn):
            conn.sendall(f1[:150])
            time.sleep(0.25)
            conn.sendall(f1[150:] + f2)

        c = self._open_client(srv, timeout=0.1)
        with self.assertRaises(socket.timeout):
            c.recv()
        c._socket.settimeout(1.0)
        self.assertEqual(c.recv(), f1)
        self.assertEqual(c.recv(), f2)

    def test_mid_header_eof_returns_empty_bytes(self):
        frame = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"x" * 10, pkg_id=1)

        def srv(conn):
            conn.sendall(frame[:7])

        c = self._open_client(srv, timeout=1.0)
        self.assertEqual(c.recv(), b"")

    def test_mid_payload_eof_returns_empty_bytes(self):
        frame = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"x" * 100, pkg_id=1)

        def srv(conn):
            conn.sendall(frame[:60])

        c = self._open_client(srv, timeout=1.0)
        self.assertEqual(c.recv(), b"")

    def test_coalesced_multi_packet_delivery(self):
        f1 = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"first", pkg_id=1)
        f2 = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"second", pkg_id=2)
        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _FakeRawSocket([f1 + f2])
        self.assertEqual(c.recv(), f1)
        self.assertEqual(c.recv(), f2)
        self.assertEqual(c.recv(), b"")

    def test_heartbeat_zero_payload_replies_raises_and_keeps_framing(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        f_next = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"after-hb", pkg_id=9)
        received_replies = []

        def srv(conn):
            conn.sendall(hb + f_next)
            conn.settimeout(0.5)
            try:
                received_replies.append(conn.recv(4096))
            except socket.timeout:
                pass

        c = self._open_client(srv, timeout=1.0)
        with self.assertRaises(netcl_tcp_mod.HeartbeatSkip) as ctx:
            c.recv()
        self.assertIsInstance(ctx.exception, IOError)
        self.assertEqual(c.recv(), f_next)
        time.sleep(0.05)
        self.assertTrue(received_replies)
        pkt = prot_udp.resp(received_replies[0])
        self.assertIsNotNone(pkt)
        self.assertEqual(pkt.cmd, cmd_udp.P2P_UDP_CMD_HEARTBEAT)

    def test_heartbeat_nonzero_payload_drains_and_keeps_framing(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT, b"H" * 32)
        f_next = _pk(cmd_udp.P2P_UDP_CMD_AVI, b"after-hb-payload", pkg_id=11)
        received_replies = []

        def srv(conn):
            conn.sendall(hb + f_next)
            conn.settimeout(0.5)
            try:
                received_replies.append(conn.recv(4096))
            except socket.timeout:
                pass

        c = self._open_client(srv, timeout=1.0)
        with self.assertRaises(netcl_tcp_mod.HeartbeatSkip):
            c.recv()
        self.assertEqual(c.recv(), f_next)
        time.sleep(0.05)
        self.assertTrue(received_replies)
        pkt = prot_udp.resp(received_replies[0])
        self.assertIsNotNone(pkt)
        self.assertEqual(pkt.cmd, cmd_udp.P2P_UDP_CMD_HEARTBEAT)

    def test_request_skips_heartbeat_without_resending_or_sleeping(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        resp = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}')
        req = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":406}')
        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _FakeRawSocket([hb, hb, resp])
        with patch.object(netcl_tcp_mod.time, "sleep") as sleep_mock:
            got = c.request(req)
        self.assertEqual(got, resp)
        sent_jsons = [p for p in c._socket.sent if p == req]
        self.assertEqual(len(sent_jsons), 1)
        sleep_mock.assert_not_called()

    def test_request_retries_on_timeout(self):
        resp = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}')
        req = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":406}')
        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _FakeRawSocket([socket.timeout("blip"), resp])
        with patch.object(netcl_tcp_mod.time, "sleep") as sleep_mock:
            got = c.request(req)
        self.assertEqual(got, resp)
        self.assertEqual(c._socket.sent, [req, req])
        sleep_mock.assert_called_once()

    def test_request_returns_none_after_too_many_heartbeats(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        req = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":406}')
        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _FakeRawSocket([hb] * 15)
        with patch.object(netcl_tcp_mod.time, "sleep") as sleep_mock:
            got = c.request(req)
        self.assertIsNone(got)
        sent_jsons = [p for p in c._socket.sent if p == req]
        self.assertEqual(len(sent_jsons), 1)
        sleep_mock.assert_not_called()

    def test_heartbeat_reply_send_timeout_raises_non_timeout_oserror(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([hb])

        def _timeout_send(_data):
            raise socket.timeout("send stalled")

        raw.sendall = _timeout_send
        c._socket = raw
        with self.assertRaises(OSError) as ctx:
            c.recv()
        self.assertNotIsInstance(ctx.exception, socket.timeout)

    def test_recv_before_open_returns_none(self):
        c = netcl_tcp("127.0.0.1", 1)
        self.assertIsNone(c.recv())

    def test_close_clears_rxbuf(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([_pk(cmd_udp.P2P_UDP_CMD_AVI, b"x" * 50)[:15]])
        c._socket = raw
        c._rxbuf.extend(b"stale-bytes")
        c.close()
        self.assertTrue(raw.closed)
        self.assertEqual(len(c._rxbuf), 0)


class V720ApGetFileTests(unittest.TestCase):
    def _run_camera(self, handler, timeout=5.0):
        port, t, errors = _make_loopback_server(handler)
        c = netcl_tcp("127.0.0.1", port)
        c.open()
        c._socket.settimeout(timeout)
        self.addCleanup(c.close)
        self.addCleanup(lambda: (t.join(timeout=3.0), self.assertEqual(errors, [])))
        return c, v720_ap(c)

    def _drain_client_packets(self, conn, out_list, stop_ev):
        buf = bytearray()
        conn.settimeout(0.05)
        while not stop_ev.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 20:
                plen = struct.unpack_from("<L", buf, 0)[0]
                if len(buf) < 20 + plen:
                    break
                pkt = prot_udp.resp(bytes(buf[: 20 + plen]))
                del buf[: 20 + plen]
                if pkt is not None:
                    out_list.append(pkt)

    def test_default_timeout_constants(self):
        self.assertEqual(v720_ap.SD_RECV_SLICE, 1.0)
        self.assertEqual(v720_ap.SD_IDLE_TIMEOUT, 25.0)
        self.assertEqual(v720_ap.SD_TOTAL_TIMEOUT, 600.0)
        self.assertEqual(v720_ap.SD_HEARTBEAT_INTERVAL, 5.0)
        self.assertEqual(v720_ap.SD_CONFIRM_INTERVAL, 0.1)

    def test_perfect_link_byte_identical_across_heartbeat_and_mixed_commands(self):
        expected = bytearray()
        expected_cb = []
        client_pkts = []
        stop_drain = threading.Event()

        def srv(conn):
            conn.recv(4096)  # 406
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            dt = threading.Thread(
                target=self._drain_client_packets,
                args=(conn, client_pkts, stop_drain),
                daemon=True,
            )
            dt.start()
            try:
                for i in range(1, 31):
                    pl = struct.pack("<L", i) * 64
                    expected.extend(pl)
                    expected_cb.append((i, len(pl)))
                    conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, pl, pkg_id=i))
                    if i == 10:
                        # Interleave non-7 packets and zero/nonzero heartbeats
                        conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502,"msg":"noise"}', pkg_id=900))
                        conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_PCM, b"PCMPCM", pkg_id=901))
                        conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JPEG, b"\xff\xd8\xff\xd9", pkg_id=902))
                        conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT, b"", pkg_id=903))
                    if i == 20:
                        conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT, b"HB123456", pkg_id=904))
                    time.sleep(0.01)
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}', pkg_id=999))
                # Keep socket open after 411 to prove immediate stop.
                time.sleep(2.0)
            finally:
                stop_drain.set()
                dt.join(timeout=1.0)

        c, cam = self._run_camera(srv, timeout=5.0)
        cb_calls = []
        with patch.object(v720_ap, "SD_HEARTBEAT_INTERVAL", 0.08):
            t0 = time.monotonic()
            info, data = cam.get_file(
                20261223, 10, 5, lambda pid, sz: cb_calls.append((pid, sz))
            )
            elapsed = time.monotonic() - t0

        self.assertEqual(info["code"], 407)
        self.assertEqual(cam.last_file_status, "end_411")
        self.assertEqual(
            hashlib.sha256(data).hexdigest(),
            hashlib.sha256(expected).hexdigest(),
        )
        self.assertNotIn(b'"code":411', data)
        self.assertNotIn(b'"code":502', data)
        self.assertNotIn(b"PCMPCM", data)
        self.assertEqual(cb_calls, expected_cb)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(c._socket.gettimeout(), 5.0)

        time.sleep(0.1)
        confirms = [
            p for p in client_pkts if p.cmd == cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM
        ]
        self.assertTrue(confirms, "Expected 605 retransmission confirms")
        confirmed_ids = []
        for p in confirms:
            confirmed_ids.extend(_parse_605_ids(p.payload))
        self.assertTrue(confirmed_ids)
        self.assertTrue(all(1 <= pid <= 30 for pid in confirmed_ids), confirmed_ids)

        hbs = [p for p in client_pkts if p.cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT]
        self.assertTrue(hbs, "Expected client cmd=100 heartbeat")

        for p in client_pkts:
            if p.cmd == cmd_udp.P2P_UDP_CMD_JSON:
                try:
                    msg = json.loads(bytes(p.payload).decode("utf-8", "replace"))
                    self.assertNotEqual(msg.get("code"), cmd_udp.CODE_SDCARD_REQ_STOP_STREAM)
                except ValueError:
                    pass

    def test_stops_immediately_on_409_and_excludes_json(self):
        expected = bytearray()

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            for i in range(1, 6):
                pl = struct.pack("<L", i) * 32
                expected.extend(pl)
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, pl, pkg_id=i))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":409,"status":200}'))
            time.sleep(2.0)

        _, cam = self._run_camera(srv, timeout=5.0)
        t0 = time.monotonic()
        _, data = cam.get_file(20261223, 10, 5)
        elapsed = time.monotonic() - t0
        self.assertEqual(cam.last_file_status, "stop_409")
        self.assertEqual(bytes(data), bytes(expected))
        self.assertNotIn(b'"code":409', data)
        self.assertLess(elapsed, 1.0)

    def test_pause_resilience_mid_header_mid_payload_and_between_packets(self):
        p1 = b"1" * 200
        p2 = b"2" * 400
        p3 = b"3" * 200
        f1 = _pk(cmd_udp.P2P_UDP_CMD_AVI, p1, pkg_id=1)
        f2 = _pk(cmd_udp.P2P_UDP_CMD_AVI, p2, pkg_id=2)
        f3 = _pk(cmd_udp.P2P_UDP_CMD_AVI, p3, pkg_id=3)

        stop_drain = threading.Event()
        client_pkts = []

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            dt = threading.Thread(
                target=self._drain_client_packets,
                args=(conn, client_pkts, stop_drain),
                daemon=True,
            )
            dt.start()
            try:
                # Pause mid-header (> eff_slice=0.375)
                conn.sendall(f1[:8])
                time.sleep(0.55)
                conn.sendall(f1[8:])
                # Pause mid-payload
                conn.sendall(f2[:120])
                time.sleep(0.55)
                conn.sendall(f2[120:])
                # Pause between packets
                time.sleep(0.55)
                conn.sendall(f3)
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}'))
                time.sleep(0.5)
            finally:
                stop_drain.set()
                dt.join(timeout=1.0)

        c, cam = self._run_camera(srv, timeout=7.5)
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=1.5, total_timeout=10.0)
        self.assertEqual(cam.last_file_status, "end_411")
        self.assertEqual(
            hashlib.sha256(data).hexdigest(),
            hashlib.sha256(p1 + p2 + p3).hexdigest(),
        )
        self.assertEqual(c._socket.gettimeout(), 7.5)

    def test_silent_hang_times_out_within_idle_timeout(self):
        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, b"abc", pkg_id=1))
            time.sleep(3.0)

        c, cam = self._run_camera(srv, timeout=6.0)
        t0 = time.monotonic()
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=0.35, total_timeout=5.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(cam.last_file_status, "timeout")
        self.assertEqual(bytes(data), b"abc")
        self.assertLess(elapsed, 1.5)
        self.assertEqual(c._socket.gettimeout(), 6.0)

    def test_heartbeat_and_json_only_loop_does_not_reset_idle_timer(self):
        stop = threading.Event()

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            while not stop.is_set():
                try:
                    conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT))
                    conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502}'))
                except OSError:
                    break
                time.sleep(0.05)

        self.addCleanup(stop.set)
        _, cam = self._run_camera(srv, timeout=5.0)
        t0 = time.monotonic()
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=0.35, total_timeout=5.0)
        elapsed = time.monotonic() - t0
        stop.set()
        self.assertEqual(cam.last_file_status, "timeout")
        self.assertEqual(bytes(data), b"")
        self.assertLess(elapsed, 1.5)

    def test_total_timeout_caps_trickle_stream(self):
        stop = threading.Event()

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            i = 1
            while not stop.is_set():
                try:
                    conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, b"t", pkg_id=i))
                except OSError:
                    break
                i += 1
                time.sleep(0.08)

        self.addCleanup(stop.set)
        _, cam = self._run_camera(srv, timeout=5.0)
        t0 = time.monotonic()
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=1.5, total_timeout=0.35)
        elapsed = time.monotonic() - t0
        stop.set()
        self.assertEqual(cam.last_file_status, "timeout")
        self.assertGreater(len(data), 0)
        self.assertLess(elapsed, 1.5)

    def test_eof_without_411_sets_eof_status_and_restores_timeout(self):
        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, b"part", pkg_id=1))

        c, cam = self._run_camera(srv, timeout=4.2)
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=1.0, total_timeout=3.0)
        self.assertEqual(cam.last_file_status, "eof")
        self.assertEqual(bytes(data), b"part")
        self.assertEqual(c._socket.gettimeout(), 4.2)

    def test_rejected_406_and_failed_406(self):
        def srv_reject(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":500}'))

        _, cam1 = self._run_camera(srv_reject, timeout=2.0)
        res1 = cam1.get_file(20261223, 10, 5)
        self.assertEqual(res1, ({"code": 407, "status": 500}, None))
        self.assertEqual(cam1.last_file_status, "rejected")

        def srv_eof(conn):
            conn.recv(4096)

        _, cam2 = self._run_camera(srv_eof, timeout=2.0)
        res2 = cam2.get_file(20261223, 10, 5)
        self.assertIsNone(res2)
        self.assertEqual(cam2.last_file_status, "error")

    def test_no_empty_605_sent_on_stall(self):
        client_pkts = []
        stop_drain = threading.Event()

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            dt = threading.Thread(
                target=self._drain_client_packets,
                args=(conn, client_pkts, stop_drain),
                daemon=True,
            )
            dt.start()
            try:
                time.sleep(0.6)
            finally:
                stop_drain.set()
                dt.join(timeout=1.0)

        _, cam = self._run_camera(srv, timeout=3.0)
        cam.get_file(20261223, 10, 5, idle_timeout=0.35, total_timeout=2.0)
        confirms = [
            p for p in client_pkts if p.cmd == cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM
        ]
        self.assertEqual(confirms, [])

    def test_get_file_sends_406_once_across_heartbeats_and_stray_packets(self):
        client_pkts = []
        stop_drain = threading.Event()
        expected = b"S" * 300

        def srv(conn):
            dt = threading.Thread(
                target=self._drain_client_packets,
                args=(conn, client_pkts, stop_drain),
                daemon=True,
            )
            dt.start()
            try:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if any(p.cmd == cmd_udp.P2P_UDP_CMD_JSON for p in client_pkts):
                        break
                    time.sleep(0.01)
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT))
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":405,"fileSize":300}'))
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_PCM, b"noise"))
                conn.sendall(_pk(
                    cmd_udp.P2P_UDP_CMD_JSON,
                    b'{"code":407,"status":200,"devId":"dev1","forwardId":"fwd1"}',
                ))
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, expected, pkg_id=1))
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}'))
                time.sleep(0.15)
            finally:
                stop_drain.set()
                dt.join(timeout=1.0)

        _, cam = self._run_camera(srv, timeout=5.0)
        info, data = cam.get_file(20261223, 10, 5)
        self.assertEqual(info["code"], 407)
        self.assertEqual(cam.dev_id, "dev1")
        self.assertEqual(cam.forward_id, "fwd1")
        self.assertEqual(cam.last_file_status, "end_411")
        self.assertEqual(bytes(data), expected)

        req_406 = [
            p for p in client_pkts
            if p.cmd == cmd_udp.P2P_UDP_CMD_JSON
            and json.loads(bytes(p.payload).decode("utf-8")).get("code")
            == cmd_udp.CODE_SDCARD_REQ_START_STREAM
        ]
        self.assertEqual(len(req_406), 1)

    def test_get_file_sends_406_once_across_pre_407_timeout(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([
            socket.timeout("transient pre-407"),
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'),
            _pk(cmd_udp.P2P_UDP_CMD_AVI, b"ok", pkg_id=1),
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}'),
        ])
        c._socket = raw
        cam = v720_ap(c)
        info, data = cam.get_file(20261223, 10, 5, idle_timeout=2.0, total_timeout=5.0)
        self.assertEqual(info["code"], 407)
        self.assertEqual(cam.last_file_status, "end_411")
        self.assertEqual(bytes(data), b"ok")
        self.assertEqual(len(raw.sent), 1)
        self.assertEqual(raw.gettimeout(), 30.0)

    def test_get_file_send_error_sets_error_status(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([])
        attempts = []

        def _fail_send(_data):
            attempts.append(_data)
            raise socket.timeout("send 406 timed out")

        raw.sendall = _fail_send
        c._socket = raw
        cam = v720_ap(c)
        self.assertIsNone(cam.get_file(20261223, 10, 5))
        self.assertEqual(cam.last_file_status, "error")
        self.assertEqual(len(attempts), 1)

    def test_get_file_stray_packet_limit_aborts_without_resending_406(self):
        c = netcl_tcp("127.0.0.1", 1)
        stray = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":405,"fileSize":1}')
        raw = _FakeRawSocket([stray] * 40)
        c._socket = raw
        cam = v720_ap(c)
        self.assertIsNone(cam.get_file(20261223, 10, 5, idle_timeout=2.0, total_timeout=5.0))
        self.assertEqual(cam.last_file_status, "error")
        self.assertEqual(len(raw.sent), 1)

    def test_confirm_send_timeout_returns_error(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'),
            _pk(cmd_udp.P2P_UDP_CMD_AVI, b"data", pkg_id=1),
            _pk(cmd_udp.P2P_UDP_CMD_AVI, b"held", pkg_id=2),
            socket.timeout("slice"),
        ])

        def _fail_on_605(data):
            raw.sent.append(bytes(data))
            pkt = prot_udp.resp(data)
            if pkt is not None and pkt.cmd == cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM:
                raise socket.timeout("605 send stalled")

        raw.sendall = _fail_on_605
        c._socket = raw
        cam = v720_ap(c)
        _, data = cam.get_file(20261223, 10, 5, idle_timeout=2.0, total_timeout=5.0)
        self.assertEqual(cam.last_file_status, "error")
        self.assertEqual(bytes(data), b"data")

    def test_heartbeat_send_timeout_returns_error(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'),
            socket.timeout("slice"),
        ])

        def _fail_on_hb(data):
            raw.sent.append(bytes(data))
            pkt = prot_udp.resp(data)
            if pkt is not None and pkt.cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT:
                raise socket.timeout("hb send stalled")

        raw.sendall = _fail_on_hb
        c._socket = raw
        cam = v720_ap(c)
        with patch.object(v720_ap, "SD_HEARTBEAT_INTERVAL", 0.0):
            cam.get_file(20261223, 10, 5, idle_timeout=2.0, total_timeout=5.0)
        self.assertEqual(cam.last_file_status, "error")

    def test_sd_stream_aborts_on_heartbeat_reply_send_timeout(self):
        c = netcl_tcp("127.0.0.1", 1)
        raw = _FakeRawSocket([
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'),
            _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT),
        ])

        def _fail_on_hb(data):
            raw.sent.append(bytes(data))
            pkt = prot_udp.resp(data)
            if pkt is not None and pkt.cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT:
                raise socket.timeout("hb reply send stalled")

        raw.sendall = _fail_on_hb
        c._socket = raw
        cam = v720_ap(c)
        cam.get_file(20261223, 10, 5, idle_timeout=2.0, total_timeout=5.0)
        self.assertEqual(cam.last_file_status, "error")

    def test_eff_slice_bounded_by_total_timeout(self):
        seen_timeouts = []

        class _RecordingSocket(_FakeRawSocket):
            def settimeout(self, t):
                seen_timeouts.append(t)
                super().settimeout(t)

        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _RecordingSocket([
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'),
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}'),
        ])
        cam = v720_ap(c)
        cam.get_file(20261223, 10, 5, idle_timeout=25.0, total_timeout=0.4)
        self.assertIn(0.1, seen_timeouts)


class GatewaySdDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        p1 = patch.object(ag, "SNAP_DIR", self.tmp.name)
        p2 = patch.object(ag, "_transcode_sd", return_value=None)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def _call(self, data, want, status):
        class _FakeCam:
            def __init__(self):
                self.last_file_status = status

            def avi_file_info(self, *_a):
                return {"fileSize": want} if want > 0 else {}

            def get_file(self, *_a):
                return ({"code": 407, "status": 200}, data)

        with patch.object(ag, "_sd_call", side_effect=lambda fn: fn(_FakeCam())):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("POST", "/dev/sd/download?date=20261223&hours=10&minute=5")
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace")

    def test_complete_download_saves_avi_and_returns_200(self):
        code, body = self._call(b"X" * 1000, 1000, "end_411")
        self.assertEqual(code, 200)
        parsed = json.loads(body)
        self.assertTrue(parsed["file"].endswith(".avi"))
        self.assertNotIn("-part", parsed["file"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, parsed["file"])))

    def test_short_download_under_262144_returns_502_no_file(self):
        code, body = self._call(b"X" * 50000, 1000000, "end_411")
        self.assertEqual(code, 502)
        self.assertIn("camera sent 50000 of 1000000 bytes", body)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_partial_download_over_262144_saves_part_avi(self):
        code, body = self._call(b"X" * 300000, 1000000, "end_411")
        self.assertEqual(code, 200)
        parsed = json.loads(body)
        self.assertIn("-part.avi", parsed["file"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, parsed["file"])))

    def test_unknown_want_incomplete_under_262144_returns_502_without_minus_one(self):
        for status in ("timeout", "stop_409", "eof"):
            with self.subTest(status=status):
                code, body = self._call(b"X" * 50000, -1, status)
                self.assertEqual(code, 502)
                self.assertNotIn("of -1 bytes", body)
                self.assertIn(status, body)
                self.assertEqual(os.listdir(self.tmp.name), [])

    def test_unknown_want_incomplete_over_262144_saves_part_avi(self):
        for status in ("timeout", "stop_409", "eof"):
            with self.subTest(status=status):
                code, body = self._call(b"X" * 300000, -1, status)
                self.assertEqual(code, 200)
                parsed = json.loads(body)
                self.assertIn("-part.avi", parsed["file"])
                os.unlink(os.path.join(self.tmp.name, parsed["file"]))

    def test_zero_byte_download_returns_502_no_file(self):
        for want in (-1, 1000):
            with self.subTest(want=want):
                code, body = self._call(b"", want, "end_411")
                self.assertEqual(code, 502)
                self.assertEqual(os.listdir(self.tmp.name), [])

    def test_complete_size_without_411_saves_avi_and_warns(self):
        for status in ("timeout", "eof", "stop_409"):
            with self.subTest(status=status):
                with patch.object(ag, "log") as mock_log:
                    code, body = self._call(b"X" * 1000, 1000, status)
                self.assertEqual(code, 200)
                parsed = json.loads(body)
                self.assertTrue(parsed["file"].endswith(".avi"))
                self.assertNotIn("-part", parsed["file"])
                self.assertTrue(
                    os.path.exists(os.path.join(self.tmp.name, parsed["file"]))
                )
                mock_log.return_value.warn.assert_called_once()
                os.unlink(os.path.join(self.tmp.name, parsed["file"]))


class SafetyFactRegressionTests(unittest.TestCase):
    def _open_client(self, handler, timeout=2.0):
        port, t, errors = _make_loopback_server(handler)
        c = netcl_tcp("127.0.0.1", port)
        c.open()
        c._socket.settimeout(timeout)
        self.addCleanup(c.close)
        self.addCleanup(lambda: (t.join(timeout=2.0), self.assertEqual(errors, [])))
        return c

    def test_cap_live_survives_heartbeat_and_propagates_stop_iteration(self):
        def srv(conn):
            conn.recv(4096)  # open live
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502,"content":{"status":200}}'))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JPEG, b"\xff\xd8jpg1\xff\xd9", pkg_id=1))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_PCM, b"pcm1", pkg_id=2))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JPEG, b"\xff\xd8jpg2\xff\xd9", pkg_id=3))

        c = self._open_client(srv, timeout=2.0)
        cam = v720_ap(c)
        got = []

        def on_data(cmd, payload):
            got.append((cmd, bytes(payload)))
            if len([g for g in got if g[0] == cmd_udp.P2P_UDP_CMD_JPEG]) >= 2:
                raise StopIteration()

        with self.assertRaises(StopIteration):
            cam.cap_live(on_data)

        self.assertEqual(
            got,
            [
                (cmd_udp.P2P_UDP_CMD_JPEG, b"\xff\xd8jpg1\xff\xd9"),
                (cmd_udp.P2P_UDP_CMD_PCM, b"pcm1"),
                (cmd_udp.P2P_UDP_CMD_JPEG, b"\xff\xd8jpg2\xff\xd9"),
            ],
        )

    def test_cap_live_stops_after_consecutive_heartbeats(self):
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        open_rsp = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502,"content":{"status":200}}')
        c = netcl_tcp("127.0.0.1", 1)
        c._socket = _FakeRawSocket([open_rsp] + [hb] * 20)
        cam = v720_ap(c)
        got = []
        cam.cap_live(lambda cmd, payload: got.append((cmd, bytes(payload))))
        self.assertEqual(got, [])
        hb_replies = [
            p for p in c._socket.sent
            if (prot_udp.resp(p) is not None
                and prot_udp.resp(p).cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        ]
        self.assertEqual(len(hb_replies), 6)

    def test_resync_request_across_fragmentation_timeout_and_heartbeat(self):
        pcm = _pk(cmd_udp.P2P_UDP_CMD_PCM, b"P" * 40, pkg_id=1)
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT, b"h" * 8)
        target = _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502,"content":{"ok":true}}')

        def srv(conn):
            conn.recv(4096)
            conn.sendall(pcm[:10])
            time.sleep(0.02)
            conn.sendall(pcm[10:] + hb)
            conn.sendall(target[:12])
            time.sleep(0.25)
            conn.sendall(target[12:])

        c = self._open_client(srv, timeout=0.1)
        got = ag._resync_request(
            c,
            _pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":4}'),
            lambda m: isinstance(m, dict) and m.get("code") == 502,
            tries=20,
        )
        self.assertEqual(got, {"code": 502, "content": {"ok": True}})

    def test_iter_jpegs_across_fragmentation_timeout_and_heartbeat(self):
        jpg = b"\xff\xd8" + b"J" * 300 + b"\xff\xd9"
        f1 = _pk(cmd_udp.P2P_UDP_CMD_JPEG, jpg[:160], pkg_id=1)
        hb = _pk(cmd_udp.P2P_UDP_CMD_HEARTBEAT)
        f2 = _pk(cmd_udp.P2P_UDP_CMD_JPEG, jpg[160:], pkg_id=2)

        def srv(conn):
            conn.sendall(f1[:15])
            time.sleep(0.02)
            conn.sendall(f1[15:80])
            time.sleep(0.15)
            conn.sendall(f1[80:] + hb + f2)
            time.sleep(0.5)

        c = self._open_client(srv, timeout=0.5)
        stop = threading.Event()
        self.addCleanup(stop.set)
        gen = ag._iter_jpegs(c, stop.is_set)
        frame = next(gen)
        stop.set()
        self.assertEqual(frame, jpg)

    def test_a9_naxclow_download_two_tuple_and_progress_callback(self):
        # Provide a lightweight tqdm stub in case tqdm is absent in container.
        fake_tqdm = types.ModuleType("tqdm")
        fake_tqdm_auto = types.ModuleType("tqdm.auto")
        updates = []

        class _Bar:
            def __init__(self, *_a, **_kw):
                pass

            def update(self, n):
                updates.append(n)

        fake_tqdm_auto.tqdm = _Bar
        fake_tqdm.auto = fake_tqdm_auto

        with patch.dict(sys.modules, {"tqdm": fake_tqdm, "tqdm.auto": fake_tqdm_auto}):
            sys.modules.pop("a9_naxclow", None)
            import a9_naxclow

        expected = bytearray()

        def srv(conn):
            conn.recv(4096)
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":407,"status":200}'))
            for i in range(1, 5):
                pl = bytes([i]) * 50
                expected.extend(pl)
                conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_AVI, pl, pkg_id=i))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":502}'))
            conn.sendall(_pk(cmd_udp.P2P_UDP_CMD_JSON, b'{"code":411,"status":200}'))

        _, cam = self._run_camera_helper(srv)
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "test.avi")
            nbytes, info = a9_naxclow.download(cam, out, 20261223, 10, 5, total_sz=200)
            self.assertEqual(nbytes, len(expected))
            self.assertEqual(info["code"], 407)
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), bytes(expected))
        self.assertEqual(updates, [50, 50, 50, 50])

    def _run_camera_helper(self, handler):
        c = self._open_client(handler, timeout=3.0)
        return c, v720_ap(c)


if __name__ == "__main__":
    unittest.main()
