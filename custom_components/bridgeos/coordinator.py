"""Data coordinator and config-entry runtime for BridgeOS miners and zones.

The miner coordinator polls ``GET /v1/snapshot`` over Home Assistant's shared
aiohttp keep-alive session (using none of the miner's browser WebSocket slots),
applies a deterministic per-MAC start jitter so a fleet spreads its requests
across the poll interval, refreshes immediately after any control write, and
routes power-limit writes through the NAND wear guard. Heating zones coordinate
their member miners purely in memory, opening no extra sockets.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import build_client
from .api_core import (
    AuthFailed,
    BridgeOSApiError,
    CannotConnect,
    NotBridgeOSDeviceError,
    WriteRevoked,
    coerce_port as _coerce_port,
    is_bridgeos_snapshot,
    normalize_mac,
    snapshot_mac,
    snapshot_power_limit_w,
)
from .schedules import (
    ScheduleError,
    delete_rule,
    extract_schedule_state,
    schedules_body,
    upsert_rule,
)
from .const import (
    AUTH_TIER_ADMIN,
    AUTH_TIER_OPEN_READ,
    AUTH_TIER_VIEWER,
    CONF_AUTH_TIER,
    CONF_BASE_URL,
    CONF_HOST,
    CONF_MAC,
    CONF_PORT,
    CONF_POLL_INTERVAL,
    CONF_WEAR_DEADBAND,
    CONF_WEAR_MIN_INTERVAL,
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_WEAR_DEADBAND_W,
    DEFAULT_WEAR_MIN_INTERVAL_S,
    DOMAIN,
)
from .wear_guard import WearGuard
from .zone_allocator import normalize_watt_bounds

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .api_core import ApiClient
    from .zone import ZoneController

LOGGER = logging.getLogger(__package__)

# Backoff before retrying a power-limit write that failed (no NAND write
# happened, so a sooner retry than the wear interval is safe for flash wear).
RETRY_BACKOFF_S = 15.0


def mac_jitter_s(mac: str, interval_s: float) -> float:
    """Deterministic start offset in ``[0, interval_s)`` from the MAC."""
    if interval_s <= 0:
        return 0.0
    digest = hashlib.sha256(mac.encode("utf-8")).digest()
    frac = int.from_bytes(digest[:4], "big") / 0x1_0000_0000
    return frac * interval_s


class BridgeOSDataCoordinator(DataUpdateCoordinator[dict]):
    """Polls one BridgeOS miner and dispatches wear-guarded control writes."""

    def __init__(self, hass: HomeAssistant, entry: "ConfigEntry",
                 api: "ApiClient", *, poll_interval: int,
                 mac: Optional[str],
                 read_only: bool, wear_min_interval: float,
                 wear_deadband: float,
                 tier: str = AUTH_TIER_OPEN_READ) -> None:
        # mac may be None/invalid (missing saved MAC); keep setup crash-free and
        # let the protected-tier MAC check fail closed on the first poll. A
        # non-empty stable_id is ALWAYS exposed: the normalised MAC when valid,
        # else a host-typed id (Open-Read). It is the identity used for runtime
        # registry keys, entity unique_ids and device identifiers -- never None.
        self.normalized_mac = normalize_mac(mac)
        if self.normalized_mac:
            self.stable_id = self.normalized_mac
        else:
            host = (entry.data.get(CONF_HOST) or "").strip().lower()
            port = _coerce_port(entry.data.get(CONF_PORT)) or ""
            self.stable_id = f"host:{host}:{port}"
        self.mac = mac or ""
        super().__init__(
            hass, LOGGER, name=f"{DOMAIN} {self.stable_id}",
            update_interval=timedelta(seconds=poll_interval),
        )
        self.api = api
        self._expected_mac = self.normalized_mac
        self.read_only = read_only
        self.tier = tier
        self._wear = WearGuard(min_interval_s=wear_min_interval,
                               deadband_w=wear_deadband)
        self._wear_unsub = None
        # Whether the wear guard's pending target is an explicit operator edit.
        # Such an edit may update the saved base limit during a schedule power
        # window and is never cancelled on behalf of a zone.
        self._pending_user_initiated = False
        # Monotonic; bumped to revoke every zone write decided so far. Each zone
        # write carries the epoch it was decided in and re-checks it after every
        # await, up to the PUT itself and before arming a retry.
        self._zone_write_epoch: int = 0
        # Set while a poll has seen the schedule take over the watts but has
        # not delivered its snapshot to ``self.data`` yet.
        self._polled_schedule_owns_watts = False
        # Serialises power-limit writes on this coordinator so a stagger-timer
        # pre-wake write and a poll-refresh flush arriving together cannot fire
        # two concurrent PUT /v1/settings requests.
        self._power_write_lock = asyncio.Lock()
        # Serialises schedule read-modify-write commits so two service calls
        # (e.g. an upsert and a delete) never race on the same stored revision.
        self._schedule_write_lock = asyncio.Lock()
        # Monotonic poll generation, bumped on every delivered snapshot, plus
        # the last committed write within the CURRENT generation. Together they
        # coalesce truly-concurrent pre-wake writes on one snapshot without
        # trusting a stale snapshot once a fresh poll has landed.
        self._poll_seq: int = 0
        self._applied_in_poll: Optional[tuple[int, int]] = None
        self._initial_jitter = mac_jitter_s(self.stable_id, poll_interval)
        self._jittered = False

    async def _async_update_data(self) -> dict:
        if not self._jittered:
            self._jittered = True
            # Deterministic per-MAC start offset so a fleet spreads its polls
            # evenly across the interval instead of hitting every miner at once.
            if self._initial_jitter > 0:
                await asyncio.sleep(self._initial_jitter)
        try:
            snapshot = await self.api.get_snapshot()
        except NotBridgeOSDeviceError as err:
            raise UpdateFailed(f"device is not a BridgeOS miner: {err}") from err
        except AuthFailed as err:
            # A revoked admin session or viewer key triggers HA's reauth flow.
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CannotConnect, BridgeOSApiError) as err:
            raise UpdateFailed(str(err)) from err
        if not is_bridgeos_snapshot(snapshot):
            raise UpdateFailed("snapshot did not identify a BridgeOS miner")
        # Bind identity to the configured MAC so a DHCP IP swap never attributes
        # another miner's telemetry/controls to this entry.
        self._verify_mac(snapshot)
        protected = self.tier in (AUTH_TIER_ADMIN, AUTH_TIER_VIEWER)
        if protected:
            # A protected read: /v1/snapshot can answer 200 with public-only
            # fields under Open-Read even when the Viewer key / Admin session is
            # invalid, so probe a protected endpoint (/v1/latch) whose 401 means
            # the credential really failed -> admin re-login or reauth.
            await self._attach_latch(snapshot)
            # Schedules are read on BOTH protected tiers (the Schedule Status /
            # Next Transition sensors are Admin & Viewer); older firmware
            # without /v1/schedules degrades to None and is tolerated.
            await self._attach_schedules(snapshot)
        if not self.read_only:
            await self._attach_profiles(snapshot)
        # A fresh snapshot is being delivered: advance the poll generation so a
        # pre-wake write recorded against an older snapshot is no longer trusted.
        self._poll_seq += 1
        self._polled_schedule_owns_watts = False  # now visible in self.data
        return snapshot

    def _verify_mac(self, snapshot: dict) -> None:
        # Both are already normalised (``None`` if missing/invalid).
        seen = snapshot_mac(snapshot)
        if self.tier in (AUTH_TIER_ADMIN, AUTH_TIER_VIEWER):
            # Fail closed: a protected entry must have a valid saved MAC AND see
            # a valid live MAC that matches, on every poll. A missing/invalid
            # saved or live MAC is never treated as "nothing to bind" -- that
            # would skip continuity and let a DHCP IP swap attach another unit.
            if not self._expected_mac:
                raise UpdateFailed(
                    "configured MAC is missing or invalid for a protected tier")
            if not seen:
                raise UpdateFailed(
                    "snapshot is missing a valid identity.mac for a protected "
                    "tier")
            if seen != self._expected_mac:
                raise UpdateFailed(
                    f"MAC mismatch: configured {self._expected_mac}, "
                    f"responder reported {seen}")
            return
        # Open-Read: a host-typed unique_id has no MAC to bind, so only compare
        # when both a saved and a live MAC are present.
        if not self._expected_mac:
            return
        if seen and seen != self._expected_mac:
            raise UpdateFailed(
                f"MAC mismatch: configured {self._expected_mac}, "
                f"responder reported {seen}")

    async def _attach_latch(self, snapshot: dict) -> None:
        try:
            latch = await self.api.get_latch()
        except AuthFailed as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CannotConnect, BridgeOSApiError):
            return  # a missing/erroring latch endpoint must not fail the poll
        if isinstance(snapshot, dict) and isinstance(latch, dict):
            snapshot["latch_doc"] = latch

    async def _attach_profiles(self, snapshot: dict) -> None:
        try:
            profiles = await self.api.fetch_profiles()
        except AuthFailed as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CannotConnect, BridgeOSApiError):
            profiles = None
        if isinstance(snapshot, dict) and profiles is not None:
            snapshot["profiles_doc"] = profiles

    async def _attach_schedules(self, snapshot: dict) -> None:
        try:
            schedules = await self.api.fetch_schedules()
        except AuthFailed as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CannotConnect, BridgeOSApiError):
            schedules = None
        if isinstance(snapshot, dict) and schedules is not None:
            snapshot["schedules_doc"] = schedules
            # If the firmware has opened a schedule power window (or paused the
            # miner), it now owns the watts: a wear-guard timer armed BEFORE the
            # window began must never fire a stale PUT /v1/settings over it.
            # Cancel the queued zone write here, the moment the window is
            # observed in the fresh snapshot (an operator edit stays queued).
            self._polled_schedule_owns_watts = self._schedule_owns_watts(snapshot)
            if self._polled_schedule_owns_watts:
                self.cancel_zone_power_write()

    def _schedule_owns_watts(self, snapshot: Any = None) -> bool:
        """Whether the firmware schedule currently owns this miner's watts.

        True while a schedule power window is in force, or the miner is paused
        by its own schedule (``schedule_off`` / idle-pause / unsynced
        hold-paused): in either case the zone must not issue a wear-guarded
        ``PUT /v1/settings``. Evaluated against ``snapshot`` when given (the
        in-flight poll), otherwise the last delivered snapshot plus anything an
        in-flight poll has already seen.
        """
        if snapshot is None and self._polled_schedule_owns_watts:
            return True
        data = self.data if snapshot is None else snapshot
        if not isinstance(data, dict):
            return False
        sched = extract_schedule_state(data)
        if sched.schedule_paused:
            return True
        return sched.power_window_w is not None and sched.power_window_w > 0

    # ---- control writes (all refresh immediately on success) ----------------
    @property
    def zone_write_epoch(self) -> int:
        """The epoch a zone write must carry to stay valid (see above)."""
        return self._zone_write_epoch

    def _zone_write_revoked(self, zone_epoch: int) -> bool:
        """Whether a zone write decided in ``zone_epoch`` may no longer be sent."""
        return (self._zone_write_epoch != zone_epoch
                or self._schedule_owns_watts())

    async def async_set_power_limit(self, watts: float, *,
                                    user_initiated: bool = False,
                                    zone_epoch: Optional[int] = None) -> None:
        """Request a power-limit watt target through the NAND wear guard.

        Zone-originated writes (``user_initiated=False``) are suppressed while a
        firmware schedule power window owns the watts: writing would fight the
        firmware, so any queued zone write is cancelled instead. An explicit
        operator edit (``user_initiated=True``, e.g. the Power Limit number
        entity) always goes through, including when it has to wait out the wear
        interval first. The latest target wins, whoever asked for it.

        ``zone_epoch`` is the ``zone_write_epoch`` at which the zone decided on
        this target (default: now). A target revoked since then is dropped.
        """
        if zone_epoch is None:
            zone_epoch = self._zone_write_epoch
        if not user_initiated:
            if self._zone_write_epoch != zone_epoch:
                return  # stale: leave any newer queued target alone
            if self._schedule_owns_watts():
                self.cancel_zone_power_write()
                return
        now = self.hass.loop.time()
        decision = self._wear.request(watts, now,
                                      user_initiated=user_initiated)
        self._pending_user_initiated = (
            user_initiated and self._wear.pending_w is not None)
        if decision.dispatch:
            await self._commit_power(decision.watts, zone_epoch,
                                     user_initiated=user_initiated)
        elif decision.schedule_at is not None:
            self._arm_flush(decision.schedule_at - now)

    def _arm_flush(self, delay_s: float) -> None:
        if self._wear_unsub is not None:
            self._wear_unsub()
        self._wear_unsub = async_call_later(
            self.hass, max(0.0, delay_s), self._flush_pending)

    def _cancel_wear_flush(self) -> None:
        """Cancel a pending wear-guard flush timer, if one is armed."""
        if self._wear_unsub is not None:
            self._wear_unsub()
            self._wear_unsub = None

    @callback
    def cancel_zone_power_write(self) -> None:
        """Make sure no earlier zone-initiated watt target is written later.

        Drops the target queued in the wear guard and revokes every zone write
        already dispatched but not yet sent; one that is being sent right now is
        not retried if it fails. A queued operator edit is left alone.
        """
        self._zone_write_epoch += 1
        if not self._pending_user_initiated:
            self._cancel_wear_flush()
            self._wear.pending_w = None

    def _queue_retry(self, watts: float, user_initiated: bool) -> None:
        """Queue a target that met a backoff, never displacing an operator's."""
        if user_initiated or not self._pending_user_initiated:
            self._wear.pending_w = watts
            self._pending_user_initiated = user_initiated
        self._arm_flush(self._wear.retry_after - self.hass.loop.time())

    def _rearm_pending(self) -> None:
        """Arm the flush for a target queued while another write was handled."""
        if self._wear.pending_w is None:
            return
        now = self.hass.loop.time()
        due = self._wear.due_time()
        self._arm_flush((now if due is None else due) - now)

    async def _flush_pending(self, _now) -> None:
        self._wear_unsub = None
        user_initiated = self._pending_user_initiated
        # A schedule power window may have opened after this flush was armed:
        # the firmware now owns the watts, so drop the stale coalesced target
        # rather than committing a PUT /v1/settings over the window.
        if not user_initiated and self._schedule_owns_watts():
            self._wear.pending_w = None
            return
        now = self.hass.loop.time()
        decision = self._wear.flush(now)
        if decision.dispatch:
            self._pending_user_initiated = False
            # Revoking drops a queued zone target on the spot, so one that is
            # still queued here belongs to the current epoch.
            await self._commit_power(decision.watts, self._zone_write_epoch,
                                     user_initiated=user_initiated)
        elif decision.schedule_at is not None:
            self._arm_flush(decision.schedule_at - now)

    def _current_revision(self) -> Optional[int]:
        data = self.data or {}
        settings = data.get("settings") if isinstance(data, dict) else None
        if isinstance(settings, dict):
            rev = settings.get("desired_revision")
            if isinstance(rev, int):
                return rev
        return None

    def _effective_limit_w(self) -> Optional[float]:
        """The limit in force: our write since the last poll, else the snapshot."""
        applied = self._applied_in_poll
        if applied is not None and applied[0] == self._poll_seq:
            return float(applied[1])
        return snapshot_power_limit_w(self.data)

    def _abort_zone_write(self, zone_epoch: int) -> Optional[bool]:
        """Forget a revoked zone write: nothing was committed, nothing retries.

        Returns the result to report (see :meth:`async_apply_limit_now`).
        """
        self._wear.note_aborted()
        self._rearm_pending()
        # Superseded comes first: a window that opened as well must not make the
        # caller park a miner that a later zone decision already handles.
        return None if self._zone_write_epoch != zone_epoch else False

    async def _commit_power(self, watts: float, zone_epoch: int, *,
                            user_initiated: bool = False) -> Optional[bool]:
        """Commit a watt limit under the per-coordinator write lock.

        Returns True on success (or when the limit is already in force), and a
        falsy value on failure, an active backoff, a revoked zone write, or a
        target deferred because another write landed while this one waited.
        """
        async with self._power_write_lock:
            # A schedule power window may have opened, or the zone revoked this
            # write (cap drop, park), while we waited for the lock.
            if not user_initiated and self._zone_write_revoked(zone_epoch):
                return self._abort_zone_write(zone_epoch)
            now = self.hass.loop.time()
            # Re-check inside the lock: a concurrent write (a stagger-timer
            # pre-wake apply and a poll-refresh flush can arrive together at
            # t = retry_after) may have already landed this exact target or
            # opened a backoff while we waited for the lock. Never issue a
            # duplicate PUT.
            if (self._wear.retry_after is not None
                    and now < self._wear.retry_after):
                self._queue_retry(watts, user_initiated)
                return False
            # An operator's figure is only in force when it matches exactly.
            live = self._effective_limit_w()
            slack = 0.0 if user_initiated else self._wear.deadband_w
            if live is not None and abs(live - int(round(watts))) <= slack:
                self._wear.note_committed(watts, now)
                self._rearm_pending()
                return True
            # The wear guard cleared this write before it waited for the lock.
            # If an immediate reduction was committed meanwhile, wait out the
            # wear interval again. A target queued since then is newer: keep it.
            if self._wear.must_wait(now):
                self._wear.note_aborted()
                if self._wear.pending_w is None:
                    self._wear.pending_w = watts
                    self._pending_user_initiated = user_initiated
                self._rearm_pending()
                return False
            return await self._commit_power_locked(
                watts, zone_epoch, user_initiated=user_initiated)

    async def _commit_power_locked(self, watts: float, zone_epoch: int, *,
                                   user_initiated: bool = False
                                   ) -> Optional[bool]:
        """Issue the actual power-limit write. Caller holds ``_write_lock``."""
        def may_send() -> bool:
            return user_initiated or not self._zone_write_revoked(zone_epoch)

        put_attempted = False

        def before_attempt() -> bool:
            nonlocal put_attempted
            if not may_send():
                return False
            put_attempted = True
            return True

        try:
            revision = self._current_revision()
            if revision is None:
                fresh = await self.api.get("/v1/settings")
                # That read yielded, so a power window may have opened, or the
                # zone revoked this write, meanwhile. The client asks again
                # before each send, as a login yields too.
                if not may_send():
                    return self._abort_zone_write(zone_epoch)
                revision = fresh.get("desired_revision")
            if not isinstance(revision, int):
                raise BridgeOSApiError("settings revision unavailable")
            await self.api.set_power_limit(revision, watts,
                                           before_attempt=before_attempt)
        except WriteRevoked:
            return self._abort_zone_write(zone_epoch)
        except (BridgeOSApiError, CannotConnect) as err:
            if not put_attempted and not may_send():
                # Revoked before anything was sent (the revision read or a
                # login failed): the same abort as any other unsent write.
                return self._abort_zone_write(zone_epoch)
            # The write did not succeed (e.g. refusal or an expected_revision
            # conflict): do NOT record it as committed; refresh the snapshot so
            # the next attempt uses a fresh revision, keep the target pending,
            # and arm a bounded retry (never tight-loop, never silently drop).
            LOGGER.warning("BridgeOS power-limit write failed (%s): %s",
                           self.mac, err)
            if not may_send():
                # Revoked while it was being sent: never retry this target.
                self._wear.note_aborted()
                await self.async_request_refresh()
                self._rearm_pending()
                return False
            if self._wear.pending_w is None:
                self._pending_user_initiated = user_initiated
            self._wear.note_failed(watts, self.hass.loop.time(),
                                   RETRY_BACKOFF_S)
            await self.async_request_refresh()
            if not may_send():
                # Revoked while refreshing: drop the target and its backoff. A
                # target queued by someone else since then is kept.
                if self._schedule_owns_watts():
                    self.cancel_zone_power_write()
                self._wear.retry_after = None
                self._rearm_pending()
            elif self._wear.pending_w is not None:
                self._arm_flush(RETRY_BACKOFF_S)
            return False
        self._wear.note_committed(watts, self.hass.loop.time())
        # Record the limit now in force for THIS poll generation, so a
        # concurrent lock-holder on the same snapshot coalesces instead of
        # issuing a duplicate PUT (and still writes when it needs a lower limit).
        self._applied_in_poll = (self._poll_seq, int(round(watts)))
        await self.async_request_refresh()
        # A newer target may have arrived while this write was in flight.
        self._rearm_pending()
        return True

    async def async_apply_limit_now(
            self, watts: float, *,
            zone_epoch: Optional[int] = None) -> Optional[bool]:
        """Commit a zone's watt limit now, bypassing the wear interval.

        Used before waking a parked miner and to pull an over-cap miner down.
        Returns True if the safe limit is in force (already at/below the target,
        or the write succeeded); False if a backoff is active, a schedule power
        window owns the watts, or the write failed, so the caller must NOT
        energize the miner (or must park it); None if a later zone decision
        revoked this write before it was sent, so the caller must leave the
        miner to that decision.

        ``zone_epoch`` is the ``zone_write_epoch`` at which the zone decided on
        this target. Without it the target is decided now, and supersedes every
        earlier zone write.

        Every decision is made INSIDE the per-coordinator write lock, with no
        fast-return beforehand: acquiring the lock first means an in-flight
        3,000 W write has fully completed (so last_sent_w reflects it) before we
        decide whether a 1,250 W write is still needed.
        """
        # Quantize the target DOWN to whole watts once, and use it everywhere:
        # the PUT payload and every comparison. Otherwise a fractional caller
        # (1166.667) would write int(round(.)) = 1167 and then fail the later
        # 1167 <= 1166.667 skip check, re-writing forever.
        wanted_w = int(math.floor(float(watts)))
        if zone_epoch is None:
            # This target supersedes anything the zone asked for earlier: an
            # older, higher one must not flush on top of it.
            self.cancel_zone_power_write()
            zone_epoch = self._zone_write_epoch
        elif self._zone_write_epoch != zone_epoch:
            return None
        async with self._power_write_lock:
            # Superseded while waiting: the later decision owns this miner, so
            # never report a refusal below, which would make the caller park it.
            if self._zone_write_epoch != zone_epoch:
                return None
            # Validate against the CURRENT snapshot's selectable range, read
            # INSIDE the lock so a range that changed while we waited is
            # honoured. The check is UNCONDITIONAL: a usable integer-watt
            # [ceil(min_w), floor(max_w)] window must be present and contain the
            # target. A miner that lost its snapshot or dropped both bounds to
            # null (e.g. transitioned to no_session while we waited on the lock)
            # has no valid range, so refuse BEFORE queuing onto the wear guard,
            # skipping, or writing -- the miner is never energized blind.
            if self.data is None:
                return False
            # A schedule power window may have opened while we waited: writing
            # now would clobber the saved base limit under the firmware.
            if self._schedule_owns_watts():
                return False
            power = self.data.get("power") or {}
            bounds = normalize_watt_bounds(power.get("selectable_min_w"),
                                           power.get("selectable_max_w"))
            if bounds is None or not (bounds[0] <= wanted_w <= bounds[1]):
                return False
            now = self.hass.loop.time()
            # Backoff first: a prior failed write still cooling down must not be
            # followed by a second sequential retry here.
            if (self._wear.retry_after is not None
                    and now < self._wear.retry_after):
                self._queue_retry(wanted_w, False)
                return False
            applied = self._applied_in_poll
            if applied is not None and applied[0] == self._poll_seq:
                # An earlier lock-holder already wrote in THIS poll generation:
                # the effective current limit is exactly what it wrote. Skip iff
                # that is already at/below target -- coalescing concurrent equal
                # calls to one PUT, but still writing a lower target after a
                # higher write landed in the same generation.
                if applied[1] <= wanted_w:
                    return True
                return await self._commit_power_locked(wanted_w, zone_epoch)
            # New poll generation (or nothing written yet this generation): rely
            # on the live snapshot with NO deadband slack. Skip only when the
            # live limit is known AND already at/below target AND our last write
            # (if any) was too. A missing live limit, or one above target by
            # even 1 W, forces the write.
            live = snapshot_power_limit_w(self.data)
            last = self._wear.last_sent_w
            if (live is not None and live <= wanted_w
                    and (last is None or last <= wanted_w)):
                return True
            return await self._commit_power_locked(wanted_w, zone_epoch)

    async def async_curtail(self, level: str,
                            bypass_delay: Optional[bool] = None) -> None:
        await self.api.curtail(level, bypass_delay)
        await self.async_request_refresh()

    async def async_reboot(self) -> None:
        await self.api.reboot()
        await self.async_request_refresh()

    async def async_locate(self, enabled: bool,
                           duration_s: Optional[int] = None) -> None:
        await self.api.locate(enabled, duration_s)
        await self.async_request_refresh()

    async def async_clear_latch(self) -> None:
        await self.api.clear_latch()
        await self.async_request_refresh()

    async def async_apply_profile(self, profile_id: str) -> None:
        revision = self._current_revision()
        if revision is None:
            fresh = await self.api.get("/v1/settings")
            revision = fresh.get("desired_revision")
        if not isinstance(revision, int):
            raise BridgeOSApiError("settings revision unavailable")
        await self.api.apply_profile(profile_id, revision)
        await self.async_request_refresh()

    # ---- schedule writes (admin; serialised read-modify-write) --------------
    async def _fetch_schedules_doc(self) -> dict:
        doc = await self.api.fetch_schedules()
        if not isinstance(doc, dict):
            raise BridgeOSApiError("the miner did not return a schedules document")
        return doc

    @staticmethod
    def _schedules_revision(doc: dict) -> Optional[int]:
        rev = doc.get("revision")
        return rev if isinstance(rev, int) and not isinstance(rev, bool) else None

    async def _commit_schedules(self, build_doc) -> None:
        """Fetch fresh, build the body, validate, PUT at the live revision.

        ``build_doc(fresh_doc)`` returns the validate/PUT body. On a
        ``revision_conflict`` the whole read-modify-write is retried once
        against the now-current revision; any other refusal propagates.
        """
        conflict: Optional[BridgeOSApiError] = None
        for attempt in range(2):
            fresh = await self._fetch_schedules_doc()
            revision = self._schedules_revision(fresh)
            if revision is None:
                raise BridgeOSApiError("the schedules document has no revision")
            document = build_doc(fresh)
            await self.api.validate_schedules(document)
            try:
                await self.api.put_schedules(document, expected_revision=revision)
            except BridgeOSApiError as err:
                if getattr(err, "reason", None) == "revision_conflict" and attempt == 0:
                    conflict = err
                    continue
                raise
            await self.async_request_refresh()
            return
        if conflict is not None:
            raise conflict

    async def async_set_schedules_enabled(self, enabled: bool) -> None:
        async with self._schedule_write_lock:
            await self._commit_schedules(
                lambda fresh: {**schedules_body(fresh), "enabled": bool(enabled)}
            )

    async def async_set_schedules(self, document: dict) -> None:
        """Validate then commit a full schedules document (operator-supplied)."""
        async with self._schedule_write_lock:
            await self._commit_schedules(lambda _fresh: schedules_body(document))

    async def async_upsert_schedule_rule(self, rule: dict,
                                         **top_level_overrides) -> None:
        async with self._schedule_write_lock:
            def build(fresh: dict) -> dict:
                body = schedules_body(fresh)
                new_rules, _assigned = upsert_rule(list(body.get("rules") or []), rule)
                body["rules"] = new_rules
                for key, value in top_level_overrides.items():
                    body[key] = value
                return body

            await self._commit_schedules(build)

    async def async_delete_schedule_rule(self, rule_id: int) -> None:
        async with self._schedule_write_lock:
            def build(fresh: dict) -> dict:
                body = schedules_body(fresh)
                new_rules, removed = delete_rule(list(body.get("rules") or []),
                                                 int(rule_id))
                if not removed:
                    raise ScheduleError(f"no schedule rule with id {rule_id}")
                body["rules"] = new_rules
                return body

            await self._commit_schedules(build)

    async def async_skip_schedule(self) -> None:
        async with self._schedule_write_lock:
            await self.api.skip_schedule()
            await self.async_request_refresh()

    @callback
    def async_shutdown_timers(self) -> None:
        self.cancel_zone_power_write()
        self._cancel_wear_flush()


