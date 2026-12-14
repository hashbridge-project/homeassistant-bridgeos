"""Efficiency-first parallel split allocator and bounded PI thermostat.

Pure standard-library logic so the full staging state machine can be
unit-tested without Home Assistant. The allocator turns a single zone power
demand (watts) into per-miner commands across a set of member miners:

* **Parallel split** (``D >= sum(min_w)``): spread demand proportionally across
  every active miner's ``[min_w, max_w]`` span, keeping each in its quiet,
  low-``J/TH`` region.
* **Low-load staging** (``0 < D < sum(min_w)``): run the largest affordable
  subset at ``min_w`` and park the rest, with a 10-minute anti-short-cycle
  dwell, cumulative-runtime lead/lag rotation, and a 10-second cold-start
  stagger.
* **Shutoff** (``D == 0``): park everything once below the turn-off threshold.

Forced parking (``HVACMode.OFF``, over-temperature cutoff, or a sensor-loss
``curtail_off`` policy) bypasses the dwell and the stagger entirely.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

from .const import (
    DEFAULT_MIN_OFF_S,
    DEFAULT_MIN_ON_S,
    DEFAULT_STAGGER_START_S,
)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def normalize_watt_bounds(min_w, max_w) -> tuple[int, int] | None:
    """Coerce a selectable [min_w, max_w] span into PUT's integer-watt domain.

    PUT /v1/settings accepts whole integer watts only, so a degraded-chain
    snapshot reporting a fractional span (e.g. 333.3 .. 1900.8 W) is narrowed to
    ``[ceil(min_w), floor(max_w)]`` (334 .. 1900 W): rounding the floor UP and
    the ceiling DOWN keeps every representable target strictly inside the real
    range. Returns ``None`` when the span is unusable -- non-finite, a floor at
    or below zero, or a ceiling that rounds above the floored max (e.g.
    500.6 .. 500.2 -> 501 > 500).
    """
    if not isinstance(min_w, (int, float)) or not isinstance(max_w, (int, float)):
        return None
    if not (math.isfinite(min_w) and math.isfinite(max_w)):
        return None
    lo = int(math.ceil(float(min_w)))
    hi = int(math.floor(float(max_w)))
    if lo <= 0 or hi < lo:
        return None
    return lo, hi


def _normalize_members(members: list["MinerInfo"]) -> list["MinerInfo"]:
    """Return members with selectable spans snapped to integer watts.

    A member whose span cannot be represented in whole watts is forced
    unhealthy so it is excluded from selection; a feasible span is replaced with
    its integer ``[ceil(min_w), floor(max_w)]`` form, which later keeps a
    floored per-miner share from ever dropping below ceil(min_w) or a selection
    floor from understating a miner's true minimum draw.
    """
    out: list["MinerInfo"] = []
    for m in members:
        if _is_pinned(m):
            # The firmware's schedule owns this miner's watts: model its true,
            # fixed draw at ceil(schedule_power_w) regardless of the selectable
            # span, so the cap/over-cap logic sees the real power it will pull.
            # Round UP, never down: a fractional window (e.g. 1500.9 W) must be
            # accounted at 1501 W so it is correctly rejected under a 1500 W cap
            # rather than floored to 1500 W and admitted. ``_is_pinned`` has
            # already guaranteed a finite, strictly positive value, so neither
            # ``ceil`` nor ``int`` can raise OverflowError/ValueError here.
            w = float(math.ceil(m.schedule_power_w))
            out.append(replace(m, min_w=w, max_w=w))
            continue
        norm = normalize_watt_bounds(m.min_w, m.max_w)
        if norm is None:
            out.append(replace(m, healthy=False) if m.healthy else m)
        else:
            lo, hi = norm
            out.append(replace(m, min_w=float(lo), max_w=float(hi)))
    return out


def evaluate_cutoff(ambient_c: float | None, cutoff_c: float,
                    currently_tripped: bool,
                    hysteresis_c: float = 1.5) -> bool:
    """Over-temperature cutoff with hysteresis.

    Trips at or above ``cutoff_c`` and only clears once the temperature falls to
    ``cutoff_c - hysteresis_c`` or below. An unavailable reading (``None``)
    leaves the trip state unchanged (the sensor-loss policy handles that case).
    """
    if ambient_c is None:
        return currently_tripped
    if ambient_c >= cutoff_c:
        return True
    if ambient_c <= cutoff_c - hysteresis_c:
        return False
    return currently_tripped


def find_membership_conflict(
    candidate_macs: list[str],
    other_zone_members: dict[str, list[str]],
) -> set[str]:
    """Return candidate MACs already claimed by another active zone.

    Enforces exclusive active zone membership: a miner assigned to one heating
    zone cannot be added to a second until it is removed from the first.
    ``other_zone_members`` maps each *other* zone's id to its member MACs.
    """
    claimed: set[str] = set()
    for macs in other_zone_members.values():
        claimed.update(macs)
    return {mac for mac in candidate_macs if mac in claimed}


@dataclass(frozen=True)
class MinerInfo:
    """A member miner's live span and curtail state for one allocation."""

    mac: str
    healthy: bool
    min_w: float
    max_w: float
    curtailed: bool  # True when the miner is currently parked (curtail: off)
    desired_w: float | None = None
    # The miner's own firmware schedule is currently pausing it (schedule_off /
    # idle_pause / unsynced hold_paused). It must not be woken or counted as
    # available heating capacity, but a hard safety park still applies to it.
    schedule_paused: bool = False
    # The miner's own schedule power window owns its live watts (ceil'd). The
    # allocator models it at a fixed [w, w] draw and NEVER writes PUT /v1/settings
    # to it, letting the firmware keep the base setting untouched.
    schedule_power_w: float | None = None
    # Whether the miner's coordinator is currently reachable (last poll
    # succeeded). A reachable miner can still be driven by a hard safety park
    # (``curtail: off``) even when it is ``healthy=False`` because its
    # selectable watt bounds are missing/invalid -- a park needs no bounds.
    reachable: bool = True
    # The measured live draw in watts, when the snapshot reports one.
    draw_w: float | None = None


