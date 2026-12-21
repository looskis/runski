#!/usr/bin/env python3
"""Prepare an offline mirror for Yarn Classic from reviewed public lock entries.

Only fetch public tarballs. No Yarn, npm, lifecycle scripts, redirects or
registry credentials. A missing tarball is fetched normally by each job.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile


PUBLIC = re.compile(
    r'^  resolved "https://registry\.(?:npmjs\.org|yarnpkg\.com)/'
    r'((?:(@[a-zA-Z0-9_.-]+)/)?[a-zA-Z0-9_.-]+/-/([a-zA-Z0-9_+.-]+\.tgz))'
    r'(?:#[a-f0-9]{40})?"\r?\n  integrity sha512-([a-zA-Z0-9+/]{86}==)\r?$', re.M)
LIMIT = 256 * 1024 * 1024


def packages(locks):
    selected = {}
    for lock in locks:
        for path, scope, basename, encoded in PUBLIC.findall(lock.read_text()):
            if any(part in (".", "..") for part in path.split("/")):
                raise ValueError("Invalid public registry path")
            # Match Yarn Classic's scoped tarball convention.
            name = f"{scope}-{basename}" if scope else basename
            digest = base64.b64decode(encoded, validate=True)
            if selected.setdefault(name, (path, digest)) != (path, digest):
                raise ValueError(f"Ambiguous mirror filename: {name}")
    if not selected:
        raise ValueError("No supported public tarballs with SHA-512 integrity")
    return selected


def download(folder, item):
    name, (path, digest) = item
    dest = folder / name
    # Use one fixed registry regardless of the host spelling in yarn.lock.
    subprocess.run(["curl", "-q", "--fail", "--silent", "--show-error", "--retry", "2",
                    "--max-time", "120", "--max-filesize", str(LIMIT), "--proto", "=https",
                    "--output", dest, "https://registry.npmjs.org/" + path],
                   check=True, timeout=390, stdin=subprocess.DEVNULL)
    if dest.stat().st_size > LIMIT or hashlib.sha512(dest.read_bytes()).digest() != digest:
        raise ValueError(f"Integrity mismatch: {name}")
    return dest


def build(locks, output, workers):
    selected = packages(locks)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp)
        bundle = folder / "mirror.tar"
        with tarfile.open(bundle, "w") as tar, ThreadPoolExecutor(workers) as pool:
            for f in pool.map(lambda item: download(folder, item), sorted(selected.items())):
                info = tarfile.TarInfo(f.name)
                info.mode = 0o600
                info.size = f.stat().st_size
                with f.open("rb") as stream:
                    tar.addfile(info, stream)
                f.unlink()
        os.link(bundle, output)
    print(f"Included {len(selected)} verified public tarballs")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, action="append", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 33), default=8)
    options = parser.parse_args()
    if os.path.lexists(options.out):
        parser.error("Output already exists")
    build(options.lock, options.out, options.workers)
