"""Test the embedded Linux provisioning scripts offline, without starting a VM."""
from hashlib import sha256
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest


SWIFT = Path(__file__).resolve().parents[2] / "Sources/RunskiCore/Linux/Supervisor.swift"
SCRIPT = SWIFT.read_text().split('#"""\n', 1)[1].split('\n"""#', 1)[0]
NAME = "build." + "1" * 20
VERSION = "1.100.0"


class Selection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.folder = self.home / ".local/share/runski/prewarm"
        self.folder.mkdir(parents=True, mode=0o700)
        self.pin = self.folder / "build.rust-toolchain"
        self.pin.write_text(VERSION + "\n")
        self.pin.chmod(0o600)
        self.data = b"public packages" * 80000
        self.digest = sha256(self.data).hexdigest()
        self.file = self.folder / f"rust-bundle-{self.digest}.tgz"
        self.file.write_bytes(self.data)
        self.file.chmod(0o600)
        self.marker = self.folder / "build.rust-bundle"
        self.marker.write_text(self.digest + "\n")
        self.marker.chmod(0o600)

    def run_selector(self, name=NAME, version=VERSION, profile="rust", *, ok=True):
        # Keep Bash's argument numbering, including the optional tenth pin.
        script = SCRIPT[SCRIPT.index("seed=\n"):SCRIPT.index("fetch() {")]
        script = script.replace("pwd.getpwuid(uid).pw_dir", repr(str(self.home)))
        script = script.replace("/usr/bin/python3", '"$PYTHON"')
        with tempfile.TemporaryDirectory() as lab:
            env = dict(lab=lab, name=name, profile=profile, PYTHON=sys.executable,
                       PATH="/usr/bin:/bin", HOME=lab)
            args = ["_"] * 10 + ([version] if version else [])
            done = subprocess.run(["/bin/bash", "-ec", script + 'echo "$seed"', *args],
                                  env=env, input=b"", timeout=5, capture_output=True)
            self.assertEqual(done.returncode == 0, ok, done.stderr)
            if ok:
                output = Path(lab) / "seed.tgz"
                if done.stdout.strip():
                    self.assertEqual(output.read_bytes(), self.data)
                else:
                    self.assertFalse(output.exists())
            return done.stdout.decode().strip()

    def test_default_and_unsupported_profiles_have_no_seed(self):
        for kwargs in ({"version": None}, {"name": NAME.upper()}, {"name": "build"},
                       {"name": "other." + "a" * 20}, {"profile": "web"}, {"profile": "base"}):
            self.assertEqual(self.run_selector(**kwargs), "")
        self.marker.unlink()
        self.assertEqual(self.run_selector(), "")

    def test_copy_exact_archive_and_optional_unpack(self):
        for suffix, mode in (("", "archives"), ("\n", "archives"), ("\nunpack\n", "unpack")):
            self.marker.write_text(self.digest + suffix)
            self.assertEqual(self.run_selector(), self.digest + " " + mode)

    def test_web_uses_only_its_own_verified_mirror(self):
        marker = self.folder / "build.yarn-bundle"
        mirror = self.folder / f"yarn-bundle-{self.digest}.tar"
        marker.write_text(self.digest + "\n")
        marker.chmod(0o600)
        mirror.write_bytes(self.data)
        mirror.chmod(0o600)
        self.pin.unlink()
        self.assertEqual(self.run_selector(profile="web", version=None), self.digest + " archives")
        self.assertEqual(self.run_selector(name="other." + "1" * 20, profile="web"), "")
        self.assertEqual(self.run_selector(profile="base"), "")
        marker.write_text(self.digest + "\nunpack")
        self.run_selector(profile="web", ok=False)
        marker.write_text(self.digest)
        mirror.write_bytes(b"wrong data")
        self.run_selector(profile="web", ok=False)
        mirror.unlink()
        mirror.symlink_to(self.file)
        self.run_selector(profile="web", ok=False)

    def test_untrusted_and_mismatched_pins_fail(self):
        for f in (self.pin, self.marker, self.file, self.folder):
            perm = f.stat().st_mode & 0o777
            f.chmod(perm | 0o004)
            self.run_selector(ok=False)
            f.chmod(perm)
            original = f.rename(f.with_suffix(".original"))
            f.symlink_to(original)
            self.run_selector(ok=False)
            f.unlink()
            original.rename(f)
        self.run_selector(version="1.95.0", ok=False)
        for suffix in ("\nunknown", "\n\n", "\n../other", "x" * 200):
            self.marker.write_text(self.digest + suffix)
            self.run_selector(ok=False)
        self.marker.write_text(self.digest)
        os.link(self.file, self.folder / "second-link")
        self.run_selector(ok=False)
        (self.folder / "second-link").unlink()
        self.file.write_bytes(b"changed")
        self.run_selector(ok=False)
        self.file.unlink()
        self.run_selector(ok=False)


