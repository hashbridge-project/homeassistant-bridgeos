"""Pure-Python schedule tests: no Home Assistant required.

Covers the ``api_core`` schedule client methods (driven by a fake transport),
the ``schedules`` state extractor across every documented hold/power-window
case, and the read-modify-write rule helpers.
"""

import unittest

from custom_components.bridgeos.api_core import (
    AUTH_TIER_ADMIN,
    AUTH_TIER_OPEN_READ,
    AUTH_TIER_VIEWER,
    ApiClient,
    BridgeOSApiError,
    ScheduleValidationError,
    TransportResponse,
)
from custom_components.bridgeos.schedules import (
    ScheduleError,
    delete_rule,
    extract_schedule_state,
    next_free_rule_id,
    schedules_body,
    upsert_rule,
)


async def _no_sleep(_delay):
    return None


def _admin_client(transport):
    client = ApiClient(transport, tier=AUTH_TIER_ADMIN, password="pw",
                       sleep=_no_sleep)
    # Skip the SCRAM handshake: the fake transport answers writes directly.
    client._logged_in = True
    return client


SAMPLE_DOC = {
    "revision": 7,
    "enabled": True,
    "tz": "CST6CDT,M3.2.0,M11.1.0",
    "fallback_on_unsynced_clock": "run_base_target",
    "safe_cap_w": None,
    "resume_bypass_delay": False,
    "rules": [
        {"id": 1, "enabled": True, "name": "Weekday peak", "days": 31,
         "start": "16:00", "end": "21:00",
         "action": {"kind": "idle_pause", "level": "off"}},
        {"id": 2, "enabled": True, "name": "Night", "days": 127,
         "start": "23:00", "end": "06:00",
         "action": {"kind": "power_cap_w", "watts": 5000}},
    ],
    "status": {
        "clock": {"state": "synced", "basis": "adjtimex",
                  "last_sync_unix": 1795000000},
        "document_state": "loaded",
        "evaluating": True,
        "active_rule": 2,
        "effective_action": {"kind": "power_cap_w", "watts": 5000},
        "power_window_w": 5000,
        "next_transitions": [{"at_unix": 1795030800, "rule": 2, "to": "run"}],
    },
}


class ApiScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_schedules_returns_document(self):
        async def transport(method, path, *, json_body=None, headers=None):
            self.assertEqual((method, path), ("GET", "/v1/schedules"))
            return TransportResponse(200, SAMPLE_DOC)

        client = ApiClient(transport, tier=AUTH_TIER_VIEWER, viewer_key="k")
        self.assertEqual(await client.fetch_schedules(), SAMPLE_DOC)

    async def test_fetch_schedules_open_read_returns_none(self):
        async def transport(method, path, *, json_body=None, headers=None):
            raise AssertionError("open-read must not request /v1/schedules")

        client = ApiClient(transport, tier=AUTH_TIER_OPEN_READ)
        self.assertIsNone(await client.fetch_schedules())

    async def test_fetch_schedules_404_marks_unsupported(self):
        calls = []

        async def transport(method, path, *, json_body=None, headers=None):
            calls.append(path)
            return TransportResponse(404, {})

        client = ApiClient(transport, tier=AUTH_TIER_VIEWER, viewer_key="k")
        self.assertIsNone(await client.fetch_schedules())
        self.assertIsNone(await client.fetch_schedules())
        self.assertEqual(len(calls), 1)  # second call short-circuits

    async def test_validate_strips_revision_and_status(self):
        captured = {}

        async def transport(method, path, *, json_body=None, headers=None):
            self.assertEqual((method, path),
                             ("POST", "/v1/schedules/validate"))
            captured["body"] = json_body
            return TransportResponse(200, {"valid": True, "findings": []})

        client = _admin_client(transport)
        result = await client.validate_schedules(SAMPLE_DOC)
        self.assertTrue(result["valid"])
        body = captured["body"]
        self.assertNotIn("revision", body)
        self.assertNotIn("status", body)
        self.assertNotIn("expected_revision", body)
        self.assertEqual(body["enabled"], True)
        self.assertEqual(body["tz"], SAMPLE_DOC["tz"])
        self.assertEqual(body["rules"], SAMPLE_DOC["rules"])

    async def test_validate_invalid_raises_with_findings(self):
        findings = [{"code": "overlap", "message": "rules 1 and 2 overlap"}]

        async def transport(method, path, *, json_body=None, headers=None):
            return TransportResponse(200, {"valid": False, "findings": findings})

        client = _admin_client(transport)
        with self.assertRaises(ScheduleValidationError) as ctx:
            await client.validate_schedules(SAMPLE_DOC)
        self.assertEqual(ctx.exception.findings, findings)
        self.assertIn("overlap", str(ctx.exception))

    async def test_put_schedules_commits_job_with_expected_revision(self):
        captured = {}

        async def transport(method, path, *, json_body=None, headers=None):
            if (method, path) == ("PUT", "/v1/schedules"):
                captured["body"] = json_body
                return TransportResponse(202, {
                    "instance": "miner", "request_id": "r1",
                    "status": "accepted", "terminal": False})
            if method == "GET" and path.startswith("/v1/jobs/"):
                return TransportResponse(200, {"status": "desired_saved",
                                               "terminal": True})
            raise AssertionError((method, path))

        client = _admin_client(transport)
        job = await client.put_schedules(SAMPLE_DOC, expected_revision=7)
        self.assertEqual(job["status"], "desired_saved")
        self.assertEqual(captured["body"]["expected_revision"], 7)
        self.assertNotIn("status", captured["body"])

    async def test_put_schedules_revision_conflict_surfaces_reason(self):
        async def transport(method, path, *, json_body=None, headers=None):
            if (method, path) == ("PUT", "/v1/schedules"):
                return TransportResponse(202, {
                    "instance": "miner", "request_id": "r1",
                    "status": "accepted", "terminal": False})
            return TransportResponse(200, {
                "status": "rejected", "terminal": True,
                "reason": "revision_conflict"})

        client = _admin_client(transport)
        with self.assertRaises(BridgeOSApiError) as ctx:
            await client.put_schedules(SAMPLE_DOC, expected_revision=1)
        self.assertEqual(getattr(ctx.exception, "reason", None),
                         "revision_conflict")

    async def test_skip_schedule_success_and_no_active_window(self):
        outcome = {"status": "updated", "reason": "skipped"}

        async def transport(method, path, *, json_body=None, headers=None):
            if (method, path) == ("POST", "/v1/schedules:skip"):
                self.assertEqual(json_body, {})
                return TransportResponse(202, {
                    "instance": "miner", "request_id": "r1",
                    "status": "accepted", "terminal": False})
            return TransportResponse(200, {**outcome, "terminal": True})

        client = _admin_client(transport)
        job = await client.skip_schedule()
        self.assertEqual(job["reason"], "skipped")

        outcome.clear()
        outcome.update(status="rejected", reason="no_active_window")
        with self.assertRaises(BridgeOSApiError) as ctx:
            await client.skip_schedule()
        self.assertEqual(getattr(ctx.exception, "reason", None),
                         "no_active_window")


