#!/usr/bin/env python3
"""Build an offline Rust image seed from reviewed lockfiles and a trusted Cargo home.

Requires Python 3.11+. Missing packages are fetched normally by future jobs.
"""
import argparse
import gzip
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import tempfile
import tomllib


DRIVER = Path(__file__).resolve().parents[1] / "accelerators/rust"
FILES = ("build.py", "collect.rs", "driver.rs", "merge.rs", "overlap.rs", "wrapper.rs")
SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
REGISTRY = "index.crates.io-1949cf8c6b5b557f"
CONFIG = {"dl": "https://static.crates.io/crates", "api": "https://crates.io"}


def check_path(path):
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f"Expected a path without symlinks or traversal: {path}")


def read(path):
    check_path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        return stream.read()


def locked(paths):
    packages = {}
    for path in paths:
        if not path.is_absolute():
            raise ValueError("Supply absolute lockfile paths")
        rows = tomllib.loads(read(path).decode("utf-8")).get("package")
        if not isinstance(rows, list):
            raise ValueError("Expected a Cargo.lock package list")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid Cargo.lock package")
            if row.get("source") != SOURCE:
                continue
            name, version, checksum = (row.get(k) for k in ("name", "version", "checksum"))
            if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name)
                    and isinstance(version, str) and re.fullmatch(
                        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
                    and isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum)):
                raise ValueError("Invalid public registry package or missing checksum")
            if packages.setdefault((name, version), checksum) != checksum:
                raise ValueError(f"Conflicting checksums for {name} {version}")
    return packages


def sparse_path(name):
    name = name.lower()
    if len(name) < 3:
        return f"{len(name)}/{name}"
    if len(name) == 3:
        return f"3/{name[0]}/{name}"
    return f"{name[:2]}/{name[2:4]}/{name}"


def add(archive, name, body):
    # Do not inherit the host's file modes, owner, absolute paths, or links.
    entry = tarfile.TarInfo(name)
    entry.size = len(body)
    entry.mode = 0o600
    archive.addfile(entry, io.BytesIO(body))


def populate(archive, packages, cargo_home):
    for filename in FILES:
        add(archive, "driver/" + filename, read(DRIVER / filename))
    index = "registry/index/" + REGISTRY
    add(archive, f"cargo/{index}/config.json", (json.dumps(CONFIG) + "\n").encode())
    count, included = 0, set()
    for (name, version), checksum in sorted(packages.items()):
        crate = f"registry/cache/{REGISTRY}/{name}-{version}.crate"
        metadata = f"{index}/.cache/{sparse_path(name)}"
        try:
            body = read(cargo_home / crate)
        except FileNotFoundError:
            body = None
        if body is not None and sha256(body).hexdigest() != checksum:
            raise ValueError(f"Checksum mismatch for {name} {version}")
        # Cargo resolves the whole lockfile before filtering platforms.
        # Even a crate built only on another OS can need its index entry.
        try:
            if metadata not in included:
                add(archive, "cargo/" + metadata, read(cargo_home / metadata))
                included.add(metadata)
        except FileNotFoundError:
            continue
        if body is None:
            continue
        add(archive, "cargo/" + crate, body)
        count += 1
    add(archive, "cargo/.runski-seed", f"{count}\n".encode())
    return count, len(included)


def bundle(out, locks, cargo_home):
    check_path(out)
    check_path(cargo_home)
    if out.exists():
        raise FileExistsError(f"Output already exists: {out}")
    packages = locked(locks)
    with tempfile.NamedTemporaryFile(dir=out.parent) as stream:
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, compresslevel=1, mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w|") as archive:
                count, indexes = populate(archive, packages, cargo_home)
        stream.flush()
        os.link(stream.name, out)
    print(f"locked={len(packages)} archived={count} indexes={indexes} missing={len(packages) - count}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True, action="append")
    parser.add_argument("--cargo-home", type=Path, default=Path.home() / ".cargo")
    args = parser.parse_args()
    try:
        bundle(args.out, args.lock, args.cargo_home)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
