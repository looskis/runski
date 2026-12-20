"""Run with python3 -I -B accelerators/native-tests/test_native.py."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import argparse
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run


class ParserTests(unittest.TestCase):
    def test_ready_groups_give_longest_waiting_target_the_next_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        output = []
        gate = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(gate.wait, 3)
            pending = run.ReadyGroups(executor, lambda name: -{"slow": 50, "fast": 1}[name])
            jobs = [pending.submit(lambda name, i: output.append((name, i)), key, i)
                    for i, key in enumerate(["fast", "slow", "slow"])]
            gate.set()
            for j in jobs:
                j.result(timeout=5)
        self.assertEqual(output, [("slow", 1), ("slow", 2), ("fast", 0)])

    def test_feature_only_arguments(self):
        flags = ["--features", "lib/one,lib/two", "--no-default-features", "-F", "", "--features=other"]
        self.assertEqual(run.feature_flags(flags), flags)
        for args in (["--ignored"], ["--doc"], ["--features"], ["--features", "--test"],
                     ["--tests"], ["--workspace"], ["-p", "a"], "--ignored", ["--", "one"], [4]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                run.feature_flags(args)

    def test_listing(self):
        self.assertEqual(run.listed("only: test\n\n1 test, 0 benchmarks\n"), {"only"})
        self.assertEqual(run.listed("0 tests, 0 benchmarks\n"), set())
        for bad in ("", "a: test\n", "a: test\na: test\n2 tests, 0 benchmarks", "1 test, 0 benchmarks",
                    "bench: benchmark\n0 tests, 1 benchmark", "unrecognized\n0 tests, 0 benchmarks"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                run.listed(bad)

    def test_full_id_matching_with_slow_case_and_ignore_reason(self):
        summary = "test result: ok. 1 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 1.00s"
        success = ("test suite::case has been running for over 60 seconds\n"
                   "test suite::case - should panic ... ok\ntest live ... ignored, offline only\n" + summary)
        run.checked(success, {"suite::case"}, {"live"})
        for raw in (success.replace(" - should panic ... ok", ""), success + "\n" + summary,
                    success.replace("ignored, offline only", "ok"), success.replace("0 filtered", "1 filtered"),
                    success.replace("test live", "test wrong"), success.replace(summary, ""),
                    success + "\ntest suite::case ... ok"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                run.checked(raw, {"suite::case"}, {"live"})

    def test_shard_summary_must_report_only_expected_filtered_cases(self):
        raw = "test a ... ok\ntest result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 3 filtered out; finished in 1s"
        run.checked(raw, {"a"}, set(), 3)
        for bad in [raw.replace("3 filtered", "0 filtered"), raw.replace("a ...", "b ...")]:
            with self.assertRaises(ValueError):
                run.checked(bad, {"a"}, set(), 3)

    def test_stream_uses_current_binary_not_stale_disk_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Cargo.toml"
            path.write_text('[package]\nname = "tiny"')
            target = {"kind": ["test"], "name": "checks"}
            exe = {"kind": ["bin"], "name": "tiny"}
            pkg = {"targets": [target, exe], "id": "tiny@1", "name": "tiny", "manifest_path": str(path)}
            meta = {"packages": [pkg], "workspace_members": [pkg["id"]],
                    "resolve": {"nodes": [{"id": pkg["id"], "features": []}]}}
            artifact = {"reason": "compiler-artifact", "profile": {"test": True}, "target": target,
                        "package_id": pkg["id"], "executable": sys.executable}
            ready = []
            def stream():
                yield json.dumps(artifact)
                self.assertFalse(ready)
                yield json.dumps(dict(artifact, target=exe, profile={"test": False}))
                self.assertEqual(ready, ["tiny/test/checks"])
                yield json.dumps({"reason": "build-finished", "success": False})
            with self.assertRaisesRegex(ValueError, "did not finish"):
                run.discover(meta, stream(), lambda k, *_: ready.append(k))

            end = {"reason": "build-finished", "success": True}
            missing = [json.dumps(item) for item in (artifact, end)]
            with self.assertRaisesRegex(ValueError, "Missing runtime executable"):
                run.discover(meta, missing, lambda *_: self.fail("ran a stale binary"))
            missing.insert(1, json.dumps(dict(artifact, target=exe, profile={"test": False},
                                              executable=str(path))))
            with self.assertRaisesRegex(ValueError, "Missing integration binary"):
                run.discover(meta, missing, lambda *_: self.fail("ran a stale binary"))

    def test_custom_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Cargo.toml"
            for body in ("[[test]]\nharness = false", "[lib]\n'harness'=false",
                         'bin = [{name = "custom", "harness" = false}]'):
                path.write_text(body)
                with self.assertRaises(ValueError):
                    run.check_harness(path)

    def test_missing_or_duplicate_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Cargo.toml"
            path.write_text('[package]\nname = "tiny"')
            target = {"kind": ["example"], "name": "sample", "test": False}
            pkg = {"targets": [target], "id": "tiny@1", "name": "tiny", "manifest_path": str(path)}
            metadata = {"packages": [pkg], "workspace_members": [pkg["id"]],
                        "resolve": {"nodes": [{"id": pkg["id"], "features": []}]}}
            artifact = {"reason": "compiler-artifact", "profile": {"test": True}, "target": target,
                        "package_id": pkg["id"], "executable": sys.executable}
            end = {"reason": "build-finished", "success": True}

            def discover(*records):
                return run.discover(metadata, "\n".join(json.dumps(o) for o in records))

            binaries, _ = discover(dict(artifact, profile={"test": False}), artifact, end)
            self.assertEqual(list(binaries), ["tiny/example/sample"])
            for records in ([artifact, artifact, end], [end], [artifact], [artifact, dict(end, success=False)],
                            [artifact, dict(end, success=False), end],
                            [dict(artifact, executable=None), end]):
                with self.assertRaises(ValueError):
                    discover(*records)
            pkg["targets"].append({"kind": ["lib"], "name": "missing"})
            with self.assertRaises(ValueError):
                discover(artifact, end)

    def test_missing_feature_gated_package_with_no_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Cargo.toml"
            path.write_text('[package]\nname="fixture"')
            lib = {"kind": ["lib"], "name": "normal"}
            binary = {"kind": ["bin"], "name": "tool", "required-features": ["local", "alias/extra"]}
            nodes = [{"id": "normal", "features": ["extra"], "deps": []},
                     {"id": "gated", "features": [], "deps": [{"name": "alias", "pkg": "normal"}]}]
            metadata = {"workspace_members": ["normal", "gated"], "resolve": {"nodes": nodes},
                        "packages": [dict(id=n, name=n, manifest_path=str(path), targets=[target])
                                     for n, target in (("normal", lib), ("gated", binary))]}
            metadata["packages"][1]["dependencies"] = [{"name": "normal", "rename": "alias"}]
            artifact = {"reason": "compiler-artifact", "profile": {"test": True}, "target": lib,
                        "package_id": "normal", "executable": sys.executable}
            output = json.dumps(artifact) + '\n{"reason":"build-finished","success":true}'
            self.assertEqual(list(run.discover(metadata, output)[0]), ["normal/lib/normal"])
            nodes[1]["features"] = ["local"]
            with self.assertRaisesRegex(ValueError, "gated/bin/tool"):
                run.discover(metadata, output)
            nodes[0]["features"] = []
            self.assertEqual(list(run.discover(metadata, output)[0]), ["normal/lib/normal"])

    def test_dependency_feature_uses_manifest_name_and_rejects_ambiguous_versions(self):
        package = {"name": "app", "id": "app", "dependencies": [{"name": "dep-name"}]}
        target = {"required-features": ["dep-name/special"]}
        nodes = {"app": {"deps": [{"name": "custom_lib", "pkg": "v1"}]},
                 "v1": {"features": ["special"]}, "v2": {"features": []}}
        names = {"v1": "dep-name", "v2": "dep-name"}
        self.assertTrue(run.enabled(target, package, nodes, names))
        nodes["app"]["deps"].append({"name": "other_version", "pkg": "v2"})
        with self.assertRaisesRegex(ValueError, "Ambiguous required-features dependency dep-name"):
            run.enabled(target, package, nodes, names)
        package["dependencies"] = [{"name": "dep-name", "rename": "other-version"}]
        target["required-features"] = ["other-version/special"]
        self.assertFalse(run.enabled(target, package, nodes, names))
        nodes["v2"]["features"] = ["special"]
        self.assertTrue(run.enabled(target, package, nodes, names))
        nodes["app"]["deps"].clear()
        self.assertFalse(run.enabled(target, package, nodes, names))

    def test_cancellation_and_order(self):
        opts = argparse.Namespace(cargo=[], first=["later"], jobs=2, inventory_only=False, alongside=None, split=[], overlap=False)
        runner = run.Runner(opts)
        together = threading.Barrier(2, timeout=3)

        def group(name):
            together.wait()
            if name.endswith("later"):
                raise ValueError("test failure")
            return {"started_s": 0, "elapsed_s": 1}

        def target(name, artifact, linked, pool):
            return [pool.submit(group, name)], {"case"}, set()

        with patch.object(runner, "invoke", side_effect=["host\n/a/b/c/d\n", "{}", ""]), \
             patch.object(run, "discover", return_value=({"p/test/first": None, "p/test/later": None}, [])), \
             patch.object(runner, "target", target), contextlib.redirect_stdout(io.StringIO()):
            result = runner.execute()
        self.assertNotEqual(result["exit"], 0)
        self.assertNotIn("inventory", result)
        self.assertEqual([t["id"] for t in result["targets"]], ["p/test/later", "p/test/first"])
        runner.active.add(object())
        with patch.object(runner, "stop") as stop:
            runner.cancel(signal.SIGTERM, None)
            stop.assert_called_once()
            with self.assertRaises(InterruptedError):
                runner.invoke(["false"])


@unittest.skipUnless(shutil.which("cargo") and shutil.which("rustc"), "requires a native Rust toolchain")
class Integration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="native workspace ")
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.env = dict(os.environ, CARGO_NET_OFFLINE="true", CARGO_TARGET_DIR=str(self.cwd / "build"))
        (self.cwd / "Cargo.toml").write_text('[workspace]\nmembers=["app"]\nresolver="2"\n')
        self.app = self.cwd / "app"
        for d in ("src", "tests", "examples"):
            (self.app / d).mkdir(parents=True)
        self.manifest = self.app / "Cargo.toml"
        self.manifest.write_text('[package]\nname="tiny"\nversion="0.1.0"\nedition="2021"\n[features]\nextra=[]\n')
        (self.app / "src/main.rs").write_text("fn main() {}")
        (self.app / "examples/sample.rs").write_text("fn main() {}")
        (self.app / "tests/check.rs").write_text("""
