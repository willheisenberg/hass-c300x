"""Media of the cloud ring call: video while it rings (early media), then audio once answered.

No Home Assistant imports.

The app shows the visitor before answering (device_actions.md § 7): it answers the INVITE with
``183 Session Progress`` and an SDP with audio ``inactive`` and video ``recvonly``. That does not
answer the call: the indoor unit and the phones keep ringing until someone picks up.

The media relay of the cloud sits on a public address and we are behind NAT: it learns where to send
the video from the packets it receives (latching). We therefore send a small SRTP keep-alive (RTP with
a payload type nobody uses, RFC 6263 § 4.6) from our audio and video ports while the call lasts.

Answering reuses the same ports and keys: the ``200 OK`` carries the same SDP with audio ``sendrecv``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import struct
import time
from collections.abc import AsyncIterator, Callable

from .call import SPEEX_FRAME_BYTES, VideoStream, _bind_pair, _Rtp
from .sip import SipError
from .speex import SpeexEncoder
from .srtp import SUITE, SrtpContext, new_inline_key

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_PT = 127
KEEPALIVE_INTERVAL = 5.0
# A ring lasts ≈ 30 s, a call at most 180 s: never keep the ports open longer if the end is missed
MAX_DURATION = 240.0


class _Media:
    """One m= section of an SDP."""

    def __init__(self, text: str) -> None:
        lines = [line for line in text.replace("\r\n", "\n").split("\n") if line]
        kind, port, proto, *fmts = lines[0][2:].split()
        self.kind, self.port, self.proto, self.fmts = kind, int(port), proto, fmts
        self.attrs = [line[2:] for line in lines[1:] if line.startswith("a=")]
        conn = next((line for line in lines[1:] if line.startswith("c=")), None)
        self.host = conn.split()[-1] if conn else None

    def rtpmap(self, codec: str) -> str | None:
        """Payload type of the first rtpmap whose encoding name is ``codec``."""
        for attr in self.attrs:
            m = re.match(r"rtpmap:(\d+) ([^/\s]+)/", attr)
            if m and m.group(2).lower() == codec.lower() and m.group(1) in self.fmts:
                return m.group(1)
        return None

    def crypto(self) -> tuple[str, str] | None:
        """(tag, inline key) of the first crypto line with the suite we implement."""
        for attr in self.attrs:
            m = re.match(rf"crypto:(\d+) {SUITE} inline:([^|\s]+)", attr)
            if m:
                return m.group(1), m.group(2)
        return None

    def lines_for(self, pt: str) -> list[str]:
        return [a for a in self.attrs if re.match(rf"(rtpmap|fmtp):{pt}\b", a)]


def _parse(sdp: str) -> tuple[str | None, list[_Media]]:
    session, *sections = re.split(r"(?m)^(?=m=)", sdp)
    conn = re.search(r"(?m)^c=IN IP4 (\S+)", session)
    return (conn.group(1) if conn else None), [_Media(s) for s in sections]


def build_early_answer(
    offer: str, local_ip: str, audio_port: int, video_port: int, audio_key: str, video_key: str,
    *, audio_direction: str = "inactive", session: tuple[int, int] | None = None,
) -> str | None:
    """SDP answer: audio inactive (or ``audio_direction``), H264 video recvonly, anything else rejected.

    ``session`` = (session id, version) of the o= line. None if the offer has no usable video.
    """
    _host, media = _parse(offer)
    video = next((m for m in media if m.kind == "video"), None)
    if not video or not video.rtpmap("H264") or not video.crypto():
        return None
    sess_id, version = session or (int(time.time()),) * 2
    lines = ["v=0", f"o=- {sess_id} {version} IN IP4 {local_ip}", "s=Talk", f"c=IN IP4 {local_ip}", "t=0 0"]
    audio_done = video_done = False
    for m in media:
        if m is video and not video_done:
            pt = m.rtpmap("H264")
            tag, _ = m.crypto()
            lines += [f"m=video {video_port} {m.proto} {pt}", *(f"a={a}" for a in m.lines_for(pt)), "a=recvonly",
                      f"a=crypto:{tag} {SUITE} inline:{video_key}"]
            video_done = True
        elif m.kind == "audio" and not audio_done and m.crypto():
            pt = m.rtpmap("speex") or m.fmts[0]
            tag, _ = m.crypto()
            lines += [f"m=audio {audio_port} {m.proto} {pt}", *(f"a={a}" for a in m.lines_for(pt)),
                      f"a={audio_direction}", f"a=crypto:{tag} {SUITE} inline:{audio_key}"]
            audio_done = True
        else:
            lines.append(f"m={m.kind} 0 {m.proto} {m.fmts[0]}")
    return "\r\n".join(lines) + "\r\n"


class EarlyVideo:
    """Media of one cloud ring call: the door station video, and audio both ways once answered."""

    def __init__(self, local_ip: str) -> None:
        self.local_ip = local_ip
        self.video = VideoStream()
        self._rtp = _Rtp(self.video.on_packet)
        self._audio_listeners: list[Callable[[bytes], None]] = []
        self._audio = _Rtp(self._on_audio)
        self._audio.debug_name = "Door station audio"
        self._transports: list[asyncio.BaseTransport] = []
        self._task: asyncio.Task | None = None
        self._offer = ""
        self._ports = (0, 0)
        self._keys = ("", "")  # ours: audio, video
        self._session = (0, 0)
        self._audio_dst: tuple[str, int] | None = None
        self._audio_pt = 96
        self.stopped = False
        self.ended = asyncio.Event()
        self._tx: SrtpContext | None = None  # our audio stream, shared by the silence and the talk
        self._tx_ssrc = int.from_bytes(os.urandom(4), "big")
        self._tx_seq = int.from_bytes(os.urandom(2), "big")
        self._tx_ts = int.from_bytes(os.urandom(4), "big")
        self._talking = 0
        self._silence_task: asyncio.Task | None = None

    @property
    def packets(self) -> int:
        return self._rtp.packets

    @property
    def audio_pt(self) -> int:
        return self._audio_pt

    @property
    def audio_packets(self) -> int:
        return self._audio.packets

    def add_audio_listener(self, listener: Callable[[bytes], None]) -> Callable[[], None]:
        """Receive the door station's decrypted RTP audio packets (Speex), once answered."""
        self._audio_listeners.append(listener)
        return lambda: self._audio_listeners.remove(listener)

    def _on_audio(self, packet: bytes) -> None:
        for listener in list(self._audio_listeners):
            listener(packet)

    async def start(self, offer: str) -> str | None:
        """Bind the ports and return the SDP answer for the 183, or None if the offer has no usable video."""
        host, media = _parse(offer)
        video = next((m for m in media if m.kind == "video"), None)
        crypto = video.crypto() if video else None
        dest_host = (video.host if video else None) or host
        if not video or not crypto or not dest_host or not video.port:
            return None
        loop = asyncio.get_running_loop()
        audio_t, audio_port = await _bind_pair(loop, self._audio)
        video_t, video_port = await _bind_pair(loop, self._rtp)
        self._transports = [*audio_t, *video_t]
        self._offer, self._ports = offer, (audio_port, video_port)
        self._keys = (new_inline_key(), new_inline_key())
        now = int(time.time())
        self._session = (now, now)
        answer = self._answer("inactive")
        if answer is None:
            await self.stop()
            return None
        self._rtp.srtp = SrtpContext(crypto[1])
        targets = [(video_t[0], (dest_host, video.port), self._keys[1])]
        audio = next((m for m in media if m.kind == "audio" and m.crypto() and m.port), None)
        if audio and (audio.host or host):
            self._audio.srtp = SrtpContext(audio.crypto()[1])
            self._audio_dst = (audio.host or host, audio.port)
            self._audio_pt = int(audio.rtpmap("speex") or audio.fmts[0])
            targets.append((audio_t[0], self._audio_dst, self._keys[0]))
        self._task = asyncio.create_task(self._keepalive(targets))
        return answer

    def _answer(self, audio_direction: str) -> str | None:
        return build_early_answer(self._offer, self.local_ip, *self._ports, *self._keys,
                                  audio_direction=audio_direction, session=self._session)

    def answer_sdp(self) -> str:
        """SDP for the 200 OK: same ports and keys as the 183, audio both ways, next o= version."""
        self._session = (self._session[0], self._session[1] + 1)
        return self._answer("sendrecv") or ""

    async def send_audio(self, pcm_frames: AsyncIterator[bytes], encode: Callable[[bytes], bytes]) -> int:
        """Send 20 ms frames of 8 kHz s16le PCM, encoded with ``encode`` (Speex), paced on our clock."""
        if not self._audio_dst or self.stopped:
            raise SipError("No audio negotiated")
        sent = 0
        started = time.monotonic()
        self._talking += 1  # the silence pauses meanwhile
        try:
            async for pcm in pcm_frames:
                if self.stopped:
                    break
                delay = started + sent * 0.02 - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._send_audio_frame(encode(pcm), marker=sent == 0)
                sent += 1
        finally:
            self._talking -= 1
        return sent

    def _send_audio_frame(self, payload: bytes, marker: bool = False) -> None:
        if self.stopped or not self._audio_dst or not self._transports:
            return
        if self._tx is None:
            self._tx = SrtpContext(self._keys[0])
        header = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | self._audio_pt, self._tx_seq & 0xFFFF,
                             self._tx_ts & 0xFFFFFFFF, self._tx_ssrc)
        self._transports[0].sendto(self._tx.protect(header + payload), self._audio_dst)
        self._tx_seq += 1
        self._tx_ts += 160

    def start_silence(self) -> None:
        """After the answer: encoded silence while we do not talk. Without our audio the gateway
        ends the call after ≈ 31 s (seen 2026-12-14), with it after 60 s like the app.
        Digital silence leaves the door station microphone on."""
        if self._silence_task is None and self._audio_dst and not self.stopped:
            self._silence_task = asyncio.create_task(self._send_silence())

    async def _send_silence(self) -> None:
        encoder = SpeexEncoder()
        try:
            silence = encoder.encode(bytes(SPEEX_FRAME_BYTES))
        finally:
            encoder.close()
        started, frames = time.monotonic(), 0
        with contextlib.suppress(asyncio.CancelledError):
            while not self.stopped:
                frames += 1
                await asyncio.sleep(max(0.0, started + frames * 0.02 - time.monotonic()))
                if self._talking:
                    started, frames = time.monotonic(), 0
                else:
                    self._send_audio_frame(silence, marker=frames == 1)

    async def _keepalive(self, targets: list[tuple[asyncio.DatagramTransport, tuple[str, int], str]]) -> None:
        streams = [(t, dest, SrtpContext(key), int.from_bytes(os.urandom(4), "big")) for t, dest, key in targets]
        seq = int.from_bytes(os.urandom(2), "big")
        started = time.monotonic()
        with contextlib.suppress(asyncio.CancelledError):
            while time.monotonic() - started < MAX_DURATION:
                for transport, dest, ctx, ssrc in streams:
                    header = struct.pack("!BBHII", 0x80, KEEPALIVE_PT, seq & 0xFFFF, 0, ssrc)
                    transport.sendto(ctx.protect(header), dest)
                seq += 1
                await asyncio.sleep(KEEPALIVE_INTERVAL)
            _LOGGER.debug("Cloud call media reached %.0f s, closing", MAX_DURATION)
            self._close()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._close()

    def _close(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self.ended.set()
        if self._silence_task and self._silence_task is not asyncio.current_task():
            self._silence_task.cancel()
        self._silence_task = None
        for transport in self._transports:
            transport.close()
        self._transports = []
        self.video.clear()
        self._audio_listeners.clear()
        _LOGGER.debug(
            "Cloud call media ended: video %d/%d packets decrypted (%d SRTP failures), audio %d/%d (%d SRTP failures)",
            self._rtp.packets, self._rtp.received, self._rtp.auth_failures, self._audio.packets, self._audio.received,
            self._audio.auth_failures,
        )