class Guest(unittest.TestCase):
    def test_web_mirror_only_creates_regular_files_in_an_empty_folder(self):
        script = SCRIPT.split("<<'UNPACK_YARN'\n", 1)[1].split("\nUNPACK_YARN", 1)[0]
        self.assertLess(SCRIPT.index(script), SCRIPT.index("ACTIONS_RUNNER_INPUT_TOKEN"))
        for name, kind, ok in [("@scope-lib-1.0.0.tgz", tarfile.REGTYPE, True),
                               ("foo-1.0.0.tgz", tarfile.REGTYPE, True),
                               ("../hidden.tgz", tarfile.REGTYPE, False),
                               (".npmrc", tarfile.REGTYPE, False),
                               ("alias.tgz", tarfile.SYMTYPE, False),
                               ("alias.tgz", tarfile.LNKTYPE, False)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with tarfile.open(root / "mirror.tar", "w") as tar:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    member.size = 3
                    tar.addfile(member, io.BytesIO(b"abc"))
                result = subprocess.run([sys.executable, "-IB", "-c", script],
                                        cwd=root, capture_output=True, timeout=5)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                folder = root / ".local/share/runski/yarn-mirror"
                if ok:
                    self.assertEqual((folder / name).read_bytes(), b"abc")
                else:
                    self.assertEqual(list(folder.iterdir()), [])

    def test_guest_shares_and_translation_handler(self):
        # Exercise the real guest guard against a synthetic mount table.
        guard = SCRIPT[SCRIPT.index("shares=$(findmnt"):SCRIPT.index("sudo -n apt-get update")]
        self.assertLess(SCRIPT.index(guard), SCRIPT.index("ACTIONS_RUNNER_INPUT_TOKEN"))
        allowed = "vz-rosetta /mnt/lima-rosetta virtiofs"
        handler = "enabled\ninterpreter /mnt/lima-rosetta/rosetta\nflags: OCF\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handler"
            script = r"""
set -euo pipefail
findmnt() {
  if [[ "$*" == "-rn -o SOURCE,TARGET,FSTYPE" ]]; then
    printf '%s\n' "$MOUNTS"
  else
    [[ "$*" == "-rn -M /mnt/lima-rosetta -O ro" && "$READONLY" == yes ]]
  fi
}
sudo() { [[ "$*" == "-n mount -o remount,ro /mnt/lima-rosetta" ]]; }
""" + guard.replace("/proc/sys/fs/binfmt_misc/rosetta", '"$HANDLER"')

            def accepts(enabled, mounts, contents=handler, readonly="yes"):
                path.write_text(contents)
                env = dict(MOUNTS="root / ext4\n" + mounts, HANDLER=str(path),
                           READONLY=readonly, PATH="/usr/bin:/bin")
                return subprocess.run(["/bin/bash", "-c", script, "_", str(enabled)], env=env,
                                      capture_output=True, timeout=5).returncode == 0

            self.assertTrue(accepts(0, ""))
            self.assertTrue(accepts(1, allowed))
            self.assertFalse(accepts(0, allowed))
            self.assertFalse(accepts(1, ""))
            self.assertFalse(accepts(1, allowed, readonly="no"))
            for extra in ("home /home virtiofs", "other /mnt/data 9p", allowed):
                self.assertFalse(accepts(1, allowed + "\n" + extra))
            for invalid in (handler.replace("enabled", "disabled"), handler.replace("OCF", "OC"),
                            handler.replace("lima-rosetta", "other")):
                self.assertFalse(accepts(1, allowed, invalid))

    def test_boundaries(self):
        subprocess.run(["/bin/bash", "-n"], input=SCRIPT.encode(), check=True)
        self.assertLess(SCRIPT.index('worker bash -se --'), SCRIPT.index("ACTIONS_RUNNER_INPUT_TOKEN"))
        self.assertIn('worker bash -ec \'umask 077; cat > "$HOME/seed.tgz"\' <"$lab/seed.tgz"', SCRIPT)
        self.assertIn("mounts: []", SCRIPT)
        self.assertIn("--mount-none", SCRIPT)
        self.assertIn("forwardAgent: false", SCRIPT)
        self.assertIn("--ephemeral", SCRIPT)

    def invoke(self, *, mode="unpack", fault=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        tools = home / "tools"
        tools.mkdir()

        def command(name, script):
            exe = tools / name
            exe.write_text("#!/bin/bash\nset -eu\n" + script + "\n")
            exe.chmod(0o700)

        # Stubs for guest packages; no Rust toolchain, network, or credentials.
        command("rustup", '[[ "$*" == "which --toolchain 1.100.0 cargo" ]] && echo "$HOME/tools/cargo"')
        command("cargo", r'''
[[ "$*" == "info --offline --registry crates-io demo-crate@1.0.0+build" ]] || exit 9
case "$FAULT" in
    yanked) echo "could not find" >&2; exit 101 ;;
    invalid) exit 1 ;;
esac
folder="$CARGO_HOME/registry/src/index.crates.io-1949cf8c6b5b557f/demo-crate-1.0.0+build"
mkdir -p "$folder"
touch "$folder/Cargo.toml" "$folder/.cargo-ok"
''')
        command("cp", '[[ $2 == --reflink=auto ]] || exit 1; shift 2; /bin/cp -R "$@"')
        command("sha256sum", '[[ "$*" == "-c -" ]] || exit 1; shasum -a 256 -c -')
        (tools / "python3").symlink_to(sys.executable)
        driver = b"""from pathlib import Path
import sys
assert sys.argv[1:] == ["--version", "1.100.0", "--prepare-image"]
(Path.home() / "prepared").touch()
"""
        tgz = home / "seed.tgz"
        crate = "registry/cache/index.crates.io-1949cf8c6b5b557f/demo-crate-1.0.0+build.crate"
        with tarfile.open(tgz, "w:gz") as tar:
            for name, data in [("driver/build.py", driver), ("cargo/" + crate, b"test"),
                               ("cargo/.runski-seed", b"2" if fault == "missing" else b"1")]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        digest = sha256(tgz.read_bytes()).hexdigest() if fault != "digest" else "0" * 64
        env = dict(HOME=str(home), PATH=f"{tools}:/usr/bin:/bin", TMPDIR=str(home),
                   FAULT=fault or "")
        script = SCRIPT.split("<<'PREPARE_RUST'\n", 1)[1].split("\nPREPARE_RUST", 1)[0]
        done = subprocess.run(["/bin/bash", "-se", "--", VERSION, digest, mode], env=env,
                              input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode == 0, fault in (None, "yanked"), done.stderr)
        if fault == "digest":
            self.assertFalse((home / "prepared").exists())
        if not done.returncode:
            self.assertTrue((home / "prepared").is_file())
            self.assertFalse(tgz.exists())
            primary = home / ".local/share/runski/cargo-seed"
            for folder in (primary, home / ".cargo"):
                self.assertEqual((folder / crate).read_bytes(), b"test")
                self.assertEqual((folder / "registry/src").is_dir(), mode == "unpack" and not fault)
            self.assertFalse((primary / crate).samefile(home / ".cargo" / crate))

    def test_offline_unpack_and_normal_archive_only(self):
        self.invoke()
        self.invoke(mode="archives")
        self.invoke(fault="yanked")

    def test_reject_drift_and_extraction_failures(self):
        for fault in ("digest", "missing", "invalid"):
            self.invoke(fault=fault)


if __name__ == "__main__":
    unittest.main()