def _is_pinned(m: "MinerInfo") -> bool:
    """Whether a miner's watts are pinned by an active schedule power window.

    A non-finite (``inf``/``nan``) or non-positive ``schedule_power_w`` is never
    treated as a pin: such a value is cleaned up to a normal, selectable-bounds
    miner so ``ceil``/``int`` arithmetic downstream can never raise.
    """
    return (not m.schedule_paused and m.schedule_power_w is not None
            and math.isfinite(m.schedule_power_w) and m.schedule_power_w > 0)


def _held_draw(m: "MinerInfo") -> float:
    """The watts a running miner is assumed to pull for cap accounting.

    A schedule-pinned miner draws its fixed (normalized) ``min_w``. A flexible
    miner held at its last output draws at least ``min_w`` but up to its live
    ``desired_w`` power limit when that is a finite, positive figure -- so a
    hold-last miner sitting above its floor is not understated against the cap.
    """
    if _is_pinned(m):
        return m.min_w
    if (m.desired_w is not None and math.isfinite(m.desired_w)
            and m.desired_w > 0):
        return max(m.min_w, float(m.desired_w))
    return m.min_w


def live_over_cap(members: list["MinerInfo"], cap_w: float,
                  measured: bool = False) -> dict[str, float]:
    """Live watts per running member when their total breaches ``cap_w``.

    Returns ``{}`` while the running members fit the cap. Each is counted at the
    power limit in force (see :func:`_held_draw`), or at its measured draw when
    that limit is unknown. ``measured`` also counts a draw above a known limit;
    it is off for normal modulation, where a miner jittering a few watts over
    its limit would otherwise bypass the flash wear guard on every tick.
    """
    live: dict[str, float] = {}
    for m in members:
        if not (m.healthy and m.reachable) or m.curtailed or m.schedule_paused:
            continue
        watts = _held_draw(m)
        if (m.draw_w is not None and math.isfinite(m.draw_w)
                and (measured or m.desired_w is None)):
            watts = max(watts, float(m.draw_w))
        live[m.mac] = watts
    return live if sum(live.values()) > cap_w + 1e-9 else {}


