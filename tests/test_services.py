"""Schedule service regressions. Run with Home Assistant Core installed."""

from importlib.util import find_spec
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if find_spec("homeassistant") is None:
    raise unittest.SkipTest("Install Home Assistant Core to run the service tests")

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.bridgeos import services
from custom_components.bridgeos.const import DOMAIN
from custom_components.bridgeos.coordinator import (
    BridgeOSMinerRuntime,
    BridgeOSZoneRuntime,
)
from custom_components.bridgeos.services import (
    _DELETE_SCHEMA,
    _resolve_coordinators,
    async_setup_services,
)


def _miner_runtime(stable_id="aa:bb:cc", *, read_only=False, recorder=None):
    """A fake admin miner runtime whose coordinator records awaited calls."""
    coord = SimpleNamespace(
        stable_id=stable_id,
        async_set_schedules=_recorder(recorder, "set_schedules"),
        async_upsert_schedule_rule=_recorder(recorder, "upsert"),
        async_delete_schedule_rule=_recorder(recorder, "delete"),
        async_skip_schedule=_recorder(recorder, "skip"),
    )
    return BridgeOSMinerRuntime(coordinator=coord, api=None, mac=stable_id,
                                base_url="", read_only=read_only)


def _recorder(sink, name):
    async def fn(*args, **kwargs):
        if sink is not None:
            sink.append((name, args, kwargs))
    return fn


class AsyncHandlerServiceTests(unittest.IsolatedAsyncioTestCase):
    """The four services must register REAL coroutine handlers.

    A sync ``lambda`` handler fails HA's ``inspect.iscoroutinefunction`` check,
    so HA would call it synchronously and leave the returned coroutine
    unawaited -- the schedule write would silently never run. A blocking
    ``async_call`` proves each handler is awaited and executes its body.
    """

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self._tmp.name)
        await self.hass.async_start()
        self.ran = []
        self.hass.data[DOMAIN] = {
            "entry1": _miner_runtime("aa:bb:cc", recorder=self.ran),
        }
        async_setup_services(self.hass)

    async def asyncTearDown(self):
        await self.hass.async_stop()
        self._tmp.cleanup()

    async def test_all_four_services_await_their_coroutine_body(self):
        target = {"config_entry_id": ["entry1"]}
        await self.hass.services.async_call(
            DOMAIN, "set_schedules",
            {**target, "schedules": {"enabled": True, "rules": []}},
            blocking=True)
        await self.hass.services.async_call(
            DOMAIN, "upsert_schedule_rule",
            {**target, "rule": {"name": "n", "days": 1}}, blocking=True)
        await self.hass.services.async_call(
            DOMAIN, "delete_schedule_rule", {**target, "rule_id": 3},
            blocking=True)
        await self.hass.services.async_call(
            DOMAIN, "skip_schedule", {**target}, blocking=True)

        names = [c[0] for c in self.ran]
        self.assertEqual(names, ["set_schedules", "upsert", "delete", "skip"])
        # The delete handler received the strictly-validated integer rule id.
        delete_call = next(c for c in self.ran if c[0] == "delete")
        self.assertEqual(delete_call[1], (3,))

    async def test_handlers_are_coroutine_functions(self):
        import inspect
        for name in ("set_schedules", "upsert_schedule_rule",
                     "delete_schedule_rule", "skip_schedule"):
            handler = self.hass.services._services[DOMAIN][name].job.target
            with self.subTest(service=name):
                self.assertTrue(inspect.iscoroutinefunction(handler))


class RuleIdValidationTests(unittest.TestCase):
    def test_accepts_int_and_integer_valued_float(self):
        # A NumberSelector may deliver 1.0; accept it by exact value.
        self.assertEqual(_DELETE_SCHEMA({"rule_id": 2})["rule_id"], 2)
        self.assertEqual(_DELETE_SCHEMA({"rule_id": 1.0})["rule_id"], 1)
        self.assertEqual(_DELETE_SCHEMA({"rule_id": 32})["rule_id"], 32)

    def test_rejects_bool_fraction_string_and_out_of_range(self):
        for bad in (True, False, 1.9, 0, 33, -1, "2", None, float("nan")):
            with self.subTest(value=bad):
                with self.assertRaises(vol.Invalid):
                    _DELETE_SCHEMA({"rule_id": bad})


class TargetResolutionTests(unittest.TestCase):
    """A mixed target with a non-miner device must fail, not silently drop it."""

    def _hass(self, store):
        return SimpleNamespace(data={DOMAIN: store})

    def _patch_registries(self, devices):
        fake_dev = SimpleNamespace(async_get=lambda d: devices.get(d))
        fake_ent = SimpleNamespace(async_get=lambda e: None)
        return (patch.object(services.dr, "async_get", return_value=fake_dev),
                patch.object(services.er, "async_get", return_value=fake_ent))

    def test_valid_miner_device_resolves(self):
        runtime = _miner_runtime("m1")
        store = {"m1": runtime}
        devices = {"dev_m1": SimpleNamespace(config_entries={"m1"})}
        p_dev, p_ent = self._patch_registries(devices)
        call = SimpleNamespace(data={"device_id": ["dev_m1"]})
        with p_dev, p_ent:
            coords = _resolve_coordinators(self._hass(store), call)
        self.assertEqual(coords, [runtime.coordinator])

    def test_non_bridgeos_device_mixed_with_miner_raises(self):
        runtime = _miner_runtime("m1")
        store = {"m1": runtime}
        devices = {"dev_m1": SimpleNamespace(config_entries={"m1"}),
                   "dev_other": SimpleNamespace(config_entries={"foreign"})}
        p_dev, p_ent = self._patch_registries(devices)
        call = SimpleNamespace(data={"device_id": ["dev_m1", "dev_other"]})
        with p_dev, p_ent:
            with self.assertRaises(ServiceValidationError):
                _resolve_coordinators(self._hass(store), call)

    def test_zone_device_raises(self):
        zone = BridgeOSZoneRuntime(controller=None, member_entry_ids=[])
        store = {"z1": zone}
        devices = {"dev_z1": SimpleNamespace(config_entries={"z1"})}
        p_dev, p_ent = self._patch_registries(devices)
        call = SimpleNamespace(data={"device_id": ["dev_z1"]})
        with p_dev, p_ent:
            with self.assertRaises(ServiceValidationError) as ctx:
                _resolve_coordinators(self._hass(store), call)
        self.assertIn("zone", str(ctx.exception))

    def test_unknown_device_raises(self):
        p_dev, p_ent = self._patch_registries({})
        call = SimpleNamespace(data={"device_id": ["ghost"]})
        with p_dev, p_ent:
            with self.assertRaises(ServiceValidationError):
                _resolve_coordinators(self._hass({}), call)


if __name__ == "__main__":
    unittest.main()
