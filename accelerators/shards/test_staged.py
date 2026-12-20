"""Offline tests for complementary archive selection and full nextest inventories."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import staged


def target(name, kind="test", enabled=True):
    return {"kind": [kind], "test": enabled, "name": name}


def workspace(*others):
    return json.dumps({"packages": [
        {"targets": [target("app", "bin"), target("slow-case"), target("beta"),
                     target("helper", "example", False)]},
        {"targets": [target("support", "lib"), target("first"), target("alpha"),
                     target("disabled", enabled=False), *others]},
    ]})


class ArchiveTests(unittest.TestCase):
    def test_sorted_complement_across_members_and_new_targets(self):
        path = Path("build output/tests.tar.zst")
        prefix = ["cargo", "nextest", "archive", "--locked", "--workspace", "--zstd-level", "1",
                  "--zstd-long", "--archive-file", str(path)]
        for phase, flags in [
            ("early", ["--test", "first", "--test", "slow-case"]),
            ("remaining", ["--lib", "--bins", "--test", "alpha", "--test", "beta", "--test", "new"]),
        ]:
            with self.subTest(phase=phase), patch.object(subprocess, "check_output",
                                                         return_value=workspace(target("new"))) as metadata, \
                 patch.object(subprocess, "run") as run:
                staged.archive(phase, ["slow-case", "first"], path)
                metadata.assert_called_once_with(["cargo", "metadata", "--format-version", "1",
                                                  "--locked", "--no-deps"], stdin=subprocess.DEVNULL)
                run.assert_called_once_with(prefix + flags, stdin=subprocess.DEVNULL, check=True)

    def test_fast_archive_changes_compression_only(self):
        with patch.object(subprocess, "check_output", return_value=workspace()), patch.object(subprocess, "run") as run:
            for phase in ("early", "remaining"):
                staged.archive(phase, ["first"], "test.tar.zst")
                original = run.call_args.args[0]
                staged.archive(phase, ["first"], "test.tar.zst", fast=True)
                changed = run.call_args.args[0]
                i = original.index("--zstd-level")
                self.assertEqual(changed, original[:i] + ["--zstd-level=-3"] + original[i + 3:])
                self.assertTrue(run.call_args.kwargs["check"])

    def test_remaining_unit_tests_when_every_integration_target_was_early(self):
        with patch.object(subprocess, "check_output", return_value=workspace()), \
             patch.object(subprocess, "run") as run:
            staged.archive("remaining", ["first", "slow-case", "alpha", "beta"], "rest.tar.zst")
        self.assertEqual(run.call_args.args[0][-2:], ["--lib", "--bins"])
        self.assertNotIn("--test", run.call_args.args[0])

    def test_reject_unsafe_unknown_and_ambiguous_targets_before_build(self):
        path = "tests.tar.zst"
        with patch.object(subprocess, "check_output", return_value=workspace()) as metadata, \
             patch.object(subprocess, "run") as run:
            for targets in [[], ["first", "first"], ["missing"], ["app"], ["disabled"], ["helper"],
                            [False], "first", ["--all"], ["a*"], ["[ab]"], ["../x"], ["a\x00b"]]:
                with self.subTest(targets=targets), self.assertRaises(ValueError):
                    staged.archive("early", targets, path)
            for phase, output in [("other", path), ("early", "--bad.tar.zst"), ("early", "x.zip")]:
                with self.subTest(phase=phase, output=output), self.assertRaises(ValueError):
                    staged.archive(phase, ["first"], output)
            for bad in [target("first"), target("a?"), target("benchmark", "bench"),
                        target("example", "example"), {}]:
                metadata.return_value = workspace(bad)
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    staged.archive("remaining", ["first"], path)
            run.assert_not_called()

    def test_failed_build_propagates(self):
        with patch.object(subprocess, "check_output", return_value=workspace()), \
             patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(23, "cargo")), \
             self.assertRaises(subprocess.CalledProcessError):
            staged.archive("early", ["first"], "tests.tar.zst")


class InventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "list.json"
        self.suite = {"binary-id": "sample::integration", "testcases": {
            "nested::works": {"filter-match": {"status": "matches"}},
            "ignored": {"filter-match": {"status": "mismatch", "reason": "ignored"}},
        }}

    def test_selected_names_qualified_by_binary(self):
        suites = {"one": self.suite, "two": dict(self.suite, **{"binary-id": "sample"})}
        self.path.write_text(json.dumps({"rust-suites": suites}))
        self.assertEqual(staged.inventory(self.path), {"sample::integration nested::works", "sample nested::works"})

    def test_reject_empty_malformed_partitioned_or_repeated_listing(self):
        for bad in [None, {}, [], {"a": self.suite, "b": self.suite},
                    {"a": {"binary-id": "x", "testcases": {}}},
                    {"a": dict(self.suite, testcases={"only": self.suite["testcases"]["ignored"]})},
                    {"a": dict(self.suite, **{"binary-id": "bad name"})},
                    {"a": dict(self.suite, testcases={"test": {}})},
                    {"a": dict(self.suite, testcases={"case": {"filter-match": {"status": "unknown"}}})}]:
            self.path.write_text(json.dumps({"rust-suites": bad}))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                staged.inventory(self.path)
        valid = json.dumps({"rust-suites": {"one": self.suite}})
        for bad in ["", "not JSON", "{}", valid.replace('"ignored"', '"nested::works"', 1),
                    valid.replace('"ignored"', '"partition"'), valid.replace('"reason"', '"invalid"'),
                    valid.replace('"ignored"', '"unknown"'), valid.replace("nested::works", "")]:
            self.path.write_text(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                staged.inventory(self.path)


if __name__ == "__main__":
    unittest.main()
