"""In-memory multi-miner heating / solar zone controller.

A zone opens no network sockets of its own: it reads its member miners'
coordinator snapshots in RAM and dispatches curtail/watt targets back through
each miner's coordinator (and that miner's NAND wear guard). It combines a
bounded PI thermostat and a ``Zone Power Budget`` into a single demand, runs the
efficiency-first parallel split allocator, and enforces the hard
over-temperature cutoff and the operator-selected sensor-loss policy.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .api_core import snapshot_power_limit_w
from .schedules import extract_schedule_state
from .const import (
    CONF_FOLLOW_CLIMATE_SETPOINT,
    CONF_LEAD_OFFSET_C,
    CONF_MAX_ROOM_CUTOFF_C,
    CONF_MIN_OFF_S,
    CONF_MIN_ON_S,
    CONF_REGULATION_MODE,
    CONF_SENSOR_STALE_TIMEOUT,
    CONF_SENSOR_UNAVAILABLE_POLICY,
    CONF_STAGGER_START_S,
    CONF_TEMPERATURE_ENTITY,
    CONF_ZONE_MAX_W,
    CONF_ZONE_MEMBERS,
    CURTAIL_OVERSHOOT_C,
    DEFAULT_LEAD_OFFSET_C,
    DEFAULT_MAX_ROOM_CUTOFF_AIR_C,
    DEFAULT_MIN_OFF_S,
    DEFAULT_MIN_ON_S,
    DEFAULT_SENSOR_STALE_TIMEOUT_S,
    DEFAULT_STAGGER_START_S,
    DOMAIN,
    POLICY_CURTAIL_OFF,
    POLICY_DROP_TO_MIN,
    POLICY_HOLD_LAST,
    PRESET_COMFORT,
    PRESET_ECO,
    PRESET_MANUAL_BUDGET,
    REGULATION_THROTTLE_ONLY,
    REGULATION_THROTTLE_THEN_CURTAIL,
)
from .temperature import StateView, follow_setpoint_c, read_ambient_c
from .zone_allocator import (
    MinerInfo,
    PIThermostat,
    ZoneAllocator,
    evaluate_cutoff,
    live_over_cap,
    normalize_watt_bounds,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import BridgeOSDataCoordinator

LOGGER = logging.getLogger(__package__)

CONTROL_TICK = timedelta(seconds=15)
ECO_SETBACK_C = 1.5
CUTOFF_HYSTERESIS_C = 1.5
HVAC_OFF = "off"
HVAC_HEAT = "heat"


def _opt(entry: "ConfigEntry", key, default):
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)


class ZoneController:
    """Runtime brain for one heating/solar zone."""

    def __init__(self, hass: HomeAssistant, entry: "ConfigEntry") -> None:
        self.hass = hass
        self.entry = entry
        self.member_entry_ids: list[str] = list(
            _opt(entry, CONF_ZONE_MEMBERS, []))
        self.temperature_entity: Optional[str] = _opt(
            entry, CONF_TEMPERATURE_ENTITY, None)
        self.zone_max_w: float = float(_opt(entry, CONF_ZONE_MAX_W, 0.0))
        self.max_room_cutoff_c: float = float(
            _opt(entry, CONF_MAX_ROOM_CUTOFF_C, DEFAULT_MAX_ROOM_CUTOFF_AIR_C))
        self.sensor_stale_timeout_s: float = float(
            _opt(entry, CONF_SENSOR_STALE_TIMEOUT, DEFAULT_SENSOR_STALE_TIMEOUT_S))
        self.sensor_policy: str = _opt(
            entry, CONF_SENSOR_UNAVAILABLE_POLICY, POLICY_CURTAIL_OFF)
        self.regulation_mode: str = _opt(
            entry, CONF_REGULATION_MODE, REGULATION_THROTTLE_THEN_CURTAIL)
        self.follow_climate_setpoint: bool = bool(
            _opt(entry, CONF_FOLLOW_CLIMATE_SETPOINT, False))
        self.lead_offset_c: float = float(
            _opt(entry, CONF_LEAD_OFFSET_C, DEFAULT_LEAD_OFFSET_C))

        self.allocator = ZoneAllocator(
            min_on_s=float(_opt(entry, CONF_MIN_ON_S, DEFAULT_MIN_ON_S)),
            min_off_s=float(_opt(entry, CONF_MIN_OFF_S, DEFAULT_MIN_OFF_S)),
            stagger_start_s=float(
                _opt(entry, CONF_STAGGER_START_S, DEFAULT_STAGGER_START_S)),
        )
        self.pi = PIThermostat(kp_w_per_c=1000.0, ki_w_per_c_s=1.0, cap_w=0.0)

        # Operator-facing zone state.
        self.hvac_mode: str = HVAC_HEAT
        self.preset: str = PRESET_COMFORT
        self.target_temp_c: float = 21.0
        self.target_restored = False
        self.budget_w: Optional[float] = None  # None = no external cap

        # Live computed state (read by entities).
        self.current_temp_c: Optional[float] = None
        self.demand_w: float = 0.0
        self.heating: bool = False
        self.sensor_fault: bool = False
        self._cutoff_tripped: bool = False

        self._listeners: list = []
        self._unsub = []
        self._last_control_mono: Optional[float] = None

        # Safety coordination for staggered starts. ``_safety_epoch`` is a
        # monotonic counter bumped on every park/cutoff/OFF/cap-shed; a delayed
        # start that sees it advance during its awaited watt write aborts.
        self._hard_park: bool = False
        self._safety_epoch: int = 0
        self._last_cap: Optional[float] = None
        self._target_active: set[str] = set()
        # Latest per-MAC desired watt limit from the most recent allocation, so
        # a delayed start applies the CURRENT target (not the one cached when it
        # was scheduled) when it finally fires.
        self._target_watts: dict[str, float] = {}
        # Set once the zone is torn down: an in-flight pre-wake write must never
        # go on to uncurtail a miner after unload.
        self._closed: bool = False
        # Pending staggered-start timers, keyed by MAC, so they can be
        # cancelled the instant a park/cutoff/OFF decision supersedes them.
        self._wake_unsubs: dict[str, callable] = {}

    # ---- lifecycle ----------------------------------------------------------
    async def async_start(self) -> None:
        if self.temperature_entity:
            self._unsub.append(async_track_state_change_event(
                self.hass, [self.temperature_entity], self._on_temp_event))
        for runtime in self._member_runtimes():
            self._unsub.append(
                runtime.coordinator.async_add_listener(self._on_member_update))
        self._unsub.append(async_track_time_interval(
            self.hass, self._on_tick, CONTROL_TICK))
        await self._async_control()

    async def async_shutdown(self) -> None:
        # Mark closed and advance the safety epoch BEFORE cancelling timers, so
        # any pre-wake write already awaiting re-checks and abandons its
        # curtail("none") instead of energizing a miner in a torn-down zone.
        self._closed = True
        self._safety_epoch += 1
        self._target_active = set()
        self._cancel_all_wakes()
        for runtime in self._member_runtimes():
            runtime.coordinator.cancel_zone_power_write()
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    def async_add_listener(self, update_callback) -> callable:
        self._listeners.append(update_callback)

        def remove():
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return remove

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    # ---- member access ------------------------------------------------------
    def _member_runtimes(self) -> list:
        store = self.hass.data.get(DOMAIN, {})
        out = []
        for entry_id in self.member_entry_ids:
            runtime = store.get(entry_id)
            if runtime is not None and hasattr(runtime, "coordinator"):
                out.append(runtime)
        return out

    def _registered_coordinator(self, mac: str):
        """The currently registered coordinator for a member id, or ``None``.

        Looked up live from the zone registry so a delayed start never acts
        through a stale coordinator reference captured before the member was
        removed, reloaded, or replaced by a new coordinator instance. Keyed by
        the coordinator's non-empty ``stable_id`` (MAC or host-typed id).
        """
        for runtime in self._member_runtimes():
            coord = runtime.coordinator
            if coord.stable_id == mac:
                return coord
        return None

    def _member_infos(self) -> tuple[list[MinerInfo], dict]:
        infos: list[MinerInfo] = []
        coord_by_mac: dict = {}
        for runtime in self._member_runtimes():
            coord: "BridgeOSDataCoordinator" = runtime.coordinator
            snap = coord.data or {}
            power = snap.get("power") or {}
            supervisor = snap.get("supervisor") or {}
            curtail = snap.get("curtail") or {}
            # A reachable miner is one whose last poll succeeded: a hard safety
            # park (bare ``curtail: off``) can still drive it even when its watt
            # bounds are missing. ``base_healthy`` additionally requires a
            # non-latched supervisor and governs normal selection/throttling.
            reachable = bool(coord.last_update_success)
            base_healthy = reachable and not supervisor.get("latched")
            sched = extract_schedule_state(snap)
            schedule_paused = bool(sched.schedule_paused)
            schedule_power_w = sched.power_window_w if (
                sched.power_window_w is not None and sched.power_window_w > 0
                and not schedule_paused) else None
            # Snap the selectable span to PUT's integer-watt domain at the
            # boundary; an unrepresentable span (fractional, inverted, or
            # non-finite) forces the miner unhealthy so it is never selected.
            norm = normalize_watt_bounds(power.get("selectable_min_w"),
                                         power.get("selectable_max_w"))
            if schedule_power_w is not None:
                # The firmware schedule owns this miner's watts: model its real
                # fixed draw and relax the selectable-range gate (that span only
                # governs operator PUT writes, which the zone never sends here).
                # Round the pinned draw UP so a fractional window is accounted
                # against the cap at its true ceiling, never floored under it.
                w = float(math.ceil(schedule_power_w))
                healthy = base_healthy
                min_w, max_w = w, w
            elif norm is None:
                healthy = False
                min_w, max_w = 0.0, 0.0
            else:
                healthy = base_healthy
                min_w, max_w = float(norm[0]), float(norm[1])
            curtailed = curtail.get("level") == "off"
            draw = power.get("watts")
            infos.append(MinerInfo(
                mac=coord.stable_id, healthy=bool(healthy),
                min_w=min_w, max_w=max_w, curtailed=curtailed,
                desired_w=snapshot_power_limit_w(snap),
                schedule_paused=schedule_paused,
                schedule_power_w=schedule_power_w,
                reachable=reachable,
                draw_w=float(draw) if isinstance(draw, (int, float)) else None))
            coord_by_mac[coord.stable_id] = coord
        return infos, coord_by_mac

    def _sum_max(self, infos: list[MinerInfo]) -> float:
        # A schedule-paused miner contributes no heating capacity (it is held
        # off by its own firmware), so it is excluded from the zone ceiling.
        return sum(m.max_w for m in infos if m.healthy and not m.schedule_paused)

    def _effective_cap(self, infos: list[MinerInfo]) -> float:
        """Hard ceiling on total allocated watts.

        ``min(sum(max_w), zone_max_w, zone_power_budget_w)`` -- the operator's
        power budget is as hard a ceiling as the breaker/circuit ``zone_max_w``,
        so a breaker or solar cap is never exceeded.
        """
        cap = self._sum_max(infos)
        if self.zone_max_w > 0:
            cap = min(cap, self.zone_max_w)
        if self.budget_w is not None:
            cap = min(cap, max(0.0, self.budget_w))
        # Floor to whole watts: the cap is an integer-watt ceiling, so a
        # fractional operator budget can never admit a sub-watt of headroom.
        return float(math.floor(cap)) if math.isfinite(cap) else cap

    # ---- temperature reading ------------------------------------------------
    def _read_temperature(self) -> tuple[StateView | None, float | None, datetime | None]:
        if not self.temperature_entity:
            return None, None, None
        state = self.hass.states.get(self.temperature_entity)
        if state is None:
            return None, None, None
        domain = self.temperature_entity.split(".", 1)[0]
        view = StateView(domain=domain, state=state.state,
                         attributes=dict(state.attributes))
        system_unit = self.hass.config.units.temperature_unit
        ambient = read_ambient_c(view, system_unit=system_unit)
        reported = (getattr(state, "last_reported", None)
                    or getattr(state, "last_updated", None))
        return view, ambient, reported

    def _is_stale(self, ambient: float | None, reported: datetime | None) -> bool:
        if ambient is None:
            return True
        if self.sensor_stale_timeout_s <= 0 or reported is None:
            return False
        return (dt_util.utcnow() - reported).total_seconds() > self.sensor_stale_timeout_s

    # ---- events -------------------------------------------------------------
    @callback
    def _on_member_update(self) -> None:
        self.hass.async_create_task(self._async_control())

    @callback
    def _on_temp_event(self, _event: Event) -> None:
        self.hass.async_create_task(self._async_control())

    @callback
    def _on_tick(self, _now) -> None:
        self.hass.async_create_task(self._async_control())

    # ---- control loop -------------------------------------------------------
    async def _async_control(self) -> None:
        now_mono = self.hass.loop.time()
        dt_s = 0.0
        if self._last_control_mono is not None:
            dt_s = now_mono - self._last_control_mono
        self._last_control_mono = now_mono

        infos, coord_by_mac = self._member_infos()
        if not infos:
            return

        system_unit = self.hass.config.units.temperature_unit
        view, ambient, reported = self._read_temperature()
        self.current_temp_c = ambient

        # Off: park everyone, bypass dwell.
        if self.hvac_mode == HVAC_OFF:
            self.sensor_fault = False
            await self._hard_park_all(infos, coord_by_mac, now_mono)
            self._notify()
            return

        # Follow Smart Thermostat: an upstream OFF/COOL/FAN/DRY state means the
        # room does not want heat right now. Park immediately, bypassing dwell,
        # exactly like HVAC OFF -- and ahead of the Manual Budget preset, so a
        # fixed budget never keeps miners heating a room the thermostat has shut
        # off. (When the thermostat is HEAT/AUTO, demand follows its setpoint.)
        if self._follow_demand_zero(view, system_unit):
            self.sensor_fault = False
            await self._hard_park_all(infos, coord_by_mac, now_mono)
            self._notify()
            return

        # Hard over-temperature cutoff (uses ambient when available).
        self._cutoff_tripped = evaluate_cutoff(
            ambient, self.max_room_cutoff_c, self._cutoff_tripped,
            CUTOFF_HYSTERESIS_C)
        if self._cutoff_tripped:
            await self._hard_park_all(infos, coord_by_mac, now_mono)
            self._notify()
            return

        # Sensor-loss handling.
        stale = self._is_stale(ambient, reported)
        self.sensor_fault = stale
        if stale:
            await self._apply_sensor_policy(infos, coord_by_mac, now_mono)
            self._notify()
            return

        demand = self._compute_demand(view, ambient, infos, dt_s, system_unit)
        self.demand_w = demand
        self.heating = demand > 0
        self._hard_park = False
        cap = self._effective_cap(infos)
        # A dropping cap (budget or breaker limit lowered) is a safety event:
        # bump the epoch so any in-flight staggered start re-verifies and aborts
        # if it would now breach the lower ceiling. Watt targets still queued
        # from under the old cap are cancelled; this tick issues new ones.
        if self._last_cap is not None and cap < self._last_cap - 1e-9:
            self._safety_epoch += 1
            self._cancel_zone_writes(coord_by_mac)
        self._last_cap = cap
        commands = self.allocator.allocate(demand, infos, now_mono, cap_w=cap)
        # The miners the allocator now intends to run: the delayed-start
        # callbacks check this set before uncurtailing.
        self._target_active = self.allocator.active_macs()
        # Any queued start whose miner is no longer in the active set (it went
        # unhealthy, or the cap/demand deselected it) is cancelled now, so a
        # stale 10 s timer cannot fire a resume for a unit the allocator has
        # dropped while another miner has taken its budget share.
        for mac in [m for m in self._wake_unsubs if m not in self._target_active]:
            self._cancel_wake(mac)
        # Latest desired watts per miner, so a pending stagger applies the
        # current (possibly lowered) limit when it fires, not a stale one. A
        # command with ``watts is None`` (a schedule-pinned miner the firmware
        # owns) is excluded, which DROPS any prior entry for that MAC: a pending
        # stagger then never re-applies a leftover flex target to a miner that
        # has since entered a firmware-owned power window.
        self._target_watts = {c.mac: c.watts for c in commands
                              if c.watts is not None}
        await self._dispatch(commands, coord_by_mac,
                             over_cap=live_over_cap(infos, cap))
        self._notify()

    def _follow_demand_zero(self, view, system_unit) -> bool:
        """Whether Follow mode says the upstream thermostat wants no heat."""
        if not self.follow_climate_setpoint:
            return False
        if view is None or view.domain != "climate":
            return False
        follow = follow_setpoint_c(view, self.lead_offset_c,
                                   system_unit=system_unit)
        return bool(follow.available and follow.demand_zero)

    async def _hard_park_all(self, infos, coord_by_mac, now_mono) -> None:
        """Park every miner now: cancel pending starts and bypass dwell."""
        self.heating = False
        self.demand_w = 0.0
        self._hard_park = True
        self._safety_epoch += 1  # abort any in-flight staggered start
        self._target_active = set()
        self._target_watts = {}
        self._cancel_all_wakes()
        self._cancel_zone_writes(coord_by_mac)
        # No heat is wanted: unwind the thermostat so resume does not surge.
        self.pi.reset()
        await self._dispatch(self.allocator.force_off(infos, now_mono),
                             coord_by_mac)

    def _compute_demand(self, view, ambient, infos, dt_s, system_unit) -> float:
        cap = self._effective_cap(infos)
        if self.preset == PRESET_MANUAL_BUDGET:
            return cap

        target = self.target_temp_c
        if (view is not None and view.domain == "climate"
                and self.follow_climate_setpoint):
            follow = follow_setpoint_c(view, self.lead_offset_c,
                                       system_unit=system_unit)
            if follow.available:
                if follow.demand_zero:
                    return 0.0
                if follow.target_c is not None:
                    target = follow.target_c
        if self.preset == PRESET_ECO:
            target -= ECO_SETBACK_C

        affordable = [m for m in infos
                      if m.healthy and not m.schedule_paused and m.min_w <= cap]
        if not affordable:
            self.pi.reset()
            return 0.0
        floor = min(m.min_w for m in affordable)
        running = [m for m in affordable if not m.curtailed]
        if ambient >= target:
            # Hold the last stage at minimum. Once parked, stay parked in
            # the overshoot band until the room cools back to the setpoint.
            self.pi.integral = floor
            if self.regulation_mode == REGULATION_THROTTLE_ONLY:
                return floor
            if (ambient >= target + CURTAIL_OVERSHOOT_C
                    or (ambient > target and not running)):
                return 0.0
            return floor

        self.pi.cap_w = cap
        self.pi.kp_w_per_c = cap / 3.0
        self.pi.ki_w_per_c_s = self.pi.kp_w_per_c / 600.0
        if self.pi.integral == 0.0:
            # Start from the live output without counting the proportional
            # contribution twice. A cold start needs at least one miner.
            live = sum(m.desired_w or m.min_w for m in running)
            proportional = self.pi.kp_w_per_c * (target - ambient)
            self.pi.integral = max(floor, min(live, cap) - proportional)
        q = self.pi.compute(target, ambient, dt_s, cap_w=cap)
        return max(floor, min(q, cap))

    async def _apply_sensor_policy(self, infos, coord_by_mac, now_mono) -> None:
        if self.sensor_policy == POLICY_CURTAIL_OFF:
            # Treat a lost sensor like OFF: park all and cancel pending starts.
            await self._hard_park_all(infos, coord_by_mac, now_mono)
        elif self.sensor_policy == POLICY_DROP_TO_MIN:
            # Hold the already-running miners at min; never start a new one
            # blind, so cancel any in-flight stagger and block fresh wakes. The
            # hard cap is enforced inside hold_min: a flexible miner that cannot
            # sit within the cap, and any running firmware-pinned miner (whose
            # watts cannot be throttled down), is shed rather than left drawing
            # over the ceiling. A blind hold always invalidates pending starts,
            # and a dropping cap is tracked so the epoch advances for it too.
            self.heating = False
            self._hard_park = True
            cap = self._effective_cap(infos)
            self._safety_epoch += 1
            self._last_cap = cap
            self._cancel_all_wakes()
            self._cancel_zone_writes(coord_by_mac)
            self._target_active = set()
            await self._dispatch(
                self.allocator.hold_min(infos, now_mono, cap_w=cap),
                coord_by_mac,
                over_cap=live_over_cap(infos, cap, measured=True))
        elif self.sensor_policy == POLICY_HOLD_LAST:
            # Hold last output: a healthy miner keeps running untouched. But a
            # miner that has newly latched, gone unhealthy, or had its OWN
            # schedule pause it is dropped from the held set and its pending
            # start cancelled -- hold-last never wakes/resumes such a unit.
            # (_do_wake re-checks latch, health and schedule too, so an
            # already-queued start cannot slip through.) Holding also means no
            # watt target queued before the sensor was lost may flush later,
            # where it could raise a miner above a cap that has since dropped.
            self._cancel_zone_writes(coord_by_mac)
            for m in infos:
                if not m.healthy or m.schedule_paused:
                    self._cancel_wake(m.mac)
                    self._target_active.discard(m.mac)
            # Enforce the hard cap: if a lowered breaker/budget cap no longer
            # admits the live running floor (or a firmware-pinned window), this
            # is a safety event -- advance the epoch, cancel every pending wake
            # (so a dropped budget never wakes an over-cap miner), and shed the
            # heaviest miners until the remaining floor fits. Hold-last must
            # never leave a miner drawing over a cap that just dropped beneath
            # it, nor resume one it cannot afford.
            cap = self._effective_cap(infos)
            cap_dropped = (self._last_cap is not None
                           and cap < self._last_cap - 1e-9)
            self._last_cap = cap
            shed = self.allocator.shed_over_cap(infos, now_mono, cap)
            if shed or cap_dropped:
                self._safety_epoch += 1
                self._cancel_all_wakes()
                self._target_active = set(self.allocator.active_macs())
            if shed:
                await self._dispatch(shed, coord_by_mac)

    # ---- dispatch -----------------------------------------------------------
    @staticmethod
    def _cancel_zone_writes(coord_by_mac) -> None:
        """Drop every member's not-yet-sent zone watt write."""
        for coord in coord_by_mac.values():
            coord.cancel_zone_power_write()

    async def _dispatch(self, commands, coord_by_mac, *,
                        over_cap: Optional[dict[str, float]] = None) -> None:
        """Send this tick's commands to the members.

        ``over_cap`` holds the live watts of each running member when together
        they breach the hard cap (see ``live_over_cap``). Reductions are then
        applied immediately instead of waiting out the wear interval.

        Each watt write carries the member's current write epoch, so it is
        dropped if the zone revokes it before the task gets to send it.
        """
        over_cap = over_cap or {}
        for cmd in commands:
            coord = coord_by_mac.get(cmd.mac)
            if coord is None:
                continue
            if cmd.park:
                # A park supersedes any pending staggered start for this miner.
                self._cancel_wake(cmd.mac)
                coord.cancel_zone_power_write()
                self.hass.async_create_task(coord.async_curtail("off"))
                continue
            if cmd.wake:
                # The watt limit is applied inside the wake, before uncurtail.
                self._schedule_wake(coord, cmd.mac, cmd.wake_delay_s, cmd.watts)
            elif (cmd.watts is not None
                    and cmd.watts < over_cap.get(cmd.mac, 0.0)):
                # Supersedes every earlier watt write to this miner.
                coord.cancel_zone_power_write()
                self.hass.async_create_task(
                    self._reduce_now(coord, cmd.watts, coord.zone_write_epoch))
            elif cmd.watts is not None:
                # Already-active miner: adjust its limit via the wear guard.
                self.hass.async_create_task(
                    coord.async_set_power_limit(
                        cmd.watts, zone_epoch=coord.zone_write_epoch))

    @staticmethod
    async def _reduce_now(coord, watts: float, zone_epoch: int) -> None:
        """Pull an over-cap miner down now, or park it if that fails.

        A revoked reduction (None) is left to the decision that revoked it.
        """
        if await coord.async_apply_limit_now(
                watts, zone_epoch=zone_epoch) is False:
            await coord.async_curtail("off")

    def _schedule_wake(self, coord, mac: str, delay_s: float,
                       watts: Optional[float]) -> None:
        self._cancel_wake(mac)
        if self._closed:
            return
        # Capture the safety epoch NOW, at schedule time -- not when the timer
        # fires. A park/cutoff/cap-drop/unload between scheduling and firing
        # advances the epoch, so the delayed start sees the mismatch and
        # abandons itself even if another control tick runs before _do_wake's
        # body executes.
        sched_epoch = self._safety_epoch
        if delay_s <= 0:
            self.hass.async_create_task(
                self._do_wake(coord, mac, watts, sched_epoch))
            return
        from homeassistant.helpers.event import async_call_later

        @callback
        def _fire(_now):
            self._wake_unsubs.pop(mac, None)
            self.hass.async_create_task(
                self._do_wake(coord, mac, watts, sched_epoch))

        self._wake_unsubs[mac] = async_call_later(self.hass, delay_s, _fire)

    async def _do_wake(self, coord, mac: str, watts: Optional[float],
                       sched_epoch: int) -> None:
        """Fire a staggered start, re-verifying safety and demand at fire time.

        Conditions can change during the stagger delay or during the awaited
        watt write (a cutoff trips, the thermostat shuts off, the cap drops,
        demand collapses, the zone unloads), so the start is abandoned unless
        this miner is still wanted both before AND after the write. The limit
        applied is the CURRENT desired watts (re-read at fire time), and if the
        safety epoch advanced since the timer was scheduled the pending start is
        stale and dropped -- the next control tick reschedules it if still
        wanted. If the watt write fails the miner is NOT energized.
        """
        # A miner that was removed/reloaded, dropped a poll, latched, or lost a
        # valid selectable range since the timer was queued must not be resumed.
        # The SAME full health predicate guards both sides of the await.
        if not self._is_miner_healthy(coord, mac):
            return
        # A safety event since this start was queued (cap drop, park, cutoff,
        # unload) makes the pending start stale -- abandon it.
        if self._safety_epoch != sched_epoch:
            return
        # Re-read the live schedule state at fire time. If the miner entered a
        # schedule power window during the stagger delay, its watts are now
        # firmware-owned: NEVER fall back to the stale closure/target watts and
        # write PUT /v1/settings to it -- skip the limit write entirely and let
        # the firmware's window stand (_is_miner_healthy already verified the
        # window fits the current cap). Otherwise apply the CURRENT desired
        # watts, re-read now, not the value cached when the timer was scheduled.
        # With no current allocation (the start was queued for a power window
        # that has since expired) the miner would resume at its saved base
        # limit, which may exceed the cap: abandon the start, and let the next
        # tick allocate and pre-write a safe limit.
        sched = extract_schedule_state(coord.data or {})
        if sched.power_window_w is not None and sched.power_window_w > 0:
            target = None
        else:
            target = self._target_watts.get(mac)
            if target is None or (self._last_cap is not None
                                  and target > self._last_cap + 1e-9):
                LOGGER.debug("Abandoning start of %s: queued at %s W, now "
                             "allocated %s W", mac, watts, target)
                self.allocator.abandon_start(mac, self.hass.loop.time())
                return
        epoch = self._safety_epoch
        if target is not None:
            ok = await coord.async_apply_limit_now(target)
            if not ok:
                # Could not set the safe target watts: do not energize.
                if ok is None and self._safety_epoch == epoch:
                    # Merely called off (a sensor-loss hold). The miner never
                    # ran, so it owes no rest before the next start.
                    self.allocator.abandon_start(mac, self.hass.loop.time())
                return
        # Re-verify after the await with the exact same predicate: a safety
        # event, unload, poll failure, fresh latch, lost selectable range, or a
        # member swap during the write must win.
        if self._safety_epoch != epoch or not self._is_miner_healthy(coord, mac):
            return
        await coord.async_curtail("none", bypass_delay=True)

    def _is_miner_healthy(self, coord, mac: str) -> bool:
        """Full predicate gating a staggered start, used on BOTH sides of await.

        Requires the live registered coordinator to be this one, a fresh
        successful poll, a non-null snapshot, a non-latched supervisor, a valid
        selectable range (``min_w > 0`` and ``max_w >= min_w``), and a current
        active desired allocation (``> 0``).
        """
        if self._closed:
            return False
        if self._registered_coordinator(mac) is not coord:
            return False
        if not coord.last_update_success:
            return False
        data = coord.data
        if not data:
            return False
        supervisor = data.get("supervisor") or {}
        if supervisor.get("latched"):
            return False
        # Re-check the live schedule state on BOTH sides of the wake's await: a
        # schedule pause that began during the stagger must abort the resume
        # (the firmware would refuse curtail "none" over schedule_off anyway),
        # and a schedule power window must still fit within the current cap.
        sched = extract_schedule_state(data)
        if sched.schedule_paused:
            return False
        if sched.power_window_w is not None:
            # Round the pinned draw UP so a fractional window is rejected
            # against the cap at its true ceiling, never floored under it.
            w = math.ceil(sched.power_window_w)
            if self._last_cap is not None and w > self._last_cap + 1e-9:
                return False
            # A schedule-pinned miner's watts are firmware-owned, so its
            # selectable range is not required to wake it.
        else:
            power = data.get("power") or {}
            # A valid selectable range must survive integer-watt normalization:
            # ceil(min_w) <= floor(max_w), finite, and strictly positive.
            if normalize_watt_bounds(power.get("selectable_min_w"),
                                     power.get("selectable_max_w")) is None:
                return False
        return self._wake_wanted(mac)

    def _wake_wanted(self, mac: str) -> bool:
        return not (self._hard_park or self.demand_w <= 0
                    or mac not in self._target_active)

    def _cancel_wake(self, mac: str) -> None:
        unsub = self._wake_unsubs.pop(mac, None)
        if unsub is not None:
            unsub()

    def _cancel_all_wakes(self) -> None:
        for unsub in list(self._wake_unsubs.values()):
            unsub()
        self._wake_unsubs.clear()

    # ---- operator setters (from entities) -----------------------------------
    def _set_hvac_mode(self, mode: str) -> None:
        if self.hvac_mode == HVAC_OFF and mode == HVAC_HEAT:
            self.allocator.clear_off_dwell(self.hass.loop.time())
        self.hvac_mode = mode
        if mode == HVAC_OFF:
            self.pi.reset()

    async def async_set_hvac_mode(self, mode: str) -> None:
        self._set_hvac_mode(mode)
        await self._async_control()

    async def async_set_preset(self, preset: str) -> None:
        if preset != self.preset:
            self.allocator.clear_off_dwell(self.hass.loop.time())
        self.preset = preset
        await self._async_control()

    async def async_set_target_temp(self, target_c: float, *,
                                    hvac_mode: str | None = None) -> None:
        # A combined service call must never dispatch with only half the change.
        if hvac_mode is not None:
            self._set_hvac_mode(hvac_mode)
        target_c = float(target_c)
        if target_c > self.target_temp_c:
            self.allocator.clear_off_dwell(self.hass.loop.time())
        self.target_temp_c = target_c
        if self.max_room_cutoff_c < target_c + 2.0:
            self.max_room_cutoff_c = min(90.0, target_c + 2.0)
        await self._async_control()

    async def async_set_budget_w(self, budget_w: float) -> None:
        infos, _ = self._member_infos()
        previous = self._effective_cap(infos)
        self.budget_w = max(0.0, float(budget_w))
        if self._effective_cap(infos) > previous:
            self.allocator.clear_off_dwell(self.hass.loop.time())
        await self._async_control()

    async def async_set_regulation_mode(self, mode: str) -> None:
        self.regulation_mode = mode
        await self._async_control()

    async def async_set_max_cutoff(self, cutoff_c: float) -> None:
        self.max_room_cutoff_c = float(cutoff_c)
        await self._async_control()

    async def async_set_sensor_policy(self, policy: str) -> None:
        self.sensor_policy = policy
        await self._async_control()

    # ---- aggregates for sensors --------------------------------------------
    def aggregates(self) -> dict:
        total_w = 0.0
        total_ths = 0.0
        active = 0
        power_valid = True
        for runtime in self._member_runtimes():
            coord = runtime.coordinator
            snap = coord.data or {}
            power = snap.get("power") or {}
            hashrate = snap.get("hashrate") or {}
            curtail = snap.get("curtail") or {}
            w = power.get("watts")
            ths = hashrate.get("window_1m_ths")
            if curtail.get("level") != "off":
                active += 1
                # An active member whose telemetry is stale (poll failed, or no
                # watt figure) makes the zone total untrustworthy: do not fold a
                # zero into it -- surface None so energy integration pauses.
                if not coord.last_update_success or not isinstance(w, (int, float)):
                    power_valid = False
                else:
                    total_w += float(w)
            if isinstance(ths, (int, float)):
                total_ths += float(ths)
        power_w = total_w if (active > 0 and power_valid) else None
        eff = (power_w / total_ths) if (power_w is not None and total_ths > 0) \
            else None
        return {
            "power_w": power_w,
            "hashrate_ths": total_ths,
            "efficiency_jth": eff,
            "active_miners": active,
        }
