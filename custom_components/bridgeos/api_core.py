"""Framework-free BridgeOS ``/v1`` API client.

All protocol logic lives here, driven by an injected async ``transport`` so it
can be unit-tested with a fake server under plain Python (no aiohttp / Home
Assistant needed). The Home Assistant wrapper in ``api.py`` supplies an
aiohttp-backed transport and reuses this client unchanged.

Only the standard library is imported.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

from .const import (
    AUTH_TIER_ADMIN,
    AUTH_TIER_OPEN_READ,
    AUTH_TIER_VIEWER,
    BRAND_SLUG,
    DEFAULT_USERNAME,
    FIRMWARE_NAME,
    SESSION_COOKIE,
)
from .schedules import schedules_body
from .scram import Challenge, build_verify_body, compute_proof

JOB_POLL_BUDGET_S = 45.0
_RUNNING_STATES = ("accepted", "running", "pending")
# Terminal job statuses that the firmware treats as success. Any other terminal
# status, known refusal or not, is a failure (see ``job_failed``).
_JOB_SUCCESS_STATES = frozenset({
    "applied", "already_applied", "updated", "deleted", "unchanged",
    "completed", "done", "statically_valid", "desired_saved", "saved",
    "rebooting", "reset", "read",
})
# A pollable job path: exactly /v1/jobs/<instance>/<request_id>.
_JOB_PATH_RE = re.compile(r"/v1/jobs/[^/?#\\\s]+/[^/?#\\\s]+")
# Over HTTPS the firmware names the cookie ``__Secure-bridgeos_session``; over
# plain HTTP it is ``bridgeos_session``. Capture whichever name was issued.
_COOKIE_RE = re.compile(
    rf"(?:^|[;,\s])((?:__Secure-)?{re.escape(SESSION_COOKIE)})=([^;,\s]+)")


# --- Exceptions --------------------------------------------------------------
class BridgeOSApiError(Exception):
    """Base error for BridgeOS API interactions."""


class CannotConnect(BridgeOSApiError):
    """The miner could not be reached."""


class AuthFailed(BridgeOSApiError):
    """Admin credentials or a viewer key were rejected."""


class NotBridgeOSDeviceError(BridgeOSApiError):
    """The device did not identify itself as a BridgeOS miner (fail-closed)."""


class BridgeOSJobError(BridgeOSApiError):
    """A write's async job finished in a failure/refusal terminal state.

    ``status`` is the terminal job status and ``reason`` the firmware's refusal
    code (e.g. ``revision_conflict``, ``no_active_window``, ``schedule_invalid``)
    so callers can branch (retry on conflict, surface the code) without parsing
    the message string.
    """

    def __init__(self, message: str, *, status: Optional[str] = None,
                 reason: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason


class WriteRevoked(BridgeOSApiError):
    """A write was called off by its caller before it could be (re)sent."""


class ScheduleValidationError(BridgeOSApiError):
    """``POST /v1/schedules/validate`` reported the document invalid."""

    def __init__(self, message: str, *, findings: Optional[list] = None) -> None:
        super().__init__(message)
        self.findings = findings or []


# --- Transport ---------------------------------------------------------------
@dataclass
class TransportResponse:
    status: int
    data: dict
    headers: dict = field(default_factory=dict)


# transport(method, path, *, json_body=None, headers=None) -> TransportResponse
Transport = Callable[..., Awaitable[TransportResponse]]


# --- Identity gate -----------------------------------------------------------
def is_bridgeos_system(system: Any) -> bool:
    """``GET /v1/system`` reports this device as BridgeOS."""
    return isinstance(system, dict) and system.get("name") == FIRMWARE_NAME


def is_bridgeos_snapshot(snapshot: Any) -> bool:
    """``GET /v1/snapshot`` identifies this device as BridgeOS (fail closed).

    The firmware name is authoritative: ``identity.name`` MUST equal the
    expected name. A ``brand.slug`` is only an *additional* consistency check
    and never overrides a wrong or missing name.
    """
    if not isinstance(snapshot, dict):
        return False
    identity = snapshot.get("identity")
    if not isinstance(identity, dict):
        return False
    if identity.get("name") != FIRMWARE_NAME:
        return False
    brand = identity.get("brand")
    if isinstance(brand, dict) and "slug" in brand and brand.get("slug") != BRAND_SLUG:
        return False
    return True


def snapshot_mac(snapshot: Any) -> Optional[str]:
    """Normalised MAC from a snapshot's identity, or ``None`` when absent."""
    if isinstance(snapshot, dict):
        identity = snapshot.get("identity")
        if isinstance(identity, dict):
            return normalize_mac(identity.get("mac"))
    return None


