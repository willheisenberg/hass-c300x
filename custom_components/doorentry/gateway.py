"""Gateway hub: door commands, one shared call at a time, ring events (no Home Assistant imports).

Ring events come from two sources: the OpenWebNet monitor (local bus frames, knows the door station
address) and the cloud SIP registration (the doorbell INVITE). The first one to report a ring fires
it, the other is ignored until the ring ends. The cloud INVITE comes 50-80 ms before the bus frame:
while the monitor is up, a cloud ring waits RING_MERGE seconds for the bus frame, so the event carries
the door station address.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from .call import DoorCall
from .cloud import CloudSip, RingCall
from .const import RING_TIMEOUT
from .early import EarlyVideo
from .media import JpegDecoder, PcmSource
from .openwebnet import DoorEvent, OpenWebNetMonitor
from .sip import TARGET_USERS, SipBusy, SipConnection, SipError, SipNotFound, open_connection
from .speex import SpeexEncoder, write_wav

_LOGGER = logging.getLogger(__name__)

# A call is kept this long after its last user leaves, so a snapshot following a live view
# (or two quick TTS messages) does not ring up the door station twice
CALL_LINGER = 5.0
TALK_DELAY = 1.5
MAX_CALL_DURATION = 180.0
# Gateway not connected and registered within this time (≈ 0.4 s normally): go through the cloud
LOCAL_TIMEOUT = 2.0
# How long a cloud ring waits for the bus frame (with the door station address) before firing alone
RING_MERGE = 1.0
# An indoor unit frame *8*19*4<unit>## waits this long for the lock frame that follows it (~150 ms live)
DOOR_MERGE = 1.0
# After the answered doorbell call ends, a message meant for it is refused this long instead of
# calling the main door station (the visitor is not there)
ANSWERED_GRACE = 15.0
# The door station microphone comes in very quietly (RMS ~1% of full scale): amplify recordings
RECORD_GAIN_DB = 24.0
# The bus ring frame waits this long for the frame naming the door station (*8*9#1#4*<station>##).
# Seen 0.3 s to 6 s after the ring frame: a later one comes as a separate "ring_station" event.
STATION_WAIT = 2.0
# After a call that was watched ends, go2rtc calls the station again within 2 s before it notices
# that nobody watches any more (seen 2026-12-21: a 5 s call after every answered ring)
LIVE_COOLDOWN = 8.0
# 4<unit> = an indoor unit, 4 alone = the gateway (opened from the app)
INDOOR_UNIT = re.compile(r"^4(\d{3})?$")


@dataclasses.dataclass(frozen=True)
class LiveCall:
    """What the live view (``rtsp.LiveSource``) gets of a door station call."""

    audio_pt: int | None
    ended: asyncio.Event
    add_video_listener: Callable[[Callable[[bytes], None]], Callable[[], None]]
    add_audio_listener: Callable[[Callable[[bytes], None]], Callable[[], None]]
    _talk: Callable[[AsyncIterator[bytes]], Awaitable[None]]

    async def talk(self, frames: AsyncIterator[bytes]) -> None:
        """Send 20 ms frames of 8 kHz PCM to the door station speaker."""
        await self._talk(frames)


class DoorGateway:
    """Everything that talks to one C300X gateway."""

    def __init__(
        self,
        host: str,
        gateway_id: str,
        sip_account: str,
        ssl_context: ssl.SSLContext,
        password: str,
        devaddr: str,
        ffmpeg: str | None = None,
        sip_password: str | None = None,
        sip_ha1: str | None = None,
        record_dir: str | None = None,
        stations: list[str] | None = None,
        decoder_factory: Callable[[], JpegDecoder] | None = None,
    ) -> None:
        self.host = host
        self.gateway_id = gateway_id
        self.sip_account = sip_account
        self.devaddr = devaddr  # main door station: speaker, refresh button
        # every door station with a camera, the main one first
        self.stations = [devaddr, *(s for s in stations or [] if s != devaddr)]
        self._ssl = ssl_context
        self._ffmpeg = ffmpeg
        # H264 -> JPEG: ffmpeg by default; the Kodi add-on passes its own (no ffmpeg program there)
        self._decoder_factory = decoder_factory
        self.monitor = OpenWebNetMonitor(host, password)
        self.monitor.add_listener(self._on_monitor_event)
        self.monitor.add_state_listener(self._notify_state)
        self.cloud: CloudSip | None = None
        if sip_password or sip_ha1:
            self.cloud = CloudSip(
                gateway_id, sip_account, sip_password, ssl_context, ha1=sip_ha1,
                on_ring=self._on_cloud_ring, on_ring_end=self._on_cloud_ring_end,
                on_state=lambda _up: self._notify_state(),
            )
        self._listeners: list[Callable[[DoorEvent], None]] = []
        self._state_listeners: list[Callable[[], None]] = []
        self._ring_started: float | None = None
        self._pending_ring: asyncio.Task | None = None
        self._pending_door: tuple[DoorEvent, asyncio.TimerHandle] | None = None
        self._held_ring: tuple[DoorEvent, asyncio.TimerHandle] | None = None
        self.target_user = TARGET_USERS[0]  # SIP user of the gateway, switched on a 404

        self._lock = asyncio.Lock()
        self._conn: SipConnection | None = None
        self._call: DoorCall | None = None
        self._decoder: JpegDecoder | None = None
        self._users = 0
        self._linger: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self.last_image: bytes | None = None  # of any station
        self.images: dict[str, bytes] = {}  # last image of each station
        self._image_listeners: list[Callable[[str, bytes], None]] = []
        self._ring_station: str | None = None  # the station of the ringing call, once the bus named it
        self._station_frames = False  # the bus names the ringing station (*8*9#1#4*<station>##)
        self._quiet_call = False  # the current call only refreshes images: not shown as a call
        self._live_ended: dict[str, float] = {}  # door station -> when its watched call ended
        self._call_listeners: list[Callable[[], None]] = []
        # Video while the door station rings (cloud early media): call id, receiver, decoder
        self._early: tuple[str, EarlyVideo, JpegDecoder] | None = None
        self._early_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._ring_call: RingCall | None = None  # the cloud ring, while it rings
        self._answered: str | None = None  # call id of the ring we answered
        self._answered_watchdog: asyncio.Task | None = None
        self._answered_ended: float | None = None  # loop time the answered call ended
        self._unconfirmed: str | None = None  # cloud ring the bus did not confirm (ignored)
        # Visitor audio of the answered call, saved as WAV in record_dir when the call ends (opt-in)
        self.record_dir = record_dir
        self._recording: tuple[str, list[bytes], int, str] | None = None  # call id, RTP packets, pt, file name
        self.last_recording: str | None = None

    # -- events (monitor + cloud) ----------------------------------------------------------------

    async def start(self) -> None:
        self.monitor.start()
        if self.cloud:
            await self.cloud.start()

    @property
    def connected(self) -> bool:
        """At least one ring source is up."""
        return self.monitor.connected or (self.cloud is not None and self.cloud.connected)

    @property
    def cloud_connected(self) -> bool:
        return self.cloud is not None and self.cloud.connected

    def add_listener(self, listener: Callable[[DoorEvent], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def add_state_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._state_listeners.append(listener)
        return lambda: self._state_listeners.remove(listener)

    def _notify_state(self) -> None:
        for listener in list(self._state_listeners):
            listener()

    def _dispatch(self, event: DoorEvent) -> None:
        for listener in list(self._listeners):
            listener(event)

    def _on_monitor_event(self, event: DoorEvent) -> None:
        if event.kind == "ring":
            self._hold_ring(event)
        elif event.kind == "ring_station":
            self._station_frames = True
            if held := self._take_held_ring():
                self._ring(dataclasses.replace(held, address=event.address))
            elif self._ring_started is not None and self._ring_station is None:
                # late: the ring event went out without its station, name it now
                self._ring_station = event.address
                self._dispatch(event)
                self._notify()
        elif event.kind == "ring_end":
            self._flush_held_ring()
            self._ring_end(event)
        elif event.kind == "door_open":
            self._door_open(event)
        else:
            self._dispatch(event)

    def _door_open(self, event: DoorEvent) -> None:
        pending = self._take_pending_door()
        if INDOOR_UNIT.match(event.address or ""):
            if pending:
                self._dispatch(pending)
            handle = asyncio.get_running_loop().call_later(DOOR_MERGE, self._flush_pending_door)
            self._pending_door = (event, handle)
            return
        if pending:
            event = dataclasses.replace(event, source=pending.address)
        self._dispatch(event)

    def _hold_ring(self, event: DoorEvent) -> None:
        """Wait for the frame naming the door station (see _flush_held_ring without it)."""
        self._cancel_pending_ring()
        self._unconfirmed = None  # a late cloud INVITE check must not block a real ring
        if self._held_ring:
            return
        handle = asyncio.get_running_loop().call_later(STATION_WAIT, self._flush_held_ring)
        self._held_ring = (event, handle)

    def _take_held_ring(self) -> DoorEvent | None:
        if not self._held_ring:
            return None
        event, handle = self._held_ring
        handle.cancel()
        self._held_ring = None
        return event

    def _flush_held_ring(self) -> None:
        if event := self._take_held_ring():
            if self._station_frames or len(self.stations) > 1:
                # the ring frame always names the same station (21 on a gate installation): not a
                # guess worth reporting, the station frame names it when it comes
                event = dataclasses.replace(event, address=None)
            self._ring(event)

    def _take_pending_door(self) -> DoorEvent | None:
        if not self._pending_door:
            return None
        event, handle = self._pending_door
        handle.cancel()
        self._pending_door = None
        return event

    def _flush_pending_door(self) -> None:
        if event := self._take_pending_door():
            self._dispatch(event)

    def _on_cloud_ring(self, call: RingCall) -> None:
        self._ring_call = call
        if self._early is None and self._ring_started is None:
            # named by the bus frames that follow (seen 2026-12-10: the bus named the elevator 1 s
            # before the cloud INVITE came; clearing it then moved the ring to the main station)
            self._ring_station = None
        if (m := re.match(r"<?sips?:([^@>]+)@", call.caller)) and m.group(1) in TARGET_USERS:
            self.target_user = m.group(1)  # the gateway calls from its own user
        if self._early is None and (self._early_task is None or self._early_task.done()):
            self._early_task = asyncio.create_task(self._start_early(call))
        event = DoorEvent("ring", None, f"cloud INVITE from {call.caller}")
        if not self.monitor.connected:
            self._ring(event)
        elif self._pending_ring is None:
            self._pending_ring = asyncio.create_task(self._ring_after(event, RING_MERGE))

    async def _ring_after(self, event: DoorEvent, delay: float) -> None:
        await asyncio.sleep(delay)
        self._pending_ring = None
        call = self._ring_call
        if self._held_ring is not None:
            # the bus rang and waits for its station frame (seen 2026-12-14: 1.4 s after the ring
            # frame, the INVITE in between): confirmed, the station frame reports the ring
            return
        if self.monitor.alive and call is not None and self._ring_started is None:
            # The bus is up but saw no ring: the INVITE alone is not trusted (its From is not
            # authenticated), no doorbell event, no answer, no video
            _LOGGER.warning("Cloud ring from %s not confirmed by the bus, ignored", call.caller)
            self._unconfirmed = call.call_id
            await self._stop_early(call.call_id)
            self._notify()
            return
        self._ring(event)

    def _cancel_pending_ring(self) -> None:
        if self._pending_ring and self._pending_ring is not asyncio.current_task():
            self._pending_ring.cancel()
        self._pending_ring = None

    def _on_cloud_ring_end(self, call_id: str, reason: str) -> None:
        if self._ring_call and self._ring_call.call_id == call_id:
            self._ring_call = None
            self._notify()  # nothing to answer any more
        if self._answered == call_id:
            self._answered = None
            if self._answered_watchdog and self._answered_watchdog is not asyncio.current_task():
                self._answered_watchdog.cancel()
            self._answered_watchdog = None
            self._answered_ended = asyncio.get_running_loop().time()
            if station := self.early_station:
                self._live_ended[station] = self._answered_ended
            _LOGGER.debug("Answered door call ended (%s)", reason)
        task = asyncio.create_task(self._stop_early(call_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._cancel_pending_ring()
        self._ring_end(DoorEvent("ring_end", None, f"cloud {reason}"))

    def _ring(self, event: DoorEvent) -> None:
        if event.address is not None:
            self._cancel_pending_ring()
        now = asyncio.get_running_loop().time()
        # Safety net: a missed end of ring must not swallow the next ring
        if self._ring_started is not None and now - self._ring_started < RING_TIMEOUT:
            return
        self._ring_started = now
        if event.address is not None:
            self._ring_station = event.address
        self._dispatch(event)
        self._notify()  # the video moves to the camera of that station, ring-only locks open up

    def _ring_end(self, event: DoorEvent) -> None:
        if self._ring_started is None:
            return
        self._ring_started = None
        self._dispatch(event)
        self._notify()

    @property
    def active_station(self) -> str | None:
        """Door station that rings now, or whose doorbell call we answered (once the bus named it)."""
        if self._ring_started is not None or self._answered:
            return self._ring_station
        return None

    @property
    def ringing_station(self) -> str | None:
        """Door station that rings now, not answered (the main one until the bus names it)."""
        if self._ring_started is None or self._answered:
            return None
        return self.early_station

    # -- video while ringing -----------------------------------------------------------------------

    def make_decoder(self) -> JpegDecoder:
        """A new H264 -> JPEG decoder (start/feed/latest/frame_ready/stop)."""
        if self._decoder_factory is not None:
            return self._decoder_factory()
        if not self._ffmpeg:
            raise RuntimeError("No ffmpeg and no decoder factory")
        return JpegDecoder(self._ffmpeg)

    @property
    def early_video(self) -> bool:
        """The door station video of the ringing call is being received (nobody answered)."""
        return self._early is not None

    async def _start_early(self, call: RingCall) -> None:
        if self.cloud is None or not self.cloud.local_ip or self.in_call:
            return
        early = EarlyVideo(self.cloud.local_ip)
        decoder: JpegDecoder | None = None
        try:
            answer = await early.start(call.sdp)
            if answer is None:
                _LOGGER.debug("Ring INVITE has no usable video, no early media")
                return
            decoder = self.make_decoder()
            await decoder.start()
            early.video.add_listener(decoder.feed)
            self._early = (call.call_id, early, decoder)
            if not await self.cloud.send_early_media(call.call_id, answer):
                await self._stop_early(call.call_id)  # the ring ended meanwhile
                return
            _LOGGER.debug("Early media requested for ring %s", call.call_id)
            self._notify()
        except Exception:  # never let the video break the doorbell
            _LOGGER.exception("Could not start the video of the ringing call")
            if self._early and self._early[0] == call.call_id:
                await self._stop_early(call.call_id)
        finally:
            if self._early is None or self._early[1] is not early:
                await early.stop()
                if decoder:
                    await decoder.stop()

    async def _stop_early(self, call_id: str | None = None) -> None:
        if self._early_task and not self._early_task.done() and self._early_task is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._early_task
        if self._early is None or (call_id is not None and self._early[0] != call_id):
            return
        _call_id, early, decoder = self._early
        self._early = None
        await early.stop()
        await decoder.stop()
        await self._save_recording(_call_id)
        if decoder.latest:
            self._set_image(self.early_station, decoder.latest)
        self._ring_station = None
        self._notify()

    @property
    def early_station(self) -> str:
        """Station of the ringing call's video (the main one until the bus names it)."""
        return self._ring_station if self._ring_station in self.stations else self.devaddr

    # -- answer / hang up the ring ---------------------------------------------------------------

    @property
    def answered(self) -> bool:
        """We picked up the doorbell call (cloud)."""
        return self._answered is not None

    @property
    def can_answer(self) -> bool:
        """A doorbell call rings that we may pick up (confirmed by the bus, or the bus is down)."""
        call = self._ring_call
        return (self.cloud is not None and call is not None and call.call_id in self.cloud.ringing
                and call.call_id != self._unconfirmed and self._ring_started is not None)

    @property
    def can_hang_up(self) -> bool:
        """Something to end: the answered call, the ringing one (declined), or our own call."""
        return self.answered or self.can_answer or self.shown_call

    @property
    def call_active(self) -> bool:
        """A call with the door station is up: ours (live view, speaker) or the answered doorbell call.

        The periodic image refresh is left out: it is not something the user did or can act on.
        """
        return self.shown_call or self.answered

    @property
    def shown_call(self) -> bool:
        # not while it only lingers after its last user (live view closed): nothing to hang up
        return self.in_call and not self._quiet_call and self._users > 0

    async def answer(self) -> None:
        """Pick up the ringing doorbell call. The other devices stop ringing."""
        call = self._ring_call
        if self.cloud is None or call is None or call.call_id not in self.cloud.ringing:
            raise SipError("Nothing is ringing")
        if call.call_id == self._unconfirmed:
            raise SipError("Ring not confirmed by the door entry bus")
        if self._early_task and not self._early_task.done():
            await asyncio.gather(self._early_task, return_exceptions=True)
        if self._early is None or self._early[0] != call.call_id:
            await self._start_early(call)  # the video failed to start: try again now
        if self._early is None or self._early[0] != call.call_id:
            raise SipError("No media for the door call")
        if not await self.cloud.answer(call.call_id, self._early[1].answer_sdp()):
            raise SipError("The ring is over")
        self._answered = call.call_id
        self._ring_call = None
        self._early[1].start_silence()  # keeps the call up for the gateway's 60 s
        if self.record_dir:
            packets: list[bytes] = []
            self._early[1].add_audio_listener(packets.append)
            name = time.strftime("door_call_%Y%m%d_%H%M%S.wav")
            self._recording = (call.call_id, packets, self._early[1].audio_pt, name)
        self._cancel_pending_ring()
        self._ring_end(DoorEvent("ring_end", None, "answered by Home Assistant"))
        self._answered_watchdog = asyncio.create_task(self._end_answered_after(call.call_id, MAX_CALL_DURATION))
        _LOGGER.debug("Door call %s answered", call.call_id)
        self._notify()

    async def _save_recording(self, call_id: str) -> None:
        if self._recording is None or self._recording[0] != call_id or not self.record_dir:
            return
        _call_id, packets, audio_pt, name = self._recording
        self._recording = None
        path = Path(self.record_dir) / name

        def write() -> float:
            path.parent.mkdir(parents=True, exist_ok=True)
            return write_wav(str(path), packets, audio_pt, gain_db=RECORD_GAIN_DB)

        try:
            seconds = await asyncio.to_thread(write)
        except Exception:
            _LOGGER.exception("Could not save the recording of the door call")
            return
        self.last_recording = str(path)
        _LOGGER.info("Door call recorded: %s (%.1f s from %d packets)", path, seconds, len(packets))

    async def _end_answered_after(self, call_id: str, delay: float) -> None:
        await asyncio.sleep(delay)
        if self._answered == call_id and self.cloud:
            _LOGGER.debug("Door call reached %.0f s, hanging up", delay)
            await self.cloud.hangup(call_id)

    async def hang_up(self) -> None:
        """End the answered doorbell call, decline the ringing one, or end our own call."""
        if self.cloud and self._answered:
            await self.cloud.hangup(self._answered)
        elif self.cloud and self._ring_call:
            await self.cloud.reject(self._ring_call.call_id)
        else:
            await self.hangup()

    # -- commands --------------------------------------------------------------------------------

    def _target_users(self) -> list[str]:
        return [self.target_user, *(u for u in TARGET_USERS if u != self.target_user)]

    async def _open(self, user: str, via_cloud: bool = False) -> tuple[SipConnection, bool]:
        """Connection to the gateway: direct, or through the cloud proxy when the gateway cannot be
        reached (the gateway itself is online, but not from here). Returns (connection, via cloud).

        While the bus connection is down the cloud is tried first, without waiting for the gateway.
        """
        if self.cloud is None:
            return await self._open_local(user), False
        local_error: BaseException | None = None
        bus_down = not self.monitor.connected
        if not via_cloud and not bus_down:
            try:
                return await self._open_local(user), False
            except (OSError, TimeoutError, ssl.SSLError, SipError) as err:
                _LOGGER.debug("Gateway %s not reachable (%r), going through the cloud", self.host, err)
                local_error = err
        elif bus_down and not via_cloud:
            _LOGGER.debug("Bus connection down, going through the cloud")
        try:
            return await self.cloud.open_connection(user), True
        except (OSError, TimeoutError, ssl.SSLError, SipError) as err:
            _LOGGER.debug("Cloud connection failed: %r", err)
            if local_error is not None:
                raise local_error from err
            if via_cloud:
                raise
        return await self._open_local(user), False  # the bus is down, the cloud too: last try

    async def _open_local(self, user: str) -> SipConnection:
        return await asyncio.wait_for(open_connection(
            self.host, self.gateway_id, self.sip_account, self._ssl, user, timeout=LOCAL_TIMEOUT,
        ), LOCAL_TIMEOUT)

    async def _send_frames(self, frames: list[str]) -> None:
        via_cloud = False
        for user in self._target_users():
            conn, via_cloud = await self._open(user, via_cloud)
            try:
                for i, frame in enumerate(frames):
                    if i:
                        await asyncio.sleep(0.1)
                    await conn.message(frame)
            except SipNotFound:
                # 404 comes on the first MESSAGE, before anything was executed: safe to resend
                _LOGGER.debug("Gateway does not know sip:%s, trying the next user", user)
                continue
            finally:
                await conn.close()
            self.target_user = user
            if via_cloud:
                _LOGGER.debug("Sent %s through the cloud", frames)
            return
        raise SipError("The gateway refused every target user (404)")

    async def open_door(self, where: str) -> None:
        await self._send_frames([f"*8*19*{where}##", f"*8*20*{where}##"])

    async def stair_light(self, where: str) -> None:
        await self._send_frames([f"*8*21*{where}##", f"*8*22*{where}##"])

    async def test_sip(self) -> None:
        conn = await open_connection(self.host, self.gateway_id, self.sip_account, self._ssl)
        await conn.close()

    # -- shared call -----------------------------------------------------------------------------

    @property
    def in_call(self) -> bool:
        return self._call is not None and not self._call.ended.is_set()

    def add_call_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._call_listeners.append(listener)
        return lambda: self._call_listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._call_listeners):
            listener()

    @property
    def call_station(self) -> str | None:
        """Station of our own call, if one is up."""
        return self._call.devaddr if self.shown_call else None

    @contextlib.asynccontextmanager
    async def session(self, station: str | None = None, quiet: bool = False) -> AsyncIterator[DoorCall]:
        """Use the call to the door station (the main one by default), starting it if needed.

        An idle call to another station (lingering), or a quiet one (image refresh) when this one is
        not quiet, is ended first. Raises :class:`~.sip.SipBusy` while the door station is ringing or
        while someone uses the call to another station.
        """
        station = station or self.devaddr
        async with self._lock:
            if self._linger:
                self._linger.cancel()
                self._linger = None
            if self.in_call and self._call.devaddr != station:
                if self._users and not (self._quiet_call and not quiet):  # an image refresh gives way
                    raise SipBusy(f"In use by door station {self._call.devaddr}")
                await self._end_call_locked()
            if not self.in_call:
                self._quiet_call = quiet
                await self._start_call(station)
            elif self._quiet_call and not quiet:  # someone opens the live view during a refresh
                self._quiet_call = False
                self._notify()
            self._users += 1
            call = self._call
            if self._users == 1:
                self._notify()  # shown again (a lingering call taken up)
        try:
            yield call
        finally:
            self._users -= 1
            if self._users == 0 and not call.ended.is_set():
                self._linger = asyncio.create_task(self._hangup_after(CALL_LINGER, call))
                self._notify()

    async def _start_call(self, station: str) -> None:
        users = self._target_users()
        via_cloud = False
        for user in users:
            conn, via_cloud = await self._open(user, via_cloud)
            call = DoorCall(conn, station)
            try:
                await call.start()
            except SipNotFound:
                await conn.close()
                if user == users[-1]:
                    raise
                _LOGGER.debug("Gateway does not know sip:%s, trying the next user", user)
                continue
            except BaseException:
                await conn.close()
                raise
            self.target_user = user
            break
        decoder = self.make_decoder()
        await decoder.start()
        call.add_video_listener(decoder.feed)
        self._conn, self._call, self._decoder = conn, call, decoder
        self._watchdog = asyncio.create_task(self._watch(call, decoder, conn))
        _LOGGER.debug("Call to door station %s established%s", station, " through the cloud" if via_cloud else "")
        self._notify()

    async def _watch(self, call: DoorCall, decoder: JpegDecoder, conn: SipConnection) -> None:
        try:
            # The first keyframe can be lost while the decoder starts: ask once more
            await asyncio.sleep(1)
            if decoder.latest is None:
                await call.request_keyframe()
            await asyncio.wait_for(call.ended.wait(), MAX_CALL_DURATION)
        except TimeoutError:
            _LOGGER.debug("Call reached %.0f s, hanging up", MAX_CALL_DURATION)
        except asyncio.CancelledError:
            pass
        finally:
            await self._end_call(call, decoder, conn)

    async def _end_call(self, call: DoorCall, decoder: JpegDecoder, conn: SipConnection) -> None:
        await call.hangup()
        await decoder.stop()
        await conn.close()
        if decoder.latest:
            self._set_image(call.devaddr, decoder.latest)
        if self._call is call:
            if not self._quiet_call and self._users:
                self._live_ended[call.devaddr] = asyncio.get_running_loop().time()
            self._call = self._decoder = self._conn = None
            self._quiet_call = False
        self._notify()

    async def _hangup_after(self, delay: float, call: DoorCall) -> None:
        """Ends ``call`` if it is still up and unused by then (not a call that took over the line)."""
        await asyncio.sleep(delay)
        async with self._lock:
            if self._call is call and not self._users:
                await self._end_call_locked()

    async def hangup(self) -> None:
        async with self._lock:
            await self._end_call_locked()

    async def _hangup_refresh(self) -> None:
        """End the image refresh's call, decided under the lock: a live view may have just taken the
        line over (seen 23-12-2026: the refresh hung up the live view's fresh call)."""
        async with self._lock:
            if self.in_call and self._quiet_call and not self._users:
                await self._end_call_locked()

    async def _end_call_locked(self) -> None:
        watchdog, self._watchdog = self._watchdog, None
        if self._linger and self._linger is not asyncio.current_task():
            self._linger.cancel()
        self._linger = None
        if watchdog:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        # a watchdog cancelled before it ran never reaches its cleanup
        if self._call is not None and self._decoder is not None and self._conn is not None:
            await self._end_call(self._call, self._decoder, self._conn)

    # -- video -----------------------------------------------------------------------------------

    @property
    def video_active(self) -> bool:
        """Live video is coming in: our own call, or the ringing call (early media)."""
        return self.in_call or self.early_video

    def station_video_active(self, station: str) -> bool:
        """Live video of that station (not our quiet image refresh call; the ringing call's always)."""
        if self._decoder and self.in_call and station == self._call.devaddr:
            return not self._quiet_call
        return self._early is not None and station == self.early_station

    def _live_decoder(self, station: str | None = None) -> JpegDecoder | None:
        """Decoder of the live video (of ``station``, or of any station when None)."""
        if self._decoder and self.in_call and station in (None, self._call.devaddr):
            return self._decoder
        if self._early and station in (None, self.early_station):
            return self._early[2]
        return None

    def _set_image(self, station: str, image: bytes) -> None:
        self.last_image = self.images[station] = image
        for listener in list(self._image_listeners):
            listener(station, image)

    def add_image_listener(self, listener: Callable[[str, bytes], None]) -> Callable[[], None]:
        """Called with (station, JPEG) when a call ends with a new image of that station."""
        self._image_listeners.append(listener)
        return lambda: self._image_listeners.remove(listener)

    @property
    def busy(self) -> bool:
        """It rings, or a call is up: not the time to call a door station for an image."""
        return (self._ring_started is not None or self._ring_call is not None or self.in_call or self.answered
                or self.early_video)

    async def refresh_images(self, stations: list[str] | None = None) -> list[str]:
        """New image of every door station (or of ``stations``), one after the other. Skipped while
        it rings or talks. Returns the stations still without a new image."""
        todo = list(self.stations if stations is None else stations)
        missing: list[str] = []
        while todo:
            if self.busy:
                _LOGGER.debug("Image refresh skipped: busy")
                return missing + todo
            station = todo.pop(0)
            try:
                image = await self.snapshot(station=station, quiet=True)
            except (SipError, ssl.SSLError, OSError, TimeoutError) as err:
                _LOGGER.debug("Image refresh of door station %s failed: %r", station, err)
                image = None
            await self._hangup_refresh()  # nobody started watching meanwhile: do not let the call linger
            if image is None:
                missing.append(station)
        return missing

    def current_image(self, station: str | None = None) -> bytes | None:
        decoder = self._live_decoder(station)
        if decoder and decoder.latest:
            return decoder.latest
        return self.last_image if station is None else self.images.get(station)

    async def next_image(self, timeout: float = 10, station: str | None = None) -> bytes | None:
        """Wait for a new frame of the live video, None once it is over."""
        decoder = self._live_decoder(station)
        if not decoder:
            return None

        def live() -> bool:
            return self._live_decoder(station) is decoder

        previous = decoder.latest
        async with decoder.frame_ready:
            try:
                await asyncio.wait_for(
                    decoder.frame_ready.wait_for(lambda: decoder.latest is not previous or not live()),
                    timeout,
                )
            except TimeoutError:
                return None
        return decoder.latest if live() else None

    @contextlib.asynccontextmanager
    async def live(self, station: str | None = None, join_only: bool = False,
                   cooldown: bool = True) -> AsyncIterator[LiveCall]:
        """A door station call for the live view (video, sound, and the user's microphone).

        The ringing / answered doorbell call if it is this station's, else our own call (which
        turns the station camera on). ``LiveCall.ended`` is set when that call ends. With
        ``join_only``, :class:`~.sip.SipBusy` instead of calling the station. ``cooldown=False``: call
        even right after this station's last call ended (a viewer calling again on purpose).
        """
        station = station or self.devaddr
        if self._early and self.early_station == station:
            early = self._early[1]
            yield LiveCall(early.audio_pt, early.ended, early.video.add_listener, early.add_audio_listener,
                           lambda frames: self._talk_doorbell(early, frames))
            return
        if join_only and not (self.in_call and self._call.devaddr == station and not self._quiet_call):
            raise SipBusy(f"No live view of door station {station} to join")
        ended = self._live_ended.get(station)
        if cooldown and ended is not None and asyncio.get_running_loop().time() - ended < LIVE_COOLDOWN:
            raise SipBusy(f"The call of door station {station} just ended")
        async with self.session(station) as call:
            yield LiveCall(call.audio_pt, call.ended, call.add_video_listener, call.add_audio_listener,
                           lambda frames: self._talk_call(call, frames))

    async def _talk_doorbell(self, early: EarlyVideo, frames: AsyncIterator[bytes]) -> None:
        if not self._answered or not self._early or self._early[1] is not early:
            raise SipError("Answer the doorbell to talk to the visitor")
        await self._send_speech(early.send_audio, frames)

    async def _talk_call(self, call: DoorCall, frames: AsyncIterator[bytes]) -> None:
        await self._send_speech(call.send_audio, frames)

    @staticmethod
    async def _send_speech(send: Callable, frames: AsyncIterator[bytes]) -> None:
        encoder = SpeexEncoder()
        try:
            await send(frames, encoder.encode)
        finally:
            encoder.close()

    async def snapshot(self, timeout: float = 15, station: str | None = None, quiet: bool = False) -> bytes | None:
        """Fresh image: the ringing call's video if any, else calls the door station (``quiet``: see session)."""
        if self.early_video and station in (None, self.early_station):
            return self.current_image() if self._early[2].latest else await self.next_image(timeout)
        station = station or self.devaddr
        async with self.session(station, quiet):
            if self._decoder and self._decoder.latest:
                return self._decoder.latest
            return await self.next_image(timeout, station)

    # -- audio -----------------------------------------------------------------------------------

    async def talk(self, source: str, encoder_factory: Callable[[], object], gain_db: float = 18) -> float:
        """Play an ffmpeg-readable source on the door station speaker. Returns seconds sent.

        In the answered doorbell call if there is one, else in our own call to the door station.
        """
        ended = self._answered_ended
        if not self._answered and ended is not None and asyncio.get_running_loop().time() - ended < ANSWERED_GRACE:
            raise SipError("The door call is over")
        if self._answered and self._early:
            encoder = encoder_factory()
            try:
                sent = await self._early[1].send_audio(PcmSource(self._ffmpeg, source, gain_db).frames(),
                                                       encoder.encode)
            finally:
                encoder.close()
            return sent * 0.02
        fresh = not self.in_call
        async with self.session() as call:
            if fresh:
                await asyncio.sleep(TALK_DELAY)
            encoder = encoder_factory()
            try:
                sent = await call.send_audio(PcmSource(self._ffmpeg, source, gain_db).frames(), encoder.encode)
            finally:
                encoder.close()
        return sent * 0.02

    async def close(self) -> None:
        if self._answered_watchdog:
            self._answered_watchdog.cancel()
        if self.cloud and self._answered:
            with contextlib.suppress(Exception):
                await self.cloud.hangup(self._answered)
        self._cancel_pending_ring()
        if self._early_task:
            self._early_task.cancel()
        await self._stop_early()
        self._take_pending_door()
        self._take_held_ring()
        await self.monitor.stop()
        if self.cloud:
            await self.cloud.stop()
        await self.hangup()