@dataclass(frozen=True)
class MinerCommand:
    """What the coordinator should do with one miner this cycle."""

    mac: str
    park: bool = False          # send POST /v1/curtail {"level": "off"}
    wake: bool = False          # send POST /v1/curtail {"level": "none", bypass}
    wake_delay_s: float = 0.0   # cold-start stagger offset
    watts: float | None = None  # desired power limit (routed through wear guard)


@dataclass
class PIThermostat:
    """Bounded proportional-integral demand with conditional integration."""

    kp_w_per_c: float
    ki_w_per_c_s: float
    cap_w: float
    integral: float = 0.0

    def reset(self) -> None:
        self.integral = 0.0

    def compute(self, target_c: float, current_c: float, dt_s: float,
                cap_w: float | None = None) -> float:
        cap = self.cap_w if cap_w is None else cap_w
        cap = max(0.0, cap)
        dt_s = max(0.0, dt_s)
        err = target_c - current_c
        proportional = self.kp_w_per_c * err
        tentative = self.integral + self.ki_w_per_c_s * err * dt_s
        unclamped = proportional + tentative
        # Freeze integration into saturation, retaining the learned heat load.
        if not ((err > 0 and unclamped >= cap) or (err < 0 and unclamped <= 0)):
            self.integral = tentative
        self.integral = _clamp(self.integral, 0.0, cap)
        return _clamp(unclamped, 0.0, cap)


