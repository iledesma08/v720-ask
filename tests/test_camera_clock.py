"""Tests for camera local-time clock (Cordoba UTC-3)."""
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ap_gateway as ag
import cmd_udp
from prot_ap import prot_ap
from prot_json_udp import prot_json_udp
from v720_ap import v720_ap

FROZEN_EPOCH = 1790000000
EXPECTED_CAMERA_TIMER = 1789989200  # 1790000000 - 3 * 3600 (ART, UTC-3)


def _frozen_datetime_cls(epoch):
    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(epoch, tz=tz)

    return _FrozenDateTime


class _FakeInnerSocket:
    def settimeout(self, timeout):
        pass


class _FakeNetclTcp:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self._socket = _FakeInnerSocket()
        self.opened = False
        self.closed = False

    def open(self):
        self.opened = True

    def close(self):
        self.closed = True


class _FakeVideoSocket:
    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(data)


class _FakeV720Socket:
    def __init__(self):
        self.requests = []

    def request(self, data):
        self.requests.append(data)
        p = prot_json_udp.resp(data)
        if p is not None and p.json.get("code") == cmd_udp.CODE_AP_CONNECT:
            return prot_json_udp(json={
                "code": cmd_udp.CODE_AP_CONNECT,
                "devId": "dev-1",
                "forwardId": "fwd-1",
            }).req()
        return prot_ap(content={
            "code": cmd_udp.CODE_FORWARD_DEV_BASE_INFO,
            "version": "1.0.0",
        }).req()


class CamClockTest(unittest.TestCase):
    def test_camera_unix_timer_shifts_by_cordoba_offset(self):
        import camclock

        shifted = camclock.camera_unix_timer(FROZEN_EPOCH)
        self.assertEqual(shifted, EXPECTED_CAMERA_TIMER)

        cordoba_wall = datetime.fromtimestamp(
            FROZEN_EPOCH, tz=timezone(timedelta(hours=-3))
        ).replace(tzinfo=None)
        camera_wall = datetime.fromtimestamp(shifted, tz=timezone.utc).replace(
            tzinfo=None
        )
        self.assertEqual(camera_wall, cordoba_wall)

    def test_cordoba_now_is_aware_utc_minus_3_and_shared(self):
        import camclock

        now = camclock.cordoba_now()
        self.assertIsNotNone(now.tzinfo)
        self.assertEqual(now.utcoffset(), timedelta(hours=-3))
        self.assertIs(ag._cordoba_now, camclock.cordoba_now)

    def test_camera_unix_timer_respects_dst_zone_offset(self):
        import camclock

        ny_tz = ZoneInfo("America/New_York")
        winter_epoch = int(datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc).timestamp())
        summer_epoch = int(datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc).timestamp())

        with patch.object(camclock, "_CORDOBA_TZ", ny_tz):
            self.assertEqual(
                camclock.camera_unix_timer(winter_epoch),
                winter_epoch - 5 * 3600,
            )
            self.assertEqual(
                camclock.camera_unix_timer(summer_epoch),
                summer_epoch - 4 * 3600,
            )


