"""Sensor platform: per-miner telemetry, kWh energy, and zone aggregates."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api_core import cooling_type as _cooling_type
from .api_core import redact_pool_url
from .const import DOMAIN, ENTRY_TYPE_ZONE, MINER_PHASES
from .coordinator import BridgeOSMinerRuntime, BridgeOSZoneRuntime
from .energy import EnergyIntegrator
from .entity import BridgeOSMinerEntity, BridgeOSZoneEntity, _get
from .phase import derive_phase
from .schedules import SCHEDULE_STATUS_OPTIONS, extract_schedule_state

UNIT_THS = "TH/s"
UNIT_JTH = "J/TH"
UNIT_RPM = "RPM"


@dataclass(frozen=True, kw_only=True)
class BridgeOSSensorDesc(SensorEntityDescription):
    value_fn: Callable[[dict], Any] = lambda _s: None


def _active_pool(snap: dict) -> Optional[str]:
    pools = snap.get("pools")
    if isinstance(pools, list):
        for pool in pools:
            if isinstance(pool, dict) and pool.get("active"):
                return redact_pool_url(pool.get("url"))
    return None


def _shares(snap: dict, field: str) -> Optional[int]:
    pools = snap.get("pools")
    if not isinstance(pools, list):
        return None
    total = 0
    seen = False
    for pool in pools:
        if isinstance(pool, dict) and isinstance(pool.get(field), int):
            total += pool[field]
            seen = True
    return total if seen else None


def _pacing_mhz(snap: dict) -> Optional[float]:
    boards = snap.get("hashboards")
    freqs = []
    if isinstance(boards, list):
        for b in boards:
            if isinstance(b, dict) and isinstance(b.get("freq_mhz"), (int, float)):
                freqs.append(float(b["freq_mhz"]))
    if freqs:
        return round(max(freqs), 3)
    return None


MINER_SENSORS: tuple[BridgeOSSensorDesc, ...] = (
    BridgeOSSensorDesc(
        key="status", name="Miner Status", icon="mdi:state-machine",
        device_class=SensorDeviceClass.ENUM, options=list(MINER_PHASES),
        value_fn=lambda s: derive_phase(s),
    ),
    BridgeOSSensorDesc(
        key="hashrate_1m", name="Hashrate (1m)", native_unit_of_measurement=UNIT_THS,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
        value_fn=lambda s: _get(s, "hashrate", "window_1m_ths"),
    ),
    BridgeOSSensorDesc(
        key="hashrate_15m", name="Hashrate (15m)", native_unit_of_measurement=UNIT_THS,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
        value_fn=lambda s: _get(s, "hashrate", "window_15m_ths"),
    ),
    BridgeOSSensorDesc(
        key="power", name="Power Draw",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: _get(s, "power", "watts"),
    ),
    BridgeOSSensorDesc(
        key="efficiency", name="Efficiency", native_unit_of_measurement=UNIT_JTH,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: _get(s, "power", "efficiency_nonce_jth"),
    ),
    BridgeOSSensorDesc(
        key="inlet_temp", name="Inlet Temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: _get(s, "cooling", "inlet_c"),
    ),
    BridgeOSSensorDesc(
        key="outlet_temp", name="Outlet Temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: _get(s, "cooling", "outlet_c"),
    ),
    BridgeOSSensorDesc(
        key="board_max_temp", name="Board Max Temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: _get(s, "cooling", "pcb_max_c"),
    ),
    BridgeOSSensorDesc(
        key="fan_duty", name="Fan Duty", native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=0,
        value_fn=lambda s: _get(s, "cooling", "fan_duty_pct"),
    ),
    BridgeOSSensorDesc(
        key="bus_voltage", name="Bus Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=3,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: _get(s, "tuner", "bus_v_readback"),
    ),
    BridgeOSSensorDesc(
        key="pacing_freq", name="Pacing Frequency",
        native_unit_of_measurement=UnitOfFrequency.MEGAHERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC, value_fn=_pacing_mhz,
    ),
    BridgeOSSensorDesc(
        key="accepted_shares", name="Accepted Shares",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: _shares(s, "accepted"),
    ),
    BridgeOSSensorDesc(
        key="rejected_shares", name="Rejected Shares",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: _shares(s, "rejected"),
    ),
    BridgeOSSensorDesc(
        key="active_pool", name="Active Pool", icon="mdi:pickaxe",
        entity_category=EntityCategory.DIAGNOSTIC, value_fn=_active_pool,
    ),
    BridgeOSSensorDesc(
        key="cooling_type", name="Cooling", icon="mdi:snowflake-thermometer",
        entity_category=EntityCategory.DIAGNOSTIC, value_fn=_cooling_type,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        _add_zone_sensors(entry, runtime, async_add_entities)
        return
    _add_miner_sensors(entry, runtime, async_add_entities)


def _add_miner_sensors(entry, runtime: BridgeOSMinerRuntime,
                       async_add_entities: AddEntitiesCallback) -> None:
    entities: list[SensorEntity] = [
        BridgeOSMinerSensor(runtime, desc) for desc in MINER_SENSORS
    ]
    entities.append(BridgeOSEnergySensor(runtime))

    snap = runtime.coordinator.data or {}
    # Schedule sensors (Admin & Viewer): only where the firmware attached a
    # /v1/schedules document to the snapshot.
    if isinstance(snap.get("schedules_doc"), dict):
        entities.append(ScheduleStatusSensor(runtime))
        entities.append(NextScheduleTransitionSensor(runtime))
    # Per-fan RPM sensors.
    fans = _get(snap, "cooling", "fans")
    if isinstance(fans, list):
        for idx in range(len(fans)):
            entities.append(BridgeOSFanSensor(runtime, idx))
    # Per-hashboard diagnostics.
    boards = snap.get("hashboards")
    if isinstance(boards, list):
        for idx in range(len(boards)):
            entities.append(BridgeOSBoardHashrateSensor(runtime, idx))
            entities.append(BridgeOSBoardTempSensor(runtime, idx))
    async_add_entities(entities)


class BridgeOSMinerSensor(BridgeOSMinerEntity, SensorEntity):
    def __init__(self, runtime, description: BridgeOSSensorDesc) -> None:
        super().__init__(runtime, description.key)
        self.entity_description = description

    @property
    def native_value(self):
        return self.entity_description.value_fn(self._snapshot)


class BridgeOSFanSensor(BridgeOSMinerEntity, SensorEntity):
    _attr_native_unit_of_measurement = UNIT_RPM
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime, index: int) -> None:
        super().__init__(runtime, f"fan_{index + 1}_rpm")
        self._index = index
        self._attr_name = f"Fan {index + 1} Speed"
        self._attr_icon = "mdi:fan"

    @property
    def native_value(self):
        fans = self.snap("cooling", "fans")
        if isinstance(fans, list) and self._index < len(fans):
            fan = fans[self._index]
            if isinstance(fan, dict):
                return fan.get("rpm")
        return None


class BridgeOSBoardHashrateSensor(BridgeOSMinerEntity, SensorEntity):
    _attr_native_unit_of_measurement = UNIT_THS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 2

    def __init__(self, runtime, index: int) -> None:
        super().__init__(runtime, f"board_{index}_hashrate")
        self._index = index
        self._attr_name = f"Board {index} Hashrate"

    def _board(self):
        boards = self.snap("hashboards")
        if isinstance(boards, list) and self._index < len(boards):
            return boards[self._index]
        return None

    @property
    def native_value(self):
        board = self._board()
        return board.get("hashrate_ths") if isinstance(board, dict) else None

    @property
    def extra_state_attributes(self):
        board = self._board()
        if not isinstance(board, dict):
            return None
        return {
            "serial": board.get("serial"),
            "hw_errors": board.get("hw_errors"),
            "chips_detected": board.get("chips_detected"),
            "chips_expected": board.get("chips_expected"),
        }


class BridgeOSBoardTempSensor(BridgeOSMinerEntity, SensorEntity):
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(self, runtime, index: int) -> None:
        super().__init__(runtime, f"board_{index}_outlet_temp")
        self._index = index
        self._attr_name = f"Board {index} Outlet Temp"

    @property
    def native_value(self):
        boards = self.snap("hashboards")
        if isinstance(boards, list) and self._index < len(boards):
            board = boards[self._index]
            if isinstance(board, dict):
                temps = board.get("temps")
                if isinstance(temps, dict):
                    return temps.get("outlet_c")
        return None


class BridgeOSEnergySensor(BridgeOSMinerEntity, RestoreSensor):
    """Integrates power draw into a restored, monotonic kWh total."""

    _attr_name = "Energy Consumed"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 3

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "energy")
        self._integrator = EnergyIntegrator()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self._integrator.restore(float(last.native_value))
            except (TypeError, ValueError):
                pass
        self._integrate()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._integrate()
        super()._handle_coordinator_update()

    def _integrate(self) -> None:
        now = self.coordinator.hass.loop.time()
        phase = derive_phase(self._snapshot,
                             stale=not self.coordinator.last_update_success)
        watts = self.snap("power", "watts")
        if phase == "hashing" and isinstance(watts, (int, float)):
            self._integrator.add_sample(now, float(watts))
        else:
            # Non-hashing / stale: close the window so the gap is not integrated.
            self._integrator.add_sample(now, None)

    @property
    def native_value(self):
        return round(self._integrator.total_kwh, 6)


class ScheduleStatusSensor(BridgeOSMinerEntity, SensorEntity):
    """The miner's live schedule state, with the full document as attributes."""

    _attr_name = "Schedule Status"
    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(SCHEDULE_STATUS_OPTIONS)

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "schedule_status")

    @property
    def native_value(self):
        return extract_schedule_state(self._snapshot).status

    @property
    def extra_state_attributes(self):
        doc = self.snap("schedules_doc")
        if not isinstance(doc, dict):
            return None
        status = doc.get("status") if isinstance(doc.get("status"), dict) else {}
        clock = status.get("clock") if isinstance(status.get("clock"), dict) else {}
        state = extract_schedule_state(self._snapshot)
        return {
            "revision": doc.get("revision"),
            "enabled": doc.get("enabled"),
            "tz": doc.get("tz"),
            "fallback_on_unsynced_clock": doc.get("fallback_on_unsynced_clock"),
            "safe_cap_w": doc.get("safe_cap_w"),
            "resume_bypass_delay": doc.get("resume_bypass_delay"),
            "active_rule": status.get("active_rule"),
            "active_rule_name": state.active_rule_name,
            "effective_action": status.get("effective_action"),
            "power_window_w": status.get("power_window_w"),
            "suppressed_by": status.get("suppressed_by"),
            "skip_until_unix": status.get("skip_until_unix"),
            "clock_state": clock.get("state"),
            "next_transitions": status.get("next_transitions"),
            "rules": doc.get("rules"),
        }