@dataclass
class ZoneAllocator:
    min_on_s: float = float(DEFAULT_MIN_ON_S)
    min_off_s: float = float(DEFAULT_MIN_OFF_S)
    stagger_start_s: float = float(DEFAULT_STAGGER_START_S)
    # How long the optimistic tracked state is trusted after a toggle command,
    # before it is reconciled against the miner's live snapshot state.
    reconcile_grace_s: float = 60.0

    # Per-MAC tracked state.
    _on: dict[str, bool] = field(default_factory=dict)
    _changed_at: dict[str, float] = field(default_factory=dict)
    _runtime_s: dict[str, float] = field(default_factory=dict)
    _last_now: float | None = None

    # ---- bookkeeping --------------------------------------------------------
    def _ensure(self, m: MinerInfo, now: float) -> None:
        if m.mac not in self._on:
            self._on[m.mac] = not m.curtailed
            # Seed the dwell clock far in the past so first action is allowed.
            self._changed_at[m.mac] = now - max(self.min_on_s, self.min_off_s) - 1.0
            self._runtime_s[m.mac] = 0.0

    def _reconcile(self, members: list[MinerInfo], now: float) -> None:
        """Adopt each miner's live curtail state once its in-flight grace ends.

        A command that failed, or a state that diverged for any reason, is
        corrected here so the allocator never treats unconfirmed intent as
        permanent fact.
        """
        for m in members:
            if not m.healthy:
                continue
            if now - self._changed_at.get(m.mac, now) < self.reconcile_grace_s:
                continue  # still within the start/stop grace window
            live_on = not m.curtailed
            if self._on.get(m.mac) != live_on:
                self._on[m.mac] = live_on

    def _accrue(self, now: float) -> None:
        if self._last_now is not None and now > self._last_now:
            dt = now - self._last_now
            for mac, is_on in self._on.items():
                if is_on:
                    self._runtime_s[mac] = self._runtime_s.get(mac, 0.0) + dt
        self._last_now = now

    def _set_state(self, mac: str, on: bool, now: float) -> None:
        if self._on.get(mac) != on:
            self._on[mac] = on
            self._changed_at[mac] = now

    def _can_turn_on(self, mac: str, now: float) -> bool:
        return not self._on.get(mac, False) and (
            now - self._changed_at.get(mac, now) >= self.min_off_s
        )

    def _can_turn_off(self, mac: str, now: float) -> bool:
        return self._on.get(mac, False) and (
            now - self._changed_at.get(mac, now) >= self.min_on_s
        )

    def _prune(self, members: list[MinerInfo]) -> None:
        """Drop per-miner state for any MAC no longer a registered member.

        A member removed from the zone (unregistered/unloaded) must not linger
        in ``_on``/``_changed_at``/``_runtime_s``: a stale ``_on`` entry would
        keep it in :meth:`active_macs`, and a stale runtime figure would skew
        lead/lag rotation. The zone separately cancels any pending stagger timer
        for a MAC that leaves the active set.
        """
        live = {m.mac for m in members}
        for store in (self._on, self._changed_at, self._runtime_s):
            for mac in [k for k in store if k not in live]:
                del store[mac]

    def runtime_s(self, mac: str) -> float:
        return self._runtime_s.get(mac, 0.0)

    def active_macs(self) -> set[str]:
        """MACs the allocator currently intends to keep running."""
        return {mac for mac, on in self._on.items() if on}

    # ---- allocation ---------------------------------------------------------
    def clear_off_dwell(self, now: float) -> None:
        """Allow an explicit demand increase to wake parked miners immediately."""
        eligible = now - max(self.min_on_s, self.min_off_s) - 1.0
        for mac in self._changed_at:
            if not self._on.get(mac, False):
                self._changed_at[mac] = eligible

    def abandon_start(self, mac: str, now: float) -> None:
        """Forget a start that never fired, so the next tick can reissue it.

        The miner never ran, so there is no rest period to honour.
        """
        if mac in self._on:
            self._on[mac] = False
            self._changed_at[mac] = (
                now - max(self.min_on_s, self.min_off_s) - 1.0)

    def force_off(self, members: list[MinerInfo], now: float) -> list[MinerCommand]:
        """Park every healthy miner immediately, bypassing dwell and stagger.

        Decided against the LIVE snapshot (no grace): whenever a miner still
        reports hashing (``curtail.level != "off"``), a park is (re)issued, so a
        ``curtail("off")`` that failed or was overridden is retried on the next
        tick instead of being assumed to have stuck.

        A hard safety park needs no selectable watt bounds (it is a bare
        ``curtail: off``), so it is gated on ``reachable`` -- the live poll
        succeeding -- NOT on ``healthy``. A reachable miner whose selectable
        bounds are missing/invalid (``healthy=False``), or whose firmware-pinned
        ``schedule_power_w`` sits outside those bounds, is STILL parked; only a
        truly unreachable unit (its poll failed) is left alone.
        """
        members = _normalize_members(members)
        for m in members:
            self._ensure(m, now)
        self._prune(members)
        self._accrue(now)
        commands: list[MinerCommand] = []
        for m in members:
            if not m.reachable:
                continue
            if not m.curtailed:  # live-hashing (or unknown) -> park / retry
                self._on[m.mac] = False
                self._changed_at[m.mac] = now
                commands.append(MinerCommand(mac=m.mac, park=True))
            else:  # confirmed parked
                self._on[m.mac] = False
        return commands

    def hold_min(self, members: list[MinerInfo], now: float,
                 cap_w: float | None = None) -> list[MinerCommand]:
        """Freeze-protect under a lost sensor: hold flexible miners at ``min_w``.

        The hard ``cap_w`` ceiling is enforced here too: flexible miners are
        held at ``min_w`` only while the accumulated running floor stays within
        the cap, and any miner beyond it is shed (``park=True``) rather than
        left drawing over a lowered breaker/budget ceiling.

        A schedule-pinned miner's watts are firmware-owned and CANNOT be
        throttled to ``min_w`` (the zone never writes PUT /v1/settings to it),
        so a running pinned miner is PARKED outright instead of being left
        drawing an uncontrollable power-window wattage while the room
        temperature is unknown -- and it certainly cannot be left running above
        the cap. The same goes for a running miner whose selectable bounds are
        missing or invalid: there is no ``min_w`` to hold it at.

        "Running" follows the LIVE snapshot, even within the reconcile grace: a
        miner whose park failed is tracked as off but still draws power.
        """
        members = _normalize_members(members)
        for m in members:
            self._ensure(m, now)
        self._prune(members)
        self._accrue(now)
        self._reconcile(members, now)
        for m in members:
            if m.healthy and m.reachable and not m.curtailed:
                self._on[m.mac] = True  # manage every drawing miner
        cap = float("inf") if cap_w is None else max(0.0, cap_w)
        commands: list[MinerCommand] = []
        floor = 0.0
        # Hold the most-rested running flexible miners first (those drawing live
        # ahead of those merely tracked as on); shed the rest once the running
        # floor would breach the cap.
        running_flex = sorted(
            (m for m in members
             if m.healthy and not _is_pinned(m) and self._on.get(m.mac, False)),
            key=lambda m: (m.curtailed, self.runtime_s(m.mac), m.mac))
        for m in running_flex:
            if floor + m.min_w <= cap + 1e-9:
                floor += m.min_w
                commands.append(MinerCommand(mac=m.mac, watts=m.min_w))
            else:
                self._set_state(m.mac, False, now)
                commands.append(MinerCommand(mac=m.mac, park=True))
        # A schedule-pinned miner, or one without usable bounds, cannot be
        # dropped to min_w, so park it while it still live-hashes (retrying
        # against the LIVE snapshot like force_off), never leaving it
        # uncontrolled or over the cap. A confirmed parked one simply stops
        # being tracked.
        for m in members:
            if not (_is_pinned(m)
                    or normalize_watt_bounds(m.min_w, m.max_w) is None):
                continue
            if m.reachable and not m.curtailed:
                self._set_state(m.mac, False, now)
                commands.append(MinerCommand(mac=m.mac, park=True))
            elif m.curtailed:
                self._on[m.mac] = False
        return commands

    def shed_over_cap(self, members: list[MinerInfo], now: float,
                      cap_w: float) -> list[MinerCommand]:
        """Park running miners until the live running floor fits ``cap_w``.

        Used by the hold-last sensor policy, which otherwise leaves healthy
        miners untouched. If a lowered breaker/budget cap no longer admits the
        live running floor (or a firmware-pinned power window), the heaviest
        miners are parked -- bypassing dwell -- until the remaining floor is
        within the cap. Schedule-pinned (uncontrollable) miners are shed first,
        then the largest draws. Returns only park commands (hold-last never
        issues watt writes); an empty list means nothing needed shedding.
        """
        members = _normalize_members(members)
        for m in members:
            self._ensure(m, now)
        self._prune(members)
        self._accrue(now)
        self._reconcile(members, now)
        cap = max(0.0, cap_w)
        running = [m for m in members if m.reachable and not m.curtailed]
        floor = sum(_held_draw(m) for m in running)
        if floor <= cap + 1e-9:
            return []
        # Shed pinned miners first (their watts cannot be throttled down), then
        # the largest draws, until the running floor is within the cap.
        order = sorted(
            running, key=lambda m: (not _is_pinned(m), -_held_draw(m), m.mac))
        commands: list[MinerCommand] = []
        for m in order:
            if floor <= cap + 1e-9:
                break
            self._set_state(m.mac, False, now)
            commands.append(MinerCommand(mac=m.mac, park=True))
            floor -= _held_draw(m)
        return commands

    def allocate(self, demand_w: float, members: list[MinerInfo], now: float,
                 cap_w: float | None = None) -> list[MinerCommand]:
        """Produce per-miner commands for ``demand_w`` watts of zone demand.

        ``cap_w`` is the hard ceiling (``min(zone_max_w, zone_power_budget_w,
        sum(max_w))``): the total allocated power never exceeds it, and no miner
        is ever woken when its ``min_w`` alone would breach it.
        """
        members = _normalize_members(members)
        for m in members:
            self._ensure(m, now)
        self._prune(members)
        self._accrue(now)
        self._reconcile(members, now)
        # An unhealthy miner (dropped poll, latched, missing selectable range)
        # must not linger as "active": clear its ON state so it leaves
        # active_macs() -- the zone then cancels any pending staggered start for
        # it, and its budget share is not held open for a unit that could fire a
        # stale resume. It is NOT emitted as a park command here (we cannot
        # drive a miner we cannot see); it simply stops being managed this tick.
        # A miner paused by its OWN firmware schedule is treated exactly like an
        # unavailable unit here: it is cleared from the ON set (so it leaves
        # active_macs() and the zone cancels any pending staggered wake for it),
        # excluded from selection/capacity, and never woken. A hard safety park
        # still reaches it via force_off(), which ignores schedule state.
        for m in members:
            if not m.healthy or m.schedule_paused:
                self._on[m.mac] = False
        healthy = [m for m in members if m.healthy and not m.schedule_paused]
        by_mac = {m.mac: m for m in healthy}

        if not healthy:
            return []

        demand_w = max(0.0, demand_w)
        cap = float("inf") if cap_w is None else max(0.0, cap_w)
        demand_w = min(demand_w, cap)

        # Safety: evaluate the cap against the LIVE draw. A miner the snapshot
        # shows hashing counts against the cap even if a prior park failed, so
        # an over-cap condition (a breaker/solar cap lowered below the running
        # floor) is caught and shed this tick, bypassing dwell.
        live_on_floor = sum(m.min_w for m in healthy if not m.curtailed)
        over_cap = live_on_floor > cap + 1e-9
        if over_cap:
            for m in healthy:
                if not m.curtailed:
                    self._on[m.mac] = True  # manage every drawing miner

        # Miners whose own floor exceeds the cap can never run within budget.
        affordable = [m for m in healthy if m.min_w <= cap + 1e-9]

        # Anti-short-cycle keeps: miners the snapshot shows ACTUALLY running
        # (not merely queued) that are still inside their minimum-on dwell. They
        # occupy cap headroom FIRST, because the cap is a hard ceiling but the
        # dwell is only a soft churn guard. A queued (not-yet-woken) start is
        # still curtailed live and is NEVER dwell-locked -- min_dwell protects a
        # running miner from short-cycling, not a pending timer. Over the cap,
        # nothing is kept: the shed bypasses dwell entirely.
        selected: set[str] = set()
        floor = 0.0
        if not over_cap:
            dwell_keep = sorted(
                (m for m in healthy
                 if (not m.curtailed) and self._on.get(m.mac, False)
                 and m.min_w <= cap + 1e-9
                 and not self._can_turn_off(m.mac, now)),
                key=lambda m: (self.runtime_s(m.mac), m.mac))
            for m in dwell_keep:
                if floor + m.min_w > cap + 1e-9:
                    continue
                selected.add(m.mac)
                floor += m.min_w

        # Choose the remaining ON subset, preferring currently-running miners
        # (least churn) then the most-rested, adding each only while its floor
        # fits BOTH the demand stage and the hard cap. The floor accumulator is
        # seeded with the dwell keeps above, so a mixed-floor fleet (e.g.
        # 1,000 W + 1,400 W under a 2,000 W cap) and any pending+running mix
        # never select a set whose sum(min_w) exceeds the cap.
        on_pref = sorted((m for m in affordable if self._on.get(m.mac, False)),
                         key=lambda m: (self.runtime_s(m.mac), m.mac))
        off_pref = sorted((m for m in affordable if not self._on.get(m.mac, False)),
                          key=lambda m: (self.runtime_s(m.mac), m.mac))
        budget_floor = min(demand_w, cap)
        for m in on_pref + off_pref:
            if m.mac in selected:
                continue
            if floor + m.min_w > cap + 1e-9:
                continue  # would breach the hard cap
            if floor + m.min_w > budget_floor + 1e-9:
                continue  # beyond what this demand justifies staging
            selected.add(m.mac)
            floor += m.min_w
        # Hysteresis: keep exactly one unit warm when demand is at least half the
        # cheapest affordable floor -- but never above the hard cap.
        if not selected and affordable:
            cheapest = min(affordable, key=lambda m: m.min_w)
            if demand_w >= 0.5 * cheapest.min_w:
                selected.add(cheapest.mac)

        on_now = [m for m in healthy if self._on.get(m.mac, False)]

        # Resolve the final ON set. ``selected`` already honours the min-on
        # dwell (via dwell_keep) and the hard cap, so any on-miner NOT in it is
        # parked: a safety shed (over cap), a demand reduction past its dwell,
        # or a queued start the cap/demand no longer justifies (its pending
        # wake is then cancelled by the dispatcher).
        target_on: set[str] = set(m.mac for m in on_now if m.mac in selected)
        # Wake selected-but-off miners, honouring the off dwell and never
        # breaching the cap alongside the miners kept above.
        kept_floor = sum(by_mac[mac].min_w for mac in target_on)
        for mac in sorted(selected, key=lambda x: (self.runtime_s(x), x)):
            if mac in target_on:
                continue
            m = by_mac[mac]
            if not self._can_turn_on(mac, now):
                continue
            if kept_floor + m.min_w > cap + 1e-9:
                continue
            target_on.add(mac)
            kept_floor += m.min_w

        # Build the active watt split over the final active set.
        active = [by_mac[mac] for mac in sorted(target_on)]
        watts = self._split(demand_w, active)

        commands: list[MinerCommand] = []
        # Deterministic stagger order: most-rested first.
        waking = sorted(
            (m for m in active if not self._on.get(m.mac, False)),
            key=lambda m: (self.runtime_s(m.mac), m.mac),
        )
        wake_delay = {m.mac: i * self.stagger_start_s for i, m in enumerate(waking)}

        for m in healthy:
            if m.mac in target_on:
                was_off = not self._on.get(m.mac, False)
                self._set_state(m.mac, True, now)
                commands.append(MinerCommand(
                    mac=m.mac,
                    wake=was_off,
                    wake_delay_s=wake_delay.get(m.mac, 0.0) if was_off else 0.0,
                    watts=watts.get(m.mac),
                ))
            elif self._on.get(m.mac, False):
                self._set_state(m.mac, False, now)
                commands.append(MinerCommand(mac=m.mac, park=True))
            # else: already off and staying off -> no command.
        return commands

    @staticmethod
    def _split(demand_w: float, active: list[MinerInfo]) -> dict[str, float | None]:
        if not active:
            return {}
        out: dict[str, float | None] = {}
        # Schedule-pinned miners draw a firmware-owned fixed wattage: never write
        # PUT /v1/settings to them (``watts=None``), but subtract their known
        # draw from the demand that the remaining flexible miners must cover.
        pinned = [m for m in active if _is_pinned(m)]
        flex = [m for m in active if not _is_pinned(m)]
        pinned_w = 0.0
        for m in pinned:
            out[m.mac] = None
            pinned_w += m.min_w  # == max_w == ceil(schedule_power_w)
        if not flex:
            return out
        remaining = max(0.0, demand_w - pinned_w)
        sum_min = sum(m.min_w for m in flex)
        sum_max = sum(m.max_w for m in flex)
        sum_span = sum(m.max_w - m.min_w for m in flex)
        if remaining <= sum_min or sum_span <= 0:
            for m in flex:
                out[m.mac] = float(math.floor(m.min_w))
            return out
        extra = min(remaining, sum_max) - sum_min
        for m in flex:
            span = m.max_w - m.min_w
            w = m.min_w + extra * (span / sum_span)
            # Floor to whole watts so N proportional shares can never round UP
            # past the cap (e.g. 3,500 W / 3 miners = 3 x 1,166, not 3 x 1,167).
            out[m.mac] = float(math.floor(_clamp(w, m.min_w, m.max_w)))
        return out
