"""Offline coverage for nextest accounting, adaptive allocation and remapping."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import history
import run


def output(name):
    return [f"        PASS [   1.234s] (1/1) sample {name}",
            "     Summary [   1.250s] 1 test run: 1 passed, 1 skipped"]


class TimingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.cache = self.work / "cache" / "history.json"
        self.groups = [{"sample alpha": 1000}, {"sample beta": 30000}]

    def test_import_console_colors_and_order_independent_digest(self):
        log = self.work / "job"
        stamp = "2024-01-01T13:01:45.400Z "
        log.write_text("\n".join(stamp + f"[slice:{i}/2] \033[32m{line}\033[0m"
                                 for i, name in enumerate(["alpha", "beta"], 1)
                                 for line in output(name)))
        groups = history.import_log(log, 2)
        self.assertEqual(groups, [{"sample alpha": 1234}, {"sample beta": 1234}])
        self.assertEqual(history.inventory(groups, 2), history.inventory(self.groups[::-1], 2))
        self.assertNotEqual(history.inventory(groups, 2),
                            history.inventory([groups[0], {"sample other": 1234}], 2))
        with self.assertRaises(ValueError):
            history.import_log(log, 3)

    def test_reject_incomplete_repeated_and_failed_inventory(self):
        lines = output("a")
        for records in [[], lines[:-1], lines[1:], lines + lines, [lines[0]] + lines,
                        [lines[0].replace("1/1", "1/2"), lines[1]],
                        [lines[0], lines[1].replace("1 passed", "0 passed, 1 failed")]]:
            sample = history.Slice()
            for line in records:
                sample.observe(line)
            with self.subTest(records=records), self.assertRaises(ValueError):
                sample.finish()
        with self.assertRaises(ValueError):
            history.inventory([self.groups[0], self.groups[0]], 2)

    def test_cache_miss_invalid_and_tampered_inputs(self):
        self.assertIsNone(history.load(self.cache, 2))
        history.save(self.cache, self.groups)
        self.assertEqual(history.load(self.cache, 2), self.groups)
        self.assertIsNone(history.load(self.cache, 3))
        raw = self.cache.read_text()
        for invalid in ["{}", "nonsense", raw.replace("beta", "delta"),
                        raw.replace("30000", "true"), raw.replace("30000", "-1"),
                        raw.replace("30000", "1.5"), raw.replace('"v":1', '"v":1,"v":1')]:
            self.cache.write_text(invalid)
            self.assertIsNone(history.load(self.cache, 2))

    def test_priority_only_overrides_and_no_directive_injection(self):
        path = self.work / "priorities.toml"
        existing = "[[profile.ci.overrides]]\nfilter = 'test(~delta)'\npriority = 80"
        path.write_text(existing)
        self.groups[1]["sample mod::slow_case"] = 8000
        self.groups[1]["sample q)' # hostile"] = 99000
        self.groups[1]["sample x)|all()"] = 6000
        self.assertEqual(history.prioritize(self.work, self.groups, [2, 2]), 2)
        data = path.read_text()
        self.assertTrue(data.startswith(existing))
        self.assertIn("test(=beta)", data)
        self.assertIn("test(=mod::slow_case)", data)
        self.assertNotIn("alpha", data)
        self.assertNotIn("hostile", data)
        self.assertNotIn("all()", data)
        self.assertEqual(data.count("[[profile.ci.overrides]]"), 3)
        path.unlink()
        path.symlink_to(self.work / "outside")
        with self.assertRaises(ValueError):
            history.prioritize(self.work, self.groups, [2, 2])
        self.assertFalse(path.exists())

    def test_inventory_drift_uses_authoritative_slices(self):
        current = {"sample alpha", "sample new", "sample beta"}
        with patch.object(history, "archive_metadata"), patch.object(history, "members") as listing:
            listing.side_effect = [({"sample beta", "sample new"}, current), ({"sample alpha"}, current)]
            remapped, status = history.remap("archive", self.groups)
            self.assertEqual(status, "remapped")
            self.assertEqual(remapped, [{"sample beta": 30000, "sample new": 15500}, {"sample alpha": 1000}])
            listing.side_effect = [({"sample beta", "sample new"}, current), ({"sample alpha"}, current)]
            combined = self.groups + [{"sample new": 7800}]
            remapped, status = history.remap("archive", self.groups, combined)
            self.assertEqual(status, "remapped")
            self.assertEqual(remapped[0]["sample new"], 7800)
            listing.side_effect = [({"sample alpha"}, {"sample alpha", "sample beta"})]
            self.assertEqual(history.remap("archive", self.groups), (self.groups, "unchanged"))
            listing.side_effect = [({"sample new"}, {"sample new"})]
            self.assertEqual(history.remap("archive", self.groups), (None, "insufficient-overlap"))
            listing.side_effect = [({"sample alpha"}, current), ({"sample alpha"}, current)]
            self.assertEqual(history.remap("archive", self.groups), (None, "listing-unavailable"))
        self.assertEqual(history.remap(self.work / "missing.tar.zst", self.groups),
                         (None, "listing-unavailable"))

    def test_preserve_plan_budget_and_complete_after_a_failed_slice(self):
        plan = dict(shards=2, workers=dict(budget=4, min=1, max=3, weights=[10, 10]),
                    partitionEnv="SLICE", build='echo archive > "$RUNSKI_BUNDLE/tests.tar.zst"',
                    test="unused", testImage="example:1")
        original = json.loads(json.dumps(plan))
        history.save(self.cache, self.groups)
        before = self.cache.read_bytes()
        for code in (13, 0):
            folder = self.work / str(code)
            folder.mkdir()
            runner = run.Runner(plan, folder, self.cache)
            observed = {}

            def exercise(name, env, service):
                index = int(env["SLICE"].split(":")[1].split("/")[0])
                observed[index] = int(env["NEXTEST_TEST_THREADS"])
                lines = "\n".join(output(["alpha", "beta"][index - 1]))
                return ["bash", "-c", 'echo "$1"; exit "$2"', "_", lines, str(code if index == 1 else 0)]

            with patch.object(runner, "container", return_value=contextlib.nullcontext()), \
                 patch.object(runner, "prepare"), patch.object(runner, "test_args", exercise), \
                 contextlib.redirect_stdout(io.StringIO()):
                report = runner.execute(run.validate(plan))
            self.assertEqual(observed, {1: 1, 2: 3})
            self.assertEqual(report["exit"], code)
            self.assertTrue(report["adaptive"]["restored"])
            self.assertEqual(report["adaptive"]["priorities"], 1)
            self.assertEqual(plan, original)
            if code:
                self.assertEqual(self.cache.read_bytes(), before)
                self.assertNotIn("inventory", report)
            else:
                self.assertEqual(report["inventory"], history.inventory(self.groups, 2))
                self.assertEqual(history.weights(history.load(self.cache, 2)), [1234, 1234])

    def test_unrecognized_console_output_is_not_a_pass(self):
        plan = dict(shards=1, workers=dict(budget=1, min=1, max=1), partitionEnv="SLICE",
                    build='echo built > "$RUNSKI_BUNDLE/example"', test="unused", testImage="example:1")
        for name in ("../other.tar.zst", "file.txt", True):
            with self.assertRaises(ValueError):
                run.validate(dict(plan, nextestArchive=name))
        runner = run.Runner(plan, self.work, self.cache)
        with patch.object(runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(runner, "prepare"), patch.object(runner, "test_args", return_value=["true"]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            report = runner.execute(run.validate(plan))
        self.assertNotEqual(report["exit"], 0)
        self.assertFalse(self.cache.exists())


if __name__ == "__main__":
    unittest.main()
