"""G.711 A-law and the talk-back packets the camera takes.

The camera takes 8 kHz mono audio as 640 A-law bytes per packet (80 ms).
The encoder reproduces the vendor app's G711Codec.java bit for bit.
"""
import sys
from array import array

import cmd_udp
from prot_udp import prot_udp

TALK_SAMPLE_RATE = 8000
TALK_PCM_CHUNK = 1280   # 80 ms of s16le mono
TALK_ALAW_CHUNK = 640
TALK_PACKET_SEC = 0.08
ALAW_SILENCE = 0xD5

_SEG_END = (255, 511, 1023, 2047, 4095, 8191, 16383, 32767)


def _linear2alaw(s: int) -> int:
    mask = 0xD5
    if s < 0:
        mask = 0x55
        s = -s - 1
    seg = next(i for i, end in enumerate(_SEG_END) if s <= end)
    shift = 4 if seg < 2 else seg + 3
    return (((s >> shift) & 0x0F) | (seg << 4)) ^ mask


def _alaw2linear(value: int) -> int:
    value ^= 0x55
    t = (value & 0x0F) << 4
    seg = (value & 0x70) >> 4
    if seg == 0:
        t += 8
    else:
        t = (t + 0x108) << (seg - 1)
    return t if value & 0x80 else -t


# Indexed by the sample read as unsigned 16 bits.
_ENCODE = bytes(_linear2alaw(u - 0x10000 if u & 0x8000 else u)
                for u in range(0x10000))
_DECODE = tuple(_alaw2linear(v) for v in range(256))


def alaw_encode(pcm_s16le: bytes) -> bytes:
    """One A-law byte per s16le sample. ValueError on an odd length."""
    if len(pcm_s16le) % 2:
        raise ValueError("PCM s16le needs an even number of bytes")
    samples = array("H", pcm_s16le)
    if sys.byteorder == "big":
        samples.byteswap()
    return bytes(map(_ENCODE.__getitem__, samples))


def alaw_decode(alaw: bytes) -> bytes:
    """PCM s16le from A-law bytes."""
    samples = array("h", map(_DECODE.__getitem__, alaw))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def pcm_to_talk_packets(pcm_s16le: bytes) -> list[bytes]:
    """Wire packets for a piece of PCM; a short tail is padded with silence."""
    if not pcm_s16le or len(pcm_s16le) % 2:
        raise ValueError("PCM s16le needs a non-empty, even number of bytes")
    pcm_s16le += bytes(-len(pcm_s16le) % TALK_PCM_CHUNK)
    return [
        prot_udp(
            payload=alaw_encode(pcm_s16le[at:at + TALK_PCM_CHUNK]),
            cmd=cmd_udp.P2P_UDP_CMD_G711,
        ).req()
        for at in range(0, len(pcm_s16le), TALK_PCM_CHUNK)
    ]