class ExtractScheduleStateTests(unittest.TestCase):
    def test_missing_document_is_unavailable(self):
        state = extract_schedule_state({"curtail": {"level": "none"}})
        self.assertFalse(state.available)
        self.assertFalse(state.schedule_paused)
        self.assertIsNone(state.power_window_w)
        self.assertIsNone(state.status)

    def test_power_window_running(self):
        state = extract_schedule_state({"schedules_doc": SAMPLE_DOC,
                                        "curtail": {"level": "none"}})
        self.assertTrue(state.available)
        self.assertTrue(state.enabled)
        self.assertFalse(state.schedule_paused)
        self.assertEqual(state.power_window_w, 5000)
        self.assertEqual(state.status, "power_window")
        self.assertEqual(state.active_rule_id, 2)
        self.assertEqual(state.active_rule_name, "Night")
        self.assertEqual(state.next_transition_unix, 1795030800)

    def test_idle_pause_is_paused(self):
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": True,
            "active_rule": 1,
            "effective_action": {"kind": "idle_pause", "level": "off"}}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertTrue(state.schedule_paused)
        self.assertIsNone(state.power_window_w)
        self.assertEqual(state.status, "paused")
        self.assertEqual(state.active_rule_name, "Weekday peak")

    def test_curtail_source_schedule_is_paused(self):
        doc = {**SAMPLE_DOC, "status": {"clock": {"state": "synced"}}}
        state = extract_schedule_state({
            "schedules_doc": doc,
            "curtail": {"level": "off", "source": "schedule"}})
        self.assertTrue(state.schedule_paused)
        self.assertEqual(state.status, "paused")

    def test_latch_hold_schedule_off_is_paused(self):
        doc = {**SAMPLE_DOC, "status": {"clock": {"state": "synced"}}}
        state = extract_schedule_state({
            "schedules_doc": doc,
            "curtail": {"level": "off", "source": "operator"},
            "latch_doc": {"latched": True, "reason": "schedule_off"}})
        self.assertTrue(state.schedule_paused)

    def test_unsynced_hold_paused_fallback(self):
        doc = {**SAMPLE_DOC,
               "fallback_on_unsynced_clock": "hold_paused",
               "status": {"clock": {"state": "unsynced"}, "evaluating": False}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertTrue(state.schedule_paused)
        self.assertEqual(state.clock_state, "unsynced")

    def test_unsynced_safe_cap_is_power_window(self):
        doc = {**SAMPLE_DOC,
               "fallback_on_unsynced_clock": "stay_at_safe_cap",
               "safe_cap_w": 3000,
               "status": {"clock": {"state": "unsynced"},
                          "power_window_w": None}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertFalse(state.schedule_paused)
        self.assertEqual(state.power_window_w, 3000)
        self.assertEqual(state.status, "power_window")

    def test_suppressed_and_skipped_and_disabled(self):
        base_status = {"clock": {"state": "synced"}, "active_rule": 2,
                       "effective_action": {"kind": "power_cap_w",
                                             "watts": 5000},
                       "power_window_w": 5000}
        suppressed = extract_schedule_state({"schedules_doc": {
            **SAMPLE_DOC, "status": {**base_status, "suppressed_by": "safety"}}})
        self.assertEqual(suppressed.status, "suppressed")
        self.assertIsNone(suppressed.power_window_w)
        self.assertFalse(suppressed.schedule_paused)

        skipped = extract_schedule_state({"schedules_doc": {
            **SAMPLE_DOC, "status": {"clock": {"state": "synced"},
                                     "skip_until_unix": 1795031111}}})
        self.assertEqual(skipped.status, "skipped")
        self.assertEqual(skipped.skip_until_unix, 1795031111)

        disabled = extract_schedule_state({"schedules_doc": {
            **SAMPLE_DOC, "enabled": False}})
        self.assertEqual(disabled.status, "disabled")
        self.assertFalse(disabled.schedule_paused)


class RuleHelperTests(unittest.TestCase):
    def test_schedules_body_drops_server_owned_keys(self):
        body = schedules_body(SAMPLE_DOC)
        self.assertNotIn("revision", body)
        self.assertNotIn("status", body)
        self.assertEqual(body["rules"], SAMPLE_DOC["rules"])

    def test_schedules_body_defaults_rules(self):
        self.assertEqual(schedules_body({"enabled": True})["rules"], [])
        self.assertEqual(schedules_body(None), {"rules": []})

    def test_next_free_rule_id(self):
        self.assertEqual(next_free_rule_id([{"id": 1}, {"id": 3}]), 2)
        self.assertEqual(next_free_rule_id([]), 1)
        with self.assertRaises(ScheduleError):
            next_free_rule_id([{"id": i} for i in range(1, 33)])

    def test_upsert_replaces_by_id(self):
        rules = [dict(r) for r in SAMPLE_DOC["rules"]]
        new_rules, rid = upsert_rule(rules, {"id": 2, "name": "Night (new)"})
        self.assertEqual(rid, 2)
        self.assertEqual(len(new_rules), 2)
        self.assertEqual(new_rules[1]["name"], "Night (new)")
        # The source list is not mutated.
        self.assertEqual(rules[1]["name"], "Night")

    def test_upsert_appends_and_assigns_id(self):
        new_rules, rid = upsert_rule(
            [{"id": 1}], {"name": "Morning", "days": 1})
        self.assertEqual(rid, 2)
        self.assertEqual(new_rules[-1]["id"], 2)

    def test_upsert_rejects_bad_id(self):
        with self.assertRaises(ScheduleError):
            upsert_rule([], {"id": 0})
        with self.assertRaises(ScheduleError):
            upsert_rule([], {"id": "x"})

    def test_delete_rule(self):
        rules = [dict(r) for r in SAMPLE_DOC["rules"]]
        new_rules, removed = delete_rule(rules, 1)
        self.assertTrue(removed)
        self.assertEqual([r["id"] for r in new_rules], [2])
        _, missing = delete_rule(rules, 99)
        self.assertFalse(missing)


if __name__ == "__main__":
    unittest.main()
