#!/usr/bin/env python3
"""Share one physical build host between the workflow runs of private repositories.

Runs start in order. One has the whole host, or several that fit on it together.
Every waiting run gets a live, signed answer. Its turn comes with the number of
workers ready for it. All others learn how long the host stays busy. An answer
is a short-lived Git ref outside branches and tags, which a waiting job reads
with its own read-only token. Older callers read the same turn from a variable.
Never check out caller code, change a runner, or transfer a repository token.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import statistics
import subprocess
import sys
import tempfile
import time

forecast = runpy.run_path(str(Path(__file__).with_name("publish-forecast.py")))
VARIABLE = "RUNSKI_TURN"
BASE = forecast["BASE"]
TARGET = BASE + "/" + VARIABLE
# The calling job's name. GitHub appends the reusable workflow's own job name.
ROUTE = "Studio selective attempt"
SELECTOR = ROUTE + " / turn"
OLDER = ROUTE + " / initial / select"
ASSIGNED = re.compile(r"Assigned ([1-9][0-9]?) Studio workers")
REFS = "refs/runski/turn/"
DOMAIN = "runski-turn-v2"
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
# The same trusted events as in studio-queue.yml.
EVENTS = {"push", "pull_request", "workflow_dispatch", "schedule"}
# A waiting job lasts 15 minutes at most.
WINDOW = 1000
# An offered turn that its run never answers goes to the next run.
UNANSWERED = 180
# Overlapping two runs is only slower. An unreadable run must not block everyone.
UNREADABLE = 600
# By then a run has either decided and claimed its workers, or some job never will.
ARRIVED = 150
RENEW = 25
# Poll less important lists, and a run that just started its jobs, at this pace.
SLOWER = 12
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
        require(isinstance(spec, dict) and set(spec) - {"hosted-jobs", "also", "cores"} == {"workflow", "seconds"})
        if "hosted-jobs" in spec:
            labels = spec["hosted-jobs"]
            require(isinstance(labels, dict) and 1 <= len(labels) <= 64)
            for name, label in labels.items():
                require(isinstance(name, str) and 0 < len(name.strip()) <= 255
                        and isinstance(label, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", label)
                        and label.lower() != "self-hosted")
        # Small workflows in the "also" list have their own pools. They never need the turn.
        also = spec.get("also", [])
        require(isinstance(also, list) and len(also) <= 16)
        files = [spec["workflow"], *also]
        require(all(isinstance(f, str) and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.ya?ml", f) for f in files)
                and len(set(files)) == len(files))
        require(number(spec["seconds"]) <= 3600 and number(spec.get("cores", 1)) <= 1024)
    return value


def write(repo, path, method, signed):
    require((path, method) in ((BASE, "POST"), (TARGET, "PATCH")))
    forecast["validate"](signed, repo, int(time.time()))
    require(0 <= time.time() - signed["ts"] < 30)
    send(repo, path, method, dict(name=VARIABLE, value=json.dumps(signed, separators=(",", ":"))))


def send(repo, path, method, data):
    subprocess.run(["gh", "api", "--hostname", "github.com", "--method", method,
                    "repos/" + repo + path, *(["--input", "-"] if data else [])],
                   input=json.dumps(data).encode() if data else b"", stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=12, check=True)


def change_ref(repo, ref, sha=None):
    """Create or delete one answer. Nothing outside this prefix is ever written."""
    require(re.fullmatch(re.escape(REFS) + r"[0-9]+/[0-9]+/[a-z0-9_.-]{1,250}", ref) and ".." not in ref)
    if sha:
        require(re.fullmatch(r"[a-f0-9]{40}", sha))
        send(repo, "/git/refs", "POST", dict(ref=ref, sha=sha))
    else:
        send(repo, "/git/" + ref, "DELETE", None)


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


def stamp(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def identity(row, repo, spec):
    """Bind a run to its repository, a configured workflow and one attempt."""
    require(row["repository"]["full_name"] == repo and row["repository"]["private"] is True)
    folder, _, name = row["path"].split("@")[0].rpartition("/")
    require(folder == ".github/workflows" and name in (spec["workflow"], *spec.get("also", ())))
    attempt = number(row["run_attempt"])
    require(re.fullmatch(r"[a-f0-9]{40}", row["head_sha"]))
    return dict(repo=repo, run=number(row["id"]), attempt=attempt, sha=row["head_sha"], light=name != spec["workflow"],
                created=stamp(row["created_at"] if attempt == 1 else row["run_started_at"]))


def eligible(row, repo, spec, now):
    if row["status"] not in ACTIVE or row["conclusion"] is not None:
        return None
    if (row["event"] not in EVENTS or
            (row["head_repository"] or {}).get("full_name") != repo or
            not row["actor"]["login"] or row["actor"]["login"].lower() == "dependabot[bot]"):
        return None
    if row["path"].split("@")[0].rpartition("/")[2] not in (spec["workflow"], *spec.get("also", ())):
        return None
    entry = identity(row, repo, spec)
    return entry if -5 <= now - entry["created"] < WINDOW else None


def key(entry):
    return entry["repo"], entry["run"], entry["attempt"]


def recent(repo, spec):
    """A workflow's own list shows a new run first."""
    def runs(name):
        try:
            return listing(repo, f"/actions/workflows/{name}/runs?per_page=20&exclude_pull_requests=true")
        except ERRORS:
            if name == spec["workflow"]:
                raise
            return []  # GitHub does not know a small workflow before its first run.
    with ThreadPoolExecutor(4) as pool:
        return [row for rows in pool.map(runs, (spec["workflow"], *spec.get("also", ()))) for row in rows]