def system_mac(system: Any) -> Optional[str]:
    """Normalised MAC from a ``/v1/system`` document, or ``None``."""
    if isinstance(system, dict):
        return normalize_mac(system.get("mac"))
    return None


# Accepted MAC spellings, validated as a whole BEFORE any separators are
# stripped so a grouping that is not a MAC (e.g. the dotted-quad "198.100.100.100"
# -- twelve decimal digits in four 3-digit groups) can never be mistaken for
# twelve hex digits. Colon/hyphen 6-octet, Cisco dotted-triplet, or bare.
_MAC_FORMS = (
    re.compile(r"[0-9a-f]{2}([:-][0-9a-f]{2}){5}"),
    re.compile(r"[0-9a-f]{4}(\.[0-9a-f]{4}){2}"),
    re.compile(r"[0-9a-f]{12}"),
)


def normalize_mac(mac: Any) -> Optional[str]:
    """Lowercase, colon-separated 6-octet MAC; ``None`` for anything else.

    The input must match one of the recognised MAC groupings in full *before*
    separators are removed, so a hostname, an IPv4/IPv6 address, a dotted-quad,
    or a ``host:<host>:<port>`` fallback id is rejected rather than masquerading
    as a MAC.
    """
    if not isinstance(mac, str):
        return None
    text = mac.strip().lower()
    if not any(form.fullmatch(text) for form in _MAC_FORMS):
        return None
    hexchars = re.sub(r"[:.\-]", "", text)
    if len(hexchars) != 12:  # defensive; the grouping forms already ensure this
        return None
    return ":".join(hexchars[i:i + 2] for i in range(0, 12, 2))


def snapshot_power_limit_w(snapshot: Any) -> Optional[float]:
    """The power limit the miner will resume at, in watts, or ``None``.

    Reads the LIVE configured limit from a snapshot -- the settings' desired
    limit first, then the power block's desired limit -- so a pre-wake write can
    be skipped only when the on-miner limit already matches, never on a stale
    cached value.
    """
    if not isinstance(snapshot, dict):
        return None
    settings = snapshot.get("settings")
    if isinstance(settings, dict):
        value = settings.get("power_limit_w")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    power = snapshot.get("power")
    if isinstance(power, dict):
        value = power.get("desired_limit_w")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def parse_session_cookie_pair(set_cookie: Any) -> Optional[tuple[str, str]]:
    """Extract ``(name, value)`` of the session cookie from a Set-Cookie header.

    Accepts either ``__Secure-bridgeos_session`` (HTTPS) or ``bridgeos_session``
    (HTTP), returning the exact name issued so it can be replayed verbatim.
    """
    if not isinstance(set_cookie, str):
        return None
    match = _COOKIE_RE.search(set_cookie)
    return (match.group(1), match.group(2)) if match else None


def parse_session_cookie(set_cookie: Any) -> Optional[str]:
    """Extract just the session token value from a ``Set-Cookie`` header."""
    pair = parse_session_cookie_pair(set_cookie)
    return pair[1] if pair else None


def coerce_port(port: Any) -> Optional[int]:
    """Coerce a NumberSelector's float (e.g. ``80.0``) to an int port, or None."""
    if port is None or port == "":
        return None
    try:
        return int(float(port))
    except (TypeError, ValueError):
        return None


