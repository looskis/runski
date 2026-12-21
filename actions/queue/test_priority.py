"""Offline coverage of Studio-first ordering, capacity and deadlines."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import priority as p
from test_plan import KEY, NOW, report
from test_admit import TASKS, PAIR


class Priority(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.env = dict(QUEUE_LIMIT="600", QUEUE_SERIAL="true", QUEUE_PASS="1",
                        GITHUB_RUN_ID="101", GITHUB_RUN_ATTEMPT="1", QUEUE_KEY=KEY,
                        GITHUB_REPOSITORY="example/project", RUNNER_TEMP=tmp.name,
                        QUEUE_PLAN='{"build":{"pool":"big","studio":40,"hosted":45}}')
        self.clock = patch.object(p.time, "time", return_value=NOW).start()
        self.sleep = patch.object(p.time, "sleep", side_effect=self.advance).start()
        self.order = patch.object(p.order, "position", return_value=(NOW, 0)).start()
        self.claims = patch.object(p.reservations, "reservations", return_value=[]).start()

    def advance(self, seconds):
        self.clock.return_value += seconds

    def allocate(self, slots, **kw):
        return p.allocate(dict(self.env, QUEUE_FORECAST=report({"big": slots}, self.clock.return_value), **kw))

    def test_shared_turn_replaces_predecessor_scan_only_for_opted_in_runs(self):
        grant = report({"turn-101": [0]})
        self.assertIn("receipt", self.allocate([0], QUEUE_TURN="{}", QUEUE_SHARED_TURN="false"))
        self.assertEqual(self.order.call_args[0][0]["QUEUE_SERIAL"], "true")
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_TURN=grant)
        self.assertIn("receipt", self.allocate([0]))
        self.assertEqual(self.order.call_args[0][0]["QUEUE_SERIAL"], "false")
        self.assertEqual(self.env["QUEUE_SERIAL"], "true")
        self.order.reset_mock()
        self.claims.reset_mock()
        self.assertEqual(self.allocate([0], GITHUB_RUN_ATTEMPT="2"), {})
        self.order.assert_not_called()
        self.claims.assert_not_called()

    def test_shared_turn_rejects_bad_signature_scope_timestamp_and_shape(self):
        self.env["QUEUE_SHARED_TURN"] = "true"
        grant = {"turn-101": [0]}
        for raw in ("{}", report(grant).replace("101", "102"), report(grant, repo="other/project"),
                    report(grant, NOW + 16), report(grant, NOW - 76), report(grant, NOW - 2),
                    report({"turn-101": [1]}), report({"turn-101": [0, 0]}), report({"turn-0": [0]}),
                    report({"other": [0]}), report({"idle": [1]}), report({"waiting": [0]}),
                    report({"waiting": [121]}), report({"turn-101": [0], "waiting": [1]})):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.allocate([0], QUEUE_TURN=raw)
        with self.assertRaises(KeyError):
            self.allocate([0])
        with self.assertRaises(ValueError):
            self.allocate([0], QUEUE_SHARED_TURN="1")
        self.claims.assert_not_called()
        self.assertIn("receipt", self.allocate([0], QUEUE_TURN=report(grant, NOW-1)))

    def test_shared_turn_never_replaces_capacity_pins_or_reservations(self):
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_TURN=report({"turn-101": [0]}))
        self.assertIn("retry", self.allocate([60]))
        self.assertEqual(self.allocate([60], QUEUE_LIMIT="0"), {})
        with self.assertRaises(ValueError):
            p.allocate(dict(self.env, QUEUE_FORECAST=report({"big": [0]}, NOW-76)))
        self.claims.return_value = [{"counts": {"big": 1}}]
        self.assertIn("retry", self.allocate([0]))
        self.claims.return_value = []
        plan = json.loads(self.env["QUEUE_PLAN"])
        plan["build"]["pin"] = {"path": "tool.toml", "sha256": "d"*64}
        with patch.object(p.plan, "matches", return_value=False):
            self.assertEqual(self.allocate([0], QUEUE_PLAN=json.dumps(plan), GITHUB_SHA="a"*40,
                                           QUEUE_TOKEN="stub"), {})
        self.assertIn("receipt", self.allocate([0], QUEUE_LIMIT="0"))

    def test_shared_turn_must_still_be_fresh_after_inventory_reads(self):
        self.order.return_value = (NOW-100, 0)
        self.claims.side_effect = lambda *_: self.advance(2) or []
        with self.assertRaises(ValueError):
            self.allocate([0], QUEUE_SHARED_TURN="true", QUEUE_TURN=report({"turn-101": [0]}, NOW-74))

    def test_wait_for_shared_turn_then_confirm_capacity_on_same_snapshot(self):
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_FORECAST=report({"big": [0]}))
        for state, delay in [({"waiting": [75]}, 75), ({"turn-102": [0]}, 18), ({"idle": [0]}, 18)]:
            response = p.allocate(dict(self.env, QUEUE_TURN=report(state)))
            self.assertEqual(list(response), ["retry"])
            self.assertEqual(p.ticket(response["retry"]), [NOW+delay, NOW+600, NOW, 0])
        self.claims.assert_not_called()
        self.sleep.assert_not_called()
        self.advance(20)
        # The signed turn and capacity have independent publication clocks.
        again = dict(self.env, QUEUE_TICKET=response["retry"], QUEUE_PASS="2")
        self.assertIn("retry", p.allocate(dict(again, QUEUE_TURN=report({"turn-102": [0]}, NOW+20))))
        self.assertIn("receipt", p.allocate(dict(again, QUEUE_TURN=report({"turn-101": [0]}, NOW+20))))

    def test_early_shared_turn_still_needs_new_capacity_if_required(self):
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_REQUIRE_NEW_REPORT="true",
                        QUEUE_FORECAST=report({"big": [0]}), QUEUE_TURN=report({"idle": [0]}))
        first = p.allocate(self.env)["retry"]
        p.pause(dict(self.env, QUEUE_TICKET=first))
        self.assertEqual(self.clock.return_value, NOW+18)
        self.env.update(QUEUE_PASS="2", QUEUE_TICKET=first, QUEUE_TURN=report({"turn-101": [0]}, NOW+16))
        second = p.allocate(self.env)["retry"]
        self.claims.assert_not_called()
        p.pause(dict(self.env, QUEUE_TICKET=second))
        self.env.update(QUEUE_PASS="3", QUEUE_TICKET=second)
        self.assertEqual(p.allocate(self.env), {})
        self.assertIn("receipt", p.allocate(dict(self.env, QUEUE_FORECAST=report({"big": [0]}, NOW+50))))

    def test_late_shared_turn_hint_is_not_stretched_to_fill_the_budget(self):
        for step in (4, 5):
            ticket = p.retry(0, 0, NOW, NOW + 374, step, NOW, turn_delay=20)
            self.assertEqual(p.ticket(ticket["retry"]), [NOW + 20, NOW + 374, NOW, 0])
        # A normal worker replenishment still uses the original retry schedule.
        ticket = p.retry(0, 20, NOW, NOW + 374, 4, NOW)
        self.assertEqual(p.ticket(ticket["retry"])[0], NOW + 165)

    def test_turn_owner_rechecks_soon_instead_of_filling_the_budget(self):
        # The whole host is reserved for this run while it waits for workers.
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_PASS="5")
        self.clock.return_value = NOW + 290
        for shared, seconds in (("true", 97), ("false", 281)):
            env = dict(QUEUE_SHARED_TURN=shared, QUEUE_TURN=report({"turn-101": [0]}, NOW + 290),
                       QUEUE_TICKET=json.dumps([NOW + 289, NOW + 600, NOW + 240, 0]))
            wake = json.loads(self.allocate([80], **env)["retry"])[0]
            with self.subTest(shared=shared):
                self.assertEqual(wake - NOW - 290, seconds)

    def test_shared_wait_remains_bounded_and_does_not_restart_deadline(self):
        self.env.update(QUEUE_SHARED_TURN="true", QUEUE_TURN=report({"waiting": [100]}))
        self.assertEqual(self.allocate([0], QUEUE_LIMIT="0"), {})
        for step in range(1, p.PASSES+1):
            raw = report({"waiting": [100]}, self.clock.return_value)
            reply = self.allocate([0], QUEUE_TURN=raw, QUEUE_PASS=str(step))
            if not reply:
                break
            self.env["QUEUE_TICKET"] = reply["retry"]
            wake, deadline, _, older = p.ticket(reply["retry"])
            self.assertEqual((deadline, older), (NOW+600, 0))
            self.assertLess(wake, deadline)
            p.pause(self.env)
        self.assertEqual(reply, {})
        self.assertLessEqual(self.clock.return_value, NOW+600)
        self.claims.assert_not_called()

    def test_transient_inventory_read_recovers_before_assignment(self):
        self.order.side_effect = [ValueError("temporarily inconsistent"), (NOW, 0)]
        self.assertIn("receipt", self.allocate([0]))
        self.assertEqual(self.order.call_count, 2)
        self.sleep.assert_called_once_with(2)

    def test_new_report_prevents_idle_dispatch_after_shutdown(self):
        self.env["QUEUE_REQUIRE_NEW_REPORT"] = "true"
        for age in (0, 2, 61):
            with self.subTest(age=age):
                self.clock.return_value = NOW
                raw = report({"big": [0]}, NOW - age)
                first = p.allocate(dict(self.env, QUEUE_FORECAST=raw))
                self.assertEqual(list(first), ["retry"])
                wake, deadline, ts, older = p.ticket(first["retry"])
                self.assertEqual((deadline, ts, older), (NOW + 600, NOW - age, 0))
                self.assertTrue(NOW <= wake <= NOW + 60)
                again = dict(self.env, QUEUE_PASS="2", QUEUE_TICKET=first["retry"])
                self.clock.return_value = max(NOW + 1, wake)
                self.assertEqual(p.allocate(dict(again, QUEUE_FORECAST=raw)), {})
                self.assertEqual(p.allocate(dict(again, QUEUE_FORECAST=report({"big": [0]}, NOW))), {})
        self.claims.assert_not_called()
        self.sleep.assert_not_called()

    def test_new_report_rechecks_order_and_capacity_before_grant(self):
        self.env["QUEUE_REQUIRE_NEW_REPORT"] = "true"
        token = self.allocate([0])["retry"]
        self.assertEqual(p.pause({"QUEUE_TICKET": token}), {"ready": "true"})
        follow = dict(QUEUE_PASS="2", QUEUE_TICKET=token)
        self.assertIn("retry", self.allocate([90], **follow))
        self.order.return_value = (NOW, 100)
        self.assertIn("retry", self.allocate([0], **follow))
        self.order.return_value = (NOW, 0)
        self.assertIn("receipt", self.allocate([0], **follow))
        self.assertIn("receipt", self.allocate([0]))

    def test_new_report_budget_and_default_compatibility(self):
        self.assertIn("candidate", self.allocate([0]))
        self.assertIn("candidate", self.allocate([0], QUEUE_REQUIRE_NEW_REPORT="false"))
        self.env["QUEUE_REQUIRE_NEW_REPORT"] = "true"
        for limit in ("0", "10"):
            self.assertEqual(self.allocate([0], QUEUE_LIMIT=limit), {})
        wake, deadline, _, _ = p.ticket(self.allocate([0], QUEUE_LIMIT="30")["retry"])
        self.assertLessEqual(wake, deadline - p.plan.STARTUP)
        self.assertEqual(deadline, NOW + 30)
        with self.assertRaises(ValueError):
            self.allocate([0], QUEUE_REQUIRE_NEW_REPORT="yes")

    def test_permanent_inventory_error_never_proposes(self):
        self.order.side_effect = ValueError("invalid report")
        with self.assertRaises(ValueError):
            self.allocate([0])
        self.assertEqual(self.order.call_count, 3)
        self.claims.assert_not_called()

    def test_older_run_cannot_create_a_new_deadline(self):
        delay = self.allocate([90])["retry"]
        self.clock.return_value += 120
        self.order.return_value = (NOW + 120, 0)
        with self.assertRaises(ValueError):
            self.allocate([0], QUEUE_PASS="2", QUEUE_TICKET=delay)

    def test_busy_earlier_run_gets_no_late_recheck(self):
        self.order.return_value = (NOW - 601, 99)
        self.assertEqual(self.allocate([0]), {})
        self.assertEqual(self.allocate([0], QUEUE_LIMIT="0"), {})
        self.sleep.assert_not_called()

    def test_priority_even_if_hosted_is_faster(self):
        waiting = self.allocate([120])
        self.assertIn("retry", waiting)
        self.assertNotIn("candidate", waiting)
        self.sleep.assert_not_called()
        ticket = waiting["retry"]
        self.assertEqual(p.pause({"QUEUE_TICKET": ticket}), {"ready":"true"})
        new = self.allocate([0], QUEUE_PASS="2", QUEUE_TICKET=ticket)
        self.assertEqual(json.loads(new["candidate"]), {"build":True})

    def test_no_bypass_of_older_runs(self):
        self.order.return_value = (NOW, 99)
        response = self.allocate([0,0,0])
        self.claims.assert_not_called()
        ticket = response["retry"]
        self.assertEqual(p.ticket(ticket)[3], 99)
        with patch.object(p.order, "predecessor", side_effect=[(True, None), (False, NOW+13)]):
            p.pause(dict(self.env, QUEUE_TICKET=ticket))
        self.assertEqual(self.clock.return_value, NOW+15)
        self.order.return_value = (NOW, 0)
        stale = dict(self.env, QUEUE_TICKET=ticket, QUEUE_PASS="2", QUEUE_FORECAST=report({"big":[0]}))
        self.assertIn("retry", p.allocate(stale))

    def test_handoff_crosses_old_recheck_and_counts_polling_time(self):
        self.env["QUEUE_HANDOFF_SECONDS"] = "26"
        self.order.return_value = (NOW, 99)
        ticket = self.allocate([0])["retry"]
        self.assertEqual(p.ticket(ticket)[:2], [NOW+600-p.LAST_DISPATCH, NOW+600])
        self.claims.assert_not_called()
        self.sleep.assert_not_called()
        # At 135s the earlier workflow is still running. Its completion
        # appears on the next poll, 12 seconds into the handoff.
        with patch.object(p.order, "predecessor",
                          side_effect=[(True, None)]*10 + [(False, NOW+138)]):
            self.assertEqual(p.pause(dict(self.env, QUEUE_TICKET=ticket)), {"ready": "true"})
        self.assertEqual(self.clock.return_value, NOW+164)
        self.sleep.assert_called_with(14)
        self.order.return_value = (NOW, 0)
        args = dict(QUEUE_PASS="2", QUEUE_TICKET=ticket)
        self.assertIn("receipt", self.allocate([0], **args))
        self.assertIn("retry", self.allocate([1], **args))
        self.assertIn("retry", self.allocate([p.plan.UNKNOWN], **args))
        stale = dict(self.env, QUEUE_FORECAST=report({"big": [0]}, NOW), **args)
        with self.assertRaises(ValueError):
            p.allocate(stale)
        self.order.return_value = (NOW, 100)
        self.assertEqual(p.ticket(self.allocate([0], **args)["retry"])[3], 100)

    def test_handoff_skips_elapsed_time_and_cannot_exceed_ticket(self):
        for finished, remaining, delay in ((NOW-30, 100, 0), (None, 100, 0),
                                           (NOW+10, 100, 26), (NOW, 4, 4), (NOW, 0, 0)):
            self.clock.return_value = NOW
            ticket = json.dumps([NOW+remaining, NOW+remaining+29, NOW-1, 99])
            with patch.object(p.order, "predecessor", return_value=(False, finished)):
                p.pause(dict(self.env, QUEUE_TICKET=ticket, QUEUE_HANDOFF_SECONDS="26"))
            self.assertEqual(self.clock.return_value, NOW+delay)

    def test_handoff_keeps_the_original_short_deadline(self):
        self.order.return_value = (NOW-30, 99)
        self.env.update(QUEUE_LIMIT="90", QUEUE_HANDOFF_SECONDS="26")
        ticket = self.allocate([0])["retry"]
        self.assertEqual(p.ticket(ticket)[:2], [NOW+40, NOW+60])
        with patch.object(p.order, "predecessor", return_value=(True, None)) as poll:
            p.pause(dict(self.env, QUEUE_TICKET=ticket))
        poll.assert_called_with(dict(self.env, QUEUE_TICKET=ticket), 99, NOW-30)
        self.assertEqual(self.clock.return_value, NOW+40)
        self.order.return_value = (NOW-30, 0)
        self.advance(21)
        self.assertEqual(self.allocate([0], QUEUE_PASS="2", QUEUE_TICKET=ticket), {})

    def test_handoff_is_opt_in_and_only_for_a_live_predecessor(self):
        self.order.return_value = (NOW, 99)
        self.assertEqual(p.ticket(self.allocate([0])["retry"])[0], NOW+p.RECHECK)
        self.assertEqual(self.allocate([0], QUEUE_LIMIT="0", QUEUE_HANDOFF_SECONDS="26"), {})
        self.order.return_value = (NOW, 0)
        self.assertIn("receipt", self.allocate([0], QUEUE_HANDOFF_SECONDS="26"))
        self.assertEqual(self.allocate([10]), self.allocate([10], QUEUE_HANDOFF_SECONDS="26"))
        self.sleep.assert_not_called()

    def test_reject_invalid_handoff_before_access_or_sleep(self):
        ticket = json.dumps([NOW+60, NOW+100, NOW, 99])
        for raw in ("-1", "61", "1.5", " ", "false", "600"):
            with self.assertRaises(ValueError):
                self.allocate([0], QUEUE_HANDOFF_SECONDS=raw)
            with self.assertRaises(ValueError):
                p.pause(dict(self.env, QUEUE_HANDOFF_SECONDS=raw, QUEUE_TICKET=ticket))
        self.order.assert_not_called()
        self.sleep.assert_not_called()

    def test_expiry_is_absolute_and_zero_only_disables_wait(self):
        self.assertIn("receipt",self.allocate([0], QUEUE_LIMIT="0"))
        self.assertEqual(self.allocate([1], QUEUE_LIMIT="0"), {})
        self.order.return_value = (NOW-590, 123)
        self.assertEqual(self.allocate([0]), {})
        self.order.return_value = (NOW-601, 0)
        self.assertEqual(self.allocate([0]), {})
        self.assertEqual(self.allocate([45]), {})
        self.sleep.assert_not_called()

    def test_wait_does_not_reset_or_outlive_budget(self):
        ticket = ""
        for step in range(1, p.PASSES+1):
            response = self.allocate([86400], QUEUE_PASS=str(step), QUEUE_TICKET=ticket)
            if not response:
                break
            ticket=response["retry"]
            wake, deadline, _, _ = p.ticket(ticket)
            self.assertEqual(deadline, NOW+600)
            self.assertLessEqual(wake,deadline)
            p.pause(dict(self.env, QUEUE_TICKET=ticket))
        self.assertEqual(response, {})
        self.assertLessEqual(self.clock.return_value, NOW+600)
        self.assertGreater(self.clock.return_value, NOW+540)

    def test_same_snapshot_claims_and_partial_capacity(self):
        self.claims.return_value=[dict(counts={"big":1})]
        self.assertIn("retry",self.allocate([0]))
        self.assertIn("receipt",self.allocate([0,0]))
        for n, required in [(3,3),(2,2),(1,2)]:
            slots = [0]*n+[60]*(3-n)
            routes,counts,delay=p.spread(TASKS,{"big":slots,"checks":[0]},PAIR)
            self.assertEqual(delay,60 if n==1 else 0)
            self.assertEqual(routes["shared"],n<3)
            self.assertEqual(counts["big"],required)
        routes,counts,delay=p.spread(dict(TASKS,lint=(None,190,610)),{"big":[0,0],"checks":[0]})
        self.assertFalse(routes["lint"])
        self.assertEqual(counts["big"],2)
        self.assertEqual(delay,0)

    def test_idle_only_companion_does_not_delay_a_ready_worker(self):
        tasks = {"build": {"pool": "big", "studio": 230, "hosted": 500},
                 "lint": {"pool": "small", "studio": 10, "hosted": 40, "wait": False}}
        env = dict(self.env, QUEUE_PLAN=json.dumps(tasks))
        for eta, reserved in ((0, False), (0, True), (1, False), (p.plan.UNKNOWN, False)):
            self.claims.return_value = [{"counts": {"small": 1}}] if reserved else []
            decision = p.allocate(dict(env, QUEUE_FORECAST=report({"big": [0], "small": [eta]})))
            self.assertEqual(json.loads(decision["candidate"]), {"build": True, "lint": eta == 0 and not reserved})
            self.assertIn("receipt", decision)
        self.sleep.assert_not_called()
        # A missing pool is still a configuration error. Neither a partial
        # report nor an older caller can be ignored to claim the big worker.
        with self.assertRaises(ValueError):
            p.allocate(dict(env, QUEUE_FORECAST=report({"big": [0]})))
        self.order.return_value = (NOW, 99)
        decision = p.allocate(dict(env, QUEUE_FORECAST=report({"big": [0], "small": [0]})))
        self.assertEqual(p.ticket(decision["retry"])[3], 99)

    def test_idle_only_preserves_demand_and_prefers_longer_hosted_tail(self):
        tasks = dict(TASKS, info=(None, 30, 30))
        for slots, expected in [([0], {"tests"}), ([0, 0, 5], {"tests", "image"})]:
            routes, counts, eta = p.spread(tasks, {"big": slots}, idle_only={"lint", "image", "info"})
            self.assertEqual(eta, 0)
            self.assertEqual({job for job, chosen in routes.items() if chosen}, expected)
            self.assertEqual(counts, {"big": len(expected)})
        with self.assertRaises(ValueError):
            p.spread(tasks, {"big": [0, 0]}, PAIR, {"image"})

    def test_idle_only_can_use_no_studio_slots(self):
        job = {"pool": "big", "studio": 7, "hosted": 12, "wait": False}
        raw = json.dumps({"lint": job})
        self.assertEqual(self.allocate([5], QUEUE_PLAN=raw), {})
        self.order.return_value = (NOW - 601, 0)
        self.assertEqual(self.allocate([0], QUEUE_PLAN=raw), {})
        self.assertIn("candidate", self.allocate([0], QUEUE_PLAN=raw, QUEUE_LIMIT="0"))
        with self.assertRaises(ValueError):
            p.plan.jobs({"QUEUE_PLAN": raw})  # Not accepted by duration-based routing.
        for bad in ("false", 0, None):
            with self.assertRaises(ValueError):
                self.allocate([0], QUEUE_PLAN=json.dumps({"lint": dict(job, wait=bad)}))

    def test_long_forecast_rechecks_early_but_never_promises_a_slot(self):
        # The publisher expects a long job. The guest could already be
        # close to finishing. Always require a new, verified idle report.
        first = self.allocate([402])
        self.assertEqual(p.ticket(first["retry"])[:2], [NOW + 60, NOW + 600])
        self.advance(60)
        later = dict(self.env, QUEUE_PASS="2", QUEUE_TICKET=first["retry"])
        same = p.allocate(dict(later, QUEUE_FORECAST=report({"big": [0]}, NOW)))
        self.assertEqual(list(same), ["retry"])
        still_busy = self.allocate([342], QUEUE_PASS="2", QUEUE_TICKET=first["retry"])
        self.assertEqual(p.ticket(still_busy["retry"])[:2], [NOW + 135, NOW + 600])
        self.assertIn("candidate", self.allocate([0], QUEUE_PASS="2", QUEUE_TICKET=first["retry"]))
        self.sleep.assert_not_called()

    def test_early_retry_preserves_deadline_and_bound(self):
        current = ""
        for i in range(1, p.PASSES):
            response = self.allocate([402], QUEUE_PASS=str(i), QUEUE_TICKET=current)
            current = response["retry"]
            wake, deadline, _, _ = p.ticket(current)
            self.assertEqual(deadline, NOW + 600)
            self.assertLessEqual(wake, deadline - p.plan.STARTUP)
            p.pause({"QUEUE_TICKET": current})
        self.assertEqual(self.clock.return_value, NOW + 600 - p.LAST_DISPATCH)
        self.assertEqual(self.allocate([402], QUEUE_PASS=str(p.PASSES), QUEUE_TICKET=current), {})
        self.assertIn("candidate", self.allocate([0], QUEUE_PASS=str(p.PASSES), QUEUE_TICKET=current))

    def test_recheck_accounts_for_dispatch_and_short_guest_turnover(self):
        quick = self.allocate([5])
        self.assertEqual(p.ticket(quick["retry"])[0], NOW + 25)
        early = self.allocate([402])
        self.advance(72)
        again = self.allocate([330], QUEUE_PASS="2", QUEUE_TICKET=early["retry"])
        self.assertEqual(p.ticket(again["retry"])[0], NOW + 135)
        self.advance(75)
        nxt = self.allocate([255], QUEUE_PASS="3", QUEUE_TICKET=again["retry"])
        self.assertEqual(p.ticket(nxt["retry"])[0], NOW + 282)

    def test_reject_bad_ticket_invalid_limits_and_offline_forecast(self):
        for raw in ["-1","601","inf","0.1"]:
            with self.assertRaises(ValueError):
                self.allocate([0],QUEUE_LIMIT=raw)
        for raw in ["{}","[1]","[123,0,456,7]",json.dumps([NOW+700,NOW+700,NOW,0])]:
            with self.assertRaises(ValueError):
                p.pause(dict(self.env,QUEUE_TICKET=raw))
        with self.assertRaises(ValueError):
            p.allocate(dict(self.env,QUEUE_FORECAST=report({"big":[0]},NOW-76)))
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
