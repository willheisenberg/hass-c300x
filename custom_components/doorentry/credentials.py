"""Gateway credentials from the Eliot cloud: used by the config flow and the automatic renewal."""
from __future__ import annotations

import datetime as dt
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_GATEWAY_ID, CONF_PLANT_ID, CONF_SIP_ACCOUNT
from .eliot import EliotClient, EliotError
from .provision import fetch_credentials

DEVICE_ID = "HOMEASSISTANT"


def certificate_expiry(cert_pem: str) -> dt.datetime:
    from cryptography import x509

    return x509.load_pem_x509_certificate(cert_pem.encode()).not_valid_after_utc


async def async_fetch_credentials(
    hass: HomeAssistant, client: EliotClient, plant_id: str, prefer_account: str | None = None
) -> dict[str, Any]:
    """PswOpen, cloud-known address, Home Assistant's own SIP account and a fresh certificate.

    Raises EliotError (EliotAuthError if the login is no longer valid).
    """
    return await fetch_credentials(
        client, plant_id, DEVICE_ID, hass.async_add_executor_job, prefer_account=prefer_account
    )


async def async_renew(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """New certificate and PswOpen with the remembered account password; keeps the local address."""
    client = EliotClient(async_get_clientsession(hass))
    await client.login(entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD])
    fresh = await async_fetch_credentials(
        hass, client, entry.data[CONF_PLANT_ID], prefer_account=entry.data[CONF_SIP_ACCOUNT]
    )
    if fresh[CONF_GATEWAY_ID] != entry.data[CONF_GATEWAY_ID]:
        raise EliotError("The installation now has another gateway")
    return {**entry.data, **fresh, CONF_HOST: entry.data[CONF_HOST]}