def running(repo):
    """This list adds bursts and new attempts of old runs, a few seconds later."""
    return listing(repo, "/actions/runs?status=in_progress&per_page=100&exclude_pull_requests=true")


def listing(repo, path):
    rows = read(repo, path)["workflow_runs"]
    require(isinstance(rows, list) and len(rows) <= 100)
    return rows


def job_list(entry):
    data = read(entry["repo"], f"/actions/runs/{entry['run']}/attempts/{entry['attempt']}/jobs?per_page=100")
    jobs = data["jobs"]
    require(isinstance(jobs, list) and type(data["total_count"]) is int and len(jobs) == data["total_count"]
            and all(isinstance(job, dict) and isinstance(job.get("name"), str) for job in jobs))
    # A partial rerun can list jobs of an earlier attempt, which hold no worker.
    return [job for job in jobs if job.get("run_attempt", entry["attempt"]) == entry["attempt"]]


def hosted_only(entry, jobs, expected):
    """Older callers. Require positive placement evidence for every possible Studio assignment."""
    seen = set()
    for job in jobs:
        labels = job.get("labels")
        if (not isinstance(labels, list) or any(not isinstance(label, str) or
                label.lower() == "self-hosted" for label in labels)):
            return False
        name = job["name"]
        if name not in expected:
            continue
        if (name in seen or labels != [expected[name]] or
                type(job.get("run_id")) is not int or job["run_id"] != entry["run"] or
                job.get("status") not in ("queued", "in_progress", "completed") or
                job.get("conclusion") == "skipped"):
            return False
        seen.add(name)
    return bool(expected) and seen == expected.keys()


def on_studio(jobs, known=None):
    """Jobs for this Mac's pools. One that asks for any other label runs on another machine."""
    def here(job):
        labels = {str(label).lower() for label in job.get("labels") or ()}
        return "self-hosted" in labels and (known is None or labels <= known)
    return [job for job in jobs if job.get("conclusion") != "skipped" and here(job)]


def progress(jobs):
    """Read a run's own waiting job. Return its state and the number of workers it took."""
    for job in jobs:
        if job["name"] == ROUTE and job.get("conclusion") == "skipped":
            return "hosted", 0
        if job["name"] == OLDER:
            return "older" if job.get("conclusion") in (None, "success") else "hosted", 0
        if job["name"] == SELECTOR:
            for step in job.get("steps") or ():
                match = ASSIGNED.fullmatch(step.get("name") or "")
                if match and step.get("conclusion") == "success":
                    return "studio", int(match[1])
            return "hosted" if job.get("status") == "completed" else "waiting", 0
    return "unknown", 0


