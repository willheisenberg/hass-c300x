"""Early media: SDP answer to the cloud ring INVITE and video reception (localhost only)."""
from __future__ import annotations

import asyncio
import re
import struct

import pytest

from custom_components.doorentry.early import EarlyVideo, build_early_answer
from custom_components.doorentry.srtp import SrtpContext, new_inline_key

pytestmark = pytest.mark.enable_socket

VIDEO_KEY = new_inline_key()


def offer(host: str = "198.51.100.7", video_port: int = 30002, video_key: str = VIDEO_KEY) -> str:
    """Shape of the ring INVITE seen live (2026-12-03): speex/G729 audio, H264/MP4V video, several suites."""
    return "\r\n".join([
        "v=0", "o=MHT 1 1 IN IP4 " + host, "s=Talk", f"c=IN IP4 {host}", "t=0 0",
        "m=audio 30000 RTP/SAVP 96 18 101",
        "a=rtpmap:96 speex/8000", "a=fmtp:96 vbr=on", "a=rtpmap:18 G729/8000", "a=rtpmap:101 telephone-event/8000",
        "a=crypto:1 AES_256_CM_HMAC_SHA1_80 inline:" + "A" * 62,
        "a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:" + new_inline_key(),
        "a=crypto:3 AES_CM_128_HMAC_SHA1_32 inline:" + new_inline_key(),
        f"m=video {video_port} RTP/SAVP 96 97",
        "a=rtpmap:96 H264/90000", "a=fmtp:96 profile-level-id=42801F",
        "a=rtpmap:97 MP4V-ES/90000",
        "a=crypto:1 AES_256_CM_HMAC_SHA1_80 inline:" + "B" * 62,
        f"a=crypto:4 AES_CM_128_HMAC_SHA1_80 inline:{video_key}",
        "m=text 30004 RTP/AVP 98", "a=rtpmap:98 t140/1000",
        "",
    ])


def _sections(sdp: str) -> list[str]:
    return re.split(r"(?m)^(?=m=)", sdp)[1:]


def test_answer_audio_inactive_video_recvonly() -> None:
    answer = build_early_answer(offer(), "192.0.2.10", 40000, 40002, "OURAUDIO", "OURVIDEO")
    assert answer is not None
    assert "c=IN IP4 192.0.2.10" in answer
    audio, video, text = _sections(answer)
    # same number and order of m-lines as the offer (RFC 3264)
    assert audio.startswith("m=audio 40000 RTP/SAVP 96\r\n")
    assert "a=inactive" in audio
    assert "a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:OURAUDIO" in audio  # tag of the chosen offer line
    assert video.startswith("m=video 40002 RTP/SAVP 96\r\n")
    assert "a=rtpmap:96 H264/90000" in video
    assert "a=fmtp:96 profile-level-id=42801F" in video
    assert "a=recvonly" in video
    assert "a=crypto:4 AES_CM_128_HMAC_SHA1_80 inline:OURVIDEO" in video
    assert text.startswith("m=text 0 RTP/AVP 98")  # rejected
    assert "sendrecv" not in answer and "sendonly" not in answer


def test_no_answer_without_h264_or_supported_suite() -> None:
    no_suite = offer().replace("AES_CM_128_HMAC_SHA1_80", "AES_CM_128_HMAC_SHA1_32")
    assert build_early_answer(no_suite, "192.0.2.10", 40000, 40002, "A", "V") is None
    no_h264 = offer().replace("H264/90000", "VP8/90000")
    assert build_early_answer(no_h264, "192.0.2.10", 40000, 40002, "A", "V") is None


class _Relay(asyncio.DatagramProtocol):
    """Stands for the cloud media relay: learns our address from our first packet (latching)."""

    def __init__(self) -> None:
        self.peer: tuple[str, int] | None = None
        self.got_packet = asyncio.Event()
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self.peer = addr
        self.got_packet.set()


def _rtp(seq: int, nal: bytes, ctx: SrtpContext) -> bytes:
    return ctx.protect(struct.pack("!BBHII", 0x80, 0x80 | 96, seq, seq * 3000, 0x1234) + nal)


async def test_early_video_latches_and_receives_h264() -> None:
    loop = asyncio.get_running_loop()
    relay = _Relay()
    transport, _ = await loop.create_datagram_endpoint(lambda: relay, local_addr=("127.0.0.1", 0))
    relay_port = transport.get_extra_info("sockname")[1]
    nals: list[bytes] = []
    early = EarlyVideo("127.0.0.1")
    try:
        answer = await early.start(offer("127.0.0.1", relay_port))
        assert answer and "a=recvonly" in answer
        early.video.add_listener(nals.append)
        # NAT: the relay only knows where to send once we have sent something from our video port
        await asyncio.wait_for(relay.got_packet.wait(), 2)
        our_port = int(re.search(r"m=video (\d+)", answer).group(1))
        assert relay.peer[1] == our_port

        ctx = SrtpContext(VIDEO_KEY)
        for seq, nal in enumerate([b"\x67sps", b"\x68pps", b"\x65idr", b"\x41p"], start=1):
            transport.sendto(_rtp(seq, nal, ctx), relay.peer)
        for _ in range(50):
            if len(nals) == 4:
                break
            await asyncio.sleep(0.01)
        expected = [b"\x67sps", b"\x68pps", b"\x65idr", b"\x41p"]
        assert len(nals) == 4
        assert all(n.endswith(x) for n, x in zip(nals, expected, strict=True))
        assert early.packets == 4
    finally:
        await early.stop()
        transport.close()
    assert early.stopped


