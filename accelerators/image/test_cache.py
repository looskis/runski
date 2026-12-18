"""Exercise cache bounds and the Node action without GitHub or a Docker daemon."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import recipe
from test_recipe import SOURCE, RUNTIME


class Cache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="build context ")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.event = self.work / "event.json"
        self.settings = dict(
            IMAGE_CACHE="read-write", IMAGE_CACHE_MODE="max", IMAGE_CACHE_SCOPE="example-ci",
            IMAGE_DOCKERFILE_SHA256=sha256(SOURCE).hexdigest(),
            IMAGE_TARGET="service", IMAGE_COLD="false",
            GITHUB_EVENT_NAME="push", GITHUB_EVENT_PATH=str(self.event),
            GITHUB_REF="refs/heads/test", GITHUB_REPOSITORY="example/project",
            ACTIONS_RUNTIME_TOKEN="synthetic-test-only",
            ACTIONS_RESULTS_URL="https://results-receiver.actions.githubusercontent.com/",
        )
        self.set_event()

    def set_event(self, name="example/project", private=True, head=None):
        data = {"repository": {"full_name": name, "private": private}}
        if head:
            data["pull_request"] = {"head": {"repo": {"full_name": head}}}
        self.event.write_text(json.dumps(data))

    def flags(self, **changes):
        settings = dict(self.settings, **changes)
        return recipe.cache_flags(settings, recipe.cache_policy(settings))

    def test_cache_scope_reuse_and_isolation(self):
        seed = self.flags(IMAGE_COLD="true")
        self.assertNotIn("--cache-from", seed)
        self.assertIn("--cache-to", seed)
        dest = seed[seed.index("--cache-to") + 1]
        warm = self.flags(IMAGE_CACHE="read-only")
        self.assertNotIn("--cache-to", warm)
        source = warm[warm.index("--cache-from") + 1]
        self.assertIn("type=gha,version=2,scope=runski-", source)
        self.assertEqual(source + ",mode=max", dest)
        self.assertNotIn(source, self.flags(IMAGE_CACHE_SCOPE="a-different-image"))
        self.assertNotIn(source, self.flags(IMAGE_DOCKERFILE_SHA256="0" * 64))
        self.assertNotIn(source, self.flags(IMAGE_TARGET="another"))
        self.assertNotIn(source, self.flags(IMAGE_CACHE_MODE="min"))
        self.assertFalse(self.flags(IMAGE_CACHE="read-only", IMAGE_COLD="true"))
        self.assertFalse(self.flags(IMAGE_CACHE="off"))

    def test_pr_is_read_only_and_no_foreign_cache_access(self):
        self.set_event(head="example/project")
        args = self.flags(GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/14/merge")
        self.assertNotIn("--cache-to", args)
        self.assertIn("--cache-from", args)
        self.assertFalse(self.flags(GITHUB_EVENT_NAME="pull_request_target"))
        self.assertFalse(self.flags(GITHUB_REF="refs/tags/v1.0.0"))
        self.set_event(head="fork/project")
        self.assertFalse(self.flags(GITHUB_EVENT_NAME="pull_request"))
        self.set_event(name="another/project")
        self.assertFalse(self.flags())
        self.set_event(private=False)
        self.assertFalse(self.flags())

    def test_metadata_and_runtime_guards(self):
        for values in [
            dict(IMAGE_CACHE="write"), dict(IMAGE_CACHE_MODE="auto"),
            dict(IMAGE_CACHE_SCOPE=""), dict(IMAGE_CACHE_SCOPE="test,url=bad"),
            dict(IMAGE_CACHE_SCOPE="contains\nnewline"), dict(ACTIONS_RUNTIME_TOKEN=""),
            dict(ACTIONS_RESULTS_URL="https://example.org/"),
            dict(ACTIONS_RESULTS_URL="http://results-receiver.actions.githubusercontent.com/"),
            dict(ACTIONS_RESULTS_URL="https://user@results-receiver.actions.githubusercontent.com/"),
        ]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.flags(**values)

    def test_dependency_recipe_keeps_pin_and_cross_target(self):
        source = recipe.recipe(SOURCE, self.settings["IMAGE_DOCKERFILE_SHA256"],
                               "service", "8", dependencies=True)
        self.assertEqual(source.count("cargo install cargo-chef --locked --version 0.1.73"), 1)
        self.assertIn("COPY --from=plan /src/recipe.json recipe.json", source)
        self.assertIn("RUN cargo chef cook --locked --release --recipe-path recipe.json "
                      "--target x86_64-unknown-linux-gnu --jobs 8 --bin example", source)
        self.assertIn("RUN cargo build --locked --release --target x86_64-unknown-linux-gnu --jobs 8", source)
        self.assertTrue(source.endswith(RUNTIME.decode()))
        self.assertNotIn("--mount", source)

    @unittest.skipUnless(shutil.which("node"), "node required for the JavaScript action test")
    def test_runtime_only_reaches_buildx(self):
        (self.work / "Dockerfile").write_bytes(SOURCE)
        docker = self.work / "docker"
        docker.write_text("""#!/bin/bash
set -eu
test -z "${GITHUB_TOKEN:-}" || exit 11
if [[ "$1" == buildx ]]; then
  printf '%s\\n' "$@" >args
  cat >generated
  if [[ -n "${ACTIONS_RUNTIME_TOKEN:-}" ]]; then touch runtime; fi
  exit 0
fi
test -z "${ACTIONS_RUNTIME_TOKEN:-}" && test -z "${ACTIONS_RESULTS_URL:-}" || exit 12
echo linux/amd64
""")
        docker.chmod(0o700)
        env = {k: v for k, v in self.settings.items() if not k.startswith("IMAGE_")}
        env.update(PATH=str(self.work) + ":" + os.environ["PATH"], GITHUB_TOKEN="private-only",
                   GITHUB_WORKSPACE=str(self.work), GITHUB_ENV=str(self.work / "job-env"))
        for key, val in {**self.settings, "IMAGE_JOBS": "8", "IMAGE_DOCKERFILE": "Dockerfile",
                         "IMAGE_TAG": "example:test", "IMAGE_COLD": "true",
                         "IMAGE_WORKING_DIRECTORY": "."}.items():
            if key.startswith("IMAGE_"):
                env["INPUT_" + key[6:].replace("_", "-")] = val
        entry = Path(__file__).resolve().with_name("build.cjs")
        for mode in ("read-write", "off"):
            with self.subTest(mode=mode):
                (self.work / "runtime").unlink(missing_ok=True)
                env["INPUT_CACHE"] = mode
                result = subprocess.run(["node", entry], cwd=self.work, env=env, capture_output=True,
                                        text=True, check=True)
                enabled = mode != "off"
                self.assertEqual((self.work / "runtime").exists(), enabled)
                self.assertFalse((self.work / "job-env").exists())
                args = (self.work / "args").read_text()
                source = (self.work / "generated").read_text()
                self.assertIn("--load", args)
                self.assertIn("--no-cache", args)
                self.assertNotIn("--cache-from", args)
                self.assertEqual("--cache-to" in args, enabled)
                self.assertEqual("cargo chef cook" in source, enabled)
                for key in ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RESULTS_URL", "GITHUB_TOKEN"):
                    self.assertNotIn(env[key], args + source + result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
