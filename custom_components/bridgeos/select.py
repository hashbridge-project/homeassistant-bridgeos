"""Select platform: zone sensor-loss policy; admin power profile."""

from __future__ import annotations

from typing import Optional

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from .api_core import active_profile_id as _active_profile_id_doc
from .api_core import profiles_list
from .const import (
    DOMAIN,
    ENTRY_TYPE_ZONE,
    SENSOR_POLICIES,
)
from .entity import BridgeOSMinerEntity, BridgeOSZoneEntity


def _profiles(snap: dict):
    """The list of profile objects from ``profiles_doc["profiles"]``."""
    return profiles_list(snap.get("profiles_doc"))


def _active_profile_id(snap: dict) -> Optional[str]:
    """The active profile id. ``active`` is an object (or null), not a bare id."""
    return _active_profile_id_doc(snap.get("profiles_doc"))


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        zone_name = runtime.controller.entry.title or "BridgeOS Zone"
        async_add_entities([ZoneSensorPolicy(runtime, entry.entry_id, zone_name)])
        return
    if runtime.read_only:
        return
    snap = runtime.coordinator.data or {}
    entities: list[SelectEntity] = []
    if _profiles(snap):
        entities.append(PowerProfileSelect(runtime))
    if entities:
        async_add_entities(entities)


class PowerProfileSelect(BridgeOSMinerEntity, SelectEntity):
    _attr_name = "Power Profile"
    _attr_icon = "mdi:tune-vertical"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "power_profile")

    def _list(self):
        return _profiles(self._snapshot) or []

    def _label(self, p: dict) -> Optional[str]:
        label = p.get("name") or p.get("id")
        return None if label is None else str(label)

    @property
    def options(self):
        out = []
        for p in self._list():
            if isinstance(p, dict):
                label = self._label(p)
                if label:
                    out.append(label)
        return out

    @property
    def current_option(self):
        active_id = _active_profile_id(self._snapshot)
        if active_id is None:
            return None
        for p in self._list():
            if isinstance(p, dict) and str(p.get("id")) == active_id:
                return self._label(p)
        return None

    async def async_select_option(self, option: str) -> None:
        for p in self._list():
            if isinstance(p, dict) and self._label(p) == option:
                await self.coordinator.async_apply_profile(str(p.get("id")))
                return


class ZoneSensorPolicy(BridgeOSZoneEntity, SelectEntity):
    _attr_name = "Zone Sensor Unavailable Policy"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:shield-alert"
    _attr_options = list(SENSOR_POLICIES)

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "sensor_policy")

    @property
    def current_option(self):
        return self.controller.sensor_policy

    async def async_select_option(self, option: str) -> None:
        await self.controller.async_set_sensor_policy(option)
