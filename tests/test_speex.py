"""Speex round trip and the WAV recording of the visitor audio (speex-codec package)."""
from __future__ import annotations

import math
import struct
import wave

import pytest

from custom_components.doorentry.speex import SpeexDecoder, SpeexEncoder, rtp_payload, write_wav


def _tone(frames: int) -> list[bytes]:
    samples = [int(8000 * math.sin(2 * math.pi * 440 * n / 8000)) for n in range(160 * frames)]
    return [struct.pack("<160h", *samples[i * 160:(i + 1) * 160]) for i in range(frames)]


def _rtp(seq: int, payload: bytes, pt: int = 96) -> bytes:
    return struct.pack("!BBHII", 0x80, pt, seq & 0xFFFF, seq * 160, 0x1234) + payload


def test_round_trip_keeps_the_tone() -> None:
    enc, dec = SpeexEncoder(), SpeexDecoder()
    try:
        out = b"".join(dec.decode(enc.encode(f)) for f in _tone(25))
    finally:
        enc.close()
        dec.close()
    assert len(out) == 25 * 320
    tail = struct.unpack("<1600h", out[-3200:])
    rms = math.sqrt(sum(s * s for s in tail) / len(tail))
    assert 3000 < rms < 9000  # ≈ 5657 for the input sine


def test_rtp_payload_skips_csrc_extension_and_padding() -> None:
    header = struct.pack("!BBHII", 0xB1, 96, 7, 0, 1) + b"CSRC" + struct.pack("!HH", 0xBEDE, 1) + b"EXT!"
    assert rtp_payload(header + b"speex" + b"\x00\x00\x03") == (7, b"speex")
    assert rtp_payload(b"short") is None


def test_write_wav_fills_gaps_and_skips_other_payload_types(tmp_path) -> None:
    enc = SpeexEncoder()
    frames = [enc.encode(f) for f in _tone(10)]
    enc.close()
    packets = [_rtp(1000 + i, p) for i, p in enumerate(frames) if i != 4]  # one lost
    packets.insert(2, _rtp(5000, b"", pt=127))  # keep-alive
    packets.insert(3, _rtp(1001, frames[1]))  # duplicate
    path = tmp_path / "call.wav"
    assert write_wav(str(path), packets, 96) == pytest.approx(0.2)
    with wave.open(str(path)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 8000, 1600)


def test_write_wav_gain_amplifies_and_clips(tmp_path) -> None:
    enc = SpeexEncoder()
    frames = [enc.encode(f) for f in _tone(10)]
    enc.close()
    packets = [_rtp(i, p) for i, p in enumerate(frames)]
    plain, loud = tmp_path / "plain.wav", tmp_path / "loud.wav"
    write_wav(str(plain), packets, 96)
    write_wav(str(loud), packets, 96, gain_db=24)

    def peak(path) -> int:
        with wave.open(str(path)) as wav:
            data = wav.readframes(wav.getnframes())
        return max(abs(s) for s in struct.unpack(f"<{len(data) // 2}h", data))

    assert peak(plain) < 12000
    assert peak(loud) == 32767 or peak(loud) == 32768  # clipped, not wrapped around
