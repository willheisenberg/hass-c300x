"""Setup, entities and monitor events."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from homeassistant.components.camera import async_get_image
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.doorentry.cloud import RingCall
from custom_components.doorentry.const import CONF_NAMES, DOMAIN
from custom_components.doorentry.openwebnet import AuthError, DoorEvent, parse_frame
from custom_components.doorentry.sip import SipBusy, SipError, SipMessage, SipNotFound

from .conftest import GATEWAY_ID, entry_data, make_cert


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity(hass: HomeAssistant, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{GATEWAY_ID}_{key}")
    assert entity_id, key
    return entity_id



@pytest.fixture(autouse=True)
def _short_station_wait(monkeypatch) -> None:
    """A bus ring without the station frame fires after STATION_WAIT: keep the tests fast."""
    monkeypatch.setattr("custom_components.doorentry.gateway.STATION_WAIT", 0.01)


async def test_setup_and_ring(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    for platform, key in [
        ("binary_sensor", "ringing"), ("binary_sensor", "call"), ("button", "lock_20"),
        ("button", "refresh_image"), ("camera", "camera"), ("event", "doorbell"),
        ("event", "door_opened"), ("media_player", "speaker"),
    ]:
        _entity(hass, platform, key)
    ringing = _entity(hass, "binary_sensor", "ringing")
    doorbell = _entity(hass, "event", "doorbell")

    monitor = config_entry.runtime_data.monitor
    assert hass.states.get(ringing).state == STATE_UNAVAILABLE
    monitor._set_connected(True)
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_OFF
    assert hass.states.get(doorbell).state == STATE_UNKNOWN

    # the ring frame always names station 21, the next frame names the one that rings
    for listener in list(monitor._listeners):
        listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_OFF  # waiting for the station frame
    for listener in list(monitor._listeners):
        listener(DoorEvent("ring_station", "22", "*8*9#1#4*22##"))
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_ON
    state = hass.states.get(doorbell)
    assert state.attributes["event_type"] == "ring"
    assert state.attributes["address"] == "22"

    for listener in list(monitor._listeners):
        listener(DoorEvent("ring_end", None, "*8*3#1#4*420##"))
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_OFF

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


async def test_gateway_unreachable(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    mock_gateway.side_effect = OSError("unreachable")
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_wrong_open_password(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    mock_gateway.side_effect = AuthError("NACK")
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_certificate_expired(hass: HomeAssistant, mock_gateway) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*make_cert(-1)))
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    mock_gateway.assert_not_called()


async def test_buttons_and_camera(hass: HomeAssistant, certificate, mock_gateway) -> None:
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                                   options={"locks": "20, 21", "stair_light": "20"})
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data

    with patch.object(gateway, "open_door", AsyncMock()) as open_door:
        await hass.services.async_call(
            "button", "press", {"entity_id": _entity(hass, "button", "lock_21")}, blocking=True
        )
    open_door.assert_awaited_once_with("21")
    _entity(hass, "button", "stair_light_20")

    # the still image never calls the door station: last image of the last call
    gateway.images["20"] = b"\xff\xd8jpeg\xff\xd9"
    image = await async_get_image(hass, _entity(hass, "camera", "camera"))
    assert image.content == gateway.images["20"]

    with patch.object(gateway, "snapshot", AsyncMock(side_effect=SipBusy("486"))), \
            pytest.raises(HomeAssistantError, match="busy"):
        await hass.services.async_call(
            "button", "press", {"entity_id": _entity(hass, "button", "refresh_image")}, blocking=True
        )


async def test_speaker(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    speaker = _entity(hass, "media_player", "speaker")
    with (
        patch.object(gateway, "talk", AsyncMock(return_value=2.0)) as talk,
    ):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": speaker, "media_content_type": "music", "media_content_id": "http://example.com/a.mp3",
        }, blocking=True)
    assert talk.await_args.args[0] == "http://example.com/a.mp3"
    assert talk.await_args.args[2] == 18
    assert hass.states.get(speaker).state == MediaPlayerState.IDLE


async def test_cloud_ring_without_monitor(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    """The doorbell fires from the cloud INVITE even when the OpenWebNet monitor is down."""
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    ringing = _entity(hass, "binary_sensor", "ringing")
    doorbell = _entity(hass, "event", "doorbell")
    cloud = _entity(hass, "binary_sensor", "cloud")
    assert hass.states.get(cloud).state == STATE_OFF
    assert hass.states.get(ringing).state == STATE_UNAVAILABLE

    gateway.cloud._set_state(True)
    await hass.async_block_till_done()
    assert hass.states.get(cloud).state == STATE_ON
    assert hass.states.get(ringing).state == STATE_OFF

    call = RingCall("ring-1", "sip:MHT@1234567.bs.iotleg.com", SipMessage("INVITE x SIP/2.0"), "t")
    gateway.cloud._on_ring(call)
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_ON
    assert hass.states.get(doorbell).attributes["event_type"] == "ring"

    gateway.cloud._on_ring_end("ring-1", "cancelled")
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == STATE_OFF
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ring_from_both_sources_fires_once(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway.monitor._set_connected(True)
    gateway.cloud._set_state(True)
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)

    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
    gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t"))
    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent("ring_end", None, "*8*3#1#4*4137##"))
    gateway.cloud._on_ring_end("ring-1", "cancelled")
    await hass.async_block_till_done()
    assert [e.kind for e in fired] == ["ring", "ring_end"]
    assert fired[0].address == "21"  # the monitor knows the door station address
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cloud_ring_waits_for_bus_address(
    hass: HomeAssistant, config_entry, mock_gateway, monkeypatch
) -> None:
    """The cloud INVITE comes ~50-80 ms before the bus frame: one ring, with the door station address."""
    monkeypatch.setattr("custom_components.doorentry.gateway.RING_MERGE", 0.05)
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway.monitor._set_connected(True)
    gateway.cloud._set_state(True)
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)

    gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t"))
    assert fired == []
    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
        listener(DoorEvent("ring_station", "212", "*8*9#1#4*212##"))
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()
    assert [(e.kind, e.address) for e in fired] == [("ring", "212")]
    assert gateway.target_user == "MHT"  # learnt from the caller of the ring INVITE
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cloud_ring_fires_without_bus_frame(hass: HomeAssistant, config_entry, mock_gateway, monkeypatch) -> None:
    """Connected but nothing heard yet (or stale): the bus cannot confirm, the cloud ring counts."""
    monkeypatch.setattr("custom_components.doorentry.gateway.RING_MERGE", 0.05)
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway.monitor._set_connected(True)
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)

    gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t"))
    await asyncio.sleep(0.1)
    assert [(e.kind, e.address) for e in fired] == [("ring", None)]
    gateway.cloud._on_ring_end("ring-1", "cancelled")
    assert [e.kind for e in fired] == ["ring", "ring_end"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cancel_before_merge_window_fires_nothing(
    hass: HomeAssistant, config_entry, mock_gateway, monkeypatch
) -> None:
    monkeypatch.setattr("custom_components.doorentry.gateway.RING_MERGE", 0.05)
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway.monitor._set_connected(True)
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)
    gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t"))
    gateway.cloud._on_ring_end("ring-1", "cancelled")
    await asyncio.sleep(0.1)
    assert fired == []
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_doorbell_station_name(hass: HomeAssistant, certificate, mock_gateway) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                            options={CONF_NAMES: "210 = Haustür, 21=Tor 1"})
    await _setup(hass, entry)
    doorbell = _entity(hass, "event", "doorbell")
    gateway = entry.runtime_data
    gateway.monitor._set_connected(True)
    for address in ("210", "99"):
        for listener in list(gateway.monitor._listeners):
            listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
            listener(DoorEvent("ring_station", address, f"*8*9#1#4*{address}##"))
        await hass.async_block_till_done()
        state = hass.states.get(doorbell)
        assert state.attributes["address"] == address
        assert state.attributes["name"] == ("Haustür" if address == "210" else None)
        for listener in list(gateway.monitor._listeners):
            listener(DoorEvent("ring_end", None, "*8*3#1#4*4137##"))
    assert await hass.config_entries.async_unload(entry.entry_id)


def _bus(gateway, kind: str, address: str | None) -> None:
    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent(kind, address, f"*8*19*{address}##"))


async def test_door_opened_merges_indoor_unit_frame(
    hass: HomeAssistant, certificate, mock_gateway, monkeypatch
) -> None:
    """Seen live: an indoor unit opening a lock sends *8*19*4129## then *8*19*21## → one event."""
    monkeypatch.setattr("custom_components.doorentry.gateway.DOOR_MERGE", 0.05)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                            options={CONF_NAMES: "21=Haustür, 231=Tor 2"})
    await _setup(hass, entry)
    gateway = entry.runtime_data
    gateway.monitor._set_connected(True)
    door = _entity(hass, "event", "door_opened")
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)

    _bus(gateway, "door_open", "4129")
    _bus(gateway, "door_open", "21")
    await hass.async_block_till_done()
    state = hass.states.get(door)
    assert (state.attributes["address"], state.attributes["name"], state.attributes["source"]) == (
        "21", "Haustür", "4129")

    _bus(gateway, "door_open", "231")  # opened from an app: no indoor unit frame
    await hass.async_block_till_done()
    state = hass.states.get(door)
    assert (state.attributes["address"], state.attributes["name"], state.attributes["source"]) == (
        "231", "Tor 2", None)

    _bus(gateway, "door_open", "4124")  # alone: fired after the merge window, as is
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()
    _bus(gateway, "door_open", "4")  # seen live: opened from the app after a ring
    _bus(gateway, "door_open", "212")
    await hass.async_block_till_done()
    assert [(e.address, e.source) for e in fired] == [
        ("21", "4129"), ("231", None), ("4124", None), ("212", "4")]
    assert await hass.config_entries.async_unload(entry.entry_id)


