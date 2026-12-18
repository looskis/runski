"""Offline worker lifecycle tests with a fake Tart executable. No VM or network."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest


WORKER = Path(__file__).resolve().parents[2] / "tools/macos-worker.sh"
IMAGE = "ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64
NAME = "ci." + "b" * 20
FAKE = r"""
import json
from pathlib import Path
import os
import sys
import time
home = Path(os.environ["TART_HOME"])
mode = (home / "mode").read_text()
args = sys.argv[1:]
data = sys.stdin.buffer.read()
with (home / "events").open("a") as f:
    print(json.dumps([args, len(data)]), file=f)
assert "sample-stdin" not in str(args) + str(os.environ)
print("RUNSKI_MACOS_CLEAN=1")
print("sample-stdin", file=sys.stderr)
if args[0] == "clone":
    (home / "vms" / args[-1]).mkdir()
if args[0] == "run":
    while not (home / "stop").exists():
        time.sleep(.02)
if args[0] == "stop":
    (home / "stop").touch()
if args[0] == "delete" and mode != "leftover":
    (home / "vms" / args[-1]).rmdir()
if args[:2] == ["exec", "-i"]:
    assert data == b"sample-stdin\n"
if args[0] == "exec" and "brew --version" in str(args) and mode == "preflight":
    sys.exit(2)
if args[0] == "exec" and "exec ./run.sh" in str(args):
    if mode == "guest-124":
        sys.exit(124)
    if mode == "timeout":
        time.sleep(20)
"""


@unittest.skipUnless(platform.system() == "Darwin" and platform.machine() == "arm64" and os.getuid(),
                     "requires a non-root Apple Silicon test host")
class MacWorker(unittest.TestCase):
    def exercise(self, mode, profile="rust"):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home) / ".local/share/runski"
            storage = root / "tart"
            storage.mkdir(parents=True, mode=0o700)
            (storage / "vms").mkdir()
            (storage / "mode").write_text(mode)
            tart = root / "tart.app/Contents/MacOS/tart"
            tart.parent.mkdir(parents=True)
            tart.write_text("#!" + sys.executable + "\n" + FAKE)
            tart.chmod(0o700)
            script = WORKER.read_text()
            if mode == "timeout":
                script = script.replace("timeout=int(lifetime) * 60", "timeout=0.5")
            done = subprocess.run(
                ["/bin/bash", "-c", script, "_", "https://github.com/example/app", NAME,
                 "pool-extra", "8", "16", profile, "10", IMAGE],
                input=b"sample-stdin\n", env={"HOME": home, "PATH": "/usr/bin:/bin"},
                timeout=10, capture_output=True)
            self.assertNotIn(b"sample-stdin", done.stdout + done.stderr)
            events = [json.loads(line) for line in (storage / "events").read_text().splitlines()]
            return done, events

    def test_guest_only_and_one_job(self):
        for profile in ("base", "rust"):
            done, events = self.exercise("ok", profile)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout, b"RUNSKI_MACOS_CLEAN=1\n")
            cmds = [cmd for cmd, _ in events]
            vm = "runski-" + NAME
            self.assertEqual(cmds[0], ["clone", IMAGE, vm])
            self.assertEqual(cmds[1], ["set", vm, "--cpu", "8", "--memory", "16384"])
            self.assertIn(["run", "--no-graphics", "--no-audio", "--no-clipboard",
                           "--no-usb-accessories", vm], cmds)
            self.assertEqual(cmds[-1], ["delete", vm])
            received = [cmd for cmd, size in events if size]
            self.assertEqual(len(received), 1)
            register = received[0]
            self.assertEqual(register[:3], ["exec", "-i", vm])
            self.assertIn("--ephemeral", register[5])
            self.assertIn("--disableupdate", register[5])
            self.assertNotIn("--token", register[5])
            self.assertIn("runski-macos-arm64", register[-1])
            self.assertIn("pool-extra", register[-1])
            self.assertEqual("runski-rust" in register[-1], profile == "rust")

    def test_failed_preflight_never_receives_stdin(self):
        done, events = self.exercise("preflight")
        self.assertEqual(done.returncode, 1)
        self.assertTrue(all(size == 0 for _, size in events))
        self.assertEqual(done.stdout, b"RUNSKI_MACOS_CLEAN=1\n")

    def test_only_host_deadline_reports_expiry(self):
        for mode, expected in (("timeout", 124), ("guest-124", 1)):
            done, events = self.exercise(mode)
            self.assertEqual(done.returncode, expected)
            self.assertEqual(events[-1][0][0], "delete")
            self.assertEqual(done.stdout, b"RUNSKI_MACOS_CLEAN=1\n")

    def test_no_cleanup_ack_for_leftover_clone(self):
        done, _ = self.exercise("leftover")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")


if __name__ == "__main__":
    unittest.main()
