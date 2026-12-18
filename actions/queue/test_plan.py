import hashlib
import hmac
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan

NOW = 1900000000
KEY = "23" * 32


def report(pools, ts=NOW, repo="example/project"):
    raw = json.dumps(pools, sort_keys=True, separators=(",", ":"))
    msg = f"runski-forecast-v1\n{repo}\n{ts}\n{hashlib.sha256(raw.encode()).hexdigest()}"
    sig = hmac.digest(bytes.fromhex(KEY), msg.encode(), "sha256").hex()
    return json.dumps(dict(v=1, repo=repo, ts=ts, pools=pools, sig=sig))


class Queue(unittest.TestCase):
    def setUp(self):
        self.tasks = {"test": ("heavy", 300, 900), "docs": ("heavy", 170, 460)}
        self.env = dict(QUEUE_PLAN='{"test":{"pool":"heavy","studio":300,"hosted":900}}',
                        QUEUE_KEY=KEY, GITHUB_REPOSITORY="example/project", GITHUB_SHA="a"*40, QUEUE_TOKEN="stub")
        patch.object(plan.time, "time", return_value=NOW).start()
        self.sleep = patch.object(plan.time, "sleep").start()
        self.addCleanup(patch.stopall)

    def test_recheck_new_idle_only(self):
        env = dict(self.env, QUEUE_FORECAST=report({"heavy": [94]}, NOW-20))
        self.assertEqual(plan.decide(env), ({}, str(NOW-20)))
        self.sleep.assert_called_once_with(91)
        env["QUEUE_AFTER"] = str(NOW-20)
        with self.assertRaises(ValueError):
            plan.decide(env)
        for state, outcome in [(1, False), (86400, False), (0, True)]:
            env["QUEUE_FORECAST"] = report({"heavy": [state]})
            self.assertEqual(plan.decide(env), ({"test": outcome}, ""))
        self.sleep.assert_called_once()

    def test_whole_group_cost_and_no_double_spending(self):
        delay, jobs, baseline, best = plan.schedule(self.tasks, {"heavy": [0, 130]}, 0, 180)
        self.assertEqual((delay, jobs, baseline, best), (0, {"test": True, "docs": False}, 460, 460))
        self.assertEqual(plan.schedule(self.tasks, {"heavy": [0, 45]}, 0, 180)[:2], (62, {}))
        tasks = dict(self.tasks, other=(None, 30, 990))
        self.assertEqual(plan.schedule(tasks, {"heavy": [0, 45]}, 0, 180)[0], 0)

    def test_wait_limit_and_idle_preference(self):
        for availability in ([], [86400], [200], [164]):
            delay, jobs, *_ = plan.schedule(self.tasks, {"heavy": availability}, 50 if availability == [86400] else 0, 180)
            self.assertFalse(delay)
            self.assertFalse(any(jobs.values()))
        self.assertEqual(plan.schedule(self.tasks, {"heavy": [0, 0]}, 44, 180)[1],
                         {"test": True, "docs": True})
        self.assertEqual(plan.schedule(self.tasks, {"heavy": [30]}, 44, 0)[1],
                         {"test": False, "docs": False})

    def test_validation_and_cross_repo_replay(self):
        good = report({"heavy": [0]})
        for raw in (good.replace("[0]", "[1]"), report({"heavy": [0]}, NOW-76),
                    report({"heavy":[0]}, NOW+16), report({"heavy":[0]}, repo="other/repo"),
                    report({"heavy":[True]}), report({"heavy":[30,0]}), good.replace('"v":', '"v":1,"v":'),
                    report({"bad label":[0]}), "{}", "0", "x"*4097):
            with self.assertRaises(ValueError):
                plan.decide(dict(self.env, QUEUE_FORECAST=raw))
        self.sleep.assert_not_called()

    def test_changed_inputs_preserve_other_slots(self):
        spec = json.loads(self.env["QUEUE_PLAN"])["test"]
        pin = dict(path="tool.toml", sha256="d"*64)
        env = dict(self.env, QUEUE_PLAN=json.dumps({"compiler": dict(spec, pin=pin), "other": spec}),
                   QUEUE_FORECAST=report({"heavy":[0]}))
        with patch.object(plan, "matches", return_value=False):
            self.assertEqual(plan.decide(env)[0], {"compiler": False, "other": True})
        with self.assertRaises(ValueError):
            plan.matches("example/project", "a"*40, "../escape", "d"*64, "unused")

    def test_invalid_plan_and_missing_key(self):
        for update in [dict(QUEUE_LIMIT="181"), dict(QUEUE_KEY=""), dict(QUEUE_AFTER="-1"),
                       dict(QUEUE_PLAN='{"a":{"pool":"heavy","studio":2,"hosted":false}}')]:
            with self.assertRaises(ValueError):
                plan.decide(dict(self.env, QUEUE_FORECAST=report({"heavy":[0]}), **update))


if __name__ == "__main__":
    unittest.main()
