"""Climate platform: the multi-miner heating zone thermostat."""

from __future__ import annotations

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    DOMAIN,
    ENTRY_TYPE_ZONE,
    PRESET_MANUAL_BUDGET,
    ZONE_PRESETS,
)
from .entity import BridgeOSZoneEntity, restored_float
from .temperature import to_celsius
from .zone import HVAC_HEAT, HVAC_OFF


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    if entry.data.get("entry_type") != ENTRY_TYPE_ZONE:
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    zone_name = runtime.controller.entry.title or "BridgeOS Zone"
    async_add_entities([ZoneThermostat(runtime, entry.entry_id, zone_name)])


class ZoneThermostat(BridgeOSZoneEntity, ClimateEntity, RestoreEntity):
    _attr_name = None  # the zone device name is the entity name
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
    _attr_preset_modes = list(ZONE_PRESETS)
    _attr_target_temperature_step = 0.5
    _attr_min_temp = 5.0
    _attr_max_temp = 80.0
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "thermostat")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None:
            return
        if last.state in self._attr_hvac_modes:
            self.controller.hvac_mode = last.state
        preset = last.attributes.get(ATTR_PRESET_MODE)
        if preset in ZONE_PRESETS:
            self.controller.preset = preset
        # The number's native value takes precedence over rounded display
        # temperatures, regardless of which platform finishes loading first.
        temp = restored_float(last.attributes.get(ATTR_TEMPERATURE))
        if not self.controller.target_restored and temp is not None:
            target = to_celsius(temp, self.hass.config.units.temperature_unit)
            if self._attr_min_temp <= target <= self._attr_max_temp:
                self.controller.target_temp_c = target

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.HEAT if self.controller.hvac_mode == HVAC_HEAT \
            else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction:
        if self.controller.hvac_mode != HVAC_HEAT:
            return HVACAction.OFF
        return HVACAction.HEATING if self.controller.heating else HVACAction.IDLE

    @property
    def preset_mode(self) -> str:
        return self.controller.preset

    @property
    def current_temperature(self):
        return self.controller.current_temp_c

    @property
    def target_temperature(self):
        if self.controller.preset == PRESET_MANUAL_BUDGET:
            return None
        return self.controller.target_temp_c

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self.controller.async_set_hvac_mode(
            HVAC_HEAT if hvac_mode == HVACMode.HEAT else HVAC_OFF)

    async def async_turn_on(self) -> None:
        await self.controller.async_set_hvac_mode(HVAC_HEAT)

    async def async_turn_off(self) -> None:
        await self.controller.async_set_hvac_mode(HVAC_OFF)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode in ZONE_PRESETS:
            await self.controller.async_set_preset(preset_mode)

    async def async_set_temperature(self, **kwargs) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        mode = kwargs.get(ATTR_HVAC_MODE)
        if mode not in self._attr_hvac_modes:
            mode = None
        if temp is not None:
            await self.controller.async_set_target_temp(float(temp), hvac_mode=mode)
        elif mode is not None:
            await self.async_set_hvac_mode(mode)
