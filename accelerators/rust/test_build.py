# SPDX-License-Identifier: MIT OR Apache-2.0
"""Offline tests. Run with python3 -B test_build.py and the selected stable toolchain."""

import os
from pathlib import Path
import subprocess as sp
import tempfile
import unittest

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
                'else printf "%s\\n" "$0" "$@"; fi\n'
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
