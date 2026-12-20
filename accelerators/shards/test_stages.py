"""Exercise stage scheduling without Docker, Cargo or network access."""

import contextlib
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run
import history


def plan():
    return {
        "build": 'echo "$RUNSKI_PHASE" > "$RUNSKI_BUNDLE/built"',
        "test": "true",
        "testImage": "fixture:local",
        "partitionEnv": "TEST_SLICE",
        "shards": 2,
        "workers": {"budget": 4, "min": 1, "max": 3},
        "nextestArchive": "tests.tar.zst",
        "early": {"shards": 1, "workers": {"budget": 2, "min": 1, "max": 3}},
        "verify": "true",
    }


class StagesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.path = self.work / "history.json"
        self.options = plan()
        self.expected = {"early check", "remaining check1", "remaining check2"}

    def run_stages(self, mode="ok"):
        stages = run.Stages(self.options, self.work, self.path)
        early, later = stages.runners
        together = threading.Barrier(2, timeout=5)
        real_command = run.Runner.command

        def command(runner, label, args, *rest, **kwargs):
            if label == "inventory":
                self.assertIn("list --locked --workspace --profile ci", args[4])
                return 17 if mode == "list-error" else 0
            if label == "build" and runner is later:
                self.assertEqual((early.work / "bundle/built").read_text(), "early\n")
                together.wait()
                if mode == "second-error":
                    return 14
            if label.startswith("slice:"):
                if runner is early:
                    together.wait()
                    name = "early check"
                else:
                    name = "remaining check" + label[6]
                    if mode == "duplicate" and label[6] == "1":
                        name = "early check"
                sample = runner.samples[label]
                sample.observe(f"PASS [ 0.125s] (1/1) {name}")
                sample.observe("Summary [ 0.125s] 1 test run: 1 passed")
                return 19 if mode == "failed" and runner is early else 0
            return real_command(runner, label, args, *rest, **kwargs)

        with patch.object(run.Runner, "command", command), patch.object(run.Runner, "prepare") as prepare, \
             patch.object(run.Runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(run.staged, "inventory", return_value=self.expected):
            report = stages.execute()
        prepare.assert_called_once_with(self.options["testImage"])
        return report

    def test_overlap_and_complete_history(self):
        result = self.run_stages()
        self.assertEqual(result["exit"], 0)
        self.assertTrue((self.work / "early/sources.tar").samefile(self.work / "remaining/sources.tar"))
        self.assertEqual(result["inventory"], history.signature(self.expected))
        self.assertEqual(result["remaining"]["verify"]["exit"], 0)
        self.assertNotIn("verify", result["early"])
        self.assertEqual(history.load(self.path, 3), [
            {"early check": 125}, {"remaining check1": 125}, {"remaining check2": 125}])
        other = self.work / "later-job"
        other.mkdir()
        first, last = run.Stages(self.options, other, self.path).runners
        self.assertEqual(first.previous, [{"early check": 125}])
        self.assertEqual(len(last.previous), 2)

    def test_shared_image_failure_does_not_block_the_next_build_or_start_tests(self):
        self.options["postgres"] = dict(image="postgres:15", user="fixture", database="sample", urlEnv="DB_URL")
        stages = run.Stages(self.options, self.work, self.path)
        later = stages.runners[1]
        started = threading.Event()

        def pull(image):
            if image == "postgres:15":
                self.assertTrue(started.wait(3), "remaining build waited on a pending pull")
                raise RuntimeError("registry throttled")

        def build():
            started.set()
            return {"exit": 0}

        with patch.object(run.Runner, "prepare", side_effect=pull) as prepare, \
             patch.object(later, "build", build), patch.object(later, "verify", return_value={"exit": 0}), \
             patch.object(run.Runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(run.Runner, "postgres") as database, patch.object(run.Runner, "test_args") as tests:
            result = stages.execute()
        self.assertCountEqual([c.args[0] for c in prepare.call_args_list], ["postgres:15", "fixture:local"])
        self.assertNotEqual(result["exit"], 0)
        for phase in ("early", "remaining"):
            self.assertEqual(result[phase]["build"]["exit"], 0)
            self.assertTrue(all(r["exit"] != 0 for r in result[phase]["shards"]))
        database.assert_not_called()
        tests.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_missing_result(self):
        self.expected.add("not included")
        self.assertNotEqual(self.run_stages()["exit"], 0)
        self.assertFalse(self.path.exists())

    def test_mismatched_set_with_right_count(self):
        self.expected.remove("early check")
        self.test_missing_result()

    def test_duplicate_across_stages(self):
        self.assertNotEqual(self.run_stages("duplicate")["exit"], 0)
        self.assertFalse(self.path.exists())

    def test_independent_list_failure(self):
        self.assertEqual(self.run_stages("list-error")["exit"], 17)
        self.assertFalse(self.path.exists())

    def test_failed_stage_still_collects_remaining_tests(self):
        result = self.run_stages("failed")
        self.assertEqual(result["exit"], 19)
        self.assertEqual(len(result["remaining"]["shards"]), 2)
        self.assertFalse(self.path.exists())

    def test_failed_second_build(self):
        self.assertEqual(self.run_stages("second-error")["exit"], 14)
        self.assertFalse(self.path.exists())

    def test_failed_first_build(self):
        self.options["build"] = "exit 22"
        result = self.run_stages()
        self.assertEqual(result["exit"], 22)
        self.assertIsNone(result["remaining"])
        self.assertFalse(self.path.exists())

    def test_failed_verification(self):
        self.options["verify"] = "exit 33"
        self.assertEqual(self.run_stages()["exit"], 33)
        self.assertFalse(self.path.exists())

    def test_cancel_reaches_both_runners(self):
        stages = run.Stages(self.options, self.work, self.path)
        stages.cancel(signal.SIGTERM, None)
        self.assertTrue(all(runner.cancelled == 143 for runner in stages.runners))

    def test_stage_configuration(self):
        for change in [{"shards": 0}, {"extra": 1}, {"shards": 63, "workers": {
                "budget": 63, "min": 1, "max": 1}}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                run.Stages(dict(self.options, early=dict(self.options["early"], **change)), self.work, None)
        for field in ["verify", "nextestArchive"]:
            with self.assertRaises(ValueError):
                run.Stages({k: v for k, v in self.options.items() if k != field}, self.work, None)


if __name__ == "__main__":
    unittest.main()
