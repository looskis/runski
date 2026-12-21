"""Offline tests for protected workflow admission. No GitHub access or VM launches."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admit
from test_plan import KEY, NOW, report

TASKS = {"tests": ("big", 300, 900), "image": ("big", 260, 660),
         "lint": ("big", 190, 610), "info": ("checks", 30, 30)}
PAIR = ("lint", "image", 325)


class Admission(unittest.TestCase):
    def test_two_workers_preserve_all_work(self):
        delay, routes, counts, *times = admit.choose(TASKS, {"big": [0, 0, 455], "checks": [0]}, 0, 180, PAIR)
        self.assertEqual(delay, 0)
        self.assertTrue(all(routes.values()))
        self.assertEqual(counts, {"big": 2, "checks": 1})
        self.assertEqual(times, [325, 325])

    def test_three_separate_or_one_critical(self):
        for n, expected in ((1, ["tests"]), (3, ["tests", "image", "lint"])):
            delay, routes, counts, *_ = admit.choose(TASKS, {"big": [0] * n}, 0, 180, PAIR)
            self.assertEqual(delay, 0)
            self.assertEqual([k for k in routes if routes[k]], expected)
            self.assertEqual(counts, {"big": n})

    def test_one_recheck_never_admits_a_prediction(self):
        pools = {"big": [0, 60, 360]}
        self.assertEqual(admit.choose(TASKS, pools, 15, 180, PAIR), (62, {}, {}, 660, 399))
        self.assertEqual(admit.choose(TASKS, pools, 70, 0, PAIR)[2], {"big": 1})
        self.assertEqual(admit.choose(TASKS, pools, 0, 10, PAIR)[2], {"big": 1})

    def test_no_unreviewed_packing(self):
        share = {"job": "lint", "with": "image", "seconds": 325, "pins": {"check.sh": "b" * 64}}
        env = dict(QUEUE_SHARE=json.dumps(share), GITHUB_REPOSITORY="example/project",
                   GITHUB_SHA="a"*40, QUEUE_TOKEN="test")
        with patch.object(admit.plan, "matches", return_value=False):
            self.assertIsNone(admit.share_option(env, TASKS))
        with patch.object(admit.plan, "matches", return_value=True):
            self.assertEqual(admit.share_option(env, TASKS), PAIR)
            self.assertIsNone(admit.share_option(env, dict(TASKS, lint=(None, 190, 610))))
        self.assertFalse(admit.choose(TASKS, {"big": [0, 0]}, 0, 0)[1]["lint"])

    def test_competing_claims_conserve_slots(self):
        pools = {"big": [0, 0, 15], "checks": [0]}
        self.assertEqual(admit.available(pools, [{"counts": {"big": 1}}])["big"].count(0), 1)
        remaining = admit.available(pools, [{"counts": {"big": 2, "other": 1}}, {"counts": {"big": 2}}])
        self.assertEqual(admit.choose(TASKS, remaining, 0, 0, PAIR)[2], {"checks": 1})
        self.assertEqual(pools["big"], [0, 0, 15])

    def test_turn_must_still_be_valid_after_the_last_listing(self):
        claim = dict(run=405, attempt=1, ts=NOW, name="hold")
        env = dict(GITHUB_RUN_ID="405", GITHUB_RUN_ATTEMPT="1", QUEUE_KEY=KEY,
                   GITHUB_REPOSITORY="example/project", QUEUE_FORECAST=report({"main": [0]}, NOW - 10),
                   QUEUE_RECEIPT="hold", QUEUE_CANDIDATE='{"test":true}', QUEUE_SHARED_TURN="true",
                   QUEUE_TURN=report({"turn-405": [0]}, NOW - 74))
        with patch.object(admit.reservations, "reservations", return_value=[claim]):
            with patch.object(admit.time, "time", side_effect=[NOW, NOW + 4]):
                with self.assertRaises(ValueError):
                    admit.confirm(env)
            with patch.object(admit.time, "time", return_value=NOW):
                self.assertEqual(admit.confirm(env), {"routes": '{"test":true}'})
                for marker in ({"turn-404": [0]}, {"waiting": [45]}, {"idle": [0]}):
                    with self.assertRaises(ValueError):
                        admit.confirm(dict(env, QUEUE_TURN=report(marker)))
                with self.assertRaises(ValueError):
                    admit.confirm(dict(env, QUEUE_TURN=report({"turn-405": [0]}, repo="wrong/project")))
                claim["attempt"] = 2
                with self.assertRaises(ValueError):
                    admit.confirm(dict(env, GITHUB_RUN_ATTEMPT="2"))

    def test_no_routes_until_a_matching_receipt_is_visible(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(admit.time, "time", return_value=NOW), \
             patch.object(admit.time, "sleep"), patch.object(admit.reservations, "reservations") as listing:
            env = dict(GITHUB_RUN_ID="405", GITHUB_RUN_ATTEMPT="1", QUEUE_KEY=KEY, RUNNER_TEMP=tmp,
                       GITHUB_REPOSITORY="example/project", QUEUE_FORECAST=report({"main": [0]}),
                       QUEUE_PLAN='{"test":{"pool":"main","studio":20,"hosted":60}}')
            listing.return_value = []
            proposal = admit.allocate(env)
            self.assertNotIn("routes", proposal)
            self.assertNotIn(KEY, Path(proposal["file"]).read_text())
            env.update(QUEUE_RECEIPT=proposal["receipt"], QUEUE_CANDIDATE=proposal["candidate"])
            with self.assertRaises(ValueError):
                admit.confirm(env)
            claim = dict(run=405, attempt=1, ts=NOW, name=proposal["receipt"])
            listing.return_value = [dict(claim, attempt=2)]
            with self.assertRaises(ValueError):
                admit.confirm(env)
            listing.return_value = [claim]
            self.assertEqual(admit.confirm(env), {"routes": '{"test":true}'})
            listing.return_value = [dict(claim, ts=NOW-40)]
            with self.assertRaises(ValueError):
                admit.confirm(env)


if __name__ == "__main__":
    unittest.main()
