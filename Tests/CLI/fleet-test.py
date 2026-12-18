"""Offline tests. Neither SSH nor GitHub is contacted."""
import contextlib
import io
import json
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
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

    def test_timed_out_registration_only_pauses_one_slot(self):
        # Simulate the timeout of an idle VM and a GitHub registration
        # which survives it. Confirm another host can start immediately.
        residual = "ci." + "a" * 20
        self.inventory.side_effect = [{}, {residual: False}, {residual: False}, {}]
        self.launch.side_effect = [FakeChild(0, b"RUNSKI_CLEAN_124\n"), FakeChild(0), FakeChild()]
        with patch.object(fleet.secrets, "token_hex", side_effect=[c * 20 for c in "abc"]), \
             patch.object(fleet.time, "monotonic", side_effect=[0, 10, 20, 30, 40]):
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
