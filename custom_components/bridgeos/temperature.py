"""Reading ambient temperature from a Home Assistant sensor or thermostat.

Pure standard-library logic (plain dicts in, numbers out) so it is unit-testable
without Home Assistant. A heating zone may follow either:

* a plain temperature ``sensor.*`` (numeric state + unit attribute), or
* an existing smart thermostat ``climate.*`` (e.g. Ecobee, Nest, Honeywell,
  Zigbee / Z-Wave / Matter), whose ``state`` is an HVAC mode and whose live
  ambient temperature lives in ``attributes.current_temperature``.

All temperatures are normalised to internal degrees Celsius.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import MAX_LEAD_OFFSET_C, MIN_LEAD_OFFSET_C

UNAVAILABLE_STATES = ("unavailable", "unknown")

# climate HVAC modes that mean "no heat demand" when following a thermostat.
_NO_HEAT_MODES = ("off", "cool", "fan_only", "dry")
_HEAT_MODES = ("heat",)
_DUAL_MODES = ("heat_cool", "auto")


def _is_fahrenheit(unit: Any) -> bool:
    if not isinstance(unit, str):
        return False
    u = unit.strip().lower().replace("°", "")
    return u in ("f", "fahrenheit")


def to_celsius(value: float, unit: Any) -> float:
    """Convert ``value`` (in ``unit``) to Celsius; non-Fahrenheit is unchanged."""
    if _is_fahrenheit(unit):
        return (value - 32.0) * 5.0 / 9.0
    return float(value)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class StateView:
    """A minimal, framework-free view of a Home Assistant state."""

    domain: str
    state: str | None
    attributes: dict

    @property
    def unavailable(self) -> bool:
        return self.state is None or self.state in UNAVAILABLE_STATES


def read_ambient_c(view: StateView, *, system_unit: Any = "°C") -> float | None:
    """Return the live ambient temperature in Celsius, or ``None``.

    For ``sensor.*`` the numeric state is parsed and the entity's own
    ``unit_of_measurement`` wins (falling back to the HA system unit). For
    ``climate.*`` the ambient temperature is read from ``current_temperature``
    using the entity's unit attribute or the HA system unit.
    """
    if view.unavailable:
        return None
    attrs = view.attributes or {}
    if view.domain == "climate":
        raw = attrs.get("current_temperature")
        value = _coerce_float(raw)
        if value is None:
            return None
        unit = attrs.get("temperature_unit") or system_unit
        return to_celsius(value, unit)
    # sensor.* (or any numeric-state entity)
    value = _coerce_float(view.state)
    if value is None:
        return None
    unit = attrs.get("unit_of_measurement") or system_unit
    return to_celsius(value, unit)


@dataclass(frozen=True)
class FollowResult:
    """Outcome of reading an upstream thermostat in follow-setpoint mode."""

    available: bool
    demand_zero: bool
    target_c: float | None


def clamp_lead_offset(offset_c: float) -> float:
    """Clamp the lead offset to its configured range."""
    return max(MIN_LEAD_OFFSET_C, min(MAX_LEAD_OFFSET_C, float(offset_c)))


def follow_setpoint_c(view: StateView, lead_offset_c: float,
                      *, system_unit: Any = "°C") -> FollowResult:
    """Compute the effective target when following an upstream ``climate.*``.

    * ``off`` / ``cool`` / ``fan_only`` / ``dry`` -> zero heat demand (park).
    * ``heat`` -> ``attributes.temperature + lead_offset``.
    * ``heat_cool`` / ``auto`` -> ``(target_temp_low or temperature) + offset``.
    * unavailable / unknown -> not available (zone fail-safe policy applies).
    """
    if view.domain != "climate" or view.unavailable:
        return FollowResult(available=False, demand_zero=False, target_c=None)

    offset = clamp_lead_offset(lead_offset_c)
    attrs = view.attributes or {}
    unit = attrs.get("temperature_unit") or system_unit
    mode = (view.state or "").lower()

    if mode in _NO_HEAT_MODES:
        return FollowResult(available=True, demand_zero=True, target_c=None)

    if mode in _HEAT_MODES:
        target = _coerce_float(attrs.get("temperature"))
    elif mode in _DUAL_MODES:
        target = _coerce_float(attrs.get("target_temp_low"))
        if target is None:
            target = _coerce_float(attrs.get("temperature"))
    else:
        # Unknown mode: be conservative and treat as no demand.
        return FollowResult(available=True, demand_zero=True, target_c=None)

    if target is None:
        return FollowResult(available=False, demand_zero=False, target_c=None)
    return FollowResult(
        available=True,
        demand_zero=False,
        target_c=to_celsius(target, unit) + offset,
    )
