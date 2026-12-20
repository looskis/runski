"""Offline worker lifecycle tests with a fake Tart executable. No VM or network."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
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
if data == b"sample-stdin\n":
    print("RUNSKI_MACOS_CLEAN=1")
    print("sample-stdin", file=sys.stderr)
if args[0] == "clone":
    (home / "vms" / args[-1]).mkdir()
if args[0] == "run":
    while not (home / ("stop-" + args[-1])).exists():
        time.sleep(.02)
if args[0] == "stop":
    (home / ("stop-" + args[1])).touch()
if args[0] == "delete" and mode != "leftover" and not (mode == "probe-leftover" and args[1].startswith("runski-ci.")):
    (home / "vms" / args[-1]).rmdir()
if args[:2] == ["exec", "-i"]:
    if args[2].startswith("runski-base-"):
        assert data == b"trusted-bundle"
        assert "seed.tgz" in str(args)
    else:
        assert data == b"sample-stdin\n"
if mode == "extension-failure" and "--prebuilt" in str(args):
    sys.exit(2)
if args[0] == "exec" and mode == "bake-failure" and args[1].startswith("runski-base-") and "/bin/bash" in args:
    sys.exit(2)
if args[0] == "exec" and mode == "probe-failure" and args[-1] == "prepared":
    sys.exit(2)
if args[0] == "exec" and "brew --version" in str(args) and mode == "preflight":
    sys.exit(2)
if args[0] == "exec" and "exec ./run.sh" in str(args):
    if mode == "guest-124":
        sys.exit(124)
    if mode == "timeout":
        time.sleep(20)
"""