#[test] fn context() {
    assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    assert_eq!(std::env::var("CARGO_PKG_NAME").unwrap(), "tiny");
    assert!(std::path::Path::new(env!("CARGO_BIN_EXE_tiny")).is_file());
}
#[test] #[cfg(feature="extra")] fn with_feature() {}
#[test] #[ignore="manual"] fn manual() { std::fs::write("BAD", "").unwrap(); panic!() }
""")
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.cwd, env=self.env, check=True)

    def launch(self, path, *args, ok=True):
        report = self.cwd / path
        result = subprocess.run([sys.executable, "-I", "-B", str(HERE / "run.py"), "--report", str(report),
                                 "--jobs", "2", "--test-threads", "4", "--first", "check", *args],
                                cwd=self.cwd, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertFalse((self.app / "BAD").exists())
        return json.loads(report.read_text()) if report.exists() and report.stat().st_size else None

    def test_inventory_and_failure(self):
        base = self.launch("baseline", "--inventory-only", "--", "--features", "tiny/extra")
        current = self.launch("current", "--cargo-json", '["--features", "tiny/extra"]')
        self.assertEqual(base["inventory"]["sha256"], current["inventory"]["sha256"])
        self.assertEqual(current["inventory"]["passed"], ["tiny/test/check::context", "tiny/test/check::with_feature"])
        self.assertEqual(current["inventory"]["ignored"], ["tiny/test/check::manual"])
        self.assertEqual(len(current["targets"]), 3)
        self.assertEqual(current["targets"][0]["id"], "tiny/test/check")
        (self.app / "src/main.rs").write_text('fn main() {}\n#[test] fn failing() { panic!() }')
        failed = self.launch("failed", ok=False)
        self.assertNotIn("inventory", failed)
        self.assertEqual(len(failed["targets"]), 3)

    def test_pipeline_preserves_exact_inventory_and_propagates_shard_failure(self):
        target = "tiny/test/check"
        (self.cwd / "times.json").write_text(json.dumps({
            "targets": {target: 120}, "cases": {target + "::context": 60}}))
        args = ["--", "--features", "tiny/extra"]
        base = self.launch("serial", *args)
        args = ["--overlap", "--history", "times.json", "--split", "check", "--shards", "3", *args]
        miss = self.launch("other", *["other/test/check" if x == "check" else x for x in args])
        self.assertEqual(len(next(row["shards"] for row in miss["targets"] if row["id"] == target)), 1)
        args[args.index("check")] = target
        result = self.launch("parallel", *args)
        self.assertEqual(result["inventory"], base["inventory"])
        jobs = next(row["shards"] for row in result["targets"] if row["id"] == target)
        self.assertEqual(sorted((j["selected"], j["ignored"]) for j in jobs), [(1, 0), (1, 1)])
        with (self.app / "tests/check.rs").open("a") as f:
            f.write("#[test] fn failing() { panic!() }")
        failed = self.launch("failing", *args, ok=False)
        self.assertNotIn("inventory", failed)
        self.assertNotEqual(failed["exit"], 0)

    def test_only_target_requires_feature(self):
        (self.cwd / "Cargo.toml").write_text('[workspace]\nmembers=["app", "tool"]\nresolver="2"\n')
        tool = self.cwd / "tool"
        tool.mkdir()
        (tool / "Cargo.toml").write_text("""
