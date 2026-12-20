"""Offline tests for the Rust image seed builder using a synthetic Cargo home."""
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools/rust-bundle.py"
SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
REGISTRY = "index.crates.io-1949cf8c6b5b557f"
CACHE = f"registry/cache/{REGISTRY}"
INDEX = f"registry/index/{REGISTRY}"
DRIVER = ("build.py", "collect.rs", "driver.rs", "merge.rs", "overlap.rs", "wrapper.rs")


def package(name, version="1.0.0", body=b"fixture", source=SOURCE):
    checksum = hashlib.sha256(body).hexdigest()
    return (f'[[package]]\nname="{name}"\nversion="{version}"\n'
            f'source="{source}"\nchecksum="{checksum}"\n')


@unittest.skipIf(sys.version_info < (3, 11), "requires Python 3.11+")
class Bundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "cargo home"
        self.lock = self.root / "Cargo.lock"
        self.out = self.root / "seed.tar.gz"
        self.lock.write_text(package("fixture"))
        self.crate = self.write(f"{CACHE}/fixture-1.0.0.crate")
        self.index = self.write(f"{INDEX}/.cache/fi/xt/fixture", b"metadata")

    def write(self, name, body=b"fixture"):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def launch(self, *args, ok=True):
        existing = self.out.exists() or self.out.is_symlink()
        result = subprocess.run([sys.executable, "-IB", str(TOOL), "--cargo-home", str(self.home),
                                 "--out", str(self.out), "--lock", str(self.lock), *args],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        if not ok:
            self.assertEqual(self.out.exists() or self.out.is_symlink(), existing)
            return
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        with tarfile.open(self.out, "r:gz") as archive:
            self.assertTrue(all(m.isfile() and m.mode == 0o600 for m in archive))
            self.assertEqual(len(archive.getnames()), len(set(archive.getnames())))
            files = {name: archive.extractfile(name).read() for name in archive.getnames()}
        self.out.unlink()
        return result.stdout, files

    def test_only_public_locked_archives_and_reviewed_driver_files(self):
        other = self.root / "second.lock"
        other.write_text(package("fixture") + package("fixture", "2.0.0-alpha+3")
                         + package("private", source="registry+https://private.invalid")
                         + '[[package]]\nname="workspace"\nversion="1.0.0"\n')
        self.write(f"{CACHE}/fixture-2.0.0-alpha+3.crate")
        for file in ("credentials.toml", "config.toml", f"{INDEX}/config.json",
                     f"{CACHE}/fixture-9.0.0.crate", f"{CACHE}/private-1.0.0.crate",
                     f"{INDEX}/.cache/pr/iv/private", f"registry/src/{REGISTRY}/a/main.rs"):
            self.write(file, b"never include")
        output, files = self.launch("--lock", str(other))
        self.assertIn("archived=2 indexes=1", output)
        self.assertEqual(set(files), {"driver/" + name for name in DRIVER} | {
            "cargo/.runski-seed", f"cargo/{CACHE}/fixture-1.0.0.crate",
            f"cargo/{CACHE}/fixture-2.0.0-alpha+3.crate", f"cargo/{INDEX}/.cache/fi/xt/fixture",
            f"cargo/{INDEX}/config.json"})
        for name in DRIVER:
            self.assertEqual(files["driver/" + name], (ROOT / "accelerators/rust" / name).read_bytes())
        self.assertEqual(files["cargo/.runski-seed"], b"2\n")
        self.assertEqual(json.loads(files[f"cargo/{INDEX}/config.json"]),
                         {"dl": "https://static.crates.io/crates", "api": "https://crates.io"})
        self.assertNotIn(b"never include", b"".join(files.values()))

    def test_opt_in_target_has_its_own_namespace_and_no_other_files(self):
        target = self.home / "target"
        self.write("target/debug/deps/libtest.rlib", b"dependency")
        self.write("target/release/service", b"excluded")
        key = "a" * 64
        args = ["--pruned-target", str(target), "--local-id", key]
        _, files = self.launch(*args)
        self.assertEqual(files["cargo/targets/" + key + "/debug/deps/libtest.rlib"], b"dependency")
        self.assertNotIn(b"excluded", files.values())
        self.launch("--pruned-target", str(target), ok=False)
        self.launch("--local-id", key, ok=False)
        self.launch(*args[:-1], "../../other", ok=False)
        (target / "debug/link").symlink_to(target / "release/service")
        self.launch(*args, ok=False)

    def test_short_sparse_names_and_missing_pairs(self):
        self.lock.write_text("".join(package(n) for n in ("a", "ab", "abc", "miss", "none")))
        for name, path in [("a", "1/a"), ("ab", "2/ab"), ("abc", "3/a/abc")]:
            self.write(f"{CACHE}/{name}-1.0.0.crate")
            self.write(f"{INDEX}/.cache/{path}", b"metadata")
        self.write(f"{CACHE}/miss-1.0.0.crate")
        self.write(f"{INDEX}/.cache/no/ne/none")
        output, files = self.launch()
        self.assertIn("missing=2", output)
        self.assertEqual(files["cargo/.runski-seed"], b"3\n")
        self.assertFalse(any("miss-" in name for name in files))
        self.assertIn(f"cargo/{INDEX}/.cache/no/ne/none", files)
        self.assertIn("indexes=4", output)

    def test_mismatch_rejects_even_when_index_missing(self):
        self.crate.write_bytes(b"unexpected")
        self.launch(ok=False)
        self.index.unlink()
        self.launch(ok=False)

    def test_conflict_traversal_and_bad_checksum(self):
        other = self.root / "second.lock"
        other.write_text(package("fixture", body=b"different"))
        self.launch("--lock", str(other), ok=False)
        for row in [package("../outside"), package("fixture", "../outside"),
                    package("fixture").split("checksum")[0], package("fixture")[:-3] + '"\n']:
            self.lock.write_text(row)
            self.launch(ok=False)

    def test_refuse_symlinks_and_never_overwrite(self):
        for path in [self.lock, self.crate, self.index, self.index.parent, self.home]:
            original = path.rename(path.with_suffix(".real"))
            path.symlink_to(original)
            self.launch(ok=False)
            path.unlink()
            original.rename(path)
        existing = self.root / "existing"
        existing.write_bytes(b"keep")
        self.out.symlink_to(existing)
        self.launch(ok=False)
        self.assertTrue(self.out.is_symlink())
        self.out = existing
        self.launch(ok=False)
        self.assertEqual(existing.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
