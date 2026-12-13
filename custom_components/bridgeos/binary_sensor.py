"""Binary sensor platform: miner fault/pool/locate, zone sensor fault."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from .const import DOMAIN, ENTRY_TYPE_ZONE
from .entity import BridgeOSMinerEntity, BridgeOSZoneEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        zone_name = runtime.controller.entry.title or "BridgeOS Zone"
        async_add_entities([ZoneSensorFault(runtime, entry.entry_id, zone_name)])
        return
    async_add_entities([
        FaultLatched(runtime),
        PoolConnected(runtime),
        LocateActive(runtime),
    ])


class FaultLatched(BridgeOSMinerEntity, BinarySensorEntity):
    _attr_name = "Fault Latched"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "fault_latched")

    @property
    def is_on(self):
        return bool(self.snap("supervisor", "latched"))

    @property
    def extra_state_attributes(self):
        return {
            "latch_reason": self.snap("supervisor", "latch_reason"),
            "retries": self.snap("supervisor", "retries"),
        }


class PoolConnected(BridgeOSMinerEntity, BinarySensorEntity):
    _attr_name = "Pool Connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "pool_connected")

    @property
    def is_on(self):
        pools = self.snap("pools")
        if isinstance(pools, list):
            return any(isinstance(p, dict) and p.get("alive") for p in pools)
        return None


class LocateActive(BridgeOSMinerEntity, BinarySensorEntity):
    _attr_name = "Locate Active"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:map-marker-radius"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "locate_active")

    @property
    def is_on(self):
        return bool(self.snap("led", "locate", "active"))


class ZoneSensorFault(BridgeOSZoneEntity, BinarySensorEntity):
    _attr_name = "Zone Sensor Fault"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "sensor_fault")

    @property
    def is_on(self):
        return bool(self.controller.sensor_fault)
