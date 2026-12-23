
from __future__ import annotations
import socket
import struct
import time

import cmd_udp

from prot_udp import prot_udp
from netcl import netcl


class HeartbeatSkip(IOError):
    """Raised when recv() handles an incoming cmd=100 heartbeat packet."""


class netcl_tcp(netcl):
    def __init__(self, host: str, port: int) -> None:
        super().__init__(host, port, log_prefix='TCP-CL')
        self._socket = None
        self._rxbuf = bytearray()

    def open(self) -> None:
        self._rxbuf.clear()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.settimeout(30)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._socket.connect((self._host, self._port))
        self.info('Connected')

    def close(self) -> None:
        self._rxbuf.clear()
        if self._socket is not None:
            self._socket.close()

    def __enter__(self) -> netcl_tcp:
        self.open()
        return self

    def __exit__(self, t, v, traceback) -> None:
        self.info('Connection closed')
        self._rxbuf.clear()
        if self._socket is not None:
            self._socket.close()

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

        pkt = prot_udp.resp(frame)
        if pkt is not None and pkt.cmd == cmd_udp.P2P_UDP_CMD_HEARTBEAT:
            try:
                self._socket.sendall(
                    prot_udp(cmd=cmd_udp.P2P_UDP_CMD_HEARTBEAT).req())
            except socket.timeout as exc:
                raise OSError('Heartbeat reply send timed out') from exc
            raise HeartbeatSkip('Skip due to heartbeat')

        self.dbg(f'recv prot_udp: {pkt}')
        return frame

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