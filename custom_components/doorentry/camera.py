"""Door station camera: live MJPEG while viewed, last image otherwise."""
from __future__ import annotations

import logging
import secrets
import ssl

from aiohttp import web
from homeassistant.components.camera import Camera, CameraEntityFeature, async_get_still_stream
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorEntryConfigEntry
from .const import CONF_NAMES, CONF_TALK_GAIN, DEFAULT_TALK_GAIN
from .entity import DoorEntryEntity
from .openwebnet import parse_names
from .rtsp import RtspServer
from .sip import SipBusy, SipError

try:  # the microphone button of the live view, Home Assistant 2026.12+ (labs feature "two-way audio")
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:
    CameraEntityCapabilities = None

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorEntryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    gateway = entry.runtime_data
    # Live view with sound and talk-back for go2rtc, on 127.0.0.1 behind a random path
    token = secrets.token_urlsafe(16)

    def authorize(path: str) -> str | None:
        prefix, _, station = path.strip("/").partition("/")
        return station if secrets.compare_digest(prefix, token) and station in gateway.stations else None

    server = RtspServer(gateway.live, authorize, talk_gain_db=entry.options.get(CONF_TALK_GAIN, DEFAULT_TALK_GAIN))
    entry.async_on_unload(server.stop)
    names = parse_names(entry.options.get(CONF_NAMES, ""))
    multiple = len(gateway.stations) > 1
    async_add_entities(
        DoorCamera(entry, station, i == 0, names.get(station, f"Station {station}") if multiple else None,
                   server, f"/{token}/{station}")
        for i, station in enumerate(gateway.stations)
    )


class DoorCamera(DoorEntryEntity, Camera):
    """Every live view is a call to the door station (its screen and camera light turn on).

    While the door station rings, the camera shows the visitor without answering (early media).

    One camera per door station (option "door stations"); the gateway has one call at a time, so
    viewing one station ends the idle call to another.

    Still images never start a call, so the 10 s polling of the dashboard cards does not
    wake the door station up: they show the last image of the last call. Use the "refresh
    image" button (or an automation on the doorbell event) to update it.
    """

    _attr_name = None
    _attr_frame_interval = 0.1  # the door station sends 10 images/s
    _attr_supported_features = CameraEntityFeature.STREAM
    if CameraEntityCapabilities is not None:
        _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)
    content_type = "image/jpeg"

    def __init__(self, entry: DoorEntryConfigEntry, station: str, main: bool, name: str | None,
                 server: RtspServer, path: str) -> None:
        # the main camera keeps the key of the single-station versions (same entity)
        DoorEntryEntity.__init__(self, entry, "camera" if main else f"camera_{station}")
        Camera.__init__(self)
        self.station = station
        self._attr_name = name
        self._server = server
        self._path = path

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.gateway.add_call_listener(self.async_write_ha_state))

    @property
    def extra_state_attributes(self) -> dict:
        # ringing: for the doorbell sound of the dashboard card; answered: its live view opens
        gateway = self.gateway
        return {"address": self.station, "ringing": gateway.ringing_station == self.station,
                "answered": gateway.answered and gateway.early_station == self.station}

    @property
    def available(self) -> bool:
        # Not Camera.available: it turns the camera unavailable while Home Assistant's own stream
        # worker (HLS) cannot connect, and the frontend then starts no WebRTC either. That worker
        # may only join a live view (rtsp.py), so it is refused whenever nobody watches. The camera
        # works without the bus (cloud fallback): always available.
        return True

    @property
    def is_streaming(self) -> bool:
        return self.gateway.station_video_active(self.station)

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        return self.gateway.current_image(self.station)

    async def stream_source(self) -> str | None:
        """For go2rtc (WebRTC in the browser): video, sound and the microphone backchannel (rtsp.py)."""
        return f"rtsp://127.0.0.1:{await self._server.start()}{self._path}"

    async def _next_image(self) -> bytes | None:
        return await self.gateway.next_image(station=self.station)

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        if self.gateway.early_video and self.gateway.early_station == self.station:
            # the door station rings: its video is already coming in
            return await async_get_still_stream(request, self._next_image, self.content_type, 0)
        try:
            async with self.gateway.session(self.station):
                return await async_get_still_stream(request, self._next_image, self.content_type, 0)
        except SipBusy:
            _LOGGER.warning("Door station busy (ringing or in use), no live view")
        except (SipError, ssl.SSLError, OSError, TimeoutError) as err:
            _LOGGER.warning("Could not call the door station: %s", err)
        return None

