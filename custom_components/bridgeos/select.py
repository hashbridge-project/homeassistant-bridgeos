"""Select platform: zone sensor-loss policy; admin power profile."""

from __future__ import annotations

from typing import Optional

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.restore_state import RestoreEntity

from .api_core import active_profile_id as _active_profile_id_doc
from .api_core import profiles_list
from .const import (
    DOMAIN,
    ENTRY_TYPE_ZONE,
    REGULATION_MODES,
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
        async_add_entities([
            ZoneSensorPolicySelect(runtime, entry.entry_id, zone_name),
            ZoneRegulationModeSelect(runtime, entry.entry_id, zone_name),
        ])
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


class ZoneSelect(BridgeOSZoneEntity, SelectEntity, RestoreEntity):
    """Restore runtime choices unless the operator just edited zone options."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime, entry_id, zone_name, key) -> None:
        super().__init__(runtime, entry_id, zone_name, key)
        self._attr_extra_state_attributes = {"configured_option": self.current_option}

    @property
    def current_option(self):
        return getattr(self.controller, self._key)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state not in self._attr_options:
            return
        if last.attributes.get("configured_option", self.current_option) == self.current_option:
            setattr(self.controller, self._key, last.state)


class ZoneSensorPolicySelect(ZoneSelect):
    _attr_name = "Zone Sensor Unavailable Policy"
    _attr_icon = "mdi:shield-alert"
    _attr_options = list(SENSOR_POLICIES)

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "sensor_policy")

    async def async_select_option(self, option: str) -> None:
        if option in SENSOR_POLICIES:
            await self.controller.async_set_sensor_policy(option)


class ZoneRegulationModeSelect(ZoneSelect):
    _attr_name = "Zone Regulation Mode"
    _attr_translation_key = "regulation_mode"
    _attr_icon = "mdi:thermostat"
    _attr_options = list(REGULATION_MODES)

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "regulation_mode")

    async def async_select_option(self, option: str) -> None:
        if option in REGULATION_MODES:
            await self.controller.async_set_regulation_mode(option)