[package]
name = "tool"
version = "0.1.0"
edition = "2021"
[features]
default = ["enable"]
enable = ["extra"]
extra = []
[[bin]]
name = "tool"
path = "main.rs"
required-features = ["extra"]
""")
        (tool / "main.rs").write_text("fn main() {}\n#[test] fn gated() {}")
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.cwd, env=self.env, check=True)
        case = "tool/bin/tool::gated"
        self.assertIn(case, self.launch("default")["inventory"]["passed"])
        disabled = self.launch("disabled", "--", "--no-default-features")
        self.assertNotIn(case, disabled["inventory"]["selected"])
        explicit = self.launch("explicit", "--", "--no-default-features", "--features", "tool/enable")
        self.assertIn(case, explicit["inventory"]["passed"])

    def test_custom_library_name_cannot_hide_a_missing_binary(self):
        (self.cwd / "Cargo.toml").write_text('[workspace]\nmembers=["app", "tool"]\nresolver="2"\n')
        with self.manifest.open("a") as f:
            f.write('[lib]\nname="custom_library"\n')
        (self.app / "src/lib.rs").write_text("")
        tool = self.cwd / "tool"
        tool.mkdir()
        (tool / "Cargo.toml").write_text("""
[package]
name = "tool"
version = "0.1.0"
edition = "2021"
[dependencies]
tiny = { path = "../app" }
[[bin]]
name = "tool"
path = "main.rs"
required-features = ["tiny/extra"]
""")
        (tool / "main.rs").write_text("fn main() {}")

        def cargo(*args):
            return subprocess.check_output(["cargo", *args], cwd=self.cwd, env=self.env, text=True)

        cargo("generate-lockfile", "--offline")
        flags = ["--features", "tiny/extra"]
        metadata = json.loads(cargo("metadata", "--format-version", "1", "--locked", *flags))
        output = cargo("test", "--locked", "--workspace", "--all-targets", "--no-run",
                       "--message-format=json-render-diagnostics", *flags)
        self.assertIn("tool/bin/tool", run.discover(metadata, output)[0])
        incomplete = "\n".join(line for line in output.splitlines()
                               if json.loads(line).get("target", {}).get("name") != "tool")
        with self.assertRaisesRegex(ValueError, "tool/bin/tool"):
            run.discover(metadata, incomplete)

    def test_alongside_status_and_failure(self):
        script = self.cwd / "side check"
        script.write_text('#!/bin/sh\ntest -f Cargo.toml || exit 99\necho hello\nexit 17\n')
        script.chmod(0o700)
        result = self.launch("side", "--alongside", script.name, ok=False)
        self.assertEqual(result["alongside"]["exit"], 17)
        self.assertEqual(result["exit"], 17)
        self.assertGreaterEqual(result["elapsed_s"], result["alongside"]["elapsed_s"])
        self.assertTrue(result["inventory"]["passed"])
        for i, args in enumerate((["--alongside", str(script)], ["--alongside", "../escape"],
                                  ["--alongside", "app/Cargo.toml"], ["--alongside", "side check ; exit 0"],
                                  ["--inventory-only", "--alongside", script.name])):
            self.launch(str(i), *args, ok=False)
        script.write_text("#!/bin/sh\nsleep 0.1\necho joined > side.done\n")
        (self.app / "src/main.rs").write_text("broken")
        report = self.launch("failed-build", "--alongside", script.name, ok=False)
        self.assertEqual(report["alongside"]["exit"], 0)
        self.assertTrue((self.cwd / "side.done").exists())

    def test_custom_target_never_invoked(self):
        with self.manifest.open("a") as manifest:
            manifest.write('[[test]]\nname="unsafe-example"\nharness=false\n')
        (self.app / "tests/unsafe-example.rs").write_text('fn main() { std::fs::write("BAD", "").unwrap() }')
        self.launch("custom", ok=False)


if __name__ == "__main__":
    unittest.main()