def profiles_list(profiles_doc: Any) -> Optional[list]:
    """The ``profiles`` array from a ``GET /v1/profiles`` document."""
    if isinstance(profiles_doc, dict):
        profiles = profiles_doc.get("profiles")
        if isinstance(profiles, list):
            return profiles
    return None


def active_profile_id(profiles_doc: Any) -> Optional[str]:
    """Active profile id. ``active`` is an object (or null), never a bare id."""
    if isinstance(profiles_doc, dict):
        active = profiles_doc.get("active")
        if isinstance(active, dict):
            aid = active.get("id")
            return None if aid is None else str(aid)
    return None


def cooling_type(snapshot: Any) -> Optional[str]:
    """Read-only cooling kind from a snapshot (identity/board_def/cooling)."""
    if not isinstance(snapshot, dict):
        return None
    identity = snapshot.get("identity")
    if isinstance(identity, dict) and identity.get("cooling"):
        return str(identity["cooling"])
    board_def = snapshot.get("board_definition")
    if isinstance(board_def, dict) and board_def.get("cooling"):
        return str(board_def["cooling"])
    cooling = snapshot.get("cooling")
    if isinstance(cooling, dict) and cooling.get("type"):
        return str(cooling["type"])
    return None


def normalize_open_read_snapshot(system: dict, stats: dict,
                                 hashboards: dict) -> dict:
    """Compose a snapshot-shaped dict from the public read-only endpoints.

    Used only when ``/v1/snapshot`` itself is refused (401/403) but
    ``/v1/system`` + ``/v1/stats`` + ``/v1/hashboards`` succeed.
    """
    system = system if isinstance(system, dict) else {}
    stats = stats if isinstance(stats, dict) else {}
    hashboards = hashboards if isinstance(hashboards, dict) else {}
    session = stats.get("session") if isinstance(stats.get("session"), dict) else {}
    windows = stats.get("windows") if isinstance(stats.get("windows"), dict) else {}

    def _win(name, key):
        w = windows.get(name)
        return w.get(key) if isinstance(w, dict) else None

    identity = {
        "name": system.get("name"),
        "mac": system.get("mac"),
        "model": system.get("model"),
        "model_name": system.get("model_name"),
        "hostname": system.get("hostname"),
        "firmware": system.get("firmware"),
        "serial": system.get("unit_serial"),
    }
    power = {
        "watts": session.get("power_w"),
        "source": session.get("power_source"),
    }
    hashrate = {
        "window_1m_ths": _win("1m", "hashrate_ths") or session.get("hashrate_ths"),
        "window_15m_ths": _win("15m", "hashrate_ths"),
    }
    return {
        "identity": identity,
        "miner": system.get("miner") or {},
        "cooling": system.get("cooling") or {},
        "led": system.get("led") or {},
        "supervisor": system.get("supervisor") or {},
        "hashboards": hashboards.get("hashboards") or [],
        "hashrate": hashrate,
        "power": power,
        "pools": [],
        "curtail": {},
        "tuner": {},
        "settings": {},
        "_open_read": True,
    }


# --- Request payload builders ------------------------------------------------
def build_power_limit_payload(expected_revision: int, power_limit_w: float) -> dict:
    """A partial ``PUT /v1/settings`` that changes only the power limit.

    Pools and the start delay are *not* included, so committing a new power
    limit never rewrites the saved pool list: the firmware merges this onto the
    stored settings at ``expected_revision``.
    """
    return {
        "expected_revision": int(expected_revision),
        "power_limit_w": int(round(power_limit_w)),
    }


def build_profile_apply_payload(expected_revision: int) -> dict:
    return {"expected_revision": int(expected_revision)}


def build_curtail_body(level: str, bypass_delay: Optional[bool] = None) -> dict:
    """``POST /v1/curtail`` body. ``off`` parks; ``none`` resumes."""
    if level == "off":
        return {"level": "off"}
    if level == "none":
        return {"level": "none", "bypass_delay": bool(bypass_delay)}
    raise ValueError("curtail level must be 'off' or 'none'")


