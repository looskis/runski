#!/usr/bin/env python3
"""Publish aggregate capacity to one private repository, using operator gh auth.

Run on a trusted coordinator outside job workspaces. Default is read-only.
No runner names, IDs, labels or credentials are forwarded to workflows.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

VARIABLE = "RUNSKI_CAPACITY"
LIMIT = 10000
INTERVAL = 15
REFRESH = 90
REQUIRED = {os: {"self-hosted", os, "arm64", "runski-" + os + "-arm64", "runski-rust"}
            for os in ("linux", "macos")}


class Invalid(Exception):
    pass


def require(condition):
    if not condition:
        raise Invalid("Unexpected repository, inventory, or capacity variable. Refusing to publish.")


def repository(value):
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", value)
            or value.split("/")[1] in (".", "..")):
        raise argparse.ArgumentTypeError("Use one GitHub owner/repository")
    return value


def api(repo, path="", method="GET", data=None):
    # Only the named variable is read. A POST cannot replace an existing variable.
    args = ["gh", "api", "--hostname", "github.com", "--method", method, "repos/" + repo + path]
    if data is not None:
        args += ["--input", "-"]
    response = subprocess.run(args, input=json.dumps(data).encode() if data is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    if response.returncode:
        if method == "GET" and path == "/actions/variables/" + VARIABLE:
            error = json.loads(response.stdout)
            if isinstance(error, dict) and str(error.get("status")) == "404":
                return None
        raise Invalid("GitHub API request failed")
    return json.loads(response.stdout) if method == "GET" else None


def snapshot(repo):
    now = int(time.time())
    info = api(repo)
    require(isinstance(info, dict) and info.get("private") is True
            and info.get("full_name") == repo and not info.get("archived"))
    total = None
    seen = {}
    for page in range(1, LIMIT // 100 + 1):
        batch = api(repo, f"/actions/runners?per_page=100&page={page}")
        require(isinstance(batch, dict) and type(batch.get("total_count")) is int
                and isinstance(batch.get("runners"), list))
        if total is None:
            total = batch["total_count"]
        require(total == batch["total_count"] and 0 <= total <= LIMIT)
        for row in batch["runners"]:
            require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                    and type(row.get("busy")) is bool and row.get("status") in ("online", "offline")
                    and isinstance(row.get("labels"), list)
                    and all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in row["labels"]))
            tags = {x["name"].lower() for x in row["labels"]}
            matches = [key for key, required in REQUIRED.items() if required <= tags]
            require(len(matches) <= 1)
            key = matches[0] if matches and row["status"] == "online" and not row["busy"] else None
            require(row["id"] not in seen)
            seen[row["id"]] = key
        require(len(seen) <= total)
        if len(seen) == total:
            break
        require(len(batch["runners"]) == 100)
    require(len(seen) == total)
    return dict(v=1, repo=repo, ts=now,
                **{k: sum(slot == k for slot in seen.values()) for k in REQUIRED})


def authenticate(data):
    binary = os.environ.get("RUNSKI_BIN", "runski")
    result = subprocess.run(
        [binary, "discovery", "sign", "--repo", data["repo"], "--timestamp", str(data["ts"]),
         "--linux", str(data["linux"]), "--macos", str(data["macos"])],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=12)
    tag = result.stdout.decode("ascii").strip()
    require(re.fullmatch(r"[0-9a-f]{64}", tag))
    return dict(data, sig=tag)


def publish(data):
    repo = data["repo"]
    base = "/actions/variables"
    target = base + "/" + VARIABLE
    old = api(repo, target)
    if old is not None:
        require(isinstance(old, dict) and old.get("name") == VARIABLE
                and isinstance(old.get("value"), str) and len(old["value"]) <= 512)
        value = json.loads(old["value"])
        require(isinstance(value, dict) and value.keys() == data.keys()
                and isinstance(value.get("sig"), str) and re.fullmatch(r"[0-9a-f]{64}", value["sig"])
                and value["repo"] == repo and type(value["v"]) is int and value["v"] == 1
                and type(value["ts"]) is int and 0 < value["ts"] <= data["ts"]
                and all(type(value[k]) is int and 0 <= value[k] <= LIMIT for k in REQUIRED))
    require(0 <= time.time() - data["ts"] < REFRESH)
    body = {"name": VARIABLE, "value": json.dumps(data, separators=(",", ":"))}
    api(repo, target if old else base, "PATCH" if old else "POST", body)


def run(repo, once=False, serve=False):
    previous = None
    delay = INTERVAL
    while True:
        try:
            data = snapshot(repo)
            if not (once or serve):
                print(json.dumps(data))
                return
            if (previous is None or data["ts"] - previous["ts"] >= REFRESH
                    or any(previous[k] != data[k] for k in REQUIRED)):
                publish(authenticate(data))
                previous = data
            delay = INTERVAL
        except (Invalid, ValueError, OSError, subprocess.SubprocessError, RecursionError):
            if not serve:
                raise SystemExit("Capacity unavailable. Check repository, access and variable ownership.")
            print("Capacity unavailable. Existing snapshot will expire.", file=sys.stderr, flush=True)
            delay = min(300, 2 * delay)
        if not serve:
            return
        time.sleep(delay)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=repository)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--publish", action="store_true", help="Publish one snapshot and exit")
    modes.add_argument("--serve", action="store_true", help="Poll every 15s and refresh at least every 90s")
    args = parser.parse_args()
    run(args.repository, args.publish, args.serve)
