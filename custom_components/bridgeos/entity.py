"""Shared entity base for per-miner BridgeOS entities."""

from __future__ import annotations

import math
from typing import Any

from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceEntryType,
    DeviceInfo,
)
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, FIRMWARE_NAME
from .coordinator import (
    BridgeOSDataCoordinator,
    BridgeOSMinerRuntime,
    BridgeOSZoneRuntime,
)


def restored_float(value: object) -> float | None:
    """Read a finite stored number without treating booleans as 0 or 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _get(data: dict, *path: str) -> Any:
    cur: Any = data
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


class BridgeOSMinerEntity(CoordinatorEntity[BridgeOSDataCoordinator]):
    """Base class wiring a miner entity to its coordinator and device."""

    _attr_has_entity_name = True

    def __init__(self, runtime: BridgeOSMinerRuntime, key: str) -> None:
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._key = key
        # Always a non-empty stable id (MAC or host-typed), never "None_power".
        self._attr_unique_id = f"{runtime.coordinator.stable_id}_{key}"

    @property
    def _snapshot(self) -> dict:
        return self.coordinator.data or {}

    def snap(self, *path: str) -> Any:
        return _get(self._snapshot, *path)

    @property
    def device_info(self) -> DeviceInfo:
        stable_id = self.coordinator.stable_id
        model = self.snap("identity", "model_name") or self.snap("identity", "model")
        hostname = self.snap("identity", "hostname")
        # Advertise a MAC connection only when the coordinator has a valid MAC;
        # an Open-Read host-typed id (host:<host>:<port>) must not register as a
        # bogus network-MAC connection. The device is always identified by the
        # non-empty stable_id.
        norm_mac = self.coordinator.normalized_mac
        connections = {(CONNECTION_NETWORK_MAC, norm_mac)} if norm_mac else set()
        return DeviceInfo(
            connections=connections,
            identifiers={(DOMAIN, stable_id)},
            manufacturer=FIRMWARE_NAME,
            model=model,
            name=hostname or model or f"{FIRMWARE_NAME} {stable_id}",
            sw_version=self.snap("identity", "firmware", "version"),
            serial_number=self.snap("identity", "serial"),
            configuration_url=self._runtime.base_url,
        )


class BridgeOSZoneEntity(Entity):
    """Base class for heating-zone entities (no network coordinator)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, runtime: "BridgeOSZoneRuntime", entry_id: str,
                 zone_name: str, key: str) -> None:
        self._zone_runtime = runtime
        self.controller = runtime.controller
        self._entry_id = entry_id
        self._zone_name = zone_name
        self._key = key
        self._attr_unique_id = f"zone_{entry_id}_{key}"
        self._remove_listener = None

    async def async_added_to_hass(self) -> None:
        self._remove_listener = self.controller.async_add_listener(
            self.async_write_ha_state)

    async def async_will_remove_from_hass(self) -> None:
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"zone_{self._entry_id}")},
            manufacturer=FIRMWARE_NAME,
            model="Heating / Power Zone",
            name=self._zone_name,
            entry_type=DeviceEntryType.SERVICE,
        )