@dataclass
class BridgeOSMinerRuntime:
    coordinator: BridgeOSDataCoordinator
    api: "ApiClient"
    mac: str
    base_url: str
    read_only: bool

    async def async_shutdown(self) -> None:
        self.coordinator.async_shutdown_timers()


@dataclass
class BridgeOSZoneRuntime:
    controller: "ZoneController"
    member_entry_ids: list[str] = field(default_factory=list)

    async def async_shutdown(self) -> None:
        await self.controller.async_shutdown()


def _opt(entry: "ConfigEntry", key: str, default: Any) -> Any:
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)


async def async_setup_miner_entry(hass: HomeAssistant,
                                  entry: "ConfigEntry") -> None:
    """Validate identity (fail closed) and start a miner coordinator."""
    tier = entry.data.get(CONF_AUTH_TIER, AUTH_TIER_OPEN_READ)
    api = build_client(hass, entry.data, tier=tier)
    try:
        await api.validate_identity()
        if tier == AUTH_TIER_ADMIN:
            await api.login_admin()
        elif tier == AUTH_TIER_VIEWER:
            await api.verify_viewer_key()
    except NotBridgeOSDeviceError as err:
        raise ConfigEntryError(
            "this device is not a BridgeOS miner; integration not loaded"
        ) from err
    except AuthFailed as err:
        # Revoked admin password or viewer key: trigger HA's reauth flow.
        raise ConfigEntryAuthFailed(str(err)) from err
    except (CannotConnect, BridgeOSApiError) as err:
        raise ConfigEntryNotReady(str(err)) from err

    poll_interval = int(_opt(entry, CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_S))
    # Use .get so a missing saved MAC key never raises KeyError here: it becomes
    # None and routes cleanly through fail-closed protected MAC validation
    # (UpdateFailed on admin/viewer) or the host fallback on open_read.
    saved_mac = entry.data.get(CONF_MAC)
    coordinator = BridgeOSDataCoordinator(
        hass, entry, api,
        poll_interval=poll_interval,
        mac=saved_mac,
        read_only=(tier != AUTH_TIER_ADMIN),
        tier=tier,
        wear_min_interval=float(_opt(entry, CONF_WEAR_MIN_INTERVAL,
                                     DEFAULT_WEAR_MIN_INTERVAL_S)),
        wear_deadband=float(_opt(entry, CONF_WEAR_DEADBAND,
                                 DEFAULT_WEAR_DEADBAND_W)),
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = BridgeOSMinerRuntime(
        coordinator=coordinator,
        api=api,
        mac=coordinator.stable_id,  # always non-empty (MAC or host-typed id)
        base_url=entry.data.get(CONF_BASE_URL),
        read_only=(tier != AUTH_TIER_ADMIN),
    )


async def async_setup_zone_entry(hass: HomeAssistant,
                                 entry: "ConfigEntry") -> BridgeOSZoneRuntime:
    """Register the runtime so platforms can restore controls before startup."""
    from .zone import ZoneController

    controller = ZoneController(hass, entry)
    runtime = BridgeOSZoneRuntime(
        controller=controller,
        member_entry_ids=list(controller.member_entry_ids),
    )
    hass.data[DOMAIN][entry.entry_id] = runtime
    return runtime
