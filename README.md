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

### On-miner schedules
Where the firmware exposes `/v1/schedules`, the integration surfaces the
miner's own time-based schedule (pause windows and power-cap windows that the
miner enforces itself, even when Home Assistant is offline):

- **Schedule Status** sensor (Admin & Viewer) — `disabled`, `running`,
  `paused`, `power_window`, `suppressed` or `skipped`. Its attributes carry the
  whole document: `revision`, `enabled`, `tz`, `fallback_on_unsynced_clock`,
  `safe_cap_w`, `resume_bypass_delay`, the active rule, `effective_action`,
  `power_window_w`, `suppressed_by`, `skip_until_unix`, `clock_state`,
  `next_transitions` and `rules`.
- **Next Schedule Transition** timestamp sensor (Admin & Viewer).
- **Schedules** switch (Admin) — enable or disable schedule evaluation.
- **Skip Schedule Window** button (Admin) — skip the currently active window
  (`POST /v1/schedules:skip`).

Edit the schedule itself with the `bridgeos.*` services below.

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

Zones are **schedule-aware**. When a member miner is paused by its own
firmware schedule, the zone excludes it from heating allocation and its share
of the power budget, and never tries to wake it (the firmware refuses a resume
over a `schedule_off` hold). When a member is inside a schedule **power
window**, the firmware owns that miner's live wattage: the zone models its true
fixed draw, splits the rest of the demand across the remaining flexible miners,
and never writes `PUT /v1/settings` to it (so the saved base setting is never
clobbered). Hard safety always wins — an over-temperature cutoff, HVAC Off, a
Follow-thermostat stop, the sensor-loss park policy, or a schedule window that
would exceed the zone's breaker/solar cap still parks the miner immediately
with `POST /v1/curtail {"level": "off"}`.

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

A zone also bypasses the interval when its running miners exceed the breaker or
budget cap: the reduction is written at once, and a miner that cannot be
reduced is parked. An automation that lowers **Zone Power Budget** often can
therefore write to flash more often than the interval, so step the budget
coarsely. Zone targets still waiting in the guard are cancelled when the cap
drops, a miner is parked, or the sensor is lost. Your own **Power Limit** edits
stay queued, and are saved even while a schedule power window is active. They
skip the deadband, so the exact figure you enter is what gets saved.

## Schedule services
Four domain services edit a miner's on-board schedule. Each targets one or more
Admin miners by `config_entry_id`, `device_id` or `entity_id`; a read-only
(Viewer / Open-Read) or non-miner target is refused with a clear error. Every
change is validated by the miner (`POST /v1/schedules/validate`) before it is
committed with the live `expected_revision`, and a revision conflict is retried
once against the fresh document.

- **`bridgeos.set_schedules`** — replace the whole document.
  ```yaml
  service: bridgeos.set_schedules
  target:
    device_id: a1b2c3d4
  data:
    schedules:
      enabled: true
      tz: "CST6CDT,M3.2.0,M11.1.0"
      fallback_on_unsynced_clock: run_base_target
      rules:
        - id: 1
          enabled: true
          name: Weekday peak
          days: 31            # bitmask, bit 0 = Monday .. bit 6 = Sunday
          start: "16:00"
          end: "21:00"
          action: { kind: idle_pause, level: "off" }
  ```
- **`bridgeos.upsert_schedule_rule`** — insert or replace one rule by `id`
  (omit `id` to append; the next free `1..32` id is assigned). Optional
  top-level keys (`enabled`, `tz`, `fallback_on_unsynced_clock`, `safe_cap_w`,
  `resume_bypass_delay`) are applied alongside.
  ```yaml
  service: bridgeos.upsert_schedule_rule
  target:
    entity_id: sensor.bridgeos_miner_schedule_status
  data:
    rule:
      enabled: true
      name: Night
      days: 127
      start: "23:00"
      end: "06:00"
      action: { kind: power_cap_w, watts: 5000 }
  ```
- **`bridgeos.delete_schedule_rule`** — remove one rule by `id`.
  ```yaml
  service: bridgeos.delete_schedule_rule
  target:
    device_id: a1b2c3d4
  data:
    rule_id: 2
  ```
- **`bridgeos.skip_schedule`** — skip the active window (rejected if none is
  active).
  ```yaml
  service: bridgeos.skip_schedule
  target:
    device_id: a1b2c3d4
  ```

## Development
Run `python -m unittest discover -s tests -v` with Home Assistant Core installed
for the complete suite. The zone tests use simulated miner snapshots and
record commands locally. Regenerate the bundled light and dark artwork with
`python scripts/gen_brand_assets.py` using only the Python standard library.
