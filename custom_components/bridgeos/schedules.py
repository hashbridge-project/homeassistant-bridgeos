"""Framework-free BridgeOS ``/v1/schedules`` document helpers.

Pure standard-library logic so the schedule state extractor and the
read-modify-write rule helpers can be unit-tested under a plain Python
interpreter (no aiohttp / Home Assistant needed). The Home Assistant layers
(``coordinator``, ``zone``, entities) build on top of this unchanged.

Only the standard library is imported.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

# The body accepted by ``POST /v1/schedules/validate`` and ``PUT /v1/schedules``
# -- never ``revision``, ``expected_revision`` or ``status`` (the firmware owns
# those). ``PUT`` adds ``expected_revision`` on top of this body.
SCHEDULE_BODY_KEYS = (
    "enabled",
    "tz",
    "fallback_on_unsynced_clock",
    "safe_cap_w",
    "resume_bypass_delay",
    "rules",
)

MAX_RULES = 32

# Clock states the firmware still trusts enough to evaluate the schedule
# normally; anything else is an unsynced clock and defers to the configured
# ``fallback_on_unsynced_clock``.
_SYNCED_CLOCK_STATES = frozenset({"synced", "holdover", "grace"})


class ScheduleError(ValueError):
    """A schedule document could not be built (bad rule id, no free slot...)."""


def _num(value: Any) -> Optional[float]:
    """A finite numeric value as float, never a bool, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _clock_unsynced(state: Any) -> bool:
    """Whether a clock state means the firmware cannot trust the wall clock."""
    return isinstance(state, str) and state not in _SYNCED_CLOCK_STATES


def _live_schedule_off(snapshot: dict) -> bool:
    """Whether a LIVE schedule_off hold is in force, independent of the document.

    The authoritative evidence of a schedule pause -- ``curtail.source ==
    "schedule"`` with ``level == "off"``, or a latch ``schedule_off`` hold --
    does not depend on the ``GET /v1/schedules`` document, so it is honoured
    even when that document is temporarily missing or errored.
    """
    curtail = snapshot.get("curtail") if isinstance(
        snapshot.get("curtail"), dict) else {}
    curtail_schedule_off = (
        curtail.get("source") == "schedule" and curtail.get("level") == "off"
    )
    latch_schedule_off = _latch_reason_is(
        snapshot.get("latch_doc"), "schedule_off")
    return bool(curtail_schedule_off or latch_schedule_off)


def _profiles_basis_is_schedule(snapshot: dict) -> bool:
    """Whether the live active profile reports a ``schedule`` basis.

    When the firmware's active profile basis is ``schedule``, a schedule window
    genuinely stands even if the schedule document's ``status`` is momentarily
    not-evaluating or skipped, so the window/pause derived from it is still
    trusted rather than discarded as stale.
    """
    profiles = snapshot.get("profiles_doc")
    if not isinstance(profiles, dict):
        return False
    active = profiles.get("active")
    if not isinstance(active, dict):
        return False
    return active.get("basis") == "schedule"


def schedules_body(document: Any) -> dict:
    """The validate/PUT body carried over from a full schedules document.

    Copies only the operator-owned keys (never ``revision``/``status``) so a
    full ``GET /v1/schedules`` document can be fed straight back into a
    read-modify-write cycle. ``rules`` always defaults to an empty list.
    """
    out: dict[str, Any] = {}
    if isinstance(document, dict):
        for key in SCHEDULE_BODY_KEYS:
            if key in document:
                out[key] = document[key]
    out.setdefault("rules", [])
    return out


def _rules_of(document: Any) -> list:
    if isinstance(document, dict):
        rules = document.get("rules")
        if isinstance(rules, list):
            return [dict(r) for r in rules if isinstance(r, dict)]
    return []


def next_free_rule_id(rules: list) -> int:
    """Lowest unused rule id in ``1..MAX_RULES``; raise if the table is full."""
    used = {
        r.get("id")
        for r in rules
        if isinstance(r, dict) and isinstance(r.get("id"), int)
    }
    for candidate in range(1, MAX_RULES + 1):
        if candidate not in used:
            return candidate
    raise ScheduleError(f"no free schedule rule id (maximum {MAX_RULES} rules)")


