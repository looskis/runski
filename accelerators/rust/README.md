# ARM64 Rust test acceleration

The composite action in this directory builds a local compiler driver and
configures subsequent Cargo test steps. Select the package that dominates
compile time. The driver parallelizes the Rust frontend, batches independent
monomorphization queries, tracks overlapping inlined items when merging
codegen units, and checks symbol names with a hash set. Rustc still handles
duplicate diagnostics, constant evaluation, type checking and code generation.

## Requirements

Use native ARM64 macOS with Command Line Tools or ARM64 glibc Linux with
a C toolchain and Clang at `/usr/bin/clang`. Install Python 3.11+ and rustup.
The action provisions Rust 1.95.0 or 1.100.0 and its matching `rustc-dev`.
The driver loads compiler libraries at their installed paths. Rebuild on
each host or after relocating a toolchain. Keep its output private to the job.

## Local use

From this directory, install the toolchain once and build the driver locally.

```sh
version=1.100.0
rustup toolchain install "$version" --profile minimal --component rustc-dev
out="$(mktemp -d)"
python3 -I -B build.py --version "$version" --out "$out"
```

In the application workspace, run the following in the same shell. Replace
`sample-lib` with the Cargo package and choose a thread count from one to
the number of available CPUs.

```sh
RUSTUP_TOOLCHAIN="$version" RUSTC_WRAPPER="$out/rustc-wrapper" \
  RUNSKI_RUST_PACKAGE=sample-lib RUNSKI_RUST_THREADS=4 \
  RUNSKI_RUST_LLD=1 RUNSKI_RUST_TRACE=1 \
  CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 \
  cargo test --locked
```

- The driver applies to non-incremental native debug/test compilations
  that emit linked output and match both package and crate. The crate name
  defaults to the package name with hyphens changed to underscores. Set
  `RUNSKI_RUST_CRATE` for an explicitly named target.
- `RUNSKI_RUST_LLD=1` requests LLD for eligible native debug/test links
  including dependencies. The wrapper respects explicit linker options.
  macOS uses Rust's bundled `ld64.lld`. Linux uses `/usr/bin/ld.lld` when
  installed, otherwise Rust's bundled linker. Set `RUNSKI_RUST_LLD_PATH`
  to an absolute path to override that selection. Linux limits LLD to two
  threads per link.
- Release and custom profiles, probes, cross builds, explicit sysroots and
  compiler wrappers such as Clippy pass through. The action also configures
  Cargo-wide jobs and incremental settings. Scope it to a test job. Use
  a separate target directory when comparing different driver settings,
  since Cargo may reuse previously compiled artifacts.
- `RUNSKI_RUST_TRACE=1` prints which package selected the driver.
  `RUNSKI_RUST_VERIFY=1` additionally checks collected items and use edges
  against the original traversal, then checks the merge plan against
  rustc's original loop. This slower mode is for validation.

### Large integration test crates

Set `test-crates` to space-separated rustc crate names in the selected
package, for example `test-crates: 'api_suite storage_suite'`. These extra
names use the same driver only on native debug invocations with `--test`.
The main crate still uses `threads`. Set `test-threads` to the frontend limit
for each extra test crate (default 4). Multiple crates can compile at once.
Measure the longest build and the whole job as well as the individual crates.
Leave `test-crates` empty to keep just the original crate selection.

## Optional driver in a disposable image

To move compiler setup out of individual CI jobs, run the following once
from the reviewed action directory while assembling a clean base image.
Use the same guest account and installed toolchain path as the eventual
runner. The version directory must be new.

```sh
version=1.95.0
rustup toolchain install "$version" --profile minimal --component rustc-dev,rustfmt,clippy --no-self-update
python3 -IB build.py --version "$version" --prepare-image
```

This builds the driver, runs the regular output and diagnostic checks, and
writes the binaries and manifest under
`$HOME/.local/share/runski/rust/$version`. Enable `prebuilt: 'true'` on the
Rust action in a disposable clone. The default is `'false'`. This setting is
independent of the dependency cache.

The job checks the compiler version, host, revision, sysroot, compiler and
driver files, Rust sources, and builder inputs. On an exact match it uses
verified job-local copies of all three executables. A missing or mismatched
image triggers the regular source build with the same validation. To check
the hit path in a fresh clone, look for `Reused verified Runski Rust driver`
after running the following with the same version.

```sh
python3 -IB build.py --version "$version" --prebuilt --out "$(mktemp -d)"
```

The manifest detects changes relative to the prepared image. Image provenance
depends on the trusted build and storage process. Keep the stopped base private
and clone it for each job. Never seed it from a used runner or accept a
manifest and binaries from a project checkout or cache restore.

## Optional Cargo registry in a disposable image

Use `registry-seed: 'true'` with a
[prepared guest](../../docs/PREPARED-MAC.md) to reuse the public crates.io
index and crate archives. It can be enabled independently of the driver.

