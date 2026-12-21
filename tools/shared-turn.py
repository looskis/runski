#!/usr/bin/env python3
"""Offer one physical build host to one private workflow run at a time.

A turn only permits checking the existing signed forecast and reservations.
Never check out caller code, change a runner, or transfer a repository token.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import time

forecast = runpy.run_path(str(Path(__file__).with_name("publish-forecast.py")))
VARIABLE = "RUNSKI_TURN"
BASE = forecast["BASE"]
TARGET = BASE + "/" + VARIABLE
ROUTE = "Studio selective attempt"
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
WINDOW = 600
ERRORS = (ValueError, TypeError, OSError, KeyError, RecursionError, subprocess.SubprocessError, forecast["Invalid"])


def require(test):
    if not test:
        raise ValueError("Invalid Studio scheduler configuration or GitHub metadata")


def number(n):
    require(type(n) is int and 0 < n < 10**19)
    return n


def config(value):
    require(isinstance(value, dict) and 1 <= len(value) <= 8 and all(isinstance(k, str) for k in value))
    require(len({k.lower() for k in value}) == len(value))
    for repo, spec in value.items():
        forecast["repository"](repo)
        require(isinstance(spec, dict) and set(spec) - {"hosted-jobs"} == {"workflow", "seconds"})
        if "hosted-jobs" in spec:
            labels = spec["hosted-jobs"]
            require(isinstance(labels, dict) and 1 <= len(labels) <= 64)
            for name, label in labels.items():
                require(isinstance(name, str) and 0 < len(name.strip()) <= 255
                        and isinstance(label, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", label)
                        and label.lower() != "self-hosted")
        require(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.ya?ml", spec["workflow"]))
        require(number(spec["seconds"]) <= 3600)
    return value


def write(repo, path, method, signed):
    require((path, method) in ((BASE, "POST"), (TARGET, "PATCH")))
    forecast["validate"](signed, repo, int(time.time()))
    require(0 <= time.time() - signed["ts"] < 30)
    data = dict(name=VARIABLE, value=json.dumps(signed, separators=(",", ":")))
    subprocess.run(["gh", "api", "--hostname", "github.com", "--method", method,
                    "repos/" + repo + path, "--input", "-"],
                   input=json.dumps(data).encode(), stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=12, check=True)


def read(repo, path):
    return forecast["api"](repo, path)


def preflight(repo):
    info = read(repo, "")
    require(info["full_name"] == repo and info["private"] is True and not info["archived"])
    # Refuse to overwrite unrelated variables. Only create on confirmed absence.
    listing = read(repo, BASE + "?per_page=100")
    require(len(listing["variables"]) == listing["total_count"])
    current = [v for v in listing["variables"] if v["name"] == VARIABLE]
    require(len(current) <= 1)
    if current:
        data = json.loads(current[0]["value"], object_pairs_hook=forecast["unique"])
        forecast["validate"](data, repo, int(time.time()) + 5)
        require(len(data["pools"]) == 1 and
                re.fullmatch(r"idle|waiting|turn-[1-9][0-9]{0,18}", next(iter(data["pools"]))))
    return bool(current)


def started(row):
    return int(datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp())


def identity(row, repo, spec):
    require(row["repository"]["full_name"] == repo and row["repository"]["private"] is True)
    require(row["path"] == ".github/workflows/" + spec["workflow"])
    return dict(repo=repo, run=number(row["id"]), created=started(row))


def eligible(row, repo, spec, now):
    if row["status"] not in ACTIVE or row["run_attempt"] != 1 or row["conclusion"] is not None:
        return None
    if (row["event"] not in ("push", "pull_request", "workflow_dispatch") or
            (row["head_repository"] or {}).get("full_name") != repo or
            not row["actor"]["login"] or row["actor"]["login"].lower() == "dependabot[bot]"):
        return None
    entry = identity(row, repo, spec)
    return entry if -1 <= now - entry["created"] < WINDOW else None


def candidates(repo, spec, now):
    # Bounded discovery can miss a run in a burst. Such a run cannot get a turn
    # and uses hosted fallback. Never use this list to release the current owner.
    rows = read(repo, "/actions/workflows/" + spec["workflow"] +
                "/runs?per_page=20&exclude_pull_requests=true")["workflow_runs"]
    require(isinstance(rows, list) and len(rows) <= 20)
    return [v for v in (eligible(r, repo, spec, now) for r in rows) if v]


def current(owner, configs, check_jobs=True):
    repo = owner["repo"]
    row = read(repo, "/actions/runs/" + str(number(owner["run"])))
    require(identity(row, repo, configs[repo]) == owner)
    # The signed marker is usable only on attempt one. Later attempts run
    # on the original hosted runners, even when they share the same run ID.
    if number(row["run_attempt"]) > 1:
        return False
    if row["status"] == "completed":
        require(bool(row["conclusion"]))
        return False
    require(row["status"] in ACTIVE and row["conclusion"] is None)
    expected = configs[repo].get("hosted-jobs")
    return not (check_jobs and expected and hosted_only(owner, job_list(owner), expected))


def job_list(entry):
    data = read(entry["repo"], f"/actions/runs/{entry['run']}/attempts/1/jobs?per_page=100")
    jobs = data["jobs"]
    require(isinstance(jobs, list) and type(data["total_count"]) is int and len(jobs) == data["total_count"])
    return jobs


def hosted_only(entry, jobs, expected):
    """Require positive placement evidence for every possible Studio assignment."""
    seen = set()
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("name"), str):
            return False
        labels = job.get("labels")
        if (not isinstance(labels, list) or any(not isinstance(label, str) or
                label.lower() == "self-hosted" for label in labels)):
            return False
        name = job["name"]
        if name not in expected:
            continue
        if (name in seen or labels != [expected[name]] or
                type(job.get("run_id")) is not int or job["run_id"] != entry["run"] or
                type(job.get("run_attempt")) is not int or job["run_attempt"] != 1 or
                job.get("status") not in ("queued", "in_progress", "completed") or
                job.get("conclusion") == "skipped"):
            return False
        seen.add(name)
    return bool(expected) and seen == expected.keys()


def bypassed(entry, spec=None):
    jobs = job_list(entry)
    require(all(isinstance(j, dict) for j in jobs))
    if spec and spec.get("hosted-jobs") and hosted_only(entry, jobs, spec["hosted-jobs"]):
        return True
    # A forced hosted dispatch skips the entire reusable selector.
    if any(j["name"] == ROUTE and j["conclusion"] == "skipped" for j in jobs):
        return True
    for job in jobs:
        if job["name"] == ROUTE + " / initial / select":
            return job["conclusion"] not in (None, "success")
    # The run may be visible before GitHub expands the reusable workflow.
    return None


def choose(configs, owner, now, ignored):
    if owner and current(owner, configs):
        return owner
    with ThreadPoolExecutor(len(configs)) as pool:
        batches = pool.map(lambda repo: candidates(repo, configs[repo], now), configs)
        pending = sorted((e for group in batches for e in group),
                         key=lambda e: (e["created"], e["run"], e["repo"]))
    ignored.intersection_update((e["repo"], e["run"]) for e in pending)
    for entry in pending:
        key = entry["repo"], entry["run"]
        if entry != owner and key not in ignored:
            if current(entry, configs, check_jobs=False):
                skip = bypassed(entry, configs[entry["repo"]])
                if skip is None:
                    # Allow the oldest run one dispatch interval to expose its
                    # selector. Other workflows can proceed after that.
                    if now - entry["created"] < 25:
                        return None
                    continue
                if not skip:
                    return entry
            ignored.add(key)
    return None


def signal_for(repo, owner, configs, now):
    if owner is None:
        return {"idle": [0]}
    if repo == owner["repo"]:
        return {"turn-" + str(owner["run"]): [0]}
    remaining = configs[owner["repo"]]["seconds"] - (now - owner["created"])
    return {"waiting": [min(120, max(20, remaining))]}


def private(path, directory=False):
    st = path.lstat()
    require(path.is_absolute() and path.resolve() == path and st.st_uid == os.getuid()
            and not st.st_mode & 0o077 and (stat.S_ISDIR(st.st_mode) if directory
            else stat.S_ISREG(st.st_mode) and st.st_nlink == 1))


def restore(path, configs):
    if not os.path.lexists(path):
        return None
    private(path)
    data = json.loads(path.read_text(), object_pairs_hook=forecast["unique"])
    if data is not None:
        require(isinstance(data, dict) and set(data) == {"repo", "run", "created"})
        require(data["repo"] in configs and number(data["run"]) and number(data["created"]))
    return data


def commit(path, owner):
    # Persist before the first write to GitHub, including if the response is lost.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        json.dump(owner, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def assign(configs, path, now, ignored):
    prior = restore(path, configs)
    owner = choose(configs, prior, now, ignored)
    if owner != prior:
        commit(path, owner)
        print("Shared turn", owner or "idle", flush=True)
    return owner


def quota_available():
    """Leave request capacity for fleet health and replacement workers."""
    response = subprocess.run(["gh", "api", "--hostname", "github.com", "rate_limit"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True)
    core = json.loads(response.stdout)["resources"]["core"]
    limit = number(core["limit"])
    remaining = core["remaining"]
    require(type(remaining) is int and 0 <= remaining <= limit)
    until_reset = max(0, number(core["reset"]) - int(time.time()))
    # Protect enough of the current hour for the usual operator traffic.
    return remaining >= max(150, min(3600, until_reset) * 0.75 * limit / 3600)


def serve(configs, folder, check=False):
    private(folder, directory=True)
    path = folder / "owner.json"
    with (folder / "scheduler.lock").open("a") as lock:
        private(Path(lock.name))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ignored, last, known = set(), {}, {}
        next_budget_check = 0
        while True:
            began = time.monotonic()
            try:
                if not check and began >= next_budget_check:
                    if not quota_available():
                        print("GitHub quota low. Pausing new turns.", file=sys.stderr, flush=True)
                        time.sleep(60)
                        continue
                    next_budget_check = began + 120
                for repo in configs:
                    if repo not in known:
                        known[repo] = preflight(repo)
                now = int(time.time())
                if check:
                    owner = choose(configs, restore(path, configs), now, ignored)
                else:
                    owner = assign(configs, path, now, ignored)
                for repo in configs:
                    pools = signal_for(repo, owner, configs, now)
                    prior = last.get(repo)
                    if prior and prior["pools"].keys() == pools.keys() and 0 <= now - prior["ts"] < 40:
                        continue
                    payload = dict(v=1, repo=repo, ts=now, pools=pools)
                    signed = forecast["authenticate"](payload)
                    if check:
                        print("Verified", repo, "workflow read, environment and signing")
                        continue
                    try:
                        write(repo, TARGET if known[repo] else BASE,
                              "PATCH" if known[repo] else "POST", signed)
                    except ERRORS:
                        known.pop(repo, None)
                        raise
                    known[repo] = True
                    last[repo] = payload
                if check:
                    return
                period = 12 if owner else 20
            except ERRORS as err:
                if check:
                    raise
                print(f"Shared turn unavailable ({type(err).__name__}). Existing permits expire.",
                      file=sys.stderr, flush=True)
                period = 40
            time.sleep(max(1, period - (time.monotonic() - began)))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--serve", action="store_true", help="Publish signed turns continuously")
    args = parser.parse_args()
    private(args.config)
    configured = config(json.loads(args.config.read_text(), object_pairs_hook=forecast["unique"]))
    serve(configured, args.state, check=not args.serve)
