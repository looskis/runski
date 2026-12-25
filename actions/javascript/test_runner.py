import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run as js


class Release(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        env = patch.dict(
            os.environ,
            GITHUB_SHA="e" * 40,
            GITHUB_REPOSITORY_OWNER="example",
            GITHUB_STEP_SUMMARY=str(Path("summary").absolute()),
        )
        env.start()
        self.addCleanup(env.stop)

    def test_script_hooks_and_shell_boundaries(self):
        Path("package.json").write_text(
            json.dumps({"scripts": {"prebuild": "codegen", "build": "turbo build"}})
        )
        jobs = js.make_plan("auto", "4", "standard", False)["jobs"]
        self.assertEqual([j["argv"] for j in jobs], [["npm", "run", "build"]])
        for command in ("echo 'oops'", "npm run build;id", "npm run unknown"):
            with self.assertRaises(ValueError):
                js.make_plan(command, "1", "standard", False)
        with self.assertRaises(ValueError):
            js.make_plan("auto", "1", "standard", True)

    def test_native_shards(self):
        for cmd in ("vitest run", "playwright test", "jest"):
            self.assertEqual(
                len(js.make_plan(cmd, "auto", "standard", False)["jobs"]), 1
            )
            spec = js.make_plan(cmd, "auto", "large", True)
            self.assertEqual(spec["jobs"][3]["argv"][-1], "--shard=4/4")
            self.assertNotIn("--shard", str(spec["serial"]["argv"]))
        for n in ("0", "5", "-1"):
            with self.assertRaises(ValueError):
                js.make_plan("jest", n, "standard", False)

    def test_multiple_workspaces_and_dependencies(self):
        js.CONFIG.parent.mkdir(parents=True)
        targets = [
            {
                "id": k,
                "outputs": [k + "/dist"],
                "needs": [] if k != "client" else ["ui"],
            }
            for k in ["ui", "client", "docs"]
        ]
        for kind in [
            "webpack",
            "esbuild",
            "rspack",
            "next",
            "turbopack",
            "vite",
            "rolldown",
            "metro",
            "expo",
            "pnpm",
        ]:
            js.CONFIG.write_text(json.dumps({"tool": kind, "targets": targets}))
            spec = js.make_plan("auto", "4", "large", True)
            self.assertEqual(len(spec["jobs"]), 2)
            self.assertEqual(spec["jobs"][0]["tasks"], ["ui", "client"])
        targets[0]["needs"] = ["client"]
        js.CONFIG.write_text(json.dumps({"tool": "webpack", "targets": targets}))
        with self.assertRaises(ValueError):
            js.make_plan("auto", "4", "large", True)

    def test_ts_solution(self):
        for key in ["a", "b"]:
            Path(key).mkdir()
            Path(key, "tsconfig.json").write_text(
                '{"compilerOptions":{"outDir":"dist"}}'
            )
        Path("tsconfig.json").write_text(
            '{"files":[],"references":[{"path":"a"},{"path":"b"}]}'
        )
        self.assertEqual(len(js.make_plan("tsc -b", 4, "standard", True)["jobs"]), 2)
        Path("a/tsconfig.json").write_text('{"extends":"../config"}')
        self.assertEqual(len(js.make_plan("tsc -b", 4, "standard", False)["jobs"]), 1)

    def test_comparison(self):
        spec = js.make_plan("jest", 2, "standard", True)
        root = Path("results")
        for slot, tests in (("serial", ["A", "B"]), ("0", ["A"]), ("1", ["B"])):
            (root / slot).mkdir(parents=True)
            (root / slot / "receipt.json").write_text(
                json.dumps(
                    {
                        "slot": slot,
                        "tests": tests,
                        "tasks": [],
                        "files": {},
                        "sha": os.environ["GITHUB_SHA"],
                    }
                )
            )
        js.verify(spec, root)
        path = root / "1" / "receipt.json"
        valid = js.read(path)
        for delta in [
            {"slot": "0"},
            {"tests": ["C"]},
            {"tests": ["A"]},
            {"sha": "old"},
            {"files": {"oops": "sha"}},
        ]:
            path.write_text(json.dumps({**valid, **delta}))
            with self.assertRaises(ValueError):
                js.verify(spec, root)
        path.unlink()
        path.parent.rmdir()
        with self.assertRaises(ValueError):
            js.verify(spec, root)

    def test_unsafe_outputs(self):
        for value in (".", "/tmp", "a/../b", ".env", "node_modules", "out/.git", ""):
            with self.assertRaises(ValueError):
                js.safe(value)

    def test_skip_fails(self):
        with self.assertRaises(ValueError):
            js.test_ids(
                "jest",
                {
                    "testResults": [
                        {"name": "test", "assertionResults": [{"status": "skipped"}]}
                    ]
                },
            )


if __name__ == "__main__":
    unittest.main()
