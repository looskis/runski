import contextlib
from hashlib import sha256
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import recipe


RUNTIME = b"""FROM debian:bookworm AS service
COPY --from=compile /bin/example /bin/example
USER 1234
ENTRYPOINT ["/bin/example"]
"""
SOURCE = b"""FROM rust:slim-bookworm AS tools
WORKDIR /src
RUN cargo install cargo-chef --locked --version 0.1.73
FROM tools AS plan
COPY Cargo.toml Cargo.lock ./
COPY src src
RUN cargo chef prepare --recipe-path recipe.json
FROM tools AS compile
COPY --from=plan /src/recipe.json recipe.json
RUN cargo chef cook --locked --release --recipe-path recipe.json \\
    --bin example
COPY Cargo.toml Cargo.lock ./
COPY src src
ARG BUILD_ID=local
RUN cargo build --locked --release \\
    --bin example \\
 && cp target/release/example /bin/example
""" + RUNTIME


def transform(source):
    return recipe.recipe(source, sha256(source).hexdigest(), "service", "8")


class RecipeTests(unittest.TestCase):
    def test_cross_compile_only_the_rust_stage(self):
        out = transform(SOURCE)
        self.assertIn("FROM --platform=$BUILDPLATFORM rust:slim-bookworm AS tools", out)
        self.assertIn("FROM tools AS compile\nCOPY Cargo.toml", out)
        self.assertIn("ARG BUILD_ID=local", out)
        self.assertNotIn("cargo chef", out)
        self.assertIn("cargo build --locked --release --target x86_64-unknown-linux-gnu --jobs 8", out)
        self.assertIn("cp target/x86_64-unknown-linux-gnu/release/example /bin/example", out)
        self.assertTrue(out.endswith(RUNTIME.decode()))

    def test_reject_drift_and_unsupported_builds(self):
        digest = sha256(SOURCE).hexdigest()
        for pin, target, jobs in [("bad", "service", "8"), (digest, "compile", "8"),
                                  (digest, "service", "1 && false")]:
            with self.assertRaises(ValueError):
                recipe.recipe(SOURCE, pin, target, jobs)
        for change in (SOURCE.replace(b"--locked", b""),
                       SOURCE.replace(b"FROM tools AS compile", b"RUN cargo test\nFROM tools AS compile"),
                       SOURCE.replace(b"recipe.json \\", b"recipe.json --bin other \\"),
                       SOURCE.replace(b"target/release/", b"target/debug/")):
            with self.assertRaises(ValueError):
                transform(change)

    def build(self, source, **changes):
        """Run the action's entry point and return its Buildx command and Dockerfile."""
        settings = dict(self.settings(), **changes)
        with patch.dict(os.environ, settings), patch.object(Path, "read_bytes", return_value=source), \
                patch("subprocess.run") as build, patch("subprocess.check_output", return_value="linux/amd64\n"), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            recipe.main()
        return build.call_args.args[0], build.call_args.kwargs["input"], printed.getvalue()

    def settings(self):
        return {
            "IMAGE_DOCKERFILE": "Containerfile", "IMAGE_TARGET": "service", "IMAGE_JOBS": "8",
            "IMAGE_DOCKERFILE_SHA256": sha256(SOURCE).hexdigest(),
            "IMAGE_TAG": "example:ci", "IMAGE_COLD": "true",
        }

    def test_local_cache_keeps_the_dependency_layers(self):
        args, source, _ = self.build(SOURCE, IMAGE_DOCKERFILE_SHA256="", IMAGE_CACHE="local", IMAGE_COLD="false")
        self.assertEqual(source.decode(), recipe.recipe(SOURCE, "", "service", "8", dependencies=True))
        self.assertIn(b"cargo chef cook --locked --release", source)
        for flag in ("--no-cache", "--cache-from", "--cache-to"):
            self.assertNotIn(flag, args)

    def test_another_shape_builds_unchanged_without_a_pin(self):
        changed = SOURCE.replace(b"FROM tools AS compile", b"RUN cargo test\nFROM tools AS compile")
        short = b"FROM debian:bookworm AS service\n"
        for source in (changed, short):
            args, built, printed = self.build(source, IMAGE_DOCKERFILE_SHA256="")
            self.assertEqual(built, source)
            self.assertEqual(args[args.index("--platform") + 1], "linux/amd64")
            self.assertIn("::warning title=No native Rust build::", printed)
            # The same file fails while a pin asks for a review, and so do wrong inputs.
            with self.assertRaises(ValueError):
                self.build(source, IMAGE_DOCKERFILE_SHA256=sha256(source).hexdigest())
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.build(SOURCE, IMAGE_DOCKERFILE_SHA256="", IMAGE_JOBS="many")

    def test_load_only_and_verify_architecture(self):
        with patch.dict(os.environ, self.settings()), patch.object(Path, "read_bytes", return_value=SOURCE), \
                patch("subprocess.run") as build, patch("subprocess.check_output") as inspect:
            inspect.return_value = "linux/amd64\n"
            recipe.main()
            self.assertEqual(build.call_args.kwargs["input"], transform(SOURCE).encode())
            self.assertTrue(build.call_args.kwargs["check"])
            args = build.call_args.args[0]
            self.assertIn("--no-cache", args)
            self.assertIn("--load", args)
            self.assertNotIn("--push", args)
            inspect.return_value = "linux/arm64\n"
            with self.assertRaisesRegex(RuntimeError, "linux/amd64"):
                recipe.main()


if __name__ == "__main__":
    unittest.main()
