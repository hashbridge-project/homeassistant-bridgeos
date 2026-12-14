"""The BridgeOS integration (miner telemetry/control + heating zones).

This integration is exclusively for BridgeOS miners.

Top-level imports are kept free of ``homeassistant`` so the pure-Python core
modules (``scram``, ``api_core``, ``wear_guard``, ``zone_allocator``,
``energy``, ``phase``, ``temperature``) remain importable and unit-testable
under a plain Python interpreter. The Home Assistant entry points import HA
lazily, inside the functions, where they are needed at runtime.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import (
    DOMAIN,
    ENTRY_TYPE_ZONE,
    MINER_PLATFORMS,
    ZONE_PLATFORMS,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    """Set up a BridgeOS miner or heating-zone config entry."""
    from .coordinator import async_setup_miner_entry, async_setup_zone_entry

    hass.data.setdefault(DOMAIN, {})
    if entry.data.get("entry_type") == ENTRY_TYPE_ZONE:
        runtime = await async_setup_zone_entry(hass, entry)
        await hass.config_entries.async_forward_entry_setups(
            entry, list(ZONE_PLATFORMS)
        )
        await runtime.controller.async_start()
    else:
        await async_setup_miner_entry(hass, entry)
        await hass.config_entries.async_forward_entry_setups(
            entry, list(MINER_PLATFORMS)
        )
        # Register the domain-level schedule services once a miner exists.
        from .services import async_setup_services

        async_setup_services(hass)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    """Unload a BridgeOS config entry and tear down its runtime objects."""
    platforms = (
        list(ZONE_PLATFORMS)
        if entry.data.get("entry_type") == ENTRY_TYPE_ZONE
        else list(MINER_PLATFORMS)
    )
    unloaded = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unloaded:
        runtime = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if runtime is not None and hasattr(runtime, "async_shutdown"):
            await runtime.async_shutdown()
        # Remove the schedule services once the last miner entry is gone.
        from .coordinator import BridgeOSMinerRuntime

        store = hass.data.get(DOMAIN, {})
        if not any(isinstance(r, BridgeOSMinerRuntime) for r in store.values()):
            from .services import async_unload_services

            async_unload_services(hass)
    return unloaded


async def _async_reload_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> None:
    """Reload a config entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
