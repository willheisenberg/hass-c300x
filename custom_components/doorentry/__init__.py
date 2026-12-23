"""BTicino Door Entry (Classe 300X): doorbell (local and cloud SIP), door lock, camera and speaker."""
from __future__ import annotations

import datetime as dt
import logging
import shutil
import ssl
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .accounts import async_register_services
from .const import (
    CONF_CA,
    CONF_CERT,
    CONF_DEVADDR,
    CONF_GATEWAY_ID,
    CONF_IMAGE_FROM,
    CONF_IMAGE_INTERVAL,
    CONF_IMAGE_UNTIL,
    CONF_KEY,
    CONF_OPEN_PASSWORD,
    CONF_RECORD_CALLS,
    CONF_SIP_ACCOUNT,
    CONF_SIP_HA1,
    CONF_SIP_PASSWORD,
    DEFAULT_DEVADDR,
    DEFAULT_IMAGE_FROM,
    DEFAULT_IMAGE_INTERVAL,
    DEFAULT_IMAGE_UNTIL,
    DOMAIN,
    RECORDINGS_DIR,
    RENEW_BEFORE,
    RENEW_CHECK_INTERVAL,
)
from .credentials import async_renew, certificate_expiry
from .eliot import EliotAuthError, EliotError
from .gateway import DoorGateway
from .openwebnet import AuthError, parse_addresses, test_connection
from .sip import SipError, make_ssl_context

_LOGGER = logging.getLogger(__name__)

FIRST_IMAGE_DELAY = 30  # s after startup, once the connections are up
IMAGE_RETRY = 5 * 60  # s until a door station without a new image is tried again

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
]

type DoorEntryConfigEntry = ConfigEntry[DoorGateway]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Dashboard card "custom:doorentry-camera-card": image, live view with sound and talk, door buttons
CARD_FILE = Path(__file__).parent / "frontend" / "doorentry-camera-card.js"
CARD_URL = "/doorentry/doorentry-camera-card.js"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(CARD_FILE), True)])
    # a new version of the file gets a new URL, so browsers do not keep the old one
    if "frontend" in hass.config.components:
        mtime = await hass.async_add_executor_job(lambda: int(CARD_FILE.stat().st_mtime))
        add_extra_js_url(hass, f"{CARD_URL}?v={mtime}")
    async_register_services(hass)
    return True


def _issue_id(entry: ConfigEntry) -> str:
    return f"certificate_expiring_{entry.entry_id}"


@callback
def _update_expiry_issue(hass: HomeAssistant, entry: ConfigEntry, expiry: dt.datetime) -> None:
    """Repairs warning before the certificate expires (when it cannot be renewed automatically)."""
    if expiry - dt.datetime.now(dt.UTC) > RENEW_BEFORE:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="certificate_expiring",
        translation_placeholders={"title": entry.title, "date": expiry.date().isoformat()},
        data={"entry_id": entry.entry_id},
    )


async def _async_renew(hass: HomeAssistant, entry: DoorEntryConfigEntry) -> str | None:
    """Renew certificate and PswOpen with the remembered password.

    Returns None on success, "auth" if the cloud rejects the password, "cloud" if it is unreachable.
    """
    try:
        data = await async_renew(hass, entry)
    except EliotAuthError as err:
        _LOGGER.warning("The Door Entry account rejected the remembered password: %s", err)
        return "auth"
    except EliotError as err:
        _LOGGER.warning("Could not renew the gateway credentials: %s", err)
        return "cloud"
    hass.config_entries.async_update_entry(entry, data=data)
    _LOGGER.info("Gateway credentials renewed, certificate valid until %s",
                 await hass.async_add_executor_job(certificate_expiry, data[CONF_CERT]))
    return None


def _cannot_connect(data: Mapping[str, Any]) -> ConfigEntryNotReady:
    return ConfigEntryNotReady(
        translation_domain=DOMAIN,
        translation_key="cannot_connect",
        translation_placeholders={"host": data[CONF_HOST]},
    )


def _has_cloud_sip(data: Mapping[str, Any]) -> bool:
    return bool(data.get(CONF_SIP_PASSWORD) or data.get(CONF_SIP_HA1))