class ApSessionOpenersTest(unittest.TestCase):
    def test_open_cam_sends_shifted_unix_timer_for_connect_and_baseinfo(self):
        import camclock

        captured = []

        def fake_resync(sock, pkt, matcher):
            captured.append(pkt)
            p = prot_json_udp.resp(pkt)
            if p is None:
                return type("Msg", (), {"cmd": cmd_udp.P2P_UDP_CMD_LIVE_MOTION})()
            if p.json.get("code") == cmd_udp.CODE_AP_CONNECT:
                return {"code": cmd_udp.CODE_AP_CONNECT}
            return {
                "code": cmd_udp.CODE_AP_COMMAND,
                "content": {"version": "1.0.0"},
            }

        with (
            patch.object(camclock, "datetime", _frozen_datetime_cls(FROZEN_EPOCH)),
            patch("time.time", return_value=float(FROZEN_EPOCH)),
            patch("netcl_tcp.netcl_tcp", _FakeNetclTcp),
            patch.object(ag, "_resync_request", side_effect=fake_resync),
        ):
            sock = ag._open_cam("127.0.0.1", 6123, attempts=1)
            self.assertIsInstance(sock, _FakeNetclTcp)

        self.assertEqual(len(captured), 3)
        connect_pkt = prot_json_udp.resp(captured[1])
        baseinfo_pkt = prot_ap.resp(captured[2])

        self.assertEqual(connect_pkt.json["code"], cmd_udp.CODE_AP_CONNECT)
        self.assertEqual(baseinfo_pkt.content["code"], cmd_udp.CODE_FORWARD_DEV_BASE_INFO)
        self.assertEqual(connect_pkt.json["unixTimer"], EXPECTED_CAMERA_TIMER)
        self.assertEqual(baseinfo_pkt.content["unixTimer"], EXPECTED_CAMERA_TIMER)
        self.assertEqual(connect_pkt.json["unixTimer"], baseinfo_pkt.content["unixTimer"])

    def test_open_video_sends_shifted_unix_timer(self):
        import camclock

        fake_sock = _FakeVideoSocket()
        with (
            patch.object(camclock, "datetime", _frozen_datetime_cls(FROZEN_EPOCH)),
            patch("time.time", return_value=float(FROZEN_EPOCH)),
        ):
            ag._open_video(fake_sock)

        self.assertEqual(len(fake_sock.sent), 1)
        pkt = prot_ap.resp(fake_sock.sent[0])
        self.assertEqual(pkt.content["code"], cmd_udp.CODE_FORWARD_OPEN_A_OPEN_V)
        self.assertEqual(pkt.content["unixTimer"], EXPECTED_CAMERA_TIMER)

    def test_v720_ap_connect_and_baseinfo_send_shifted_unix_timer(self):
        import camclock

        fake_sock = _FakeV720Socket()
        cam = v720_ap(fake_sock)
        with (
            patch.object(camclock, "datetime", _frozen_datetime_cls(FROZEN_EPOCH)),
            patch("time.time", return_value=float(FROZEN_EPOCH)),
        ):
            cam.connect()
            cam.baseinfo()

        self.assertEqual(len(fake_sock.requests), 2)
        connect_pkt = prot_json_udp.resp(fake_sock.requests[0])
        baseinfo_pkt = prot_ap.resp(fake_sock.requests[1])

        self.assertEqual(connect_pkt.json["code"], cmd_udp.CODE_AP_CONNECT)
        self.assertEqual(baseinfo_pkt.content["code"], cmd_udp.CODE_FORWARD_DEV_BASE_INFO)
        self.assertEqual(connect_pkt.json["unixTimer"], EXPECTED_CAMERA_TIMER)
        self.assertEqual(baseinfo_pkt.content["unixTimer"], EXPECTED_CAMERA_TIMER)


class SdFileCompatTest(unittest.TestCase):
    def test_list_shots_keeps_utc_and_local_sd_timestamps_verbatim(self):
        utc_name = "ap-camera-sd-20261224-003000.mp4"
        local_name = "ap-camera-sd-20261223-200000.mp4"

        with tempfile.TemporaryDirectory() as d:
            for name in (utc_name, local_name):
                with open(os.path.join(d, name), "wb") as fh:
                    fh.write(b"mp4")

            with patch.object(ag, "SNAP_DIR", d):
                all_shots = ag._list_shots()
                day24 = ag._list_shots(day="20261224")
                day23 = ag._list_shots(day="20261223")

        by_name = {s["name"]: s for s in all_shots}
        self.assertEqual(set(by_name), {utc_name, local_name})
        self.assertEqual(by_name[utc_name]["day"], "20261224")
        self.assertEqual(by_name[utc_name]["time"], "00:30:00")
        self.assertEqual(by_name[local_name]["day"], "20261223")
        self.assertEqual(by_name[local_name]["time"], "20:00:00")

        self.assertEqual([s["name"] for s in day24], [utc_name])
        self.assertEqual([s["name"] for s in day23], [local_name])


class PiFileNamesTest(unittest.TestCase):
    """FROZEN_EPOCH is 14:13:20 UTC, 11:13:20 in Cordoba, 2026-09-21."""

    def test_snapshot_name_uses_cordoba_time(self):
        import camclock

        with tempfile.TemporaryDirectory() as d, \
                patch.object(ag, "SNAP_DIR", d), \
                patch.object(camclock, "datetime",
                             _frozen_datetime_cls(FROZEN_EPOCH)):
            name = ag._save_snapshot(b"jpg", "manual")
        self.assertEqual(name, "ap-camera-20260921-111320-manual.jpg")

    def test_clip_name_uses_cordoba_time(self):
        import camclock
        import cv2
        import numpy as np

        jpeg = cv2.imencode(".jpg", np.zeros((48, 64, 3), np.uint8))[1].tobytes()
        with tempfile.TemporaryDirectory() as d, \
                patch.object(ag, "SNAP_DIR", d), \
                patch.object(ag, "_open_cam"), \
                patch.object(ag, "_open_video"), \
                patch.object(ag, "_close_cam"), \
                patch.object(ag, "_iter_jpegs", return_value=[jpeg] * 12), \
                patch.object(camclock, "datetime",
                             _frozen_datetime_cls(FROZEN_EPOCH)):
            name = ag._record_clip(1.0)
        self.assertEqual(name, "ap-camera-20260921-111320.mp4")


if __name__ == "__main__":
    unittest.main()