def upsert_rule(rules: list, rule: dict) -> tuple[list, int]:
    """Insert or replace ``rule`` in ``rules`` (by ``id``); return the new list.

    When the incoming rule carries a positive integer ``id`` matching an
    existing rule, that rule is replaced in place; otherwise the rule is
    appended, auto-assigning the next free ``1..MAX_RULES`` id when none was
    supplied. Returns ``(new_rules, assigned_id)``.
    """
    if not isinstance(rule, dict):
        raise ScheduleError("a schedule rule must be an object")
    new_rules = _rules_of({"rules": rules})
    merged = dict(rule)
    rid = merged.get("id")
    if isinstance(rid, int) and not isinstance(rid, bool):
        if rid < 1:
            raise ScheduleError("a schedule rule id must be a positive integer")
        for index, existing in enumerate(new_rules):
            if existing.get("id") == rid:
                new_rules[index] = merged
                return new_rules, rid
        new_rules.append(merged)
        return new_rules, rid
    if rid is not None:
        raise ScheduleError("a schedule rule id must be a positive integer")
    rid = next_free_rule_id(new_rules)
    merged["id"] = rid
    new_rules.append(merged)
    return new_rules, rid


def delete_rule(rules: list, rule_id: int) -> tuple[list, bool]:
    """Remove the rule with ``id == rule_id``; return ``(new_rules, removed)``."""
    new_rules = _rules_of({"rules": rules})
    kept = [r for r in new_rules if r.get("id") != rule_id]
    return kept, len(kept) != len(new_rules)


@dataclass(frozen=True)
class ScheduleState:
    """The schedule-relevant state extracted from a miner snapshot.

    ``available`` is False for older firmware with no ``/v1/schedules``; every
    other field then keeps its inert default so the zone treats the miner as
    an ordinary, schedule-unaware unit.
    """

    available: bool = False
    enabled: bool = False
    status: Optional[str] = None  # disabled/paused/power_window/running/...
    schedule_paused: bool = False
    power_window_w: Optional[float] = None
    active_rule_id: Any = None
    active_rule_name: Any = None
    effective_action_kind: Optional[str] = None
    next_transition_unix: Optional[float] = None
    skip_until_unix: Optional[float] = None
    suppressed_by: Any = None
    clock_state: Any = None


