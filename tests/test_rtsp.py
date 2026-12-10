"""RTSP live view: H264 packetizing, A-law, and a session as go2rtc runs it (with the backchannel)."""
from __future__ import annotations

import asyncio
import contextlib
import math
import struct

import pytest

from custom_components.doorentry.rtsp import (
    MAX_PACKET,
    H264Packetizer,
    RtspServer,
    alaw_to_pcm,
    pcm_to_alaw,
)
from custom_components.doorentry.speex import SpeexEncoder

pytestmark = pytest.mark.enable_socket

SPS = b"\x00\x00\x00\x01\x67\x42\x00\x1f" + b"\x11" * 8
PPS = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
IDR = b"\x00\x00\x00\x01\x65\x88" + b"\x22" * 3000  # first_mb_in_slice = 0, needs FU-A
P1 = b"\x00\x00\x01\x41\x9a" + b"\x33" * 100  # 3-byte start code


def _tone(samples: int, amplitude: int = 8000) -> bytes:
    return struct.pack(f"<{samples}h", *(int(amplitude * math.sin(2 * math.pi * 440 * n / 8000))
                                        for n in range(samples)))


def _rms(pcm: bytes) -> float:
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def test_alaw_round_trip() -> None:
    pcm = _tone(800)
    out = alaw_to_pcm(pcm_to_alaw(pcm))
    assert len(out) == len(pcm)
    assert abs(_rms(out) - _rms(pcm)) < 0.02 * _rms(pcm)
    assert pcm_to_alaw(struct.pack("<3h", 0, 32767, -32768)) == bytes([0xD5, 0xAA, 0x2A])


def test_h264_packetizer() -> None:
    video = H264Packetizer(t0=100.0)
    assert video.push(P1, 100.0) == []  # nothing before the first SPS
    assert video.push(SPS, 100.0) == []
    assert video.push(PPS, 100.0) == []
    assert video.push(IDR, 100.0) == []
    packets = video.push(P1, 100.1)  # the next picture completes the first one
    payloads = [p[12:] for p in packets]
    assert payloads[0] == SPS[4:] and payloads[1] == PPS[4:]
    fu = payloads[2:]
    assert len(fu) == 3 and all(len(p) <= MAX_PACKET for p in payloads)
    assert fu[0][:2] == bytes([0x7C, 0x85]) and fu[-1][1] == 0x45  # FU-A start / end, IDR type
    assert bytes([0x65]) + b"".join(p[2:] for p in fu) == IDR[4:]
    assert [bool(p[1] & 0x80) for p in packets] == [False] * 4 + [True]  # marker on the last one
    assert {struct.unpack("!I", p[4:8])[0] for p in packets} == {0}
    (second,) = video.push(SPS, 100.2)
    assert struct.unpack("!I", second[4:8])[0] == 9000  # 0.1 s at 90 kHz
    assert second[12:] == P1[3:]


class FakeCall:
    audio_pt = 97

    def __init__(self) -> None:
        self.ended = asyncio.Event()
        self.video: list = []
        self.audio: list = []
        self.talked: list[bytes] = []
        self.talked_10 = asyncio.Event()
        self.closed = asyncio.Event()

    def add_video_listener(self, listener):
        self.video.append(listener)
        return lambda: self.video.remove(listener)

    def add_audio_listener(self, listener):
        self.audio.append(listener)
        return lambda: self.audio.remove(listener)

    async def talk(self, frames) -> None:
        async for frame in frames:
            self.talked.append(frame)
            if len(self.talked) >= 10:
                self.talked_10.set()


class Client:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, url: str) -> None:
        self.reader, self.writer, self.url, self.cseq = reader, writer, url, 0

    async def request(self, method: str, url: str | None = None, **headers: str) -> tuple[str, dict, str]:
        self.cseq += 1
        lines = [f"{method} {url or self.url} RTSP/1.0", f"CSeq: {self.cseq}"]
        lines += [f"{k.replace('_', '-')}: {v}" for k, v in headers.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode()
        status, *rest = head.strip().split("\r\n")
        fields = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in rest)}
        body = (await self.reader.readexactly(int(fields.get("content-length", 0)))).decode()
        assert fields["cseq"] == str(self.cseq)
        return status, fields, body

    async def packet(self) -> tuple[int, bytes]:
        assert await self.reader.readexactly(1) == b"$"
        channel, length = struct.unpack("!BH", await self.reader.readexactly(3))
        return channel, await self.reader.readexactly(length)

    def send(self, channel: int, packet: bytes) -> None:
        self.writer.write(b"$" + struct.pack("!BH", channel, len(packet)) + packet)


@pytest.fixture
async def server():
    calls: list[FakeCall] = []

    @contextlib.asynccontextmanager
    async def opener(station: str, join_only: bool = False):
        call = FakeCall()
        calls.append(call)
        try:
            yield call
        finally:
            call.closed.set()

    srv = RtspServer(opener, lambda path: "21" if path == "/secret/21" else None, listen_gain_db=0)
    await srv.start()
    yield srv, calls
    await srv.stop()


async def _connect(srv: RtspServer, path: str = "/secret/21") -> Client:
    url = f"rtsp://127.0.0.1:{srv.port}{path}"
    return Client(*await asyncio.open_connection("127.0.0.1", srv.port), url)


async def _play(client: Client) -> None:
    for track, channel in ((0, 0), (1, 2), (2, 4)):
        status, fields, _ = await client.request(
            "SETUP", f"{client.url}/track{track}", Transport=f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}")
        assert status == "RTSP/1.0 200 OK"
        assert fields["transport"] == f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"
    status, _, _ = await client.request("PLAY", Session=fields["session"].split(";")[0])
    assert status == "RTSP/1.0 200 OK"


