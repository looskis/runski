# SPDX-License-Identifier: MIT OR Apache-2.0
"""Offline tests. Run with python3 -B test_build.py and the selected stable toolchain."""

import os
from pathlib import Path
import shutil
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch

import build


class SourceTests(unittest.TestCase):
    def test_patches_require_a_unique_anchor(self):
        self.assertEqual(build.once("abc", "b", "d"), "adc")
        for source in ("ac", "abbc"):
            with self.assertRaises(ValueError):
                build.once(source, "b", "d")

    def test_tampered_source_fails_before_compilation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/collector.rs").write_text("changed")
            for version, pin in build.PINS.items():
                with self.assertRaisesRegex(ValueError, "collector.rs"):
                    build.prepare(root, root / version, pin)

    def test_reject_relative_output(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            build.build("1.95.0", Path("relative"))


class SetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="driver setup ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.seed = self.root / ".local/share/runski/cargo-seed"
        self.args = self.root / "args"
        self.outputs = self.root / "env"
        for name, command in (("uname", "echo 'Darwin arm64'"), ("rustup", "exit 0"),
                              ("python3", 'printf "%s\\n" "$@" > "$RUNNER_TEMP/args"')):
            path = self.root / name
            path.write_text("#!/bin/bash\n" + command + "\n")
            path.chmod(0o700)

    def setup_action(self, invalid=False, **settings):
        self.args.unlink(missing_ok=True)
        self.outputs.unlink(missing_ok=True)
        env = dict(PATH=str(self.root) + ":/usr/bin:/bin", DRIVER_PACKAGE="fixture", DRIVER_CRATE="",
                   DRIVER_VERSION="1.95.0", DRIVER_JOBS="4", DRIVER_THREADS="4", DRIVER_LLD="true",
                   DRIVER_DEPS="false", RUNNER_TEMP=str(self.root), HOME=str(self.root),
                   GITHUB_ENV=str(self.outputs), GITHUB_OUTPUT=str(self.root / "outputs"),
                   GITHUB_ACTION_PATH=str(build.HERE))
        result = sp.run(["/bin/bash", build.HERE / "setup.sh"], env=env | settings)
        if invalid:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.args.exists())
            return
        self.assertEqual(result.returncode, 0)
        homes = [line.split("=", 1)[1] for line in self.outputs.read_text().splitlines()
                 if line.startswith("CARGO_HOME=")]
        self.assertLessEqual(len(homes), 1)
        return Path(homes[0]) if homes else None

    def test_driver_and_registry_require_explicit_opt_in(self):
        (self.seed / "registry").mkdir(parents=True)
        (self.seed / ".runski-seed").touch()
        self.assertIsNone(self.setup_action())
        self.assertNotIn("--prebuilt", self.args.read_text().splitlines())
        for prebuilt, seed in (("true", "true"), ("true", "false"), ("false", "true")):
            home = self.setup_action(DRIVER_PREBUILT=prebuilt, DRIVER_REGISTRY_SEED=seed)
            self.assertEqual("--prebuilt" in self.args.read_text().splitlines(), prebuilt == "true")
            self.assertEqual(home, self.seed if seed == "true" else None)
        for setting in ("DRIVER_PREBUILT", "DRIVER_REGISTRY_SEED"):
            self.setup_action(invalid=True, **{setting: "invalid"})

    def test_additional_test_crates_are_explicit_and_validated(self):
        self.setup_action()
        self.assertNotIn("RUNSKI_RUST_TEST_", self.outputs.read_text())
        self.setup_action(DRIVER_TEST_CRATES="big_test other", DRIVER_TEST_THREADS="6")
        self.assertIn("RUNSKI_RUST_TEST_CRATES=big_test other", self.outputs.read_text().splitlines())
        self.assertIn("RUNSKI_RUST_TEST_THREADS=6", self.outputs.read_text().splitlines())
        for names in ("some-*", "test  test", "test\nOTHER=true", "tests/*.rs", "test,other"):
            self.setup_action(invalid=True, DRIVER_TEST_CRATES=names)
        for count in ("0", "129", "3 5", "x"):
            self.setup_action(invalid=True, DRIVER_TEST_THREADS=count)

    def test_unavailable_registry_keeps_normal_cargo_resolution(self):
        self.assertIsNone(self.setup_action(DRIVER_REGISTRY_SEED="true"))
        (self.seed / "registry").mkdir(parents=True)
        self.assertIsNone(self.setup_action(DRIVER_REGISTRY_SEED="true"))
        (self.seed / ".runski-seed").touch()
        other = self.seed.rename(self.root / "other")
        self.seed.symlink_to(other)
        self.assertIsNone(self.setup_action(DRIVER_REGISTRY_SEED="true"))

    def test_private_job_cargo_home_takes_precedence(self):
        (self.seed / "registry").mkdir(parents=True)
        (self.seed / ".runski-seed").touch()
        (self.seed / "registry/example.crate").write_bytes(b"public")
        (self.seed / "credentials.toml").write_text("excluded")
        (self.seed / "config.toml").write_text("excluded")
        for settings in (dict(DRIVER_DEPS="true"), dict(DRIVER_CACHE="read-only")):
            home = self.setup_action(DRIVER_REGISTRY_SEED="true", **settings)
            self.assertEqual(home.name, "cargo")
            self.assertEqual(home.parent.parent, self.root)
            self.assertFalse((home / "credentials.toml").exists())
            if "DRIVER_DEPS" in settings:
                self.assertEqual((home / "config.toml").read_bytes(), (build.HERE / "test-deps.toml").read_bytes())
            else:
                self.assertFalse((home / "config.toml").exists())
            archive = home / "registry/example.crate"
            self.assertEqual(archive.read_bytes(), b"public")
            archive.write_bytes(b"private job edit")
            self.assertEqual((self.seed / "registry/example.crate").read_bytes(), b"public")

    def test_combined_settings_and_no_seed_without_opt_in(self):
        (self.seed / "registry").mkdir(parents=True)
        (self.seed / ".runski-seed").touch()
        (self.seed / "registry/example.crate").touch()
        home = self.setup_action(DRIVER_DEPS="true")
        self.assertFalse((home / "registry").exists())
        home = self.setup_action(DRIVER_REGISTRY_SEED="true", DRIVER_DEPS="true", DRIVER_CACHE="read-write")
        self.assertTrue((home / "registry/example.crate").exists())
        self.assertTrue((home / "config.toml").is_file())


