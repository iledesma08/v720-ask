
from socket import socket, timeout

from camclock import camera_unix_timer
import cmd_udp
from netcl import netcl
from prot_json_udp import prot_json_udp
from prot_xml_udp import prot_xml_udp
from prot_ap import prot_ap
from prot_udp import prot_udp
import json
import time
from netcl_tcp import HeartbeatSkip, LostPlace


class v720_ap:
    SD_RECV_SLICE = 1.0
    SD_IDLE_TIMEOUT = 25.0
    SD_TOTAL_TIMEOUT = 600.0
    SD_HEARTBEAT_INTERVAL = 5.0
    SD_CONFIRM_INTERVAL = 0.1

    def __init__(self, socket: netcl) -> None:
        self._socket = socket
        self.dev_id = None
        self.forward_id = None
        self.last_file_status = None
        self.last_file_lost = 0

    def _rcv(self):
        return self._socket.recv()

    def _req(self, data) -> bytes:
        return self._socket.request(data)

    def _rcv_video_frame(self, on_pkg_recv: callable,
                           confirm: bool = False) -> None:
        """Receive stream packets until end/timeout.

        With confirm=True, sends P2P_UDP_CMD_RETRANSMISSION_CONFIRM (605)
        with received pkg_ids every 100 ms — required or the camera stops
        pushing mid-transfer (seen on live and on file downloads).
        """
        last_heartbeat = time.monotonic()
        heartbeat_interval = 5
        heartbeat_cnt = 0
        pending = []
        last_confirm = time.monotonic()
        while True:
            try:
                now = time.monotonic()
                if now - last_heartbeat >= heartbeat_interval:
                    self._socket.send(
                        prot_udp(cmd=cmd_udp.P2P_UDP_CMD_HEARTBEAT).req())
                    last_heartbeat = now

                _bf = self._rcv()
                if _bf is not None and len(_bf) > 0:
                    pkg = prot_udp.resp(_bf)
                    if pkg is not None:
                        heartbeat_cnt = 0
                        if confirm:
                            pending.append(pkg._pkg_id)
                        if on_pkg_recv is not None and callable(on_pkg_recv):
                            on_pkg_recv(pkg)
                else:
                    break
                now = time.monotonic()
                if confirm and pending and now - last_confirm >= 0.1:
                    payload = bytearray()
                    for pid in pending:
                        payload.extend(int.to_bytes(pid, 4, 'little'))
                    try:
                        self._socket.send(prot_udp(
                            payload=payload,
                            cmd=cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM,
                        ).req())
                    except OSError:
                        break
                    pending.clear()
                    last_confirm = now
            except timeout:
                break
            except HeartbeatSkip:
                heartbeat_cnt += 1
                if heartbeat_cnt > 5:
                    break
                continue
            except OSError:
                break

    def _json_req(self, prot: dict, deal_flag = 0, fwd_id = prot_json_udp.DEFAULT_FORWARD_ID) -> prot_json_udp:
        r = prot_json_udp.resp(self._req(prot_json_udp(json=prot, _deal_flag = deal_flag, _forward_id = fwd_id).req()))
        if r is not None:
            if 'devId' in r.json:
                self.dev_id = r.json['devId']
            if 'forwardId' in r.json:
                self.forward_id = r.json['forwardId']

        return r

    def _ap_req(self, prot: dict):
        return prot_ap.resp(self._req(prot_ap(content=prot).req()))

    def init_direct_motion(self):
        r = self._req(prot_udp(cmd=cmd_udp.P2P_UDP_CMD_DIRECT_MOTION).req())
        if r is not None:
            r = prot_json_udp.resp(r)
            self.dev_id = r.json['devId']
            return r
        return None


    def init_live_motion(self):
        ret = self._req(prot_udp(cmd=cmd_udp.P2P_UDP_CMD_LIVE_MOTION).req())
        if len(ret) == 0:
            raise IOError('Could not connect to the A9 camera')

        self.connect()
        print('Found A9 camera, FW version:',
              self.baseinfo().content['version'])

    def cap_live(self, on_data: callable):
        if on_data is None or not callable(on_data):
            return

        self._ap_req({
            'code': cmd_udp.CODE_FORWARD_OPEN_A_OPEN_V,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
        })

        self._rcv_video_frame(lambda pkg: on_data(pkg.cmd, pkg.payload))


    def connect(self) -> prot_json_udp:
        return self._json_req({
            'code': cmd_udp.CODE_AP_CONNECT,
            'target': prot_json_udp.DEFAULT_DEV_TARGET,
            'token': prot_json_udp.DEFAULT_DEVICE_TOKEN,
            'unixTimer': camera_unix_timer()
        })

    def baseinfo(self) -> prot_ap:
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_BASE_INFO,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'unixTimer': camera_unix_timer()
        })

    def ping(self) -> bool:
        self._socket.send(prot_udp(cmd=cmd_udp.P2P_UDP_CMD_HEARTBEAT).req())
        return len(self._socket.recv()) > 0

    def flip(self, val: bool):
        '''
        Flip video
        :param val: Flip value, 
        '''
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_VIDEO_FLIP,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'mirrorFlip': 4 if val else 0 #0 -> normal, 4-> Flipped
        })

    def sdcard_status(self) -> bool:
        r = self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_SDCARD_STATUS,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET
        })
        return r.content['sdDevStatus'] > 0 if r is not None else None

    def wifi_scan(self):
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_WIFI_SCAN,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET
        })


    def ir_led(self, ena: bool):
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_IR_LED,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'IrLed': 1 if ena else 0
        })

    # Directions from the vendor app (NaxclowRtcEngine PTZ_STATUS_*):
    # 0 calibrate/stop, 1 right, 2 left, 3 up, 4 down. The app repeats
    # the send every 80 ms while pressed and stops silently (see #24).
    PTZ_CALIBRATE = 0
    PTZ_RIGHT = 1
    PTZ_LEFT = 2
    PTZ_UP = 3
    PTZ_DOWN = 4

    def ptz(self, direction: int):
        '''
        Move PTZ mount, one shot. Caller repeats every ~80 ms while held.
        :param direction: 0 stop/calibrate, 1 right, 2 left, 3 up, 4 down
        '''
        if direction not in (0, 1, 2, 3, 4):
            raise ValueError(f'bad PTZ direction: {direction}')
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_MOTOR_STATE,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'motorState': direction
        })

    def set_ap_pwd(self, pwd):
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_SET_AP_PWD,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'setApPwd': pwd
        })

    def set_wifi(self, name: str, pwd):
        return self._ap_req({
            'code': cmd_udp.CODE_FORWARD_DEV_SET_WIFI,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            's': name,
            'p': pwd
        })

    def reboot(self):
        self._socket.send(prot_ap(content={
            'code': cmd_udp.CODE_FORWARD_DEV_REBOOT,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
        }).req())

    def sdcard_datelist(self) -> list:
        r = self._json_req({
            'code': cmd_udp.CODE_SDCARD_REQ_DATE_LIST,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET
        })

        if r is not None and 'dates' in r.json:
            return r.json['dates']
        return None

    @staticmethod
    def _parse_get_filenames(minBin):
        j = 1
        i = 0
        ret = []
        parseLong = minBin
        while (i < 64):
            if (j << i) & parseLong:
                ret.append(i)
            i += 1
            j = 1
        return ret

    def filename_list(self, date) -> tuple:
        ret = []
        r = self._json_req({
            'code': cmd_udp.CODE_SDCARD_REQ_CONFIG,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'date': date
        })

        if r is not None and 'status' in r.json and r.json['status'] == 200:
            xml = prot_xml_udp.resp(self._socket.recv())

            if xml is not None and "video" in xml.xml and "catalogue" in xml.xml['video']:
                cat = xml.xml['video']['catalogue']
                if 'option' not in cat:
                    return []

                if int(cat['@hNumb']) > 1:  # as array
                    _hlist = cat['option']
                    for _hour in _hlist:
                        for _minute in v720_ap._parse_get_filenames(int(_hour['@minBin'])):
                            ret.append((int(_hour['@hours']), int(_minute)))

                elif int(cat['@hNumb']) == 1:  # as dict
                    _hour = cat['option']
                    for _minute in v720_ap._parse_get_filenames(int(_hour['@minBin'])):
                        ret.append((int(_hour['@hours']), int(_minute)))
        return tuple(ret)

    def avi_file_info(self, date: int, hours: int, minute: int) -> prot_json_udp:
        r = self._json_req({'code': cmd_udp.CODE_SDCARD_REQ_MEDIA_INFO,
                            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
                            'date': date,
                            'hours': hours,
                            'minute': minute
                            })
        return r.json if r is not None else None

    def _wait_sd_start(self, start_timeout: float,
                       max_drain: int = 30) -> prot_json_udp:
        raw_sock = getattr(self._socket, '_socket', None)
        prev_timeout = raw_sock.gettimeout() if raw_sock is not None else None
        deadline = time.monotonic() + start_timeout
        try:
            for _ in range(max_drain + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                if raw_sock is not None:
                    raw_sock.settimeout(remaining)
                try:
                    raw = self._rcv()
                except timeout:
                    continue
                except HeartbeatSkip:
                    continue
                except OSError:
                    return None
                if not raw:
                    return None
                r = prot_json_udp.resp(raw)
                if r is not None and r.json.get('code') == cmd_udp.CODE_SDCARD_RSP_START_STREAM:
                    if 'devId' in r.json:
                        self.dev_id = r.json['devId']
                    if 'forwardId' in r.json:
                        self.forward_id = r.json['forwardId']
                    return r
            return None
        finally:
            if raw_sock is not None:
                try:
                    raw_sock.settimeout(prev_timeout)
                except OSError:
                    pass

    @staticmethod
    def _sd_end(pkg: prot_udp) -> str:
        if pkg.cmd != cmd_udp.P2P_UDP_CMD_JSON:
            return None
        try:
            msg = json.loads(bytes(pkg.payload).decode('utf-8', errors='replace'))
        except (ValueError, TypeError):
            return None
        code = msg.get('code') if isinstance(msg, dict) else None
        if code == cmd_udp.CODE_SDCARD_RSP_MEDIA_STREAM_END:
            return 'end_411'
        if code == cmd_udp.CODE_SDCARD_RSP_STOP_STREAM:
            return 'stop_409'
        return None

    def _recv_sd_stream(self, on_avi: callable, *,
                        idle_timeout: float, total_timeout: float) -> str:
        raw_sock = getattr(self._socket, '_socket', None)
        prev_timeout = None
        if raw_sock is not None:
            prev_timeout = raw_sock.gettimeout()
            eff_slice = min(self.SD_RECV_SLICE, max(0.05, min(idle_timeout, total_timeout) / 4.0))
            raw_sock.settimeout(eff_slice)

        started = time.monotonic()
        last_progress = started
        last_heartbeat = started
        last_confirm = started
        pending = []

        def _flush_confirm() -> bool:
            if not pending:
                return True
            payload = bytearray()
            for pid in pending:
                payload.extend(int.to_bytes(pid, 4, 'little'))
            try:
                self._socket.send(prot_udp(
                    payload=payload,
                    cmd=cmd_udp.P2P_UDP_CMD_RETRANSMISSION_CONFIRM,
                ).req())
            except OSError:
                return False
            pending.clear()
            return True

        try:
            while True:
                now = time.monotonic()
                if now - last_progress >= idle_timeout or now - started >= total_timeout:
                    while held := self._socket.held_file():
                        pkg = prot_udp.resp(held)
                        if pkg.cmd == cmd_udp.P2P_UDP_CMD_AVI:
                            on_avi(pkg)
                        elif end := self._sd_end(pkg):
                            return end
                    return 'timeout'
                if now - last_heartbeat >= self.SD_HEARTBEAT_INTERVAL:
                    try:
                        self._socket.send(
                            prot_udp(cmd=cmd_udp.P2P_UDP_CMD_HEARTBEAT).req())
                    except OSError:
                        return 'error'
                    last_heartbeat = now

                try:
                    _bf = self._socket.recv_file()
                except timeout:
                    if pending:
                        if not _flush_confirm():
                            return 'error'
                        last_confirm = time.monotonic()
                    continue
                except HeartbeatSkip:
                    continue
                except LostPlace as exc:
                    self._socket.warn('SD file: %s', exc)
                    return 'bad_header'
                except OSError:
                    return 'error'

                if not _bf:
                    return 'eof'

                pkg = prot_udp.resp(_bf)
                if pkg is None:
                    continue

                now = time.monotonic()
                if pkg.cmd == cmd_udp.P2P_UDP_CMD_AVI:
                    last_progress = now
                    pending.append(pkg._pkg_id)
                    on_avi(pkg)
                elif end := self._sd_end(pkg):
                    return end

                if pending and now - last_confirm >= self.SD_CONFIRM_INTERVAL:
                    if not _flush_confirm():
                        return 'error'
                    last_confirm = now
        finally:
            if raw_sock is not None:
                try:
                    raw_sock.settimeout(prev_timeout)
                except OSError:
                    pass

    def get_file(self, date: int, hours: int, minute: int,
                 on_pkg_recv: callable = None, *,
                 idle_timeout: float = SD_IDLE_TIMEOUT,
                 total_timeout: float = SD_TOTAL_TIMEOUT):
        self.last_file_status = None
        self.last_file_lost = 0  # bytes of the result that never arrived (zeros)
        self._socket.start_file()
        req = prot_json_udp(json={
            'code': cmd_udp.CODE_SDCARD_REQ_START_STREAM,
            'devTarget': prot_json_udp.DEFAULT_DEV_TARGET,
            'date': date,
            'hours': hours,
            'minute': minute,
        }).req()
        try:
            self._socket.send(req)
        except OSError:
            self.last_file_status = 'error'
            return None

        r = self._wait_sd_start(min(15.0, idle_timeout))
        if r is not None and 'status' in r.json and r.json['status'] == 200:
            ret = bytearray()
            last_id = full = None

            def on_avi(pkg: prot_udp):
                nonlocal last_id, full
                if last_id is None:
                    last_id, full = pkg._pkg_id - 1, pkg._len
                if pkg._pkg_id <= last_id:
                    return
                before = (pkg._pkg_id - last_id - 1) * full
                after = pkg._len - len(pkg.payload)
                last_id = pkg._pkg_id
                self.last_file_lost += before + after
                if on_pkg_recv is not None and callable(on_pkg_recv):
                    on_pkg_recv(pkg._pkg_id, len(pkg.payload))
                ret.extend(bytes(before) + pkg.payload + bytes(after))

            self.last_file_status = self._recv_sd_stream(
                on_avi,
                idle_timeout=idle_timeout,
                total_timeout=total_timeout,
            )
            return (r.json, ret)

        self.last_file_status = 'rejected' if r is not None else 'error'
        return (r.json, None) if r is not None else None