async def _async_check_gateway(data: Mapping[str, Any]) -> bool | None:
    """False if the gateway rejects PswOpen, None if it cannot be reached but the cloud can stand in."""
    try:
        await test_connection(data[CONF_HOST], data[CONF_OPEN_PASSWORD])
    except AuthError:
        return False
    except (OSError, TimeoutError, ConnectionError) as err:
        if _has_cloud_sip(data):
            # often off the Wi-Fi for a while: the cloud opens and calls meanwhile, the bus comes back later
            _LOGGER.warning("Gateway %s not reachable (%r): starting through the cloud", data[CONF_HOST], err)
            return None
        raise _cannot_connect(data) from err
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DoorEntryConfigEntry) -> bool:
    can_renew = CONF_PASSWORD in entry.data
    renewed = False
    expiry = await hass.async_add_executor_job(certificate_expiry, entry.data[CONF_CERT])
    if can_renew and expiry - dt.datetime.now(dt.UTC) < RENEW_BEFORE:
        error = await _async_renew(hass, entry)
        if error is None:
            renewed = True
            expiry = await hass.async_add_executor_job(certificate_expiry, entry.data[CONF_CERT])
        elif error == "cloud" and expiry < dt.datetime.now(dt.UTC):
            raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="renewal_failed")
    if expiry < dt.datetime.now(dt.UTC):
        raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="certificate_expired")
    _update_expiry_issue(hass, entry, expiry)

    # PswOpen rejected (gateway reset): fetch the new one if we can
    reachable = await _async_check_gateway(entry.data)
    if reachable is False and (
        not can_renew
        or renewed
        or await _async_renew(hass, entry) is not None
        or await _async_check_gateway(entry.data) is False
    ):
        raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="invalid_open_password")

    # Entries created before cloud SIP support have no digest password: fetch it (re-authentication
    # if the account password is not remembered)
    if not entry.data.get(CONF_SIP_PASSWORD) and not entry.data.get(CONF_SIP_HA1) and (
        not can_renew or renewed or await _async_renew(hass, entry) is not None
        or not entry.data.get(CONF_SIP_PASSWORD)
    ):
        raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="sip_password_missing")

    data = entry.data
    stations = parse_addresses(entry.options.get(CONF_DEVADDR, DEFAULT_DEVADDR)) or [DEFAULT_DEVADDR]
    ssl_context = await hass.async_add_executor_job(make_ssl_context, data[CONF_CERT], data[CONF_KEY], data[CONF_CA])
    gateway = DoorGateway(
        host=data[CONF_HOST],
        gateway_id=data[CONF_GATEWAY_ID],
        sip_account=data[CONF_SIP_ACCOUNT],
        ssl_context=ssl_context,
        password=data[CONF_OPEN_PASSWORD],
        devaddr=stations[0],
        stations=stations,
        ffmpeg=get_ffmpeg_manager(hass).binary,
        sip_password=data.get(CONF_SIP_PASSWORD),
        sip_ha1=data.get(CONF_SIP_HA1),
        record_dir=hass.config.path(RECORDINGS_DIR) if entry.options.get(CONF_RECORD_CALLS) else None,
    )
    if reachable is not None:
        try:
            await gateway.test_sip()
        except (SipError, ssl.SSLError, OSError, TimeoutError) as err:
            raise _cannot_connect(data) from err

    entry.runtime_data = gateway
    await _async_setup_images(hass, entry, gateway)
    await gateway.start()
    entry.async_on_unload(gateway.close)
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    @callback
    def _daily_check(_now: dt.datetime) -> None:
        if expiry - dt.datetime.now(dt.UTC) > RENEW_BEFORE:
            return
        if CONF_PASSWORD in entry.data:
            hass.config_entries.async_schedule_reload(entry.entry_id)  # setup renews
        else:
            _update_expiry_issue(hass, entry, expiry)

    entry.async_on_unload(async_track_time_interval(hass, _daily_check, RENEW_CHECK_INTERVAL))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def image_time(now: dt.time, start: dt.time, end: dt.time) -> bool:
    """Within the image refresh period: from start to end, across midnight if end is earlier."""
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _images_dir(hass: HomeAssistant, entry: ConfigEntry) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}_images", entry.entry_id))


def _load_images(folder: Path, stations: list[str]) -> dict[str, bytes]:
    return {s: (folder / f"{s}.jpg").read_bytes() for s in stations if (folder / f"{s}.jpg").is_file()}


def _save_image(folder: Path, station: str, image: bytes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{station}.jpg.tmp"
    tmp.write_bytes(image)
    tmp.replace(folder / f"{station}.jpg")


async def _async_setup_images(hass: HomeAssistant, entry: DoorEntryConfigEntry, gateway: DoorGateway) -> None:
    """Keep the last image of each door station over restarts, and renew it every few minutes."""
    folder = _images_dir(hass, entry)
    gateway.images.update(await hass.async_add_executor_job(_load_images, folder, gateway.stations))
    gateway.last_image = gateway.images.get(gateway.stations[0])

    @callback
    def _store(station: str, image: bytes) -> None:
        hass.async_add_executor_job(_save_image, folder, station, image)

    entry.async_on_unload(gateway.add_image_listener(_store))

    interval = int(entry.options.get(CONF_IMAGE_INTERVAL, DEFAULT_IMAGE_INTERVAL))
    if interval <= 0:
        return

    start = dt.time.fromisoformat(entry.options.get(CONF_IMAGE_FROM, DEFAULT_IMAGE_FROM))
    end = dt.time.fromisoformat(entry.options.get(CONF_IMAGE_UNTIL, DEFAULT_IMAGE_UNTIL))

    retry: list[Callable[[], None]] = []  # the pending retry of the stations that failed

    async def _refresh(_now: dt.datetime, stations: list[str] | None = None) -> None:
        for cancel in retry:
            cancel()
        retry.clear()
        if not image_time(dt_util.now().time(), start, end):
            return
        if missing := await gateway.refresh_images(stations):
            # unreachable for a moment (Wi-Fi, network): again in a few minutes, until it works
            _LOGGER.debug("No new image of %s, trying again in %d min", missing, IMAGE_RETRY // 60)
            retry.append(async_call_later(hass, IMAGE_RETRY, partial(_refresh, stations=missing)))

    @callback
    def _cancel_retry() -> None:  # returns None: Home Assistant would await any other result
        for cancel in retry:
            cancel()

    entry.async_on_unload(_cancel_retry)

    entry.async_on_unload(async_track_time_interval(
        hass, _refresh, dt.timedelta(minutes=interval), name=f"{DOMAIN} image refresh", cancel_on_shutdown=True))
    if any(station not in gateway.images for station in gateway.stations):
        # no image yet (new installation, new station): do not wait for the first interval
        entry.async_on_unload(async_call_later(hass, FIRST_IMAGE_DELAY, _refresh))


async def _async_reload(hass: HomeAssistant, entry: DoorEntryConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: DoorEntryConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
    await hass.async_add_executor_job(shutil.rmtree, _images_dir(hass, entry), True)
