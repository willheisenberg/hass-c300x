"""Small RTSP server: the live view of a door station, with an ONVIF audio backchannel.

No Home Assistant imports.

go2rtc (the WebRTC provider of Home Assistant) connects to it as a camera: it receives the station
video (H264) and sound (G.711 A-law, decoded from Speex and amplified), and sends what the user says
into the browser microphone back on the backchannel track (A-law, ``a=sendonly``, ONVIF Streaming
Specification 5.3). That audio goes to the door station speaker while it arrives: the station is
half-duplex, so nothing is sent while the microphone is off.

Only what go2rtc needs is implemented: OPTIONS, DESCRIBE, SETUP over TCP (interleaved), PLAY,
GET_PARAMETER (keep-alive) and TEARDOWN, one stream per connection.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import struct
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from .h264 import NAL_PPS, NAL_SPS
from .speex import SpeexDecoder, amplify, rtp_payload

_LOGGER = logging.getLogger(__name__)

FRAME_BYTES = 320  # 20 ms of 8 kHz s16le mono: what the door station gets
# The door station microphone is very quiet (RMS ~1% of full scale)
LISTEN_GAIN_DB = 24.0
MAX_PACKET = 1400
MAX_WRITE_BUFFER = 1 << 20
TALK_IDLE = 0.5  # seconds without microphone packets: the user stopped talking
# The door station mutes its microphone as soon as it gets any sound, even the faint noise of an
# open browser microphone (field test: RMS 15-40 was enough). Below this level, before the gain, the
# microphone sends digital silence, which leaves the station microphone on. Speech is far above it.
GATE_RMS = 200
GATE_HOLD = 25  # frames (0.5 s) the gate stays open after speech: no cut words
PT_H264 = 96
PT_PCMA = 8
VIDEO, AUDIO, BACKCHANNEL = 0, 1, 2
SERVER = "doorentry"


# -- G.711 A-law ---------------------------------------------------------------------------------

def _alaw_decode(byte: int) -> int:
    byte ^= 0x55
    exponent = (byte >> 4) & 0x07
    mantissa = byte & 0x0F
    sample = (mantissa << 4) + 8 if exponent == 0 else ((mantissa << 4) + 0x108) << (exponent - 1)
    return sample if byte & 0x80 else -sample


def _alaw_encode(sample: int) -> int:
    sign = 0x80 if sample >= 0 else 0
    if not sign:
        sample = -sample - 1
    sample = min(sample, 32635)
    if sample >= 256:
        exponent = sample.bit_length() - 8
        mantissa = (sample >> (exponent + 3)) & 0x0F
        byte = (exponent << 4) | mantissa
    else:
        byte = sample >> 4
    return (byte | sign) ^ 0x55


_ALAW_DECODE = [struct.pack("<h", _alaw_decode(b)) for b in range(256)]
_ALAW_ENCODE = bytes(_alaw_encode(s - 32768) for s in range(65536))


def alaw_to_pcm(data: bytes) -> bytes:
    """A-law → s16le."""
    return b"".join(_ALAW_DECODE[b] for b in data)


def pcm_to_alaw(pcm: bytes) -> bytes:
    """s16le → A-law."""
    count = len(pcm) // 2
    return bytes(_ALAW_ENCODE[s + 32768] for s in struct.unpack(f"<{count}h", pcm[:count * 2]))


# -- what the server streams ---------------------------------------------------------------------

class LiveSource(Protocol):
    """An open call to a door station (see ``DoorGateway.live_source``)."""

    audio_pt: int | None
    ended: asyncio.Event

    def add_video_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]: ...
    def add_audio_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]: ...
    async def talk(self, frames: AsyncIterator[bytes]) -> None: ...


# (station, join_only): join_only = only join a call that is already up, never call the station
Opener = Callable[[str, bool], AbstractAsyncContextManager[LiveSource]]
Authorizer = Callable[[str], str | None]  # request path → station, or None


def _rtp(pt: int, seq: int, ts: int, ssrc: int, payload: bytes, marker: bool = False) -> bytes:
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + payload


def _strip_start_code(nal: bytes) -> bytes:
    if nal.startswith(b"\x00\x00\x00\x01"):
        return nal[4:]
    if nal.startswith(b"\x00\x00\x01"):
        return nal[3:]
    return nal


class H264Packetizer:
    """Annex-B NAL units → RTP (RFC 6184, single NAL unit and FU-A), one timestamp per picture.

    A picture is complete when the next one starts (first_mb_in_slice == 0) or a parameter set
    arrives; its last packet carries the marker bit. The timestamp is the arrival time.
    """

    def __init__(self, t0: float) -> None:
        self._t0 = t0
        self._seq = int.from_bytes(os.urandom(2), "big")
        self._ssrc = int.from_bytes(os.urandom(4), "big")
        self._au: list[bytes] = []
        self._au_time = 0.0
        self._ready = False  # nothing before the first SPS: the browser needs it to decode

    def push(self, nal: bytes, now: float) -> list[bytes]:
        body = _strip_start_code(nal)
        if not body:
            return []
        kind = body[0] & 0x1F
        vcl = 1 <= kind <= 5
        out: list[bytes] = []
        starts_picture = vcl and len(body) > 1 and bool(body[1] & 0x80)
        if (kind in (NAL_SPS, NAL_PPS) or starts_picture) and any(1 <= (n[0] & 0x1F) <= 5 for n in self._au):
            out = self._flush()
        if kind == NAL_SPS:
            self._ready = True
        if not self._ready:
            return out
        if not self._au:
            self._au_time = now
        self._au.append(body)
        return out

    def _flush(self) -> list[bytes]:
        au, self._au = self._au, []
        ts = round((self._au_time - self._t0) * 90000)
        packets: list[bytes] = []
        for i, nal in enumerate(au):
            last_nal = i == len(au) - 1
            if len(nal) <= MAX_PACKET:
                packets.append(self._packet(ts, nal, last_nal))
                continue
            header, data = nal[0], nal[1:]
            indicator = (header & 0xE0) | 28
            chunks = [data[j:j + MAX_PACKET - 2] for j in range(0, len(data), MAX_PACKET - 2)]
            for j, chunk in enumerate(chunks):
                start, end = j == 0, j == len(chunks) - 1
                fu = (0x80 if start else 0) | (0x40 if end else 0) | (header & 0x1F)
                packets.append(self._packet(ts, bytes([indicator, fu]) + chunk, last_nal and end))
        return packets

    def _packet(self, ts: int, payload: bytes, marker: bool) -> bytes:
        packet = _rtp(PT_H264, self._seq, ts, self._ssrc, payload, marker)
        self._seq += 1
        return packet


def _sdp(host: str) -> str:
    lines = [
        "v=0", f"o=- 0 0 IN IP4 {host}", "s=Door station", f"c=IN IP4 {host}", "t=0 0",
        "m=video 0 RTP/AVP 96", "a=rtpmap:96 H264/90000", "a=fmtp:96 packetization-mode=1",
        f"a=control:track{VIDEO}", "a=recvonly",
        "m=audio 0 RTP/AVP 8", "a=rtpmap:8 PCMA/8000", f"a=control:track{AUDIO}", "a=recvonly",
    ]
    lines += ["m=audio 0 RTP/AVP 8", "a=rtpmap:8 PCMA/8000", f"a=control:track{BACKCHANNEL}", "a=sendonly"]
    return "\r\n".join(lines) + "\r\n"


class _Talk:
    """Microphone packets → 20 ms PCM frames for the door station, while they keep coming."""

    def __init__(self, source: LiveSource, gain_db: float) -> None:
        self._source = source
        self._gain_db = gain_db
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
        self._task: asyncio.Task | None = None
        self._pending = b""
        self._warned = False
        self._open_for = 0  # frames the noise gate stays open
        self.packets = 0

    def feed(self, packet: bytes) -> None:
        parsed = rtp_payload(packet)
        if parsed is None or not parsed[1] or packet[1] & 0x7F != PT_PCMA:
            return
        self.packets += 1
        self._pending += alaw_to_pcm(parsed[1])
        while len(self._pending) >= FRAME_BYTES:
            frame, self._pending = self._pending[:FRAME_BYTES], self._pending[FRAME_BYTES:]
            frame = self._gate(frame)
            if self._gain_db:
                frame = amplify(frame, self._gain_db)
            with contextlib.suppress(asyncio.QueueFull):  # a stuck send: drop, never lag behind
                self._queue.put_nowait(frame)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def _gate(self, frame: bytes) -> bytes:
        samples = struct.unpack(f"<{len(frame) // 2}h", frame)
        if sum(x * x for x in samples) >= GATE_RMS * GATE_RMS * len(samples):
            self._open_for = GATE_HOLD
        elif self._open_for:
            self._open_for -= 1
        else:
            return bytes(len(frame))
        return frame

    async def _frames(self) -> AsyncIterator[bytes]:
        while True:
            try:
                yield await asyncio.wait_for(self._queue.get(), TALK_IDLE)
            except TimeoutError:
                return

    async def _run(self) -> None:
        try:
            await self._source.talk(self._frames())
        except asyncio.CancelledError:
            raise
        except Exception as err:  # the stream goes on without the backchannel
            (_LOGGER.debug if self._warned else _LOGGER.warning)(
                "Cannot send the microphone to the door station: %s", err)
            self._warned = True
            await asyncio.sleep(1)  # do not retry on every packet

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class _Connection:
    def __init__(self, server: RtspServer, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._server = server
        self._reader = reader
        self._writer = writer
        self._session = os.urandom(8).hex()
        self._channels: dict[int, int] = {}  # track → interleaved RTP channel
        self._station: str | None = None
        # go2rtc (WebRTC in the browser) calls the door station. Home Assistant's own stream worker
        # (HLS, started next to WebRTC by the camera player, no sound) only joins its call: it lives
        # on for a while after the player closed and would call the station again after every end.
        self._caller = False
        self._context: AbstractAsyncContextManager[LiveSource] | None = None
        self._source: LiveSource | None = None
        self._removers: list[Callable[[], object]] = []
        self._talk: _Talk | None = None
        self._watch: asyncio.Task | None = None

    async def run(self) -> None:
        try:
            while True:
                first = await self._reader.readexactly(1)
                if first == b"$":
                    channel, length = struct.unpack("!BH", await self._reader.readexactly(3))
                    data = await self._reader.readexactly(length)
                    if self._talk and channel == self._channels.get(BACKCHANNEL):
                        self._talk.feed(data)
                    continue
                head = first + await self._reader.readuntil(b"\r\n\r\n")
                lines = head.decode(errors="replace").split("\r\n")
                headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
                if length := int(headers.get("content-length", 0)):
                    await self._reader.readexactly(length)
                parts = lines[0].split(" ")
                if len(parts) != 3:
                    return
                if not await self._handle(parts[0], parts[1], headers):
                    return
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            pass
        except Exception:
            _LOGGER.exception("RTSP connection failed")
        finally:
            await self._close()

    def _reply(self, headers: dict[str, str], status: str = "200 OK", extra: dict[str, str] | None = None,
               body: str = "") -> None:
        lines = [f"RTSP/1.0 {status}", f"CSeq: {headers.get('cseq', '0')}", f"Server: {SERVER}"]
        lines += [f"{k}: {v}" for k, v in (extra or {}).items()]
        if body:
            lines += ["Content-Type: application/sdp", f"Content-Length: {len(body.encode())}"]
        self._writer.write(("\r\n".join(lines) + "\r\n\r\n" + body).encode())

    async def _handle(self, method: str, url: str, headers: dict[str, str]) -> bool:
        if method == "OPTIONS":
            self._reply(headers, extra={"Public": "OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN"})
        elif method == "DESCRIBE":
            self._caller = ("go2rtc" in headers.get("user-agent", "").lower()
                            or "backchannel" in headers.get("require", ""))
            station = self._server.authorize(_path(url))
            if station is None:
                self._reply(headers, "404 Not Found")
                return False
            self._station = station
            host = self._writer.get_extra_info("sockname")[0]
            self._reply(headers, extra={"Content-Base": url.rstrip("/") + "/"}, body=_sdp(host))
        elif method == "SETUP":
            track = _track(url)
            transport = headers.get("transport", "")
            if self._station is None or track is None or "interleaved=" not in transport:
                self._reply(headers, "461 Unsupported Transport")
                return True
            channel = int(transport.split("interleaved=")[1].split("-")[0].split(";")[0])
            self._channels[track] = channel
            self._reply(headers, extra={
                "Transport": f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}",
                "Session": f"{self._session};timeout=60",
            })
        elif method == "PLAY":
            if self._station is None or not self._channels:
                self._reply(headers, "455 Method Not Valid in This State")
                return True
            if self._source is None:
                try:
                    await self._open()
                except Exception as err:
                    _LOGGER.debug("Cannot open the live view of %s: %s", self._station, err)
                    self._reply(headers, "503 Service Unavailable")
                    return False
            self._reply(headers, extra={"Session": self._session, "Range": "npt=0.000-"})
        elif method == "GET_PARAMETER":
            self._reply(headers, extra={"Session": self._session})
        elif method == "TEARDOWN":
            self._reply(headers, extra={"Session": self._session})
            return False
        else:
            self._reply(headers, "405 Method Not Allowed")
        await self._writer.drain()
        return True

    async def _open(self) -> None:
        self._context = self._server.opener(self._station, not self._caller)
        source = await self._context.__aenter__()
        self._source = source
        t0 = time.monotonic()
        video = H264Packetizer(t0)
        decoder = SpeexDecoder()
        audio_seq = int.from_bytes(os.urandom(2), "big")
        audio_ts = int.from_bytes(os.urandom(4), "big")
        audio_ssrc = int.from_bytes(os.urandom(4), "big")
        last_seq: int | None = None

        def on_video(nal: bytes) -> None:
            for packet in video.push(nal, time.monotonic()):
                self._send(VIDEO, packet)

        def on_audio(packet: bytes) -> None:
            nonlocal audio_seq, audio_ts, last_seq
            if AUDIO not in self._channels:
                return
            if source.audio_pt is not None and len(packet) > 1 and packet[1] & 0x7F != source.audio_pt:
                return
            parsed = rtp_payload(packet)
            if parsed is None or not parsed[1]:
                return
            if last_seq is not None and ((parsed[0] - last_seq) & 0xFFFF) > 0x8000:
                return
            last_seq = parsed[0]
            pcm = amplify(decoder.decode(parsed[1]), self._server.listen_gain_db)
            self._send(AUDIO, _rtp(PT_PCMA, audio_seq, audio_ts, audio_ssrc, pcm_to_alaw(pcm)))
            audio_seq += 1
            audio_ts += len(pcm) // 2

        self._removers = [source.add_video_listener(on_video), source.add_audio_listener(on_audio)]
        if BACKCHANNEL in self._channels:
            self._talk = _Talk(source, self._server.talk_gain_db)
        self._watch = asyncio.create_task(self._close_when_ended(source))

    async def _close_when_ended(self, source: LiveSource) -> None:
        await source.ended.wait()
        self._writer.close()  # go2rtc sees the stream end and reconnects if someone still watches

    def _send(self, track: int, packet: bytes) -> None:
        channel = self._channels.get(track)
        if channel is None or self._writer.is_closing():
            return
        if self._writer.transport.get_write_buffer_size() > MAX_WRITE_BUFFER:
            return  # go2rtc does not keep up: drop rather than grow without bound
        self._writer.write(b"$" + struct.pack("!BH", channel, len(packet)) + packet)

    async def _close(self) -> None:
        if self._watch:
            self._watch.cancel()
        if self._talk:
            await self._talk.close()
        for remove in self._removers:
            with contextlib.suppress(ValueError):
                remove()
        if self._context:
            context, self._context = self._context, None
            with contextlib.suppress(Exception):
                await context.__aexit__(None, None, None)
        self._writer.close()
        with contextlib.suppress(Exception):
            await self._writer.wait_closed()


def _path(url: str) -> str:
    rest = url.split("://", 1)[-1]
    return "/" + rest.split("/", 1)[1] if "/" in rest else "/"


def _track(url: str) -> int | None:
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    if tail.startswith("track") and tail[5:].isdigit():
        return int(tail[5:])
    return None


class RtspServer:
    """Listens on 127.0.0.1 only: go2rtc runs next to Home Assistant."""

    def __init__(self, opener: Opener, authorize: Authorizer, listen_gain_db: float = LISTEN_GAIN_DB,
                 talk_gain_db: float = 0.0) -> None:
        self.opener = opener
        self.authorize = authorize
        self.listen_gain_db = listen_gain_db
        self.talk_gain_db = talk_gain_db
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task] = set()
        self._open: dict[asyncio.Task, _Connection] = {}
        self._starting = asyncio.Lock()
        self.port = 0

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        """Listen (once; nothing until the first viewer asks for the stream). Returns the port."""
        async with self._starting:
            if self._server is None:
                self._server = await asyncio.start_server(self._accept, host, port)
                self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        conn = _Connection(self, reader, writer)
        self._connections.add(task)
        self._open[task] = conn
        try:
            await conn.run()
        finally:
            self._connections.discard(task)
            del self._open[task]
            if conn._caller and conn._station:
                self._drop_joiners(conn._station)

    def _drop_joiners(self, station: str) -> None:
        """The last go2rtc viewer of a station left: Home Assistant's stream worker, which only joined
        its call, would keep the door station called for another half minute. Close it too."""
        if any(c._caller and c._station == station for c in self._open.values()):
            return
        for task, conn in self._open.items():
            if conn._station == station and not conn._caller:
                task.cancel()

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for task in list(self._connections):
            task.cancel()
        for task in list(self._connections):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._server:
            await self._server.wait_closed()
            self._server = None