AUDIO_KEY = new_inline_key()


def offer_with_audio(host: str, audio_port: int, video_port: int) -> str:
    return offer(host, video_port).replace(
        "m=audio 30000", f"m=audio {audio_port}").replace(
        "a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:",
        "a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:" + AUDIO_KEY + "\r\nx=")


async def test_answered_call_talks_on_the_same_ports() -> None:
    loop = asyncio.get_running_loop()
    audio_relay, video_relay = _Relay(), _Relay()
    at, _ = await loop.create_datagram_endpoint(lambda: audio_relay, local_addr=("127.0.0.1", 0))
    vt, _ = await loop.create_datagram_endpoint(lambda: video_relay, local_addr=("127.0.0.1", 0))
    early = EarlyVideo("127.0.0.1")
    try:
        early_sdp = await early.start(offer_with_audio("127.0.0.1", at.get_extra_info("sockname")[1],
                                                       vt.get_extra_info("sockname")[1]))
        answer = early.answer_sdp()
        # same ports and keys as the 183, audio now both ways, new SDP version
        for line in ("m=audio", "m=video", "a=crypto"):
            assert re.findall(rf"{line}.*", answer) == re.findall(rf"{line}.*", early_sdp)
        assert "a=sendrecv" in answer and "a=inactive" not in answer
        assert re.search(r"o=- \d+ (\d+)", answer).group(1) == str(
            int(re.search(r"o=- \d+ (\d+)", early_sdp).group(1)) + 1)
        await asyncio.wait_for(audio_relay.got_packet.wait(), 2)  # audio port latched too

        async def frames():
            for _ in range(3):
                yield b"\x00" * 320

        received: list[bytes] = []
        audio_relay.datagram_received = lambda data, addr: received.append(data)
        sent = await early.send_audio(frames(), lambda pcm: b"speex")
        assert sent == 3
        await asyncio.sleep(0.05)
        our_key = re.search(r"m=audio(?:.|\r\n)*?inline:(\S+)", answer).group(1)
        ctx = SrtpContext(our_key)
        plain = [ctx.unprotect(p) for p in received]
        speech = [p for p in plain if p and p[1] & 0x7F == 96]
        assert len(speech) == 3 and all(p.endswith(b"speex") for p in speech)

        # station audio is decrypted with its key and counted
        sctx = SrtpContext(AUDIO_KEY)
        pkt = sctx.protect(struct.pack("!BBHII", 0x80, 96, 1, 160, 0x99) + b"hello")
        at.sendto(pkt, ("127.0.0.1", int(re.search(r"m=audio (\d+)", answer).group(1))))
        for _ in range(50):
            if early.audio_packets:
                break
            await asyncio.sleep(0.01)
        assert early.audio_packets == 1
    finally:
        await early.stop()
        at.close()
        vt.close()


async def test_answered_call_sends_silence_until_we_talk() -> None:
    """Seen 2026-12-14: an answered ring without our audio ended after 31 s, not 60 s."""
    loop = asyncio.get_running_loop()
    audio_relay, video_relay = _Relay(), _Relay()
    at, _ = await loop.create_datagram_endpoint(lambda: audio_relay, local_addr=("127.0.0.1", 0))
    vt, _ = await loop.create_datagram_endpoint(lambda: video_relay, local_addr=("127.0.0.1", 0))
    early = EarlyVideo("127.0.0.1")
    try:
        await early.start(offer_with_audio("127.0.0.1", at.get_extra_info("sockname")[1],
                                           vt.get_extra_info("sockname")[1]))
        answer = early.answer_sdp()
        await asyncio.wait_for(audio_relay.got_packet.wait(), 2)
        received: list[bytes] = []
        audio_relay.datagram_received = lambda data, addr: received.append(data)
        early.start_silence()
        await asyncio.sleep(0.15)

        async def frames():
            for _ in range(3):
                yield b"\x00" * 320

        await early.send_audio(frames(), lambda pcm: b"speex")
        await asyncio.sleep(0.05)
        ctx = SrtpContext(re.search(r"m=audio(?:.|\r\n)*?inline:(\S+)", answer).group(1))
        plain = [p for p in (ctx.unprotect(d) for d in received) if p and p[1] & 0x7F == 96]
        speech = [p for p in plain if p.endswith(b"speex")]
        assert len(plain) - len(speech) >= 3  # silence before (and after) the speech
        assert len(speech) == 3
        assert len({p[8:12] for p in plain}) == 1  # one stream: the speech continues the silence
        seqs = [struct.unpack("!H", p[2:4])[0] for p in plain]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    finally:
        await early.stop()
        at.close()
        vt.close()
    assert early._silence_task is None
