# Native Rust builds for amd64 images

This composite action uses BuildKit's native Linux compiler on ARM64 or
amd64. On ARM64 it installs Debian's x86-64 GNU cross toolchain in the
builder and compiles the locked release with an explicit target. BuildKit
still runs downstream stages for Linux amd64. On ARM64, enable amd64
execution for any downstream `RUN` instructions and container smoke tests.

Use a trusted checkout with Bash, Python 3.9+, Docker access and a configured
Buildx builder. Replace the placeholders with a reviewed Runski commit and
a reviewed SHA-256 of the whole Dockerfile. Keep that digest in workflow
configuration so Dockerfile changes require review.

```yaml
- uses: looskis/runski/accelerators/image@REVIEWED_COMMIT_SHA
  with:
    dockerfile: Dockerfile
    dockerfile-sha256: REVIEWED_DOCKERFILE_SHA256
    target: service
    tag: example:ci
    jobs: '12'
- run: docker run --rm --platform linux/amd64 example:ci --version
```

The input must start with a Debian-based official Rust stage that installs a
versioned cargo-chef, a planner that copies build inputs and writes
`recipe.json`, then a stage that cooks and builds the same locked release
targets. Its final command must copy the binaries from `target/release/`.
The action replaces that dependency planning and cooking with one native
build. It keeps the build's source copies, binary selectors and downstream
stages intact. Choose a named runtime stage that consumes these binaries.
See [the test fixture](test_recipe.py) for the supported shape.

`working-directory` defaults to the checkout and sets the Docker context.
The generated Dockerfile goes to Buildx on stdin with the context's
`.dockerignore`. Dockerfile-specific ignore files are unsupported. Set
`cold: 'true'` for `--pull --no-cache` during benchmarks. Otherwise normal
builder caching applies. The action loads the image locally, verifies its
platform and never pushes. Keep all application smoke checks in the workflow.

Run offline tests with `python3 -B -m unittest discover -s accelerators/image`.