async def test_describe_offers_video_audio_and_the_backchannel(server) -> None:
    srv, calls = server
    client = await _connect(srv)
    status, fields, _ = await client.request("OPTIONS")
    assert "DESCRIBE" in fields["public"]
    status, fields, sdp = await client.request("DESCRIBE", Require="www.onvif.org/ver20/backchannel")
    assert status == "RTSP/1.0 200 OK"
    media = sdp.split("m=")[1:]
    assert media[0].startswith("video") and "H264/90000" in media[0] and "a=recvonly" in media[0]
    assert "PCMA/8000" in media[1] and "a=recvonly" in media[1]
    assert "PCMA/8000" in media[2] and "a=sendonly" in media[2]
    assert not calls  # the door station is only called on PLAY
    client.writer.close()

    other = await _connect(srv, "/guess/21")
    status, _, _ = await other.request("DESCRIBE")
    assert status == "RTSP/1.0 404 Not Found"


async def test_session_streams_and_talks_back(server) -> None:
    srv, calls = server
    client = await _connect(srv)
    await client.request("DESCRIBE")
    await _play(client)
    (call,) = calls

    for nal in (SPS, PPS, IDR, P1):
        call.video[0](nal)
    channels = [(await client.packet())[0] for _ in range(5)]
    assert channels == [0] * 5

    encoder = SpeexEncoder()
    speech = struct.pack("!BBHII", 0x80, 97, 1, 0, 1) + encoder.encode(_tone(160))
    call.audio[0](struct.pack("!BBHII", 0x80, 101, 2, 0, 1) + b"\x00\x0a\x00\xa0")  # telephone-event: skipped
    call.audio[0](speech)
    channel, packet = await client.packet()
    assert channel == 2 and packet[1] & 0x7F == 8 and len(packet) == 12 + 160

    mic = pcm_to_alaw(_tone(160 * 10, 4000))
    for i in range(10):
        client.send(4, struct.pack("!BBHII", 0x80, 8, i, i * 160, 2) + mic[i * 160:(i + 1) * 160])
    await client.writer.drain()
    async with asyncio.timeout(2):
        await call.talked_10.wait()
    assert all(len(f) == 320 for f in call.talked)
    assert 2500 < _rms(b"".join(call.talked)) < 3200  # ≈ 2828, no gain by default

    status, _, _ = await client.request("TEARDOWN")
    assert status == "RTSP/1.0 200 OK"
    async with asyncio.timeout(2):
        await call.closed.wait()
    assert not call.video and not call.audio


async def test_call_end_closes_the_connection(server) -> None:
    srv, calls = server
    client = await _connect(srv)
    await client.request("DESCRIBE")
    await _play(client)
    calls[0].ended.set()
    async with asyncio.timeout(2):
        assert await client.reader.read() == b""
    async with asyncio.timeout(2):
        await calls[0].closed.wait()


async def test_busy_door_station_answers_503(server) -> None:
    srv, _ = server

    @contextlib.asynccontextmanager
    async def busy(station: str, join_only: bool = False):
        raise OSError("busy")
        yield  # pragma: no cover

    srv.opener = busy
    client = await _connect(srv)
    await client.request("DESCRIBE")
    status, fields, _ = await client.request(
        "SETUP", f"{client.url}/track0", Transport="RTP/AVP/TCP;unicast;interleaved=0-1")
    status, _, _ = await client.request("PLAY", Session=fields["session"].split(";")[0])
    assert status == "RTSP/1.0 503 Service Unavailable"


def test_microphone_noise_goes_out_as_silence() -> None:
    """The door station mutes itself on any sound: faint noise must reach it as digital silence."""
    from custom_components.doorentry.rtsp import GATE_HOLD, _Talk

    talk = _Talk(FakeCall(), gain_db=0)
    noise, speech = _tone(160, 40), _tone(160, 4000)
    assert talk._gate(noise) == bytes(320)
    assert talk._gate(speech) == speech
    assert all(talk._gate(noise) == noise for _ in range(GATE_HOLD))  # no cut word endings
    assert talk._gate(noise) == bytes(320)


async def test_only_go2rtc_calls_the_door_station(server) -> None:
    """Home Assistant's own stream worker (HLS, no backchannel) may only join a call that is up."""
    srv, _ = server
    seen: list[bool] = []

    @contextlib.asynccontextmanager
    async def opener(station: str, join_only: bool = False):
        seen.append(join_only)
        yield FakeCall()

    srv.opener = opener
    for describe in ({"User_Agent": "Lavf/61.7.100"}, {"User_Agent": "go2rtc/1.9.9"},
                     {"Require": "www.onvif.org/ver20/backchannel"}):
        client = await _connect(srv)
        await client.request("DESCRIBE", **describe)
        await _play(client)
        client.writer.close()
    assert seen == [True, False, False]


async def test_stream_worker_leaves_with_the_last_go2rtc_viewer(server) -> None:
    srv, _ = server
    viewer = await _connect(srv)
    await viewer.request("DESCRIBE", User_Agent="go2rtc/1.9.9")
    await _play(viewer)
    joiner = await _connect(srv)
    await joiner.request("DESCRIBE", User_Agent="Lavf/61.7.100")
    await _play(joiner)
    await viewer.request("TEARDOWN")
    async with asyncio.timeout(2):
        assert await joiner.reader.read() == b""  # closed with it
