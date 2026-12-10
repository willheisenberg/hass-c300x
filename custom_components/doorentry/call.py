"""Video/audio call to the door station (no Home Assistant imports).

Port of the field-tested ``probe_call.py``: INVITE with ``a=DEVADDR``, mandatory SRTP (SDES),
H264 video from the gateway, Speex 8 kHz both ways. See docs/field_tests.md § 4.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import re
import struct
import time
import uuid
from collections.abc import AsyncIterator, Callable

from .h264 import NAL_IDR, NAL_PPS, NAL_SPS, H264Depacketizer, nal_type
from .sip import SipBusy, SipConnection, SipError, SipMessage, SipNotFound
from .speex import SpeexEncoder
from .srtp import SrtpContext, new_inline_key

_LOGGER = logging.getLogger(__name__)

SPEEX_PT = 98
SPEEX_FRAME_BYTES = 320  # 160 samples s16le = 20 ms at 8 kHz
MAX_GOP_NALS = 600
# RTP keep-alive towards the cloud media relay (RFC 6263 § 4.6): a payload type nobody uses
KEEPALIVE_PT = 127
KEEPALIVE_INTERVAL = 5.0
VFU_BODY = (
    '<?xml version="1.0" encoding="utf-8" ?><media_control><vc_primitive><to_encoder>'
    "<picture_fast_update></picture_fast_update></to_encoder></vc_primitive></media_control>"
)


def build_offer(local_ip: str, devaddr: str, audio_port: int, video_port: int, audio_key: str, video_key: str) -> str:
    sess = int(time.time())
    lines = [
        "v=0",
        f"o=- {sess} {sess} IN IP4 {local_ip}",
        "s=Talk",
        f"c=IN IP4 {local_ip}",
        "t=0 0",
        f"a=DEVADDR:{devaddr}",  # session attribute: which door station camera
        f"m=audio {audio_port} RTP/SAVP {SPEEX_PT} 101",
        f"a=rtpmap:{SPEEX_PT} speex/8000",
        "a=rtpmap:101 telephone-event/8000",
        "a=sendrecv",
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{audio_key}",
        f"m=video {video_port} RTP/SAVP 99",
        "a=rtpmap:99 H264/90000",
        "a=fmtp:99 profile-level-id=42801F;packetization-mode=1",
        "a=recvonly",
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{video_key}",
    ]
    return "\r\n".join(lines) + "\r\n"


def parse_answer(sdp: str) -> tuple[str | None, dict[str, dict]]:
    """Connection address and, per media: port, first payload type, SRTP key."""
    conn = re.search(r"^c=IN IP4 (\S+)", sdp, re.MULTILINE)
    media = {}
    for part in re.split(r"(?m)^(?=m=)", sdp)[1:]:
        m = re.match(r"m=(\w+) (\d+) \S+ ([\d ]+)", part)
        if not m:
            continue
        crypto = re.search(r"^a=crypto:\d+ \S+ inline:(\S+)", part, re.MULTILINE)
        media[m.group(1)] = {
            "port": int(m.group(2)),
            "pt": int(m.group(3).split()[0]),
            "key": crypto.group(1) if crypto else None,
        }
    return (conn.group(1) if conn else None), media


class _Rtp(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Callable[[bytes], None] | None) -> None:
        self.on_packet = on_packet
        self.srtp: SrtpContext | None = None
        self.transport: asyncio.DatagramTransport | None = None
        self.packets = 0
        self.received = 0
        self.auth_failures = 0
        self.debug_name: str | None = None  # log the first datagrams (field diagnostics)

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self.received += 1
        if self.debug_name and self.received <= 8:
            _LOGGER.debug("%s datagram %d from %s: %d bytes, first bytes %s", self.debug_name, self.received,
                          addr, len(data), data[:4].hex())
        if len(data) < 12 or data[0] >> 6 != 2:
            return  # STUN or garbage
        if self.srtp is None or self.on_packet is None:
            return
        plain = self.srtp.unprotect(data)
        if plain is None:
            self.auth_failures += 1
            return
        self.packets += 1
        self.on_packet(plain)


async def _bind_pair(loop: asyncio.AbstractEventLoop, proto: _Rtp) -> tuple[list[asyncio.BaseTransport], int]:
    """Bind an even RTP port and RTCP on port+1 (the gateway does not use rtcp-mux)."""
    for _ in range(50):
        port = random.randrange(40000, 60000, 2)
        try:
            rtp, _ = await loop.create_datagram_endpoint(lambda: proto, local_addr=("0.0.0.0", port))
        except OSError:
            continue
        try:
            rtcp, _ = await loop.create_datagram_endpoint(lambda: _Rtp(None), local_addr=("0.0.0.0", port + 1))
        except OSError:
            rtp.close()
            continue
        return [rtp, rtcp], port
    raise SipError("No free UDP port pair for RTP")


class VideoStream:
    """H264 from SRTP packets: NAL units to listeners, each one starting with a keyframe."""

    def __init__(self) -> None:
        self._depacketizer = H264Depacketizer()
        # SPS/PPS + frames since the last IDR, replayed to late listeners so they decode right away
        self._params: dict[int, bytes] = {}
        self._gop: list[bytes] | None = None
        # listener → has it received a keyframe yet (P-frames without reference decode as garbage)
        self._nal_listeners: dict[Callable[[bytes], None], bool] = {}

    def on_packet(self, packet: bytes) -> None:
        for nal in self._depacketizer.push(packet):
            kind = nal_type(nal)
            if kind in (NAL_SPS, NAL_PPS):
                self._params[kind] = nal
            elif kind == NAL_IDR:
                self._gop = [nal]
            elif self._gop is not None and len(self._gop) < MAX_GOP_NALS:
                self._gop.append(nal)
            else:
                self._gop = None
            keyframe = kind == NAL_IDR and len(self._params) == 2
            for listener, synced in list(self._nal_listeners.items()):
                if synced:
                    listener(nal)
                elif keyframe:
                    for param in self._params.values():
                        listener(param)
                    listener(nal)
                    self._nal_listeners[listener] = True

    def add_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]:
        """Receive Annex-B NAL units, starting with a keyframe."""
        synced = len(self._params) == 2 and self._gop is not None
        if synced:
            for nal in [*self._params.values(), *self._gop]:
                listener(nal)
        self._nal_listeners[listener] = synced
        return lambda: self._nal_listeners.pop(listener, None)

    def clear(self) -> None:
        self._nal_listeners.clear()


class DoorCall:
    """One established call. Use :meth:`start`, then :meth:`hangup`."""

    def __init__(self, conn: SipConnection, devaddr: str) -> None:
        self.conn = conn
        self.devaddr = devaddr
        self.ended = asyncio.Event()
        self.video = VideoStream()
        self._video = _Rtp(self.video.on_packet)
        self._audio_listeners: list[Callable[[bytes], None]] = []
        self._audio = _Rtp(self._on_audio)
        self._transports: list[asyncio.BaseTransport] = []
        self._rtp_ports: tuple[asyncio.BaseTransport, ...] = ()
        self._keepalive_task: asyncio.Task | None = None
        self._silence_task: asyncio.Task | None = None
        self._tx: SrtpContext | None = None  # our audio stream, shared by the silence and the talk
        self._tx_ssrc = int.from_bytes(os.urandom(4), "big")
        self._tx_seq = int.from_bytes(os.urandom(2), "big")
        self._tx_ts = int.from_bytes(os.urandom(4), "big")
        self._talking = 0
        self._audio_key = new_inline_key()
        self._video_key = new_inline_key()
        self._audio_dst: tuple[str, int] | None = None
        self._audio_pt = SPEEX_PT
        self._call_id = str(uuid.uuid4())
        self._from_tag = uuid.uuid4().hex[:10]
        self._cseq = 1
        self._to = f"<{conn.target}>"
        self._remote_uri = conn.target
        self._routes: list[str] = []
        self._sip_task: asyncio.Task | None = None

    # -- media -----------------------------------------------------------------------------------

    def add_video_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]:
        """Receive Annex-B NAL units, starting with a keyframe."""
        return self.video.add_listener(listener)

    def add_audio_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]:
        """Receive the door station's decrypted RTP audio packets (Speex)."""
        self._audio_listeners.append(listener)
        return lambda: self._audio_listeners.remove(listener) if listener in self._audio_listeners else None

    def _on_audio(self, packet: bytes) -> None:
        for listener in list(self._audio_listeners):
            listener(packet)

    @property
    def audio_pt(self) -> int:
        return self._audio_pt

    @property
    def can_talk(self) -> bool:
        return self._audio_dst is not None

    async def send_audio(self, pcm_frames: AsyncIterator[bytes], encode: Callable[[bytes], bytes]) -> int:
        """Send 20 ms frames of 8 kHz s16le PCM, encoded with ``encode`` (Speex), paced on our clock.

        SRTP uses *our* key (the one of our offer). The door station is half-duplex: its
        microphone is muted while it receives speech.
        """
        if not self._audio_dst:
            raise SipError("No audio negotiated")
        sent = 0
        started = time.monotonic()
        self._talking += 1  # the silence pauses meanwhile
        try:
            async for pcm in pcm_frames:
                if self.ended.is_set():
                    break
                # Bursts overflow the door station jitter buffer (clicks)
                delay = started + sent * 0.02 - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._send_audio_frame(encode(pcm), marker=sent == 0)
                sent += 1
        finally:
            self._talking -= 1
        return sent

    def _send_audio_frame(self, payload: bytes, marker: bool = False) -> None:
        if self._tx is None:
            self._tx = SrtpContext(self._audio_key)
        header = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | self._audio_pt, self._tx_seq & 0xFFFF,
                             self._tx_ts & 0xFFFFFFFF, self._tx_ssrc)
        self._transports[0].sendto(self._tx.protect(header + payload), self._audio_dst)
        self._tx_seq += 1
        self._tx_ts += 160

    async def _send_silence(self) -> None:
        """Encoded silence while we do not talk, like the app: the gateway hangs up a call after
        ≈ 30 s without our audio. Digital silence leaves the door station microphone on."""
        silence = SpeexEncoder().encode(bytes(SPEEX_FRAME_BYTES))
        started, frames = time.monotonic(), 0
        with contextlib.suppress(asyncio.CancelledError):
            while not self.ended.is_set():
                frames += 1
                await asyncio.sleep(max(0.0, started + frames * 0.02 - time.monotonic()))
                if self._talking:
                    started, frames = time.monotonic(), 0
                elif self._audio_dst:
                    self._send_audio_frame(silence, marker=frames == 1)

    # -- signalling ------------------------------------------------------------------------------

    def _request(
        self, method: str, uri: str, cseq: int, extra: tuple[str, ...] | list[str] = (), body: str = "",
        branch: str | None = None,
    ) -> str:
        return self.conn.build_request(
            method, uri, to=self._to, call_id=self._call_id, from_tag=self._from_tag,
            cseq=cseq, branch=branch, extra=[*(f"Route: {r}" for r in self._routes), *extra], body=body,
        )

    async def start(self, timeout: float = 20) -> None:
        loop = asyncio.get_running_loop()
        audio_t, audio_port = await _bind_pair(loop, self._audio)
        video_t, video_port = await _bind_pair(loop, self._video)
        self._transports = [*audio_t, *video_t]
        self._rtp_ports = (audio_t[0], video_t[0])
        try:
            await self._invite(audio_port, video_port, timeout)
        except BaseException:
            self._close_media()
            raise
        self._sip_task = asyncio.create_task(self._sip_loop())
        # SPS/PPS are only sent in-band: ask for a keyframe right away
        await self.request_keyframe()

    async def _invite(self, audio_port: int, video_port: int, timeout: float) -> None:
        offer = build_offer(self.conn.local_ip, self.devaddr, audio_port, video_port, self._audio_key, self._video_key)
        for _attempt in range(2):
            branch = "z9hG4bK" + uuid.uuid4().hex[:16]
            await self.conn.send(self._request(
                "INVITE", self.conn.target, self._cseq, branch=branch,
                extra=[
                    f"Contact: {self.conn.contact()}",
                    "Allow: INVITE, ACK, CANCEL, OPTIONS, BYE, MESSAGE, INFO, UPDATE",
                    "Content-Type: application/sdp",
                ],
                body=offer,
            ))
            resp = await self.conn.wait_response("INVITE", timeout)
            if resp.status not in (401, 407) or not self.conn.take_challenge(resp):
                break
            # the cloud proxy wants Digest authentication: ACK the challenge, send it again
            to, self._to = self._to, resp.header("To") or self._to
            await self.conn.send(self._request("ACK", self.conn.target, self._cseq, branch=branch))
            self._to = to
            self._cseq += 1
        if resp.status >= 300:
            # ACK for a non-2xx final response reuses the INVITE branch
            self._to = resp.header("To") or self._to
            await self.conn.send(self._request("ACK", self.conn.target, self._cseq, branch=branch))
            if resp.status in (486, 600):
                raise SipBusy(resp.first_line)
            if resp.status == 404:
                raise SipNotFound(f"INVITE refused: {resp.first_line}")
            raise SipError(f"INVITE refused: {resp.first_line}")

        self._to = resp.header("To") or self._to
        contact = resp.header("Contact")
        if contact:
            m = re.search(r"<([^>]+)>", contact)
            self._remote_uri = m.group(1) if m else contact.split(";")[0]
        routes = [r.strip() for h in resp.all("Record-Route") for r in h.split(",")]
        self._routes = list(reversed(routes))
        await self.conn.send(self._request("ACK", self._remote_uri, self._cseq))

        _LOGGER.debug("SDP answer:\n%s", resp.body)
        host, media = parse_answer(resp.body)
        video, audio = media.get("video"), media.get("audio")
        if video and video["port"] and video["key"]:
            self._video.srtp = SrtpContext(video["key"])
        else:
            _LOGGER.warning("Gateway did not accept video: %s", resp.body)
        if audio and audio["port"] and audio["key"] and host:
            self._audio.srtp = SrtpContext(audio["key"])
            self._audio_dst = (host, audio["port"])
            self._audio_pt = audio["pt"]
        if self._audio_dst and self._audio_pt == SPEEX_PT:
            self._silence_task = asyncio.create_task(self._send_silence())
        if self.conn.media_relay and host:
            targets = [(transport, (host, m["port"]), key)
                       for m, transport, key in ((audio, self._rtp_ports[0], self._audio_key),
                                                 (video, self._rtp_ports[1], self._video_key))
                       if m and m["port"]]
            self._keepalive_task = asyncio.create_task(self._keepalive(targets))

    async def _keepalive(self, targets: list[tuple[asyncio.DatagramTransport, tuple[str, int], str]]) -> None:
        """RTP keep-alive (RFC 6263 § 4.6, unused payload type) from our ports: the media relay of the
        cloud learns our address behind NAT from it, then sends the video and the sound there."""
        streams = [(t, dest, SrtpContext(key), int.from_bytes(os.urandom(4), "big")) for t, dest, key in targets]
        seq = int.from_bytes(os.urandom(2), "big")
        with contextlib.suppress(asyncio.CancelledError):
            while not self.ended.is_set():
                for transport, dest, ctx, ssrc in streams:
                    transport.sendto(ctx.protect(struct.pack("!BBHII", 0x80, KEEPALIVE_PT, seq & 0xFFFF, 0, ssrc)),
                                     dest)
                seq += 1
                await asyncio.sleep(KEEPALIVE_INTERVAL)

    async def request_keyframe(self) -> None:
        if self.ended.is_set():
            return
        self._cseq += 1
        await self.conn.send(self._request(
            "INFO", self._remote_uri, self._cseq,
            extra=["Content-Type: application/media_control+xml"], body=VFU_BODY,
        ))

    async def _handle_request(self, msg: SipMessage) -> None:
        await self.conn.send(self.conn.build_response(msg))
        if msg.method == "BYE":
            _LOGGER.debug("Gateway hung up")
            self.ended.set()

    async def _sip_loop(self) -> None:
        try:
            while not self.ended.is_set():
                while not self.conn.incoming.empty():
                    await self._handle_request(self.conn.incoming.get_nowait())
                try:
                    msg = await self.conn.receive(timeout=60)
                except TimeoutError:
                    continue
                if not msg.is_response:
                    await self._handle_request(msg)
        except SipError as err:
            _LOGGER.debug("Call signalling ended: %s", err)
        finally:
            self.ended.set()

    async def hangup(self) -> None:
        already_ended = self.ended.is_set()
        self.ended.set()
        if self._sip_task:
            self._sip_task.cancel()
            try:
                await self._sip_task
            except asyncio.CancelledError:
                pass
        if not already_ended and self.conn.connected:
            self._cseq += 1
            try:
                await self.conn.send(self._request("BYE", self._remote_uri, self._cseq))
                await self.conn.wait_response("BYE", 2)
            except SipError:
                pass
        self._close_media()
        _LOGGER.debug(
            "Call ended: video %d/%d packets decrypted (%d SRTP failures), audio %d received",
            self._video.packets, self._video.received, self._video.auth_failures, self._audio.received,
        )

    def _close_media(self) -> None:
        if self._keepalive_task:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        if self._silence_task:
            self._silence_task.cancel()
            self._silence_task = None
        for transport in self._transports:
            transport.close()
        self._transports = []
        self.video.clear()
