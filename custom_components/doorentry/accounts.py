"""Who may use the installation: the access sensor and the invite / remove_user actions.

Needs the Door Entry account with its password in the entry (set up with "remember password",
or added later under "Reconfigure" → "Cloud account"). Every action signs in again: a few requests
a day, and no token to keep.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service

from .const import CONF_PLANT_ID, DOMAIN
from .eliot import EliotAuthError, EliotClient, EliotError

SERVICE_INVITE = "invite"
SERVICE_REMOVE_USER = "remove_user"
ATTR_EMAIL = "email"
ATTR_USER_ID = "user_id"
ATTR_CONFIG_ENTRY = "config_entry_id"

# the access sensor of each entry, refreshed after an action
REFRESH: dict[str, Any] = {}


def has_account(data: Mapping[str, Any]) -> bool:
    return bool(data.get(CONF_EMAIL) and data.get(CONF_PASSWORD) and data.get(CONF_PLANT_ID))


async def signed_in(hass: HomeAssistant, data: Mapping[str, Any]) -> EliotClient:
    client = EliotClient(async_get_clientsession(hass))
    await client.login(data[CONF_EMAIL], data[CONF_PASSWORD])
    return client


async def async_users(hass: HomeAssistant, data: Mapping[str, Any]) -> list[dict[str, str]]:
    client = await signed_in(hass, data)
    return await client.users(data[CONF_PLANT_ID])


def _entry_data(hass: HomeAssistant, call: ServiceCall) -> tuple[str, Mapping[str, Any]]:
    entries = [e for e in hass.config_entries.async_loaded_entries(DOMAIN) if has_account(e.data)]
    if wanted := call.data.get(ATTR_CONFIG_ENTRY):
        entries = [e for e in entries if e.entry_id == wanted]
    if len(entries) != 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_account")
    return entries[0].entry_id, entries[0].data


async def _run(hass: HomeAssistant, call: ServiceCall, action: str, value: str) -> None:
    entry_id, data = _entry_data(hass, call)
    try:
        client = await signed_in(hass, data)
        if action == SERVICE_INVITE:
            await client.invite(data[CONF_PLANT_ID], value)
        else:
            # fail closed: only a listed user, never our own account. That one is known by its address
            # (GET /eliot/user came without an id, 23-12-2026); not in the list: refuse too
            users = await client.users(data[CONF_PLANT_ID])
            email = data[CONF_EMAIL].strip().lower()
            own = [u["id"] for u in users if u["email"].strip().lower() == email]
            if not own or value in own:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="remove_self")
            if value not in [u["id"] for u in users]:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unknown_user", translation_placeholders={"id": value})
            await client.remove_user(data[CONF_PLANT_ID], value)
    except EliotAuthError as err:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="account_rejected") from err
    except EliotError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="cloud_failed", translation_placeholders={"error": str(err)}
        ) from err
    if sensor := REFRESH.get(entry_id):
        sensor.async_schedule_update_ha_state(True)


@callback
def async_register_services(hass: HomeAssistant) -> None:
    async def invite(call: ServiceCall) -> None:
        await _run(hass, call, SERVICE_INVITE, call.data[ATTR_EMAIL].strip())

    async def remove_user(call: ServiceCall) -> None:
        await _run(hass, call, SERVICE_REMOVE_USER, str(call.data[ATTR_USER_ID]).strip())

    # admin only: inviting and removing people changes who may open the doors
    async_register_admin_service(hass, DOMAIN, SERVICE_INVITE, invite, schema=vol.Schema({
        vol.Required(ATTR_EMAIL): vol.Email(),
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
    }))
    async_register_admin_service(hass, DOMAIN, SERVICE_REMOVE_USER, remove_user, schema=vol.Schema({
        vol.Required(ATTR_USER_ID): vol.All(cv.string, vol.Strip, vol.Match(r"^[0-9]+\Z")),
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
    }))
