"""Build complementary nextest archives and read an independent full-suite listing."""

import argparse
import json
from pathlib import Path
import re
import subprocess


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _target_name(name):
    # Cargo treats globs in --test arguments as selectors even without a shell.
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name):
        raise ValueError("Expected an exact integration test target name")
    return name


def _integration_tests():
    # --no-deps limits packages to workspace members.
    raw = subprocess.check_output(["cargo", "metadata", "--format-version", "1", "--locked", "--no-deps"],
                                  stdin=subprocess.DEVNULL)
    names = set()
    try:
        for package in json.loads(raw, object_pairs_hook=_unique)["packages"]:
            for target in package["targets"]:
                if type(target["test"]) is not bool:
                    raise ValueError("Expected a Cargo test flag")
                if not target["test"]:
                    continue
                if target["kind"] == ["test"]:
                    name = _target_name(target["name"])
                    if name in names:
                        raise ValueError(f"Ambiguous workspace integration test: {name}")
                    names.add(name)
                elif target["kind"] not in (["lib"], ["bin"]):
                    raise ValueError("Staged archives support library, binary and integration tests only")
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid Cargo workspace metadata") from exc
    return names


def archive(phase, targets, archive_path, *, fast=False):
    """Select early tests by Cargo target name, leaving all unit tests for remaining."""
    if phase not in ("early", "remaining"):
        raise ValueError("Expected early or remaining")
    if not isinstance(targets, (list, tuple)) or not targets:
        raise ValueError("Specify at least one early integration test")
    early = {_target_name(name) for name in targets}
    if len(early) != len(targets):
        raise ValueError("Duplicate early integration test")
    path = str(Path(archive_path))
    if path.startswith("-") or not path.isprintable() or not path.endswith(".tar.zst"):
        raise ValueError("Expected a .tar.zst archive path")
    available = _integration_tests()
    if not early <= available:
        raise ValueError("Unknown integration tests: " + ", ".join(sorted(early - available)))
    # A job-local archive is never uploaded. Prefer packing speed when
    # requested and keep the compact default for transported archives.
    compression = ["--zstd-level=-3"] if fast else ["--zstd-level", "1", "--zstd-long"]
    args = ["cargo", "nextest", "archive", "--locked", "--workspace", *compression, "--archive-file", path]
    if phase == "remaining":
        args += ["--lib", "--bins"]
    for name in sorted(early if phase == "early" else available - early):
        args += ["--test", name]
    subprocess.run(args, stdin=subprocess.DEVNULL, check=True)


def inventory(path):
    """Return selected binary/test IDs from an unpartitioned nextest JSON listing."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular nextest listing")
    selected, binaries = set(), set()
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream, object_pairs_hook=_unique)
        for suite in data["rust-suites"].values():
            binary = suite["binary-id"]
            if not isinstance(binary, str) or not binary.isprintable() or not re.fullmatch(r"\S+", binary):
                raise ValueError("Invalid nextest binary ID")
            if binary in binaries:
                raise ValueError("Duplicate nextest binary ID")
            binaries.add(binary)
            for name, case in suite["testcases"].items():
                if not name.strip() or not name.isprintable():
                    raise ValueError("Invalid nextest test name")
                match = case["filter-match"]
                if match["status"] == "matches":
                    selected.add(f"{binary} {name}")
                elif match["status"] != "mismatch" or match.get("reason") != "ignored":
                    raise ValueError("Unexpected nextest filter in the unpartitioned workspace")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid nextest listing") from exc
    if not selected:
        raise ValueError("No selected nextest tests")
    return selected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fast-archive", action="store_true", help="Use fast zstd for job-local archives")
    parser.add_argument("phase", choices=("early", "remaining"))
    parser.add_argument("archive", type=Path)
    parser.add_argument("targets", nargs="+")
    args = parser.parse_args()
    try:
        archive(args.phase, args.targets, args.archive, fast=args.fast_archive)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"staged: {error}\n")
