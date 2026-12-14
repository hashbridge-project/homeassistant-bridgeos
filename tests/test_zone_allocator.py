"""Pure thermostat and staging tests."""

import unittest

from custom_components.bridgeos.zone_allocator import (
    MinerInfo,
    MinerCommand,
    PIThermostat,
    ZoneAllocator,
)


class AllocatorTests(unittest.TestCase):
    def test_saturation_preserves_learned_load(self):
        pi = PIThermostat(1254, 2, 3762, integral=1400)
        self.assertEqual(pi.compute(35, 19, 60), 3762)
        self.assertEqual(pi.integral, 1400)
        self.assertEqual(pi.compute(22, 22, 60), 1400)
        self.assertEqual(pi.compute(19, 35, 60), 0)
        self.assertEqual(pi.integral, 1400)

    def test_clear_only_off_dwell(self):
        allocator = ZoneAllocator()
        members = [MinerInfo(str(i), True, 1000, 3762, True) for i in range(2)]
        allocator.allocate(7524, members, 0)
        allocator.allocate(1000, members, 1)
        self.assertFalse(allocator._can_turn_on("1", 2))
        allocator.clear_off_dwell(2)
        self.assertTrue(allocator._can_turn_on("1", 2))
        self.assertFalse(allocator._can_turn_off("0", 2))

    def test_parallel_throttling_then_staging(self):
        allocator = ZoneAllocator()
        members = [MinerInfo(str(i), True, 1000, 3762, False) for i in range(3)]
        for seconds, demand, count in ((0, 11286, 3), (60, 3000, 3),
                                       (120, 2000, 2), (180, 1000, 1)):
            commands = allocator.allocate(demand, members, seconds)
            limits = [c.watts for c in commands if c.watts is not None]
            self.assertEqual(limits, [demand / count] * count)


class ScheduleAwareAllocatorTests(unittest.TestCase):
    def _cmd(self, commands, mac):
        for c in commands:
            if c.mac == mac:
                return c
        return None

    def test_schedule_paused_excluded_from_capacity_and_wakes(self):
        allocator = ZoneAllocator()
        members = [
            MinerInfo("a", True, 1000, 3000, True),
            MinerInfo("b", True, 1000, 3000, True, schedule_paused=True),
        ]
        commands = allocator.allocate(4000, members, 0, cap_w=6000)
        # The paused miner is never woken and is not in the active set.
        self.assertIsNone(self._cmd(commands, "b"))
        self.assertNotIn("b", allocator.active_macs())
        woken = self._cmd(commands, "a")
        self.assertTrue(woken.wake)
        self.assertEqual(woken.watts, 3000)

    def test_pause_drops_running_miner_from_active_set(self):
        allocator = ZoneAllocator()
        running = [MinerInfo("a", True, 1000, 3000, False)]
        allocator.allocate(2000, running, 0, cap_w=3000)
        self.assertIn("a", allocator.active_macs())
        # The miner's own schedule now pauses it while still live-hashing.
        paused = [MinerInfo("a", True, 1000, 3000, False, schedule_paused=True)]
        commands = allocator.allocate(2000, paused, 60, cap_w=3000)
        # It leaves the active set (so the zone cancels its stagger) and the
        # allocator does NOT issue a PUT/park for it -- the firmware owns it.
        self.assertNotIn("a", allocator.active_macs())
        self.assertEqual(commands, [])

    def test_force_off_still_parks_live_hashing_paused_miner(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("a", True, 1000, 3000, False, schedule_paused=True)]
        commands = allocator.force_off(members, 0)
        self.assertEqual(commands, [MinerCommand(mac="a", park=True)])

    def test_schedule_power_pinned_emits_none_and_splits_remainder(self):
        allocator = ZoneAllocator()
        members = [
            MinerInfo("p", True, 1000, 3000, False, schedule_power_w=1500),
            MinerInfo("f", True, 1000, 3000, False),
        ]
        commands = allocator.allocate(4000, members, 0, cap_w=6000)
        pinned = self._cmd(commands, "p")
        flex = self._cmd(commands, "f")
        # The pinned miner never receives a PUT /v1/settings watt write.
        self.assertIsNotNone(pinned)
        self.assertIsNone(pinned.watts)
        self.assertFalse(pinned.park)
        # The remaining demand (4000 - 1500) goes to the flexible miner.
        self.assertEqual(flex.watts, 2500)

    def test_schedule_power_pinned_waking_keeps_watts_none(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("p", True, 1000, 3000, True, schedule_power_w=1500)]
        commands = allocator.allocate(2000, members, 0, cap_w=6000)
        pinned = self._cmd(commands, "p")
        self.assertTrue(pinned.wake)
        self.assertIsNone(pinned.watts)

    def test_schedule_power_over_cap_is_parked(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("p", True, 1000, 3000, False, schedule_power_w=5000)]
        # A 5,000 W night window cannot fit the 4,000 W zone breaker cap.
        commands = allocator.allocate(6000, members, 0, cap_w=4000)
        parked = self._cmd(commands, "p")
        self.assertTrue(parked.park)
