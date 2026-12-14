"""Pure thermostat and staging tests."""

import unittest

from custom_components.bridgeos.zone_allocator import (
    MinerInfo,
    MinerCommand,
    PIThermostat,
    ZoneAllocator,
    live_over_cap,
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

    def test_fractional_pinned_watts_rounded_up_rejected_under_cap(self):
        # RO-1: a 1,500.9 W window must be accounted at ceil=1,501 W and shed
        # under a 1,500 W cap, never floored to 1,500 W and admitted.
        allocator = ZoneAllocator()
        members = [MinerInfo("p", True, 1000, 3000, False,
                             schedule_power_w=1500.9)]
        commands = allocator.allocate(6000, members, 0, cap_w=1500)
        self.assertTrue(self._cmd(commands, "p").park)
        # The same window fits a 1,501 W cap (rounded up, not down).
        allocator2 = ZoneAllocator()
        commands2 = allocator2.allocate(6000, members, 0, cap_w=1501)
        self.assertFalse(bool(self._cmd(commands2, "p").park))

    def test_non_finite_or_nonpositive_schedule_power_is_not_pinned(self):
        # RO-1: inf/nan/<=0 schedule_power_w must never reach ceil()/int() and
        # raise -- such a miner is treated as an ordinary flexible unit.
        for bad in (float("inf"), float("nan"), 0, -5):
            allocator = ZoneAllocator()
            members = [MinerInfo("a", True, 1000, 2000, False,
                                 schedule_power_w=bad)]
            commands = allocator.allocate(1500, members, 0, cap_w=3000)
            cmd = self._cmd(commands, "a")
            with self.subTest(bad=bad):
                self.assertIsNotNone(cmd)
                # A flexible miner receives a real watt target (not pinned None).
                self.assertIsNotNone(cmd.watts)

    def test_hold_min_parks_pinned_and_sheds_flex_over_cap(self):
        # RO-1 sensor-loss (DROP_TO_MIN): a running firmware-pinned miner cannot
        # be throttled to min, so it is parked; flexible miners are held at
        # min_w only while the running floor fits the cap.
        allocator = ZoneAllocator()
        members = [
            MinerInfo("p", True, 1000, 3000, False, schedule_power_w=3000),
            MinerInfo("f1", True, 1000, 2000, False),
            MinerInfo("f2", True, 1000, 2000, False),
        ]
        commands = allocator.hold_min(members, 0, cap_w=1500)
        by = {c.mac: c for c in commands}
        self.assertEqual(by["f1"].watts, 1000)   # first flex held at min
        self.assertTrue(by["f2"].park)           # second flex over cap -> shed
        self.assertTrue(by["p"].park)            # pinned, uncontrollable -> shed
        self.assertFalse(by["f1"].park)

    def test_hold_min_without_cap_holds_flex_at_min(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("f", True, 1000, 2000, False)]
        commands = allocator.hold_min(members, 0)
        self.assertEqual(commands, [MinerCommand(mac="f", watts=1000)])

    def test_shed_over_cap_parks_pinned_first_until_within_cap(self):
        # RO-1 hold-last: a lowered cap sheds the pinned (uncontrollable) draw
        # first, leaving the flexible miner (within cap) running.
        allocator = ZoneAllocator()
        members = [
            MinerInfo("p", True, 3000, 3000, False, schedule_power_w=3000),
            MinerInfo("f", True, 1000, 2000, False, desired_w=1500),
        ]
        self.assertEqual(allocator.shed_over_cap(members, 0, 6000), [])
        commands = allocator.shed_over_cap(members, 60, 1500)
        self.assertEqual([c.mac for c in commands], ["p"])
        self.assertTrue(commands[0].park)

    def test_force_off_parks_reachable_miner_missing_bounds(self):
        # RO-1: a hard safety park needs no watt bounds. A reachable miner whose
        # selectable bounds are missing (healthy=False) is STILL parked.
        allocator = ZoneAllocator()
        members = [MinerInfo("a", False, 0.0, 0.0, False, reachable=True)]
        self.assertEqual(allocator.force_off(members, 0),
                         [MinerCommand(mac="a", park=True)])

    def test_force_off_skips_unreachable_miner(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("a", False, 0.0, 0.0, False, reachable=False)]
        self.assertEqual(allocator.force_off(members, 0), [])

    def test_hold_min_parks_running_miner_without_bounds(self):
        # RO-2: a reachable miner with no usable bounds cannot be throttled to
        # min_w, so it is parked rather than left drawing unknown watts blind.
        def hold(**kw):
            member = MinerInfo("a", False, 0.0, 0.0, **kw)
            return ZoneAllocator().hold_min([member], 0, cap_w=5000)

        self.assertEqual(hold(curtailed=False),
                         [MinerCommand(mac="a", park=True)])
        self.assertEqual(hold(curtailed=True), [])
        self.assertEqual(hold(curtailed=False, reachable=False), [])

    def test_live_over_cap_sums_running_members(self):
        # RO-2: the cap is a zone total, so two limits that each fit can
        # still breach it together. Parked and latched members draw nothing.
        members = [
            MinerInfo("a", True, 1000, 3000, False, desired_w=1400),
            MinerInfo("b", True, 1000, 3000, False, desired_w=1300),
            MinerInfo("c", True, 1000, 3000, True, desired_w=3000),
            MinerInfo("d", False, 1000, 3000, False, desired_w=3000),
        ]
        self.assertEqual(live_over_cap(members, 2700), {})
        self.assertEqual(live_over_cap(members, 2500), {"a": 1400, "b": 1300})

    def test_live_over_cap_measured_draw(self):
        # A known limit governs normally; the measured draw stands in when the
        # limit is unknown, and is always considered when asked for.
        known = [MinerInfo("a", True, 1000, 3000, False, desired_w=1400,
                           draw_w=2000)]
        unknown = [MinerInfo("a", True, 1000, 3000, False, draw_w=2000)]
        self.assertEqual(live_over_cap(known, 1500), {})
        self.assertEqual(live_over_cap(known, 1500, measured=True), {"a": 2000})
        self.assertEqual(live_over_cap(unknown, 1500), {"a": 2000})

    def test_abandoned_start_is_eligible_again_immediately(self):
        allocator = ZoneAllocator()
        members = [MinerInfo("a", True, 1000, 3000, True)]
        self.assertTrue(allocator.allocate(1500, members, 0)[0].wake)
        self.assertFalse(allocator.allocate(1500, members, 15)[0].wake)
        allocator.abandon_start("a", 16)
        self.assertNotIn("a", allocator.active_macs())
        self.assertTrue(allocator.allocate(1500, members, 30)[0].wake)

    def test_hold_min_acts_on_live_miner_after_failed_park(self):
        # RO-3: the park failed, so the miner is still hashing although the
        # allocator tracks it as off for the reconcile grace.
        live = [MinerInfo("a", True, 1000, 3000, False, desired_w=3000)]
        for cap, expected in ((1500, MinerCommand("a", watts=1000)),
                              (900, MinerCommand("a", park=True))):
            with self.subTest(cap=cap):
                allocator = ZoneAllocator()
                allocator.force_off(live, 0)
                self.assertNotIn("a", allocator.active_macs())
                self.assertEqual(allocator.hold_min(live, 15, cap_w=cap),
                                 [expected])
                # A park that keeps failing is retried every tick.
                self.assertEqual(allocator.hold_min(live, 30, cap_w=cap),
                                 [expected])

    def test_hold_min_gives_live_miners_the_cap_first(self):
        # "a" is tracked as on but already parked live; it must not take the
        # headroom of "b", which is really running.
        allocator = ZoneAllocator()
        running = [MinerInfo(m, True, 1000, 3000, False) for m in "ab"]
        allocator.allocate(6000, running, 0)
        allocator._changed_at["a"] = 0
        members = [MinerInfo("a", True, 1000, 3000, True), running[1]]
        self.assertEqual(allocator.hold_min(members, 15, cap_w=1500),
                         [MinerCommand("b", watts=1000),
                          MinerCommand("a", park=True)])