```yaml
- uses: looskis/runski/accelerators/rust@REVIEWED_SHA
  with:
    package: sample-lib
    toolchain: '1.95.0'
    prebuilt: 'true'
    registry-seed: 'true'
```

Each clone uses its own copy at `$HOME/.local/share/runski/cargo-seed`.
Cargo can download missing crates normally. If the seed is unavailable,
the action keeps the normal Cargo home. The default is `'false'`. Enabling
`optimize-test-deps` or the persistent dependency cache keeps a separate
job-local Cargo home. The setup step copies only the prepared registry
into that home before cache restore. Cargo configuration and credentials
are never taken from the seed. Benchmark this separately from a warm
target cache, since copying an unpacked source tree can add overhead.

## Local dependency cache

For a dedicated disposable Linux ARM64 pool, set `cache: local` and
optionally `cache-scope` (default `tests`). Use a clean checkout and the
[operator preparation procedure](../../docs/LINUX.md#optional-local-test-dependencies).
The local mode uses the same private-repository eligibility rules as the
remote cache. It checks the repository and the exact dependency key,
then moves a private copy of the prepared debug artifacts into the
checkout. A missing or outdated key leaves compilation to Cargo. A
malformed matching directory fails the step. The setup reports a hit
through `cache-hit` and leaves the remote `cache-key` empty. Omit the
remote save step. The other modes never consume a local target.

## Persistent dependency cache

This is opt-in for test jobs in private repositories. Use an isolated
self-hosted ARM64 guest with a fresh checkout at its normal workspace path.
Replace `REVIEWED_SHA` below with the same full Runski commit for both actions.

```yaml
- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0
  with:
    persist-credentials: false
- id: compiler
  uses: looskis/runski/accelerators/rust@REVIEWED_SHA
  with:
    package: sample-lib
    toolchain: '1.100.0'
    cache: read-write
    cache-scope: workspace-tests
- run: cargo test --workspace --locked
- uses: looskis/runski/accelerators/rust/save@REVIEWED_SHA
```

The default `cache: off` keeps the original per-job setup. In `read-only`
mode, a miss proceeds with a full build. In `read-write` mode the final
action publishes a cache on a successful branch push or manual branch run
after a miss. Internal pull requests can restore. Fork and Dependabot runs
skip this cache. Only enable writing on trusted branches and review your
repository's [GitHub Actions cache access rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching).
The setup action exports `cache-key` and `cache-hit` as step outputs.

The save step runs `cargo clean --workspace --frozen` **after** checks and
artifact exports. It removes workspace output including test binaries.
Do not put another Cargo build after this step. It saves the remaining
`target/debug` dependencies and the public crates.io index and compressed
crate downloads in the private job's Cargo home. Keep secrets out of
compiled dependencies and build-script output. The action excludes the
rest of Cargo home, including credentials, Git checkouts, the Rust
toolchain, the tuned driver and test results.

Each guest installs and verifies its own driver. Deterministic paths let
Cargo reuse dependency fingerprints. Cache keys include the scope, compiler
revision, platform tools, workspace and Cargo paths, driver sources,
selected options, workspace manifests, lockfile and project Cargo config.
Application source changes reuse dependencies and compile fresh workspace
targets. The cache requires a committed lockfile, standard Cargo target and
build directories, and all path dependencies in the workspace. Use a new
scope when changing build inputs outside this key, including custom native
SDKs and build-script environment settings. No broad restore keys are used.
A stable key avoids repeated uploads on successful hits.

To reproduce the offline cache test, run `python3 -I -B test_cache.py`
from this directory under each supported Rust toolchain. The fixture
changes the application source and test inventory between builds and
requires both fresh dependency reuse and execution of the new test.

## Validation

The builder uses local toolchain files. It checks the native host, release,
compiler commit and SHA-256 digests of both modified rustc source files.
It applies the changes to a temporary copy and sets `RUSTC_BOOTSTRAP` only
when compiling the driver. Before replacing the output binaries it exercises
the stock, verification and optimized paths on generated Rust code and checks
stable feature gates and type diagnostics. The driver is experimental.
These checks cover the sample, so keep the application's regular test suite.

Run the offline tests with each installed toolchain. These use stock rustc as
a stand-in to test Cargo routing and linking, plus an independent merge model.
The tests do not require `rustc-dev`.

```sh
RUSTUP_TOOLCHAIN=1.95.0 python3 -B test_build.py
RUSTUP_TOOLCHAIN=1.100.0 python3 -B test_build.py
```

## Licensing

The driver, wrapper, builder and related Rust patches and tests are available
under the [MIT license](LICENSE-MIT) or [Apache License 2.0](LICENSE-APACHE).
The build modifies a temporary local copy of
[`rustc_monomorphize`](https://github.com/rust-lang/rust/tree/1.95.0/compiler/rustc_monomorphize).
Rust Project contributors retain their copyrights. Original source notices
and the toolchain's third-party licenses continue to apply.
