"""Sensor: who has access to the installation (Door Entry cloud)."""
from __future__ import annotations

import datetime as dt
import logging

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorEntryConfigEntry
from .accounts import REFRESH, async_users, has_account
from .eliot import EliotAuthError, EliotError
from .entity import DoorEntryEntity

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = dt.timedelta(hours=6)


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorEntryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if has_account(entry.data):
        async_add_entities([AccessSensor(entry)], update_before_add=True)


class AccessSensor(DoorEntryEntity, SensorEntity):
    """Number of people with access; the list (id, email, name) in the "users" attribute.

    BTicino advises checking it for unknown users: a new one shows up here within 6 hours.
    """

    _attr_translation_key = "access"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = None
    _attr_should_poll = True
    _unrecorded_attributes = frozenset({"users"})  # email addresses: not into the history database

    def __init__(self, entry: DoorEntryConfigEntry) -> None:
        super().__init__(entry, "access")
        self._entry = entry
        self._rejected = False  # wrong password: stop, the cloud locks the account after 3 failed sign-ins

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        REFRESH[self._entry.entry_id] = self
        self.async_on_remove(lambda: REFRESH.pop(self._entry.entry_id, None))

    async def async_update(self) -> None:
        if self._rejected:
            return
        try:
            users = await async_users(self.hass, self._entry.data)
        except EliotAuthError as err:
            _LOGGER.warning("The Door Entry account rejected the password, user list stopped: %s", err)
            self._rejected = True
            self._attr_available = False
            return
        except EliotError as err:
            _LOGGER.debug("User list not available: %s", err)
            self._attr_available = False
            return
        self._attr_available = True
        self._attr_native_value = len(users)
        self._attr_extra_state_attributes = {"users": users}