def build_reboot_body() -> dict:
    """``POST /v1/system:reboot`` requires exactly this body (admin session)."""
    return {"confirm": "reboot"}


def build_locate_body(enabled: bool, duration_s: Optional[int] = None) -> dict:
    """``POST /v1/system:locate`` toggle; ``duration_s`` only when enabling."""
    body: dict[str, Any] = {"enabled": bool(enabled)}
    if enabled and duration_s is not None:
        body["duration_s"] = int(duration_s)
    return body


def build_latch_clear_body(latch_id: int, reason: str) -> dict:
    """``POST /v1/latch:clear`` needs the live latch id and reason."""
    return {"latch_id": int(latch_id), "reason": str(reason)}


def redact_pool_url(url: Any) -> Any:
    """Strip any embedded credentials from a pool URL before display."""
    if not isinstance(url, str) or "@" not in url:
        return url
    head, _, tail = url.rpartition("@")
    scheme, sep, _creds = head.partition("://")
    if sep:
        return f"{scheme}://{tail}"
    return tail


# --- Job polling helpers -----------------------------------------------------
def _is_job_id(value: Any) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool) \
        and bool(value)


def job_poll_path(data: Any) -> Optional[str]:
    """The ``/v1/jobs/...`` path a write response can be polled at, if any.

    Built from ``instance`` + ``request_id``/``job_id``, else taken from a
    ``job_url``/``job`` path. Only a same-device jobs path is honoured: never an
    absolute URL, and never one that could resolve outside ``/v1/jobs/``.
    """
    if not isinstance(data, dict):
        return None
    instance = data.get("instance")
    request_id = data.get("request_id") or data.get("job_id")
    if _is_job_id(instance) and _is_job_id(request_id):
        return f"/v1/jobs/{quote(str(instance))}/{quote(str(request_id))}"
    for key in ("job_url", "job"):
        path = data.get(key)
        if (isinstance(path, str) and _JOB_PATH_RE.fullmatch(path)
                and not {".", ".."} & set(path.split("/"))):
            return path
    return None


def job_admitted(data: Any) -> bool:
    """Whether a write response describes a queued (pollable) job."""
    if job_poll_path(data) is None:
        return False
    return data.get("status") in _RUNNING_STATES or data.get("terminal") is False


def job_is_terminal(job: Any) -> bool:
    """Whether a polled job document is final."""
    if not isinstance(job, dict):
        return False
    # An explicit flag wins over the status: ``terminal: false`` is never final,
    # even with a status this client does not recognise as a running one.
    if job.get("terminal") is True:
        return True
    if job.get("terminal") is False:
        return False
    status = job.get("status")
    return status is not None and status not in _RUNNING_STATES


def _claims_pending_job(data: Any) -> bool:
    """Whether a body advertises a still-running job (without a pollable handle).

    A response that reports a non-terminal/running status, or ``terminal:
    false``, is claiming the write is still in flight. Combined with a missing
    ``instance``/``request_id`` (so :func:`job_admitted` is False) it is a
    malformed async acknowledgement that cannot be polled.
    """
    if not isinstance(data, dict):
        return False
    return data.get("terminal") is False or data.get("status") in _RUNNING_STATES


def job_failed(job: Any) -> bool:
    """Whether a job did NOT finish in a known success state (fail closed).

    Success needs a status in ``_JOB_SUCCESS_STATES``: a refusal, a missing or
    unrecognised status, or a job still flagged ``terminal: false`` all count as
    a failure, so an unconfirmed write is never reported as committed.
    """
    if not isinstance(job, dict) or job.get("terminal") is False:
        return True
    return job.get("status") not in _JOB_SUCCESS_STATES


