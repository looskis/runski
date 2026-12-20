# SPDX-License-Identifier: MIT OR Apache-2.0
"""Run dependency cache tests offline with either supported Cargo toolchain."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache


class CargoCache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="runski dependencies ")
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.src = self.dir / "workspace"
        self.home = self.dir / "cargo"
        self.home.mkdir()
        (self.src / "src").mkdir(parents=True)
        (self.src / "tests").mkdir()
        (self.src / ".cargo").mkdir()
        (self.src / ".cargo/config.toml").write_text(
            '[source.crates-io]\nreplace-with = "fixtures"\n[source.fixtures]\ndirectory = "vendor"\n')
        # Model a registry dependency, entirely offline.
        lib = self.src / "vendor/unit-dep-1.0.0"
        (lib / "src").mkdir(parents=True)
        (lib / "src/lib.rs").write_text("pub fn value() -> u64 { 42 }\n")
        (lib / "Cargo.toml").write_text('[package]\nname="unit-dep"\nversion="1.0.0"\nedition="2021"\n')
        (lib / ".cargo-checksum.json").write_text('{"files":{},"package":null}')
        (self.src / "Cargo.toml").write_text(
            '[package]\nname="fixture"\nversion="1.0.0"\nedition="2021"\n[dependencies]\nunit-dep="=1.0.0"\n')
        (self.src / "src/lib.rs").write_text("pub fn check() -> u64 { unit_dep::value() }\n")
        (self.src / "tests/old.rs").write_text("#[test] fn initial() { assert_eq!(fixture::check(), 42) }\n")
        pin = subprocess.check_output(["rustc", "--version"], text=True).split()[1]
        self.env = dict(os.environ, DRIVER_VERSION=pin, GITHUB_WORKSPACE=str(self.src),
                        DRIVER_LLD="true", CARGO_HOME=str(self.home), RUSTUP_TOOLCHAIN=pin,
                        CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0")
        for k in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
            self.env.pop(k, None)
        self.cargo("generate-lockfile", "--offline")

    def cargo(self, *args):
        return subprocess.check_output(["cargo", *args], cwd=self.src, env=self.env,
                                       text=True, stderr=subprocess.STDOUT)

    def key(self, scope="tests", **changes):
        return cache.cache_key(scope, self.src, self.home, dict(self.env, **changes))

    def test_input_changes(self):
        before = self.key(DRIVER_CACHE="read-write")
        self.assertEqual(before, self.key(DRIVER_CACHE="read-only"))
        self.assertNotEqual(before, self.key("bench"))
        self.assertNotEqual(before, self.key(DRIVER_LLD="false"))
        self.assertNotEqual(before, self.key(RUSTFLAGS="-Cdebuginfo=0"))
        for path in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml"):
            file = self.src / path
            original = file.read_text()
            file.write_text(original + "\n# changed\n")
            self.assertNotEqual(before, self.key())
            file.write_text(original)

    def test_source_edit_rebuilds_members_and_reuses_dependency(self):
        before = self.key()
        self.assertIn("initial ... ok", self.cargo("test", "--workspace", "--frozen"))
        cache.prune(self.src, self.env)
        debug = self.src / "target/debug"
        files = [path for path in debug.rglob("*") if path.is_file()]
        self.assertTrue(any(path.name.startswith("libunit_dep") for path in files))
        self.assertFalse(any(re.match(r"^(?:lib)?fixture-|^old-", path.name) for path in files))
        archive = self.dir / "saved"
        debug.rename(archive)
        shutil.rmtree(self.src / "target")
        (self.src / "tests/old.rs").unlink()
        (self.src / "tests/new.rs").write_text("#[test] fn changed() { assert_eq!(fixture::check(), 43) }\n")
        (self.src / "src/lib.rs").write_text("pub fn check() -> u64 { unit_dep::value() + 1 }\n")
        self.assertEqual(before, self.key())
        shutil.copytree(archive, debug)
        log = self.cargo("test", "--workspace", "--frozen", "-v")
        self.assertIn("Fresh unit-dep", log)
        self.assertIn("Compiling fixture", log)
        self.assertIn("changed ... ok", log)
        self.assertNotIn("initial ... ok", log)

    def test_local_bundle_is_repo_bound_and_rebuilds_project_code(self):
        env = dict(self.env, GITHUB_REPOSITORY="example/project", GITHUB_OUTPUT=str(self.dir / "out"),
                   DRIVER_CACHE="local", DRIVER_CACHE_SCOPE="tests")
        seed = self.dir / "prepared"
        identifier = cache.local_id(self.src, self.home, env)
        self.cargo("test", "--workspace", "--frozen", "--no-run")
        cache.prune(self.src, self.env)
        store = seed / "targets" / identifier
        store.parent.mkdir(parents=True)
        store.mkdir()
        (self.src / "target/debug").rename(store / "debug")
        shutil.rmtree(self.src / "target")
        (self.src / "tests/old.rs").unlink()
        (self.src / "tests/current.rs").write_text("#[test] fn current() { assert_eq!(fixture::check(), 45) }")
        (self.src / "src/lib.rs").write_text("pub fn check() -> u64 { unit_dep::value() + 3 }")
        for change in [dict(GITHUB_REPOSITORY="elsewhere/project"), dict(DRIVER_THREADS="8"),
                       dict(CARGO_PROFILE_TEST_DEBUG="1"), dict(DRIVER_CACHE_SCOPE="other")]:
            cache.restore_local(self.src, self.home, dict(env, **change), seed)
            self.assertFalse((self.src / "target").exists())
        cache.restore_local(self.src, self.home, env, seed)
        self.assertFalse(store.exists())
        output = (self.dir / "out").read_text()
        self.assertEqual(output.count("local-hit=false"), 4)
        self.assertIn("local-hit=true", output)
        self.assertNotIn("cache-key=", output)
        log = self.cargo("test", "--workspace", "--frozen", "-v")
        self.assertIn("Fresh unit-dep", log)
        self.assertIn("current ... ok", log)
        self.assertNotIn("initial ... ok", log)
        with self.assertRaises(ValueError):
            cache.restore_local(self.src, self.home, env, seed)

    def test_reject_linked_local_target(self):
        env = dict(self.env, GITHUB_REPOSITORY="example/project", GITHUB_OUTPUT=str(self.dir / "out"),
                   DRIVER_CACHE="local", DRIVER_CACHE_SCOPE="tests")
        seed = self.dir / "prepared"
        store = seed / "targets" / cache.local_id(self.src, self.home, env)
        store.mkdir(parents=True)
        (store / "debug").symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Invalid prepared"):
            cache.restore_local(self.src, self.home, env, seed)
        self.assertFalse((self.src / "target").exists())

    def test_no_existing_or_external_targets(self):
        for scope in ("", "../unsafe", "a\nb", "z" * 65):
            with self.assertRaises(ValueError):
                self.key(scope)
        with self.assertRaises(ValueError):
            self.key(CARGO_TARGET_DIR="other")
        (self.src / "target").symlink_to(self.home)
        with self.assertRaises(ValueError):
            self.key()
        with self.assertRaises(ValueError):
            cache.prune(self.src, self.env)


if __name__ == "__main__":
    unittest.main()
