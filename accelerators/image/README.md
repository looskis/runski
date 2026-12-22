# Native Rust builds for amd64 images

This action uses BuildKit's native Linux compiler on ARM64 or amd64.
On ARM64 it installs Debian's x86-64 GNU cross toolchain in the builder and
compiles the locked release with an explicit target. BuildKit still runs
downstream stages for Linux amd64. On ARM64 enable amd64 execution for
downstream `RUN` instructions and container smoke tests.

Use a trusted checkout with Python 3.9+ and Docker access. The runner
supplies Node 24 to the action.

```yaml
- uses: looskis/runski/accelerators/image@REVIEWED_COMMIT_SHA
  with:
    dockerfile: Dockerfile
    target: service
    tag: example:ci
    jobs: '12'
- run: docker run --rm --platform linux/amd64 example:ci --version
```

The input must start with a Debian-based official Rust stage that installs
a versioned cargo-chef, a planner that copies build inputs and writes
`recipe.json`, then a stage that cooks and builds the same locked release
targets. Its final command must copy the binaries from `target/release/`.
Choose a named runtime stage that consumes these binaries. The action
retains source copies, binary selectors and downstream stages. See
[the test fixture](test_recipe.py) for the supported shape.

A Dockerfile of any other shape builds unchanged, with a warning. On ARM64
its amd64 compiler then runs emulated, which is slow, so give that job a
generous time limit. To review every change instead, set
`dockerfile-sha256` to the SHA-256 of the whole file. A changed file then
fails until someone updates the digest.

`working-directory` defaults to the checkout and sets the Docker context.
The generated Dockerfile goes to Buildx on stdin with the context's
`.dockerignore`. Dockerfile-specific ignore files are unsupported. The
action loads the image locally, verifies its platform and never pushes an
image. Keep application smoke checks in the workflow, including on hits.

## Start a fresh ARM64 builder

In a **disposable, self-hosted Linux ARM64 VM** with the default local
Docker daemon, use the optional setup action before Buildx. It runs the
pinned binfmt installer with Docker privileges to register amd64 execution
inside the VM. It pulls the pinned BuildKit image concurrently, falling
back from the mirror to Docker Hub with the same digest. Both operations
must succeed. Use this only on a dedicated one-job guest. It changes kernel
binfmt registration and does not undo it on a persistent host.

```yaml
- uses: looskis/runski/accelerators/image/setup@REVIEWED_COMMIT_SHA
  id: prepare
- uses: docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f # v3.12.0
  with:
    driver-opts: image=${{ steps.prepare.outputs.image }}
    buildkitd-config-inline: |
      [registry."docker.io"]
        mirrors = ["mirror.gcr.io"]
```

To build with the Docker daemon itself, set `buildkit: 'false'` and leave
out `setup-buildx-action`. The setup then only registers amd64 execution,
and skips that too where Rosetta or an earlier installation provides it.

```yaml
- uses: looskis/runski/accelerators/image/setup@REVIEWED_COMMIT_SHA
  with:
    buildkit: 'false'
```

The generated Rust stage also installs the GNU cross tools and Rust target
in parallel on ARM64. It waits for both and checks the native compiler and
target tools before Cargo runs. This does not require a populated layer cache.

## Share the guest with Rust lint

On a large disposable worker, add these inputs to the image action to run
the [reviewed lint schedule](../lint/README.md) concurrently with Buildx.
Both paths start in `working-directory`. Use a checkout with
`persist-credentials: false`, install the pinned host toolchain with Clippy
and rustdoc, and restore the normal lint cache before this step. Exclude
the host `target/` directory from the Docker context and check that neither
build modifies the other's source inputs.

```yaml
parallel-lint: 'true'
lint-script: scripts/check.sh
lint-script-sha256: REVIEWED_SCRIPT_SHA256
lint-policy: scripts/check-policy.py
lint-policy-sha256: REVIEWED_POLICY_SHA256
lint-crate: example
lint-jobs: '6'
```

The script must contain the supported `rust_lint` function. Changed pins
fail the check. Route unreviewed recipes to the original independent
workflow commands. Budget for both Clippy profiles and the image build.
The defaults allow 6 jobs per Clippy profile alongside 12 image build jobs.

The action waits for both processes and fails if either fails. The
`lint-passed` output records the lint result alone. It is true only when
lint was requested and passed. A combined gate must also require the
image job to succeed, including all subsequent smoke checks. With
`parallel-lint` omitted, the action only builds the image.

The lint subprocess receives selected toolchain and Cargo settings.
GitHub credentials, cache runtime values and Docker settings are excluded
from its environment. Both processes still share a VM and user account.
Only combine workloads from the same trust boundary.

## Layers on a warm disk

`cache: local` keeps the planner and the dependency stage, so a builder that
survives between jobs compiles only the application after a source change.
Use it in a pool with a [warm disk](../../docs/STUDIO.md#keep-caches-between-jobs),
which stores the layers of the Docker daemon's own builder. On an empty
disk the default `cache: 'off'` is faster: it compiles everything in one
step and needs no cargo-chef.

## Persistent layer caching

By default `cache: 'off'` uses a single direct native build and only the
builder's own cache. GitHub.com private repositories can opt into the
[GitHub Actions v2 cache backend](https://docs.docker.com/build/cache/backends/gha/).
Use a current Buildx with a cache-capable builder such as `docker-container`.
Add these inputs to the action's `with` block.

```yaml
cache: ${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && 'read-write' || 'read-only' }}
cache-scope: service-ci
cache-mode: max
```

* `read-write` permits import and export for pushes and manual dispatches
  on branch refs. `read-only` only imports. Same-repository PRs always use
  at most read-only mode. Fork PRs, public repositories, tags and other
  events get the default direct build.
* Set a stable lowercase `cache-scope` per workload, using letters, digits,
  dots, underscores or hyphens. The generated key includes the native
  host architecture, output platform, cache mode, target and Dockerfile
  digest. GitHub additionally applies its branch access rules. A scope only
  namespaces the data. Keep credentials and other
  sensitive inputs out of the build context and all layers.
* `max` exports intermediate layers, including the pinned cargo-chef cook
  layer. Both cook and build target the same explicit amd64 triple with
  the same release selectors. A source change can regenerate an identical
  recipe and reuse the dependency layer. Budget for the initial cargo-chef
  install, cache upload and storage, shared with other repository caches.
* `min` uses the direct native build and exports only final image layers.
  This trades reuse across source edits for a smaller footprint. Use the
  same mode and scope when seeding and reading.
* `cold: 'true'` forces `--pull --no-cache` and skips remote reads. Pair
  it with `read-write` to seed an empty namespace. Then run `read-only`
  with `cold: 'false'` on the same branch and a fresh builder. Inspect
  BuildKit's cache import and `CACHED` lines, then compare all smoke checks.
  Include import and export time in elapsed results.

The Node entrypoint passes GitHub's short-lived cache runtime values through
the environment only to the Buildx invocation. No repository administration
token, persistent host mount or extra cache credential is needed.

Run offline tests with `python3 -B -m unittest discover -s accelerators/image`.
The entrypoint test uses Node and a fake Docker executable.
