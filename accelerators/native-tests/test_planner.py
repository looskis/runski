"""Run with python3 -I -B accelerators/native-tests/test_planner.py."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from planner import history_from_path, plan


TARGET = "fixture/test/process"


class HistoryTests(unittest.TestCase):
    def test_missing_regular_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "timings.json"
            for missing in (None, "", root, path):
                self.assertEqual(history_from_path(missing), {})
            values = {"targets": {TARGET: 130}, "cases": {TARGET + "::some::case": 2.75},
                      "shard_caps": {TARGET: 2}}
            path.write_text(json.dumps(values))
            self.assertEqual(history_from_path(str(path)), values)
            link = root / "link"
            link.symlink_to(path)
            self.assertEqual(history_from_path(link), {})
            with patch("planner.MAX_HISTORY_BYTES", 12):
                self.assertEqual(history_from_path(path), {})

    def test_malformed_cache_is_a_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            invalid = [
                b'\xff', b'{', b'null', b'[]', b'{"command":{}}', b'{"targets":[]}',
                b'{"targets":{},"targets":{}}', b'{"cases":{"x":1,"x":2}}',
                b'{"shard_caps":[]}', b'{"shard_caps":{"p/bin/app":1,"p/bin/app":2}}',
                b'{"targets":{"":1}}', b'{"cases":{"line\\nbreak":1}}',
                json.dumps({"targets": {"x" * 1025: 5}}).encode(),
            ]
            for seconds in ("true", "null", "-0.001", "86401", "NaN", "Infinity", "1e400",
                            '"0.5"', "{}", "[]", "9" * 4096):
                invalid.append(('{"cases":{"example":' + seconds + '}}').encode())
            for limit in (0, -1, 257, True, None, 1.5, 2.0, "2", [], {}):
                invalid.append(json.dumps({"targets": {TARGET: 80}, "shard_caps": {TARGET: limit}}).encode())
            for body in invalid:
                with self.subTest(body=body[:50]):
                    path.write_bytes(body)
                    self.assertEqual(history_from_path(path), {})


class PlanTests(unittest.TestCase):
    def test_exact_target_caps_only_limit_eligible_groups(self):
        other = "another/test/process"
        history = {"targets": {TARGET: 90, other: 90}, "shard_caps": {TARGET: 2}}
        active, ignored = set("abcdef"), {"manual", "external", "offline"}
        groups = plan(TARGET, active, ignored, shards=3, history=history)
        self.assertEqual(len(groups), 2)
        self.assertCountEqual([n for names, _ in groups for n in names], active)
        self.assertCountEqual([n for _, names in groups for n in names], ignored)
        self.assertEqual(len(plan(other, active, ignored, shards=3, history=history)), 3)
        self.assertEqual(plan(TARGET, active, ignored, shards=1, history=history), [(active, ignored)])
        for cap, limit in [(1, 1), (256, 3)]:
            history["shard_caps"][TARGET] = cap
            self.assertEqual(len(plan(TARGET, active, ignored, shards=3, history=history)), limit)
        for seconds in (0, 20):
            history["targets"][TARGET] = seconds
            self.assertEqual(plan(TARGET, active, ignored, shards=3, history=history), [(active, ignored)])

    def test_cap_preserves_filter_size_fallback(self):
        active = {c * 24000 for c in "abcdef"}
        history = {"targets": {TARGET: 90}}
        self.assertEqual(len(plan(TARGET, active, set(), shards=3, history=history)), 3)
        history["shard_caps"] = {TARGET: 2}
        self.assertEqual(plan(TARGET, active, set(), shards=3, history=history), [(active, set())])

    def test_no_extraneous_execution(self):
        history = {"targets": {TARGET: 240}}
        for active, ignored, count in [
            (set(), set(), 8), (set(), {"manual"}, 8), ({"a"}, {"manual"}, 8),
            ({"a", "b"}, {"manual"}, 1),
        ]:
            groups = plan(TARGET, active, ignored, shards=count, history=history)
            self.assertEqual(groups, [(active, ignored)])
        for invalid in (0, -1, 257, True, 2.5, "1"):
            with self.assertRaises(ValueError):
                plan(TARGET, {"t"}, set(), shards=invalid, history=history)
        with self.assertRaises(ValueError):
            plan(TARGET, {"bad"}, {"bad"}, shards=2, history=history)

    def test_short_targets_and_stale_keys(self):
        tests = {"one", "two", "three"}
        for history in [{}, {"targets": {TARGET: 0.01}}, {"targets": {TARGET: 20}},
                        {"targets": {"other": 900}, "cases": {TARGET + "::removed": 200}},
                        {"cases": {TARGET + "::manual": 50, TARGET + "::one::other": 100}}]:
            groups = plan(TARGET, tests, {"manual"}, shards=3, history=history)
            self.assertEqual(groups, [(tests, {"manual"})])

    def test_long_case_runs_separately(self):
        names = {"ordinary_" + str(i) for i in range(133)} | {"slow"}
        history = {"targets": {TARGET: 135}, "cases": {TARGET + "::slow": 63, TARGET + "::gone": 900}}
        groups = plan(TARGET, names, {"manual"}, shards=3, history=history)
        self.assertEqual(groups[0][0], {"slow"})
        self.assertEqual(sorted(len(active) for active, _ in groups), [1, 66, 67])
        self.assertEqual(set.union(*(group[0] for group in groups)), names)
        self.assertEqual([n for _, skipped in groups for n in skipped], ["manual"])

    def test_longest_first_balances_known_case_costs(self):
        history = {"cases": {TARGET + "::" + k: t for k, t in zip("abcd", [12, 5, 10, 3])}}
        groups = plan(TARGET, set("abcd"), set(), shards=4, history=history)
        self.assertEqual(groups, [(set("ad"), set()), (set("bc"), set())])

    def test_every_case_appears_exactly_once(self):
        for size in (2, 3, 6, 17, 50):
            active = ["case_" + str(i) for i in range(size)]
            skipped = ["skip_" + str(i) for i in range(size + 2)]
            history = {"targets": {TARGET: 120}, "cases": {
                TARGET + "::" + name: index * 7 for index, name in enumerate(active[::2])
            }}
            for count in (1, 2, 4, 16):
                with self.subTest(size=size, count=count):
                    opts = dict(history=history, shards=count)
                    groups = plan(TARGET, active, skipped, **opts)
                    self.assertEqual(groups, plan(TARGET, active[::-1], skipped[::-1], **opts))
                    self.assertEqual(len(groups), min(6, size, count))
                    self.assertTrue(all(names for names, _ in groups))
                    self.assertCountEqual([n for names, _ in groups for n in names], active)
                    self.assertCountEqual([n for _, names in groups for n in names], skipped)

    def test_large_or_ambiguous_argv_runs_whole(self):
        for case in ("δ" * 32768, "--ignored"):
            for active, ignored in [({"a", "b", case}, set()), ({"a", "b"}, {case})]:
                history = {"targets": {TARGET: 50}}
                groups = plan(TARGET, active, ignored, shards=2, history=history)
                self.assertEqual(groups, [(active, ignored)])

    @unittest.skipUnless(shutil.which("rustc"), "requires a native Rust toolchain")
    def test_native_exact_filters_match_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "native-tests"
            source = """
                #[test] fn one() {}
                #[test] fn one_more() {}
                mod inner { #[test] fn one() {} }
                #[test] #[should_panic] fn panics() { panic!() }
                #[test] #[ignore = "manual"] fn manual() { panic!() }
            """
            subprocess.run(["rustc", "--test", "-", "-o", binary], check=True, input=source, text=True)
            tests = {"one", "one_more", "inner::one", "panics"}
            history = {"targets": {TARGET: 75}, "cases": {TARGET + "::one": 50}}
            groups = plan(TARGET, tests, {"manual"}, shards=3, history=history)
            self.assertEqual(len(groups), 3)
            for active, ignored in groups:
                args = [binary, "--format", "pretty", "--color", "never", "--test-threads", "2",
                        "--exact", "--", *sorted(active | ignored)]
                output = subprocess.check_output(args, text=True)
                self.assertIn(f"{len(active)} passed; 0 failed; {len(ignored)} ignored; 0 measured; "
                              f"{5 - len(active) - len(ignored)} filtered out;", output)
                for name in active:
                    label = name + (" - should panic" if name == "panics" else "")
                    self.assertIn(f"test {label} ... ok", output)
                if ignored:
                    self.assertIn("test manual ... ignored, manual", output)


if __name__ == "__main__":
    unittest.main()
