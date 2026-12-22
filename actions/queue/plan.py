"""Choose one bounded wait for a set of parallel CI jobs on disposable workers."""
import hashlib
import hmac
import json
import os
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

UNKNOWN = 86400
MAX_AGE = 75
REPORT_MARGIN = 17
STARTUP = 12
MIN_SAVING = 15
POOL = r"[a-z0-9][a-z0-9-]{0,23}"
HEX = r"[a-f0-9]{64}"


def valid(condition):
    if not condition:
        raise ValueError("invalid input")


def unique(items):
    result = dict(items)
    valid(len(result) == len(items))
    return result


def parse(text, limit):
    valid(isinstance(text, str) and 0 < len(text) <= limit)
    result = json.loads(text, object_pairs_hook=unique)
    valid(isinstance(result, dict))
    return result


def forecast(raw, repo, key, now, after, oldest=MAX_AGE):
    data = parse(raw, 4096)
    valid(re.fullmatch(HEX, key) and set(data) == {"v", "repo", "ts", "pools", "sig"})
    valid(type(data["v"]) is int and data["v"] == 1 and data["repo"] == repo)
    ts, pools = data["ts"], data["pools"]
    valid(type(ts) is int and ts > after and -15 <= now - ts <= oldest)
    valid(isinstance(pools, dict) and 1 <= len(pools) <= 32)
    for name, slots in pools.items():
        valid(re.fullmatch(POOL, name) and isinstance(slots, list) and 1 <= len(slots) <= 64)
        valid(all(type(n) is int and 0 <= n <= UNKNOWN for n in slots) and slots == sorted(slots))
    valid(isinstance(data["sig"], str) and re.fullmatch(HEX, data["sig"]))
    digest = hashlib.sha256(json.dumps(pools, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    body = f"runski-forecast-v1\n{repo}\n{ts}\n{digest}".encode()
    valid(hmac.compare_digest(hmac.digest(bytes.fromhex(key), body, "sha256").hex(), data["sig"]))
    return ts, pools


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def matches(repo, sha, path, digest, token):
    """Read a pinned input as data. Never fetch a branch by name or run checkout code."""
    valid(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) and repo.split("/")[1] not in (".", ".."))
    valid(re.fullmatch(r"[a-f0-9]{40}", sha) and re.fullmatch(HEX, digest))
    valid(all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) and x not in (".", "..") for x in path.split("/")))
    url = f"https://api.github.com/repos/{repo}/contents/{quote(path)}?ref={sha}"
    request = Request(url, headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/vnd.github.raw+json",
                                    "User-Agent": "runski-queue"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=6) as response:
            data = response.read(1048577)
        return len(data) <= 1048576 and hashlib.sha256(data).hexdigest() == digest
    except HTTPError as error:
        error.close()
    except OSError:
        pass
    return False


def jobs(env):
    return job_plan(env, studio_first=False)[0]


def job_plan(env, *, studio_first):
    plan = parse(env["QUEUE_PLAN"], 8192)
    valid(1 <= len(plan) <= 32)
    checks = {}
    result = {}
    idle_only = set()
    fields = {"pool", "studio", "hosted", "pin"}
    if studio_first:
        fields.add("wait")
    for name, spec in plan.items():
        valid(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", name))
        valid(isinstance(spec, dict) and set(spec) <= fields)
        valid(type(spec.get("wait", True)) is bool)
        if not spec.get("wait", True):
            idle_only.add(name)
        valid(re.fullmatch(POOL, spec["pool"]))
        valid(all(type(spec[k]) is int and 1 <= spec[k] <= 86400 for k in ("studio", "hosted")))
        enabled = True
        if "pin" in spec:
            pin = spec["pin"]
            valid(isinstance(pin, dict) and set(pin) == {"path", "sha256"})
            pair = (pin["path"], pin["sha256"])
            if pair not in checks:
                valid(len(checks) < 4)
                checks[pair] = matches(env["GITHUB_REPOSITORY"], env["GITHUB_SHA"],
                                       *pair, env["QUEUE_TOKEN"])
            enabled = checks[pair]
        result[name] = (spec["pool"] if enabled else None, spec["studio"], spec["hosted"])
    return result, idle_only


def schedule(tasks, pools, age, limit):
    # ETA > 0 is only evidence for a wait. Only a reported zero can admit a job.
    estimates = {}
    for pool, slots in pools.items():
        estimates[pool] = [0 if eta == 0 else UNKNOWN if eta == UNKNOWN else
                           max(0, eta - max(0, age)) + REPORT_MARGIN for eta in slots]

    def allocation(delay):
        free = {p: sum(t <= delay for t in times) for p, times in estimates.items()}
        routes = {}
        duration = 0
        # Give a scarce slot to the job with the longest hosted tail first.
        for name in sorted(tasks, key=lambda k: -tasks[k][2]):
            pool, native, hosted = tasks[name]
            routes[name] = free.get(pool, 0) > 0
            if routes[name]:
                free[pool] -= 1
            duration = max(duration, native if routes[name] else hosted)
        return delay + (STARTUP if delay else 0) + duration, routes

    baseline, routes = allocation(0)
    candidates = {t for slots in estimates.values() for t in slots if 0 < t <= limit}
    best, wait = min([(baseline, 0)] + [(allocation(t)[0], t) for t in candidates])
    if baseline - best < MIN_SAVING:
        return 0, routes, baseline, baseline
    return wait, {}, baseline, best


def decide(env):
    after = env.get("QUEUE_AFTER", "") or "0"
    limit = env.get("QUEUE_LIMIT", "180")
    valid(re.fullmatch(r"[0-9]{1,11}", after) and re.fullmatch(r"[0-9]{1,3}", limit))
    valid(0 <= int(limit) <= 180)
    now = int(time.time())
    ts, pools = forecast(env["QUEUE_FORECAST"], env["GITHUB_REPOSITORY"], env["QUEUE_KEY"], now, int(after))
    tasks = jobs(env)
    age = int(time.time()) - ts
    valid(age <= MAX_AGE)
    delay, routes, baseline, best = schedule(tasks, pools, age, 0 if int(after) else int(limit))
    if delay:
        print(f"::notice::Waiting {delay}s for fresh capacity. Estimated completion {best}s vs {baseline}s now.",
              flush=True)
        time.sleep(delay)
        return {}, str(ts)
    print("::notice::" + ", ".join(name + ("=runski" if pick else "=hosted")
                                    for name, pick in routes.items()))
    return routes, ""


def main():
    try:
        routes, retry = decide(os.environ)
    except (KeyError, ValueError, TypeError, OSError, RecursionError):
        print("::warning::Missing, invalid or stale forecast or plan. Using the original runners.")
        routes, retry = {}, ""
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print("routes=" + json.dumps(routes, separators=(",", ":")), file=output)
        print("retry=" + retry, file=output)


if __name__ == "__main__":
    main()
