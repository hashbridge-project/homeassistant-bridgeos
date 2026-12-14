"""Domain-level schedule services for BridgeOS miners.

Registers the four ``bridgeos.*`` schedule services once (idempotently) and
removes them when the last miner entry unloads. Each service resolves its
target (``config_entry_id`` / ``device_id`` / ``entity_id``) to one or more
Admin-tier miner coordinators and refuses a read-only (Viewer / Open-Read) or
non-miner target with a clear error.

This module imports Home Assistant, so it is only imported lazily from the
entry-point functions -- never at the top level of ``__init__`` -- keeping the
pure-Python core importable under a plain interpreter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .api_core import BridgeOSApiError
from .const import DOMAIN
from .schedules import ScheduleError

if TYPE_CHECKING:
    from .coordinator import BridgeOSDataCoordinator

SERVICE_SET_SCHEDULES = "set_schedules"
SERVICE_UPSERT_RULE = "upsert_schedule_rule"
SERVICE_DELETE_RULE = "delete_schedule_rule"
SERVICE_SKIP = "skip_schedule"

ALL_SERVICES = (
    SERVICE_SET_SCHEDULES,
    SERVICE_UPSERT_RULE,
    SERVICE_DELETE_RULE,
    SERVICE_SKIP,
)

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DEVICE_ID = "device_id"
ATTR_ENTITY_ID = "entity_id"
ATTR_SCHEDULES = "schedules"
ATTR_RULE = "rule"
ATTR_RULE_ID = "rule_id"

# Top-level schedule-document keys an upsert may also set alongside a rule.
_TOP_LEVEL_KEYS = (
    "enabled",
    "tz",
    "fallback_on_unsynced_clock",
    "safe_cap_w",
    "resume_bypass_delay",
)

_TARGET_SCHEMA = {
    vol.Optional(ATTR_CONFIG_ENTRY_ID): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional(ATTR_ENTITY_ID): vol.All(cv.ensure_list, [cv.string]),
}

_SET_SCHEDULES_SCHEMA = vol.Schema({
    **_TARGET_SCHEMA,
    vol.Required(ATTR_SCHEDULES): dict,
})

_UPSERT_SCHEMA = vol.Schema({
    **_TARGET_SCHEMA,
    vol.Required(ATTR_RULE): dict,
    vol.Optional("enabled"): cv.boolean,
    vol.Optional("tz"): cv.string,
    vol.Optional("fallback_on_unsynced_clock"): cv.string,
    vol.Optional("safe_cap_w"): vol.Any(None, vol.Coerce(float)),
    vol.Optional("resume_bypass_delay"): cv.boolean,
})

_DELETE_SCHEMA = vol.Schema({
    **_TARGET_SCHEMA,
    vol.Required(ATTR_RULE_ID): vol.All(vol.Coerce(int), vol.Range(min=1)),
})

_SKIP_SCHEMA = vol.Schema(_TARGET_SCHEMA)


def _resolve_coordinators(hass: HomeAssistant,
                          call: ServiceCall) -> list["BridgeOSDataCoordinator"]:
    """Resolve the call's target to Admin-tier miner coordinators.

    Raises :class:`ServiceValidationError` when no target is given or a target
    resolves to a read-only (Viewer / Open-Read) or non-miner entry, so the
    caller sees exactly why nothing ran instead of a silent no-op.
    """
    from .coordinator import BridgeOSMinerRuntime, BridgeOSZoneRuntime

    store = hass.data.get(DOMAIN, {})
    data = call.data
    entry_ids: list[str] = []
    for key in (ATTR_CONFIG_ENTRY_ID,):
        entry_ids.extend(data.get(key, []))
    dev_reg = dr.async_get(hass)
    for device_id in data.get(ATTR_DEVICE_ID, []):
        device = dev_reg.async_get(device_id)
        if device is None:
            raise ServiceValidationError(f"unknown device id: {device_id}")
        for entry_id in device.config_entries:
            if entry_id in store:
                entry_ids.append(entry_id)
    ent_reg = er.async_get(hass)
    for entity_id in data.get(ATTR_ENTITY_ID, []):
        entity = ent_reg.async_get(entity_id)
        if entity is None or entity.config_entry_id is None:
            raise ServiceValidationError(f"unknown entity id: {entity_id}")
        entry_ids.append(entity.config_entry_id)

    if not entry_ids:
        raise ServiceValidationError(
            "a target config_entry_id, device_id or entity_id is required")

    coordinators: list["BridgeOSDataCoordinator"] = []
    seen: set[str] = set()
    for entry_id in entry_ids:
        if entry_id in seen:
            continue
        seen.add(entry_id)
        runtime = store.get(entry_id)
        if isinstance(runtime, BridgeOSZoneRuntime):
            raise ServiceValidationError(
                f"{entry_id} is a BridgeOS zone, not a miner")
        if not isinstance(runtime, BridgeOSMinerRuntime):
            raise ServiceValidationError(
                f"{entry_id} is not a configured BridgeOS miner")
        if runtime.read_only:
            raise ServiceValidationError(
                f"{runtime.mac} is read-only (Viewer / Open-Read); schedule "
                "writes need Admin access")
        coordinators.append(runtime.coordinator)
    return coordinators


async def _run_on_each(coordinators, make_coro) -> None:
    """Run an async op on each coordinator; collect failures into one error."""
    errors: list[str] = []
    for coordinator in coordinators:
        try:
            await make_coro(coordinator)
        except (BridgeOSApiError, ScheduleError) as err:
            errors.append(f"{coordinator.stable_id}: {err}")
    if errors:
        raise HomeAssistantError("; ".join(errors))


async def _async_set_schedules(hass: HomeAssistant, call: ServiceCall) -> None:
    coordinators = _resolve_coordinators(hass, call)
    document = call.data[ATTR_SCHEDULES]
    await _run_on_each(coordinators, lambda c: c.async_set_schedules(document))


async def _async_upsert_rule(hass: HomeAssistant, call: ServiceCall) -> None:
    coordinators = _resolve_coordinators(hass, call)
    rule = call.data[ATTR_RULE]
    overrides = {k: call.data[k] for k in _TOP_LEVEL_KEYS if k in call.data}
    await _run_on_each(
        coordinators,
        lambda c: c.async_upsert_schedule_rule(rule, **overrides),
    )


async def _async_delete_rule(hass: HomeAssistant, call: ServiceCall) -> None:
    coordinators = _resolve_coordinators(hass, call)
    rule_id = call.data[ATTR_RULE_ID]
    await _run_on_each(coordinators, lambda c: c.async_delete_schedule_rule(rule_id))


async def _async_skip(hass: HomeAssistant, call: ServiceCall) -> None:
    coordinators = _resolve_coordinators(hass, call)
    await _run_on_each(coordinators, lambda c: c.async_skip_schedule())


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the schedule services once (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_SKIP):
        return

    hass.services.async_register(
        DOMAIN, SERVICE_SET_SCHEDULES,
        lambda call: _async_set_schedules(hass, call),
        schema=_SET_SCHEDULES_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_UPSERT_RULE,
        lambda call: _async_upsert_rule(hass, call),
        schema=_UPSERT_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_DELETE_RULE,
        lambda call: _async_delete_rule(hass, call),
        schema=_DELETE_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SKIP,
        lambda call: _async_skip(hass, call),
        schema=_SKIP_SCHEMA)


def async_unload_services(hass: HomeAssistant) -> None:
    """Remove the schedule services (called when the last miner unloads)."""
    for name in ALL_SERVICES:
        if hass.services.has_service(DOMAIN, name):
            hass.services.async_remove(DOMAIN, name)
