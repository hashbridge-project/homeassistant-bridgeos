# BridgeOS for Home Assistant

A Home Assistant custom integration for **BridgeOS** miners. It is exclusively
for BridgeOS: any device that does not identify itself as BridgeOS is rejected
at discovery and during setup.

Install it through [HACS](https://hacs.xyz/) as a custom repository, or copy
`custom_components/bridgeos/` into your Home Assistant `config/custom_components`
folder and restart.

## What you get

### Per-miner device
Add a miner by DHCP auto-discovery (`bridgeos-*` hostnames) or by host/IP. Three
access levels are supported:

- **Admin** — full telemetry plus control (SCRAM-SHA-256; the password is never
  sent over the network).
- **Viewer key** — read-only, using a 64-character viewer API key.
- **Anonymous open-read** — read-only, when the miner has open-read enabled.

Telemetry sensors include status, hashrate (1 m / 15 m), power draw, a restored
**Energy (kWh)** total for the Energy Dashboard, efficiency (J/TH), inlet /
outlet / board temperatures, fan duty and per-fan RPM, bus voltage, pacing
frequency, shares, the active pool (credentials are never shown), the cooling
type (air / immersion / hydro, a read-only diagnostic), and per-hashboard
diagnostics. Binary sensors cover fault-latched, pool-connected and locate
state.

Admin control entities: **Mining Enabled**, **Locate LED**, **Power Limit**
(watts, with a built-in flash wear guard that coalesces rapid changes),
**Power Profile** (where the miner exposes profiles), **Clear Fault Latch**
and **Reboot Miner**. Cooling type is reported as a read-only diagnostic
sensor, not a writable control.

The integration polls `GET /v1/snapshot` over Home Assistant's shared keep-alive
session on a configurable interval (default 10 s, 5–60 s), spreading a fleet's
requests across the interval, and uses none of the miner's browser WebSocket
slots.

### Heating / power zones
Group several miners into a zone that acts as one variable heater and solar /
tariff load. A zone exposes a **thermostat** (Heat / Off, with Comfort, Eco and
Manual Budget presets), a **Zone Power Budget (W)** number for solar or
time-of-use automations, a **Max Room Cutoff Temperature** safety limit, and a
**Sensor Unavailable Policy** selector. It reads either a plain temperature
sensor or an existing smart thermostat (with optional *follow the thermostat's
setpoint* furnace-backup mode). Zones coordinate their miners entirely in
memory and open no extra network connections. A miner can belong to only one
zone at a time.

New zones start in **Heat** at 21 °C. On reload the zone restores its controls
before issuing commands, including a previously selected **Off** state.
Setting the target also raises the room cutoff if needed to leave 2 °C of
headroom, up to 90 °C. Check the cutoff after changing the target.

Choose **Zone Regulation Mode** for Comfort and Eco heating.

- **Throttle Wattage, Curtail on Overshoot** (default) lowers power as the
  room warms. The last miner holds minimum power at the setpoint and parks
  at 0.75 °C above it. Heating resumes at or below the setpoint, subject to
  minimum run and rest times.
- **Throttle Wattage Only (Hold Min Watts)** keeps the last miner running at
  minimum power even above the setpoint. The room can continue to warm.
  Off, an upstream thermostat requesting no heat, the power cap, sensor-loss
  policy and room cutoff still apply.

The sensor report timeout defaults to 0 (disabled). Unavailable or unknown
readings still trigger the sensor-loss policy. If you enable the timeout,
each sensor report refreshes it even when the temperature stays constant.

## Power limit flash wear guard
Because each power-limit change commits a settings revision to on-miner flash,
power-limit writes pass through a coalescer (default: at most one write per
60 s, 25 W deadband, both configurable). Rapid changes collapse to the latest
target, which is flushed automatically once the interval elapses. Mining
on/off (curtail) bypasses the guard and acts immediately.

## Development
Run `python -m unittest discover -s tests -v` with Home Assistant Core installed
for the complete suite. The zone tests use simulated miner snapshots and
record commands locally. Regenerate the bundled light and dark artwork with
`python scripts/gen_brand_assets.py` using only the Python standard library.
