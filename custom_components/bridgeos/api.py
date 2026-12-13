"""Home Assistant aiohttp transport for the BridgeOS ``/v1`` API.

Thin runtime glue around the framework-free :class:`ApiClient` in
``api_core``: it supplies an aiohttp-backed transport over Home Assistant's
shared client session and builds a client from a config entry's credentials.
All protocol logic lives in ``api_core`` (unit-tested without Home Assistant).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Optional

import aiohttp

from .api_core import ApiClient, CannotConnect, TransportResponse
from .const import (
    AUTH_TIER_ADMIN,
    AUTH_TIER_OPEN_READ,
    AUTH_TIER_VIEWER,
    CONF_AUTH_TIER,
    CONF_BASE_URL,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_VIEWER_KEY,
    DEFAULT_USERNAME,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

REQUEST_TIMEOUT_S = 15


def make_transport(hass: "HomeAssistant", base_url: str, *, verify_ssl: bool):
    """Return an async transport bound to HA's shared aiohttp session."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    session = async_get_clientsession(hass, verify_ssl=verify_ssl)
    root = base_url.rstrip("/")

    async def transport(method: str, path: str, *, json_body=None,
                        headers=None) -> TransportResponse:
        url = root + path
        req_headers = dict(headers or {})
        # The SCRAM challenge and all admin writes are same-origin checked by
        # the miner; advertise our origin as the miner's own base URL.
        req_headers.setdefault("Origin", root)
        req_headers.setdefault("Cache-Control", "no-store")
        try:
            async with session.request(
                method, url, json=json_body, headers=req_headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
            ) as resp:
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ClientError, ValueError):
                    data = {}
                out_headers = dict(resp.headers)
                # Home Assistant's shared cookie jar silently drops cookies
                # from raw-IP hosts, so surface every Set-Cookie value and let
                # ApiClient parse and attach the session token itself. Newline
                # joins keep each cookie's attributes intact for parsing.
                set_cookies = resp.headers.getall("Set-Cookie", [])
                if set_cookies:
                    out_headers["Set-Cookie"] = "\n".join(set_cookies)
                return TransportResponse(
                    status=resp.status,
                    data=data if isinstance(data, dict) else {},
                    headers=out_headers,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise CannotConnect(str(err)) from err

    return transport


def build_client(hass: "HomeAssistant", data: dict,
                 *, tier: Optional[str] = None) -> ApiClient:
    """Construct an :class:`ApiClient` from config-entry data."""
    base_url = data[CONF_BASE_URL]
    verify_ssl = bool(data.get(CONF_VERIFY_SSL, True))
    tier = tier or data.get(CONF_AUTH_TIER, AUTH_TIER_OPEN_READ)
    transport = make_transport(hass, base_url, verify_ssl=verify_ssl)

    if tier == AUTH_TIER_ADMIN:
        return ApiClient(
            transport, tier=AUTH_TIER_ADMIN,
            username=data.get(CONF_USERNAME, DEFAULT_USERNAME),
            password=data.get(CONF_PASSWORD),
        )
    if tier == AUTH_TIER_VIEWER:
        return ApiClient(transport, tier=AUTH_TIER_VIEWER,
                         viewer_key=data.get(CONF_VIEWER_KEY))
    return ApiClient(transport, tier=AUTH_TIER_OPEN_READ)
