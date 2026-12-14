"""Zone integration regressions. Run with Home Assistant Core installed."""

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
from custom_components.bridgeos.api_core import ApiClient, BridgeOSJobError
from custom_components.bridgeos.schedules import ScheduleError
from custom_components.bridgeos.const import (
    DOMAIN,
    POLICY_DROP_TO_MIN,
    POLICY_HOLD_LAST,
    PRESET_ECO,
    REGULATION_THROTTLE_ONLY,
    REGULATION_THROTTLE_THEN_CURTAIL,
    ZONE_PLATFORMS,
)
from custom_components.bridgeos.coordinator import BridgeOSDataCoordinator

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

    async def submit(self, method, path, payload):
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
            async_set_power_limit=AsyncMock(),
        )
        self.hass.data[DOMAIN]["second"] = SimpleNamespace(coordinator=second)
        await self.tick(60, 19)
        self.assertEqual(budget.native_max_value, 7524)
        self.assertEqual(self.zone.demand_w, 5000)
        self.assertEqual(self.watts, [2500])
        second.async_set_power_limit.assert_awaited_once_with(2500)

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
