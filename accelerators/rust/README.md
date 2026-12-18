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