def extract_schedule_state(snapshot: Any) -> ScheduleState:
    """Derive the live schedule state from a miner snapshot.

    Reads ``schedules_doc`` (the ``GET /v1/schedules`` document the coordinator
    attaches) plus the live ``curtail`` block and ``latch_doc`` hold, which are
    authoritative evidence of a schedule pause even before the document's
    ``status`` catches up.
    """
    if not isinstance(snapshot, dict):
        return ScheduleState(available=False)
    doc = snapshot.get("schedules_doc")
    if not isinstance(doc, dict):
        # No schedules document (older firmware, or a temporarily missing/errored
        # GET /v1/schedules). The document-derived state is unavailable, but a
        # LIVE schedule_off hold is still authoritative: honour it so the zone
        # keeps the miner paused and NEVER attempts a prohibited resume while the
        # firmware is holding it off.
        if _live_schedule_off(snapshot):
            return ScheduleState(available=False, schedule_paused=True,
                                 status="paused")
        return ScheduleState(available=False)

    enabled = bool(doc.get("enabled"))
    fallback = doc.get("fallback_on_unsynced_clock")
    status = doc.get("status") if isinstance(doc.get("status"), dict) else {}
    rules = doc.get("rules") if isinstance(doc.get("rules"), list) else []

    active_rule_id = status.get("active_rule")
    effective_action = (
        status.get("effective_action")
        if isinstance(status.get("effective_action"), dict)
        else None
    )
    effective_action_kind = (
        effective_action.get("kind") if effective_action else None
    )
    suppressed_by = status.get("suppressed_by")
    skip_until_unix = _num(status.get("skip_until_unix"))
    clock = status.get("clock") if isinstance(status.get("clock"), dict) else {}
    clock_state = clock.get("state")

    next_transition_unix = None
    transitions = status.get("next_transitions")
    if isinstance(transitions, list) and transitions and isinstance(
        transitions[0], dict
    ):
        next_transition_unix = _num(transitions[0].get("at_unix"))

    active_rule_name = None
    for rule in rules:
        if isinstance(rule, dict) and rule.get("id") == active_rule_id:
            active_rule_name = rule.get("name")
            break

    # --- schedule_paused: live holds win, then the document's effective action.
    live_schedule_off = _live_schedule_off(snapshot)
    unsynced = _clock_unsynced(clock_state)
    # When the firmware reports it is NOT actively evaluating the schedule, its
    # ``effective_action``/``power_window_w`` are stale leftover state. Do not
    # synthesize a pause or a window from them unless a live schedule basis
    # still stands (the active profile reports a ``schedule`` basis). A live
    # curtail/latch schedule_off hold and the unsynced hold_paused fallback are
    # genuine conditions and are NOT gated by this.
    not_evaluating = status.get("evaluating") is False
    basis_is_schedule = _profiles_basis_is_schedule(snapshot)
    trust_effective = not (not_evaluating and not basis_is_schedule)
    idle_pause_active = (
        trust_effective and enabled and not suppressed_by
        and effective_action_kind == "idle_pause"
    )
    hold_paused_active = enabled and not suppressed_by and (
        (trust_effective and effective_action_kind == "hold_paused")
        or (unsynced and fallback == "hold_paused")
    )
    schedule_paused = bool(
        live_schedule_off
        or idle_pause_active
        or hold_paused_active
    )

    # --- power_window_w: an active, schedule-enforced watt ceiling. Suppress a
    # stale window: when the firmware is skipping the active window
    # (``skip_until_unix`` set) or is not evaluating, the active window has been
    # cleared back to saved settings, so do not claim a ``power_window`` unless
    # the active profile basis confirms a schedule still stands.
    skipped = skip_until_unix is not None
    window_trustworthy = basis_is_schedule or not (skipped or not_evaluating)
    power_window_w = None
    if (enabled and not suppressed_by and not schedule_paused
            and window_trustworthy):
        window = _num(status.get("power_window_w"))
        if window is not None and window > 0:
            power_window_w = window
        elif unsynced and fallback == "stay_at_safe_cap":
            cap = _num(doc.get("safe_cap_w"))
            if cap is not None and cap > 0:
                power_window_w = cap

    # --- user-facing summary state.
    if not enabled:
        summary = "disabled"
    elif suppressed_by:
        summary = "suppressed"
    elif skip_until_unix is not None:
        summary = "skipped"
    elif schedule_paused:
        summary = "paused"
    elif power_window_w is not None:
        summary = "power_window"
    else:
        summary = "running"

    return ScheduleState(
        available=True,
        enabled=enabled,
        status=summary,
        schedule_paused=schedule_paused,
        power_window_w=power_window_w,
        active_rule_id=active_rule_id,
        active_rule_name=active_rule_name,
        effective_action_kind=effective_action_kind,
        next_transition_unix=next_transition_unix,
        skip_until_unix=skip_until_unix,
        suppressed_by=suppressed_by,
        clock_state=clock_state,
    )


def _latch_reason_is(latch_doc: Any, reason: str) -> bool:
    """Whether a latch document holds the miner for ``reason``.

    Tolerant of the firmware's shapes: a top-level ``reason``/``hold_reason``,
    a nested ``hold.reason``, or an entry in a ``holds`` list.
    """
    if not isinstance(latch_doc, dict):
        return False
    if latch_doc.get("reason") == reason or latch_doc.get("hold_reason") == reason:
        return True
    hold = latch_doc.get("hold")
    if isinstance(hold, dict) and hold.get("reason") == reason:
        return True
    holds = latch_doc.get("holds")
    if isinstance(holds, list):
        for entry in holds:
            if isinstance(entry, dict) and entry.get("reason") == reason:
                return True
    return False


SCHEDULE_STATUS_OPTIONS = (
    "disabled",
    "paused",
    "power_window",
    "running",
    "suppressed",
    "skipped",
)
