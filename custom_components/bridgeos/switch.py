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
    async_add_entities([MiningSwitch(runtime), LocateSwitch(runtime)])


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
