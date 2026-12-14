"""Number platform: miner Power Limit (Admin), zone budget / cutoff temp."""

from __future__ import annotations

import math

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant

from .const import (
    DOMAIN,
    ENTRY_TYPE_ZONE,
    POWER_LIMIT_STEP_W,
)
from .entity import BridgeOSMinerEntity, BridgeOSZoneEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        zone_name = runtime.controller.entry.title or "BridgeOS Zone"
        async_add_entities([
            ZonePowerBudget(runtime, entry.entry_id, zone_name),
            ZoneTargetTemp(runtime, entry.entry_id, zone_name),
            ZoneMaxCutoff(runtime, entry.entry_id, zone_name),
        ])
        return
    if runtime.read_only:
        return
    async_add_entities([PowerLimitNumber(runtime)])


class PowerLimitNumber(BridgeOSMinerEntity, NumberEntity):
    _attr_name = "Power Limit"
    _attr_device_class = NumberDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_step = POWER_LIMIT_STEP_W
    _attr_mode = NumberMode.SLIDER

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "power_limit")

    @property
    def native_min_value(self):
        value = self.snap("power", "selectable_min_w")
        return float(value) if isinstance(value, (int, float)) else 1000.0

    @property
    def native_max_value(self):
        value = self.snap("power", "selectable_max_w")
        return float(value) if isinstance(value, (int, float)) else 6200.0

    @property
    def native_value(self):
        desired = self.snap("settings", "power_limit_w")
        if isinstance(desired, (int, float)):
            return float(desired)
        target = self.snap("power", "desired_limit_w")
        return float(target) if isinstance(target, (int, float)) else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_power_limit(value)


class ZonePowerBudget(BridgeOSZoneEntity, RestoreNumber):
    _attr_name = "Zone Power Budget"
    _attr_device_class = NumberDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_step = POWER_LIMIT_STEP_W
    _attr_native_min_value = 0.0
    _attr_mode = NumberMode.SLIDER

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "power_budget")

    @property
    def extra_restore_state_data(self):
        # A displayed fleet maximum is not an explicit operator budget.
        data = super().extra_restore_state_data
        data.native_value = self.controller.budget_w
        return data

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            value = last.native_value
            if math.isfinite(value) and value >= 0:
                self.controller.budget_w = value

    @property
    def native_max_value(self):
        infos, _ = self.controller._member_infos()
        total = sum(m.max_w for m in infos if m.healthy)
        if self.controller.zone_max_w > 0:
            total = min(total, self.controller.zone_max_w) if total else \
                self.controller.zone_max_w
        return float(total) if total else 100000.0

    @property
    def native_value(self):
        budget = self.controller.budget_w
        if budget is None:
            return self.native_max_value
        return float(budget)

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_budget_w(value)


class ZoneTargetTemp(BridgeOSZoneEntity, RestoreNumber):
    _attr_name = "Zone Target Temperature"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = 0.5
    _attr_native_min_value = 5.0
    _attr_native_max_value = 80.0
    _attr_mode = NumberMode.BOX

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "target_temp")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            if self.native_min_value <= last.native_value <= self.native_max_value:
                self.controller.target_temp_c = last.native_value
                self.controller.target_restored = True

    @property
    def native_value(self):
        return float(self.controller.target_temp_c)

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_target_temp(value)


class ZoneMaxCutoff(BridgeOSZoneEntity, RestoreNumber):
    _attr_name = "Max Room Cutoff Temperature"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = 0.5
    _attr_native_min_value = 10.0
    _attr_native_max_value = 90.0
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:thermometer-alert"

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "max_cutoff")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            if self.native_min_value <= last.native_value <= self.native_max_value:
                self.controller.max_room_cutoff_c = last.native_value

    @property
    def native_value(self):
        return float(self.controller.max_room_cutoff_c)

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_max_cutoff(value)
