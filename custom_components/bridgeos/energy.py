"""Trapezoidal energy integration for the ``Energy Consumed`` (kWh) sensor.

Pure standard-library logic so it can be unit-tested without Home Assistant.

The integrator turns a stream of ``(monotonic_time_s, power_watts)`` samples
into a monotonically increasing kWh total suitable for
``SensorStateClass.TOTAL_INCREASING`` and the Home Assistant Energy Dashboard.
Accumulation pauses (the interval is dropped) whenever:

* the gap between two samples exceeds ``gap_pause_s`` (default 120 s), or
* either endpoint is non-hashing / stale / unavailable (power is ``None``).

The running total is never decremented, so a restored baseline is always safe.
"""

from __future__ import annotations

from dataclasses import dataclass

from .const import ENERGY_GAP_PAUSE_S

_WH_PER_WS = 1.0 / 3600.0
_KWH_PER_WH = 1.0 / 1000.0


@dataclass
class EnergyIntegrator:
    """Accumulate watt samples into a monotonic kWh total."""

    gap_pause_s: float = float(ENERGY_GAP_PAUSE_S)
    total_kwh: float = 0.0
    _last_time_s: float | None = None
    _last_power_w: float | None = None

    def restore(self, total_kwh: float) -> None:
        """Seed the running total from a value restored across a restart."""
        if total_kwh is not None and total_kwh >= 0 and total_kwh >= self.total_kwh:
            self.total_kwh = float(total_kwh)

    def reset_edge(self) -> None:
        """Forget the last sample so the next interval does not accumulate.

        Used when the miner goes non-hashing/stale: the gap across the pause
        must not be integrated even if power becomes valid again quickly.
        """
        self._last_time_s = None
        self._last_power_w = None

    def add_sample(self, time_s: float, power_w: float | None) -> float:
        """Add one sample and return the current total in kWh.

        ``power_w`` is ``None`` when the miner is not hashing / stale; such a
        sample closes the current accumulation window without integrating it.
        """
        if power_w is None or power_w < 0:
            self.reset_edge()
            return self.total_kwh

        prev_t = self._last_time_s
        prev_p = self._last_power_w
        self._last_time_s = time_s
        self._last_power_w = power_w

        if prev_t is None or prev_p is None:
            return self.total_kwh

        dt = time_s - prev_t
        if dt <= 0 or dt > self.gap_pause_s:
            # Clock went backwards, or the gap is too long to trust: skip it.
            return self.total_kwh

        # Trapezoidal area in watt-seconds -> kWh.
        wh = ((prev_p + power_w) / 2.0) * dt * _WH_PER_WS
        self.total_kwh += wh * _KWH_PER_WH
        return self.total_kwh
