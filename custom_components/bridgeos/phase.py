"""Derive a single ``Miner Status`` phase from a BridgeOS ``/v1/snapshot``.

Pure standard-library logic so it is unit-testable without Home Assistant.

Newer firmware exposes ``miner.phase`` directly. For ``0.1.6`` (which predates
that field) the phase is derived from the live snapshot with the exact
precedence the owner specified.
"""

from __future__ import annotations

from typing import Any

from .const import (
    MINER_PHASES,
    PHASE_CURTAILED,
    PHASE_LATCHED,
    PHASE_STALE,
    PHASE_STARTING,
    PHASE_STOPPED,
    PHASE_TUNING,
    PHASE_WARMING,
)


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def derive_phase(snapshot: dict, *, stale: bool = False) -> str:
    """Return the miner phase for ``snapshot``.

    ``stale`` marks a snapshot the coordinator could not refresh (used so the
    status reads ``stale`` when the miner is unreachable).
    """
    if stale:
        return PHASE_STALE

    snapshot = _obj(snapshot)

    # Prefer the firmware-native phase when present and recognised.
    native = _obj(snapshot.get("miner")).get("phase")
    if isinstance(native, str) and native in MINER_PHASES:
        return native

    miner = _obj(snapshot.get("miner"))
    tuner = _obj(snapshot.get("tuner"))
    supervisor = _obj(snapshot.get("supervisor"))
    curtail = _obj(snapshot.get("curtail"))

    if supervisor.get("latched") is True:
        return PHASE_LATCHED

    curtail_level = curtail.get("level")
    supervisor_reason = supervisor.get("reason") or supervisor.get("latch_reason")
    if curtail_level == "off" or supervisor_reason == "curtail_off":
        return PHASE_CURTAILED

    miner_state = miner.get("state")
    tuner_state = tuner.get("state")
    tuning = bool(miner.get("tuning"))
    supervisor_mode = supervisor.get("mode")

    if miner_state == "hashing" and tuner_state == "qualifying":
        return PHASE_WARMING
    if miner_state == "hashing" and tuning:
        return PHASE_TUNING
    if miner_state != "hashing" and supervisor_mode == "mining":
        return PHASE_STARTING

    if isinstance(miner_state, str) and miner_state:
        # Map the raw lifecycle word onto a known phase when it already is one.
        if miner_state in MINER_PHASES:
            return miner_state
        if miner_state in ("no_session", "stopped", "idle"):
            return PHASE_STOPPED
        return miner_state
    return PHASE_STOPPED