class PrebuiltTests(unittest.TestCase):
    """Use small stand-ins for rustc-dev and compiler output. Never touch the user's image."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.tmp)))
        self.version = "1.95.0"
        self.image = build.image_dir(self.version)
        self.out = self.tmp / "job"
        self.root = self.tmp / "toolchain"
        self.rustc = self.root / "bin/rustc"
        self.lib = self.root / "lib/librustc_driver-abc.dylib"
        self.base = self.root / "lib/rustlib/rustc-src/rust/compiler/rustc_monomorphize"
        self.action = self.tmp / "action"
        for path in (self.rustc, self.lib, self.base / "Cargo.toml", self.base / "src/collector.rs",
                     *(self.action / name for name in build.INPUTS)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(path.name)
        self.enterContext(patch.object(build, "HERE", self.action))
        self.toolchain = self.enterContext(patch.object(
            build, "toolchain", return_value=(self.rustc, "aarch64-apple-darwin")))
        self.enterContext(patch.object(build, "prepare", return_value=self.base / "lib.rs"))
        self.verify = self.enterContext(patch.object(build, "verify"))

        def compile_fixture(args, **kwargs):
            output = Path(args[args.index("-o") + 1])
            output.write_text(output.name)

        self.compile = self.enterContext(patch.object(sp, "run", side_effect=compile_fixture))

    def assert_fresh_build(self, version=None, *, prepare_image=False, prebuilt=True):
        out = self.image if prepare_image else self.out
        build.build(version or self.version, out, prepare_image=prepare_image,
                    prebuilt=prebuilt and not prepare_image)
        self.verify.assert_called_once()
        self.assertEqual(self.compile.call_count, 2)
        self.assertEqual((out / "rustc-driver").read_text(), "rustc-driver")
        self.verify.reset_mock()
        self.compile.reset_mock()

    def test_hit_uses_private_verified_copies_after_action_relocation(self):
        self.assert_fresh_build(prepare_image=True)
        action = self.tmp / "fresh-action"
        shutil.copytree(self.action, action)
        with patch.object(build, "HERE", action):
            build.build(self.version, self.out, prebuilt=True)
        self.assertEqual(self.toolchain.call_count, 2)
        self.compile.assert_not_called()
        self.verify.assert_not_called()
        self.assertEqual({p.name for p in self.out.iterdir()}, set(build.BINARIES))
        for name in build.BINARIES:
            copy, original = self.out / name, self.image / name
            self.assertFalse(copy.samefile(original))
            self.assertEqual(copy.read_bytes(), original.read_bytes())
            self.assertEqual(copy.stat().st_mode & 0o777, 0o700)
            copy.write_bytes(b"changed")
            self.assertNotEqual(copy.read_bytes(), original.read_bytes())

    def test_drift_rebuilds_locally_and_leaves_image_alone(self):
        self.assert_fresh_build(prepare_image=True)
        for path in (self.rustc, self.lib, self.base / "Cargo.toml", self.base / "src/collector.rs",
                     *(self.action / name for name in build.INPUTS),
                     *(self.image / name for name in (*build.BINARIES, build.MANIFEST))):
            with self.subTest(path=path.name):
                old = path.read_bytes()
                path.write_bytes(b"drift")
                self.assert_fresh_build()
                self.assertEqual(path.read_bytes(), b"drift")
                path.write_bytes(old)
        self.assertFalse((self.out / build.MANIFEST).exists())

    def test_incompatible_toolchain_or_unsafe_image_is_a_miss(self):
        self.assert_fresh_build(prepare_image=True)
        other = self.tmp / "moved"
        shutil.copytree(self.root, other)
        with patch.object(build, "image_dir", return_value=self.image):
            for rustc, host, version in ((other / "bin/rustc", "aarch64-apple-darwin", self.version),
                                         (self.rustc, "aarch64-unknown-linux-gnu", self.version),
                                         (self.rustc, "aarch64-apple-darwin", "1.100.0")):
                self.toolchain.return_value = rustc, host
                self.assert_fresh_build(version)
        self.toolchain.return_value = self.rustc, "aarch64-apple-darwin"
        self.image.chmod(0o755)
        self.assert_fresh_build()
        self.image.chmod(0o700)
        driver = self.image / "rustc-driver"
        original = driver.rename(self.tmp / "other-driver")
        driver.symlink_to(original)
        self.assert_fresh_build()

    def test_failed_verification_never_publishes_a_manifest(self):
        self.verify.side_effect = RuntimeError("sample failed")
        with self.assertRaisesRegex(RuntimeError, "sample failed"):
            build.build(self.version, self.image, prepare_image=True)
        self.assertFalse((self.image / build.MANIFEST).exists())
        self.assertFalse((self.image / "rustc-driver").exists())

    def test_opt_in_absent_image_and_no_reuse_in_place(self):
        self.assert_fresh_build()
        self.assertFalse(self.image.exists())
        self.assert_fresh_build(prepare_image=True)
        self.assert_fresh_build(prebuilt=False)
        with self.assertRaisesRegex(ValueError, "separate"):
            build.build(self.version, self.image, prebuilt=True)
        with self.assertRaises(FileExistsError):
            build.build(self.version, self.image, prepare_image=True)


class RustTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.tmp = Path(folder.name)
        cls.root = Path(sp.check_output(["rustc", "--print", "sysroot"], text=True).strip())
        cls.host = sp.check_output(["rustc", "-vV"], text=True).split("host: ")[1].splitlines()[0]
        cls.wrapper = cls.tmp / "rustc-wrapper"
        cls.env = dict(build.environment(), RUNSKI_BUILT_SYSROOT=str(cls.root),
                       RUNSKI_BUILT_HOST=cls.host, RUNSKI_RUST_PACKAGE="sample-lib",
                       CARGO_PKG_NAME="sample-lib", RUNSKI_RUST_LLD="1")
        sp.run(["rustc", "--edition=2024", build.HERE / "wrapper.rs", "-o", cls.wrapper],
               env=cls.env, check=True)
        os.link(cls.wrapper, cls.tmp / "runski-cc")
        # Record the argv received by an ordinary compiler or the selected driver.
        for name in ("rustc", "rustc-driver"):
            path = cls.tmp / name
            path.write_text(
                '#!/bin/sh\nif [ "$1" = "--print" ]; then echo "$RUNSKI_BUILT_SYSROOT"; '
                'else printf "%s\\n" "$0" "$@"; echo "threads=${RUNSKI_RUST_THREADS:-}"; fi\n'
            )
            path.chmod(0o700)

    def invoke(self, directory="debug/deps", name="sample_lib", extra=(), **env):
        cmd = [self.wrapper, self.tmp / "rustc", "--crate-name", name,
               "--emit=dep-info,link", "--out-dir", self.tmp / directory, *extra]
        return sp.check_output(cmd, text=True, env=self.env | env).splitlines()

    def test_package_and_crate_selection(self):
        for directory in ("debug/deps", "debug/build/sample-lib/abc/out"):
            args = self.invoke(directory)
            self.assertEqual(Path(args[0]).name, "rustc-driver")
            self.assertIn(str(self.root), args)
            self.assertIn(f"-Clinker={self.tmp / 'runski-cc'}", args)
        self.assertEqual(Path(self.invoke(name="other", RUNSKI_RUST_CRATE="other")[0]).name,
                         "rustc-driver")
        for args in (self.invoke(name="helper"), self.invoke(CARGO_PKG_NAME="other"),
                     self.invoke(extra=("-C", "incremental=cache"))):
            self.assertEqual(Path(args[0]).name, "rustc")
            self.assertIn(f"-Clinker={self.tmp / 'runski-cc'}", args)

    def test_named_tests_use_their_own_thread_count_only_for_native_debug_tests(self):
        env = dict(RUNSKI_RUST_TEST_CRATES="large other", RUNSKI_RUST_TEST_THREADS="4",
                   RUNSKI_RUST_THREADS="16")
        def selected(name="large", flags=("--test",), directory="debug/deps", **overrides):
            args = self.invoke(directory, name, flags, **(env | overrides))
            return Path(args[0]).name, args[-1]

        self.assertEqual(selected(), ("rustc-driver", "threads=4"))
        self.assertEqual(selected("other"), ("rustc-driver", "threads=4"))
        self.assertEqual(selected("sample_lib"), ("rustc-driver", "threads=16"))
        for args in (selected("larger"), selected(flags=()), selected(CARGO_PKG_NAME="another"),
                     selected(directory="release/deps"), selected(flags=("--test", "--target=wasm32-unknown-unknown")),
                     selected(flags=("--test", "-Cincremental=cache")), selected(flags=("--test", "--crate-type=proc-macro"))):
            self.assertEqual(args[0], "rustc")

    def test_pass_through(self):
        for args in (
            self.invoke("debug/release/deps"),
            self.invoke("release/build/sample-lib/def/out"),
            self.invoke("custom/deps"),
            self.invoke(extra=("--target=wasm32-unknown-unknown",)),
            self.invoke(extra=("--sysroot", "/other")),
            self.invoke(extra=("--print=cfg",)),
        ):
            self.assertEqual(Path(args[0]).name, "rustc")
            self.assertFalse(any("runski-cc" in a for a in args))
        self.assertFalse(any("runski-cc" in a for a in self.invoke(extra=("-Clinker=my-cc",))))
        self.assertFalse(any("runski-cc" in a for a in self.invoke(RUNSKI_RUST_LLD="0")))
        with self.assertRaises(sp.CalledProcessError):
            self.invoke(RUNSKI_BUILT_SYSROOT="/mismatch")

    def test_overlap(self):
        path = self.tmp / "overlap-test"
        sp.run(["rustc", "--edition=2024", "--test", build.HERE / "test_overlap.rs",
                "-o", path], env=self.env, check=True)
        sp.run([path], env=self.env, check=True)

    def test_cargo_selects_debug_only(self):
        # Use stock rustc as a stand-in for the driver to exercise Cargo's real
        # argument layout and LLD without requiring the rustc-dev component.
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            os.link(self.wrapper, root / "rustc-wrapper")
            os.link(self.wrapper, root / "runski-cc")
            (root / "rustc-driver").symlink_to(self.root / "bin/rustc")
            (root / "Cargo.toml").write_text(
                '[package]\nname="sample-lib"\nversion="0.1.0"\nedition="2024"\n'
            )
            (root / "src").mkdir()
            (root / "src/lib.rs").write_text("#[test] fn sum() { assert_eq!(1+1, 2); }")
            env = dict(self.env, RUSTC_WRAPPER=str(root / "rustc-wrapper"),
                       CARGO_INCREMENTAL="0", RUNSKI_RUST_TRACE="1", CARGO_TARGET_DIR=str(root / "target"))
            for flags, expected in (([], 2), (["--release"], 0)):
                result = sp.run(["cargo", "test", "--offline", *flags], env=env, cwd=root,
                                text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr.count("Runski Rust driver selected"), expected,
                                 result.stderr)


if __name__ == "__main__":
    unittest.main()