class _FakeEarly:
    instances: list[_FakeEarly] = []

    def __init__(self, local_ip: str) -> None:
        self.local_ip = local_ip
        self.offer: str | None = None
        self.stopped = False
        self.video = type("V", (), {"add_listener": lambda _self, cb: None})()
        _FakeEarly.instances.append(self)

    async def start(self, offer: str) -> str:
        self.offer = offer
        return "v=0\r\nanswer\r\n"

    async def stop(self) -> None:
        self.stopped = True

    def answer_sdp(self) -> str:
        return "v=0\r\nsendrecv\r\n"

    async def send_audio(self, frames, encode) -> int:
        self.spoken = [encode(f) async for f in frames]
        return len(self.spoken)

    audio_pt = 96

    def add_audio_listener(self, listener):
        self.audio_listener = listener
        return lambda: None


class _FakeDecoder:
    def __init__(self, ffmpeg: str) -> None:
        self.latest: bytes | None = None
        self.frame_ready = asyncio.Condition()

    async def start(self) -> None:
        pass

    def feed(self, nal: bytes) -> None:
        pass

    async def stop(self) -> None:
        pass


async def test_ring_shows_video_without_answering(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    """Cloud ring → 183 with our SDP, the camera streams the visitor; the ring end stops it."""
    _FakeEarly.instances.clear()
    with (
        patch("custom_components.doorentry.gateway.EarlyVideo", _FakeEarly),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
        patch("custom_components.doorentry.cloud.CloudSip.local_ip", new_callable=PropertyMock,
              return_value="192.0.2.5"),
        patch("custom_components.doorentry.cloud.CloudSip.send_early_media", AsyncMock(return_value=True)) as send,
    ):
        await _setup(hass, config_entry)
        gateway = config_entry.runtime_data
        camera = _entity(hass, "camera", "camera")
        call_sensor = _entity(hass, "binary_sensor", "call")
        gateway.cloud._set_state(True)

        call = RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0\r\n\r\nv=0 offer"), "t")
        gateway.cloud._on_ring(call)
        await hass.async_block_till_done()
        early = _FakeEarly.instances[0]
        assert early.local_ip == "192.0.2.5"
        send.assert_awaited_once_with("ring-1", "v=0\r\nanswer\r\n")
        assert gateway.early_video
        assert hass.states.get(camera).state == "streaming"
        assert hass.states.get(call_sensor).state == STATE_OFF  # nobody answered

        gateway._early[2].latest = b"jpeg-of-visitor"
        assert gateway.current_image() == b"jpeg-of-visitor"
        assert await gateway.snapshot() == b"jpeg-of-visitor"  # no call to the door station while ringing

        gateway.cloud._on_ring_end("ring-1", "cancelled")
        await hass.async_block_till_done()
        assert early.stopped
        assert not gateway.early_video
        assert hass.states.get(camera).state == "idle"
        assert gateway.current_image() == b"jpeg-of-visitor"  # kept as the last image
        assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ring_end_before_183_stops_video(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    _FakeEarly.instances.clear()
    with (
        patch("custom_components.doorentry.gateway.EarlyVideo", _FakeEarly),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
        patch("custom_components.doorentry.cloud.CloudSip.local_ip", new_callable=PropertyMock,
              return_value="192.0.2.5"),
        patch("custom_components.doorentry.cloud.CloudSip.send_early_media", AsyncMock(return_value=False)),
    ):
        await _setup(hass, config_entry)
        gateway = config_entry.runtime_data
        gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t"))
        await hass.async_block_till_done()
        assert _FakeEarly.instances[0].stopped
        assert not gateway.early_video
        assert await hass.config_entries.async_unload(config_entry.entry_id)


class _FakePcm:
    def __init__(self, ffmpeg, source, gain_db) -> None:
        self.source = source

    async def frames(self):
        for _ in range(2):
            yield b"pcm"


async def test_answer_talk_and_hang_up(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    _FakeEarly.instances.clear()
    with (
        patch("custom_components.doorentry.gateway.EarlyVideo", _FakeEarly),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
        patch("custom_components.doorentry.gateway.PcmSource", _FakePcm),
        patch("custom_components.doorentry.cloud.CloudSip.local_ip", new_callable=PropertyMock,
              return_value="192.0.2.5"),
        patch("custom_components.doorentry.cloud.CloudSip.send_early_media", AsyncMock(return_value=True)),
        patch("custom_components.doorentry.cloud.CloudSip.answer", AsyncMock(return_value=True)) as answer,
        patch("custom_components.doorentry.cloud.CloudSip.hangup", AsyncMock(return_value=True)) as hangup,
    ):
        await _setup(hass, config_entry)
        gateway = config_entry.runtime_data
        gateway.cloud._set_state(True)
        ringing = _entity(hass, "binary_sensor", "ringing")
        call_sensor = _entity(hass, "binary_sensor", "call")
        answer_button = _entity(hass, "button", "answer")
        hang_up_button = _entity(hass, "button", "hang_up")

        with pytest.raises(HomeAssistantError):  # nothing rings
            await hass.services.async_call("button", "press", {"entity_id": answer_button}, blocking=True)

        gateway.cloud.ringing["ring-1"] = call = RingCall(
            "ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0\r\n\r\nv=0 offer"), "t")
        gateway.cloud._on_ring(call)
        await hass.async_block_till_done()
        assert hass.states.get(ringing).state == STATE_ON

        await hass.services.async_call("button", "press", {"entity_id": answer_button}, blocking=True)
        answer.assert_awaited_once_with("ring-1", "v=0\r\nsendrecv\r\n")
        await hass.async_block_till_done()
        assert hass.states.get(ringing).state == STATE_OFF
        assert hass.states.get(call_sensor).state == STATE_ON
        assert gateway.early_video  # the video keeps coming

        assert await gateway.talk("tts.mp3", lambda: type("E", (), {"encode": lambda _s, p: b"spx:" + p,
                                                                     "close": lambda _s: None})()) == 0.04
        assert _FakeEarly.instances[0].spoken == [b"spx:pcm", b"spx:pcm"]

        await hass.services.async_call("button", "press", {"entity_id": hang_up_button}, blocking=True)
        hangup.assert_awaited_once_with("ring-1")
        gateway.cloud._on_ring_end("ring-1", "hangup")  # what CloudSip.hangup reports
        await hass.async_block_till_done()
        assert hass.states.get(call_sensor).state == STATE_OFF
        assert _FakeEarly.instances[0].stopped
        assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_hang_up_while_ringing_rejects(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    with patch("custom_components.doorentry.cloud.CloudSip.reject", AsyncMock(return_value=True)) as reject:
        await _setup(hass, config_entry)
        gateway = config_entry.runtime_data
        gateway.cloud.ringing["ring-1"] = call = RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t")
        gateway.cloud._on_ring(call)
        await hass.async_block_till_done()
        await gateway.hang_up()
        reject.assert_awaited_once_with("ring-1")
        assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_missing_sip_password_asks_to_sign_in(hass: HomeAssistant, certificate, mock_gateway) -> None:
    """Entries created before the cloud SIP support have no SipPassword: re-authentication fetches it."""
    data = entry_data(*certificate)
    del data["sip_password"]
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, title="Maison", data=data)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_answered_call_is_recorded_when_enabled(
    hass: HomeAssistant, config_entry, mock_gateway, tmp_path
) -> None:
    _FakeEarly.instances.clear()
    written: list[tuple[str, list[bytes], int]] = []

    def fake_write(path: str, packets: list[bytes], pt: int, gain_db: float = 0) -> float:
        written.append((path, list(packets), pt))
        return 1.0

    with (
        patch("custom_components.doorentry.gateway.EarlyVideo", _FakeEarly),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
        patch("custom_components.doorentry.gateway.write_wav", fake_write),
        patch("custom_components.doorentry.cloud.CloudSip.local_ip", new_callable=PropertyMock,
              return_value="192.0.2.5"),
        patch("custom_components.doorentry.cloud.CloudSip.send_early_media", AsyncMock(return_value=True)),
        patch("custom_components.doorentry.cloud.CloudSip.answer", AsyncMock(return_value=True)),
    ):
        await _setup(hass, config_entry)
        gateway = config_entry.runtime_data
        assert gateway.record_dir is None  # off by default
        gateway.record_dir = str(tmp_path / "rec")
        gateway.cloud.ringing["ring-1"] = call = RingCall(
            "ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0\r\n\r\nv=0 offer"), "t")
        gateway.cloud._on_ring(call)
        await hass.async_block_till_done()
        await gateway.answer()
        _FakeEarly.instances[0].audio_listener(b"rtp-1")
        _FakeEarly.instances[0].audio_listener(b"rtp-2")
        gateway.cloud._on_ring_end("ring-1", "bye")
        await hass.async_block_till_done()
        for _ in range(100):  # saved in a worker thread, from a task HA does not track
            if written and gateway.last_recording:
                break
            await asyncio.sleep(0.01)
        assert len(written) == 1
        path, packets, pt = written[0]
        assert path.startswith(str(tmp_path / "rec" / "door_call_")) and path.endswith(".wav")
        assert (packets, pt) == ([b"rtp-1", b"rtp-2"], 96)
        assert gateway.last_recording == path
        assert await hass.config_entries.async_unload(config_entry.entry_id)


def test_ring_station_frame_only_for_rings() -> None:
    """*8*9#1#4*<station>## names the ringing station; mode 5 is our own camera call."""
    assert parse_frame("*8*9#1#4*212##") == DoorEvent("ring_station", "212", "*8*9#1#4*212##")
    assert parse_frame("*8*9#5#4*212##") is None
    assert parse_frame("*8*1#5#4#21*137##") is None


async def test_gateway_user_switches_on_404(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    """Firmware 3.2.5 knows the gateway as sip:MHT@, not sip:c300x@ (404): try the other one."""
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    assert gateway.target_user == "c300x"
    tried: list[str] = []

    async def fake_send(host, gw, account, ctx, frames, user):
        tried.append(user)
        if user == "c300x":
            raise SipNotFound("MESSAGE refused: SIP/2.0 404 Not Found")

    with patch("custom_components.doorentry.gateway.send_frames", fake_send):
        await gateway.stair_light("37")
        assert tried == ["c300x", "MHT"]
        assert gateway.target_user == "MHT"
        await gateway.stair_light("37")
        assert tried == ["c300x", "MHT", "MHT"]  # remembered

    async def always_404(*args):
        raise SipNotFound("404")

    with patch("custom_components.doorentry.gateway.send_frames", always_404), pytest.raises(SipError):
        await gateway.stair_light("37")
    assert await hass.config_entries.async_unload(config_entry.entry_id)


class _FakeCall:
    started: list[str] = []

    def __init__(self, conn, devaddr: str) -> None:
        self.devaddr = devaddr
        self.ended = asyncio.Event()

    async def start(self) -> None:
        _FakeCall.started.append(self.devaddr)

    def add_video_listener(self, cb) -> None:
        pass

    async def request_keyframe(self) -> None:
        pass

    async def hangup(self) -> None:
        self.ended.set()


async def test_one_camera_per_station(hass: HomeAssistant, certificate, mock_gateway) -> None:
    """Option "door stations" 210, 21, 22: three cameras named after the stations, one call at a time."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                            options={"devaddr": "210, 21, 22", CONF_NAMES: "210=Haustür, 21=Tor 1"})
    _FakeCall.started.clear()
    conn = AsyncMock()
    with (
        patch("custom_components.doorentry.gateway.open_connection", AsyncMock(return_value=conn)),
        patch("custom_components.doorentry.gateway.DoorCall", _FakeCall),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
    ):
        await _setup(hass, entry)
        gateway = entry.runtime_data
        assert gateway.stations == ["210", "21", "22"]
        main = _entity(hass, "camera", "camera")  # same entity as with a single station
        gate1 = _entity(hass, "camera", "camera_21")
        gate2 = _entity(hass, "camera", "camera_22")
        assert hass.states.get(main).attributes["friendly_name"].endswith("Haustür")
        assert hass.states.get(gate1).attributes["friendly_name"].endswith("Tor 1")
        assert hass.states.get(gate2).attributes["friendly_name"].endswith("Station 22")
        assert hass.states.get(gate1).attributes["address"] == "21"

        gateway.images.update({"210": b"img-210", "21": b"img-21"})
        assert (await async_get_image(hass, gate1)).content == b"img-21"
        assert (await async_get_image(hass, main)).content == b"img-210"

        async with gateway.session("21"):
            assert gateway.call_station == "21"
            assert gateway.station_video_active("21") and not gateway.station_video_active("210")
            with pytest.raises(SipBusy):  # someone watches Tor 1
                async with gateway.session("22"):
                    pass
        async with gateway.session("22"):  # the idle call to Tor 1 is ended first
            assert gateway.call_station == "22"
        assert _FakeCall.started == ["21", "22"]
        await gateway.hangup()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ring_video_goes_to_the_ringing_station(hass: HomeAssistant, certificate, mock_gateway) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                            options={"devaddr": "210, 212"})
    _FakeEarly.instances.clear()
    with (
        patch("custom_components.doorentry.gateway.EarlyVideo", _FakeEarly),
        patch("custom_components.doorentry.gateway.JpegDecoder", _FakeDecoder),
        patch("custom_components.doorentry.cloud.CloudSip.local_ip", new_callable=PropertyMock,
              return_value="192.0.2.5"),
        patch("custom_components.doorentry.cloud.CloudSip.send_early_media", AsyncMock(return_value=True)),
    ):
        await _setup(hass, entry)
        gateway = entry.runtime_data
        gateway.monitor._set_connected(True)
        gateway.cloud._set_state(True)
        gateway.cloud._on_ring(RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0\r\n\r\nv=0"), "t"))
        await hass.async_block_till_done()
        assert gateway.early_station == "210"  # not named yet: main camera
        for listener in list(gateway.monitor._listeners):
            listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
            listener(DoorEvent("ring_station", "212", "*8*9#1#4*212##"))
        await hass.async_block_till_done()
        assert gateway.early_station == "212"
        assert hass.states.get(_entity(hass, "camera", "camera_212")).state == "streaming"
        assert hass.states.get(_entity(hass, "camera", "camera")).state == "idle"
        gateway._early[2].latest = b"visitor"
        gateway.cloud._on_ring_end("ring-1", "cancelled")
        await hass.async_block_till_done()
        assert gateway.images == {"212": b"visitor"}
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ring_lock_only_while_its_station_rings(hass: HomeAssistant, certificate, mock_gateway) -> None:
    """The pedestrian door of a gate opens only after a ring there: its button is greyed out otherwise."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, data=entry_data(*certificate),
                            options={"locks": "230", "ring_locks": "21, 22"})
    await _setup(hass, entry)
    gateway = entry.runtime_data
    gateway.monitor._set_connected(True)
    door1, door2 = _entity(hass, "button", "lock_21"), _entity(hass, "button", "lock_22")
    gate1 = _entity(hass, "button", "lock_230")
    await hass.async_block_till_done()
    assert hass.states.get(door1).state == STATE_UNAVAILABLE
    assert hass.states.get(door2).state == STATE_UNAVAILABLE
    assert hass.states.get(gate1).state != STATE_UNAVAILABLE  # the whole gate opens any time

    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent("ring", "21", "*8*1#1#4#21*137##"))
        listener(DoorEvent("ring_station", "21", "*8*9#1#4*21##"))
    await hass.async_block_till_done()
    assert hass.states.get(door1).state != STATE_UNAVAILABLE
    assert hass.states.get(door2).state == STATE_UNAVAILABLE
    with patch.object(gateway, "open_door", AsyncMock()) as open_door:
        await hass.services.async_call("button", "press", {"entity_id": door1}, blocking=True)
    open_door.assert_awaited_once_with("21")

    for listener in list(gateway.monitor._listeners):
        listener(DoorEvent("ring_end", None, "*8*3#1#4*4137##"))
    await hass.async_block_till_done()
    assert hass.states.get(door1).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unconfirmed_cloud_ring_is_ignored(hass: HomeAssistant, config_entry, mock_gateway, monkeypatch) -> None:
    """The bus works but saw no ring: the INVITE alone (spoofable From) fires nothing and cannot be answered."""
    monkeypatch.setattr("custom_components.doorentry.gateway.RING_MERGE", 0.05)
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway.monitor._set_connected(True)
    gateway.monitor.last_frame = time.monotonic()
    assert gateway.monitor.alive
    fired: list[DoorEvent] = []
    gateway.add_listener(fired.append)
    call = RingCall("ring-1", "sip:MHT@x", SipMessage("INVITE x SIP/2.0"), "t")
    gateway.cloud.ringing["ring-1"] = call
    gateway.cloud._on_ring(call)
    await asyncio.sleep(0.1)
    assert fired == []
    with pytest.raises(SipError, match="not confirmed"):
        await gateway.answer()

    gateway.monitor.last_frame = time.monotonic() - 3600  # silent for an hour: not trusted
    assert not gateway.monitor.alive
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_message_after_the_answered_call_is_refused(hass: HomeAssistant, config_entry, mock_gateway) -> None:
    """The visitor hung up: a late TTS must not ring up the main door station instead."""
    await _setup(hass, config_entry)
    gateway = config_entry.runtime_data
    gateway._answered = "ring-1"
    gateway._on_cloud_ring_end("ring-1", "bye")
    with patch.object(gateway, "session") as session, pytest.raises(SipError, match="over"):
        await gateway.talk("tts.mp3", lambda: None)
    session.assert_not_called()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