class GuestRegistry(unittest.TestCase):
    def test_unpack_pins_versions_and_rechecks_the_prepared_set(self):
        program = WORKER.read_text().split("<<'UNPACK'\n")[1].split("\nUNPACK")[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "registry/cache/index.crates.io-1949cf8c6b5b557f"
            cache.mkdir(parents=True)
            (cache / "demo-crate-2.1.0+meta.crate").touch()
            (cache / "old-1.0.0.crate").touch()
            (root / ".runski-seed").write_text("2\n")
            cargo = root / "cargo"
            cargo.write_text("""#!/bin/sh
set -eu
test "$1 $2 $3 $4" = 'info --offline --registry crates-io'
case "$5" in
  old@1.0.0) echo 'could not find exact version' >&2; exit 101 ;;
  demo-crate@2.1.0+meta)
    src='registry/src/index.crates.io-1949cf8c6b5b557f/demo-crate-2.1.0+meta'
    mkdir -p "$src"
    touch "$src/Cargo.toml" "$src/.cargo-ok" ;;
  *) exit 1 ;;
esac
""")
            cargo.chmod(0o700)

            def invoke(mode):
                return subprocess.run([sys.executable, "-IB", "-", mode, str(cargo)], cwd=root,
                                      input=program, text=True, capture_output=True, timeout=10)

            result = invoke("prepare")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("1 unpacked crates, 1 archive-only", result.stdout)
            cargo.unlink()
            self.assertEqual(invoke("verify").returncode, 0)
            next(root.rglob(".cargo-ok")).unlink()
            self.assertNotEqual(invoke("verify").returncode, 0)


@unittest.skipUnless(platform.system() == "Darwin" and platform.machine() == "arm64" and os.getuid(),
                     "requires a non-root Apple Silicon test host")
class MacWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / ".local/share/runski"
        self.storage = self.root / "tart"
        self.storage.mkdir(parents=True, mode=0o700)
        self.root.chmod(0o700)
        self.vms = self.storage / "vms"
        self.vms.mkdir()
        self.marker = self.root / "prepared-ci.json"
        tart = self.root / "tart.app/Contents/MacOS/tart"
        tart.parent.mkdir(parents=True)
        tart.write_text("#!" + sys.executable + "\n" + FAKE)
        tart.chmod(0o700)

    def exercise(self, mode, profile="rust", *, bake=False, image=IMAGE, bundle=None, unpack=False):
        (self.storage / "mode").write_text(mode)
        log = self.storage / "events"
        log.write_text("")
        for stop in self.storage.glob("stop-*"):
            stop.unlink()
        script = WORKER.read_text()
        if mode == "timeout":
            script = script.replace("timeout=int(lifetime) * 60", "timeout=0.5")
        args = (["--prepare-image", "ci", image] if bake else
                ["https://github.com/example/app", NAME, "pool-extra", "8", "16", profile, "10", image])
        if bundle is not None:
            args = ["--extend-rust-image", "ci", image, str(bundle)]
        if unpack:
            args.append("--unpack")
        done = subprocess.run(
            ["/bin/bash", "-c", script, "_", *args],
            input=b"sample-stdin\n", env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            timeout=15, capture_output=True)
        self.assertNotIn(b"sample-stdin", done.stdout + done.stderr)
        events = [json.loads(line) for line in log.read_text().splitlines()]
        return done, events

    def standby(self, *, activate):
        (self.storage / "mode").write_text("ok")
        log = self.storage / "events"
        log.write_text("")
        args = ["https://github.com/example/app", NAME, "mac-vm", "8", "16", "rust", "10", IMAGE]
        with subprocess.Popen(["/bin/bash", str(WORKER), *args, "--standby"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}) as worker:
            try:
                for _ in range(160):
                    if "brew --version" in log.read_text() or worker.poll() is not None:
                        break
                    time.sleep(.05)
                # Preparation can finish without registration input.
                time.sleep(.25)
                events = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertIn("brew --version", str(events))
                self.assertIsNone(worker.poll())
                self.assertFalse(any(cmd[:2] == ["exec", "-i"] or size for cmd, size in events))
                stdout, stderr = worker.communicate(b"sample-stdin\n" if activate else b"", timeout=10)
                self.assertEqual(worker.returncode, 0, stderr)
                self.assertEqual(stdout, b"RUNSKI_MACOS_CLEAN=1\n")
                self.assertNotIn(b"sample-stdin", stdout + stderr)
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=10)
        events = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len([cmd for cmd, _ in events if cmd[:2] == ["exec", "-i"]]), int(activate))
        self.assertEqual(len([cmd for cmd, _ in events if "exec ./run.sh" in str(cmd)]), int(activate))
        self.assertEqual([size for _, size in events if size], [len(b"sample-stdin\n")] if activate else [])
        self.assertEqual(events[-1][0], ["delete", "runski-" + NAME])
        self.assertFalse((self.vms / ("runski-" + NAME)).exists())

    def test_standby_waits_for_activation_before_registration(self):
        self.standby(activate=True)

    def test_standby_eof_removes_unregistered_guest(self):
        self.standby(activate=False)

    def test_prepare_verifies_unregistered_child_before_publishing(self):
        done, events = self.exercise("ok", bake=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(all(size == 0 for _, size in events))
        commands = [cmd for cmd, _ in events]
        self.assertFalse(any(cmd[:2] == ["exec", "-i"] or "exec ./run.sh" in str(cmd) for cmd in commands))
        base, child = [cmd[-1] for cmd in commands if cmd[0] == "clone"]
        self.assertRegex(base, r"^runski-base-[0-9a-f]{24}$")
        self.assertRegex(child, r"^runski-ci\.[0-9a-f]{20}$")
        lifecycle = [cmd for cmd in commands if cmd[0] in ("clone", "stop", "delete")]
        self.assertEqual(lifecycle, [["clone", IMAGE, base], ["stop", base, "--timeout", "60"],
                                     ["clone", base, child], ["stop", child, "--timeout", "10"],
                                     ["delete", child]])
        install, verify = [cmd for cmd in commands if cmd[0] == "exec" and "/bin/bash" in cmd]
        self.assertEqual(install[1], base)
        self.assertIn("rustup toolchain install", install[4])
        self.assertNotIn('mkdir "$runner"', install[4])
        self.assertEqual(verify[1], child)
        self.assertEqual(verify[-2:], ["rust", "prepared"])
        self.assertIn('tar -xzf "$bundle/runner.tgz"', verify[4])
        self.assertEqual(list(self.vms.iterdir()), [self.vms / base])
        receipt = self.root / (base + ".json")
        self.assertEqual(json.loads(receipt.read_text()), {"pool": "ci", "source": IMAGE, "base": base})
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.marker.exists())

    def test_rust_extension_only_uses_clean_base_and_verifies_another_clone(self):
        bundle = self.home / "image.tgz"
        bundle.write_bytes(b"trusted-bundle")
        bundle.chmod(0o600)
        done, events = self.exercise("ok", bundle=bundle)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(events)
        self.assertEqual(self.exercise("ok", bake=True)[0].returncode, 0)
        original, = self.root.glob("runski-base-*.json")
        self.marker.write_bytes(original.read_bytes())
        self.marker.chmod(0o600)
        bundle.chmod(0o644)
        done, events = self.exercise("ok", bundle=bundle)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(events)
        bundle.chmod(0o600)
        done, events = self.exercise("extension-failure", bundle=bundle)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(list(self.vms.iterdir()), [self.vms / original.stem])
        self.assertEqual(list(self.root.glob("runski-base-*.json")), [original])
        done, events = self.exercise("ok", bundle=bundle)
        self.assertEqual(done.returncode, 0, done.stderr)
        commands = [cmd for cmd, size in events]
        new, probe = [cmd[2] for cmd in commands if cmd[0] == "clone"]
        self.assertEqual(commands[0], ["clone", original.stem, new])
        self.assertIn(["clone", new, probe], commands)
        self.assertEqual([cmd[2] for cmd, size in events if size], [new])
        import hashlib
        self.assertEqual([cmd[-1] for cmd in commands if "--prepare-image" in str(cmd)],
                         [hashlib.sha256(b"trusted-bundle").hexdigest()])
        self.assertEqual([cmd[1] for cmd in commands if "--prebuilt" in str(cmd)], [probe])
        self.assertFalse(any("--offline" in str(cmd) for cmd in commands))
        self.assertTrue((self.root / (new + ".json")).exists())
        self.assertEqual(self.marker.read_bytes(), original.read_bytes())

    def test_offline_extraction_and_clone_check_only_during_image_extension(self):
        self.assertNotEqual(self.exercise("ok", bake=True, unpack=True)[0].returncode, 0)
        self.assertEqual(self.exercise("ok", bake=True)[0].returncode, 0)
        original, = self.root.glob("runski-base-*.json")
        self.marker.write_bytes(original.read_bytes())
        self.marker.chmod(0o600)
        bundle = self.home / "image.tgz"
        bundle.write_bytes(b"trusted-bundle")
        bundle.chmod(0o600)
        done, events = self.exercise("ok", bundle=bundle, unpack=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        new, probe = [cmd[2] for cmd, _ in events if cmd[0] == "clone"]
        self.assertEqual([(cmd[1], cmd[-1]) for cmd, _ in events if "--offline" in str(cmd)],
                         [(new, "prepare"), (probe, "verify")])
        self.assertEqual(self.marker.read_bytes(), original.read_bytes())

    def test_prepared_requires_opt_in_matching_profile_and_source(self):
        done, _ = self.exercise("ok", bake=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt, = self.root.glob("runski-base-*.json")
        base = receipt.stem
        for profile, image, enabled, expected in [
                ("rust", IMAGE, False, IMAGE),
                ("rust", IMAGE, True, base),
                ("base", IMAGE, True, IMAGE),
                ("rust", IMAGE[:-1] + "0", True, IMAGE[:-1] + "0"),
                ("rust", IMAGE, False, IMAGE)]:
            with self.subTest(profile=profile, image=image, enabled=enabled):
                if enabled:
                    self.marker.write_bytes(receipt.read_bytes())
                    self.marker.chmod(0o600)
                elif self.marker.exists():
                    self.marker.unlink()
                done, events = self.exercise("ok", profile, image=image)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(events[0][0], ["clone", expected, "runski-" + NAME])
                pair, = [cmd[-2:] for cmd, _ in events if cmd[0] == "exec" and "brew --version" in str(cmd)]
                self.assertEqual(pair, [profile, "prepared" if expected == base else "stock"])
                self.assertEqual([cmd[:2] for cmd, n in events if n], [["exec", "-i"]])
                self.assertEqual(list(self.vms.iterdir()), [self.vms / base])

    def test_invalid_prepared_descriptor_never_runs_a_guest(self):
        base = "runski-base-" + "a" * 24
        (self.vms / base).mkdir(mode=0o700)
        good = {"pool": "ci", "source": IMAGE, "base": base}
        for value, perm in [(good, 0o644), (dict(good, pool="wrong"), 0o600),
                            (dict(good, base="../" + base), 0o600),
                            (dict(good, base="runski-base-" + "b" * 24), 0o600),
                            (dict(good, extra="bad"), 0o600), ([], 0o600)]:
            with self.subTest(value=value, perm=perm):
                self.marker.write_text(json.dumps(value))
                self.marker.chmod(perm)
                done, events = self.exercise("ok")
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, b"")
                self.assertEqual(events, [])
        self.marker.unlink()
        receipt = self.root / "target.json"
        receipt.write_text(json.dumps(good))
        receipt.chmod(0o600)
        self.marker.symlink_to(receipt)
        done, events = self.exercise("ok")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(events, [])

    def test_failed_prepare_discards_only_its_own_guests(self):
        other = self.vms / "unrelated"
        other.mkdir()
        for mode, removed in (("bake-failure", 1), ("probe-failure", 2)):
            with self.subTest(mode=mode):
                done, events = self.exercise(mode, bake=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertNotIn(b"Verified", done.stdout)
                self.assertTrue(all(size == 0 for _, size in events))
                clones = [cmd[-1] for cmd, _ in events if cmd[0] == "clone"]
                self.assertEqual(len(clones), removed)
                self.assertEqual([cmd[1] for cmd, _ in events if cmd[0] == "delete"], clones[::-1])
                self.assertEqual(list(self.vms.iterdir()), [other])
                self.assertFalse(list(self.root.glob("runski-base-*.json")))

    def test_unremoved_verification_guest_prevents_publication(self):
        done, events = self.exercise("probe-leftover", bake=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn(b"Verified", done.stdout)
        self.assertFalse(list(self.root.glob("runski-base-*.json")))
        self.assertTrue(all(size == 0 for _, size in events))
        base, child = [cmd[-1] for cmd, _ in events if cmd[0] == "clone"]
        self.assertFalse((self.vms / base).exists())
        self.assertTrue((self.vms / child).is_dir())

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
