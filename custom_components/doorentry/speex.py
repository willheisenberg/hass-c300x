"""Speex narrowband (8 kHz, 20 ms frames) through the speex-codec package (libspeex built in).

The Home Assistant container image has no libspeex: the package ships it in its wheels.
"""
from __future__ import annotations

import array
import struct
import sys
import wave

import speex_codec


class SpeexEncoder:
    """8 kHz mono, 20 ms frames of 160 signed 16-bit samples."""

    def __init__(self, quality: int = 8) -> None:
        self._enc = speex_codec.Encoder(mode=0, quality=quality)
        self.frame_size = self._enc.frame_size

    def encode(self, pcm: bytes) -> bytes:
        """Encode one frame of little-endian s16 PCM (frame_size samples)."""
        return self._enc.encode(pcm)

    def close(self) -> None:
        """Nothing to free (kept for the callers' encoder protocol)."""


class SpeexDecoder:
    """8 kHz mono: Speex packets (one or more frames each) → s16le PCM."""

    def __init__(self) -> None:
        self._dec = speex_codec.Decoder(mode=0)
        self.frame_size = self._dec.frame_size

    def decode(self, packet: bytes | None) -> bytes:
        """PCM of one packet; None = lost packet (the decoder fills in one frame)."""
        return self._dec.decode(packet)

    def close(self) -> None:
        """Nothing to free."""


def amplify(pcm: bytes, gain_db: float) -> bytes:
    """s16le PCM times 10^(gain/20), clipped to the 16-bit range."""
    factor = 10 ** (gain_db / 20)
    samples = array.array("h", pcm)
    if sys.byteorder == "big":
        samples.byteswap()
    out = array.array("h", (max(-32768, min(32767, round(s * factor))) for s in samples))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def rtp_payload(packet: bytes) -> tuple[int, bytes] | None:
    """(sequence number, payload) of a plain RTP packet, None if malformed."""
    if len(packet) < 12:
        return None
    seq = struct.unpack_from("!H", packet, 2)[0]
    offset = 12 + 4 * (packet[0] & 0x0F)
    if packet[0] & 0x10:  # header extension
        if len(packet) < offset + 4:
            return None
        offset += 4 + 4 * struct.unpack_from("!H", packet, offset + 2)[0]
    end = len(packet) - (packet[-1] if packet[0] & 0x20 else 0)  # padding
    return (seq, packet[offset:end]) if offset <= end else None


def write_wav(path: str, packets: list[bytes], audio_pt: int | None = None, gain_db: float = 0) -> float:
    """Decode RTP Speex packets (in arrival order) to an 8 kHz mono WAV file; returns its seconds.

    Packets of another payload type than ``audio_pt`` (telephone-event, keep-alive) are skipped,
    a gap in the sequence numbers is filled by the decoder (at most 1 s per gap). ``gain_db``
    amplifies the result (clipped to the 16-bit range).
    """
    decoder = SpeexDecoder()
    pcm = bytearray()
    last: int | None = None
    try:
        for packet in packets:
            if audio_pt is not None and len(packet) > 1 and packet[1] & 0x7F != audio_pt:
                continue
            parsed = rtp_payload(packet)
            if parsed is None or not parsed[1]:
                continue
            seq, payload = parsed
            if last is not None:
                gap = (seq - last) & 0xFFFF
                if gap == 0 or gap > 0x8000:
                    continue  # duplicate or late
                for _ in range(min(gap - 1, 50)):
                    pcm += decoder.decode(None)
            last = seq
            pcm += decoder.decode(payload)
    finally:
        decoder.close()
    if gain_db:
        pcm = bytearray(amplify(bytes(pcm), gain_db))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(bytes(pcm))
    return len(pcm) / 16000
