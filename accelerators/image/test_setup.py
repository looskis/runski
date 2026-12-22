"""Exercise cold-start scheduling without Docker, apt or network access."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import recipe

PREPARE = Path(__file__).resolve().parent / "setup" / "prepare.sh"
BOOT = r"""
sync_inputs() {
  touch "$1"
  for i in $(seq 1 150); do
    if test -f "$2"; then return; fi
    sleep .02
  done
  exit 99
}
"""
DOCKER = BOOT + r"""
echo "$*" >> calls
case "$1 $2" in
  'context show') echo default ;;
  'context inspect') echo "$ENDPOINT" ;;
  'run --rm')
    test "$3" = --privileged && test "$5 $6" = '--install amd64' && test "$#" = 6 || exit 77
    sync_inputs emulation builder
    touch installed
    exit "$INSTALL" ;;
  'pull mirror.gcr.io/'*)
    sync_inputs builder emulation
    exit "$MIRROR" ;;
  'pull moby/buildkit:'*) exit "$HUB" ;;
  *) exit 98 ;;
esac
"""


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.env = dict(PATH=str(self.d) + os.pathsep + os.environ["PATH"],
                        RUNSKI_RUNNER_ENVIRONMENT="self-hosted", GITHUB_OUTPUT=str(self.d / "output"),
                        ENDPOINT="unix:///var/run/docker.sock", INSTALL="0", MIRROR="0", HUB="0")
        self.tool("docker", DOCKER)
        self.tool("uname", "echo Linux aarch64")

    def tool(self, name, source):
        path = self.d / name
        path.write_text("#!/bin/sh\nset -eu\n" + source + "\n")
        path.chmod(0o700)

    def invoke(self, args, **settings):
        return subprocess.run(args, cwd=self.d, env=dict(self.env, **settings),
                              capture_output=True, timeout=10).returncode

    def test_pinned_installer_and_buildkit_overlap(self):
        self.assertEqual(self.invoke(["bash", PREPARE]), 0)
        self.assertRegex((self.d / "calls").read_text(),
                         r"run --rm --privileged tonistiigi/binfmt@sha256:[a-f0-9]{64} --install amd64\n")
        self.assertRegex((self.d / "output").read_text(),
                         r"^image=mirror.gcr.io/moby/buildkit:buildx-stable-1@sha256:[a-f0-9]{64}\n$")

    def test_hub_fallback_keeps_digest(self):
        self.assertEqual(self.invoke(["bash", PREPARE], MIRROR="1"), 0)
        calls = (self.d / "calls").read_text()
        image = (self.d / "output").read_text().strip().removeprefix("image=")
        self.assertTrue(image.startswith("moby/buildkit:"))
        self.assertIn("pull mirror.gcr.io/" + image + "\n", calls)
        self.assertIn("pull " + image + "\n", calls)

    def test_daemon_builder_needs_only_the_missing_emulation(self):
        (self.d / "builder").touch()
        self.assertEqual(self.invoke(["bash", PREPARE], RUNSKI_BUILDKIT="false"), 0)
        self.assertNotIn("pull", (self.d / "calls").read_text())
        self.assertEqual((self.d / "output").read_text(), "image=\n")
        self.assertEqual(self.invoke(["bash", PREPARE], RUNSKI_BUILDKIT="false", INSTALL="9"), 9)
        # A handler that is present and enabled is enough.
        (self.d / "calls").unlink()
        for state, installs in (("enabled", False), ("disabled", True)):
            (self.d / "rosetta").write_text(state + "\ninterpreter /mnt/rosetta\n")
            self.assertEqual(self.invoke(["bash", PREPARE], RUNSKI_BUILDKIT="false", RUNSKI_BINFMT=str(self.d)), 0)
            self.assertEqual("--install amd64" in (self.d / "calls").read_text(), installs)

    def test_no_output_if_either_side_fails(self):
        for settings in [dict(INSTALL="9"), dict(MIRROR="1", HUB="9")]:
            self.assertEqual(self.invoke(["bash", PREPARE], **settings), 9)
            self.assertTrue((self.d / "installed").exists())
            self.assertFalse((self.d / "output").exists())
            (self.d / "installed").unlink()

    def test_only_local_disposable_runner(self):
        for settings in [dict(RUNSKI_RUNNER_ENVIRONMENT="github-hosted"),
                         dict(DOCKER_HOST="tcp://other:1234"), dict(ENDPOINT="ssh://other")]:
            self.assertNotEqual(self.invoke(["bash", PREPARE], **settings), 0)
        self.tool("uname", "echo Linux x86_64")
        self.assertNotEqual(self.invoke(["bash", PREPARE]), 0)
        self.assertNotIn("run --rm", (self.d / "calls").read_text())

    def test_cross_setup_waits_for_both_and_preserves_native_path(self):
        self.tool("apt-get", BOOT + """
if test "$1" = update; then sync_inputs apt rust; fi
touch apt-done
exit "$APT"
""")
        self.tool("rustup", BOOT + """
if test "$BUILDARCH" = arm64; then sync_inputs rust apt; fi
touch rust-done
exit "$RUST"
""")
        self.tool("rustc", 'echo "host: $HOST_TRIPLE-unknown-linux-gnu"')
        for tool in ("x86_64-linux-gnu-gcc", "x86_64-linux-gnu-ar", "rm"):
            self.tool(tool, "exit 0")
        script = recipe.TOOLS.partition("RUN ")[2].partition("\nENV ")[0]
        for arch, apt, rust, ok in [("arm64", "0", "0", True), ("arm64", "1", "0", False),
                                    ("arm64", "0", "1", False), ("amd64", "1", "0", True),
                                    ("amd64", "1", "1", False), ("other", "0", "0", False)]:
            with self.subTest(arch=arch, apt=apt, rust=rust):
                for marker in ("apt", "rust", "apt-done", "rust-done"):
                    (self.d / marker).unlink(missing_ok=True)
                rc = self.invoke(["/bin/sh", "-c", script], BUILDARCH=arch, APT=apt, RUST=rust,
                                 HOST_TRIPLE="aarch64" if arch == "arm64" else "x86_64")
                self.assertEqual(rc == 0, ok)
                self.assertEqual((self.d / "apt-done").exists(), arch == "arm64")
                self.assertEqual((self.d / "rust-done").exists(), arch in ("amd64", "arm64"))


if __name__ == "__main__":
    unittest.main()
