# SPDX-License-Identifier: MIT OR Apache-2.0
"""Exact dependency keys and post-test pruning for disposable ARM workers."""
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tomllib


HERE = Path(__file__).resolve().parent


def require(test, message):
    if not test:
        raise ValueError(message)


def tracked_inputs(root, manifests):
    files = {root / "Cargo.lock", root / "Cargo.toml", *manifests}
    for folder in {p.parent for p in files}:
        for name in (".cargo/config", ".cargo/config.toml", "rust-toolchain", "rust-toolchain.toml"):
            candidate = folder / name
            if candidate.exists():
                files.add(candidate)
    result = {}
    for path in sorted(files):
        require(path.resolve().is_relative_to(root), "Dependency cache requires a self-contained workspace")
        result[str(path.relative_to(root))] = sha256(path.read_bytes()).hexdigest()
    return result


def cache_key(scope, root, cargo, environment):
    require(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", scope), "Invalid cache scope")
    require(root == Path(environment["GITHUB_WORKSPACE"]).resolve(), "Run at the checkout root")
    require(not os.path.lexists(root / "target"), "Dependency cache requires a fresh target directory")
    require(not environment.get("CARGO_TARGET_DIR") and not environment.get("CARGO_BUILD_BUILD_DIR"),
            "Dependency cache requires Cargo's default target and build paths")
    env = dict(environment, CARGO_HOME=str(cargo), RUSTUP_TOOLCHAIN=environment["DRIVER_VERSION"])

    def output(*args):
        return subprocess.check_output(args, env=env, cwd=root, text=True, timeout=30).strip()

    metadata = json.loads(output("cargo", "metadata", "--format-version", "1", "--no-deps", "--frozen"))
    target = root / "target"
    require(Path(metadata["workspace_root"]) == root and Path(metadata["target_directory"]) == target
            and Path(metadata.get("build_directory", target)) == target,
            "Dependency cache requires a workspace with standard Cargo paths")
    members = {(p["name"], p["version"]) for p in metadata["packages"]}
    lock = tomllib.loads((root / "Cargo.lock").read_text())
    require(all("source" in p or (p["name"], p["version"]) in members for p in lock["package"]),
            "Move external path dependencies into the workspace before enabling the cache")
    inputs = tracked_inputs(root, [Path(p["manifest_path"]) for p in metadata["packages"]])
    driver = {p.name: sha256(p.read_bytes()).hexdigest()
              for p in [HERE / "setup.sh", HERE / "build.py", HERE / "cache.py", HERE / "test-deps.toml",
                        *(f for f in HERE.glob("*.rs") if not f.name.startswith("test_"))]}
    settings = {k: v for k, v in env.items() if k.startswith(("DRIVER_", "CARGO_PROFILE_", "CARGO_TARGET_",
                "CARGO_BUILD_", "RUNSKI_RUST_")) and not k.startswith("DRIVER_CACHE")
                or k in {"RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "CFLAGS", "CXXFLAGS", "CC", "CXX",
                         "AR", "LDFLAGS", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET"}}
    system = (output("/usr/bin/dpkg-query", "-W") if platform.system() == "Linux"
              else [platform.mac_ver()[0], output("xcrun", "--sdk", "macosx", "--show-sdk-version")])
    data = [str(root), str(cargo), inputs, driver, settings, system, output("rustc", "-vV"),
            output("rustc", "--print", "sysroot"), output("cargo", "-V"), output("/usr/bin/clang", "--version")]
    digest = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return f"runski-rust-v1-{scope}-{environment['DRIVER_VERSION']}-{digest}"


def prune(root, environment):
    target = root / "target"
    require(root == Path(environment["GITHUB_WORKSPACE"]).resolve()
            and target.resolve() == target and (target / "debug").resolve() == target / "debug"
            and (target / "debug").is_dir(), "Expected a job-local debug target")
    # Cargo knows the version-specific artifact layout. This removes workspace
    # bins, tests, build scripts, example targets and fingerprints, leaving deps.
    subprocess.run(["cargo", "clean", "--workspace", "--frozen", "--target-dir", str(target)],
                   cwd=root, env=environment, check=True)
    subprocess.run(["du", "-sh", str(target / "debug")], check=False)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["prune"]:
            prune(Path.cwd(), os.environ)
        elif len(sys.argv) == 3 and sys.argv[1] == "key":
            print(cache_key(os.environ["DRIVER_CACHE_SCOPE"], Path.cwd(), Path(sys.argv[2]), os.environ))
        else:
            sys.exit("Expected key <cargo-home> or prune")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Dependency cache failed: {error}")
