"""Test the embedded Linux provisioning scripts offline, without starting a VM."""
from hashlib import sha256
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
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
        script = SCRIPT[SCRIPT.index("select_seed() {"):SCRIPT.index("fetch() {")]
        script = script.replace("pwd.getpwuid(uid).pw_dir", repr(str(self.home)))
        script = script.replace("/usr/bin/python3", '"$PYTHON"')
        with tempfile.TemporaryDirectory() as lab:
            env = dict(lab=lab, name=name, profile=profile, rust=version or "", PYTHON=sys.executable,
                       PATH="/usr/bin:/bin", HOME=lab)
            output = Path(lab) / "seed.tgz"

            def bash(body):
                return subprocess.run(["/bin/bash", "-ec", script + body], env=env, input=b"",
                                      timeout=5, capture_output=True)

            # Reading the pins never copies a bundle. Provisioning then copies
            # the archive and verifies every byte against those same pins.
            pins = bash('echo "$seed"')
            self.assertFalse(output.exists())
            seed = pins.stdout.decode().strip()
            copied = bash('[[ -z $seed ]] || [[ $(select_seed "$lab/seed.tgz") == "$seed" ]]')
            self.assertEqual(copied.returncode == 0, ok, copied.stderr)
            if ok:
                self.assertEqual(pins.returncode, 0, pins.stderr)
                self.assertEqual(output.read_bytes() if output.exists() else b"",
                                 self.data if seed else b"")
            return seed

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


