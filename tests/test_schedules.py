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
    BridgeOSJobError,
    ScheduleValidationError,
    TransportResponse,
    WriteRevoked,
    job_failed,
    job_is_terminal,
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


class WriteGuardTests(unittest.IsolatedAsyncioTestCase):
    """``before_attempt`` vets every send of a power-limit write."""

    def _client(self, *statuses, logged_in=True, revoke_on_login=False):
        self.sent = []
        self.allowed = True
        replies = list(statuses)

        async def transport(method, path, *, json_body=None, headers=None):
            self.sent.append((method, path))
            return TransportResponse(replies.pop(0), {})

        async def login_admin(**_):
            if revoke_on_login:
                self.allowed = False

        client = _admin_client(transport)
        client._logged_in = logged_in
        client.login_admin = login_admin
        return client

    async def _put(self, client):
        return await client.set_power_limit(
            1, 3000, before_attempt=lambda: self.allowed)

    async def test_revoked_during_relogin_is_not_replayed(self):
        client = self._client(401, 200, revoke_on_login=True)
        with self.assertRaises(WriteRevoked):
            await self._put(client)
        self.assertEqual(self.sent, [("PUT", "/v1/settings")])

    async def test_revoked_during_first_login_is_never_sent(self):
        client = self._client(200, logged_in=False, revoke_on_login=True)
        with self.assertRaises(WriteRevoked):
            await self._put(client)
        self.assertEqual(self.sent, [])

    async def test_still_valid_write_is_replayed_once(self):
        client = self._client(401, 200)
        await self._put(client)
        self.assertEqual(self.sent, [("PUT", "/v1/settings")] * 2)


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

    async def test_async_202_without_pollable_handle_fails_closed(self):
        # RO-1: a 202/Accepted whose body carries no valid instance/request_id
        # is a malformed async acknowledgement. It must NOT be returned as an
        # unpolled success -- the write may never have committed.
        for body in ({}, {"status": "accepted"},
                     {"instance": "miner", "terminal": False},
                     {"request_id": "r1", "status": "pending"}):
            async def transport(method, path, *, json_body=None, headers=None,
                                _b=body):
                return TransportResponse(202, _b)

            client = _admin_client(transport)
            with self.subTest(body=body):
                with self.assertRaises(BridgeOSApiError):
                    await client.submit_and_await("PUT", "/v1/schedules", {})

    async def test_async_non_terminal_body_without_handle_fails_closed(self):
        # Even at a 200, a body that advertises a still-running job but gives no
        # pollable handle is malformed and fails closed.
        async def transport(method, path, *, json_body=None, headers=None):
            return TransportResponse(200, {"status": "running"})

        client = _admin_client(transport)
        with self.assertRaises(BridgeOSApiError):
            await client.submit_and_await("POST", "/v1/schedules:skip", {})

    async def test_sync_200_non_job_body_is_returned_unchanged(self):
        # A synchronous 200 that is not a job at all (e.g. locate) is returned
        # as-is -- the fail-closed guard must not break synchronous writes.
        async def transport(method, path, *, json_body=None, headers=None):
            return TransportResponse(200, {"located": True})

        client = _admin_client(transport)
        result = await client.submit_and_await("POST", "/v1/system:locate", {})
        self.assertEqual(result, {"located": True})

    async def test_terminal_success_without_handle_is_returned(self):
        # A 202 that is already terminally successful (no polling needed) is
        # accepted rather than failed closed.
        async def transport(method, path, *, json_body=None, headers=None):
            return TransportResponse(202, {"status": "applied", "terminal": True})

        client = _admin_client(transport)
        result = await client.submit_and_await("PUT", "/v1/settings", {})
        self.assertEqual(result["status"], "applied")

    # ---- RO-2: async acknowledgements fail closed -------------------------
    async def _submit(self, ack, *jobs):
        """Submit a write answered 202 ``ack``; polls then return ``jobs``."""
        self.polled = []
        pending = list(jobs)

        async def transport(method, path, *, json_body=None, headers=None):
            if method == "PUT":
                return TransportResponse(202, ack)
            self.polled.append(path)
            return TransportResponse(200, pending.pop(0))

        return await _admin_client(transport).submit_and_await(
            "PUT", "/v1/settings", {})

    async def test_202_without_handle_needs_explicit_terminal_success(self):
        for body in ({"status": "queued", "terminal": False},
                     {"status": "queued"},
                     {"status": "applied"},
                     {"status": "applied", "terminal": False},
                     {"terminal": True},
                     {"status": "mystery", "terminal": True},
                     {"instance": True, "request_id": "r1", "status": "queued"},
                     {"job_url": "https://elsewhere/v1/jobs/miner/r1"},
                     {"job": "/v1/jobs/../settings"}):
            with self.subTest(body=body):
                with self.assertRaises(BridgeOSApiError):
                    await self._submit(body)
                self.assertEqual(self.polled, [])

    async def test_202_terminal_refusal_keeps_its_reason(self):
        with self.assertRaises(BridgeOSJobError) as ctx:
            await self._submit({"status": "rejected", "terminal": True,
                                "reason": "revision_conflict"})
        self.assertEqual(ctx.exception.reason, "revision_conflict")

    async def test_202_with_handle_is_polled_whatever_its_status(self):
        done = {"status": "applied", "terminal": True}
        for ack in ({"instance": "miner", "request_id": "r1"},
                    {"instance": "miner", "job_id": "r1", "status": "queued"},
                    {"job_url": "/v1/jobs/miner/r1", "status": "queued"},
                    {"job": "/v1/jobs/miner/r1", "terminal": False}):
            with self.subTest(ack=ack):
                self.assertEqual(await self._submit(ack, done), done)
                self.assertEqual(self.polled, ["/v1/jobs/miner/r1"])

    async def test_explicit_non_terminal_job_keeps_polling(self):
        ack = {"instance": "miner", "request_id": "r1", "status": "accepted"}
        done = {"status": "applied", "terminal": True}
        result = await self._submit(
            ack, {"status": "queued", "terminal": False},
            {"status": "saved", "terminal": False}, done)
        self.assertEqual(result, done)
        self.assertEqual(len(self.polled), 3)

    async def test_unknown_terminal_job_status_is_a_failure(self):
        ack = {"instance": "miner", "request_id": "r1", "status": "accepted"}
        with self.assertRaises(BridgeOSJobError):
            await self._submit(ack, {"status": "mystery", "terminal": True})

    def test_job_state_helpers_fail_closed(self):
        self.assertFalse(job_is_terminal({"status": "queued", "terminal": False}))
        self.assertFalse(job_is_terminal({"status": "applied", "terminal": False}))
        self.assertTrue(job_is_terminal({"status": "applied"}))
        self.assertTrue(job_failed({"status": "mystery", "terminal": True}))
        self.assertTrue(job_failed({"status": "applied", "terminal": False}))
        self.assertTrue(job_failed({"terminal": True}))
        self.assertFalse(job_failed({"status": "applied", "terminal": True}))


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

    def test_missing_document_honours_live_curtail_schedule_off(self):
        # RO-1: GET /v1/schedules temporarily missing, but a live schedule_off
        # curtail hold is in force -- the zone must still see a pause and never
        # resume the miner.
        state = extract_schedule_state(
            {"curtail": {"level": "off", "source": "schedule"}})
        self.assertFalse(state.available)
        self.assertTrue(state.schedule_paused)
        self.assertEqual(state.status, "paused")

    def test_missing_document_honours_live_latch_schedule_off(self):
        state = extract_schedule_state(
            {"curtail": {"level": "off", "source": "operator"},
             "latch_doc": {"latched": True, "hold": {"reason": "schedule_off"}}})
        self.assertFalse(state.available)
        self.assertTrue(state.schedule_paused)
        self.assertEqual(state.status, "paused")

    def test_missing_document_without_hold_stays_unavailable(self):
        state = extract_schedule_state({"curtail": {"level": "none"}})
        self.assertFalse(state.available)
        self.assertFalse(state.schedule_paused)
        self.assertIsNone(state.status)

    def test_not_evaluating_does_not_synthesize_pause_from_stale_action(self):
        # RO-1: a stale effective_action must not be read as a live pause when
        # the firmware reports it is not evaluating and no live basis stands.
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": False,
            "active_rule": 1,
            "effective_action": {"kind": "idle_pause", "level": "off"}}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertFalse(state.schedule_paused)
        self.assertNotEqual(state.status, "paused")

    def test_not_evaluating_with_schedule_basis_still_pauses(self):
        # ...unless the live active-profile basis confirms a schedule stands.
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": False,
            "active_rule": 1,
            "effective_action": {"kind": "idle_pause", "level": "off"}}}
        state = extract_schedule_state({
            "schedules_doc": doc, "curtail": {"level": "none"},
            "profiles_doc": {"active": {"basis": "schedule"}}})
        self.assertTrue(state.schedule_paused)
        self.assertEqual(state.status, "paused")

    def test_skipped_suppresses_stale_power_window(self):
        # RO-1: when the active window is being skipped the firmware clears it
        # to saved settings, so do not claim an active schedule power window.
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": True,
            "skip_until_unix": 1795031111, "power_window_w": 5000,
            "active_rule": 2,
            "effective_action": {"kind": "power_cap_w", "watts": 5000}}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertEqual(state.status, "skipped")
        self.assertIsNone(state.power_window_w)

    def test_skipped_keeps_window_when_basis_schedule(self):
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": True,
            "skip_until_unix": 1795031111, "power_window_w": 5000}}
        state = extract_schedule_state({
            "schedules_doc": doc, "curtail": {"level": "none"},
            "profiles_doc": {"active": {"basis": "schedule"}}})
        self.assertEqual(state.power_window_w, 5000)

    def test_not_evaluating_suppresses_stale_power_window(self):
        doc = {**SAMPLE_DOC, "status": {
            "clock": {"state": "synced"}, "evaluating": False,
            "power_window_w": 5000}}
        state = extract_schedule_state({"schedules_doc": doc,
                                        "curtail": {"level": "none"}})
        self.assertIsNone(state.power_window_w)
        self.assertNotEqual(state.status, "power_window")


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