class NextScheduleTransitionSensor(BridgeOSMinerEntity, SensorEntity):
    """When the schedule next changes state, from ``next_transitions[0]``."""

    _attr_name = "Next Schedule Transition"
    _attr_icon = "mdi:calendar-arrow-right"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "next_schedule_transition")

    @property
    def native_value(self):
        unix = extract_schedule_state(self._snapshot).next_transition_unix
        if unix is None:
            return None
        try:
            return datetime.fromtimestamp(float(unix), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None


# --- Zone aggregate sensors --------------------------------------------------
def _add_zone_sensors(entry, runtime: BridgeOSZoneRuntime,
                      async_add_entities: AddEntitiesCallback) -> None:
    zone_name = runtime.controller.entry.title or "BridgeOS Zone"
    async_add_entities([
        ZoneAggregateSensor(runtime, entry.entry_id, zone_name, "power",
                            "Zone Heat / Power Output", UnitOfPower.WATT,
                            SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT,
                            lambda a: a["power_w"], 0),
        ZoneAggregateSensor(runtime, entry.entry_id, zone_name, "hashrate",
                            "Zone Hashrate", UNIT_THS, None,
                            SensorStateClass.MEASUREMENT,
                            lambda a: a["hashrate_ths"], 2),
        ZoneAggregateSensor(runtime, entry.entry_id, zone_name, "efficiency",
                            "Zone Efficiency", UNIT_JTH, None,
                            SensorStateClass.MEASUREMENT,
                            lambda a: a["efficiency_jth"], 1),
        ZoneAggregateSensor(runtime, entry.entry_id, zone_name, "active_miners",
                            "Zone Active Miners", None, None,
                            SensorStateClass.MEASUREMENT,
                            lambda a: a["active_miners"], 0),
        ZoneEnergySensor(runtime, entry.entry_id, zone_name),
    ])


class ZoneAggregateSensor(BridgeOSZoneEntity, SensorEntity):
    def __init__(self, runtime, entry_id, zone_name, key, name, unit,
                 device_class, state_class, value_fn, precision) -> None:
        super().__init__(runtime, entry_id, zone_name, key)
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._value_fn = value_fn
        self._attr_suggested_display_precision = precision

    @property
    def native_value(self):
        value = self._value_fn(self.controller.aggregates())
        if value is None:
            return None
        return round(value, self._attr_suggested_display_precision or 0)


class ZoneEnergySensor(BridgeOSZoneEntity, RestoreSensor):
    _attr_name = "Zone Energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 3

    def __init__(self, runtime, entry_id, zone_name) -> None:
        super().__init__(runtime, entry_id, zone_name, "energy")
        self._integrator = EnergyIntegrator(gap_pause_s=120.0)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self._integrator.restore(float(last.native_value))
            except (TypeError, ValueError):
                pass

    @callback
    def async_write_ha_state(self) -> None:  # type: ignore[override]
        import time
        agg = self.controller.aggregates()
        power = agg.get("power_w")
        if power and agg.get("active_miners"):
            self._integrator.add_sample(time.monotonic(), float(power))
        else:
            self._integrator.add_sample(time.monotonic(), None)
        super().async_write_ha_state()

    @property
    def native_value(self):
        return round(self._integrator.total_kwh, 6)
