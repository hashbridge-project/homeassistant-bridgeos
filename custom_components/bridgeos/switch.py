"""Switch platform (Admin only): Mining Enabled and Locate LED."""

from __future__ import annotations

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant

from .const import DOMAIN, ENTRY_TYPE_ZONE
from .entity import BridgeOSMinerEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    if runtime.read_only:
        return
    entities = [MiningSwitch(runtime), LocateSwitch(runtime)]
    # Only offer the schedules switch where the firmware exposes /v1/schedules.
    if isinstance((runtime.coordinator.data or {}).get("schedules_doc"), dict):
        entities.append(SchedulesSwitch(runtime))
    async_add_entities(entities)


class MiningSwitch(BridgeOSMinerEntity, SwitchEntity):
    _attr_name = "Mining Enabled"
    _attr_device_class = SwitchDeviceClass.SWITCH
    _attr_icon = "mdi:pickaxe"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "mining_enabled")

    @property
    def is_on(self):
        level = self.snap("curtail", "level")
        if level is None:
            return None
        return level != "off"

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_curtail("none", bypass_delay=True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_curtail("off")


class LocateSwitch(BridgeOSMinerEntity, SwitchEntity):
    _attr_name = "Locate LED"
    _attr_icon = "mdi:map-marker-radius"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "locate_led")

    @property
    def is_on(self):
        return bool(self.snap("led", "locate", "active"))

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_locate(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_locate(False)


class SchedulesSwitch(BridgeOSMinerEntity, SwitchEntity):
    """Enable or disable the miner's on-board ``/v1/schedules`` evaluation."""

    _attr_name = "Schedules"
    _attr_device_class = SwitchDeviceClass.SWITCH
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "schedules_enabled")

    @property
    def is_on(self):
        doc = self.snap("schedules_doc")
        if not isinstance(doc, dict):
            return None
        enabled = doc.get("enabled")
        return bool(enabled) if isinstance(enabled, bool) else None

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_schedules_enabled(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_schedules_enabled(False)
