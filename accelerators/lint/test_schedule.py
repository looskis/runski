from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import schedule


GATE = b"""checks() {
  cargo clippy --locked --workspace --all-targets -- -D warnings
  cargo clippy --locked --workspace --all-targets --release -- -D warnings
  python3 probe.py
  RUSTDOCFLAGS='-D warnings' cargo doc --locked --workspace --no-deps
}
"""


class ScheduleTests(unittest.TestCase):
    def test_overlap_and_dependencies(self):
        started, docs, finished = Event(), Event(), Event()

        def run(step):
            if step == "release":
                started.set()
                self.assertTrue(docs.wait(3))
                finished.set()
            elif step == "dev":
                self.assertTrue(started.wait(3))
            elif step == "docs":
                docs.set()
            else:
                self.assertEqual(step, "policy")
                self.assertTrue(finished.is_set())

        schedule.schedule(run)
        self.assertTrue(finished.is_set())

    def test_failure_in_any_step_fails_the_job(self):
        for failure in ("release", "dev", "policy", "docs"):
            def run(step):
                if step == failure:
                    raise RuntimeError(step)

            with self.subTest(failure=failure), self.assertRaisesRegex(RuntimeError, failure):
                schedule.schedule(run)

    def test_unrecognized_gate_is_rejected(self):
        for change in (GATE.replace(b"--release", b""), GATE.replace(b"-D", b"-W"),
                       GATE.replace(b"probe.py", b"other.py"), GATE.replace(b"}", b"  true\n}")):
            with self.assertRaises(ValueError):
                schedule.commands(change, "checks", "probe.py")

    def test_pins_flags_and_output(self):
        with TemporaryDirectory() as directory:
            old = Path.cwd()
            os.chdir(directory)
            try:
                self.exercise_workspace()
            finally:
                os.chdir(old)

    def exercise_workspace(self):
        Path("gate.sh").write_bytes(GATE)
        Path("probe.py").write_bytes(b"assert True\n")
        settings = {
            "LINT_SCRIPT": "gate.sh", "LINT_SCRIPT_SHA256": sha256(GATE).hexdigest(),
            "LINT_FUNCTION": "checks", "LINT_JOBS": "3", "LINT_CRATE": "sample",
            "LINT_POLICY": "probe.py", "LINT_POLICY_SHA256": sha256(b"assert True\n").hexdigest(),
        }
        with patch.dict(os.environ, settings, clear=True), patch("subprocess.run") as run:
            for key in ("LINT_SCRIPT_SHA256", "LINT_POLICY_SHA256", "PYTHONOPTIMIZE"):
                with patch.dict(os.environ, {key: "1"}), self.assertRaises(ValueError):
                    schedule.main()
            run.assert_not_called()
            for invalid in ("0", "-1", "1.5", "2 3", "4\n"):
                with patch.dict(os.environ, LINT_RELEASE_JOBS=invalid), self.assertRaisesRegex(ValueError, "release-jobs"):
                    schedule.main()
            run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "rustdoc"):
                schedule.main()
            run.reset_mock()
            doc = Path("target/doc/sample/index.html")
            doc.parent.mkdir(parents=True)
            doc.touch()
            schedule.main()
            self.assertEqual(run.call_count, 4)
            self.assertEqual(run.call_args.args[0], ["python3", "probe.py"])
            for call in run.call_args_list:
                self.assertTrue(call.kwargs["check"])
                env = call.kwargs["env"]
                self.assertEqual(env["CARGO_BUILD_JOBS"], "3")
                self.assertEqual(env["CLIPPY_CONF_DIR"], str(Path.cwd()))
                if "doc" in call.args[0]:
                    self.assertEqual(env["RUSTDOCFLAGS"], "-D warnings")

            for override in ("", "2"):
                run.reset_mock()
                with patch.dict(os.environ, LINT_RELEASE_JOBS=override):
                    schedule.main()
                self.assertEqual(run.call_count, 4)
                self.assertCountEqual([call.args[0] for call in run.call_args_list],
                                      schedule.commands(GATE, "checks", "probe.py").values())
                for call in run.call_args_list:
                    expected = (override or "3") if "--release" in call.args[0] else "3"
                    self.assertEqual(call.kwargs["env"]["CARGO_BUILD_JOBS"], expected)


if __name__ == "__main__":
    unittest.main()