def released(owner, spec, now, jobs=job_list, known=None):
    """Whether the Studio is free again, decided only from this run's own records."""
    row = read(owner["repo"], "/actions/runs/" + str(number(owner["run"])))
    latest = identity(row, owner["repo"], spec)
    require(latest["run"] == owner["run"])
    if latest["attempt"] != owner["attempt"]:
        return True
    require(latest["created"] == owner["created"])
    if row["status"] == "completed":
        require(bool(row["conclusion"]))
        return True
    require(row["status"] in ACTIVE and row["conclusion"] is None)
    rows = jobs(owner)
    state, workers = progress(rows)
    there = [job.get("status") for job in on_studio(rows, known)]
    owner["started"] = there.count("in_progress") + there.count("completed")
    if state == "studio":
        # Hosted jobs may finish later. They no longer need the Studio.
        owner["workers"] = workers
        return there.count("completed") >= workers
    if state == "older":
        # It never says how many workers it takes. Keep its turn until the run ends.
        owner["workers"] = len(there)
        return hosted_only(owner, rows, spec.get("hosted-jobs", {}))
    if state == "waiting":
        return now - owner["granted"] > UNANSWERED
    return state == "hosted"


def signal_for(repo, owners, remaining):
    if not owners:
        return {"idle": [0]}
    for owner in owners:
        if owner["older"] and owner["repo"] == repo and not owner["workers"]:
            return {"turn-" + str(owner["run"]): [0]}
    return {"waiting": [min(120, max(20, remaining))]}


def private(path, directory=False):
    st = path.lstat()
    require(path.is_absolute() and path.resolve() == path and st.st_uid == os.getuid()
            and not st.st_mode & 0o077 and (stat.S_ISDIR(st.st_mode) if directory
            else stat.S_ISREG(st.st_mode) and st.st_nlink == 1))


def restore(folder, configs):
    """Read the runs that have the Studio. Earlier versions kept a single one in owner.json."""
    path = next((folder / name for name in ("owner.json", "owners.json") if os.path.lexists(folder / name)), None)
    if not path:
        return []
    private(path)
    data = json.loads(path.read_text(), object_pairs_hook=forecast["unique"])
    owners = data if isinstance(data, list) else [data] if data else []
    for owner in owners:
        require(isinstance(owner, dict) and number(owner["run"]) and number(owner["created"]))
        if set(owner) == {"repo", "run", "created"}:
            owner.update(attempt=1, light=False, sha=None, granted=owner["created"], workers=0, older=True)
        owner.setdefault("started", 0)
        require(set(owner) == {"repo", "run", "created", "attempt", "light", "sha", "granted", "workers", "started", "older"}
                and number(owner["attempt"]) and number(owner["granted"])
                and type(owner["workers"]) is int and type(owner["started"]) is int)
    # The configuration may have dropped a repository since.
    return [owner for owner in owners if owner["repo"] in configs]


def commit(path, value):
    # Persist before the first write to GitHub, including if the response is lost.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        json.dump(value, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class History:
    """Recent turns, to estimate how long the next one keeps the Studio busy."""
    KEEP = 500

    def __init__(self, path, configs):
        self.path, self.configs, self.turns = path, configs, []
        if os.path.lexists(path):
            private(path)
            self.turns = [json.loads(line) for line in path.read_text().splitlines()][-self.KEEP:]

    def add(self, owner, now):
        self.turns.append(dict(owner, released=now))
        with self.path.open("a") as stream:
            stream.write(json.dumps(self.turns[-1]) + "\n")
        if len(self.turns) >= 2 * self.KEEP:
            self.turns = self.turns[-self.KEEP:]
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w") as stream:
                stream.writelines(json.dumps(turn) + "\n" for turn in self.turns)
            os.replace(stream.name, self.path)

    def lengths(self, repo):
        recent = [turn["released"] - turn["granted"] for turn in self.turns if turn["repo"] == repo and turn["workers"]]
        return recent[-12:] or [self.configs[repo]["seconds"]]

    def typical(self, repo):
        return int(statistics.median(self.lengths(repo)))

    def remaining(self, owner, now):
        spent = now - owner["granted"]
        left = [length - spent for length in self.lengths(owner["repo"]) if length > spent]
        return max(20, int(statistics.median(left))) if left else 60


