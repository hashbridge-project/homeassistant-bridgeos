"""Pure thermostat and staging tests."""

import unittest

from custom_components.bridgeos.zone_allocator import MinerInfo, PIThermostat, ZoneAllocator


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
