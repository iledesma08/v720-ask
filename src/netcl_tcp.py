
from __future__ import annotations
import json
import re
import socket
import struct
import time

import cmd_udp

from prot_udp import prot_udp
from netcl import netcl


class HeartbeatSkip(IOError):
    """Raised when recv() handles an incoming cmd=100 heartbeat packet."""


class LostPlace(IOError):
    """Raised when recv_file() finds no packet header where one must be."""


class netcl_tcp(netcl):
    FILE_LOST_SECONDS = 5.0
    FILE_LOST_BYTES = 65536
    FILE_ID_WINDOW = 8
    # Commands the camera sends. 100 and 101 also come between file packets,
    # empty and with either of two blank forward ids.
    _COMMANDS = (*range(9), 100, 101, 102)
    _BLANK_IDS = (bytes(8), b'0' * 8)
    _CONTROLS = [prot_udp(cmd=cmd, _forward_id=fwd).req()
                 for fwd in _BLANK_IDS for cmd in (100, 101)]

    def __init__(self, host: str, port: int) -> None:
        super().__init__(host, port, log_prefix='TCP-CL')
        self._socket = None
        self._rxbuf = bytearray()
        self.start_file()

    def open(self) -> None:
        self._rxbuf.clear()
        self.start_file()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.settimeout(30)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # As the vendor app does. Otherwise small packets wait for the camera to
        # confirm the previous one, and talk audio arrives late and in bunches.
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._socket.connect((self._host, self._port))
        self.info('Connected')

    def close(self) -> None:
        self._rxbuf.clear()
        self.start_file()
        if self._socket is not None:
            self._socket.close()

    def __enter__(self) -> netcl_tcp:
        self.open()
        return self

    def __exit__(self, t, v, traceback) -> None:
        self.info('Connection closed')
        self.close()

    def _recv_exact(self, target: int) -> bool:
        while len(self._rxbuf) < target:
            chunk = self._socket.recv(target - len(self._rxbuf))
            if not chunk:
                self._rxbuf.clear()
                return False
            self._rxbuf.extend(chunk)
        return True

    def recv(self):
        if self._socket is None:
            return None

        if not self._recv_exact(20):
            return b''

        payload_len = struct.unpack_from('<L', self._rxbuf, 0)[0]
        need = 20 + payload_len
        if not self._recv_exact(need):
            return b''

        frame = bytes(self._rxbuf[:need])
        del self._rxbuf[:need]

        self._answer_heartbeat(frame)
        return frame

    def _answer_heartbeat(self, frame: bytes) -> None:
        pkt = prot_udp.resp(frame)
        if pkt is not None and pkt.cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT:
            try:
                self._socket.sendall(
                    prot_udp(cmd=cmd_udp.P2P_UDP_CMD_HEARTBEAT).req())
            except socket.timeout as exc:
                raise OSError('Heartbeat reply send timed out') from exc
            raise HeartbeatSkip('Skip due to heartbeat')

        self.dbg(f'recv prot_udp: {pkt}')

    def start_file(self) -> None:
        """Forget the previous file's packet series."""
        self._file_series = (None, 0)  # forward id, highest packet id
        self._file_pos = 0
        self._file_lost_since = None

    def recv_file(self):
        """recv() for SD files, where the camera may cut a packet short.

        A cut packet keeps the announced length in its header and has a
        shorter payload. A file packet is held until the next header shows
        that it is whole. Raises LostPlace when no header can be found.
        """
        if self._socket is None:
            return None
        while (frame := self._file_frame()) is None:
            try:
                chunk = self._socket.recv(65536)
            except socket.timeout:
                frame = self._file_frame(quiet=True)
                if frame is None:
                    raise
                break
            if not chunk:
                frame = self.held_file()
                if not frame:
                    self._rxbuf.clear()
                    return b''
                break
            self._rxbuf.extend(chunk)
        self._answer_heartbeat(frame)
        return frame

    def held_file(self) -> bytes:
        """Next packet already received, once no more bytes are expected."""
        return self._file_frame(quiet=True, final=True) or b''

    def _file_frame(self, quiet: bool = False, final: bool = False):
        """Take the first packet off the buffer, None if not settled yet."""
        buf = self._rxbuf
        while len(buf) >= 20:
            size, cmd, _, fwd, pkg_id = struct.unpack_from('<LHH8sL', buf)
            series, end, start = self._file_series, 0, 0
            if self._is_header(0, series):
                end = start = 20 + size
                if cmd != cmd_udp.P2P_UDP_CMD_AVI:
                    return self._take(end, end) if len(buf) >= end else None
                start = 20
                series = (fwd, max(series[1], pkg_id))
                if len(buf) >= end + 20 and self._is_header(end, series):
                    return self._take(end, end, series)

            wrong = len(buf) >= end + 20
            found = None
            # In a pause the rest may still come, whatever the bytes look
            # like, unless a JSON message shows the camera has moved on.
            if (wrong or (final and len(buf) != end)
                    or (quiet and self._find_header(start, (None, 0)) is not None)):
                found = self._find_header(start, series)
            if found is not None:
                while found - 20 >= start and buf[found - 20:found] in self._CONTROLS:
                    found -= 20
                if end:
                    return self._take(min(found, end), found, series)
                self._take(0, found)
                continue
            if final:
                return self._take(end, end, series) if end and not wrong \
                    and len(buf) >= end else None
            if wrong:
                self._check_lost(end)
            return None
        return None

    def _take(self, size: int, used: int, series=None) -> bytes:
        frame = bytes(self._rxbuf[:size])
        del self._rxbuf[:used]
        self._file_pos += used
        self._file_lost_since = None
        self._file_series = series or self._file_series
        return frame

    def _check_lost(self, at: int) -> None:
        now = time.monotonic()
        if self._file_lost_since is None:
            self._file_lost_since = now
        if (now - self._file_lost_since >= self.FILE_LOST_SECONDS
                or len(self._rxbuf) - at >= self.FILE_LOST_BYTES):
            size, cmd = struct.unpack_from('<LH', self._rxbuf, at)
            raise LostPlace(f'no packet header at byte {self._file_pos + at} '
                            f'(length {size}, command {cmd} there)')

    def _is_header(self, at: int, series) -> bool:
        """Can a packet start here, where one is expected?"""
        size, cmd, _, fwd, pkg_id = struct.unpack_from('<LHH8sL', self._rxbuf, at)
        if cmd not in self._COMMANDS:
            return False
        if cmd == cmd_udp.P2P_UDP_CMD_AVI:
            return 0 < size <= 65535 and (series[0] is None or (
                fwd == series[0] and pkg_id <= series[1] + self.FILE_ID_WINDOW))
        if self._rxbuf[at:at + 20] in self._CONTROLS or self._is_message(at):
            return True
        if cmd == cmd_udp.P2P_UDP_CMD_JSON and (
                len(self._rxbuf) >= at + 20 + size
                or self._rxbuf[at + 20:at + 21] not in (b'', b'{')):
            return False
        # Small, so that a wrong guess here costs little.
        return size <= (64 if cmd >= 100 else 8192) and (
            series[0] is None or fwd in (series[0], b'0' * 8))

    def _is_message(self, at: int) -> bool:
        """Is there a complete JSON message with a code here?"""
        size, cmd = struct.unpack_from('<LH', self._rxbuf, at)
        text = self._rxbuf[at + 20:at + 20 + size]
        if cmd != cmd_udp.P2P_UDP_CMD_JSON or len(text) != size:
            return False
        try:
            msg = json.loads(text)
        except ValueError:
            return False
        return isinstance(msg, dict) and 'code' in msg

    def _find_header(self, start: int, series):
        """First sure header from start on: a JSON message with a code, or a
        file packet of this series with an id near the last one."""
        fwd, last = series
        shapes = rb'\0\0.{14}\{'
        if fwd is not None:
            shapes += rb'|\x07\0..' + re.escape(fwd) + rb'....'
        for m in re.compile(rb'(?=..\0\0(?:' + shapes + rb'))',
                            re.DOTALL).finditer(self._rxbuf, start):
            size, cmd, _, _, pkg_id = struct.unpack_from('<LHH8sL', self._rxbuf, m.start())
            if self._is_message(m.start()) or (
                    cmd == cmd_udp.P2P_UDP_CMD_AVI and size > 0
                    and abs(pkg_id - last) <= self.FILE_ID_WINDOW):
                return m.start()
        return None

    def request(self, data, err=0) -> bytes:
        if self._socket is None:
            return None
        try:
            self.send(data)
            for _ in range(10):
                try:
                    return self.recv()
                except HeartbeatSkip:
                    continue
            return None
        except (socket.timeout, IOError):
            if err < 5:
                err += 1
                self.warn(f'Socket timeout, try again: {err + 1} after {(err * err) * 0.1} sec')
                time.sleep((err * err) * 0.1)
                return self.request(data, err)
            return None

    def send(self, data: bytes) -> None:
        self.dbg(f'send: {data.hex()}')
        self._socket.sendall(data)