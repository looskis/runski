"""Run with python3 -I -B accelerators/shards/test_shards.py from the checkout."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("shards", HERE / "run.py")
shards = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shards)


def plan():
    return {
        "build": 'echo built > "$RUNSKI_BUNDLE/archive"',
        "test": 'test -s "$RUNSKI_BUNDLE/archive"',
        "testImage": "ubuntu:24.04",
        "shards": 3,
        "workers": {"budget": 9, "min": 2, "max": 4, "weights": [100, 60, 10]},
        "partitionEnv": "TEST_SLICE",
        "postgres": {"image": "postgres:15", "user": "fixture", "database": "sample", "urlEnv": "DB_URL"},
    }


class ShardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.plan = plan()
        self.runner = shards.Runner(self.plan, self.work)

    def test_budget_and_tie_breaks(self):
        self.assertEqual(shards.validate(self.plan), [4, 3, 2])
        self.assertEqual(shards.allocate(2, dict(budget=4, min=1, max=3, weights=[100, 200])), [2, 2])
        self.assertEqual(shards.allocate(3, dict(budget=5, min=1, max=2)), [2, 2, 1])

    def test_invalid_plans(self):
        variants = [
            {"shards": True}, {"shards": 0}, {"extra": {}}, {"testImage": "--privileged"},
            {"test": ""}, {"partitionEnv": "DB_URL"}, {"partitionEnv": "HOME"},
            {"verify": None}, {"verify": 4}, {"verify": " "}, {"verify": "bad\x00cmd"},
            {"postgres": dict(self.plan["postgres"], user="a:b")}, {"guestTools": "false"},
        ]
        for bad in ({"budget": 4}, {"budget": 13}, {"weights": [1, 2]}, {"weights": [1, 0, 3]}):
            variants.append({"workers": dict(self.plan["workers"], **bad)})
        for update in variants:
            with self.subTest(update=update), self.assertRaises(ValueError):
                shards.validate(dict(self.plan, **update))

    def test_build_failure_blocks_tests_and_releases_ready_services(self):
        self.plan["verify"] = "exit 99"
        ready = threading.Event()
        removed = []
        started = []

        def build():
            if not ready.wait(5):
                raise RuntimeError("service did not start during build")
            return {"exit": 29}

        def postgres(name, *_):
            started.append(name)
            ready.set()
            return "fixture"

        @contextlib.contextmanager
        def own(name):
            try:
                yield
            finally:
                removed.append(name)

        with patch.object(self.runner, "prepare"), patch.object(self.runner, "postgres", postgres), \
             patch.object(self.runner, "build", build), patch.object(self.runner, "container", own), \
             patch.object(self.runner, "test_args") as tests:
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(report["exit"], 29)
        self.assertEqual(report["verify"]["skipped"], "archive failed")
        self.assertEqual(len(started), 3)
        self.assertCountEqual(removed, started)
        self.assertTrue(all(row["skipped"] == "archive failed" for row in report["shards"]))
        tests.assert_not_called()

    def test_verify_overlaps_all_slices_after_build_without_bundle_env(self):
        self.plan.pop("postgres")
        self.plan["verify"] = 'test -z "${RUNSKI_BUNDLE+x}"'
        together = threading.Barrier(4, timeout=5)
        execute = self.runner.command

        def command(label, *args, **kwargs):
            if label != "build":
                together.wait()
            if label.startswith("slice:"):
                return 0
            return execute(label, *args, **kwargs)

        with patch.dict(os.environ, RUNSKI_BUNDLE="inherited"), patch.object(self.runner, "prepare"), \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(self.runner, "command", command):
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(report["exit"], 0)
        self.assertEqual(report["verify"]["exit"], 0)
        self.assertGreaterEqual(report["verify"]["start_s"], report["build"]["end_s"])
        self.assertLessEqual(report["verify"]["end_s"], report["elapsed_s"])

    def test_verify_failure_propagates_and_keeps_all_slice_results(self):
        self.plan.pop("postgres")
        self.plan["verify"] = "exit 23 | true"

        def tests(name, env, service):
            return ["bash", "-c", 'if [[ "$TEST_SLICE" == slice:2/3 ]]; then exit 11; fi']

        with patch.object(self.runner, "prepare"), patch.object(self.runner, "test_args", tests), \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()):
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(report["exit"], 23)
        self.assertEqual(report["verify"]["exit"], 23)
        self.assertEqual([r["exit"] for r in report["shards"]], [0, 11, 0])

    def test_terminated_verify_fails_even_if_all_slices_pass(self):
        self.plan.pop("postgres")
        self.plan["verify"] = 'kill -TERM "$$"'
        with patch.object(self.runner, "prepare"), patch.object(self.runner, "test_args", return_value=["true"]), \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()):
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual([r["exit"] for r in report["shards"]], [0, 0, 0])
        self.assertEqual(report["verify"]["exit"], 143)
        self.assertEqual(report["exit"], 143)
        self.assertFalse(self.runner.active)

    def test_empty_output_fails(self):
        self.plan["build"] = "true"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.runner.build()["exit"], 1)

    def test_no_database_and_full_slice_coverage_after_failure(self):
        self.plan.pop("postgres")
        seen = {}

        def command(label, args, env, password):
            seen[env["TEST_SLICE"]] = env["NEXTEST_TEST_THREADS"]
            return 12 if label == "slice:1/3" else 0

        with patch.object(self.runner, "prepare"), patch.object(self.runner, "postgres") as database, \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(self.runner, "build", return_value={"exit": 0}), \
             patch.object(self.runner, "command", command):
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(seen, {"slice:1/3": "4", "slice:2/3": "3", "slice:3/3": "2"})
        self.assertEqual(report["exit"], 12)
        self.assertNotIn("verify", report)
        self.assertEqual([row["exit"] for row in report["shards"]], [12, 0, 0])
        database.assert_not_called()

    def test_only_explicit_mounts_and_named_variables(self):
        args = self.runner.test_args("test", {"DB_URL": "not-for-argv"}, "service")
        self.assertIn("DB_URL", args)
        self.assertIn("container:service", args)
        self.assertIn("--read-only", args)
        self.assertIn(f"{os.getuid()}:{os.getgid()}", args)
        self.assertIn(str(Path.cwd()), args)
        self.assertIn("type=bind,src=/usr,dst=/usr,readonly", args)
        for forbidden in ("not-for-argv", "--privileged", "docker.sock", "credentials.toml", "--publish"):
            self.assertNotIn(forbidden, " ".join(args))

    def test_interrupt_returns_signal_status(self):
        self.runner.cancel(signal.SIGTERM, None)
        self.assertEqual(self.runner.command("cancelled", ["never-run"]), 143)

    def test_output_masks_generated_password(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = self.runner.command("fixture", ["echo", "postgres://test:secret@host"], password="secret")
        self.assertEqual(rc, 0)
        self.assertNotIn("secret", output.getvalue())

    @unittest.skipUnless(os.getenv("RUNSKI_SHARD_INTEGRATION") == "1", "requires Docker and postgres:15")
    def test_docker_postgres(self):
        # The same table can be created concurrently because no service is shared.
        self.plan.update(testImage="postgres:15", guestTools=False, test="""
test ! -e .git
test -f Package.swift
test "$(cat "$RUNSKI_BUNDLE/archive")" = built
test "$(stat -f -c %T .)" = tmpfs
test "$(stat -f -c %T /tmp)" = tmpfs
test ! -w "$RUNSKI_BUNDLE"
test -w "$npm_config_cache"
psql -Xv ON_ERROR_STOP=1 "$DB_URL" -c 'CREATE TABLE smoke(x int)'
if [[ "$TEST_SLICE" == slice:1/3 ]]; then exit 13; fi
""")
        report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(report["exit"], 13)
        self.assertEqual([r["exit"] for r in report["shards"]], [13, 0, 0])
        for row in report["shards"]:
            self.assertGreaterEqual(row["test_start_s"], max(report["build"]["end_s"], row["service_ready_s"]))
        self.assertNotIn("postgres://", json.dumps(report))
        containers = subprocess.check_output(["docker", "ps", "-aq", "--filter", f"name={self.runner.prefix}"])
        self.assertFalse(containers)


if __name__ == "__main__":
    unittest.main()
