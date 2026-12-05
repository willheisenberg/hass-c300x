"""Doorbell and door events (OpenWebNet monitor and cloud SIP)."""
from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorEntryConfigEntry
from .const import CONF_NAMES
from .entity import MonitorEntity
from .openwebnet import DoorEvent, parse_names


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorEntryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([DoorbellEvent(entry), DoorOpenedEvent(entry)])


class _MonitorEvent(MonitorEntity, EventEntity):
    _kind = ""

    def __init__(self, entry: DoorEntryConfigEntry, key: str) -> None:
        super().__init__(entry, key)
        try:
            self._names = parse_names(entry.options.get(CONF_NAMES, ""))
        except ValueError:
            self._names = {}

    def _attributes(self, event: DoorEvent) -> dict[str, str | None]:
        return {"address": event.address, "name": self._names.get(event.address or "")}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.gateway.add_listener(self._on_event))

    @callback
    def _on_event(self, event: DoorEvent) -> None:
        if event.kind == self._kind:
            self._trigger_event(self.event_types[0], self._attributes(event))
            self.async_write_ha_state()


class DoorbellEvent(_MonitorEvent):
    """*8*1#1#4#<address>*10## : someone rings at the door station."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring"]
    _attr_translation_key = "doorbell"
    _kind = "ring"

    def __init__(self, entry: DoorEntryConfigEntry) -> None:
        super().__init__(entry, "doorbell")


class DoorOpenedEvent(_MonitorEvent):
    """*8*19*<where>## : a lock was opened (app, indoor unit or Home Assistant).

    The bus carries the openings of the whole building. An indoor unit sends *8*19*4<unit>## right
    before the lock frame: the gateway merges both into one event (``source`` = the unit frame).
    """

    _attr_event_types = ["opened"]
    _attr_translation_key = "door"
    _kind = "door_open"

    def __init__(self, entry: DoorEntryConfigEntry) -> None:
        super().__init__(entry, "door_opened")

    def _attributes(self, event: DoorEvent) -> dict[str, str | None]:
        return {**super()._attributes(event), "source": event.source}
