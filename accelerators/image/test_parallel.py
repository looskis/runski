"""Exercise both real action entrypoints using offline Cargo and Docker fixtures."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_recipe import SOURCE

ENTRY = Path(__file__).with_name("build.cjs").resolve()
GATE = b"""rust_lint() {
  cargo clippy --locked --workspace --all-targets -- -D warnings
  cargo clippy --locked --workspace --all-targets --release -- -D warnings
  python3 policy.py
  RUSTDOCFLAGS='-D warnings' cargo doc --locked --workspace --no-deps
}
"""
POLICY = b"""from pathlib import Path
import os
assert all(Path(name).is_file() for name in ("dev", "release", "docs"))
assert not any(name.startswith(("GITHUB_", "ACTIONS_", "DOCKER_", "GH_")) for name in os.environ)
Path("policy").touch()
assert not Path("fail-lint").exists()
"""
# Synchronize the two subprocesses with files, without assumptions about how
# fast they launch. A sequential implementation would hit the deadline.
WAIT = """
from pathlib import Path
import os, sys, time
def wait(name):
    deadline = time.monotonic() + 5
    while not Path(name).exists():
        if time.monotonic() > deadline:
            raise SystemExit("sibling did not start")
        time.sleep(.01)
"""
CARGO = WAIT + """
assert not any(k.startswith(("GITHUB_", "ACTIONS_", "DOCKER_", "GH_")) for k in os.environ)
assert os.environ["CARGO_BUILD_JOBS"] == "3"
assert os.environ["CARGO_INCREMENTAL"] == "0"
if sys.argv[1] == "doc":
    assert os.environ["RUSTDOCFLAGS"] == "-D warnings"
    index = Path("target/doc/example/index.html")
    index.parent.mkdir(parents=True)
    index.touch()
    Path("docs").touch()
else:
    assert sys.argv[1] == "clippy"
    Path("release" if "--release" in sys.argv else "dev").touch()
    wait("image-start")
"""
DOCKER = WAIT + """
if sys.argv[1] == "buildx":
    assert os.environ["ACTIONS_RUNTIME_TOKEN"] == "sample-runtime"
    assert "--cache-from" in sys.argv and "--cache-to" not in sys.argv
    assert "--load" in sys.argv and "--push" not in sys.argv
    assert "RUN cargo build" in sys.stdin.read()
    Path("image-start").touch()
    if not Path("image-only").exists():
        wait("dev")
    if Path("fail-image").exists():
        sys.exit(23)
    if Path("fail-lint").exists():
        wait("policy")
        time.sleep(.1)
    Path("image-built").touch()
else:
    assert sys.argv[1] == "image"
    assert not os.getenv("ACTIONS_RUNTIME_TOKEN")
    assert Path("image-built").is_file()
    Path("inspected").touch()
    print("linux/amd64")
"""


@unittest.skipUnless(shutil.which("node") and shutil.which("nice"), "requires Node and nice")
class Parallel(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="job path ")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name) / "checkout"
        self.work.mkdir()
        self.output = self.work.parent / "job-output"
        for name, contents in [("cargo", CARGO), ("docker", DOCKER)]:
            tool = self.work / name
            tool.write_text("#!" + sys.executable + "\n" + contents)
            tool.chmod(0o700)
        for name, contents in [("Dockerfile", SOURCE), ("gate.sh", GATE), ("policy.py", POLICY)]:
            (self.work / name).write_bytes(contents)
        event = self.work.parent / "event.json"
        event.write_text(json.dumps({"repository": {"private": True, "full_name": "owner/project"}}))
        self.env = dict(
            PATH=str(self.work) + ":" + os.environ["PATH"], HOME=temp.name, CARGO_INCREMENTAL="0",
            GITHUB_REF="refs/heads/test", GITHUB_REPOSITORY="owner/project", GITHUB_EVENT_NAME="push",
            GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(self.output), GITHUB_TOKEN="private-github",
            GH_TOKEN="private-gh", DOCKER_CONFIG="private-config", ACTIONS_RUNTIME_TOKEN="sample-runtime",
            ACTIONS_RESULTS_URL="https://results-receiver.actions.githubusercontent.com/",
        )
        self.inputs = {
            "working-directory": "checkout", "dockerfile": "Dockerfile",
            "dockerfile-sha256": sha256(SOURCE).hexdigest(), "target": "service",
            "tag": "demo:ci", "jobs": "12", "cold": "false", "cache": "read-only",
            "cache-scope": "demo", "cache-mode": "min", "parallel-lint": "true",
            "lint-script": "gate.sh", "lint-script-sha256": sha256(GATE).hexdigest(),
            "lint-policy": "policy.py", "lint-policy-sha256": sha256(POLICY).hexdigest(),
            "lint-crate": "example", "lint-jobs": "3",
        }

    def execute(self):
        self.env.update({"INPUT_" + k.upper(): v for k, v in self.inputs.items()})
        p = subprocess.run(["node", ENTRY], env=self.env, cwd=self.work.parent, timeout=20,
                           capture_output=True, text=True)
        for private in ["private-github", "private-gh", "sample-runtime", "private-config"]:
            self.assertNotIn(private, p.stdout + p.stderr)
        return p

    def test_both_complete(self):
        p = self.execute()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue((self.work / "inspected").exists())
        self.assertTrue((self.work / "policy").exists())
        self.assertEqual(self.output.read_text(), "lint-passed=true\n")

    def test_lint_failure_waits_for_image(self):
        (self.work / "fail-lint").touch()
        p = self.execute()
        self.assertNotEqual(p.returncode, 0)
        self.assertTrue((self.work / "inspected").exists())
        self.assertEqual(self.output.read_text(), "lint-passed=false\n")

    def test_image_failure_waits_for_lint(self):
        (self.work / "fail-image").touch()
        p = self.execute()
        self.assertNotEqual(p.returncode, 0)
        self.assertTrue((self.work / "policy").exists())
        self.assertEqual(self.output.read_text(), "lint-passed=true\n")

    def test_defaults_to_image_only(self):
        (self.work / "image-only").touch()
        del self.inputs["parallel-lint"]
        p = self.execute()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue((self.work / "inspected").exists())
        self.assertFalse((self.work / "dev").exists())
        self.assertEqual(self.output.read_text(), "lint-passed=false\n")

    def test_bad_pin_never_claims_lint_success(self):
        (self.work / "image-only").touch()
        self.inputs["lint-policy-sha256"] = "0" * 64
        p = self.execute()
        self.assertNotEqual(p.returncode, 0)
        self.assertTrue((self.work / "inspected").exists())
        self.assertEqual(self.output.read_text(), "lint-passed=false\n")


if __name__ == "__main__":
    unittest.main()