class Cleanup(unittest.TestCase):
    def finish(self, ending):
        """End a supervisor while its guest boots from a shared prepared disk."""
        script = "set -euo pipefail\n" + SCRIPT[SCRIPT.index("lab=$(mktemp"):SCRIPT.index("# Optional operator-owned")]
        with tempfile.TemporaryDirectory() as tmp:
            disk = Path(tmp) / "shared.raw"
            disk.touch()
            body = script + f'suspect={disk}\ntest "$(cat "$lab/guest")" = "{NAME} $$"\necho "$lab"\n{ending}\n'
            result = subprocess.run(["/bin/bash", "-c", body], env=dict(name=NAME, PATH="/usr/bin:/bin"), timeout=10,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            lab, *rest = result.stdout.split("\n")
            self.assertRegex(lab, r"\A/tmp/runski\.\w{8}\Z")
            self.assertFalse(os.path.lexists(lab))
            self.assertIn("RUNSKI_LINUX_CLEAN=1", rest)
            return result.returncode, disk.exists()

    def test_only_a_guest_that_failed_by_itself_loses_the_shared_disk(self):
        self.assertEqual(self.finish("false"), (1, False))
        self.assertEqual(self.finish("exit 0"), (0, True))
        self.assertEqual(self.finish("kill -TERM $$; sleep 1"), (130, True))
        # The command that this same signal ended can be noticed first.
        self.assertEqual(self.finish("trap '' TERM; bash -c 'trap - TERM; exit 143'"), (143, True))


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
        guard = SCRIPT[SCRIPT.index("shares=$(findmnt"):SCRIPT.index("\nGUEST\n}\n")]
        self.assertLess(SCRIPT.index(guard), SCRIPT.index("sudo -n apt-get update"))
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
        for step in ("worker bash -se --", "\n    boot ", "\n        mount_warm\n", "\ngive_actions\n"):
            self.assertLess(SCRIPT.index(step), SCRIPT.index("ACTIONS_RUNNER_INPUT_TOKEN"))
        # Every guest starts in one function, which ends with the boundary check.
        self.assertEqual(SCRIPT.count("lima start "), 1)
        self.assertLess(SCRIPT.index("ACTIONS_RUNNER_INPUT_TOKEN"), SCRIPT.rindex("offer_warm"))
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


class Disks(unittest.TestCase):
    """Exercise the host's disk handling with a stubbed guest."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache, self.lab = self.root / "cache", self.root / "lab"
        self.images, self.warm = self.cache / "images", self.cache / "warm"
        for folder in (self.lab / "lima/ci", self.images, self.warm):
            folder.mkdir(parents=True)

    def bash(self, *functions, run, **env):
        body = "set -euo pipefail\numask 077\n"
        for name in functions:
            body += re.search(rf"^{name}\(\) \{{\n.*?^\}}$", SCRIPT, re.M | re.S)[0] + "\n"
        env = dict(cache=str(self.cache), images=str(self.images), lab=str(self.lab), key="k" * 40,
                   LIMA_HOME=str(self.lab / "lima"), name=NAME, profile="web", warm="1",
                   PATH="/usr/bin:/bin:/usr/sbin:/sbin", **env)
        return subprocess.run(["/bin/bash", "-c", body + run], env=env, timeout=10,
                              capture_output=True, text=True)

    def image(self, name="k" * 40 + ".raw", days=0.0, data="disk"):
        path = self.images / name
        path.write_text(data)
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def test_images_expire_so_guests_keep_receiving_updates(self):
        for days, ok in ((0, True), (6.5, True), (7.5, False), (None, False)):
            with self.subTest(days=days):
                target = self.lab / "start.raw"
                target.unlink(missing_ok=True)
                self.image().unlink()
                if days is not None:
                    self.image(days=days)
                done = self.bash("clone_image", run="clone_image")
                self.assertEqual((done.returncode == 0, target.exists()), (ok, ok), done.stderr)

    def test_a_new_image_replaces_the_old_one_and_prunes_unused_disks(self):
        self.image(days=5, data="old")
        unused, recent = self.image("a.raw", days=9), self.image("b.raw", days=3)
        (self.lab / "lima/ci/disk").write_text("new")
        stubs = "provision() { :; }; seal() { :; }; remove_guest() { :; }\n"
        done = self.bash("build_image", run=stubs + "build_image")
        self.assertEqual(done.returncode, 0, done.stderr)
        image = self.images / ("k" * 40 + ".raw")
        self.assertEqual(image.read_text(), "new")
        self.assertLess(time.time() - image.stat().st_mtime, 60)
        self.assertEqual((unused.exists(), recent.exists()), (False, True))
        # An interrupted build leaves the current disk alone.
        done = self.bash("build_image", run=stubs + "seal() { return 1; }; build_image")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(image.read_text(), "new")

    def test_each_guest_gets_a_private_copy_of_its_own_pools_cache_disk(self):
        disk = self.lab / "lima/_disks/warm/datadisk"
        size = 1024 ** 3

        def attach():
            disk.unlink(missing_ok=True)
            done = self.bash("attach_warm", run="attach_warm")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(disk.stat().st_size, size)
            with disk.open("rb") as stream:
                return stream.read(5)

        def save(name, length=size):
            with (self.warm / name).open("wb") as stream:
                stream.write(b"saved")
                stream.truncate(length)

        self.assertEqual(attach(), bytes(5))
        self.assertLess(disk.stat().st_blocks * 512, 1024 ** 2)
        save("other.raw")
        self.assertEqual(attach(), bytes(5))
        save("build.raw")
        self.assertEqual(attach(), b"saved")
        disk.write_bytes(b"changed by a job")
        with (self.warm / "build.raw").open("rb") as stream:
            self.assertEqual(stream.read(5), b"saved")
        save("build.raw", size // 2)  # The operator changed the limit.
        self.assertEqual(attach(), bytes(5))

    def test_only_a_cleaned_disk_with_an_exact_request_is_offered(self):
        disk = self.lab / "lima/_disks/warm/datadisk"
        disk.parent.mkdir(parents=True)
        offers = self.warm / "offers"
        for request, scrub, ok in (("123 1", 0, True), ("123 1", 1, False), ("", 0, False), ("123", 0, False),
                                   ("0 1", 0, False), ("123 1 2", 0, False), ("../a 1", 0, False),
                                   ("123 1\n456 1", 0, False)):
            with self.subTest(request=request, scrub=scrub):
                disk.write_text("cache")
                stubs = ('worker() { printf "%s\\n" "$REQUEST"; }; guest() { cat >/dev/null; return "$SCRUB"; }; '
                         "lima() { :; }\n")
                done = self.bash("offer_warm", run=stubs + "offer_warm", REQUEST=request, SCRUB=str(scrub))
                self.assertEqual(done.returncode, 0, done.stderr)
                found = sorted(path.name for path in offers.glob("*"))
                self.assertEqual(found, [NAME + ".offer", NAME + ".raw"] if ok else [])
                if ok:
                    self.assertEqual((offers / found[0]).read_text(), request + "\n")
                    self.assertEqual((offers / found[0]).stat().st_mode & 0o777, 0o600)
                    for name in found:
                        (offers / name).unlink()

    def test_a_guest_receives_only_its_own_repositorys_actions(self):
        kept, guest = self.cache / "actions", self.root / "guest"
        (guest / "archives/acme_one").mkdir(parents=True)
        (guest / "archives/acme_one/0.tar.gz").write_text("from the image")
        for name in ("acme_one/1.tar.gz", "acme_two/2.tar.gz", "acme_other/3.tar.gz"):
            (kept / name).parent.mkdir(parents=True, exist_ok=True)
            (kept / name).write_text(name)

        def give(*names, repo="acme/app"):
            (kept / "acme.app.list").write_text("".join(name + "\n" for name in names))
            done = self.bash("give_actions", run='worker() { cd "$GUEST"; "$@"; }\ngive_actions', GUEST=str(guest),
                             repo="https://github.com/" + repo)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse((guest / "new").exists())
            return sorted(str(path.relative_to(guest / "archives")) for path in guest.glob("archives/*/*")), done.stderr

        self.assertEqual(give(), (["acme_one/0.tar.gz"], ""))
        self.assertEqual(give("acme_one/1.tar.gz", repo="acme/site"), (["acme_one/0.tar.gz"], ""))
        # A file that is replaced at this moment does not hold up the others.
        found, said = give("acme_one/1.tar.gz", "acme_gone/4.tar.gz")
        self.assertEqual(found, ["acme_one/0.tar.gz", "acme_one/1.tar.gz"])
        self.assertIn(f"Some actions for {NAME} are missing", said)
        found, said = give("acme_one/1.tar.gz", "acme_two/2.tar.gz")
        self.assertEqual((found, said), (["acme_one/0.tar.gz", "acme_one/1.tar.gz", "acme_two/2.tar.gz"], ""))
        self.assertEqual((guest / "archives/acme_two/2.tar.gz").read_text(), "acme_two/2.tar.gz")

    def test_a_disk_that_fails_to_start_is_not_used_again(self):
        for code, kept in ((0, True), (1, False), (130, True)):
            path = self.image()
            done = self.bash("cleanup", run=f"remove_guest() {{ :; }}; suspect='{path}'; (exit {code}) || cleanup; cleanup")
            self.assertEqual((done.returncode, path.exists()), (code, kept), done.stderr)


if __name__ == "__main__":
    unittest.main()
