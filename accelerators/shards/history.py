"""Measure every passing nextest case and generate scheduling hints only."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile

ANSI = re.compile(r"\x1b\[[0-9;]*m")
PASS = re.compile(r"PASS\s+\[\s*(\d{1,6})\.(\d{3})s\]\s+\(\s*(\d+)/(\d+)\)\s+(\S+ .+)")
SUMMARY = re.compile(r"Summary\s+\[.*?\]\s+(\d+) tests? run:\s+(\d+) passed\b.*")
MAX_BYTES = 16 * 1024 * 1024
MAX_CASES = 100000
MAX_MS = 24 * 3600 * 1000


def require(condition):
    if not condition:
        raise ValueError("Incomplete or invalid nextest inventory")


def unique(items):
    result = dict(items)
    require(len(result) == len(items))
    return result


def signature(names):
    body = "".join(name + "\n" for name in sorted(names))
    return {"count": len(names), "sha256": sha256(body.encode()).hexdigest()}


class Slice:
    """Each output stream has exactly one reader thread."""
    def __init__(self):
        self.results = {}
        self.ordinals = set()
        self.totals = set()
        self.summary = None
        self.invalid = False

    def observe(self, line):
        line = ANSI.sub("", line).strip()
        match = PASS.fullmatch(line)
        if match:
            seconds, fraction, ordinal, total, name = match.groups()
            if (self.summary or name in self.results or len(self.results) >= MAX_CASES
                    or len(ordinal) > 6 or len(total) > 6 or len(name) > 1024):
                self.invalid = True
                return
            self.results[name] = int(seconds) * 1000 + int(fraction)
            self.ordinals.add(int(ordinal))
            self.totals.add(int(total))
        else:
            match = SUMMARY.fullmatch(line)
            if match:
                if self.summary or max(map(len, match.groups())) > 6:
                    self.invalid = True
                    return
                self.summary = tuple(map(int, match.groups()))

    def finish(self):
        size = len(self.results)
        require(not self.invalid and size and self.summary == (size, size)
                and self.totals == {size} and self.ordinals == set(range(1, size + 1)))
        return self.results


def inventory(slices, n):
    require(isinstance(slices, list) and len(slices) == n)
    seen = set()
    for group in slices:
        require(isinstance(group, dict) and group and len(group) + len(seen) <= MAX_CASES)
        for name, ms in group.items():
            require(isinstance(name, str) and 0 < len(name) <= 1024 and name.isprintable()
                    and " " in name and name not in seen and type(ms) is int and 0 <= ms <= MAX_MS)
            seen.add(name)
    return signature(seen)


def load(path, n):
    """Missing or malformed scheduling data is a cache miss."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        require(len(data) <= MAX_BYTES)
        record = json.loads(data, object_pairs_hook=unique)
        require(isinstance(record, dict) and set(record) == {"v", "inventory", "slices"}
                and type(record["v"]) is int and record["v"] == 1
                and inventory(record["slices"], n) == record["inventory"])
        return record["slices"]
    except (ValueError, RecursionError, OSError):
        return None


def save(path, slices):
    record = dict(v=1, inventory=inventory(slices, len(slices)), slices=slices)
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    require(len(raw) <= MAX_BYTES)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(raw)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def weights(slices):
    return [max(1, min(sum(group.values()), 2**31 - 1)) for group in slices]


