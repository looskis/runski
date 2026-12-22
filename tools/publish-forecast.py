#!/usr/bin/env python3
"""Forecast availability of one-job VMs supervised by this coordinator.

An idle slot is 0. A positive estimate is seconds until a fresh worker should
be ready. Consumers must treat 86400 as unknown, regardless of elapsed time.
Pool names and estimates are public to workflows. Keep operator metadata local.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
fleet = runpy.run_path(str(HERE / "fleet.py"))
VARIABLE = "RUNSKI_FORECAST"
BASE = "/environments/runski-routing/variables"
TARGET = BASE + "/" + VARIABLE
UNKNOWN = 86400
POOL = r"[a-z0-9][a-z0-9-]{0,23}"
LIMIT = 10000
INTERVAL = 15
REFRESH = 45
META_REFRESH = 180


class Invalid(Exception):
    pass


def require(condition):
    if not condition:
        raise Invalid("Invalid repository, inventory, local state or forecast")


def repository(value):
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", value)
            or value.split("/")[1] in (".", "..")):
        raise argparse.ArgumentTypeError("Use one GitHub owner/repository")
    return value


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def api(repo, path="", method="GET", data=None):
    if method != "GET":
        require((method, path) in {("POST", BASE), ("PATCH", TARGET)}
                and data["name"] == VARIABLE)
    elif path != TARGET:
        try:
            return json.loads(fleet["READER"].get("repos/" + repo + path), object_pairs_hook=unique)
        except OSError:
            raise Invalid("GitHub API request failed") from None
    args = ["gh", "api", "--hostname", "github.com", "--method", method, "repos/" + repo + path]
    if data is not None:
        args += ["--input", "-"]
    response = subprocess.run(args, input=json.dumps(data).encode() if data is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    if response.returncode:
        if method == "GET" and path == TARGET:
            error = json.loads(response.stdout)
            if isinstance(error, dict) and str(error.get("status")) == "404":
                return None
        raise Invalid("GitHub API request failed")
    return json.loads(response.stdout, object_pairs_hook=unique) if method == "GET" else None


def inventory(repo):
    rows, ids, total = {}, set(), None
    for page in range(1, LIMIT // 100 + 1):
        batch = api(repo, f"/actions/runners?per_page=100&page={page}")
        require(isinstance(batch, dict) and type(batch.get("total_count")) is int
                and isinstance(batch.get("runners"), list))
        if total is None:
            total = batch["total_count"]
        require(total == batch["total_count"] and 0 <= total <= LIMIT)
        for row in batch["runners"]:
            require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                    and isinstance(row.get("name"), str) and row["name"]
                    and row["id"] not in ids and row["name"] not in rows
                    and type(row.get("busy")) is bool and row.get("status") in ("online", "offline")
                    and isinstance(row.get("os"), str) and isinstance(row.get("labels"), list)
                    and all(isinstance(label, dict) and isinstance(label.get("name"), str)
                            for label in row["labels"]))
            ids.add(row["id"])
            rows[row["name"]] = row
        require(len(rows) <= total and len(batch["runners"]) <= 100)
        if len(rows) == total:
            return rows
        require(len(batch["runners"]) == 100)
    raise Invalid("Incomplete inventory")


def load(repo, configs, state, durations):
    for folder in (configs, state):
        require(folder.is_absolute() and folder.is_dir() and not folder.is_symlink()
                and folder.stat().st_uid == os.getuid() and not folder.stat().st_mode & 0o077)
    expected = {}
    if durations:
        require(durations.is_absolute())
        fleet["private_file"](durations)
        expected = json.loads(durations.read_text(), object_pairs_hook=unique)
        require(isinstance(expected, dict) and all(re.fullmatch(POOL, pool)
                and type(seconds) is int and 1 <= seconds <= 86400 for pool, seconds in expected.items()))
    result = {}
    for path in sorted(configs.glob("*.json")):
        if path == durations:
            continue
        # A multi-host configuration can be larger than a single lease.
        fleet["private_file"](path, limit=65536)
        cfg = json.loads(path.read_text(), object_pairs_hook=unique)
        require(isinstance(cfg, dict))
        if cfg.get("repository") != repo:
            continue
        fleet["config"](cfg)
        require(cfg["pool"] not in result)
        result[cfg["pool"]] = (cfg, fleet["discovery_hosts"](cfg))
    require(1 <= len(result) <= 32)
    return result, expected


def matches(cfg, row):
    platform = cfg["platform"]
    required = {"self-hosted", "arm64", platform, f"runski-{platform}", f"runski-{platform}-arm64"}
    if cfg["profile"] != "base":
        required.add("runski-" + cfg["profile"])
    if cfg.get("rosetta"):
        required.add("runski-rosetta")
    required.update(label.lower() for label in cfg["labels"])
    actual = {label["name"].lower() for label in row["labels"]}
    extra = actual - required
    return (row["os"].lower() == platform and required <= actual and len(extra) <= 1
            and all(re.fullmatch(r"runski-lease-[0-9a-f]{24}", label) for label in extra))


def boot_seconds(cfg):
    if cfg["platform"] == "macos":
        return 42
    if cfg.get("prepared"):
        return 25
    return 135 if cfg["profile"] == "web" else 115


def estimate(cfg, row, age, duration, now, history):
    boot = boot_seconds(cfg)
    if age < 0 or age >= cfg["lifetime"] * 60 or history.get("invalid"):
        return UNKNOWN
    if row is not None:
        if not matches(cfg, row) or history.setdefault("id", row["id"]) != row["id"]:
            history["invalid"] = True
            return UNKNOWN
        if row["status"] == "online":
            history["online"] = True
            if not row["busy"]:
                # A one-job runner can briefly report idle after finishing.
                return UNKNOWN if "busy" in history else 0
            elapsed = now - history.setdefault("busy", now)
            if not duration or elapsed < 0 or elapsed > duration + REFRESH:
                return UNKNOWN
            return min(UNKNOWN, boot + max(0, duration - elapsed))
    # A newly created lease usually precedes its registration. A previously
    # online VM going offline, or an overdue launch, is not a new boot.
    if (history.get("online") or age > boot + REFRESH
            or (row is not None and row["busy"])):
        return UNKNOWN
    return max(INTERVAL, math.ceil(boot - age))


def snapshot(repo, configs, state, durations, history, check_repo=True):
    cfgs, expected = load(repo, configs, state, durations)
    # Compare file mtimes before truncating the report timestamp. A fresh lease
    # created within this second should not look like it came from the future.
    now = time.time()
    if check_repo:
        info = api(repo)
        require(isinstance(info, dict) and info.get("private") is True
                and info.get("full_name") == repo and not info.get("archived"))
    rows = inventory(repo)
    pools, observed = {}, {}
    for pool, (cfg, remaining) in cfgs.items():
        owners = {f"{repo} {alias}\n": alias for alias in remaining}
        times = []
        for path in state.glob(pool + ".*.active"):
            if not re.fullmatch(re.escape(pool) + r"\.[a-f0-9]{20}", path.stem):
                continue
            try:
                meta = fleet["private_file"](path)
                alias = owners.get(path.read_text())
                if alias is None:
                    continue
            except FileNotFoundError:
                continue  # The supervisor may have just retired this lease.
            # Free slots on another host cannot cover an overbooked host.
            require(remaining[alias] > 0)
            remaining[alias] -= 1
            sample = observed[path.stem] = history.get(path.stem, {}).copy()
            if sample.setdefault("alias", alias) != alias:
                sample["invalid"] = True
            times.append(estimate(cfg, rows.get(path.stem), now - meta.st_mtime,
                                  expected.get(pool), int(now), sample))
        pools[pool] = sorted(times + [UNKNOWN] * sum(remaining.values()))
    history.clear()
    history.update(observed)
    return dict(v=1, repo=repo, ts=int(now), pools=pools)


def authenticate(data):
    digest = hashlib.sha256(json.dumps(data["pools"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(data, sig=sign(data["repo"], data["ts"], digest))


def sign(repo, ts, digest):
    result = subprocess.run(
        [os.environ.get("RUNSKI_BIN", "runski"), "discovery", "sign-forecast", "--repo", repo,
         "--timestamp", str(ts), "--digest", digest],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=12)
    tag = result.stdout.decode("ascii").strip()
    require(re.fullmatch(r"[0-9a-f]{64}", tag))
    return tag


def validate(data, repo, latest):
    require(isinstance(data, dict) and set(data) == {"v", "repo", "ts", "pools", "sig"}
            and type(data["v"]) is int and data["v"] == 1 and data["repo"] == repo
            and type(data["ts"]) is int and 0 < data["ts"] <= latest
            and isinstance(data["sig"], str) and re.fullmatch("[a-f0-9]{64}", data["sig"])
            and isinstance(data["pools"], dict) and 1 <= len(data["pools"]) <= 32)
    for pool, values in data["pools"].items():
        require(re.fullmatch(POOL, pool) and isinstance(values, list) and 1 <= len(values) <= 64
                and all(type(v) is int and 0 <= v <= UNKNOWN for v in values)
                and values == sorted(values))


def publish(data):
    repo = data["repo"]
    validate(data, repo, int(time.time()))
    payload = json.dumps(data, separators=(",", ":"))
    require(len(payload) <= 4096)
    old = api(repo, TARGET)
    if old is not None:
        require(isinstance(old, dict) and old.get("name") == VARIABLE
                and isinstance(old.get("value"), str) and len(old["value"]) <= 4096)
        validate(json.loads(old["value"], object_pairs_hook=unique), repo, data["ts"])
    require(0 <= time.time() - data["ts"] < REFRESH)
    api(repo, TARGET if old else BASE, "PATCH" if old else "POST", {"name": VARIABLE, "value": payload})


def due(previous, current):
    if not previous or previous["pools"].keys() != current["pools"].keys():
        return True
    elapsed = current["ts"] - previous["ts"]
    for pool, values in current["pools"].items():
        old = previous["pools"][pool]
        if len(old) != len(values):
            return True
        for a, b in zip(old, values):
            if a in (0, UNKNOWN) or b in (0, UNKNOWN):
                if a != b:
                    return True
            elif abs(a - elapsed - b) >= INTERVAL:
                return True
    return elapsed < 0 or elapsed >= REFRESH


def run(repo, configs, state, durations=None, once=False, serve=False, interval=INTERVAL):
    previous, history, checked, delay = None, {}, None, interval
    while True:
        began = time.monotonic()
        try:
            verify = checked is None or not 0 <= began - checked < META_REFRESH
            data = snapshot(repo, configs, state, durations, history, check_repo=verify)
            if not (once or serve):
                print(json.dumps(data))
                return
            if verify:
                checked = began
            if due(previous, data):
                publish(authenticate(data))
                previous = data
            delay = interval
        except (Invalid, ValueError, OSError, subprocess.SubprocessError, RecursionError, KeyError, TypeError):
            if not serve:
                raise SystemExit("Forecast unavailable. Check repository access, pool state and variable ownership.")
            print("Forecast unavailable. Existing report will expire.", file=sys.stderr, flush=True)
            delay = min(240, 2 * delay)
        if not serve:
            return
        time.sleep(max(0, delay - (time.monotonic() - began)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    home = Path.home() / ".runski-fleet"
    parser.add_argument("repository", type=repository)
    parser.add_argument("--configs", type=Path, default=home / "apps", help="Absolute folder of coordinator pool JSON files")
    parser.add_argument("--state", type=Path, default=home, help="Absolute fleet state directory")
    parser.add_argument("--durations", type=Path, help="Private JSON map of pool names to expected busy seconds")
    parser.add_argument("--interval", type=int, choices=range(1, 16), default=INTERVAL, help="Polling seconds")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--publish", action="store_true", help="Sign and publish a single forecast")
    modes.add_argument("--serve", action="store_true", help="Publish changes and refresh every 45 seconds")
    args = parser.parse_args()
    run(args.repository, args.configs, args.state, args.durations, args.publish, args.serve, args.interval)
