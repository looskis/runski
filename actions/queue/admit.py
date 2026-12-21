"""Cooperative pool reservations for the serialized, hosted routing workflow."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from http.client import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan
import reservations

SAFE_ERRORS = (ValueError, KeyError, OSError, RecursionError, TypeError, HTTPException)


def share_option(env, tasks):
    """Opt in to pairing two specific jobs only on a reviewed source layout."""
    raw = env.get("QUEUE_SHARE", "")
    if not raw:
        return None
    option = plan.parse(raw, 2048)
    plan.valid(set(option) == {"job", "with", "seconds", "pins"})
    job, other, seconds = option["job"], option["with"], option["seconds"]
    plan.valid(job != other and job in tasks and other in tasks and "shared" not in tasks)
    plan.valid(type(seconds) is int and 1 <= seconds <= 86400)
    pins = option["pins"]
    plan.valid(isinstance(pins, dict) and 1 <= len(pins) <= 3)
    if not tasks[job][0] or tasks[job][0] != tasks[other][0]:
        return None
    if not all(plan.matches(env["GITHUB_REPOSITORY"], env["GITHUB_SHA"], path, digest,
                            env["QUEUE_TOKEN"]) for path, digest in pins.items()):
        return None
    return job, other, max(seconds, tasks[job][1], tasks[other][1])


def available(pools, claims):
    # Never convert a forecast into an actual grant. Pending claims hold back
    # idle counts until the one-job VM has time to accept its assignment.
    result = {pool: list(slots) for pool, slots in pools.items()}
    for claim in claims:
        for pool, count in claim["counts"].items():
            slots = result.get(pool, [])
            for _ in range(count):
                if 0 not in slots:
                    break
                slots[slots.index(0)] = plan.UNKNOWN
    return result


def choose(tasks, pools, age, limit, pair=None):
    """Minimize the parallel finish, then fallback count, then guest sharing."""
    times = {name: [t if t in (0, plan.UNKNOWN) else max(0, t - max(age, 0)) + plan.REPORT_MARGIN
                    for t in slots] for name, slots in pools.items()}
    candidates = {t for slots in times.values() for t in slots if 0 < t <= limit}

    def dispatch(delay, shared):
        free = {name: sum(t <= delay for t in slots) for name, slots in times.items()}
        native = {}
        if shared:
            job, other, cost = pair
            pool = tasks[job][0]
            if free.get(pool, 0) < 1:
                return None
            free[pool] -= 1
            native[job] = native[other] = cost
        for name in sorted(tasks, key=lambda k: -tasks[k][2]):
            pool, duration, _ = tasks[name]
            if name not in native and free.get(pool, 0):
                free[pool] -= 1
                native[name] = duration
        finish = max(native.get(k, spec[2]) for k, spec in tasks.items())
        duration = delay + (plan.STARTUP if delay else 0) + finish
        routes = {k: k in native for k in tasks}
        if pair:
            routes["shared"] = shared
        counts = Counter(tasks[k][0] for k in native)
        if shared:
            counts[tasks[pair[0]][0]] -= 1
        return (duration, len(tasks) - len(native), shared, delay), routes, dict(counts)

    def best(delay):
        choices = [dispatch(delay, False)]
        if pair:
            packed = dispatch(delay, True)
            if packed:
                choices.append(packed)
        return min(choices, key=lambda result: result[0])

    immediate = best(0)
    future = min([immediate] + [best(t) for t in candidates], key=lambda result: result[0])
    if immediate[0][0] - future[0][0] >= plan.MIN_SAVING:
        return future[0][3], {}, {}, immediate[0][0], future[0][0]
    return 0, immediate[1], immediate[2], immediate[0][0], immediate[0][0]


def allocate(env):
    after = env.get("QUEUE_AFTER") or "0"
    limit = env.get("QUEUE_LIMIT", "180")
    plan.valid(re.fullmatch(r"[0-9]{1,11}", after) and re.fullmatch(r"[0-9]{1,3}", limit))
    plan.valid(0 <= int(limit) <= 180)
    ts, pools = plan.forecast(env["QUEUE_FORECAST"], env["GITHUB_REPOSITORY"],
                              env["QUEUE_KEY"], int(time.time()), int(after))
    tasks = plan.jobs(env)
    pair = share_option(env, tasks)
    claims = reservations.reservations(env, int(time.time()))
    now = int(time.time())
    plan.valid(-15 <= now - ts <= plan.MAX_AGE)
    free = available(pools, claims)
    delay, routes, counts, baseline, best = choose(tasks, free, now - ts,
                                                   0 if int(after) else int(limit), pair)
    if claims:
        print(f"::notice::Accounting for {len(claims)} recent reservations.")
    if delay:
        print(f"::notice::Waiting {delay}s to recheck. Estimated finish {best}s vs {baseline}s now.", flush=True)
        time.sleep(delay)
        return {"retry": str(ts)}
    if not counts:
        print("::notice::No available slots. Using the original runners.")
        return {}
    return propose(env, counts, routes, now)


def propose(env, counts, routes, now):
    name = reservations.hold(env, counts, now)
    # The signed name is the receipt. No source, token or build output is uploaded.
    with tempfile.NamedTemporaryFile(delete=False, mode="w", prefix="runski-",
                                    dir=env["RUNNER_TEMP"]) as stamp:
        stamp.write("Temporary CI worker reservation\n")
    print(f"::notice::Proposed reservations {counts}, parallel pair {routes.get('shared', False)}.")
    return {"receipt": name, "file": stamp.name,
            "candidate": json.dumps(routes, separators=(",", ":"))}


def confirm(env):
    """Don't announce a self-hosted destination before the next caller can see our hold."""
    expected = env["QUEUE_RECEIPT"]
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        now = int(time.time())
        for claim in reservations.reservations(env, now, include_self=True):
            if (claim["name"] == expected and claim["run"] == int(env["GITHUB_RUN_ID"])
                    and claim["attempt"] == int(env["GITHUB_RUN_ATTEMPT"]) and now - claim["ts"] <= 35):
                # The upload and final artifact listing can outlive a fresh turn.
                checked = int(time.time())
                plan.valid(-15 <= checked - claim["ts"] <= 35)
                plan.forecast(env["QUEUE_FORECAST"], env["GITHUB_REPOSITORY"],
                              env["QUEUE_KEY"], checked, 0)
                shared = env.get("QUEUE_SHARED_TURN", "false")
                plan.valid(shared in ("true", "false"))
                if shared == "true":
                    plan.valid(env["GITHUB_RUN_ATTEMPT"] == "1")
                    _, turn = plan.forecast(env["QUEUE_TURN"], env["GITHUB_REPOSITORY"],
                                            env["QUEUE_KEY"], checked, 0)
                    plan.valid(turn == {"turn-" + env["GITHUB_RUN_ID"]: [0]})
                routes = plan.parse(env["QUEUE_CANDIDATE"], 4096)
                plan.valid(all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", k) and type(v) is bool
                               for k, v in routes.items()))
                print("::notice::Reservation confirmed. " + json.dumps(routes, sort_keys=True))
                return {"routes": json.dumps(routes, separators=(",", ":"))}
    raise ValueError("reservation unconfirmed")


def main():
    try:
        result = confirm(os.environ) if sys.argv[1:] == ["confirm"] else allocate(os.environ)
    except SAFE_ERRORS:
        result = {}
        print("::warning::Reservation or forecast unavailable. Using the original runners.")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        for key, value in result.items():
            print(f"{key}={value}", file=output)


if __name__ == "__main__":
    main()
