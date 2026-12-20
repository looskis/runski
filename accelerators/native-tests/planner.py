"""Schedule disjoint libtest shards using optional duration estimates in seconds."""

import heapq
import json
import math
from pathlib import Path


MAX_HISTORY_BYTES = 8 * 1024 * 1024
MAX_FILTER_BYTES = 64 * 1024
MAX_SECONDS = 24 * 60 * 60
SHARD_SECONDS = 20


def _object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate key in test history")
    return fields


def _duration(value):
    # Reject booleans, non-finite values and unbounded numeric inputs.
    return type(value) in (int, float) and 0 <= value <= MAX_SECONDS


def history_from_path(path):
    """Treat absent, stale-format or corrupt timing files as cache misses."""
    if not path:
        return {}
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open("rb") as stream:
            body = stream.read(MAX_HISTORY_BYTES + 1)
        if len(body) > MAX_HISTORY_BYTES:
            return {}
        record = json.loads(body.decode("utf8"), object_pairs_hook=_object)
        if not isinstance(record, dict) or record.keys() - {"targets", "cases"}:
            return {}
        for estimates in record.values():
            if not isinstance(estimates, dict) or len(estimates) > 100000:
                return {}
            for key, seconds in estimates.items():
                if not key or len(key) > 1024 or not key.isprintable() or not _duration(seconds):
                    return {}
        return record
    except (OSError, ValueError, RecursionError):
        return {}


def plan(target, selected, ignored, *, shards, history):
    """Return (active, ignored) sets in launch order. Run singletons unfiltered.

    Only the current libtest listing supplies case names. Timing keys may be
    missing or stale and never add or remove tests.
    """
    if type(shards) is not int or not 1 <= shards <= 256:
        raise ValueError("Expected 1 to 256 shards")
    selected, ignored = set(selected), set(ignored)
    if not selected.isdisjoint(ignored):
        raise ValueError("Overlapping selected and ignored cases")
    whole = [(selected, ignored)]
    if shards == 1 or len(selected) < 2 or not history:
        return whole

    seconds = history.get("targets", {}).get(target, 0)
    cases = history.get("cases", {})
    known = {}
    for name in sorted(selected):
        duration = cases.get(f"{target}::{name}")
        if _duration(duration):
            known[name] = max(0.001, duration)
    measured = sum(known.values())
    # Wall time is preferable to summed case duration for threaded suites.
    wall = seconds if _duration(seconds) and seconds else measured
    count = min(shards, len(selected), math.ceil(wall / SHARD_SECONDS))
    if count < 2:
        return whole

    # Longest processing time first. A positive floor both handles clock
    # rounding and guarantees every created process receives an active test.
    unknown = max(0.001, (wall - measured) / max(1, len(selected) - len(known)))
    weights = {name: known.get(name, unknown) for name in selected}
    groups = [(set(), set()) for _ in range(count)]
    queue = [(0.0, i) for i in range(count)]
    for name in sorted(selected, key=lambda n: (-weights[n], n)):
        elapsed, i = queue[0]
        groups[i][0].add(name)
        heapq.heapreplace(queue, (elapsed + weights[name], i))
    for index, name in enumerate(sorted(ignored)):
        groups[index % count][1].add(name)

    # libtest accepts multiple exact filters. Keep space for the inherited
    # environment, fixed flags, argument pointers and the executable path.
    for active, skipped in groups:
        if any(name.startswith("-") for name in active | skipped):
            return whole
        if sum(len(name.encode("utf8")) + 9 for name in active | skipped) > MAX_FILTER_BYTES:
            return whole
    return [groups[index] for _, index in sorted(queue, key=lambda pair: (-pair[0], pair[1]))]