def prioritize(bundle, slices, counts):
    """Add only exact test priorities, preserving existing tool overrides first."""
    path = bundle / "priorities.toml"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Expected a regular priorities file")
    # Keep the generated filter expressions small. Cache data never becomes
    # shell, a raw TOML directive or a nextest include/exclude expression.
    names = {}
    for group, workers in zip(slices, counts):
        ranked = sorted(group.items(), key=lambda item: (-item[1], item[0]))
        for full_name, ms in ranked[:min(workers * 3, 16)]:
            name = full_name.partition(" ")[2]
            if ms >= 5000 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:]{0,255}", name):
                names[name] = max(names.get(name, 0), ms)
    if not names:
        return 0
    # A PR may have already supplied priorities. Append lower tiers after them.
    with path.open("a", encoding="utf-8") as f:
        for name, ms in sorted(names.items(), key=lambda item: (-item[1], item[0])):
            level = min(79, 51 + ms // 1000)
            f.write(f"\n[[profile.ci.overrides]]\nfilter = 'test(={name})'\npriority = {level}\n")
    return len(names)


def import_log(path, n):
    """Ingest a saved, complete Runski log, including optional Actions timestamps."""
    require(1 <= n <= 64)
    parts = {str(i): Slice() for i in range(1, n + 1)}
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            match = re.match(r"^(?:\d{4}-\d\d-\d\dT\S+Z )?\[slice:(\d+)/(\d+)\] (.*)$", line)
            if match:
                require(match[1] in parts and match[2] == str(n))
                parts[match[1]].observe(match[3])
    slices = [part.finish() for part in parts.values()]
    inventory(slices, n)
    return slices


def archive_metadata(archive, temp):
    """Read only the two leading JSON entries. No file paths from the tar are used."""
    import subprocess
    import tarfile
    paths = {f"target/nextest/{x}-metadata.json": temp / (x + ".json") for x in ("cargo", "binaries")}
    with subprocess.Popen(["zstd", "-qdc", "--", archive], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            with tarfile.open(mode="r|", fileobj=child.stdout) as tar:
                for _ in range(2):
                    entry = tar.next()
                    require(entry and entry.isfile() and entry.name in paths
                            and 0 < entry.size <= MAX_BYTES * 4)
                    paths.pop(entry.name).write_bytes(tar.extractfile(entry).read())
        finally:
            if child.poll() is None:
                child.kill()
    require(not paths)


def members(temp, index, n):
    import subprocess
    args = ["cargo-nextest", "nextest", "list", "--message-format", "json", "--profile", "ci",
            "--partition", f"slice:{index}/{n}", "--cargo-metadata", temp / "cargo.json",
            "--binaries-metadata", temp / "binaries.json"]
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True, timeout=20)
    listed = json.loads(result.stdout, object_pairs_hook=unique)
    selected, available = set(), set()
    for suite in listed["rust-suites"].values():
        for case, data in suite["testcases"].items():
            name = suite["binary-id"] + " " + case
            match = data["filter-match"]
            require(match["status"] in ("matches", "mismatch"))
            if match["status"] == "matches":
                selected.add(name)
                available.add(name)
            elif match["reason"] == "partition":
                available.add(name)
    require(selected and len(available) <= MAX_CASES)
    return selected, available


def remap(archive, previous, workspace=None):
    """Ask nextest about slice membership. Never change which tests it runs."""
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    import tarfile

    durations = {k: v for group in previous for k, v in group.items()}
    n = len(previous)
    try:
        with tempfile.TemporaryDirectory(prefix="runski-members-") as tmp:
            temp = Path(tmp)
            archive_metadata(archive, temp)
            first, current = members(temp, 1, n)
            if current == durations.keys() and first == previous[0].keys():
                return previous, "unchanged"
            # Targets can move between stages. Recover their timings by
            # exact name only after nextest has identified this stage's tests.
            if workspace:
                durations = {k: v for group in workspace for k, v in group.items()}
            known = durations.keys() & current
            if len(known) * 2 < len(current):
                return None, "insufficient-overlap"
            with ThreadPoolExecutor(max_workers=3) as pool:
                rest = list(pool.map(lambda i: members(temp, i, n), range(2, n + 1)))
            require(all(available == current for _, available in rest))
            assignments = [first] + [group for group, _ in rest]
            require(sum(map(len, assignments)) == len(current) and set.union(*assignments) == current)
            estimate = max(1, sum(durations[name] for name in known) // len(known))
            return [{key: durations.get(key, estimate) for key in group} for group in assignments], "remapped"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError,
            tarfile.TarError, subprocess.SubprocessError):
        return None, "listing-unavailable"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--shards", type=int, required=True)
    args = parser.parse_args()
    try:
        groups = import_log(args.log, args.shards)
        save(args.history, groups)
        print(json.dumps(inventory(groups, args.shards)))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"history: {exc}\n")