def job_reason(job: Any) -> Optional[str]:
    """The firmware's refusal/outcome code for a job, if any."""
    if not isinstance(job, dict):
        return None
    reason = job.get("reason")
    if reason:
        return str(reason)
    error = job.get("error")
    if isinstance(error, dict) and error.get("code"):
        return str(error["code"])
    return None


def _findings_list(data: Any) -> list:
    """The ``findings`` array from a validate response, or ``[]``."""
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        return data["findings"]
    return []


def _format_findings(data: Any) -> str:
    """A compact ``": code: message; ..."`` suffix from validate findings."""
    parts: list[str] = []
    for finding in _findings_list(data):
        if not isinstance(finding, dict):
            continue
        code = finding.get("code")
        message = finding.get("message") or finding.get("detail")
        path = finding.get("path")
        bits = [str(b) for b in (code, path, message) if b]
        if bits:
            parts.append(": ".join(bits))
    return (": " + "; ".join(parts)) if parts else ""


def _require_job_success(method: str, path: str, job: dict) -> dict:
    """Return ``job`` when it finished successfully, else raise."""
    if job_failed(job):
        status = job.get("status")
        reason = job_reason(job)
        detail = f"{status}" + (f" ({reason})" if reason else "")
        raise BridgeOSJobError(f"{method} {path}: job {detail}",
                               status=status, reason=reason)
    return job


