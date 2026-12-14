"""Zone integration regressions. Run with Home Assistant Core installed."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

if find_spec("homeassistant") is None:
    raise unittest.SkipTest("Install Home Assistant Core to run the zone integration tests")

from homeassistant.components.number import NumberExtraStoredData
from homeassistant.core import State
from homeassistant.helpers.restore_state import DATA_RESTORE_STATE, RestoreEntity, StoredState

from custom_components.bridgeos import async_setup_entry, climate, number, select, zone
from custom_components.bridgeos.api_core import (
    ApiClient,
    BridgeOSApiError,
    BridgeOSJobError,
    CannotConnect,
    TransportResponse,
    WriteRevoked,
)
from custom_components.bridgeos.schedules import ScheduleError
from custom_components.bridgeos.const import (
    DOMAIN,
    FIRMWARE_NAME,
    POLICY_DROP_TO_MIN,
    POLICY_HOLD_LAST,
    PRESET_ECO,
    REGULATION_THROTTLE_ONLY,
    REGULATION_THROTTLE_THEN_CURTAIL,
    ZONE_PLATFORMS,
)
from custom_components.bridgeos.coordinator import BridgeOSDataCoordinator
from custom_components.bridgeos.zone_allocator import MinerCommand

NOW = datetime(2026, 3, 1, tzinfo=UTC)


class ZoneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0
        self.tasks = []
        self.watts = []
        self.levels = []
        self.room = SimpleNamespace(state="19.0", attributes={}, last_updated=NOW)
        self.hass = Mock(
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
            states={"sensor.room": self.room},
            data={DOMAIN: {}},
            loop=SimpleNamespace(time=lambda: self.now),
            async_create_task=self.tasks.append,
        )
        self.entry = SimpleNamespace(
            entry_id="zone", title="Room", options={},
            data={"members": ["miner"], "entry_type": "zone",
                  "temperature_entity_id": "sensor.room"},
            async_on_unload=Mock(), add_update_listener=Mock(),
        )
        api = ApiClient(Mock())
        api.submit_and_await = self.submit
        miner = SimpleNamespace(data={"host": "192.168.1.163"})
        with patch("homeassistant.helpers.frame.report_usage"):
            self.coord = BridgeOSDataCoordinator(
                self.hass, miner, api, poll_interval=10, mac=None, read_only=False,
                wear_min_interval=60, wear_deadband=25,
            )
        self.coord.async_request_refresh = AsyncMock()
        self.coord.async_add_listener = Mock()
        self.coord._arm_flush = Mock()
        self.coord.data = {
            "curtail": {"level": "none"},
            "settings": {"desired_revision": 1, "power_limit_w": 3762},
            "power": {"selectable_min_w": 1000, "selectable_max_w": 3762},
        }
        self.hass.data[DOMAIN]["miner"] = SimpleNamespace(coordinator=self.coord)
        self.zone = zone.ZoneController(self.hass, self.entry)
        self.zone.target_temp_c = 22

    async def submit(self, method, path, payload, **_):
        """Record the real coordinator's requests and simulate a fresh snapshot."""
        if (method, path) == ("PUT", "/v1/settings"):
            self.watts.append(payload["power_limit_w"])
            self.coord.data["settings"]["power_limit_w"] = self.watts[-1]
        else:
            self.assertEqual((method, path), ("POST", "/v1/curtail"))
            self.levels.append(payload["level"])
            self.coord.data["curtail"] = payload
        self.coord._poll_seq += 1
        return {}

    async def drain(self):
        while self.tasks:
            await self.tasks.pop(0)

    async def tick(self, seconds, ambient):
        self.now = seconds
        self.room.state = str(ambient)
        await self.zone._async_control()
        await self.drain()

    async def test_steady_room_runs_for_over_an_hour(self):
        self.assertEqual(self.zone.hvac_mode, "heat")
        self.assertEqual(self.zone.sensor_stale_timeout_s, 0)
        self.coord.data["curtail"]["level"] = "off"
        await self.zone.async_set_target_temp(35)
        await self.drain()
        self.assertEqual(self.zone.max_room_cutoff_c, 37)
        for t in range(15, 3630, 15):
            await self.tick(t, 19.0)
            self.assertEqual(self.zone.demand_w, 3762)
            self.assertFalse(self.zone.sensor_fault)
            self.assertEqual(self.coord.data["curtail"]["level"], "none")
        self.assertEqual(self.levels, ["none"])

    async def test_report_age_and_updated_fallback(self):
        self.zone.sensor_stale_timeout_s = 300
        self.room.last_reported = NOW + timedelta(seconds=3600)
        with patch.object(zone.dt_util, "utcnow", return_value=self.room.last_reported):
            await self.tick(3600, 19)
            self.assertFalse(self.zone.sensor_fault)
            self.room.last_reported = None
            self.room.last_updated = NOW + timedelta(seconds=3590)
            await self.tick(3601, 19)
            self.assertFalse(self.zone.sensor_fault)
            self.room.last_updated = NOW
            await self.tick(3602, 20)
            self.assertTrue(self.zone.sensor_fault)
            self.assertEqual(self.levels, ["off"])

    async def test_unavailable_and_unknown_park_immediately(self):
        self.zone.regulation_mode = REGULATION_THROTTLE_ONLY
        for t, state in enumerate(("unavailable", "unknown")):
            self.coord.data["curtail"]["level"] = "none"
            await self.tick(t, state)
            self.assertTrue(self.zone.sensor_fault)
        self.assertEqual(self.levels, ["off", "off"])

    async def test_explicit_heat_bypasses_off_dwell(self):
        await self.zone.async_set_hvac_mode("off")
        await self.drain()
        self.now = 1
        await self.zone.async_set_hvac_mode("heat")
        await self.drain()
        self.assertEqual(self.levels, ["off", "none"])

    async def test_combined_mode_target_is_atomic(self):
        thermostat = climate.ZoneThermostat(SimpleNamespace(controller=self.zone), "zone", "Room")
        await thermostat.async_turn_off()
        await self.drain()
        self.room.state = "31"
        with patch.object(self.zone, "_async_control", wraps=self.zone._async_control) as control:
            await thermostat.async_set_temperature(hvac_mode="heat", temperature=35)
            control.assert_awaited_once()
        await self.drain()
        self.assertEqual(self.zone.max_room_cutoff_c, 37)
        self.assertEqual(self.levels, ["off", "none"])

    async def test_wattage_modulates_through_wear_guard(self):
        await self.tick(0, 19)
        self.assertEqual(self.zone.demand_w, 3762)
        await self.tick(60, 21.1)
        self.assertAlmostEqual(self.watts[-1], 2200, delta=60)
        await self.tick(75, 21.8)
        self.assertIsNotNone(self.coord._wear.pending_w)
        self.assertEqual(len(self.watts), 1)
        await self.tick(120, 21.8)
        self.assertTrue(1000 < self.watts[-1] < 1500)
        await self.tick(180, 22)
        await self.tick(240, 22.4)
        self.assertEqual(self.watts[-1], 1000)
        self.assertEqual(self.watts, sorted(self.watts, reverse=True))
        self.assertEqual(self.levels, [])

    async def test_throttle_only_obeys_cutoff_and_off(self):
        self.room.state = "24"
        await self.zone.async_set_regulation_mode(REGULATION_THROTTLE_ONLY)
        await self.drain()
        self.assertEqual(self.watts, [1000])
        self.assertEqual(self.levels, [])
        await self.tick(1, 30)
        self.assertEqual(self.levels, ["off"])
        await self.tick(610, 24)
        self.assertEqual(self.zone.demand_w, 1000)
        await self.zone.async_set_hvac_mode("off")
        await self.drain()
        self.assertEqual(self.levels, ["off", "none", "off"])

    async def test_follow_mode_can_stop_throttle_only(self):
        self.zone.regulation_mode = REGULATION_THROTTLE_ONLY
        self.zone.follow_climate_setpoint = True
        self.zone.temperature_entity = "climate.room"
        self.hass.states["climate.room"] = self.room
        self.room.attributes = {"current_temperature": 19, "temperature": 22}
        await self.tick(0, "heat")
        await self.tick(1, "cool")
        self.assertEqual(self.levels, ["off"])

    async def test_unset_budget_survives_reload(self):
        runtime = SimpleNamespace(controller=self.zone)
        budget = number.ZonePowerBudget(runtime, "zone", "Room")
        self.assertEqual(budget.native_value, 3762)
        self.assertIsNone(budget.extra_restore_state_data.native_value)
        self.zone.budget_w = 0
        self.assertEqual(budget.extra_restore_state_data.native_value, 0)

    async def test_budget_survives_partial_fleet_startup(self):
        self.zone.member_entry_ids.append("second")
        runtime = SimpleNamespace(controller=self.zone)
        budget = number.ZonePowerBudget(runtime, "zone", "Room")
        budget.hass = self.hass
        budget.entity_id = "number.room_budget"
        budget.async_write_ha_state = Mock()
        saved = NumberExtraStoredData(7524, 0, 10, "W", 5000)
        state = State(budget.entity_id, "5000")
        self.hass.data[DATA_RESTORE_STATE] = SimpleNamespace(
            last_states={budget.entity_id: StoredState(state, saved, NOW)})

        self.assertEqual(budget.native_max_value, 3762)
        await budget.async_added_to_hass()
        self.assertEqual(self.zone.budget_w, 5000)
        await self.tick(0, 19)
        self.assertEqual(self.zone.demand_w, 3762)

        second = SimpleNamespace(
            stable_id="second", last_update_success=True,
            data={"power": self.coord.data["power"], "curtail": {"level": "none"}},
            async_set_power_limit=AsyncMock(), zone_write_epoch=0,
        )
        self.hass.data[DOMAIN]["second"] = SimpleNamespace(coordinator=second)
        await self.tick(60, 19)
        self.assertEqual(budget.native_max_value, 7524)
        self.assertEqual(self.zone.demand_w, 5000)
        self.assertEqual(self.watts, [2500])
        second.async_set_power_limit.assert_awaited_once_with(
            2500, zone_epoch=0)

    async def test_overshoot_hysteresis_and_dwell(self):
        self.assertEqual(self.zone.regulation_mode, REGULATION_THROTTLE_THEN_CURTAIL)
        self.coord.data["curtail"]["level"] = "off"
        await self.tick(0, 19)
        for t, ambient in ((60, 22), (120, 22.5)):
            await self.tick(t, ambient)
            self.assertEqual(self.zone.demand_w, 1000)
        await self.tick(180, 22.75)
        self.assertEqual(self.levels, ["none"])  # Minimum on time still applies.
        await self.tick(610, 22.75)
        self.assertEqual(self.levels, ["none", "off"])
        await self.tick(630, 22)
        self.assertEqual(self.levels, ["none", "off"])  # Automatic off dwell.
        await self.tick(1220, 22.4)
        self.assertEqual(self.zone.demand_w, 0)
        await self.tick(1230, 22)
        self.assertEqual(self.zone.demand_w, 1000)
        self.assertEqual(self.levels, ["none", "off", "none"])

    async def test_budget_hard_cap_and_increase(self):
        self.zone.regulation_mode = REGULATION_THROTTLE_ONLY
        await self.zone.async_set_budget_w(900)
        await self.drain()
        self.assertEqual(self.levels, ["off"])
        await self.zone.async_set_budget_w(1250)
        await self.drain()
        self.assertEqual(self.zone.demand_w, 1250)
        self.assertEqual(self.levels, ["off", "none"])

    async def test_target_and_preset_override_off_dwell(self):
        await self.tick(0, 23)
        await self.zone.async_set_target_temp(24)
        await self.drain()
        await self.tick(601, 25)
        self.room.state = "19"
        await self.zone.async_set_preset(PRESET_ECO)
        await self.drain()
        self.assertEqual(self.levels, ["off", "none", "off", "none"])

    async def test_restore_rejects_invalid_zone_values(self):
        stored = {}
        self.hass.data[DATA_RESTORE_STATE] = SimpleNamespace(last_states=stored)

        async def restore(budget, target, cutoff, thermostat):
            controller = zone.ZoneController(self.hass, self.entry)
            runtime = SimpleNamespace(controller=controller)
            for cls, value in ((number.ZonePowerBudget, budget),
                               (number.ZoneTargetTemp, target),
                               (number.ZoneMaxCutoff, cutoff),
                               (climate.ZoneThermostat, thermostat)):
                entity = cls(runtime, "zone", "Room")
                entity.hass = self.hass
                entity.entity_id = "test." + entity._key
                if cls is climate.ZoneThermostat:
                    state = State(entity.entity_id, "heat", {"temperature": value})
                    extra = None
                else:
                    state = State(entity.entity_id, "unknown")
                    extra = NumberExtraStoredData(None, None, None, None, value)
                stored[entity.entity_id] = StoredState(state, extra, NOW)
                await entity.async_added_to_hass()
            return controller

        for bad in ("unknown", "unavailable", "abc", True, False, float("nan"),
                    float("inf"), "-inf", None, -1, 10**400):
            with self.subTest(value=bad):
                controller = await restore(bad, bad, bad, bad)
                self.assertIsNone(controller.budget_w)
                self.assertEqual(controller.target_temp_c, 21.0)
                self.assertFalse(controller.target_restored)
                self.assertEqual(controller.max_room_cutoff_c, 30.0)

        controller = await restore(3763, 81, 91, 81)
        self.assertEqual(controller.budget_w, 3763)
        self.assertEqual(controller.target_temp_c, 21.0)
        self.assertEqual(controller.max_room_cutoff_c, 30.0)

        # An intentional zero budget is valid. A bad native target still
        # allows the thermostat's display value to supply the setpoint.
        controller = await restore("0", "unknown", "37", "35")
        self.assertEqual(controller.budget_w, 0.0)
        self.assertEqual(controller.target_temp_c, 35.0)
        self.assertEqual(controller.max_room_cutoff_c, 37.0)
        controller = await restore(0, "23.5", "30", "21")
        self.assertEqual(controller.budget_w, 0.0)
        self.assertEqual(controller.target_temp_c, 23.5)
        self.assertTrue(controller.target_restored)
        self.assertEqual(self.tasks, [])

    async def test_restore_before_first_control(self):
        stored = {}
        self.hass.data[DATA_RESTORE_STATE] = SimpleNamespace(last_states=stored)
        values = {"power_budget": 1750, "target_temp": 35, "max_cutoff": 39,
                  "thermostat": "off", "sensor_policy": POLICY_HOLD_LAST,
                  "regulation_mode": REGULATION_THROTTLE_ONLY}

        async def forward(entry, platforms):
            self.assertEqual(platforms, list(ZONE_PLATFORMS))
            entities = []
            for platform in (number, select, climate):
                await platform.async_setup_entry(self.hass, entry, entities.extend)
            self.assertEqual(len(entities), len(values))
            for entity in entities:
                self.assertIsInstance(entity, RestoreEntity)
                entity.hass = self.hass
                entity.entity_id = "test." + entity._key
                entity.async_write_ha_state = Mock()
                value = values[entity._key]
                attrs = {"preset_mode": PRESET_ECO, "temperature": 34.9}
                state = State(entity.entity_id, str(value), attrs)
                extra = None
                if isinstance(value, int):
                    extra = NumberExtraStoredData(None, None, None, None, value)
                stored[entity.entity_id] = StoredState(state, extra, NOW)
                await entity.async_added_to_hass()
            self.assertEqual(self.tasks, [])
            self.coord.async_add_listener.assert_not_called()

        self.hass.config_entries = SimpleNamespace(async_forward_entry_setups=forward)
        with (patch.object(zone, "async_track_state_change_event"),
              patch.object(zone, "async_track_time_interval")):
            await async_setup_entry(self.hass, self.entry)
        await self.drain()
        controller = self.hass.data[DOMAIN]["zone"].controller
        self.assertEqual(controller.hvac_mode, "off")
        self.assertEqual(controller.preset, PRESET_ECO)
        self.assertEqual(controller.target_temp_c, 35)
        self.assertEqual(controller.budget_w, 1750)
        self.assertEqual(controller.max_room_cutoff_c, 39)
        self.assertEqual(controller.sensor_policy, POLICY_HOLD_LAST)
        self.assertEqual(controller.regulation_mode, REGULATION_THROTTLE_ONLY)
        self.assertEqual(self.levels, ["off"])
        self.assertEqual(self.watts, [])

    # ---- schedule-aware zone behaviour ------------------------------------
    def _schedules_doc(self, **status):
        self.coord.data["schedules_doc"] = {
            "revision": 3, "enabled": True, "tz": "UTC",
            "fallback_on_unsynced_clock": "run_base_target",
            "rules": [{"id": 1, "name": "rule", "days": 127,
                       "start": "00:00", "end": "06:00"}],
            "status": {"clock": {"state": "synced"}, **status},
        }

    async def test_schedule_paused_miner_excluded_and_left_alone(self):
        # The miner's own schedule pauses it (idle_pause) while it still hashes.
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1,
                            effective_action={"kind": "idle_pause", "level": "off"})
        await self.tick(0, 19)
        # No heating capacity, and the zone issues no watt/curtail command: the
        # firmware owns the pause (the zone must not try to wake it).
        self.assertEqual(self.zone.demand_w, 0)
        self.assertEqual(self.watts, [])
        self.assertEqual(self.levels, [])

    async def test_schedule_off_curtail_source_not_resumed(self):
        # curtail.source == schedule means a schedule_off hold; never resume it.
        self.coord.data["curtail"] = {"level": "off", "source": "schedule"}
        self._schedules_doc(active_rule=1,
                            effective_action={"kind": "idle_pause", "level": "off"})
        await self.tick(0, 19)
        self.assertEqual(self.levels, [])  # no curtail "none" resume

    async def test_schedule_power_window_never_writes_settings(self):
        # An active power window pins the miner at a firmware-owned wattage.
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=2000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 2000})
        await self.tick(0, 19)
        self.assertEqual(self.zone.demand_w, 2000)  # cap == pinned draw
        self.assertEqual(self.watts, [])            # zero PUT /v1/settings writes
        self.assertEqual(self.levels, [])

    async def test_schedule_power_window_over_budget_is_shed(self):
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=3000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 3000})
        await self.zone.async_set_budget_w(1500)
        await self.drain()
        # A 3,000 W window cannot fit a 1,500 W budget cap: park it immediately.
        self.assertEqual(self.levels, ["off"])
        self.assertEqual(self.watts, [])

    async def test_schedule_power_window_still_parks_on_cutoff(self):
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=2000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 2000})
        await self.tick(0, 95)  # over the room cutoff
        self.assertEqual(self.levels, ["off"])  # hard park overrides schedule

    # ---- coordinator schedule read-modify-write ---------------------------
    def _wire_schedule_api(self, fresh_revs, put):
        revs = iter(fresh_revs)
        self.validated = []

        async def fetch():
            return {"revision": next(revs), "enabled": True, "tz": "UTC",
                    "rules": [{"id": 1, "name": "a"}], "status": {}}

        async def validate(doc):
            self.validated.append(doc)
            return {"valid": True}

        self.coord.api.fetch_schedules = fetch
        self.coord.api.validate_schedules = validate
        self.coord.api.put_schedules = put

    async def test_upsert_rule_read_modify_write(self):
        puts = []

        async def put(doc, *, expected_revision):
            puts.append((doc, expected_revision))
            return {}

        self._wire_schedule_api([5], put)
        await self.coord.async_upsert_schedule_rule({"name": "b", "days": 1},
                                                    enabled=False)
        self.assertEqual(len(puts), 1)
        body, rev = puts[0]
        self.assertEqual(rev, 5)
        self.assertEqual(body["enabled"], False)          # top-level override
        self.assertEqual([r["id"] for r in body["rules"]], [1, 2])  # id assigned
        self.coord.async_request_refresh.assert_awaited()

    async def test_delete_rule_and_missing(self):
        puts = []

        async def put(doc, *, expected_revision):
            puts.append(doc)
            return {}

        self._wire_schedule_api([5, 5], put)
        await self.coord.async_delete_schedule_rule(1)
        self.assertEqual(puts[0]["rules"], [])
        with self.assertRaises(ScheduleError):
            await self.coord.async_delete_schedule_rule(99)

    async def test_commit_retries_once_on_revision_conflict(self):
        attempts = []

        async def put(doc, *, expected_revision):
            attempts.append(expected_revision)
            if len(attempts) == 1:
                raise BridgeOSJobError("conflict", status="rejected",
                                       reason="revision_conflict")
            return {}

        self._wire_schedule_api([5, 6], put)
        await self.coord.async_set_schedules_enabled(True)
        self.assertEqual(attempts, [5, 6])  # re-read at the new revision

    # ---- RO-1 hard-cap / safety-park regressions --------------------------
    async def test_drop_to_min_sheds_pinned_over_cap(self):
        # Sensor lost under DROP_TO_MIN: a firmware-pinned 3,000 W window miner
        # cannot be throttled to min, so it is parked -- never left drawing over
        # a 1,500 W budget cap with the room temperature unknown.
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=3000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 3000})
        self.zone.budget_w = 1500
        await self.tick(0, "unavailable")  # ambient None -> sensor fault
        self.assertTrue(self.zone.sensor_fault)
        self.assertEqual(self.levels, ["off"])
        self.assertEqual(self.watts, [])  # firmware-owned: no PUT /v1/settings

    async def test_hold_last_sheds_pinned_when_cap_drops(self):
        # Hold-last keeps running miners untouched, but if the budget drops
        # below a firmware-pinned window the miner is shed, not left over-cap.
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=3000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 3000})
        await self.tick(0, 19)  # normal tick establishes _last_cap = 3000
        self.assertEqual(self.levels, [])
        self.zone.budget_w = 1500  # breaker/budget lowered beneath the window
        await self.tick(15, "unknown")  # ambient None -> hold-last branch
        self.assertTrue(self.zone.sensor_fault)
        self.assertEqual(self.levels, ["off"])
        self.assertEqual(self.watts, [])

    async def test_hvac_off_parks_miner_with_missing_bounds(self):
        # force_off is a bare curtail:off and needs no selectable bounds: a
        # reachable miner whose bounds dropped to null is STILL parked.
        self.coord.data["power"] = {"selectable_min_w": None,
                                    "selectable_max_w": None}
        self.coord.data["curtail"] = {"level": "none"}
        await self.zone.async_set_hvac_mode("off")
        await self.drain()
        self.assertEqual(self.levels, ["off"])

    async def test_do_wake_skips_settings_write_for_pinned_window(self):
        # A staggered wake whose miner entered a schedule power window during
        # the delay must NOT write PUT /v1/settings -- the firmware owns it.
        mac = self.coord.stable_id
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=2000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 2000})
        self.coord.async_apply_limit_now = AsyncMock(return_value=True)
        self.coord.async_curtail = AsyncMock()
        self.zone._last_cap = 3000
        self.zone.demand_w = 1000
        self.zone._hard_park = False
        self.zone._target_active = {mac}
        self.zone._target_watts = {mac: 1800}
        await self.zone._do_wake(self.coord, mac, 1800, self.zone._safety_epoch)
        self.coord.async_apply_limit_now.assert_not_awaited()
        self.coord.async_curtail.assert_awaited_once_with("none",
                                                          bypass_delay=True)

    async def test_do_wake_applies_limit_for_unpinned_miner(self):
        # The contrasting case: no window -> the current target watts ARE applied
        # before the resume (and a failed apply aborts the resume).
        mac = self.coord.stable_id
        self.coord.data["curtail"] = {"level": "none"}
        self.coord.data.pop("schedules_doc", None)
        self.coord.async_apply_limit_now = AsyncMock(return_value=True)
        self.coord.async_curtail = AsyncMock()
        self.zone._last_cap = 3762
        self.zone.demand_w = 1000
        self.zone._hard_park = False
        self.zone._target_active = {mac}
        self.zone._target_watts = {mac: 1500}
        await self.zone._do_wake(self.coord, mac, 1500, self.zone._safety_epoch)
        self.coord.async_apply_limit_now.assert_awaited_once_with(1500)
        self.coord.async_curtail.assert_awaited_once_with("none",
                                                          bypass_delay=True)

    # ---- RO-1 wear-guard suppression during power windows -----------------
    async def test_zone_power_limit_suppressed_during_window(self):
        # A zone-originated wear-guarded write is suppressed while the firmware
        # owns the watts; an explicit operator (user_initiated) edit goes
        # through.
        self.coord.data["curtail"] = {"level": "none"}
        self._schedules_doc(active_rule=1, power_window_w=2000,
                            effective_action={"kind": "power_cap_w",
                                              "watts": 2000})
        await self.coord.async_set_power_limit(1200)  # zone write -> suppressed
        self.assertEqual(self.watts, [])
        self.assertIsNone(self.coord._wear.pending_w)
        await self.coord.async_set_power_limit(1200, user_initiated=True)
        self.assertEqual(self.watts, [1200])  # explicit edit always writes

    async def test_attach_schedules_cancels_stale_wear_flush(self):
        # A wear-guard flush armed before a window opened is cancelled the
        # moment the fresh snapshot shows the window.
        cancelled = []
        self.coord._wear_unsub = lambda: cancelled.append(True)
        self.coord._wear.pending_w = 1400

        async def fetch_schedules():
            return {"revision": 3, "enabled": True, "tz": "UTC",
                    "rules": [], "status": {"clock": {"state": "synced"},
                                            "power_window_w": 2000}}

        self.coord.api.fetch_schedules = fetch_schedules
        snapshot = {"curtail": {"level": "none"}}
        await self.coord._attach_schedules(snapshot)
        self.assertEqual(cancelled, [True])
        self.assertIsNone(self.coord._wear_unsub)
        self.assertIsNone(self.coord._wear.pending_w)

    # ---- RO-2 race / hard-cap regressions ---------------------------------
    def _window(self, watts):
        self._schedules_doc(active_rule=1, power_window_w=watts,
                            effective_action={"kind": "power_cap_w",
                                              "watts": watts})

    async def _queue_zone_write(self):
        """Commit 1,500 W at t=0, then leave a 3,762 W zone target queued."""
        await self.coord.async_set_power_limit(1500)
        self.now = 10
        await self.coord.async_set_power_limit(3762)
        self.assertEqual(self.coord._wear.pending_w, 3762)
        self.assertEqual(self.watts, [1500])

    @staticmethod
    def _check_attempt(before_attempt):
        """Ask right before sending, as the real client does."""
        if before_attempt is not None and not before_attempt():
            raise WriteRevoked("called off before sending")

    def _fail_settings_writes(self):
        async def submit(method, path, payload, before_attempt=None):
            if path == "/v1/settings":
                self._check_attempt(before_attempt)
                raise BridgeOSJobError("refused", status="rejected")
            return await self.submit(method, path, payload)

        self.coord.api.submit_and_await = submit

    async def test_hold_last_cancels_queued_zone_write_on_cap_drop(self):
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.zone._last_cap = 3762
        await self._queue_zone_write()
        self.zone.budget_w = 1500
        await self.tick(15, "unknown")
        self.assertEqual(self.levels, [])  # 1,500 W live still fits the cap
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [1500])

    async def test_safety_states_cancel_queued_zone_write(self):
        async def hold_last():
            self.zone.sensor_policy = POLICY_HOLD_LAST
            await self.tick(15, "unknown")

        async def hvac_off():
            await self.zone.async_set_hvac_mode("off")
            await self.drain()

        async def cutoff():
            await self.tick(15, 95)

        async def drop_to_min():
            self.zone.sensor_policy = POLICY_DROP_TO_MIN
            await self.tick(15, "unknown")

        for enter in (hold_last, hvac_off, cutoff, drop_to_min):
            with self.subTest(enter.__name__):
                self.setUp()
                await self._queue_zone_write()
                await enter()
                self.now = 61
                await self.coord._flush_pending(None)
                self.assertNotIn(3762, self.watts)

    async def test_parked_member_drops_its_queued_zone_write(self):
        await self._queue_zone_write()
        await self.zone._dispatch([MinerCommand(self.coord.stable_id, park=True)],
                                  {self.coord.stable_id: self.coord})
        await self.drain()
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [1500])

    async def test_cap_drop_revokes_zone_write_waiting_on_the_lock(self):
        # The wear guard already dispatched 3,762 W, but the PUT is still
        # waiting for the write lock when the cap drops.
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.zone._last_cap = 3762
        self.coord.data["settings"]["power_limit_w"] = 1500
        async with self.coord._power_write_lock:
            write = asyncio.create_task(self.coord.async_set_power_limit(3762))
            await asyncio.sleep(0)
            self.zone.budget_w = 1500
            await self.tick(15, "unknown")
        await write
        self.assertEqual(self.watts, [])
        # The revoked write must not wedge the guard.
        await self.coord.async_set_power_limit(1200)
        self.assertEqual(self.watts, [1200])

    async def test_cap_drop_keeps_queued_operator_edit(self):
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.zone._last_cap = 3762
        await self.coord.async_set_power_limit(1500)
        self.now = 10
        await self.coord.async_set_power_limit(1300, user_initiated=True)
        self.zone.budget_w = 1500
        await self.tick(15, "unknown")
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [1500, 1300])

    async def test_wake_aborts_when_power_window_expires_first(self):
        self.coord.data["curtail"] = {"level": "off"}
        self.zone.budget_w = 1500
        self._window(1500)
        await self.zone._async_control()  # queues a wake with watts=None
        self.assertEqual(len(self.tasks), 1)
        self._schedules_doc()  # the window expires before the wake fires
        await self.drain()
        self.assertEqual(self.levels, [])  # saved base is 3,762 W: not resumed
        # The very next tick allocates and pre-writes a limit within the cap.
        await self.tick(15, 19)
        self.assertEqual(self.watts, [1500])
        self.assertEqual(self.levels, ["none"])

    async def test_wake_requires_a_current_allocation_within_the_cap(self):
        mac = self.coord.stable_id
        for targets in ({}, {mac: 1800}):
            with self.subTest(targets=targets):
                self.setUp()
                self.coord.data["curtail"] = {"level": "off"}
                self.zone._last_cap = 1500
                self.zone.demand_w = 1500
                self.zone._target_active = {mac}
                self.zone._target_watts = targets
                # 1,800 W was allocated when the start was queued; it is stale.
                await self.zone._do_wake(self.coord, mac, 1800,
                                         self.zone._safety_epoch)
                self.assertEqual(self.watts, [])
                self.assertEqual(self.levels, [])

    async def test_drop_to_min_over_cap_bypasses_wear_timer(self):
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        await self.coord.async_set_power_limit(3000)
        self.zone.budget_w = 1500
        await self.tick(10, "unavailable")
        self.assertEqual(self.watts, [3000, 1000])
        self.assertEqual(self.levels, [])

    async def test_drop_to_min_uses_measured_draw_when_limit_unknown(self):
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        await self.coord.async_set_power_limit(3000)
        self.zone.budget_w = 1500
        del self.coord.data["settings"]["power_limit_w"]
        self.coord.data["power"]["watts"] = 2990
        await self.tick(10, "unavailable")
        self.assertEqual(self.watts, [3000, 1000])

    async def test_drop_to_min_over_cap_parks_when_write_fails(self):
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        self.zone.budget_w = 1500
        self._fail_settings_writes()
        await self.tick(10, "unavailable")
        self.assertEqual(self.watts, [])
        self.assertEqual(self.levels, ["off"])

    async def test_drop_to_min_within_cap_keeps_wear_guard(self):
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        await self.coord.async_set_power_limit(3000)
        await self.tick(10, "unavailable")
        self.assertEqual(self.watts, [3000])
        self.assertEqual(self.coord._wear.pending_w, 1000)

    async def test_drop_to_min_parks_running_miner_without_bounds(self):
        self.zone.sensor_policy = POLICY_DROP_TO_MIN
        self.coord.data["power"] = {"selectable_min_w": None,
                                    "selectable_max_w": None}
        await self.tick(0, "unavailable")
        self.assertEqual(self.levels, ["off"])

    async def test_lowered_budget_applies_immediately(self):
        await self.coord.async_set_power_limit(3000)
        self.now = 10
        await self.zone.async_set_budget_w(1500)
        await self.drain()
        self.assertEqual(self.watts, [3000, 1500])
        self.assertEqual(self.levels, [])

    async def test_window_opening_behind_the_lock_aborts_zone_write(self):
        for name in ("async_set_power_limit", "async_apply_limit_now"):
            with self.subTest(name):
                self.setUp()
                async with self.coord._power_write_lock:
                    write = asyncio.create_task(getattr(self.coord, name)(1500))
                    await asyncio.sleep(0)
                    self._window(2000)
                self.assertFalse(await write)
                self.assertEqual(self.watts, [])
                self.assertIsNone(self.coord._wear.pending_w)
                # Once the window closes the guard dispatches again.
                self._schedules_doc()
                await self.coord.async_set_power_limit(1500)
                self.assertEqual(self.watts, [1500])

    async def test_window_seen_by_undelivered_poll_aborts_zone_write(self):
        # The poll has read the open window but has not yet delivered its
        # snapshot (it is still fetching profiles) when the lock frees up.
        async def fetch_schedules():
            return {"enabled": True, "rules": [],
                    "status": {"clock": {"state": "synced"},
                               "power_window_w": 2000}}

        self.coord.api.fetch_schedules = fetch_schedules
        async with self.coord._power_write_lock:
            write = asyncio.create_task(self.coord.async_apply_limit_now(1500))
            await asyncio.sleep(0)
            await self.coord._attach_schedules({"curtail": {"level": "none"}})
        self.assertFalse(await write)
        self.assertEqual(self.watts, [])

    async def test_window_opening_during_revision_fetch_aborts_zone_write(self):
        del self.coord.data["settings"]["desired_revision"]

        async def get(path):
            self.assertEqual(path, "/v1/settings")
            self._window(2000)
            return {"desired_revision": 1}

        self.coord.api.get = get
        self.assertFalse(await self.coord.async_apply_limit_now(1500))
        self.assertEqual(self.watts, [])

    async def test_operator_write_behind_the_lock_survives_window(self):
        async with self.coord._power_write_lock:
            write = asyncio.create_task(
                self.coord.async_set_power_limit(1500, user_initiated=True))
            await asyncio.sleep(0)
            self._window(2000)
        await write
        self.assertEqual(self.watts, [1500])

    async def test_second_operator_edit_survives_power_window(self):
        await self.coord.async_set_power_limit(2000, user_initiated=True)
        self.now = 10
        await self.coord.async_set_power_limit(2500, user_initiated=True)
        self._window(1800)
        cancelled = Mock()
        self.coord._wear_unsub = cancelled
        self.coord.api.fetch_schedules = AsyncMock(
            return_value=self.coord.data["schedules_doc"])
        await self.coord._attach_schedules(self.coord.data)
        await self.coord.async_set_power_limit(1200)  # suppressed zone write
        cancelled.assert_not_called()
        self.assertEqual(self.coord._wear.pending_w, 2500)
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2000, 2500])
        self.assertFalse(self.coord._pending_user_initiated)

    async def test_failed_operator_edit_is_retried_during_window(self):
        self._window(1800)
        self._fail_settings_writes()
        await self.coord.async_set_power_limit(2000, user_initiated=True)
        self.assertEqual(self.watts, [])
        self.coord.api.submit_and_await = self.submit
        self.now = 16
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2000])

    async def test_operator_edit_queued_behind_first_write_is_armed(self):
        # No write has ever been committed, so the second edit has no due time
        # of its own; finishing (or skipping) the first must arm its flush.
        async with self.coord._power_write_lock:
            first = asyncio.create_task(
                self.coord.async_set_power_limit(3762, user_initiated=True))
            await asyncio.sleep(0)
            await self.coord.async_set_power_limit(2500, user_initiated=True)
        await first  # already in force: no PUT
        self.assertEqual(self.watts, [])
        self.coord._arm_flush.assert_called_with(60)
        self.now = 60
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2500])

    async def test_zone_target_replacing_operator_edit_is_not_operator_owned(self):
        await self.coord.async_set_power_limit(2000, user_initiated=True)
        self.now = 10
        await self.coord.async_set_power_limit(2500, user_initiated=True)
        await self.coord.async_set_power_limit(1200)  # latest target wins
        self._window(1800)
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2000])

    async def test_delivered_poll_hands_window_state_to_the_snapshot(self):
        # Once the snapshot is delivered it alone decides: a window seen by an
        # earlier poll must not keep suppressing zone writes after it closes.
        async def fetch_schedules():
            return {"enabled": True, "rules": [],
                    "status": {"clock": {"state": "synced"},
                               "power_window_w": 2000}}

        self.coord._jittered = True
        self.coord.tier = "admin"
        self.coord._verify_mac = Mock()
        self.coord.api.get_snapshot = AsyncMock(return_value={
            **self.coord.data, "identity": {"name": FIRMWARE_NAME}})
        self.coord.api.get_latch = AsyncMock(return_value={})
        self.coord.api.fetch_profiles = AsyncMock(return_value=None)
        self.coord.api.fetch_schedules = fetch_schedules
        polled = await self.coord._async_update_data()
        self.assertTrue(self.coord._schedule_owns_watts(polled))
        await self.coord.async_set_power_limit(1500)  # self.data: no window
        self.assertEqual(self.watts, [1500])

    # ---- RO-3 write-epoch / reconcile-grace / operator-edit regressions ---
    def _hold_last_at(self, live_w):
        """A miner limited to ``live_w`` under HOLD_LAST, before a cap cut."""
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.zone._last_cap = 3762
        self.coord.data["settings"]["power_limit_w"] = live_w

    async def _cut_cap(self):
        self.zone.budget_w = 1500
        await self.tick(15, "unknown")

    def _on_settings_put(self, during, fail=True):
        """Run ``during`` while a PUT is in flight, then fail or land it."""
        async def submit(method, path, payload, before_attempt=None):
            if path == "/v1/settings":
                self._check_attempt(before_attempt)
                self.puts.append(payload["power_limit_w"])
                await during()
                if fail:
                    raise BridgeOSJobError("refused", status="rejected")
            return await self.submit(method, path, payload)

        self.puts = []
        self.coord.api.submit_and_await = submit

    def _on_revision_get(self, during, error=None, body=None):
        """Run ``during`` in the revision read, then fail or answer it."""
        del self.coord.data["settings"]["desired_revision"]

        async def get(_path):
            await during()
            if error is not None:
                raise error
            return {"desired_revision": 1} if body is None else body

        self.coord.api.get = get

    async def test_cap_cut_during_revision_get_revokes_zone_write(self):
        # The pre-wake path only ever lowers a limit, so it starts at 3,762 W.
        for name, live, target in (("async_set_power_limit", 1500, 3762),
                                   ("async_apply_limit_now", 3762, 2500)):
            with self.subTest(name):
                self.setUp()
                self._hold_last_at(live)
                self._on_revision_get(self._cut_cap)
                self.assertFalse(await getattr(self.coord, name)(target))
                self.assertEqual(self.watts, [])
                self.assertIsNone(self.coord._wear.pending_w)
                self.assertFalse(self.coord._wear._in_flight)

    async def test_cap_cut_during_failing_put_is_not_retried(self):
        for name, live, target in (("async_set_power_limit", 1500, 3762),
                                   ("async_apply_limit_now", 3762, 2500)):
            with self.subTest(name):
                self.setUp()
                self._hold_last_at(live)
                self._on_settings_put(self._cut_cap)
                self.assertFalse(await getattr(self.coord, name)(target))
                self.assertEqual(self.puts, [target])
                self.assertIsNone(self.coord._wear.pending_w)
                self.assertIsNone(self.coord._wear.retry_after)
                self.coord._arm_flush.assert_not_called()
                self.now = 61
                await self.coord._flush_pending(None)
                self.assertEqual(self.puts, [target])

    async def test_window_opening_during_failing_put_is_not_retried(self):
        async def open_window():
            self._window(2000)

        self._on_settings_put(open_window)
        await self.coord.async_set_power_limit(1500)
        self.assertIsNone(self.coord._wear.pending_w)
        self.assertIsNone(self.coord._wear.retry_after)
        self.coord._arm_flush.assert_not_called()

    async def test_unrevoked_failed_zone_write_is_still_retried(self):
        self._fail_settings_writes()
        await self.coord.async_set_power_limit(1500)
        self.assertEqual(self.coord._wear.pending_w, 1500)
        self.coord._arm_flush.assert_called_with(15.0)

    async def test_cap_cut_revokes_prewake_waiting_on_the_lock(self):
        # Safety epoch aside, the pre-wake PUT itself must never be sent.
        mac = self.coord.stable_id
        self._hold_last_at(3762)
        self.coord.data["curtail"] = {"level": "off"}
        self.zone.demand_w = 2500
        self.zone._target_active = {mac}
        self.zone._target_watts = {mac: 2500}
        async with self.coord._power_write_lock:
            wake = asyncio.create_task(self.zone._do_wake(
                self.coord, mac, 2500, self.zone._safety_epoch))
            await asyncio.sleep(0)
            await self._cut_cap()
        await wake
        self.assertEqual(self.watts, [])
        self.assertEqual(self.levels, [])

    async def test_hold_last_revoked_start_is_retried_without_off_dwell(self):
        # A sensor blip revokes the pre-wake write. The miner never ran, so it
        # owes no off dwell once the sensor is back.
        self.zone.sensor_policy = POLICY_HOLD_LAST
        self.coord.data["curtail"] = {"level": "off"}
        async with self.coord._power_write_lock:
            await self.zone._async_control()
            wake = asyncio.create_task(self.tasks.pop())
            await asyncio.sleep(0)
            await self.tick(5, "unknown")
        await wake
        self.assertEqual(self.levels, [])
        await self.tick(15, 19)
        self.assertEqual(self.levels, ["none"])

    async def test_stale_dispatched_tasks_are_revoked_at_entry(self):
        async def hold_last():
            self.zone.sensor_policy = POLICY_HOLD_LAST
            await self.zone._async_control()

        async def unload():
            await self.zone.async_shutdown()

        async def miner_unload():
            self.coord.async_shutdown_timers()

        for revoke in (hold_last, unload, miner_unload):
            for over_cap in ({}, {self.coord.stable_id: 3762}):
                with self.subTest(revoke.__name__, over_cap=over_cap):
                    self.setUp()
                    await self.zone._dispatch(
                        [MinerCommand(self.coord.stable_id, watts=2000)],
                        {self.coord.stable_id: self.coord}, over_cap=over_cap)
                    self.assertEqual(len(self.tasks), 1)
                    self.room.state = "unknown"
                    await revoke()
                    await self.drain()
                    self.assertEqual(self.watts, [])
                    self.assertEqual(self.levels, [])

    async def test_stale_zone_task_leaves_newer_targets_alone(self):
        stale = self.coord.zone_write_epoch
        self.coord.cancel_zone_power_write()
        await self.coord.async_set_power_limit(1500)
        self.now = 10
        await self.coord.async_set_power_limit(1300)
        await self.coord.async_set_power_limit(3762, zone_epoch=stale)
        self.assertEqual(self.coord._wear.pending_w, 1300)

    async def test_newest_over_cap_reduction_wins(self):
        mac = self.coord.stable_id
        for watts in (2000, 1500):
            await self.zone._dispatch([MinerCommand(mac, watts=watts)],
                                      {mac: self.coord}, over_cap={mac: 3762})
        await self.drain()
        self.assertEqual(self.watts, [1500])
        self.assertEqual(self.levels, [])  # superseded, not failed: no park

    async def test_superseded_reduction_that_fails_still_parks(self):
        # Each tick supersedes the last reduction. If the PUT really failed the
        # over-cap miner must be parked, not handed from tick to tick.
        mac = self.coord.stable_id

        async def next_tick():
            self.coord.cancel_zone_power_write()

        self._on_settings_put(next_tick)
        await self.zone._dispatch([MinerCommand(mac, watts=1500)],
                                  {mac: self.coord}, over_cap={mac: 3762})
        await self.drain()
        self.assertEqual(self.levels, ["off"])

    async def test_drop_to_min_acts_within_grace_of_a_failed_park(self):
        for budget, watts, levels in ((1500, [1000], []), (900, [], ["off"])):
            with self.subTest(budget=budget):
                self.setUp()
                failed = []

                async def fail_curtail(_method, _path, payload, **_):
                    failed.append(payload["level"])
                    return {}  # the miner keeps hashing

                self.coord.api.submit_and_await = fail_curtail
                await self.zone.async_set_hvac_mode("off")
                await self.drain()
                self.assertEqual(failed, ["off"])
                self.coord.api.submit_and_await = self.submit
                self.zone.hvac_mode = "heat"
                self.zone.sensor_policy = POLICY_DROP_TO_MIN
                self.zone.budget_w = budget
                await self.tick(15, "unavailable")
                self.assertEqual(self.watts, watts)
                self.assertEqual(self.levels, levels)

    async def test_operator_edit_matching_revoked_zone_target_is_written(self):
        entity = number.PowerLimitNumber(SimpleNamespace(
            coordinator=self.coord, mac=self.coord.stable_id,
            base_url="http://miner", read_only=False))

        async def edit_during_window():
            self._window(1800)
            self.coord.cancel_zone_power_write()
            await entity.async_set_native_value(2500)

        async def during_get():
            self._on_revision_get(edit_during_window)
            await self.coord.async_set_power_limit(2500)

        async def during_put():
            self._on_settings_put(edit_during_window)
            await self.coord.async_set_power_limit(2500)
            self.assertEqual(self.puts, [2500])
            self.coord.api.submit_and_await = self.submit

        async def behind_lock():
            async with self.coord._power_write_lock:
                write = asyncio.create_task(
                    self.coord.async_set_power_limit(2500))
                await asyncio.sleep(0)
                await edit_during_window()
            await write

        for scenario in (during_get, during_put, behind_lock):
            with self.subTest(scenario.__name__):
                self.setUp()
                entity.coordinator = self.coord
                await scenario()
                self.assertEqual(self.watts, [])
                self.assertEqual(self.coord._wear.pending_w, 2500)
                self.coord._arm_flush.assert_called_with(0)
                self.coord.data["settings"]["desired_revision"] = 1
                await self.coord._flush_pending(None)
                self.assertEqual(self.watts, [2500])

    async def test_operator_edit_inside_deadband_is_written_exactly(self):
        await self.coord.async_set_power_limit(2500, user_initiated=True)
        self.now = 10
        await self.coord.async_set_power_limit(2510, user_initiated=True)
        self.assertEqual(self.watts, [2500])  # still spaced for flash wear
        self.now = 61
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2500, 2510])
        # The same value again is already in force: no flash write.
        self.now = 130
        await self.coord.async_set_power_limit(2510, user_initiated=True)
        self.assertEqual(self.watts, [2500, 2510])
        # A zone target inside the deadband is still suppressed.
        self.now = 200
        await self.coord.async_set_power_limit(2500)
        self.assertEqual(self.watts, [2500, 2510])

    async def test_operator_edit_ignores_snapshot_older_than_last_write(self):
        # 1,500 W was written but no poll has landed since, so the snapshot
        # still claims 3,762 W. Restoring 3,762 W must really be written.
        async def submit(_method, _path, payload, **_):
            self.watts.append(payload["power_limit_w"])
            return {}

        self.coord.api.submit_and_await = submit
        await self.coord.async_set_power_limit(1500)
        self.now = 61
        await self.coord.async_set_power_limit(3762, user_initiated=True)
        self.assertEqual(self.watts, [1500, 3762])

    # ---- RO-4 lock / await race regressions --------------------------------
    def _expire_session(self, during_login):
        """Real admin client whose first settings PUT meets an expired session."""
        async def transport(method, path, *, json_body=None, headers=None):
            self.assertEqual((method, path), ("PUT", "/v1/settings"))
            self.puts.append(json_body["power_limit_w"])
            return TransportResponse(401 if len(self.puts) == 1 else 200, {})

        async def login_admin(**_):
            await during_login()

        self.puts = []
        self.coord.api = ApiClient(transport, tier="admin", password="pw")
        self.coord.api._logged_in = True
        self.coord.api.login_admin = login_admin

    async def _supersede(self):
        self.coord.cancel_zone_power_write()

    async def _open_window(self):
        self._window(2000)

    async def test_revoked_zone_write_is_not_replayed_after_relogin(self):
        for name in ("async_set_power_limit", "async_apply_limit_now"):
            for revoke, result in ((self._supersede, None),
                                   (self._open_window, False)):
                with self.subTest(name, revoke=revoke.__name__):
                    self.setUp()
                    self._expire_session(revoke)
                    written = await getattr(self.coord, name)(3000)
                    self.assertEqual(self.puts, [3000])  # the 401 only
                    if name == "async_apply_limit_now":
                        self.assertIs(written, result)
                    self.assertIsNone(self.coord._wear.last_sent_w)
                    self.assertIsNone(self.coord._wear.pending_w)
                    self.assertIsNone(self.coord._wear.retry_after)
                    self.assertFalse(self.coord._wear._in_flight)
                    self.coord._arm_flush.assert_not_called()

    async def test_valid_write_is_replayed_once_after_relogin(self):
        async def nothing():
            pass

        for during_login, user in ((nothing, False), (self._open_window, True)):
            with self.subTest(user_initiated=user):
                self.setUp()
                self._expire_session(during_login)
                await self.coord.async_set_power_limit(
                    3000, user_initiated=user)
                self.assertEqual(self.puts, [3000, 3000])
                self.assertEqual(self.coord._wear.last_sent_w, 3000)

    async def test_revocation_during_failure_refresh_arms_no_retry(self):
        for name in ("async_set_power_limit", "async_apply_limit_now"):
            for revoke in (self._supersede, self._open_window):
                with self.subTest(name, revoke=revoke.__name__):
                    self.setUp()
                    self._fail_settings_writes()
                    self.coord.async_request_refresh = revoke
                    self.assertFalse(await getattr(self.coord, name)(3000))
                    self.assertIsNone(self.coord._wear.pending_w)
                    self.assertIsNone(self.coord._wear.retry_after)
                    self.coord._arm_flush.assert_not_called()

    async def test_revocation_during_failure_refresh_keeps_operator_edit(self):
        async def edit_then_revoke():
            await self.coord.async_set_power_limit(2500, user_initiated=True)
            self.coord.cancel_zone_power_write()

        self._fail_settings_writes()
        self.coord.async_request_refresh = edit_then_revoke
        await self.coord.async_set_power_limit(3000)
        self.assertEqual(self.coord._wear.pending_w, 2500)
        self.assertTrue(self.coord._pending_user_initiated)
        self.coord.async_request_refresh = AsyncMock()
        self.coord.api.submit_and_await = self.submit
        self.now = 15
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [2500])

    async def test_failed_operator_edit_survives_revocation_during_refresh(self):
        self._fail_settings_writes()
        self.coord.async_request_refresh = self._supersede
        await self.coord.async_set_power_limit(3000, user_initiated=True)
        self.assertEqual(self.coord._wear.pending_w, 3000)
        self.coord._arm_flush.assert_called_once_with(15.0)

    async def test_superseded_reduction_never_parks_a_windowed_miner(self):
        mac = self.coord.stable_id

        def lose_snapshot():
            self.coord.data = None

        async def behind_lock(refuse):
            async with self.coord._power_write_lock:
                await self.zone._dispatch([MinerCommand(mac, watts=1500)],
                                          {mac: self.coord},
                                          over_cap={mac: 3762})
                reduce = asyncio.create_task(self.tasks.pop())
                await asyncio.sleep(0)
                self.coord.cancel_zone_power_write()  # the next control tick
                refuse()
            await reduce

        async def during_revision_get(refuse):
            async def supersede():
                self.coord.cancel_zone_power_write()
                refuse()

            self._on_revision_get(supersede)
            await self.zone._dispatch([MinerCommand(mac, watts=1500)],
                                      {mac: self.coord}, over_cap={mac: 3762})
            await self.drain()

        for scenario, refuse in (
                (behind_lock, lambda: self._window(2000)),
                (behind_lock, lose_snapshot),
                (during_revision_get, lambda: self._window(2000))):
            with self.subTest(scenario.__name__):
                self.setUp()
                await scenario(refuse)
                self.assertEqual(self.watts, [])
                self.assertEqual(self.levels, [])  # superseded: not parked

    async def _reduce_with_failure(self, fail, during):
        """Dispatch an over-cap reduction whose write fails after ``during``."""
        results = []
        apply_now = self.coord.async_apply_limit_now

        async def record(*args, **kwargs):
            results.append(await apply_now(*args, **kwargs))
            return results[-1]

        self.coord.async_apply_limit_now = record
        fail(during)
        mac = self.coord.stable_id
        await self.zone._dispatch([MinerCommand(mac, watts=1500)],
                                  {mac: self.coord}, over_cap={mac: 3762})
        await self.drain()
        self.assertEqual(self.watts, [])
        self.assertFalse(self.coord._wear._in_flight)
        return results

    def _presend_failures(self):
        def get_unreachable(during):
            self._on_revision_get(during, error=CannotConnect("down"))

        def get_refused(during):
            self._on_revision_get(during, error=BridgeOSApiError("HTTP 500"))

        def get_without_revision(during):
            self._on_revision_get(during, body={"power_limit_w": 3762})

        def login_unreachable(during):
            async def login_admin(**_):
                await during()
                raise CannotConnect("down")

            # No transport: sending the PUT itself would blow up.
            client = ApiClient(None, tier="admin", password="pw")
            client.login_admin = login_admin

            async def submit(method, path, payload, **kwargs):
                if path == "/v1/settings":
                    return await client.submit_and_await(
                        method, path, payload, **kwargs)
                return await self.submit(method, path, payload)

            self.coord.api.submit_and_await = submit

        return (get_unreachable, get_refused, get_without_revision,
                login_unreachable)

    async def test_superseded_presend_failure_never_parks_a_windowed_miner(self):
        async def supersede():
            self.coord.cancel_zone_power_write()
            self._window(2000)

        for fail in self._presend_failures():
            with self.subTest(fail.__name__):
                self.setUp()
                self.assertEqual(
                    await self._reduce_with_failure(fail, supersede), [None])
                self.assertEqual(self.levels, [])  # superseded: not parked
                self.assertIsNone(self.coord._wear.pending_w)
                self.assertIsNone(self.coord._wear.retry_after)
                self.coord._arm_flush.assert_not_called()

    async def test_current_presend_failure_still_parks(self):
        async def nothing():
            pass

        for fail in self._presend_failures():
            with self.subTest(fail.__name__):
                self.setUp()
                self.assertEqual(
                    await self._reduce_with_failure(fail, nothing), [False])
                self.assertEqual(self.levels, ["off"])

    async def test_failed_put_still_parks_even_when_superseded(self):
        async def nothing():
            pass

        async def supersede():
            self.coord.cancel_zone_power_write()
            self._window(2000)

        for during in (nothing, supersede):
            with self.subTest(during.__name__):
                self.setUp()
                self.assertEqual(await self._reduce_with_failure(
                    self._on_settings_put, during), [False])
                self.assertEqual(self.puts, [1500])
                self.assertEqual(self.levels, ["off"])

    async def test_window_refusing_a_current_reduction_still_parks(self):
        mac = self.coord.stable_id
        await self.zone._dispatch([MinerCommand(mac, watts=1500)],
                                  {mac: self.coord}, over_cap={mac: 3762})
        self._window(2000)
        await self.drain()
        self.assertEqual(self.watts, [])
        self.assertEqual(self.levels, ["off"])

    async def _edit_behind_reduction(self, *edits):
        """Make ``edits`` while a 1,500 W reduction is being written at t=0."""
        writes = []

        async def edit():
            for watts, user in edits:
                writes.append(asyncio.create_task(
                    self.coord.async_set_power_limit(
                        watts, user_initiated=user)))
                await asyncio.sleep(0)

        self._on_settings_put(edit, fail=False)
        self.assertTrue(await self.coord.async_apply_limit_now(1500))
        await asyncio.gather(*writes)
        self.coord.api.submit_and_await = self.submit

    async def test_write_behind_immediate_reduction_waits_out_wear(self):
        for watts, user in ((1510, True), (1800, False)):
            with self.subTest(user_initiated=user):
                self.setUp()
                await self._edit_behind_reduction((watts, user))
                self.assertEqual(self.watts, [1500])
                self.assertEqual(self.coord._wear.pending_w, watts)
                self.assertIs(self.coord._pending_user_initiated, user)
                self.assertFalse(self.coord._wear._in_flight)
                self.coord._arm_flush.assert_called_with(60)
                self.now = 59
                await self.coord._flush_pending(None)
                self.assertEqual(self.watts, [1500])
                self.now = 60
                await self.coord._flush_pending(None)
                self.assertEqual(self.watts, [1500, watts])

    async def test_newer_edit_behind_immediate_reduction_wins(self):
        await self._edit_behind_reduction((1510, True), (1700, True))
        self.assertEqual(self.watts, [1500])
        self.now = 60
        await self.coord._flush_pending(None)
        self.assertEqual(self.watts, [1500, 1700])

    async def test_edit_matching_immediate_reduction_needs_no_write(self):
        await self._edit_behind_reduction((1500, True))
        self.assertEqual(self.watts, [1500])
        self.assertIsNone(self.coord._wear.pending_w)
