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
    _kinds: dict[str, str] = {}  # gateway event kind → event type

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
        if event.kind in self._kinds:
            self._trigger_event(self._kinds[event.kind], self._attributes(event))
            self.async_write_ha_state()


class DoorbellEvent(_MonitorEvent):
    """Someone rings: ``ring`` with the door station's address.

    The bus names the station in a frame that follows the ring frame, up to seconds later. When it
    comes too late, ``ring`` has no address and ``station`` follows with it.
    """

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring", "station"]
    _attr_translation_key = "doorbell"
    _kinds = {"ring": "ring", "ring_station": "station"}

    def __init__(self, entry: DoorEntryConfigEntry) -> None:
        super().__init__(entry, "doorbell")


class DoorOpenedEvent(_MonitorEvent):
    """*8*19*<where>## : a lock was opened (app, indoor unit or Home Assistant).

    The bus carries the openings of the whole building. An indoor unit sends *8*19*4<unit>## right
    before the lock frame: the gateway merges both into one event (``source`` = the unit frame).
    """

    _attr_event_types = ["opened"]
    _attr_translation_key = "door"
    _kinds = {"door_open": "opened"}

    def __init__(self, entry: DoorEntryConfigEntry) -> None:
        super().__init__(entry, "door_opened")

    def _attributes(self, event: DoorEvent) -> dict[str, str | None]:
        return {**super()._attributes(event), "source": event.source}
