"""Access sensor and the invite / remove_user actions."""
from __future__ import annotations

from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.const import CONF_PASSWORD, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.doorentry.const import DOMAIN
from custom_components.doorentry.eliot import EliotAuthError

from .conftest import GATEWAY_ID, entry_data

USERS = [{"id": "1", "email": "User@example.com", "name": "Me"},
         {"id": "2", "email": "flat@example.com", "name": "Flat"}]


@pytest.fixture
def cloud():
    with patch("custom_components.doorentry.accounts.EliotClient", autospec=True) as cls:
        client = cls.return_value
        client.users.return_value = list(USERS)
        yield client


async def _setup(hass: HomeAssistant, certificate, password: str | None = "pw") -> MockConfigEntry:
    data = entry_data(*certificate)
    if password:
        data[CONF_PASSWORD] = password
    entry = MockConfigEntry(domain=DOMAIN, unique_id=GATEWAY_ID, title="Maison", data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sensor(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{GATEWAY_ID}_access")


async def test_access_sensor_lists_the_users(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate)
    state = hass.states.get(_sensor(hass))
    assert state.state == "2"
    assert state.attributes["users"] == USERS
    cloud.login.assert_awaited_with("user@example.com", "pw")
    cloud.users.assert_awaited_with("42")


async def test_no_sensor_without_a_stored_password(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate, password=None)
    assert _sensor(hass) is None
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "invite", {"email": "a@example.com"}, blocking=True)
    cloud.login.assert_not_awaited()


async def test_wrong_password_stops_asking(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    """The cloud locks the account after 3 failed sign-ins: one try, then the sensor waits for a reload."""
    cloud.login.side_effect = EliotAuthError("HTTP 432")
    await _setup(hass, certificate)
    entity_id = _sensor(hass)
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    entity = hass.data["entity_components"]["sensor"].get_entity(entity_id)
    await entity.async_update()
    assert cloud.login.await_count == 1


async def test_invite_and_remove(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate)
    await hass.services.async_call(DOMAIN, "invite", {"email": "new@example.com"}, blocking=True)
    cloud.invite.assert_awaited_with("42", "new@example.com")
    await hass.services.async_call(DOMAIN, "remove_user", {"user_id": "2"}, blocking=True)
    cloud.remove_user.assert_awaited_with("42", "2")


async def test_remove_refuses_an_unknown_user(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "remove_user", {"user_id": "99"}, blocking=True)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "remove_user", {"user_id": "../2"}, blocking=True)
    cloud.remove_user.assert_not_awaited()


async def test_remove_refuses_the_own_account(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "remove_user", {"user_id": "1"}, blocking=True)
    cloud.remove_user.assert_not_awaited()


async def test_remove_refuses_while_the_own_account_is_unknown(
        hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    await _setup(hass, certificate)
    cloud.users.return_value = [USERS[1]]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "remove_user", {"user_id": "2"}, blocking=True)
    cloud.remove_user.assert_not_awaited()


async def test_cloud_rejecting_the_invitation(hass: HomeAssistant, certificate, mock_gateway, cloud) -> None:
    from custom_components.doorentry.eliot import EliotError

    await _setup(hass, certificate)
    cloud.invite.side_effect = EliotError("POST /eliot/plants/42/invitations: HTTP 436")
    with pytest.raises(HomeAssistantError, match="436"):
        await hass.services.async_call(DOMAIN, "invite", {"email": "new@example.com"}, blocking=True)
