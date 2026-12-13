"""Button platform (Admin only): Clear Fault Latch and Reboot Miner."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from .const import DOMAIN, ENTRY_TYPE_ZONE
from .entity import BridgeOSMinerEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    if runtime.read_only:
        return
    async_add_entities([ClearLatchButton(runtime), RebootButton(runtime)])


class ClearLatchButton(BridgeOSMinerEntity, ButtonEntity):
    _attr_name = "Clear Fault Latch"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:lock-reset"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "clear_latch")

    async def async_press(self) -> None:
        await self.coordinator.async_clear_latch()


class RebootButton(BridgeOSMinerEntity, ButtonEntity):
    _attr_name = "Reboot Miner"
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "reboot")

    async def async_press(self) -> None:
        await self.coordinator.async_reboot()
