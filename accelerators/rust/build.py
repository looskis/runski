#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Build a CPU-only Rust driver for native ARM64 Linux or macOS from local rustc-dev."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess as sp
import tempfile
import tomllib
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
INPUTS = ("build.py", "collect.rs", "driver.rs", "merge.rs", "overlap.rs", "wrapper.rs")
BINARIES = ("rustc-driver", "rustc-wrapper", "runski-cc")
MANIFEST = "manifest.json"


class Pin(NamedTuple):
    commit: str
    collector: str
    partitioning: str


PINS = {
    "1.95.0": Pin(
        "59807616e1fa2540724bfbac14d7976d7e4a3860",
        "e55eec973054a8d96c6180f515061da79c6c0abc67d858eba9221ce0bbe16660",
        "59ba5f752b43c97de0ae48c3833acf81f9c7c197c36d541859f4adc093f46538",
    ),
    "1.100.0": Pin(
        "0ef1bc386059596dada8fb65b50425aab2ea637a",
        "f45ab8aaf3f61d7384c7fd4fc39fd34831cae12e8483611af116930d36068de6",
        "f43831dbffae89be0e758f54e7608501cb3decaa26c5264aad998456152b0add",
    ),
}


def once(text, anchor, replacement):
    if text.count(anchor) != 1:
        raise ValueError(f"expected one occurrence of {anchor!r} in rustc-dev")
    return text.replace(anchor, replacement)


def collector(source):
    # Reuse the compiler's query, constant evaluation and recursion checks.
    start = source.index("fn collect_items_rec<'tcx>(")
    end = source.index("    // Only updating `usage_map`", start)
    expand = once(source[start:end], "fn collect_items_rec", "fn expand_once")
    expand = once(expand, "    state: &SharedState<'tcx>,\n", "")
    expand = once(expand, "\n) {\n", "\n) -> (MonoItems<'tcx>, MonoItems<'tcx>) {\n")
    expand += "    let _ = recursion_depth_reset;\n    (used_items, mentioned_items)\n}\n"
    source = once(source, "pub(crate) fn collect_crate_mono_items", "fn original_collect")
    return source + "\n" + expand + (HERE / "collect.rs").read_text()


def partitioning(source):
    entry = "fn collect_and_partition_mono_items("
    source = once(source, entry, "pub(crate) " + entry)
    # Preserve rustc's original ordering, diagnostics and spans for duplicates.
    sort = "    symbols.sort_by_key(|sym| sym.1);"
    source = once(source, sort, """
    let mut names = rustc_data_structures::fx::FxHashSet::default();
    names.reserve(symbols.len());
    if symbols.iter().all(|(_, name)| names.insert(name.name)) {
        return;
    }
""" + sort)
    loop = "    while codegen_units.len() > max_codegen_units {"
    source = once(source, loop, """
    let plan = batch_merges(codegen_units, &mut cgu_contents, max_codegen_units);
    let original: Vec<_> = if plan.is_empty() { vec![] } else {
        codegen_units.iter().map(|unit| unit.name()).collect()
    };
    let mut checked = 0;
""" + loop)
    remove = "        let mut cgu_src = codegen_units.swap_remove(max_overlap_i);"
    source = once(source, remove, """
        if !plan.is_empty() {
            let step = plan[checked];
            assert_eq!(original[step.src], codegen_units[max_overlap_i].name());
            assert_eq!(original[step.dst], cgu_dst.name());
            assert_eq!(step.overlap, max_overlap);
        }
""" + remove)
    compute = "        cgu_dst.compute_size_estimate();"
    source = once(source, compute, compute + """
        if !plan.is_empty() {
            assert_eq!(plan[checked].size, cgu_dst.size_estimate());
            checked += 1;
        }
""")
    after = "    // Having multiple CGUs can drastically speed up compilation."
    source = once(source, after, """
    assert_eq!(checked, plan.len());
    if checked > 0 {
        eprintln!("verified {checked} merges");
    }
""" + after)
    return source + "\n" + (HERE / "merge.rs").read_text()