class Studio:
    def __init__(self, configs, folder, pools):
        self.configs, self.folder, self.pools = configs, folder, pools
        self.owners = restore(folder, configs)  # Runs that have the Studio, or a share of it.
        self.saved = None
        self.cores = os.cpu_count()
        self.history = History(folder / "turns.jsonl", configs)
        self.settled = set()   # Runs that no longer need an answer.
        self.sent = {}         # The answer each waiting run can see now.
        self.trash = {}        # Replaced answers to delete, with the number of attempts.
        self.active = {}       # Each repository's last list of running workflows.
        self.checked = {}      # When each of these runs was last verified.
        self.ready = {}        # Worker observations per repository.
        self.claim = {}        # Give a small run's jobs time to claim their workers.
        self.known, self.published = {}, {}
        self.queue = []
        self.status = None

    def collect(self):
        """Remove answers that an earlier process left behind."""
        def stray(repo):
            for row in read(repo, "/git/matching-refs/" + REFS[5:] + "?per_page=100"):
                self.trash[repo, row["ref"]] = 0
        self.each("Old answers", stray, self.configs)

    def paused(self, now):
        """Seconds until the operator's pause ends. It never interrupts a run that has its workers."""
        try:
            until = json.loads((self.folder / "pause.json").read_text())["until"]
            return min(86400, max(0, int(until) - now))
        except FileNotFoundError:
            return 0
        except ERRORS:
            return 60  # An unreadable request is still a request.

    def workers(self, repo):
        report = forecast["snapshot"](repo, self.pools, self.folder.parent, None,
                                      self.ready.setdefault(repo, {}), check_repo=False)
        idle = [f"{pool}_{times.count(0)}" for pool, times in sorted(report["pools"].items()) if 0 in times]
        return ".".join(["go", *idle] if idle else ["go", "none"])

    def labels(self, repo):
        """Every label that a job on one of this Mac's pools can ask for."""
        try:
            pools = forecast["load"](repo, self.pools, self.folder.parent, None)[0].values()
        except ERRORS:
            return None  # Count every self-hosted job rather than release a turn too early.
        return forecast["fleet"]["RESERVED"] | {label.lower() for pool, _ in pools for label in pool["labels"]}

    def discover(self, repo, now):
        rows = recent(repo, self.configs[repo])
        stamped = self.active.get(repo)
        if not stamped or not 0 <= now - stamped[0] < SLOWER:
            self.active[repo] = stamped = now, running(repo)
        found = [eligible(row, repo, self.configs[repo], now) for row in [*stamped[1], *rows]]
        return {key(entry): entry for entry in found if entry}

    def each(self, what, call, items):
        """Run calls together. One repository's failure must not stop the others."""
        def attempt(item):
            try:
                return call(item)
            except ERRORS as error:
                print(f"{what} unavailable ({type(error).__name__})", file=sys.stderr, flush=True)
                return None
        items = list(items)
        with ThreadPoolExecutor(max(1, min(8, len(items)))) as pool:
            return list(zip(items, pool.map(attempt, items)))

    def share(self, entry):
        """Cores that a run keeps busy. It has the whole Mac unless the configuration says otherwise."""
        return self.cores if entry["older"] else min(self.cores, self.configs[entry["repo"]].get("cores", self.cores))

    def fits(self, entry, now):
        """Whether a run can start beside the others."""
        for owner in self.owners:
            # Idle workers may still be promised to an earlier run of the same repository.
            if (owner["repo"] == entry["repo"] and now - owner["granted"] < ARRIVED
                    and not 0 < owner["workers"] <= owner["started"]):
                return False
        return sum(map(self.share, [*self.owners, entry])) <= self.cores

    def finished(self, owner, now):
        """Read a run's own records, but less often while all its jobs work and none can end soon."""
        working = (0 < owner["workers"] <= owner["started"]
                   and now - owner["granted"] < 0.6 * min(self.history.lengths(owner["repo"])))
        if working and 0 <= now - self.checked[key(owner)] < SLOWER:
            return False
        done = released(owner, self.configs[owner["repo"]], now, known=self.labels(owner["repo"]))
        self.checked[key(owner)] = now
        return done

    def verify(self, now):
        """Release finished runs."""
        for owner in self.owners:
            self.checked.setdefault(key(owner), now)
        for owner, done in self.each("Current turn", lambda owner: self.finished(owner, now), self.owners):
            if done:
                self.history.add(owner, now)
            elif now - self.checked[key(owner)] <= UNREADABLE:
                continue
            self.owners.remove(owner)
            self.settled.add(key(owner))
            print(f"Released {owner['repo']} run {owner['run']} after {now - owner['granted']}s, "
                  + (f"with {owner['workers']} workers" if done else "unreadable"), flush=True)
        self.checked = {key(owner): self.checked[key(owner)] for owner in self.owners}

    def save(self):
        if self.owners != self.saved:
            commit(self.folder / "owners.json", self.owners)
            (self.folder / "owner.json").unlink(missing_ok=True)
            self.saved = [dict(owner) for owner in self.owners]

    def assign(self, now):
        """Give the Studio to the oldest waiting runs that fit. Return small runs, which never need the turn."""
        self.verify(now)
        found = {}
        for _, entries in self.each("Run list", lambda repo: self.discover(repo, now), self.configs):
            found.update(entries or {})
        current = set(map(key, self.owners))
        self.settled &= found.keys()
        self.queue, small = [], []
        pending = sorted((entry for name, entry in found.items() if name not in self.settled | current),
                         key=lambda e: (e["created"], e["run"], e["repo"]))
        for entry, jobs in self.each("Job list", job_list, pending):
            state, workers = progress(jobs or ())
            entry["older"] = state == "older"
            if entry["light"] and state == "waiting":
                small.append(entry)
            elif not entry["light"] and state in ("waiting", "older"):
                self.queue.append(entry)
            elif state != "unknown":
                if entry["light"] and workers:
                    self.claim[entry["repo"]] = now + 10
                self.settled.add(key(entry))
        # Nobody overtakes the oldest run, so one that needs the whole Mac gets it soon.
        while self.queue and not self.paused(now) and self.fits(self.queue[0], now):
            owner = dict(self.queue.pop(0), granted=now, workers=0, started=0)
            self.owners.append(owner)
            print(f"Granted {owner['repo']} run {owner['run']} attempt {owner['attempt']} after {now - owner['created']}s"
                  + (" to an older caller" if owner["older"] else ""), flush=True)
        self.save()
        return small

    def estimate(self, now):
        """Predict when each waiting run can start: in order, and as soon as enough cores are free."""
        busy = [(self.history.remaining(owner, now), self.share(owner)) for owner in self.owners]
        start = self.paused(now)
        for entry in self.queue:
            for start in sorted({start, *(end for end, _ in busy if end > start)}):
                if sum(cores for end, cores in busy if end > start) + self.share(entry) <= self.cores:
                    break
            busy.append((start + self.history.typical(entry["repo"]), self.share(entry)))
            entry["wait"] = max(10, start)

    def answers(self, small, now):
        """Decide what each waiting run should read now. Older callers read the variable instead."""
        self.estimate(now)
        pause = self.paused(now)
        wanted = {key(entry): (entry, f"wait.{entry['wait']}") for entry in self.queue if not entry["older"]}
        ready = [owner for owner in self.owners if not owner["workers"] and not owner["older"]]
        for entry in small:
            # One at a time, so two small runs never count the same worker.
            if pause:
                wanted[key(entry)] = entry, f"wait.{pause}"
            elif now >= self.claim.get(entry["repo"], 0):
                self.claim[entry["repo"]] = now + 1
                ready.append(entry)
            else:
                wanted[key(entry)] = entry, "wait.10"
        for entry, body in self.each("Workers", lambda entry: self.workers(entry["repo"]), ready):
            if body:
                wanted[key(entry)] = entry, body
        return wanted

    def publish(self, wanted, now):
        def changed(name, body):
            if name not in self.sent:
                return True
            before, ts, _ = self.sent[name]
            if before.startswith("wait.") and body.startswith("wait."):
                expected, value = int(before[5:]) - (now - ts), int(body[5:])
                return now - ts >= RENEW + 15 or abs(expected - value) > max(15, value // 5)
            return before != body or now - ts >= RENEW

        def post(name):
            entry, body = wanted[name]
            digest = hashlib.sha256(f"{DOMAIN}\n{entry['run']}\n{entry['attempt']}\n{body}".encode()).hexdigest()
            signed = forecast["sign"](entry["repo"], now, digest)
            ref = f"{REFS}{entry['run']}/{entry['attempt']}/{now}.{body}.{signed}"
            change_ref(entry["repo"], ref, entry["sha"])
            if name in self.sent:
                self.trash[entry["repo"], self.sent[name][2]] = 0
            self.sent[name] = body, now, ref

        def remove(item):
            # A lost response may still have deleted it. Startup removes strays.
            self.trash[item] += 1
            if self.trash[item] >= 3:
                del self.trash[item]
            change_ref(*item)
            self.trash.pop(item, None)

        self.each("Answer", post, [name for name, (_, body) in wanted.items() if changed(name, body)])
        for name in set(self.sent) - set(wanted):
            self.trash[name[0], self.sent.pop(name)[2]] = 0
        self.each("Answer removal", remove, self.trash)

    def announce(self, now):
        """Report the same turn to older callers. A fresh report also shows that the Studio is online."""
        pause = self.paused(now)
        remaining = max([pause, *(self.history.remaining(owner, now) for owner in self.owners)])

        def update(repo):
            pools = signal_for(repo, self.owners, remaining)
            if pause and pools == {"idle": [0]}:
                pools = {"waiting": [min(120, max(20, pause))]}
            prior = self.published.get(repo)
            if prior and prior["pools"].keys() == pools.keys() and 0 <= now - prior["ts"] < 40:
                return
            if repo not in self.known:
                self.known[repo] = preflight(repo)
            payload = dict(v=1, repo=repo, ts=now, pools=pools)
            try:
                write(repo, TARGET if self.known[repo] else BASE, "PATCH" if self.known[repo] else "POST",
                      forecast["authenticate"](payload))
            except ERRORS:
                self.known.pop(repo, None)
                raise
            self.known[repo] = True
            self.published[repo] = payload
        self.each("Report", update, self.configs)

    def record(self, now):
        """Keep a readable copy of the queue for the operator."""
        fields = "repo", "run", "attempt", "created", "wait"
        status = dict(owners=[dict(owner) for owner in self.owners], paused=self.paused(now) > 0,
                      queue=[{name: entry[name] for name in fields} for entry in self.queue])
        if not self.status or status != self.status[1] or now - self.status[0] >= 60:
            commit(self.folder / "status.json", dict(status, ts=now))
            self.status = now, status

    def tick(self, now):
        small = self.assign(now)
        self.publish(self.answers(small, now), now)
        self.announce(now)
        self.record(now)


def allowance():
    """Compare the hourly GitHub requests left with an even pace until the reset."""
    response = subprocess.run(["gh", "api", "--hostname", "github.com", "rate_limit"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True)
    core = json.loads(response.stdout)["resources"]["core"]
    limit, remaining = number(core["limit"]), core["remaining"]
    require(type(remaining) is int and 0 <= remaining <= limit)
    until_reset = min(3600, max(60, number(core["reset"]) - int(time.time())))
    return remaining / (limit * until_reset / 3600)


def period(share):
    # Slow down rather than stop. Answers stay valid for 90 seconds.
    return 4 if share >= 0.5 else 10 if share >= 0.25 else 25


def serve(configs, folder, pools, check=False):
    private(folder, directory=True)
    with (folder / "scheduler.lock").open("a") as lock:
        private(Path(lock.name))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        studio = Studio(configs, folder, pools)
        if check:
            now = int(time.time())
            for repo in configs:
                preflight(repo)
                forecast["sign"](repo, now, "0" * 64)
                print("Verified", repo, f"with {len(studio.discover(repo, now))} active runs and {studio.workers(repo)}")
            return
        studio.collect()
        share, measured = 1, None
        while True:
            began = time.monotonic()
            delay = 15
            try:
                if measured is None or began - measured >= 120:
                    measured = began
                    share = allowance()
                studio.tick(int(time.time()))
                delay = period(share)
            except ERRORS as err:
                print(f"Shared turn unavailable ({type(err).__name__}). Existing answers expire.",
                      file=sys.stderr, flush=True)
            time.sleep(max(1, delay - (time.monotonic() - began)))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True, help="Private folder inside the fleet state directory")
    parser.add_argument("--pools", type=Path, help="Folder of pool JSON files, by default apps in the fleet state")
    parser.add_argument("--serve", action="store_true", help="Answer waiting runs continuously")
    args = parser.parse_args()
    private(args.config)
    configured = config(json.loads(args.config.read_text(), object_pairs_hook=forecast["unique"]))
    serve(configured, args.state, args.pools or args.state.parent / "apps", check=not args.serve)
