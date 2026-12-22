"""Run with python3 -I -B accelerators/shards/test_shards.py from the checkout."""

from concurrent.futures import ThreadPoolExecutor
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

    def fake_docker(self):
        docker = self.work / "docker"
        docker.write_text("""#!/bin/sh
set -eu
echo "$*" >> "$CASE_DIR/calls"
if [ "$1" = image ]; then exit "$INSPECT"; fi
test "$1" = pull
number=$(wc -l < "$CASE_DIR/calls")
if [ "$number" -le "$FAIL_UNTIL" ]; then
    if [ "$number" -gt 2 ]; then FAILURE=${LATER_FAILURE:-$FAILURE}; fi
    echo "$FAILURE" >&2
    exit 1
fi
""")
        docker.chmod(0o700)
        return patch.dict(os.environ, PATH=str(self.work) + os.pathsep + os.environ["PATH"],
                          CASE_DIR=str(self.work), INSPECT="1", FAIL_UNTIL="2", LATER_FAILURE="",
                          FAILURE="Error response from daemon: unexpected status from HEAD "
                                  "request to https://registry.example/v2/db/manifests/test: 429 Too Many Requests")

    def test_rate_limit_retries_the_same_pull_and_stops_on_success(self):
        image = "registry.example/db:15@sha256:" + "a" * 64
        with self.fake_docker(), patch.object(self.runner.cancel_event, "wait", return_value=False) as wait:
            self.runner.prepare(image)
        wait.assert_called_once()
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         [f"image inspect {image}", f"pull {image}", f"pull {image}"])

    def test_a_limited_library_image_comes_from_its_copy(self):
        digest = "@sha256:" + "a" * 64
        image, copy = f"public.ecr.aws/docker/library/db:15{digest}", f"mirror.gcr.io/library/db{digest}"
        self.plan["postgres"]["image"] = image
        limit = "Error response from daemon: error from registry: Data limit exceeded"
        with self.fake_docker(), patch.dict(os.environ, FAILURE=limit), \
             patch.object(self.runner.cancel_event, "wait") as wait:
            self.runner.prepare(image)
        wait.assert_not_called()
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         [f"image inspect {image}", f"pull {image}", f"pull {copy}"])
        self.assertEqual(self.runner.copies, {image: copy})
        # Both limited: wait, then ask the first one again.
        (self.work / "calls").unlink()
        with self.fake_docker(), patch.dict(os.environ, FAILURE=limit, FAIL_UNTIL="3"), \
             patch.object(self.runner.cancel_event, "wait", return_value=False) as wait:
            self.runner.prepare(image)
        wait.assert_called_once()
        self.assertEqual((self.work / "calls").read_text().splitlines()[1:],
                         [f"pull {image}", f"pull {copy}", f"pull {image}"])
        # A wrong name, or an image without a digest, has no copy.
        for other, failure in ((image, "manifest unknown"), ("public.ecr.aws/docker/library/db:15", limit)):
            (self.work / "calls").unlink()
            with self.subTest(image=other), self.fake_docker(), \
                 patch.dict(os.environ, FAILURE=failure, FAIL_UNTIL="99"), \
                 patch.object(self.runner.cancel_event, "wait", return_value=False), \
                 self.assertRaisesRegex(RuntimeError, "Failed to pull"):
                self.runner.prepare(other)
            self.assertNotIn("mirror", (self.work / "calls").read_text())

    def test_cached_image_and_permanent_failures_never_retry(self):
        with self.fake_docker(), patch.object(self.runner.cancel_event, "wait") as wait:
            with patch.dict(os.environ, INSPECT="0"):
                self.runner.prepare("cached")
            for failure in ("403 Forbidden", "manifest unknown", "digest mismatch", "layer 429: error"):
                with self.subTest(failure=failure), patch.dict(os.environ, FAILURE=failure, FAIL_UNTIL="99"), \
                     self.assertRaisesRegex(RuntimeError, "Failed to pull"):
                    self.runner.prepare("missing")
        wait.assert_not_called()
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         ["image inspect cached"] + ["image inspect missing", "pull missing"] * 4)

    def test_rate_limit_then_denial_stops_immediately(self):
        with self.fake_docker(), patch.dict(os.environ, LATER_FAILURE="403 Forbidden", FAIL_UNTIL="99"), \
             patch.object(self.runner.cancel_event, "wait", return_value=False) as wait, \
             self.assertRaisesRegex(RuntimeError, "Failed to pull"):
            self.runner.prepare("fixture")
        wait.assert_called_once()
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         ["image inspect fixture", "pull fixture", "pull fixture"])

    def test_repeated_rate_limit_fails_all_waiters_after_one_retry_budget(self):
        self.plan["testImage"] = self.plan["postgres"]["image"]
        with self.fake_docker(), patch.dict(os.environ, FAILURE="toomanyrequests: slow down", FAIL_UNTIL="99"), \
             patch.object(self.runner.cancel_event, "wait", return_value=False) as wait, \
             patch.object(shards.secrets, "randbelow", return_value=0), \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()), \
             patch.object(self.runner, "postgres") as postgres, patch.object(self.runner, "test_args") as tests:
            report = self.runner.execute()
        self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 15, 40])
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         ["image inspect postgres:15"] + ["pull postgres:15"] * 4)
        self.assertNotEqual(report["exit"], 0)
        self.assertTrue(all(row["exit"] != 0 for row in report["shards"]))
        postgres.assert_not_called()
        tests.assert_not_called()

    def test_cancel_interrupts_backoff_before_a_second_pull(self):
        waiting = threading.Event()
        original = self.runner.cancel_event.wait

        def pause(seconds):
            waiting.set()
            return original(seconds)

        with self.fake_docker(), patch.object(self.runner.cancel_event, "wait", pause), \
             ThreadPoolExecutor(max_workers=1) as pool:
            attempt = pool.submit(self.runner.prepare, "fixture")
            self.assertTrue(waiting.wait(3))
            self.runner.cancel(signal.SIGTERM, None)
            with self.assertRaises(RuntimeError):
                attempt.result(timeout=1)
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         ["image inspect fixture", "pull fixture"])
        self.assertEqual(self.runner.cancelled, 143)
        self.assertFalse(self.runner.active)

    def test_budget_and_tie_breaks(self):
        self.assertEqual(shards.validate(self.plan), [4, 3, 2])
        self.assertEqual(shards.allocate(2, dict(budget=4, min=1, max=3, weights=[100, 200])), [2, 2])
        self.assertEqual(shards.allocate(3, dict(budget=5, min=1, max=2)), [2, 2, 1])

    def test_invalid_plans(self):
        variants = [
            {"shards": True}, {"shards": 0}, {"extra": {}}, {"testImage": "--privileged"},
            {"test": ""}, {"partitionEnv": "DB_URL"}, {"partitionEnv": "HOME"},
            {"verify": None}, {"verify": 4}, {"verify": " "}, {"verify": "bad\x00cmd"},
            {"prepare": None}, {"prepare": 4}, {"prepare": " "}, {"prepare": "bad\x00cmd"},
            {"partitionEnv": "RUNSKI_PREPARED"}, {"postgres": dict(self.plan["postgres"], urlEnv="RUNSKI_PREPARED")},
            {"postgres": dict(self.plan["postgres"], user="a:b")}, {"guestTools": "false"},
        ]
        for bad in ({"budget": 4}, {"budget": 13}, {"weights": [1, 2]}, {"weights": [1, 0, 3]}):
            variants.append({"workers": dict(self.plan["workers"], **bad)})
        for update in variants:
            with self.subTest(update=update), self.assertRaises(ValueError):
                shards.validate(dict(self.plan, **update))

    def test_postgres_settings_never_replace_the_disposable_defaults(self):
        pg = self.plan["postgres"]
        for settings in ("jit=off", {"fsync": "on"}, {"listen_addresses": "*"}, {"JIT": "off"}, {"jit": False},
                         {"jit": ""}, {"jit": "off\n"}, {"-c": "x"}):
            pg["settings"] = settings
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                shards.validate(self.plan)
        pg["settings"] = {"jit": "off", "shared_preload_libraries": "pg_stat_statements"}
        shards.validate(self.plan)
        calls = []
        with patch.object(self.runner, "command", side_effect=lambda label, args, *rest: calls.append(args) or 0):
            self.runner.postgres("db", pg, "secret")
        server = calls[0][calls[0].index("postgres:15") + 1:]
        self.assertEqual(server, [
            "-c", "jit=off", "-c", "shared_preload_libraries=pg_stat_statements", "-c", "listen_addresses=127.0.0.1",
            "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"])
        self.assertNotIn("secret", " ".join(calls[0]))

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

    def test_prepare_overlaps_build_in_a_clean_copy_and_mounts_only_output(self):
        self.plan.pop("postgres")
        self.plan["prepare"] = """
test -f Package.swift || test -f run.py
test ! -e .git
test -z "${RUNSKI_BUNDLE+x}${JOB_TOKEN+x}"
test -z "$(ls -A "$RUNSKI_PREPARED")"
echo isolated > "$HOME/private"
echo prepared > "$RUNSKI_PREPARED/cache"
"""
        self.plan["build"] = 'test -z "${RUNSKI_PREPARED+x}"; ' + self.plan["build"]
        self.plan["verify"] = 'test -z "${RUNSKI_PREPARED+x}"'
        together = threading.Barrier(2, timeout=5)
        execute = self.runner.command
        launches = []

        def command(label, args, env, *rest, **kwargs):
            if label == "prepare":
                self.assertEqual(kwargs["cwd"], self.work / "prepare-src")
                self.assertEqual(env["HOME"], str(self.work / "prepare-home"))
            if label in ("prepare", "build") and args[0] == "bash":
                together.wait()
            if label.startswith("slice:"):
                launches.append((args, env["RUNSKI_PREPARED"]))
                return 0
            return execute(label, args, env, *rest, **kwargs)

        with patch.dict(os.environ, RUNSKI_BUNDLE="old", RUNSKI_PREPARED="old", JOB_TOKEN="unused"), \
             patch.object(self.runner, "prepare"), patch.object(self.runner, "command", command), \
             patch.object(self.runner, "container", return_value=contextlib.nullcontext()):
            report = self.runner.execute(shards.validate(self.plan))
        self.assertEqual(report["exit"], 0)
        self.assertEqual(report["prepare"]["exit"], 0)
        self.assertEqual((self.work / "prepared/cache").read_text(), "prepared\n")
        self.assertEqual(len(launches), 3)
        for args, path in launches:
            self.assertEqual(path, "/runski/prepared")
            self.assertIn("RUNSKI_PREPARED", args)
            self.assertIn(f"type=bind,src={self.work}/prepared,dst={path},readonly", args)
            self.assertNotIn("prepare-home", " ".join(args))
            self.assertNotIn("prepare-src", " ".join(args))
        for row in report["shards"]:
            self.assertGreaterEqual(row["test_start_s"], max(report["build"]["end_s"], report["prepare"]["end_s"]))

    def test_prepare_failure_never_launches_slices(self):
        self.plan.pop("postgres")
        for command, status in (('touch "$RUNSKI_PREPARED/partial"; exit 31 | true', 31),
                                ("true", 1), ('kill -TERM "$$"', 143),
                                ('rmdir "$RUNSKI_PREPARED"; ln -s "$PWD" "$RUNSKI_PREPARED"', 1)):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                self.plan["prepare"] = command
                runner = shards.Runner(self.plan, Path(tmp))
                with patch.object(runner, "prepare"), patch.object(runner, "test_args") as tests, \
                     patch.object(runner, "container", return_value=contextlib.nullcontext()), \
                     contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as log:
                    report = runner.execute(shards.validate(self.plan))
                self.assertEqual(report["exit"], status)
                self.assertEqual(report["prepare"]["exit"], status)
                self.assertIn(f"[prepare] Failed with exit status {status}. No slice will run.", log.getvalue())
                self.assertTrue(all(row["skipped"] == "preparation failed" for row in report["shards"]))
                tests.assert_not_called()
                self.assertFalse(runner.active)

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
        self.assertNotIn("prepare", report)
        self.assertFalse((self.work / "prepared").exists())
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
        for forbidden in ("not-for-argv", "--privileged", "docker.sock", "credentials.toml", "--publish",
                          "RUNSKI_PREPARED", "/runski/prepared"):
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
        self.plan["prepare"] = 'echo seed > "$RUNSKI_PREPARED/cache"'
        self.plan.update(testImage="postgres:15", guestTools=False, test="""
test ! -e .git
test -f Package.swift || test -f run.py
test "$(cat "$RUNSKI_BUNDLE/archive")" = built
test "$(stat -f -c %T .)" = tmpfs
test "$(stat -f -c %T /tmp)" = tmpfs
test ! -w "$RUNSKI_BUNDLE"
test -w "$npm_config_cache"
test ! -w "$RUNSKI_PREPARED"
cp -R "$RUNSKI_PREPARED/." "$npm_config_cache/"
echo "$TEST_SLICE" > "$npm_config_cache/cache"
test "$(cat "$RUNSKI_PREPARED/cache")" = seed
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
