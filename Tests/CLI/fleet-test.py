"""Offline tests. Neither SSH nor GitHub is contacted."""
import contextlib
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import fleet


def example():
    return dict(repository="example/app", pool="ci", hosts=[dict(alias="studio-a", slots=2),
                                                          dict(alias="studio-b", slots=1)])


class Stop:
    def __init__(self, limit):
        self.tick = 0
        self.limit = limit

    def is_set(self):
        return self.tick >= self.limit

    def wait(self, seconds):
        self.tick += 1
        return self.is_set()


class FakeChild:
    def __init__(self, result=None, output=b"RUNSKI_CLEAN_0\n"):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(output)
        self.result = result

    def poll(self):
        return self.result

    def terminate(self):
        self.result = -15

    def wait(self, timeout=None):
        return self.result


class Fleet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = fleet.config(example())
        for attr, value in (("api", b"test-registration"), ("inventory", {})):
            mock = patch.object(fleet, attr, return_value=value)
            setattr(self, attr, mock.start())
            self.addCleanup(mock.stop)
        self.launch = patch.object(fleet.subprocess, "Popen", side_effect=lambda *a, **k: FakeChild(0)).start()
        self.addCleanup(patch.stopall)
        for stream in ("stdout", "stderr"):
            output = patch.object(sys, stream, io.StringIO())
            setattr(self, stream, output.start())
            self.addCleanup(output.stop)

    def test_validation_and_dry_run(self):
        for change in (dict(repository="a/b/../c"), dict(pool="ci;false"), dict(idle=4), dict(ssh_config="/tmp/untrusted"),
                       dict(local=True), dict(recover_after_reboot=True),
                       dict(hosts=[dict(alias="-oProxyCommand", slots=1)]),
                       dict(hosts=[dict(alias="a", slots=True)]), dict(labels=["x64"]),
                       dict(hosts=[dict(alias="A", slots=1), dict(alias="a", slots=1)]),
                       dict(labels=["oops;exit"]), dict(foo=True), dict(lifetime=0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fleet.config(dict(example(), **change))
        with patch.object(sys, "argv", ["fleet.py", "pool.json", "--check"]), \
             patch.object(Path, "read_text", return_value=json.dumps(example())), \
             patch.object(fleet, "locked") as lock:
            self.assertEqual(fleet.main(), 0)
            lock.assert_not_called()
        self.api.assert_not_called()
        self.launch.assert_not_called()

    def test_local_is_explicit_exclusive_and_single_host(self):
        data = dict(example(), hosts=[dict(alias="localhost", slots=3)])
        argv = ["fleet.py", "sample.json", "--check", "--local"]
        with patch.object(sys, "argv", argv), patch.object(Path, "read_text") as source:
            for invalid in (example(), dict(example(), hosts=[dict(alias="remote", slots=1)]),
                            dict(example(), hosts=data["hosts"] + example()["hosts"])):
                source.return_value = json.dumps(invalid)
                with self.assertRaisesRegex(ValueError, "localhost"):
                    fleet.main()
            source.return_value = json.dumps(data)
            self.assertEqual(fleet.main(), 0)
            argv.extend(["--ssh-config", "/some/config"])
            with self.assertRaises(SystemExit):
                fleet.main()
        cfg = fleet.config(data)
        self.assertEqual(fleet.command(cfg, cfg["hosts"][0], "ci.test")[0], "ssh")
        self.api.assert_not_called()
        self.launch.assert_not_called()

    def test_local_requires_exact_final_platform_marker(self):
        self.cfg["local"] = True
        self.cfg["hosts"] = [dict(alias="localhost", cpus=4, memory=8, slots=1)]
        for code, output in [(0, b""), (0, b"RUNSKI_MACOS_CLEAN=1\n"),
                             (0, b"prefixRUNSKI_LINUX_CLEAN=1\n"),
                             (0, b"RUNSKI_LINUX_CLEAN=1\nlog\n"),
                             (-15, b"RUNSKI_LINUX_CLEAN=1\n")]:
            with self.subTest(code=code, output=output):
                self.launch.side_effect = [FakeChild(code, output)]
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    fleet.run(self.cfg, self.root, True, Stop(3))
        self.assertEqual(len(list(self.root.glob("*.active"))), 5)
        self.launch.side_effect = [FakeChild(124, b"prior output\nRUNSKI_LINUX_CLEAN=1\n")]
        self.assertEqual(fleet.run(self.cfg, self.root, True, Stop(3)), 1)
        self.assertIn("supervisor exited 124", self.stdout.getvalue())

    def test_rosetta_is_an_explicit_linux_option(self):
        for change in (dict(rosetta=1), dict(rosetta="false"), dict(rosetta=None),
                       dict(labels=["RUNSKI-ROSETTA"]),
                       dict(rosetta=True, platform="macos",
                            image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fleet.config(dict(example(), **change))
        for setting in ({}, dict(rosetta=False), dict(rosetta=True)):
            cfg = fleet.config(dict(example(), **setting))
            expected = setting.get("rosetta", False)
            remote = fleet.command(cfg, cfg["hosts"][0], "ci.test")
            self.assertEqual("--rosetta" in shlex.split(remote[-1])[-1], expected)
            local = fleet.command(dict(cfg, local=True), cfg["hosts"][0], "ci.test")
            self.assertEqual("--rosetta" in local, expected)

    def test_operator_can_pin_a_local_linux_binary(self):
        cfg = dict(self.cfg, local=True)
        host = cfg["hosts"][0]
        with patch.dict(os.environ, RUNSKI_BIN="/opt/tools/runski"):
            self.assertEqual(fleet.command(cfg, host, "ci.test")[0], "/opt/tools/runski")
            self.assertNotIn("/opt/tools/runski", fleet.command(self.cfg, host, "ci.test")[-1])
            self.assertTrue(fleet.command(dict(cfg, platform="macos", image="test"), host,
                                          "ci.test")[0].endswith("/macos-worker.sh"))
        with patch.dict(os.environ, RUNSKI_BIN="./runski"), self.assertRaises(ValueError):
            fleet.command(cfg, host, "ci.test")
        with self.assertRaises(ValueError):
            fleet.config(dict(example(), RUNSKI_BIN="/opt/tools/runski"))

    def test_web_profile_linux_only_and_labels_are_reserved(self):
        cfg = fleet.config(dict(example(), profile="web"))
        self.assertEqual(fleet.run(cfg, self.root, True, Stop(3)), 0)
        for call in self.launch.call_args_list:
            shell = shlex.split(call.args[0][-1])[-1]
            self.assertIn("--profile web", shell)
            self.assertNotIn("runski-rust", shell)
        for changes in (dict(profile="web", platform="macos",
                             image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64),
                        dict(labels=["RUNSKI-WEB"]), dict(profile="web", labels=["runski-rust"])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                fleet.config(dict(example(), **changes))

    def test_macos_requires_a_pinned_image_and_separate_supervisor(self):
        image = "ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64
        for setting in (dict(platform="other"), dict(platform="macos"), dict(image=image),
                        dict(platform="macos", image=image[:-1]),
                        dict(platform="macos", image="ghcr.io/cirruslabs/macos-example:latest"),
                        dict(platform="macos", image="file:///tmp/local"),
                        dict(labels=["runski-macos"])):
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                fleet.config(dict(example(), **setting))
        cfg = fleet.config(dict(example(), platform="macos", image=image))
        self.assertEqual(fleet.run(cfg, self.root, True, Stop(3)), 0)
        for call in self.launch.call_args_list:
            shell = shlex.split(call.args[0][-1])[-1]
            self.assertIn('"$HOME/.local/share/runski/macos-worker.sh"', shell)
            self.assertIn("RUNSKI_MACOS_CLEAN=1", shell)
            self.assertNotIn("test-registration", shell)
            self.assertIn(image, shell)

    def test_config_path_is_cli_only(self):
        path = self.root / "host config"
        path.touch()
        argv = ["fleet.py", "pool.json", "--ssh-config", str(path), "--once"]
        with patch.object(sys, "argv", argv), patch.object(Path, "read_text", return_value=json.dumps(example())), \
             patch.object(fleet, "locked"), patch.object(fleet, "run", return_value=0) as run, \
             patch.object(fleet.signal, "signal"), patch.object(fleet.os, "umask"):
            self.assertEqual(fleet.main(), 0)
            cfg = run.call_args.args[0]
            cmd = fleet.command(cfg, cfg["hosts"][0], "ci.test")
            self.assertEqual(cmd[-5:-1], ["-F", str(path), "--", "studio-a"])
            argv[3] = "relative/file"
            with self.assertRaises(ValueError):
                fleet.main()

    def test_overlap_and_stale_slot(self):
        with fleet.locked(self.root, "ci"):
            with self.assertRaises(RuntimeError):
                with fleet.locked(self.root, "ci"):
                    self.fail("double owner")
        self.launch.side_effect = lambda *a, **k: FakeChild(255)
        with self.assertRaises(RuntimeError):
            fleet.run(self.cfg, self.root, True, Stop(3))
        with self.assertRaises(ValueError):
            with fleet.locked(self.root, "ci"):
                self.fail("lost SSH reservations were forgotten")

    def test_once_bounds_and_token_hygiene(self):
        self.cfg["labels"] = ["pool-a"]
        self.assertEqual(fleet.run(self.cfg, self.root, True, Stop(3)), 0)
        self.assertEqual(self.api.call_count, 3)
        commands = [c.args[0] for c in self.launch.call_args_list]
        self.assertEqual([c[-2] for c in commands], ["studio-a", "studio-b", "studio-a"])
        self.assertEqual(len({c[-1] for c in commands}), 3)
        for cmd in commands:
            self.assertIn("--labels pool-a", cmd[-1])
            self.assertIn("--profile rust", cmd[-1])
        for data in (str(self.launch.call_args_list), self.stdout.getvalue(), self.stderr.getvalue()):
            self.assertNotIn("test-registration", data)
        self.assertFalse(list(self.root.glob("*.active")))

    def test_busy_replenishes_and_offline_does_not(self):
        self.launch.side_effect = lambda *a, **k: FakeChild()
        def busy(repo, prefix):
            return {p.stem: True for p in self.root.glob("*.active")}
        self.inventory.side_effect = busy
        self.assertEqual(fleet.run(self.cfg, self.root, False, Stop(5)), 130)
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(len(list(self.root.glob("*.active"))), 3)
        self.launch.reset_mock()
        self.inventory.side_effect = None
        self.assertEqual(fleet.run(self.cfg, self.root, False, Stop(4)), 130)
        self.assertEqual(self.launch.call_count, 1)

    def test_full_local_linux_pool_rechecks_on_exit_and_keeps_retired_lease(self):
        cfg = fleet.config(dict(example(), hosts=[dict(alias="localhost", slots=1)]))
        cfg["local"] = True
        clean = b"RUNSKI_LINUX_CLEAN=1\n"
        first = FakeChild(None, clean)
        reads, launches = [], []

        class Clock:
            now = 0
            done = False

            def is_set(self):
                return self.done or self.now >= 180

            def wait(self, seconds):
                self.now += seconds
                if self.now >= 92.1:
                    first.result = 0
                return self.is_set()

        clock = Clock()

        def inventory(repo, prefix):
            reads.append(clock.now)
            # The VM starts registering at 15s, appears at 30s, exits at
            # 92.1s and stays in the inventory through one more sample.
            return {launches[0][1]: False} if 30 <= clock.now < 100 else {}

        def launch(argv, **kwargs):
            launches.append((clock.now, argv[5]))
            if len(launches) == 1:
                return first
            clock.done = True
            return FakeChild(0, clean)

        self.inventory.side_effect, self.launch.side_effect = inventory, launch
        with patch.object(fleet.time, "monotonic", side_effect=lambda: clock.now):
            self.assertEqual(fleet.run(cfg, self.root, False, clock), 130)
        self.assertEqual(reads, [0, 15, 30, 90, 92.25, 107.25])
        self.assertEqual([t for t, _ in launches], [0, 107.25])
        self.assertNotEqual(launches[0][1], launches[1][1])

    def test_local_mac_exit_wakes_only_after_teardown_and_registration_clear(self):
        cfg = fleet.config(dict(example(), platform="macos", hosts=[dict(alias="localhost", slots=1)],
                                image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64))
        cfg["local"] = True
        clean = b"RUNSKI_MACOS_CLEAN=1\n"

        class Clock:
            now = 0
            done = False

            def is_set(self):
                return self.done or self.now >= 60

            def wait(self, seconds):
                self.now += seconds
                if self.now >= 15.1:
                    first.result = 0
                return self.is_set()

        for lingering in (False, True):
            with self.subTest(lingering=lingering):
                clock = Clock()
                first = FakeChild(None, clean)
                reads, launches = [], []

                def inventory(repo, prefix):
                    reads.append(clock.now)
                    if lingering and len(reads) == 3:
                        return {launches[0][1]: False}
                    return {}

                def launch(argv, **kwargs):
                    launches.append((clock.now, argv[2]))
                    if len(launches) == 1:
                        return first
                    clock.done = True
                    return FakeChild(0, clean)

                self.inventory.side_effect, self.launch.side_effect = inventory, launch
                with patch.object(fleet.time, "monotonic", side_effect=lambda: clock.now):
                    self.assertEqual(fleet.run(cfg, self.root, False, clock), 130)
                # The first exit is 100ms into the next 15s inventory period.
                # Check GitHub once on exit and keep the lease if the name remains.
                self.assertEqual(reads, [0, 15, 15.25] + ([30.25] if lingering else []))
                self.assertEqual([at for at, _ in launches], [0, reads[-1]])
                self.assertNotEqual(launches[0][1], launches[1][1])
                self.assertEqual([p.stem for p in self.root.glob("*.retired")], [launches[1][1]])
                (self.root / (launches[1][1] + ".retired")).unlink()

    def test_local_mac_missing_cleanup_marker_stops_before_replacement(self):
        cfg = fleet.config(dict(example(), platform="macos", hosts=[dict(alias="localhost", slots=1)],
                                image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64))
        cfg["local"] = True
        self.launch.side_effect = [FakeChild(0, b"")]
        stop = Stop(2)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            fleet.run(cfg, self.root, False, stop)
        self.assertEqual(stop.tick, 1)  # An immediate exit still observes the first interval.
        self.assertEqual(self.inventory.call_count, 1)
        self.assertEqual(len(list(self.root.glob("*.active"))), 1)

    def test_backoff_and_inventory_failure(self):
        self.launch.side_effect = lambda *a, **k: FakeChild(0, b"RUNSKI_CLEAN_1\n")
        cfg = fleet.config(dict(example(), hosts=[dict(alias="mac", slots=1)]))
        with patch.object(fleet.time, "monotonic", return_value=100):
            fleet.run(cfg, self.root, False, Stop(10))
        self.assertEqual(self.launch.call_count, 1)
        self.inventory.side_effect = subprocess.TimeoutExpired("gh", 30)
        fleet.run(cfg, self.root, False, Stop(5))
        self.assertEqual(self.launch.call_count, 1)

    def test_zero_exit_without_cleanup_ack_is_uncertain(self):
        self.launch.side_effect = lambda *a, **k: FakeChild(0, b"")
        with self.assertRaises(RuntimeError):
            fleet.run(self.cfg, self.root, True, Stop(3))
        self.assertTrue(list(self.root.glob("*.active")))

    def test_ssh_loss_does_not_interrupt_other_hosts_or_reuse_the_slot(self):
        self.cfg["idle"] = 2
        for once in (True, False):
            with self.subTest(once=once), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                stop = Stop(6)
                peer = FakeChild()
                peer.poll = lambda: 0 if stop.tick >= 3 else None
                self.launch.reset_mock()
                self.launch.side_effect = [FakeChild(255, b""), peer, FakeChild(0)]
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    fleet.run(self.cfg, root, once, stop)
                self.assertEqual(stop.tick, 3)
                self.assertIsNone(peer.result)  # terminate() was never called.
                self.assertEqual(self.launch.call_count, 3 if once else 2)
                self.assertEqual([p.read_text() for p in root.glob("*.active")], ["example/app studio-a\n"])

    def test_timed_out_registration_only_pauses_one_slot(self):
        # Simulate the timeout of an idle VM and a GitHub registration
        # which survives it. Confirm another host can start immediately.
        residual = "ci." + "a" * 20
        self.inventory.side_effect = [{}, {residual: False}, {residual: False}, {}]
        self.launch.side_effect = [FakeChild(0, b"RUNSKI_CLEAN_124\n"), FakeChild(0), FakeChild()]
        with patch.object(fleet.secrets, "token_hex", side_effect=[c * 20 for c in "abc"]), \
             patch.object(fleet.time, "monotonic", side_effect=range(0, 1000, 10)):
            self.assertEqual(fleet.run(self.cfg, self.root, False, Stop(4)), 130)
        hosts = [call.args[0][-2] for call in self.launch.call_args_list]
        self.assertEqual(hosts, ["studio-a", "studio-b", "studio-b"])
        self.assertEqual(self.stderr.getvalue().count("slot paused for " + residual), 1)
        self.assertIn("verify it is offline", self.stderr.getvalue())
        self.assertFalse(list(self.root.glob("*.retired")))

    def test_retired_lease_survives_outage_and_restart(self):
        name = "ci." + "b" * 20
        lease = self.root / (name + ".retired")
        self.inventory.side_effect = [{}, subprocess.TimeoutExpired("gh", 30)]
        with patch.object(fleet.secrets, "token_hex", return_value="b" * 20):
            fleet.run(self.cfg, self.root, False, Stop(2))
        self.assertEqual(lease.read_text(), "example/app studio-a\n")
        self.inventory.side_effect = None
        self.inventory.return_value = {name: False}
        self.launch.reset_mock()
        with self.assertRaises(RuntimeError):
            fleet.run(self.cfg, self.root, True, Stop(1))
        self.launch.assert_not_called()
        self.launch.side_effect = lambda *a, **k: FakeChild()
        fleet.run(self.cfg, self.root, False, Stop(1))
        self.assertEqual(self.launch.call_args.args[0][-2], "studio-b")
        self.assertTrue(lease.is_file())
        self.assertIn(name, self.stderr.getvalue())

    def test_retired_slot_reused_only_when_registration_absent(self):
        name = "ci." + "c" * 20
        lease = self.root / (name + ".retired")
        lease.write_text("example/app studio-a\n")
        cfg = fleet.config(dict(example(), hosts=[dict(alias="studio-a", slots=1)]))
        self.inventory.side_effect = [{name: True}, {name: False}, {}]
        self.launch.side_effect = lambda *a, **k: FakeChild()
        fleet.run(cfg, self.root, False, Stop(3))
        self.assertEqual(self.launch.call_count, 1)
        self.assertFalse(lease.exists())
        self.assertNotIn(name, self.launch.call_args.args[0][-1])

    def test_retired_lease_cannot_hide_unknown_or_foreign_registration(self):
        name = "ci." + "d" * 20
        lease = self.root / (name + ".retired")
        lease.write_text("another/app studio-a\n")
        with self.assertRaises(ValueError):
            fleet.run(self.cfg, self.root, False, Stop(2))
        lease.write_text("example/app studio-a\n")
        self.inventory.return_value = {name: False, "ci.another": True}
        fleet.run(self.cfg, self.root, False, Stop(2))
        self.launch.assert_not_called()
        self.assertTrue(lease.exists())

    def test_existing_registration_blocks_new_pool(self):
        self.inventory.return_value = {"ci.existing": False}
        with self.assertRaises(RuntimeError):
            fleet.run(self.cfg, self.root, True, Stop(1))
        self.launch.assert_not_called()


class CacheDisk(unittest.TestCase):
    """Only a verified job on the chosen branch can change what later guests start with."""
    WORKFLOW = ".github/workflows/warm.yml"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.offers = self.folder / "offers"
        self.offers.mkdir()
        self.cfg = fleet.config(self.settings())
        self.run = dict(path=self.WORKFLOW, event="schedule", branch="main", source="example/app")
        self.jobs = []
        done = patch.object(fleet.subprocess, "run", side_effect=self.gh)
        self.gh_calls = done.start()
        self.addCleanup(done.stop)
        output = patch.object(sys, "stdout", io.StringIO())
        output.start()
        self.addCleanup(output.stop)

    def settings(self, **change):
        return dict(dict(example(), hosts=[dict(alias="localhost", slots=2)], profile="web", prepared=True,
                         warm=dict(disk=60, workflow=self.WORKFLOW)), **change)

    def gh(self, args, **options):
        self.assertEqual(args[:2], ["gh", "api"])
        self.assertTrue(args[5].startswith("repos/example/app/actions/runs/"))
        rows = self.jobs if "/jobs" in args[5] else [self.run]
        return subprocess.CompletedProcess(args, 0, "\n".join(map(json.dumps, rows)).encode())

    def offer(self, digit="1", request="900 1\n", data="new"):
        name = "ci." + digit * 20
        (self.offers / (name + ".raw")).write_text(data)
        if request is not None:
            (self.offers / (name + ".offer")).write_text(request)
        self.jobs.append(dict(runner_name=name, status="completed", conclusion="success"))
        return name

    def settle(self):
        self.kept = fleet.settle_warm(self.cfg, self.folder)
        disk = self.folder / "ci.raw"
        return disk.read_text() if disk.exists() else None, len(list(self.offers.iterdir()))

    def test_settings(self):
        self.assertEqual(self.cfg["warm"]["branch"], "main")
        args = fleet.command(dict(self.cfg, local=True), self.cfg["hosts"][0], "ci." + "1" * 20)
        self.assertEqual(args[-3:], ["--prepared", "--warm-disk", "60"])
        plain = fleet.command(fleet.config(example()), example()["hosts"][0] | dict(cpus=4, memory=8), "ci.x")
        self.assertNotIn("--prepared", plain[-1])
        mac = dict(platform="macos", profile="base", image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64)
        for change in (dict(prepared=1), dict(prepared=False), dict(warm=60), dict(warm={}), mac,
                       dict(warm=dict(disk=10, workflow=self.WORKFLOW)), dict(warm=dict(disk=60)),
                       dict(warm=dict(disk=60, workflow="other/warm.yml")),
                       dict(warm=dict(disk=60, workflow=".github/workflows/../../x.yml")),
                       dict(warm=dict(disk=60, workflow=self.WORKFLOW, branch="a b")),
                       dict(warm=dict(disk=60, workflow=self.WORKFLOW, extra=1))):
            with self.subTest(change=change), self.assertRaises((ValueError, KeyError)):
                fleet.config(self.settings(**change))
        with patch.object(sys, "argv", ["fleet.py", "x.json", "--check"]), \
             patch.object(Path, "read_text", return_value=json.dumps(self.settings())), \
             self.assertRaisesRegex(ValueError, "--local"):
            fleet.main()

    def test_a_verified_job_replaces_the_disk(self):
        (self.folder / "ci.raw").write_text("old")
        self.offer()
        self.assertEqual(self.settle(), ("new", 0))
        self.assertTrue(self.kept)
        self.gh_calls.reset_mock()
        self.assertEqual(self.settle(), ("new", 0))
        self.assertFalse(self.kept)
        self.gh_calls.assert_not_called()

    def test_every_other_job_is_discarded(self):
        original = dict(self.run)
        for change in (dict(event="pull_request"), dict(event="pull_request_target"), dict(event="workflow_run"),
                       dict(branch="feature"), dict(source="fork/app"), dict(source=None),
                       dict(path=".github/workflows/ci.yml")):
            with self.subTest(change=change):
                self.run = dict(original, **change)
                self.offer()
                self.assertEqual(self.settle(), (None, 0))
                self.assertFalse(self.kept)
        self.run = original
        for conclusion in ("failure", "cancelled", None):
            self.jobs = []
            self.offer()
            self.jobs[0]["conclusion"] = conclusion
            self.assertEqual(self.settle(), (None, 0))

    def test_waits_for_github_but_not_forever(self):
        name = self.offer()
        for rows in ([], [dict(self.jobs[0], status="in_progress", conclusion=None)],
                     [dict(self.jobs[0], runner_name="ci." + "2" * 20)], self.jobs * 2):
            self.jobs = rows
            self.assertEqual(self.settle(), (None, 2))
        self.gh_calls.side_effect = subprocess.TimeoutExpired("gh", 60)
        self.assertEqual(self.settle(), (None, 2))
        with patch.object(fleet.time, "time", return_value=time.time() + 901):
            self.assertEqual(self.settle(), (None, 0))
        self.assertFalse((self.offers / (name + ".raw")).exists())

    def test_latest_run_wins_and_unfinished_offers_expire(self):
        self.offer("1", "902 1\n", "newest")
        self.offer("2", "901 3\n", "older")
        self.offer("3", None, "unfinished")
        self.offer("4", "../901 1\n", "malformed")
        self.offer("5", "1000 1\n", "other pool")
        for path in self.offers.glob("ci.5*"):
            path.rename(path.with_name("other." + path.name[3:]))
        self.assertEqual(self.settle(), ("newest", 5))
        with patch.object(fleet.time, "time", return_value=time.time() + 901):
            self.assertEqual(self.settle(), ("newest", 2))


class NightlyRefresh(unittest.TestCase):
    def setUp(self):
        self.cfg = fleet.config(dict(example(), hosts=[dict(alias="localhost", slots=1)], prepared=True))
        self.cfg["local"] = True
        self.children = []
        launch = patch.object(fleet.subprocess, "Popen", side_effect=self.start)
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        output = patch.object(sys, "stdout", io.StringIO())
        output.start()
        self.addCleanup(output.stop)
        self.output = b"log\nRUNSKI_LINUX_CLEAN=1\n"

    def start(self, args, **options):
        self.assertEqual(args[-1], "--prepare-only")
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(set(options["env"]) - {"HOME", "USER", "LOGNAME"}, {"PATH"})
        child = FakeChild(output=self.output)
        child.returncode = 0
        self.children.append(child)
        return child

    def poll(self, refresh, *, day=1, hour=3, busy=False):
        now = time.struct_time((2026, 1, day, hour, 0, 0, 0, day, 0))
        with patch.object(fleet.time, "localtime", return_value=now):
            refresh.poll(busy)
        return len(self.children)

    def test_once_a_night_only_while_idle(self):
        refresh = fleet.Refresh(self.cfg)
        self.assertEqual(self.poll(refresh, hour=14), 0)
        self.assertEqual(self.poll(refresh, busy=True), 0)
        self.assertEqual(self.poll(refresh), 1)
        self.assertEqual(self.poll(refresh, day=2), 1)  # The first is still running.
        self.children[0].result = 0
        self.poll(refresh)
        self.assertEqual(self.poll(refresh), 1)
        self.assertEqual(self.poll(refresh, day=2), 2)

    def test_unconfirmed_cleanup_ends_refreshes(self):
        self.output = b"interrupted\n"
        refresh = fleet.Refresh(self.cfg)
        self.poll(refresh)
        self.children[0].result = 1
        self.poll(refresh)
        self.assertEqual(self.poll(refresh, day=2), 1)

    def test_other_pools_never_refresh(self):
        for change in (dict(prepared=False), dict(local=False)):
            self.assertEqual(self.poll(fleet.Refresh(dict(self.cfg, **change))), 0)
        self.assertEqual(self.poll(fleet.Refresh({})), 0)


class Prewarm(unittest.TestCase):
    clean = b"RUNSKI_MACOS_CLEAN=1\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = fleet.config(dict(example(), platform="macos", hosts=[dict(alias="localhost", slots=1)],
                                     image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64))
        self.cfg.update(local=True, prewarm_macos=True, retire_expired=True)
        self.children, self.writes, self.requests, self.kills = [], [], [], []
        self.tick = 0
        self.after = {}
        self.bad_marker = False
        self.addCleanup(patch.stopall)
        patch.object(fleet, "api", side_effect=self.token).start()
        patch.object(fleet, "registrations", side_effect=self.rows).start()
        patch.object(fleet.subprocess, "Popen", side_effect=self.launch).start()
        patch.object(fleet.os, "killpg", side_effect=self.kill).start()
        patch.object(fleet.time, "monotonic", side_effect=lambda: self.tick * 15).start()
        patch.object(fleet, "wait_for_refresh", side_effect=lambda stop, delay, watch: stop.wait(delay)).start()
        for name in ("stderr", "stdout"):
            patch.object(sys, name, io.StringIO()).start()

    def token(self, repo, path, method, query):
        self.assertEqual((repo, path, method, query), ("example/app", "/registration-token", "POST", ".token"))
        self.requests.append(self.tick)
        return f"example-{self.tick}".encode()

    def launch(self, argv, **kwargs):
        name = argv[2]
        warm = argv[-1] == "--standby"
        path = self.root / (name + (".standby" if warm else ".active"))
        self.assertEqual(path.read_text(), "example/app localhost\n")
        self.assertEqual(len(list(self.root.glob("*.active"))), 1)
        self.assertNotIn("example-", str(kwargs) + str(argv))
        proc = FakeChild(None, b"" if self.bad_marker and warm else self.clean)
        proc.name, proc.warm, proc.pid = name, warm, 1000 + len(self.children)
        proc.labels = [dict(name=x) for x in ["runski-macos-arm64", *argv[3].split(",")]]
        self.children.append(proc)
        test = self

        class Pipe(io.BytesIO):
            def write(self, data):
                active = [p.stem for p in test.root.glob("*.active")]
                test.assertEqual(active, [name])
                test.assertFalse(list(test.root.glob("*.standby")))
                test.assertFalse(list(test.root.glob("*.retired")))
                test.writes.append((test.tick, name, data))
                return super().write(data)

        proc.stdin = Pipe()
        return proc

    def kill(self, pid, signum):
        self.kills.append((self.tick, pid))
        self.children[pid - 1000].result = 130

    def rows(self, *_):
        if not self.children or self.tick >= 4:
            return {}
        first = self.children[0]
        return {first.name: dict(name=first.name, id=7, status="online", os="macOS",
                                 busy=self.tick >= 2, labels=first.labels)}

    def is_set(self):
        return self.tick >= self.limit

    def wait(self, seconds):
        if self.tick in self.after:
            self.after[self.tick]()
        self.tick += 1
        return self.is_set()

    def serve(self, ticks):
        self.limit = ticks
        return fleet.run(self.cfg, self.root, False, self)

    def test_promotion_requires_previous_cleanup_and_fresh_absence(self):
        def inventory(*args):
            if self.tick == 4:
                first = self.children[0]
                self.assertTrue((self.root / (first.name + ".retired")).is_file())
                return {first.name: dict(busy=False, status="offline")}
            if self.tick == 5:
                raise OSError("inventory unavailable")
            return self.rows(*args)

        self.after[3] = lambda: setattr(self.children[0], "result", 0)
        with patch.object(fleet, "registrations", side_effect=inventory):
            self.assertEqual(self.serve(7), 130)
        first, prepared = self.children
        self.assertNotEqual(first.name, prepared.name)
        self.assertTrue(prepared.warm)
        self.assertEqual(self.requests, [0, 6])
        self.assertEqual(self.writes, [(0, first.name, b"example-0\n"), (6, prepared.name, b"example-6\n")])
        self.assertEqual(self.kills, [(7, prepared.pid)])
        self.assertTrue((self.root / (prepared.name + ".retired")).is_file())

    def test_clean_standby_failure_falls_back_once(self):
        self.after[2] = lambda: setattr(self.children[1], "result", 1)
        self.after[3] = lambda: setattr(self.children[0], "result", 0)
        self.serve(5)
        self.assertEqual([c.warm for c in self.children], [False, True, False])
        self.assertEqual(self.requests, [0, 4])
        self.assertTrue(self.children[1].stdin.closed)
        self.assertEqual(self.kills, [(5, self.children[2].pid)])

    def test_standby_cleanup_uncertain_leaves_active_job_alone(self):
        self.bad_marker = True
        self.after[2] = lambda: setattr(self.children[1], "result", 1)
        self.after[3] = lambda: setattr(self.children[0], "result", 0)
        with self.assertRaisesRegex(RuntimeError, "standby cleanup"):
            self.serve(6)
        self.assertEqual(self.tick, 4)
        self.assertFalse(self.kills)
        self.assertEqual(self.requests, [0])
        self.assertTrue((self.root / (self.children[1].name + ".standby")).is_file())
        with self.assertRaisesRegex(ValueError, "unfinished standby"):
            with fleet.locked(self.root, "ci"):
                self.fail("adopted orphan")

    def test_shutdown_unregistered_standby(self):
        self.serve(4)
        self.assertEqual(self.requests, [0])
        self.assertEqual(len(self.children), 2)
        self.assertTrue(all(c.stdin.closed for c in self.children))
        self.assertFalse(list(self.root.glob("*.standby")))
        self.assertEqual([p.stem for p in self.root.glob("*.retired")], [self.children[0].name])

    def test_active_cleanup_unconfirmed_never_promotes(self):
        self.after[3] = lambda: setattr(self.children[0], "result", -9)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed VM cleanup"):
            self.serve(6)
        self.assertEqual(self.requests, [0])
        self.assertEqual(self.kills, [(4, self.children[1].pid)])
        self.assertTrue((self.root / (self.children[0].name + ".active")).is_file())
        self.assertFalse(list(self.root.glob("*.standby")))

    def test_no_registration_on_late_stop(self):
        self.after[3] = lambda: setattr(self.children[0], "result", 0)

        def shutdown(*args):
            if self.tick == 4:
                self.limit = 4
            return self.token(*args)

        with patch.object(fleet, "api", side_effect=shutdown):
            self.serve(6)
        self.assertEqual(self.requests, [0, 4])
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(self.children[1].stdin.closed)
        self.assertFalse(list(self.root.glob("*.standby")))

    def test_preparation_failure_leaves_active_job_running(self):
        def launch(argv, **kwargs):
            if argv[-1] == "--standby":
                raise OSError("command unavailable")
            return self.launch(argv, **kwargs)

        self.after[3] = lambda: setattr(self.children[0], "result", 0)
        with patch.object(fleet.subprocess, "Popen", side_effect=launch):
            self.serve(5)
        self.assertEqual([c.warm for c in self.children], [False, False])
        self.assertEqual(self.requests, [0, 4])
        self.assertFalse(list(self.root.glob("*.standby")))
        self.assertEqual(self.kills, [(5, self.children[1].pid)])

    def test_offline_busy_runner_never_creates_guest(self):
        def inventory(*args):
            rows = self.rows(*args)
            for row in rows.values():
                row["status"] = "offline"
            return rows

        with patch.object(fleet, "registrations", side_effect=inventory):
            self.serve(4)
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.requests, [0])

    def test_changed_standby_marker_never_receives_token(self):
        def stale():
            self.children[0].result = 0
            next(self.root.glob("*.standby")).write_text("other/repo localhost\n")

        self.after[3] = stale
        with self.assertRaisesRegex(ValueError, "changed standby"):
            self.serve(6)
        self.assertEqual(self.requests, [0])
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(list(self.root.glob("*.standby")))

    def test_only_local_single_slot_macos_serve_with_expiry(self):
        for overrides in [dict(platform="linux"), dict(retire_expired=False), dict(local=False),
                          dict(hosts=[dict(alias="localhost", slots=2)]), dict(ssh_config="/tmp/config")]:
            with self.subTest(settings=overrides), self.assertRaisesRegex(ValueError, "--prewarm-macos"):
                fleet.run(dict(self.cfg, **overrides), self.root, False, self)
        with self.assertRaisesRegex(ValueError, "--prewarm-macos"):
            fleet.run(self.cfg, self.root, True, self)
        self.assertFalse(self.children)
        self.assertFalse(self.requests)


class RebootRecovery(unittest.TestCase):
    first = "ci." + "a" * 20
    second = "ci." + "b" * 20

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = fleet.config(dict(example(), hosts=[dict(alias="localhost", slots=2)]))
        self.cfg.update(local=True, recover_after_reboot=True)
        self.now = int(time.time())
        self.labs = self.root / "labs"
        patch.object(fleet, "LABS", self.labs).start()
        self.identity = patch.object(fleet, "boot_identity").start()
        self.clock = patch.object(fleet.time, "time").start()
        self.api = patch.object(fleet, "api", side_effect=AssertionError("unexpected GitHub call")).start()
        self.addCleanup(patch.stopall)
        self.boot(0)

    def tearDown(self):
        self.api.assert_not_called()

    def boot(self, n, host="a" * 64):
        session = f"bc4e1a07-cdd2-4564-87a1-{n:012x}"
        self.identity.return_value = (host, session, self.now - 100 + 200 * n)
        self.clock.return_value = self.now + 200 * n

    def recover(self, **changes):
        with fleet.locked(self.root, "ci", dict(self.cfg, **changes)) as prior:
            return prior

    def lease(self, name, suffix="active", owner="example/app localhost\n"):
        path = self.root / f"{name}.{suffix}"
        path.write_text(owner)
        path.chmod(0o600)
        return path

    def test_archives_only_the_previous_local_boot_and_keeps_proof(self):
        self.assertEqual(self.recover(), set())
        active = self.lease(self.first)
        retired = self.lease(self.second, "retired")
        other = self.lease("ci-other." + "a" * 20)
        self.boot(1)
        prior = {self.first, self.second}
        self.assertEqual(self.recover(), prior)
        for path in (active, retired):
            self.assertFalse(path.exists())
            self.assertTrue(path.with_suffix(".prior").is_file())
        self.assertTrue(other.is_file())
        self.assertEqual(self.recover(), prior)
        self.boot(2)
        self.assertEqual(self.recover(), prior)

    def test_standby_reboot_record_has_no_registration_authority(self):
        self.cfg["platform"] = "macos"
        self.recover()
        standby = self.lease(self.second, "standby")
        with self.assertRaisesRegex(ValueError, "unfinished standby"):
            self.recover()
        self.lease(self.first)
        self.boot(1, host="b" * 64)
        with self.assertRaises(ValueError):
            self.recover()
        self.boot(1)
        self.assertEqual(self.recover(), {self.first})
        self.assertTrue(standby.with_suffix(".prior-standby").is_file())
        self.assertFalse(standby.exists())
        self.assertEqual(self.recover(), {self.first})

    def lab(self, name=None, pid=0, folder="runski.aaaaaaaa"):
        lab = self.labs / folder
        lab.mkdir(parents=True, exist_ok=True)
        if name:
            (lab / "guest").write_text(f"{name} {pid}\n")
        return lab

    def test_restart_after_a_crash_stops_idle_guests_and_waits_for_a_job(self):
        self.recover()
        first, second = self.lease(self.first), self.lease(self.second)
        gone = self.lease("ci." + "c" * 20)
        # Real processes stand in for the supervisors. Each deletes its folder when it is told to stop.
        script = "import shutil, signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *_: " \
                 "(shutil.rmtree(sys.argv[1]), sys.exit()))\nprint(flush=True)\ntime.sleep(60)"
        labs, workers = {}, {}
        for name in (self.first, self.second):
            labs[name] = self.lab(folder="runski." + name[-8:])
            workers[name] = subprocess.Popen([sys.executable, "-c", script, str(labs[name]), name],
                                             stdout=subprocess.PIPE, start_new_session=True)
            self.addCleanup(workers[name].stdout.close)
            self.addCleanup(workers[name].wait)
            self.addCleanup(workers[name].kill)
            workers[name].stdout.readline()
            self.lab(name, workers[name].pid, "runski." + name[-8:])
        rows = {name: dict(id=n, name=name, busy=False) for n, name in enumerate((self.first, self.second), 1)}
        rows[self.first]["busy"] = True
        deleted = []
        with patch.object(fleet, "registrations", return_value=rows), \
                patch.object(fleet, "api", side_effect=lambda repo, path, *_: deleted.append(path)):
            # A folder that names no guest proves nothing about any of them.
            unclear = self.lab(folder="runski.unclear0")
            with self.assertRaisesRegex(ValueError, "unfinished"):
                self.recover()
            self.assertTrue(first.exists() and second.exists() and gone.exists())
            unclear.rmdir()
            with self.assertRaisesRegex(ValueError, "unfinished"):
                self.recover()
            self.assertEqual(deleted, ["/2"])
            self.assertEqual(workers[self.second].wait(timeout=5), 0)
            self.assertIsNone(workers[self.first].poll())
            self.assertTrue(first.exists())
            self.assertTrue(second.with_suffix(".retired").exists() and gone.with_suffix(".retired").exists())
            rows[self.first]["busy"] = False
            self.assertEqual(self.recover(), set())
        self.assertEqual(deleted, ["/2", "/1"])
        self.assertEqual(workers[self.first].wait(timeout=5), 0)
        self.assertFalse(list(self.root.glob("*.active")))

    def test_restart_deletes_the_vm_of_a_supervisor_that_was_killed(self):
        self.recover()
        for name in (self.first, self.second):
            self.lease(name)
            dead = subprocess.Popen(["/usr/bin/true"])
            dead.wait()
            lab = self.lab(name, dead.pid, "runski." + name[-8:])
        # Only this one got as far as creating its VM.
        (lab / "lima/ci").mkdir(parents=True)
        tool = lab / "tools/bin/limactl"
        tool.parent.mkdir(parents=True)
        tool.write_text(f"#!/bin/sh\necho $LIMA_HOME $* >{self.root}/deleted\n")
        tool.chmod(0o700)
        with patch.object(fleet, "registrations", return_value={}):
            self.recover()
        self.assertEqual((self.root / "deleted").read_text(), f"{lab}/lima delete --force ci\n")
        self.assertFalse(list(self.labs.iterdir()) or list(self.root.glob("*.active")))
        self.assertEqual(len(list(self.root.glob("*.retired"))), 2)

    def test_restart_never_signals_an_unrelated_process(self):
        self.recover()
        active = self.lease(self.first)
        self.lab(self.first, os.getpid())
        with patch.object(fleet, "registrations", return_value={}), patch.object(fleet.os, "killpg") as kill, \
                patch.object(fleet.time, "monotonic", side_effect=range(0, 1000, 20)), \
                self.assertRaisesRegex(ValueError, "unfinished"):
            self.recover()
        kill.assert_not_called()
        self.assertTrue(active.exists())

    def test_macos_guest_is_never_released_by_its_folder(self):
        self.cfg["platform"] = "macos"
        self.recover()
        active = self.lease(self.first)
        with self.assertRaisesRegex(ValueError, "unfinished"):
            self.recover()
        self.assertTrue(active.exists())

    def test_same_boot_active_and_unproven_restarts_fail_closed(self):
        self.lab(folder="runski.unclear0")
        active = self.lease(self.first)
        with self.assertRaises((ValueError, RuntimeError)):
            self.recover()
        self.assertTrue(active.is_file())
        active.unlink()
        self.recover()
        self.lease(self.first)
        with self.assertRaises((ValueError, RuntimeError)):
            self.recover()
        self.boot(1, host="b" * 64)
        with self.assertRaises((ValueError, RuntimeError)):
            self.recover()
        self.boot(1)
        for change in (dict(local=False), dict(recover_after_reboot=False),
                       dict(repository="other/app"), dict(hosts=[dict(alias="remote", slots=2)])):
            with self.subTest(change=change), self.assertRaises((ValueError, RuntimeError)):
                self.recover(**change)
            self.assertTrue(active.is_file())
        self.assertFalse(active.with_suffix(".prior").exists())

    def test_newer_reservation_blocks_the_entire_archive(self):
        self.recover()
        active = self.lease(self.first)
        retired = self.lease(self.second, "retired")
        self.boot(1)
        started = self.identity.return_value[2]
        for modified in (started, started + 1):
            os.utime(retired, (modified, modified))
            with self.subTest(modified=modified), self.assertRaises(ValueError):
                self.recover()
            self.assertTrue(active.is_file())
            self.assertTrue(retired.is_file())
            self.assertFalse(list(self.root.glob("*.prior")))

    def test_run_rechecks_prior_registrations_before_replacing_workers(self):
        self.recover()
        self.lease(self.first)
        self.boot(1)
        row = dict(id=43, name=self.first, status="offline", busy=False, os="Linux",
                   labels=[dict(name=t) for t in ("self-hosted", "ARM64", "runski-linux-arm64")])
        # Allow a launch only on tick 3. A returning runner must block the next tick.
        snapshots = [{self.first: dict(row, status="online")},
                     {self.first: dict(row, busy=True)},
                     {self.first: row, self.second: dict(row, name=self.second, id=44)},
                     {self.first: row},
                     {self.first: dict(row, status="online")}]
        stop, starts = Stop(len(snapshots)), []
        with fleet.locked(self.root, "ci", self.cfg) as prior, \
             patch.object(fleet, "registrations", side_effect=snapshots), \
             patch.object(fleet.Slot, "start", side_effect=lambda *_: starts.append(stop.tick)), \
             contextlib.redirect_stderr(io.StringIO()):
            fleet.run(self.cfg, self.root, False, stop, prior)
        self.assertEqual(starts, [3])
        self.assertTrue((self.root / (self.first + ".prior")).is_file())

    def test_wrong_owner_alias_or_malformed_lease_stops_recovery(self):
        self.recover()
        self.boot(1)
        for name, owner in ((self.first, "other/app localhost\n"),
                            (self.first, "example/app remote\n"),
                            (self.first, "example/app localhost extra\n"),
                            ("ci.invalid", "example/app localhost\n")):
            path = self.lease(name, owner=owner)
            with self.subTest(name=name, owner=owner), self.assertRaises((ValueError, RuntimeError)):
                self.recover()
            self.assertEqual(path.read_text(), owner)
            path.unlink()
        path = self.lease(self.first)
        path.chmod(0o644)
        with self.assertRaises((ValueError, RuntimeError)):
            self.recover()
        self.assertTrue(path.is_file())
        path.unlink()
        target = self.lease("other." + "a" * 20)
        path.symlink_to(target)
        with self.assertRaises((ValueError, RuntimeError)):
            self.recover()
        self.assertTrue(path.is_symlink())
        self.assertTrue(target.is_file())

    def test_only_exact_idle_offline_platform_registrations_can_be_ignored(self):
        for platform in ("linux", "macos"):
            cfg = dict(self.cfg, platform=platform)
            labels = [dict(name=x) for x in ("self-hosted", "ARM64", f"runski-{platform}-arm64")]
            row = dict(name=self.first, id=43, status="offline", busy=False, labels=labels,
                       os="Linux" if platform == "linux" else "macOS")
            other = dict(row, name=self.second, id=44)
            records = {self.first: row, self.second: other}
            self.assertEqual(fleet.prior_offline(cfg, {self.first}, records), {self.first})
            self.assertEqual(fleet.prior_offline(cfg, {self.first}, {}), set())
            for change in (dict(busy=True), dict(status="online"), dict(os="Windows"),
                           dict(labels=labels[1:]), dict(labels=labels[::2]), dict(labels=labels[:2])):
                with self.subTest(platform=platform, change=change):
                    records[self.first] = dict(row, **change)
                    self.assertEqual(fleet.prior_offline(cfg, {self.first}, records), set())


class Leftovers(unittest.TestCase):
    """A finished VM's slot must come back even when GitHub keeps listing its runner."""
    name = "ci." + "a" * 20

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.lease = Path(tmp.name) / (self.name + ".retired")
        self.lease.write_text("example/app studio-a\n")
        self.slot = fleet.Slot({"alias": "studio-a"}, retired=self.lease)
        self.api = patch.object(fleet, "api", return_value=b"").start()
        self.now = patch.object(fleet.time, "monotonic", return_value=100).start()
        self.stdout = patch.object(sys, "stdout", io.StringIO()).start()
        self.stderr = patch.object(sys, "stderr", io.StringIO()).start()

    def step(self, at, *, automatic=True, **row):
        self.now.return_value = at
        records = {self.name: dict(dict(id=75, name=self.name, status="offline", busy=False), **row)}
        runners = {name: row["busy"] for name, row in records.items()}
        self.slot.reconcile(dict(repository="example/app", retire_expired=automatic), runners, records)
        return runners

    def test_removes_only_its_own_offline_idle_runner_after_a_second_look(self):
        self.assertIn(self.name, self.step(100))
        self.assertIn(self.name, self.step(114))
        self.api.assert_not_called()  # GitHub usually removes a used runner itself.
        self.assertEqual(self.step(115), {})
        self.api.assert_called_once_with("example/app", "/75", "DELETE", None)
        self.assertIsNone(self.slot.retired)
        self.assertFalse(self.lease.exists())
        self.assertEqual(self.stderr.getvalue(), "")

    def test_never_removes_a_busy_online_or_unclear_runner(self):
        self.step(100)
        for row in (dict(busy=True), dict(busy=None), dict(status="online"), dict(status="unknown"), dict(status=None)):
            with self.subTest(row=row):
                self.assertIn(self.name, self.step(5000, **row))
        self.api.assert_not_called()
        self.assertTrue(self.lease.exists())
        self.assertEqual(self.stderr.getvalue().count("slot paused for " + self.name), 1)
        self.step(5015)
        self.assertFalse(self.lease.exists())

    def test_refused_removal_keeps_the_slot_and_tries_again(self):
        self.step(100)
        for failure in (subprocess.CalledProcessError(1, "gh"), subprocess.TimeoutExpired("gh", 30), OSError()):
            self.api.side_effect = failure
            self.assertIn(self.name, self.step(130))
            self.assertTrue(self.lease.exists())
        self.assertEqual(self.stderr.getvalue(), "")
        self.api.side_effect = None
        self.assertEqual(self.step(145), {})
        self.assertFalse(self.lease.exists())

    def test_without_the_option_an_operator_removes_it(self):
        for at in (100, 5000):
            self.assertIn(self.name, self.step(at, automatic=False))
        self.api.assert_not_called()
        self.assertEqual(self.stderr.getvalue().count("slot paused for " + self.name), 1)


class Lifetimes(unittest.TestCase):
    """Run the real loop against a small model of GitHub and of local VM supervisors."""
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.now, self.children, self.events, self.busy = 0, [], [], {}
        self.outages, self.offline, self.refuse = [], {}, False
        patch.object(fleet, "api", side_effect=self.github).start()
        patch.object(fleet, "registrations", side_effect=self.rows).start()
        patch.object(fleet.subprocess, "Popen", side_effect=self.launch).start()
        patch.object(fleet.os, "killpg", side_effect=self.kill).start()
        patch.object(fleet.time, "monotonic", side_effect=lambda: self.now).start()
        for name in ("stderr", "stdout"):
            setattr(self, name, patch.object(sys, name, io.StringIO()).start())

    def github(self, repo, path, method, query):
        self.assertEqual(repo, "example/app")
        if method == "POST":
            return b"short-lived"
        self.assertEqual(method, "DELETE")
        child = self.children[int(path[1:]) - 1]
        if self.refuse or self.busy.get(child.name, (1e9,))[0] <= self.now:
            self.events.append((self.now, "refused", child.name))
            raise subprocess.CalledProcessError(1, "gh")
        self.assertTrue(child.listed)
        child.listed = False
        self.events.append((self.now, "deleted", child.name))
        return b""

    def rows(self, repo, prefix):
        if any(start <= self.now < end for start, end in self.outages):
            raise subprocess.TimeoutExpired("gh", 30)
        rows = {}
        for number, child in enumerate(self.children, 1):
            start, end = self.busy.get(child.name, (1e9, 1e9))
            if end <= self.now:  # GitHub removes the runner of a finished job.
                child.listed = False
            if child.listed and self.now >= child.born + 30:
                down, up = self.offline.get(child.name, (1e9, 1e9))
                online = child.poll() is None and not down <= self.now < up
                rows[child.name] = dict(id=number, name=child.name, busy=start <= self.now < end,
                                        status="online" if online else "offline")
        return rows

    def launch(self, argv, **kwargs):
        child = FakeChild(None, b"RUNSKI_LINUX_CLEAN=1\n")
        child.name, child.born, child.listed, child.pid = argv[5], self.now, True, 1000 + len(self.children)
        child.ended = None

        def poll():
            job_end = self.busy.get(child.name, (0, 1e9))[1]
            for at, code in ((child.ended, 130), (job_end, 0), (child.born + self.lifetime * 60, 124)):
                if at is not None and self.now >= at:
                    return code
            return None

        child.poll = poll
        child.wait = lambda timeout=None: 130
        self.children.append(child)
        self.events.append((self.now, "started", child.name))
        return child

    def kill(self, pid, signum):
        self.children[pid - 1000].ended = self.now + 5
        self.events.append((self.now, "stopped", self.children[pid - 1000].name))

    def is_set(self):
        return self.now >= self.end

    def wait(self, seconds):
        self.now += seconds
        self.script()
        return self.is_set()

    def serve(self, minutes, *, slots=2, idle=1, lifetime=100, script=lambda: None, **settings):
        self.end, self.lifetime, self.script = minutes * 60, lifetime, script
        cfg = fleet.config(dict(repository="example/app", pool="ci", lifetime=lifetime, idle=idle,
                                hosts=[dict(alias="localhost", slots=slots)], **settings))
        cfg.update(local=True, retire_expired=True)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(fleet.run(cfg, Path(tmp), False, self), 130)
        return [(at, what, [c.name for c in self.children].index(name)) for at, what, name in self.events
                if at < self.end]

    def test_an_old_idle_guest_leaves_after_its_replacement_is_online(self):
        events = self.serve(80)
        self.assertEqual([(what, n) for _, what, n in events],
                         [("started", 0), ("started", 1), ("deleted", 0), ("stopped", 0)])
        started, deleted = events[1][0], events[2][0]
        self.assertTrue(75 * 60 < started <= 75 * 60 + 60)
        self.assertTrue(started + 30 <= deleted <= started + 60)
        self.assertNotIn("Backing off", self.stderr.getvalue())

    def test_a_full_pool_replaces_one_guest_at_a_time(self):
        events = self.serve(80, slots=2, idle=2)
        self.assertEqual([(what, n) for _, what, n in events],
                         [("started", 0), ("started", 1), ("deleted", 0), ("stopped", 0), ("started", 2),
                          ("deleted", 1), ("stopped", 1), ("started", 3)])
        # The second one waits until the first replacement is online.
        self.assertGreaterEqual(events[5][0], events[4][0] + 30)

    def test_a_new_cache_disk_replaces_the_idle_guests(self):
        kept = iter([True])
        with patch.object(fleet, "settle_warm", side_effect=lambda *_: self.now >= 20 * 60 and next(kept, False)), \
             patch.object(fleet.Refresh, "poll"):
            events = self.serve(30, slots=4, idle=2, prepared=True, profile="web",
                                warm=dict(disk=60, workflow=".github/workflows/warm.yml"))
        self.assertEqual([(what, n) for _, what, n in events],
                         [("started", 0), ("started", 1), ("started", 2), ("started", 3),
                          ("deleted", 0), ("stopped", 0), ("deleted", 1), ("stopped", 1)])
        self.assertTrue(20 * 60 <= events[2][0] <= 21 * 60)
        # Both new ones are online before the first old one leaves.
        self.assertGreaterEqual(events[4][0], events[3][0] + 30)

    def test_no_replacement_while_the_pool_has_a_job(self):
        def script():
            if self.now >= 60 * 60 and len(self.children) > 0:
                self.busy.setdefault(self.children[0].name, (60 * 60, 90 * 60))

        events = self.serve(94, slots=3, idle=2, script=script)
        first = [n for _, what, n in events if what == "started"][:2]
        self.assertEqual(first, [0, 1])
        self.assertTrue(all(at >= 90 * 60 for at, what, _ in events if what in ("deleted", "stopped")))
        self.assertNotIn(("deleted", 0), [(what, n) for _, what, n in events])

    def test_a_pool_with_a_job_keeps_only_its_spare_guests(self):
        def script():
            for child, start, end in zip(self.children, (10, 12, 12), (20, 30, 30)):
                self.busy.setdefault(child.name, (start * 60, end * 60))

        def started(**settings):
            self.children, self.events, self.busy, self.now = [], [], {}, 0
            return [at // 60 for at, what, _ in self.serve(40, slots=6, idle=3, script=script, **settings)
                    if what == "started"]

        # One job leaves two idle guests, so nothing boots beside it. The jobs that take those two
        # leave none, so a single guest boots. The rest follow when the last job has ended.
        self.assertEqual(started(spare=1), [0, 0, 0, 12, 30, 30])
        # Without the setting, each job's replacement boots at once.
        self.assertEqual(started(), [0, 0, 0, 10, 12, 12])

    def test_a_guest_that_just_received_a_job_stays(self):
        self.refuse = True
        events = self.serve(78)
        self.assertIn("refused", [what for _, what, _ in events])
        self.assertNotIn("stopped", [what for _, what, _ in events])

    def test_a_guest_that_stays_offline_is_replaced(self):
        def script():
            if self.children:
                self.offline.setdefault(self.children[0].name, (20 * 60, 1e9))

        events = self.serve(35, script=script)
        self.assertEqual([(what, n) for _, what, n in events],
                         [("started", 0), ("started", 1), ("deleted", 0), ("stopped", 0)])
        self.assertTrue(30 * 60 <= events[1][0] <= 32 * 60)

    def test_a_short_disconnection_changes_nothing(self):
        def script():
            if self.children:
                self.offline.setdefault(self.children[0].name, (20 * 60, 29 * 60))

        self.assertEqual([what for _, what, _ in self.serve(40, script=script)], ["started"])

    def test_outage_before_expiry_does_not_block_the_slot(self):
        # The replacement is refused all the time, so the guest reaches its lifetime. A
        # brief outage earlier used to make the pool forget that it owned this runner.
        self.refuse = True

        def script():
            self.refuse = self.now < 100 * 60

        self.outages = [(30 * 60, 32 * 60)]
        events = self.serve(105, slots=1, script=script)
        self.assertEqual([(what, n) for _, what, n in events if what != "refused"],
                         [("started", 0), ("deleted", 0), ("started", 1)])
        self.assertLess(events[-1][0], 100 * 60 + 90)
        self.assertNotIn("slot paused", self.stderr.getvalue())


class Inventory(unittest.TestCase):
    def test_refuse_duplicate_inventory(self):
        row = dict(id=75, name="ci." + "a" * 20, status="offline", busy=False)
        for rows in ([row, dict(row, id=76)], [row, dict(row, name="ci." + "c" * 20)]):
            page = json.dumps(dict(total_count=2, runners=rows)).encode()
            with patch.object(fleet.READER, "get", return_value=page), self.assertRaises(ValueError):
                fleet.registrations("example/app", "ci.")


class ConditionalReads(unittest.TestCase):
    def test_unchanged_answers_reuse_the_last_body(self):
        replies = []

        def gh(args, **options):
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            self.calls.append(args[5:])
            status, tag, body = replies.pop(0)
            head = f"HTTP/2.0 {status}\nEtag: {tag}\r\nX-Other: 1\r\n\r\n" if status else ""
            return subprocess.CompletedProcess(args, 0 if status.startswith("200") else 1, (head + body).encode())

        self.calls = []
        reader = fleet.Reader()
        with patch.object(fleet.subprocess, "run", side_effect=gh):
            replies += [("200 OK", 'W/"a"', "one"), ("304 Not Modified", 'W/"a"', ""), ("200 OK", 'W/"b"', "two"),
                        ("304 Not Modified", 'W/"b"', "")]
            self.assertEqual([reader.get("repos/a/b") for _ in range(4)], [b"one", b"one", b"two", b"two"])
            self.assertEqual(self.calls, [["repos/a/b"]] + [["repos/a/b", "--header", f'If-None-Match: W/"{tag}"']
                                                             for tag in "aab"])
            for reply in (("403 Forbidden", '"c"', "{}"), ("500 Error", '"c"', ""), ("", "", "")):
                replies.append(reply)
                with self.assertRaises(OSError):
                    reader.get("repos/a/b")
            replies.append(("304 Not Modified", '"x"', ""))
            with self.assertRaises(OSError):  # Never seen before, so there is no body to reuse.
                reader.get("repos/a/other")

    def test_inventory_needs_every_page(self):
        def page(path):
            number = int(path.rsplit("=", 1)[1])
            rows = [dict(name=f"ci.{number}-{i}", id=number * 1000 + i, busy=i == 0) for i in range(100 if number < 3 else 5)]
            return json.dumps(dict(total_count=205, runners=rows)).encode()
        with patch.object(fleet.READER, "get", side_effect=page):
            rows = fleet.inventory("example/app", "ci.")
            self.assertEqual((len(rows), sum(rows.values())), (205, 3))
            self.assertEqual(len(fleet.registrations("example/app", "ci.2-")), 100)


class LocalProtocol(unittest.TestCase):
    def exercise(self, platform, serve):
        with tempfile.TemporaryDirectory(prefix="host with spaces ") as home:
            root = Path(home)
            api = root / "gh"
            api.write_text("""#!/bin/bash
set -eu
case "$*" in
  *registration-token*) echo sample-registration ;;
  *per_page*) printf 'HTTP/2.0 200 OK\nEtag: "1"\r\n\r\n{"total_count":0,"runners":[]}' ;;
  *) exit 1 ;;
esac
""")
            api.chmod(0o700)
            cfg = dict(repository="example/app", pool="ci", platform=platform,
                       hosts=[dict(alias="localhost", slots=2, cpus=4, memory=16)], idle=2)
            if platform == "macos":
                cfg["image"] = "ghcr.io/cirruslabs/macos-test@sha256:" + "a" * 64
                worker = root / ".local/share/runski/macos-worker.sh"
                args = '[[ $1 == https://github.com/example/app && $4 == 4 && $5 == 16 ]]\nname=$2'
            else:
                worker = root / ".local/bin/runski"
                args = '[[ $1 == linux && $3 == https://github.com/example/app && $7 == 4 && $9 == 16 ]]\nname=$5'
            marker = "RUNSKI_" + platform.upper() + "_CLEAN=1"
            worker.parent.mkdir(parents=True)
            worker.write_text("""#!/bin/bash
set -euo pipefail
IFS= read -r token
[[ "$token" == sample-registration && "$*" != *sample-registration* ]]
[[ -z ${GH_TOKEN:-} && -z ${SSH_AUTH_SOCK:-} && -z ${GITHUB_TOKEN:-} ]]
[[ "$PATH" == /usr/bin:/bin:/usr/sbin:/sbin ]]
""" + args + """
# Exercise the pipe while the supervisor is still alive.
printf '%200000s\\n' 'private-output'
echo private-output >&2
""" + (f"""trap 'echo {marker}; exit 130' TERM
# Announce readiness only after starting the sleeper. Otherwise the test
# can signal the process group between touch and spawning sleep.
sleep 20 &
sleeper=$!
touch "$HOME/$name.ready"
wait "$sleeper"
exit 2
""" if serve else f"echo {marker}\n"))
            worker.chmod(0o700)
            pool = root / "pool.json"
            pool.write_text(json.dumps(cfg))
            command = [sys.executable, "-I", "-B", fleet.__file__, str(pool),
                       "--local", "--serve" if serve else "--once"]
            env = dict(HOME=home, PATH=home + ":/usr/bin:/bin", GH_TOKEN="host-only",
                       GITHUB_TOKEN="host-only", SSH_AUTH_SOCK="host-only")
            with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    if serve:
                        end = time.monotonic() + 6
                        while (len(list(root.glob("ci.*.ready"))) < 2 and child.poll() is None
                               and time.monotonic() < end):
                            time.sleep(.02)
                        child.terminate()
                    out, err = child.communicate(timeout=8)
                finally:
                    if child.poll() is None:
                        child.kill()
            self.assertEqual(child.returncode, 130 if serve else 0, err)
            self.assertEqual(out.count(b"supervisor exited"), 2)
            for private in (b"host-only", b"private-output", b"sample-registration"):
                self.assertNotIn(private, out + err)
            state = root / ".runski-fleet"
            self.assertFalse(list(state.glob("*.active")))
            self.assertEqual(len(list(state.glob("*.retired"))), 2 if serve else 0)

    def test_local_supervisors(self):
        for platform in ("linux", "macos"):
            for serve in (False, True):
                with self.subTest(platform=platform, serve=serve):
                    self.exercise(platform, serve)


class RemoteProtocol(unittest.TestCase):
    def test_bash_wrapper(self):
        cfg = fleet.config(example())
        command = fleet.command(cfg, cfg["hosts"][0], "ci.test")[-1]
        shell = shlex.split(command)
        self.assertEqual(shell[:3], ["/bin/bash", "-o", "pipefail"])
        for marker in (True, False):
            # Substitute a local shell fixture before executing the argument list.
            test = 'fake() { read -r _; echo private-log; '
            if marker:
                test += 'echo RUNSKI_LINUX_CLEAN=1; '
            test += 'return 124; }; ' + shell[-1].replace('"$HOME/.local/bin/runski"', "fake")
            self.assertNotIn("$HOME/.local/bin/runski", test)
            done = subprocess.run([*shell[:-1], test], input=b"sample\n", capture_output=True, timeout=3)
            self.assertEqual(done.returncode, 0 if marker else 125)
            self.assertEqual(done.stdout, b"RUNSKI_CLEAN_124\n" if marker else b"")


if __name__ == "__main__":
    unittest.main()
