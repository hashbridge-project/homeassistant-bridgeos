"""Config and options flows for BridgeOS miners and heating zones."""

from __future__ import annotations

from typing import Any, Optional

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.device_registry import format_mac

from .api import build_client
from .api_core import (
    AuthFailed,
    BridgeOSApiError,
    CannotConnect,
    NotBridgeOSDeviceError,
    coerce_port as _coerce_port,
    normalize_mac,
)
from .const import (
    AUTH_TIER_ADMIN,
    AUTH_TIER_OPEN_READ,
    AUTH_TIER_VIEWER,
    CONF_AUTH_TIER,
    CONF_BASE_URL,
    CONF_ENTRY_TYPE,
    CONF_FOLLOW_CLIMATE_SETPOINT,
    CONF_HOST,
    CONF_LEAD_OFFSET_C,
    CONF_MAC,
    CONF_MAX_ROOM_CUTOFF_C,
    CONF_PASSWORD,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    CONF_REGULATION_MODE,
    CONF_SENSOR_STALE_TIMEOUT,
    CONF_SENSOR_UNAVAILABLE_POLICY,
    CONF_TEMPERATURE_ENTITY,
    CONF_USE_TLS,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_VIEWER_KEY,
    CONF_WEAR_DEADBAND,
    CONF_WEAR_MIN_INTERVAL,
    CONF_ZONE_MAX_W,
    CONF_ZONE_MEMBERS,
    CONF_ZONE_NAME,
    DEFAULT_LEAD_OFFSET_C,
    DEFAULT_MAX_ROOM_CUTOFF_AIR_C,
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_SENSOR_STALE_TIMEOUT_S,
    DEFAULT_USERNAME,
    DEFAULT_WEAR_DEADBAND_W,
    DEFAULT_WEAR_MIN_INTERVAL_S,
    DOMAIN,
    ENTRY_TYPE_MINER,
    ENTRY_TYPE_ZONE,
    MAX_LEAD_OFFSET_C,
    MAX_POLL_INTERVAL_S,
    MIN_LEAD_OFFSET_C,
    MIN_POLL_INTERVAL_S,
    REGULATION_MODES,
    REGULATION_THROTTLE_THEN_CURTAIL,
    SENSOR_POLICIES,
)
from .scram import is_valid_viewer_key
from .zone_allocator import find_membership_conflict


def _regulation_selector():
    return selector.SelectSelector(selector.SelectSelectorConfig(
        options=list(REGULATION_MODES), translation_key="regulation_mode"))


def _base_url(host: str, port, use_tls: bool) -> str:
    scheme = "https" if use_tls else "http"
    port = _coerce_port(port)
    if port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


async def _validate(hass, data: dict) -> dict:
    """Validate connectivity, auth, and BridgeOS identity. Returns the system doc.

    For protected tiers the ``/v1/system`` doc is re-fetched AFTER authenticating
    so it carries the real MAC (anonymous ``/v1/system`` redacts it); the entry
    is then bound to that MAC rather than a host fallback.
    """
    client = build_client(hass, data, tier=data[CONF_AUTH_TIER])
    system = await client.validate_identity()
    if data[CONF_AUTH_TIER] == AUTH_TIER_ADMIN:
        await client.login_admin()
        system = await client.get_system()
    elif data[CONF_AUTH_TIER] == AUTH_TIER_VIEWER:
        await client.verify_viewer_key()
        system = await client.get_system()
    return system


class BridgeOSConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}

    # ---- entry-point menu ---------------------------------------------------
    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="user", menu_options=["miner", "zone"])

    # ---- DHCP discovery -----------------------------------------------------
    async def async_step_dhcp(self, discovery_info) -> ConfigFlowResult:
        mac = format_mac(discovery_info.macaddress)
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()
        self._discovered = {
            CONF_HOST: discovery_info.ip,
            CONF_MAC: mac,
            "hostname": discovery_info.hostname,
        }
        self.context["title_placeholders"] = {
            "name": discovery_info.hostname or discovery_info.ip}
        return await self.async_step_miner()

    # ---- miner setup --------------------------------------------------------
    async def async_step_miner(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST]
            use_tls = user_input.get(CONF_USE_TLS, False)
            port = _coerce_port(user_input.get(CONF_PORT))
            tier = user_input[CONF_AUTH_TIER]
            data = {
                CONF_ENTRY_TYPE: ENTRY_TYPE_MINER,
                CONF_HOST: host,
                CONF_PORT: port,
                CONF_USE_TLS: use_tls,
                CONF_VERIFY_SSL: user_input.get(CONF_VERIFY_SSL, True),
                CONF_BASE_URL: _base_url(host, port, use_tls),
                CONF_AUTH_TIER: tier,
                CONF_USERNAME: user_input.get(CONF_USERNAME, DEFAULT_USERNAME),
                CONF_PASSWORD: user_input.get(CONF_PASSWORD),
                CONF_VIEWER_KEY: user_input.get(CONF_VIEWER_KEY),
            }
            if tier == AUTH_TIER_VIEWER and not is_valid_viewer_key(
                    data.get(CONF_VIEWER_KEY) or ""):
                errors[CONF_VIEWER_KEY] = "invalid_viewer_key"
            elif tier == AUTH_TIER_ADMIN and not data.get(CONF_PASSWORD):
                errors[CONF_PASSWORD] = "password_required"
            else:
                try:
                    system = await _validate(self.hass, data)
                except NotBridgeOSDeviceError:
                    return self.async_abort(reason="not_bridgeos_device")
                except AuthFailed:
                    errors["base"] = "invalid_auth"
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except BridgeOSApiError:
                    errors["base"] = "cannot_connect"
                else:
                    # Prefer a real, strictly-validated MAC (from /v1/system,
                    # which is redacted under Open-Read, or from DHCP). The
                    # host-typed fallback is for Open-Read ONLY; Admin/Viewer
                    # must bind to a real MAC so a DHCP IP swap can never
                    # attribute another miner's telemetry/controls to this entry.
                    raw_mac = system.get("mac") or self._discovered.get(CONF_MAC)
                    valid_mac = normalize_mac(raw_mac) if raw_mac else None
                    unique_id: Optional[str]
                    if valid_mac:
                        unique_id = valid_mac
                    elif tier == AUTH_TIER_OPEN_READ:
                        unique_id = f"host:{host}:{_coerce_port(port) or ''}"
                    else:
                        errors["base"] = "mac_required"
                        unique_id = None
                    if unique_id is not None:
                        data[CONF_MAC] = unique_id
                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_configured()
                        title = system.get("hostname") or system.get(
                            "model_name") or f"BridgeOS {unique_id}"
                        return self.async_create_entry(title=title, data=data)

        suggested_host = self._discovered.get(CONF_HOST, "")
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=suggested_host): str,
            vol.Optional(CONF_PORT): selector.NumberSelector(
                selector.NumberSelectorConfig(min=1, max=65535,
                                              mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_USE_TLS, default=False): bool,
            vol.Optional(CONF_VERIFY_SSL, default=True): bool,
            vol.Required(CONF_AUTH_TIER, default=AUTH_TIER_ADMIN):
                selector.SelectSelector(selector.SelectSelectorConfig(
                    options=[AUTH_TIER_ADMIN, AUTH_TIER_VIEWER,
                             AUTH_TIER_OPEN_READ],
                    translation_key="auth_tier")),
            vol.Optional(CONF_USERNAME, default=DEFAULT_USERNAME): str,
            vol.Optional(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(
                    type=selector.TextSelectorType.PASSWORD)),
            vol.Optional(CONF_VIEWER_KEY): str,
        })
        return self.async_show_form(
            step_id="miner", data_schema=schema, errors=errors)

    # ---- zone setup ---------------------------------------------------------
    def _miner_choices(self) -> dict[str, str]:
        # Only Admin-tier miners may join a zone: read-only Viewer / Open-Read
        # entries cannot execute curtail or set_power_limit.
        choices: dict[str, str] = {}
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_MINER) != ENTRY_TYPE_MINER:
                continue
            if entry.data.get(CONF_AUTH_TIER) != AUTH_TIER_ADMIN:
                continue
            choices[entry.entry_id] = entry.title
        return choices

    def _other_zone_members(self, exclude_entry_id=None) -> dict[str, list[str]]:
        others: dict[str, list[str]] = {}
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == exclude_entry_id:
                continue
            if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ZONE:
                others[entry.entry_id] = list(
                    entry.options.get(CONF_ZONE_MEMBERS,
                                      entry.data.get(CONF_ZONE_MEMBERS, [])))
        return others

    async def async_step_zone(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        choices = self._miner_choices()
        if not choices:
            return self.async_abort(reason="no_miners")

        if user_input is not None:
            members = user_input[CONF_ZONE_MEMBERS]
            conflict = find_membership_conflict(
                members, self._other_zone_members())
            if conflict:
                errors[CONF_ZONE_MEMBERS] = "member_in_other_zone"
            if not errors:
                data = {
                    CONF_ENTRY_TYPE: ENTRY_TYPE_ZONE,
                    CONF_ZONE_NAME: user_input[CONF_ZONE_NAME],
                    CONF_ZONE_MEMBERS: members,
                    CONF_TEMPERATURE_ENTITY:
                        user_input.get(CONF_TEMPERATURE_ENTITY),
                    CONF_ZONE_MAX_W: user_input.get(CONF_ZONE_MAX_W, 0),
                    CONF_REGULATION_MODE: user_input.get(
                        CONF_REGULATION_MODE, REGULATION_THROTTLE_THEN_CURTAIL),
                    CONF_MAX_ROOM_CUTOFF_C: user_input.get(
                        CONF_MAX_ROOM_CUTOFF_C, DEFAULT_MAX_ROOM_CUTOFF_AIR_C),
                    CONF_FOLLOW_CLIMATE_SETPOINT: user_input.get(
                        CONF_FOLLOW_CLIMATE_SETPOINT, False),
                    CONF_LEAD_OFFSET_C: user_input.get(
                        CONF_LEAD_OFFSET_C, DEFAULT_LEAD_OFFSET_C),
                }
                return self.async_create_entry(
                    title=user_input[CONF_ZONE_NAME], data=data)

        schema = vol.Schema({
            vol.Required(CONF_ZONE_NAME): str,
            vol.Required(CONF_ZONE_MEMBERS): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[selector.SelectOptionDict(value=k, label=v)
                             for k, v in choices.items()],
                    multiple=True)),
            vol.Optional(CONF_TEMPERATURE_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "climate"])),
            vol.Optional(CONF_REGULATION_MODE, default=REGULATION_THROTTLE_THEN_CURTAIL):
                _regulation_selector(),
            vol.Optional(CONF_ZONE_MAX_W, default=0): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=200000, step=10,
                                              mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_MAX_ROOM_CUTOFF_C,
                         default=DEFAULT_MAX_ROOM_CUTOFF_AIR_C):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=10, max=90, step=0.5,
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_FOLLOW_CLIMATE_SETPOINT, default=False): bool,
            vol.Optional(CONF_LEAD_OFFSET_C, default=DEFAULT_LEAD_OFFSET_C):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=MIN_LEAD_OFFSET_C, max=MAX_LEAD_OFFSET_C, step=0.1,
                    mode=selector.NumberSelectorMode.BOX)),
        })
        return self.async_show_form(
            step_id="zone", data_schema=schema, errors=errors)

    # ---- reauth -------------------------------------------------------------
    async def async_step_reauth(self, entry_data) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        is_viewer = entry.data.get(CONF_AUTH_TIER) == AUTH_TIER_VIEWER
        if user_input is not None:
            if is_viewer:
                key = (user_input.get(CONF_VIEWER_KEY) or "").strip()
                data = {**entry.data, CONF_VIEWER_KEY: key}
            else:
                data = {**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            if is_viewer and not is_valid_viewer_key(
                    data.get(CONF_VIEWER_KEY) or ""):
                errors[CONF_VIEWER_KEY] = "invalid_viewer_key"
            else:
                try:
                    await _validate(self.hass, data)
                except NotBridgeOSDeviceError:
                    return self.async_abort(reason="not_bridgeos_device")
                except AuthFailed:
                    errors["base"] = "invalid_auth"
                except (CannotConnect, BridgeOSApiError):
                    errors["base"] = "cannot_connect"
                else:
                    return self.async_update_reload_and_abort(entry, data=data)
        if is_viewer:
            schema = vol.Schema({vol.Required(CONF_VIEWER_KEY): str})
        else:
            schema = vol.Schema({
                vol.Required(CONF_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD)),
            })
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return BridgeOSOptionsFlow()


class BridgeOSOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ZONE:
            return await self.async_step_zone_options()
        return await self.async_step_miner_options()

    def _cur(self, key, default):
        entry = self.config_entry
        if key in entry.options:
            return entry.options[key]
        return entry.data.get(key, default)

    async def async_step_miner_options(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        schema = vol.Schema({
            vol.Optional(CONF_POLL_INTERVAL, default=self._cur(
                CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_S)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=MIN_POLL_INTERVAL_S, max=MAX_POLL_INTERVAL_S, step=1,
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_WEAR_MIN_INTERVAL, default=self._cur(
                CONF_WEAR_MIN_INTERVAL, DEFAULT_WEAR_MIN_INTERVAL_S)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=0, max=3600, step=1,
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_WEAR_DEADBAND, default=self._cur(
                CONF_WEAR_DEADBAND, DEFAULT_WEAR_DEADBAND_W)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=0, max=1000, step=1,
                    mode=selector.NumberSelectorMode.BOX)),
        })
        return self.async_show_form(step_id="miner_options", data_schema=schema)

    async def async_step_zone_options(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        schema = vol.Schema({
            vol.Optional(CONF_REGULATION_MODE, default=self._cur(
                CONF_REGULATION_MODE, REGULATION_THROTTLE_THEN_CURTAIL)):
                _regulation_selector(),
            vol.Optional(CONF_SENSOR_UNAVAILABLE_POLICY, default=self._cur(
                CONF_SENSOR_UNAVAILABLE_POLICY, SENSOR_POLICIES[0])):
                selector.SelectSelector(selector.SelectSelectorConfig(
                    options=list(SENSOR_POLICIES),
                    translation_key="sensor_policy")),
            vol.Optional(CONF_SENSOR_STALE_TIMEOUT, default=self._cur(
                CONF_SENSOR_STALE_TIMEOUT, DEFAULT_SENSOR_STALE_TIMEOUT_S)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=0, max=86400, step=30,
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_FOLLOW_CLIMATE_SETPOINT, default=self._cur(
                CONF_FOLLOW_CLIMATE_SETPOINT, False)): bool,
            vol.Optional(CONF_LEAD_OFFSET_C, default=self._cur(
                CONF_LEAD_OFFSET_C, DEFAULT_LEAD_OFFSET_C)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=MIN_LEAD_OFFSET_C, max=MAX_LEAD_OFFSET_C, step=0.1,
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional(CONF_WEAR_DEADBAND, default=self._cur(
                CONF_WEAR_DEADBAND, DEFAULT_WEAR_DEADBAND_W)):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=0, max=1000, step=1,
                    mode=selector.NumberSelectorMode.BOX)),
        })
        return self.async_show_form(step_id="zone_options", data_schema=schema)
