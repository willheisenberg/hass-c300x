"""Speex narrowband encoder and decoder through ctypes (libspeex)."""
from __future__ import annotations

import ctypes
import ctypes.util
import functools
import struct
import sys
import wave

SPEEX_GET_FRAME_SIZE = 3
SPEEX_SET_QUALITY = 4
SPEEX_MODEID_NB = 0

_CANDIDATES = [
    "/opt/homebrew/lib/libspeex.dylib",
    "/usr/local/lib/libspeex.dylib",
    "libspeex.so.1",
    "libspeex.so",
]


class _SpeexBits(ctypes.Structure):
    _fields_ = [
        ("chars", ctypes.c_char_p),
        ("nbBits", ctypes.c_int),
        ("charPtr", ctypes.c_int),
        ("bitPtr", ctypes.c_int),
        ("owner", ctypes.c_int),
        ("overflow", ctypes.c_int),
        ("buf_size", ctypes.c_int),
        ("reserved1", ctypes.c_int),
        ("reserved2", ctypes.c_void_p),
    ]


@functools.cache
def _load() -> ctypes.CDLL:
    names = [ctypes.util.find_library("speex"), *_CANDIDATES]
    for name in filter(None, names):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    hint = "brew install speex" if sys.platform == "darwin" else "apt install libspeex1"
    raise OSError(f"libspeex not found ({hint})")


class SpeexEncoder:
    """8 kHz mono, 20 ms frames of 160 signed 16-bit samples."""

    def __init__(self, quality: int = 8):
        lib = self._lib = _load()
        lib.speex_lib_get_mode.restype = ctypes.c_void_p
        lib.speex_lib_get_mode.argtypes = [ctypes.c_int]
        lib.speex_encoder_init.restype = ctypes.c_void_p
        lib.speex_encoder_init.argtypes = [ctypes.c_void_p]
        lib.speex_encoder_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_encoder_destroy.argtypes = [ctypes.c_void_p]
        lib.speex_encode_int.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_void_p]
        lib.speex_bits_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]

        self._state = lib.speex_encoder_init(lib.speex_lib_get_mode(SPEEX_MODEID_NB))
        q = ctypes.c_int(quality)
        lib.speex_encoder_ctl(self._state, SPEEX_SET_QUALITY, ctypes.byref(q))
        size = ctypes.c_int()
        lib.speex_encoder_ctl(self._state, SPEEX_GET_FRAME_SIZE, ctypes.byref(size))
        self.frame_size = size.value
        self._bits = _SpeexBits()
        lib.speex_bits_init(ctypes.byref(self._bits))
        self._out = ctypes.create_string_buffer(200)

    def encode(self, pcm: bytes) -> bytes:
        """Encode one frame of little-endian s16 PCM (frame_size samples)."""
        samples = (ctypes.c_int16 * self.frame_size).from_buffer_copy(pcm)
        lib = self._lib
        lib.speex_bits_reset(ctypes.byref(self._bits))
        lib.speex_encode_int(self._state, samples, ctypes.byref(self._bits))
        lib.speex_bits_insert_terminator(ctypes.byref(self._bits))
        n = lib.speex_bits_write(ctypes.byref(self._bits), self._out, len(self._out))
        return self._out.raw[:n]

    def close(self) -> None:
        if self._state:
            self._lib.speex_encoder_destroy(self._state)
            self._lib.speex_bits_destroy(ctypes.byref(self._bits))
            self._state = None


class SpeexDecoder:
    """8 kHz mono: Speex packets (one or more frames each) → s16le PCM."""

    def __init__(self) -> None:
        lib = self._lib = _load()
        lib.speex_lib_get_mode.restype = ctypes.c_void_p
        lib.speex_lib_get_mode.argtypes = [ctypes.c_int]
        lib.speex_decoder_init.restype = ctypes.c_void_p
        lib.speex_decoder_init.argtypes = [ctypes.c_void_p]
        lib.speex_decoder_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_decoder_destroy.argtypes = [ctypes.c_void_p]
        lib.speex_decode_int.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16)]
        lib.speex_bits_read_from.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.speex_bits_remaining.argtypes = [ctypes.c_void_p]

        self._state = lib.speex_decoder_init(lib.speex_lib_get_mode(SPEEX_MODEID_NB))
        size = ctypes.c_int()
        lib.speex_decoder_ctl(self._state, SPEEX_GET_FRAME_SIZE, ctypes.byref(size))
        self.frame_size = size.value
        self._bits = _SpeexBits()
        lib.speex_bits_init(ctypes.byref(self._bits))
        self._out = (ctypes.c_int16 * self.frame_size)()

    def decode(self, packet: bytes | None) -> bytes:
        """PCM of one packet; None = lost packet (the decoder fills in one frame)."""
        lib = self._lib
        if packet is None:
            lib.speex_decode_int(self._state, None, self._out)
            return bytes(self._out)
        lib.speex_bits_read_from(ctypes.byref(self._bits), packet, len(packet))
        pcm = b""
        for _ in range(10):  # a packet holds a few frames at most
            if lib.speex_bits_remaining(ctypes.byref(self._bits)) < 5:
                break
            if lib.speex_decode_int(self._state, ctypes.byref(self._bits), self._out) != 0:
                break
            pcm += bytes(self._out)
        return pcm

    def close(self) -> None:
        if self._state:
            self._lib.speex_decoder_destroy(self._state)
            self._lib.speex_bits_destroy(ctypes.byref(self._bits))
            self._state = None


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


def write_wav(path: str, packets: list[bytes], audio_pt: int | None = None) -> float:
    """Decode RTP Speex packets (in arrival order) to an 8 kHz mono WAV file; returns its seconds.

    Packets of another payload type than ``audio_pt`` (telephone-event, keep-alive) are skipped,
    a gap in the sequence numbers is filled by the decoder (at most 1 s per gap).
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
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(bytes(pcm))
    return len(pcm) / 16000