def prepare(base, dest, pin):
    shutil.copytree(base / "src", dest)
    for name, expected, patch in (
        ("collector.rs", pin.collector, collector),
        ("partitioning.rs", pin.partitioning, partitioning),
    ):
        path = dest / name
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise ValueError(f"unrecognized rustc-dev {name}")
        path.write_text(patch(data.decode()))
    shutil.copyfile(HERE / "overlap.rs", dest / "overlap.rs")
    deps = list(tomllib.loads((base / "Cargo.toml").read_text())["dependencies"])
    deps += ["rustc_driver", "rustc_interface"]
    main = dest / "lib.rs"
    main.write_text(
        "#![feature(rustc_private)]\n" + main.read_text() + "\n"
        + "".join(f"extern crate {dep};\n" for dep in dict.fromkeys(deps))
        + (HERE / "driver.rs").read_text()
    )
    return main


def environment():
    remove = {"RUSTC_BOOTSTRAP", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"}
    return {
        key: value for key, value in os.environ.items()
        if key not in remove and not key.startswith(("RUNSKI_RUST_", "DYLD_"))
    } | {"RUSTUP_AUTO_INSTALL": "0"}


def toolchain(version, env):
    hosts = {"Darwin": "aarch64-apple-darwin", "Linux": "aarch64-unknown-linux-gnu"}
    host = hosts.get(platform.system())
    if not host or platform.machine() not in ("aarch64", "arm64"):
        raise ValueError("native ARM64 macOS or glibc Linux required")
    rustc = Path(sp.check_output(
        ["rustup", "which", "--toolchain", version, "rustc"], text=True, env=env
    ).strip()).resolve(strict=True)
    info = sp.check_output([rustc, "-vV"], text=True, env=env).splitlines()
    if not {f"host: {host}", f"release: {version}", f"commit-hash: {PINS[version].commit}"} <= set(info):
        raise ValueError(f"wrong rustc revision or host for {version} {host}")
    return rustc, host


def verify(rustc, driver, env):
    # Many modules force the merge pass. Compare a stock build with a checked
    # build (original merge loop) and with the actual optimized build.
    root = rustc.parent.parent
    tmp = driver.parent
    modules = [
        f"mod m{i} {{ #[inline(never)] pub fn value(n: u64) -> u64 {{ n + {i} }} }}"
        for i in range(64)
    ]
    expr = "+".join(f"m{i}::value(1)" for i in range(64))
    (tmp / "sample.rs").write_text("\n".join(modules) + '\nfn main(){println!("{}",' + expr + ');}\n')
    opts = ["--sysroot", root, "--edition=2024", "-Ccodegen-units=16", "sample.rs", "-o", "sample"]
    runtime = dict(env, RUNSKI_RUST_THREADS="1")
    for compiler, extra in [(rustc, {}), (driver, {"RUNSKI_RUST_VERIFY": "1"}), (driver, {})]:
        proc = sp.run([compiler, *opts], cwd=tmp, env=runtime | extra, capture_output=True, timeout=90)
        if proc.returncode or (extra and not all(s in proc.stderr for s in (b"collected items", b"merges"))):
            raise RuntimeError(f"driver verification failed: {proc.stderr.decode(errors='replace')[:3000]}")
        if sp.check_output([tmp / "sample"], cwd=tmp, env=env, timeout=10).strip() != b"2080":
            raise RuntimeError("unexpected output from sample program")
    (tmp / "bad.rs").write_text('#![feature(rustc_private)]\nfn main(){let n: u64 = "oops";}')
    for compiler in (rustc, driver):
        result = sp.run([compiler, "--sysroot", root, "bad.rs"], env=runtime, cwd=tmp,
                        capture_output=True, timeout=30)
        if result.returncode != 1 or not all(e in result.stderr for e in (b"E0554", b"E0308")):
            raise RuntimeError("stable feature gate or type error diagnostic missing")


def image_dir(version):
    return Path.home() / ".local/share/runski/rust" / version


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def manifest(version, rustc, host, base, binaries):
    # Do not include the action checkout path. The operator stages the
    # reviewed sources in a different directory during image assembly.
    root = rustc.parent.parent
    compiler = [base / "Cargo.toml", *sorted((base / "src").rglob("*.rs"))]
    record = {
        "schema": 1, "version": version, "commit": PINS[version].commit,
        "host": host, "sysroot": str(root), "rustc": digest(rustc),
        "libraries": {p.name: digest(p) for p in (root / "lib").glob("librustc_driver-*")},
        "compiler": {str(path.relative_to(base)): digest(path) for path in compiler},
        "inputs": {name: digest(HERE / name) for name in INPUTS},
        "binaries": {name: digest(binaries / name) for name in BINARIES},
    }
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf8")


def reuse(image, dest, version, rustc, host, base):
    """Check a trusted image's local files, copying only into a fresh job directory."""
    try:
        if image.resolve(strict=True) != image or not image.is_dir():
            return False
        meta = image.stat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            return False
        for name in (*BINARIES, MANIFEST):
            path = image / name
            if path.is_symlink() or not path.is_file():
                return False
            meta = path.stat()
            if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
                return False
        for name in BINARIES:
            shutil.copyfile(image / name, dest / name)
            (dest / name).chmod(0o700)
        # Verify the copies that will run. Never link a job's writable
        # files back to the prepared driver or execute a path in the image.
        expected = manifest(version, rustc, host, base, dest)
        with (image / MANIFEST).open("rb") as stream:
            return stream.read(len(expected) + 1) == expected
    except (OSError, RuntimeError):
        return False


def build(version, out, *, prebuilt=False, prepare_image=False):
    if not out.is_absolute():
        raise ValueError("--out must be an absolute directory")
    env = environment()
    rustc, host = toolchain(version, env)
    root = rustc.parent.parent
    base = root / "lib/rustlib/rustc-src/rust/compiler/rustc_monomorphize"
    if not base.is_dir():
        raise ValueError(f"install rustup component add --toolchain {version} rustc-dev")
    image = image_dir(version) if prebuilt else None
    if image and out.resolve().is_relative_to(image):
        raise ValueError("use a job output directory separate from the prepared driver")
    out.mkdir(mode=0o700, parents=True, exist_ok=not prepare_image)
    if image:
        with tempfile.TemporaryDirectory(dir=out, prefix=".reuse-") as tmp:
            tmp = Path(tmp)
            if reuse(image, tmp, version, rustc, host, base):
                for name in BINARIES:
                    (tmp / name).replace(out / name)
                print(f"Reused verified Runski Rust driver {version} ({host})", flush=True)
                return
        print("Prepared driver unavailable or changed. Building from source.", flush=True)
    with tempfile.TemporaryDirectory(dir=out, prefix=".build-") as tmp:
        tmp = Path(tmp)
        main = prepare(base, tmp / "src", PINS[version])
        driver = tmp / "rustc-driver"
        args = [
            rustc, main, "--edition=2024", "--crate-name=runski_driver", "--crate-type=bin",
            "-O", "-Cprefer-dynamic", "-Ccodegen-units=4", "-Cdebuginfo=0", "-Adead_code",
            "-L", f"native={root / 'lib'}", "-o", driver,
        ]
        if host == "aarch64-apple-darwin":
            # Keep rustc's prefixed allocator and malloc zone alive through dead stripping.
            args += ["-Clink-arg=-Wl,-u,__rjem_malloc", "-Clink-arg=-Wl,-u,__rjem_je_zone_register"]
        for lib in [root / "lib", root / "lib/rustlib" / host / "lib"]:
            args += ["-Clink-arg=-Wl,-rpath", f"-Clink-arg={lib}"]
        if version == "1.100.0":
            args += ["--cfg", "rust100"]
        print(f"Building Runski Rust driver {version} ({host})", flush=True)
        sp.run(args, check=True, env=dict(env, RUSTC_BOOTSTRAP="1"))
        wrapper = tmp / "rustc-wrapper"
        sp.run([rustc, HERE / "wrapper.rs", "--edition=2024", "-O", "-o", wrapper],
               check=True, env=dict(env, RUNSKI_BUILT_SYSROOT=str(root), RUNSKI_BUILT_HOST=host))
        os.link(wrapper, tmp / "runski-cc")
        verify(rustc, driver, env)
        for name in BINARIES:
            (tmp / name).chmod(0o700)
            (tmp / name).replace(out / name)
        if prepare_image:
            (out / MANIFEST).write_bytes(manifest(version, rustc, host, base, out))
            (out / MANIFEST).chmod(0o600)
        print(f"Verified {version} and installed in {out}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, choices=PINS)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--out", type=Path)
    destination.add_argument("--prepare-image", action="store_true",
                             help="Build and verify a driver in a clean, trusted base image")
    parser.add_argument("--prebuilt", action="store_true",
                        help="Reuse an exact image match, falling back to the source build")
    args = parser.parse_args()
    if args.prepare_image and args.prebuilt:
        parser.error("--prepare-image always builds from source")
    try:
        build(args.version, image_dir(args.version) if args.prepare_image else args.out,
              prebuilt=args.prebuilt, prepare_image=args.prepare_image)
    except (ValueError, RuntimeError, OSError, sp.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