# --- Client ------------------------------------------------------------------
class ApiClient:
    """Async BridgeOS ``/v1`` client over an injected transport."""

    def __init__(
        self,
        transport: Transport,
        *,
        tier: str = AUTH_TIER_OPEN_READ,
        username: str = DEFAULT_USERNAME,
        password: Optional[str] = None,
        viewer_key: Optional[str] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self.tier = tier
        self.username = username or DEFAULT_USERNAME
        self._password = password
        self._viewer_key = viewer_key
        self._sleep = sleep
        self._clock = clock
        self._login_lock = asyncio.Lock()
        self._logged_in = False
        self._auth_generation = 0
        # Parsed from the verify response's Set-Cookie and sent explicitly, so
        # the session works on raw-IP hosts and never shares a global jar. The
        # name follows whatever the server issued (HTTP vs HTTPS variants).
        self._session_cookie: Optional[str] = None
        self._session_cookie_name: str = SESSION_COOKIE
        self._profiles_supported = True
        self._schedules_supported = True

    @property
    def is_admin(self) -> bool:
        return self.tier == AUTH_TIER_ADMIN

    @property
    def read_only(self) -> bool:
        return self.tier in (AUTH_TIER_VIEWER, AUTH_TIER_OPEN_READ)

    def _auth_headers(self) -> dict:
        if self.tier == AUTH_TIER_VIEWER and self._viewer_key:
            return {"Authorization": f"Bearer {self._viewer_key}"}
        if self.tier == AUTH_TIER_ADMIN and self._session_cookie:
            return {"Cookie":
                    f"{self._session_cookie_name}={self._session_cookie}"}
        return {}

    async def _raw(self, method: str, path: str,
                   json_body: Optional[dict] = None) -> TransportResponse:
        return await self._transport(
            method, path, json_body=json_body, headers=self._auth_headers()
        )

    async def login_admin(self, *, after_generation: Optional[int] = None) -> None:
        """Perform the SCRAM-SHA-256 challenge/verify and store the cookie.

        Single-flight: if a sibling coroutine already refreshed the session
        while this one waited for the lock, do not re-run challenge/verify.
        ``after_generation`` is the auth generation observed at the 401 that
        triggered this call; a changed generation means a sibling refreshed.
        """
        if self._password is None:
            raise AuthFailed("admin password not configured")
        async with self._login_lock:
            if self._logged_in and (
                after_generation is None
                or self._auth_generation != after_generation
            ):
                return
            ch = await self._raw("POST", "/v1/auth/challenge",
                                  {"user": self.username})
            if ch.status == 429:
                raise AuthFailed("account locked")
            if ch.status != 200:
                raise AuthFailed("challenge rejected")
            challenge = Challenge.from_dict(ch.data, expected_user=self.username)
            proof = compute_proof(self._password, challenge)
            verify = await self._raw("POST", "/v1/auth/verify",
                                      build_verify_body(challenge, proof))
            if verify.status != 200:
                raise AuthFailed("proof rejected")
            pair = parse_session_cookie_pair(verify.headers.get("Set-Cookie"))
            if pair:
                self._session_cookie_name, self._session_cookie = pair
            self._logged_in = True
            self._auth_generation += 1

    async def request(self, method: str, path: str,
                      json_body: Optional[dict] = None,
                      *, retry_auth: bool = True,
                      before_attempt: Optional[Callable[[], bool]] = None
                      ) -> TransportResponse:
        """One authenticated request with single-flight admin re-login on 401.

        ``before_attempt`` is asked right before every send, including the
        replay after a re-login (which yields, so the caller may have changed
        its mind meanwhile). If it returns False nothing more is sent and
        :class:`WriteRevoked` is raised.
        """
        def check_attempt() -> None:
            if before_attempt is not None and not before_attempt():
                raise WriteRevoked(f"{method} {path}: called off before sending")

        if self.is_admin and self._password is not None and not self._logged_in:
            await self.login_admin(after_generation=self._auth_generation)
        # Capture the auth generation BEFORE the request. Two staggered requests
        # that both 401 against the same stale session carry the same
        # ``gen_before``, so only the first re-login runs and the second,
        # seeing the generation advanced, reuses the refreshed session.
        gen_before = self._auth_generation
        check_attempt()
        resp = await self._raw(method, path, json_body)
        if resp.status == 401 and self.is_admin and retry_auth:
            await self.login_admin(after_generation=gen_before)
            check_attempt()
            resp = await self._raw(method, path, json_body)
        if resp.status == 401:
            raise AuthFailed("unauthorized")
        return resp

    async def get(self, path: str) -> dict:
        resp = await self.request("GET", path)
        if resp.status >= 400:
            raise BridgeOSApiError(f"GET {path} -> HTTP {resp.status}")
        return resp.data

    async def get_system(self) -> dict:
        return await self.get("/v1/system")

    async def get_snapshot(self) -> dict:
        """Fetch ``/v1/snapshot``.

        On the Open-Read tier a 401/403 falls back to the public endpoints. On
        Admin/Viewer a 401/403 is NOT swallowed -- ``/v1/snapshot`` still answers
        200 with public-only fields under Open-Read even when a Viewer key or
        Admin session is invalid, so an auth failure must surface (via the
        protected probe the coordinator runs) rather than be hidden.
        """
        open_read = self.tier == AUTH_TIER_OPEN_READ
        try:
            resp = await self.request("GET", "/v1/snapshot")
        except AuthFailed:
            if open_read:
                return await self._fallback_snapshot()
            raise
        if resp.status in (401, 403):
            if open_read:
                return await self._fallback_snapshot()
            raise AuthFailed(f"GET /v1/snapshot -> HTTP {resp.status}")
        if resp.status >= 400:
            raise BridgeOSApiError(f"GET /v1/snapshot -> HTTP {resp.status}")
        return resp.data

    async def _fallback_snapshot(self) -> dict:
        system = await self.get("/v1/system")
        try:
            stats = await self.get("/v1/stats")
        except BridgeOSApiError:
            stats = {}
        try:
            boards = await self.get("/v1/hashboards")
        except BridgeOSApiError:
            boards = {}
        return normalize_open_read_snapshot(system, stats, boards)

    async def verify_viewer_key(self) -> None:
        """Confirm the configured viewer key is accepted (role == viewer)."""
        resp = await self._raw("GET", "/v1/auth/session")
        if resp.status == 401:
            raise AuthFailed("viewer key rejected")
        if resp.status >= 400:
            raise CannotConnect(f"/v1/auth/session -> HTTP {resp.status}")
        if isinstance(resp.data, dict) and resp.data.get("role") not in (
                "viewer", "admin"):
            raise AuthFailed("key is not a viewer key")

    async def fetch_profiles(self) -> Optional[dict]:
        """Fetch ``GET /v1/profiles`` on protected tiers; ``None`` if unavailable.

        An ``AuthFailed`` (invalid Viewer key / expired Admin session that could
        not be renewed) propagates so the poll can trigger reauth; only a 404 or
        a transient connection error degrades to ``None``.
        """
        if self.tier not in (AUTH_TIER_ADMIN, AUTH_TIER_VIEWER):
            return None
        if not self._profiles_supported:
            return None
        try:
            resp = await self.request("GET", "/v1/profiles")
        except CannotConnect:
            return None
        if resp.status == 404:
            self._profiles_supported = False
            return None
        if resp.status >= 400:
            return None
        return resp.data

    async def fetch_schedules(self) -> Optional[dict]:
        """Fetch ``GET /v1/schedules`` on protected tiers; ``None`` if unavailable.

        Mirrors :meth:`fetch_profiles`: an ``AuthFailed`` (invalid Viewer key /
        expired Admin session that could not be renewed) propagates so the poll
        can trigger reauth, a 404 marks the endpoint unsupported (older firmware
        without ``/v1/schedules``), and a transient connection error degrades to
        ``None`` so the poll still delivers its snapshot.
        """
        if self.tier not in (AUTH_TIER_ADMIN, AUTH_TIER_VIEWER):
            return None
        if not self._schedules_supported:
            return None
        try:
            resp = await self.request("GET", "/v1/schedules")
        except CannotConnect:
            return None
        if resp.status == 404:
            self._schedules_supported = False
            return None
        if resp.status >= 400:
            return None
        return resp.data

    async def validate_schedules(self, document: dict) -> dict:
        """``POST /v1/schedules/validate`` -- raise if the document is invalid.

        The body carries only the operator-owned keys (never ``revision`` /
        ``status``). A non-200, or a ``{valid: false}`` result, raises a
        :class:`ScheduleValidationError` surfacing the finding codes/messages.
        """
        body = schedules_body(document)
        resp = await self.request("POST", "/v1/schedules/validate", body)
        data = resp.data if isinstance(resp.data, dict) else {}
        if resp.status >= 400:
            raise ScheduleValidationError(
                f"POST /v1/schedules/validate -> HTTP {resp.status}"
                + _format_findings(data),
                findings=_findings_list(data),
            )
        if not data.get("valid", False):
            raise ScheduleValidationError(
                "schedule document is invalid" + _format_findings(data),
                findings=_findings_list(data),
            )
        return data

    async def put_schedules(self, document: dict, *,
                            expected_revision: int) -> dict:
        """``PUT /v1/schedules`` with ``expected_revision`` and poll its job.

        A rejected commit (e.g. ``revision_conflict`` or ``schedule_invalid``)
        raises a :class:`BridgeOSJobError` carrying the refusal ``reason`` so the
        coordinator can retry on a stale revision.
        """
        body = schedules_body(document)
        body["expected_revision"] = int(expected_revision)
        return await self.submit_and_await("PUT", "/v1/schedules", body)

    async def skip_schedule(self) -> dict:
        """``POST /v1/schedules:skip`` and poll its job.

        A refusal (``no_active_window`` when no window is active) raises a
        :class:`BridgeOSJobError` carrying the reason.
        """
        return await self.submit_and_await("POST", "/v1/schedules:skip", {})

    async def get_latch(self) -> dict:
        return await self.get("/v1/latch")

    async def validate_identity(self) -> dict:
        """Fetch and gate the device identity; fail closed on non-BridgeOS.

        Returns the ``/v1/system`` document on success.
        """
        try:
            system = await self.get_system()
        except AuthFailed:
            raise
        except BridgeOSApiError as err:
            raise CannotConnect(str(err)) from err
        if not is_bridgeos_system(system):
            raise NotBridgeOSDeviceError(
                "device did not report the expected firmware name"
            )
        return system

    async def submit_and_await(self, method: str, path: str,
                               body: Optional[dict] = None,
                               *, budget_s: float = JOB_POLL_BUDGET_S,
                               before_attempt: Optional[
                                   Callable[[], bool]] = None) -> dict:
        """Submit a write and poll its job to a terminal state.

        ``before_attempt`` guards every send of the write itself (see
        :meth:`request`), not the polling of a job already admitted.
        """
        resp = await self.request(method, path, body,
                                  before_attempt=before_attempt)
        data = resp.data if isinstance(resp.data, dict) else {}
        if resp.status >= 400 and not job_admitted(data):
            raise BridgeOSApiError(
                f"{method} {path} -> HTTP {resp.status} "
                f"{data.get('error', {}).get('code', '')}"
            )
        job_path = job_poll_path(data)
        if resp.status == 202 and data.get("terminal") is True:
            # Already finished: no polling needed, but only a known success
            # state counts (a refusal keeps its reason for the caller).
            return _require_job_success(method, path, data)
        if not (job_admitted(data)
                or (resp.status == 202 and job_path is not None)):
            # Not a pollable job. A synchronous reply (e.g. a 200 ``locate``
            # that is not a job at all) is returned unchanged. But a
            # 202/Accepted acknowledgement -- or any body that advertises a
            # still-running job -- carrying no pollable instance/request_id is
            # malformed: fail CLOSED instead of returning an unpolled ``{}`` as
            # if the async write had committed.
            if resp.status == 202 or _claims_pending_job(data):
                raise BridgeOSApiError(
                    f"{method} {path} -> HTTP {resp.status}: async job "
                    "acknowledgement lacks a pollable instance/request_id"
                )
            return data
        deadline = self._clock() + budget_s
        step = 0
        while self._clock() < deadline:
            wait = 0.25 if step == 0 else 0.5 if step == 1 else 1.0
            step += 1
            await self._sleep(wait)
            job = (await self.request("GET", job_path)).data
            if isinstance(job, dict):
                if job_is_terminal(job):
                    return _require_job_success(method, path, job)
        raise BridgeOSApiError(
            f"{method} {path}: job {job_path} did not finish "
            f"within {budget_s:.0f}s (nothing resent)"
        )

    # ---- high-level writes --------------------------------------------------
    async def set_power_limit(self, expected_revision: int,
                              power_limit_w: float, *,
                              before_attempt: Optional[
                                  Callable[[], bool]] = None) -> dict:
        return await self.submit_and_await(
            "PUT", "/v1/settings",
            build_power_limit_payload(expected_revision, power_limit_w),
            before_attempt=before_attempt,
        )

    async def curtail(self, level: str,
                      bypass_delay: Optional[bool] = None) -> dict:
        return await self.submit_and_await(
            "POST", "/v1/curtail", build_curtail_body(level, bypass_delay)
        )

    async def reboot(self) -> dict:
        return await self.submit_and_await(
            "POST", "/v1/system:reboot", build_reboot_body()
        )

    async def locate(self, enabled: bool,
                     duration_s: Optional[int] = None) -> dict:
        # Locate is synchronous (200), not a job; submit_and_await returns the
        # body unchanged when it is not an admitted job.
        return await self.submit_and_await(
            "POST", "/v1/system:locate", build_locate_body(enabled, duration_s)
        )

    async def clear_latch(self) -> dict:
        latch = await self.get_latch()
        if not latch.get("latched") or not isinstance(latch.get("latch_id"), int):
            raise BridgeOSApiError("no active latch to clear")
        return await self.submit_and_await(
            "POST", "/v1/latch:clear",
            build_latch_clear_body(latch["latch_id"], latch.get("reason") or "cleared"),
        )

    async def apply_profile(self, profile_id: str,
                            expected_revision: int) -> dict:
        path = f"/v1/profiles/{quote(profile_id)}:apply"
        return await self.submit_and_await(
            "POST", path, build_profile_apply_payload(expected_revision)
        )
