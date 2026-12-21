"""Studio-first admission. Each pass uses one fresh, signed environment report."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admit
import order
import plan
import reservations

CEILING = 600
PASSES = 6
POLL = 15
RECHECK = 135
LAST_DISPATCH = plan.STARTUP + plan.REPORT_MARGIN
# The publisher normally refreshes after 45 seconds, on a 15-second poll.
REPORT_CYCLE = 60
# Leave time for the shared coordinator to observe a new run on its next poll.
TURN_RECHECK = 18


def spread(tasks, free, pair=None, idle_only=frozenset()):
    """Use separate guests when possible and the reviewed pair only when needed."""
    plan.valid(all(pool in free for pool, _, _ in tasks.values() if pool))
    demand = Counter(pool for name, (pool, _, _) in tasks.items() if pool and name not in idle_only)
    sharing = False
    if pair:
        a, b, _ = pair
        plan.valid(a not in idle_only and b not in idle_only)
        pool = tasks[a][0]
        if free[pool].count(0) < demand[pool]:
            demand[pool] -= 1
            sharing = True
    delay = 0
    for pool, count in demand.items():
        if len(free[pool]) < count:
            raise ValueError("impossible pool request")
        delay = max(delay, sorted(free[pool])[count-1])
    routes = {key: bool(pool) and key not in idle_only for key, (pool, _, _) in tasks.items()}
    # A short companion job can use spare idle capacity or start on its
    # hosted runner alongside the main job. Never displace a waiting job.
    for name in sorted(idle_only, key=lambda k: (-tasks[k][2], k)):
        pool = tasks[name][0]
        if pool and demand[pool] < free[pool].count(0):
            routes[name] = True
            demand[pool] += 1
    if pair:
        routes["shared"] = sharing
    return routes, dict(demand), delay


def wait_limit(env):
    raw = env.get("QUEUE_LIMIT", "600")
    plan.valid(re.fullmatch(r"[0-9]{1,3}", raw) and int(raw) <= CEILING)
    return int(raw)


def handoff_seconds(env):
    raw = env.get("QUEUE_HANDOFF_SECONDS", "0")
    plan.valid(re.fullmatch(r"[0-9]{1,2}", raw) and int(raw) <= 60)
    return int(raw)


def shared_turn(env, began, now, attempt):
    """Return the authenticated timestamp and seconds to wait (zero for this run)."""
    issued, state = plan.forecast(env["QUEUE_TURN"], env["GITHUB_REPOSITORY"],
                                  env["QUEUE_KEY"], now, 0)
    plan.valid(len(state) == 1)
    name, values = next(iter(state.items()))
    if name == "waiting":
        plan.valid(len(values) == 1 and 1 <= values[0] <= 120)
        return issued, max(TURN_RECHECK, values[0] - max(0, now - issued))
    plan.valid(values == [0])
    if name == "idle":
        return issued, TURN_RECHECK
    plan.valid(re.fullmatch(r"turn-[1-9][0-9]{0,18}", name))
    if name != "turn-" + env["GITHUB_RUN_ID"]:
        return issued, TURN_RECHECK if attempt == 1 else REPORT_CYCLE
    plan.valid(issued >= began - 1)
    return issued, 0


def retry(older, eta, now, deadline, attempt, ts, expected=None, began=None, handoff=0, turn_delay=0, owner=False):
    """The time limit is shared by every pass, including time already queued."""
    budget = max(0, deadline - now)
    if budget <= plan.STARTUP or attempt >= PASSES:
        print("::notice::Studio wait budget exhausted. Using original runners.")
        return {}
    # Don't sleep while holding the reservation lock. Last pause uses
    # the remaining budget, earlier retries reserve time for a fresh job.
    pauses_left = PASSES - attempt
    remaining = budget - min(LAST_DISPATCH, max(plan.STARTUP, budget // 3))
    if turn_delay:
        seconds = turn_delay
    elif older and handoff:
        # Keep polling this run outside the admission lock. A fixed recheck
        # can dispatch a selector just before the old worker is replaced.
        seconds = remaining
    elif older or eta == plan.UNKNOWN:
        seconds = RECHECK if older else 60
    else:
        seconds = min(RECHECK, max(45, eta - max(0, now - ts) + plan.REPORT_MARGIN))
    if not older and eta != plan.UNKNOWN and expected is not None:
        estimate = max(0, eta - max(0, now - ts))
        if attempt == 1 and estimate + plan.REPORT_MARGIN < 45:
            seconds = max(25, estimate + plan.REPORT_MARGIN)
        if attempt <= 2 and estimate > max(RECHECK, expected + plan.REPORT_MARGIN):
            # A full job estimate can outlive a short build. Include time
            # already spent starting the pause and next hosted selector.
            used = now - began if began is not None else 0
            cap = 60 if attempt == 1 else max(45, min(75, RECHECK - used))
            seconds = min(seconds, cap)
    # Capacity retries spread out their last passes. A shared turn has its
    # own release estimate. Stretching it to fill the budget can leave the
    # entire host idle for minutes after a short predecessor finishes, or
    # while this run already holds the turn.
    if not turn_delay and not owner:
        seconds = max(seconds, remaining - 180 * (pauses_left - 1))
    seconds = min(remaining, seconds)
    wake = now + seconds
    reason = "shared Studio turn" if turn_delay else f"earlier run {older}" if older else "worker replenishment"
    print(f"::notice::Waiting for {reason}, up to {seconds}s this pass. {budget}s left in total.")
    return {"retry": json.dumps([wake, deadline, ts, older], separators=(",", ":"))}


def ticket(value):
    data = json.loads(value)
    plan.valid(isinstance(data, list) and len(data) == 4 and
               all(type(v) is int and 0 <= v < 10**20 for v in data))
    wake, deadline, ts, _ = data
    plan.valid(0 < ts <= deadline + 15 and 0 < wake <= deadline and deadline < 10**11)
    return data


def pause(env):
    """Wait outside the admission lock and wake early if the prior run finishes."""
    wake, deadline, _, older = ticket(env["QUEUE_TICKET"])
    handoff = handoff_seconds(env)
    caller_start = deadline - wait_limit(env) if handoff else None
    now = int(time.time())
    plan.valid(deadline <= now + CEILING + 15)
    print(f"::notice::Waiting up to {max(0, wake - now)}s outside the admission lock.", flush=True)
    while now < wake:
        if older:
            active, finished = query("Predecessor", lambda: order.predecessor(env, older, caller_start))
            if not active:
                # Count time already spent polling toward the handoff. The
                # timestamp only schedules a refresh, never authorizes a job.
                now = int(time.time())
                if handoff and finished is not None:
                    delay = min(wake - now, handoff - max(0, now - finished))
                    if delay > 0:
                        print(f"::notice::Waiting {delay}s for the replacement worker report.", flush=True)
                        time.sleep(delay)
                print("::notice::Previous workflow cleared. Rechecking signed capacity.")
                break
        now = int(time.time())
        time.sleep(max(0, min(POLL if older else RECHECK, wake - now)))
        now = int(time.time())
    return {"ready": "true"}


def query(stage, read):
    # During dispatch GitHub may expose the status transition before
    # updating the matching run list or its count. Retry only reads.
    for delay in (0, 2, 4):
        if delay:
            time.sleep(delay)
        try:
            return read()
        except admit.SAFE_ERRORS as exc:
            # Only report code locations. Response bodies may contain private data.
            tb = exc.__traceback__
            while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename.endswith(".py"):
                tb = tb.tb_next
            print(f"::notice::{stage} read unavailable ({type(exc).__name__}, line {tb.tb_lineno}).", flush=True)
    raise ValueError("queue metadata unavailable")


def allocate(env):
    step = env.get("QUEUE_PASS", "1")
    plan.valid(re.fullmatch(r"[1-6]", step) and env["QUEUE_SERIAL"] in ("true", "false"))
    require_new = env.get("QUEUE_REQUIRE_NEW_REPORT", "false")
    plan.valid(require_new in ("true", "false"))
    shared = env.get("QUEUE_SHARED_TURN", "false")
    plan.valid(shared in ("true", "false"))
    if shared == "true" and env["GITHUB_RUN_ATTEMPT"] != "1":
        return {}
    limit, attempt = wait_limit(env), int(step)
    handoff = handoff_seconds(env)
    now = int(time.time())
    ts, pools = plan.forecast(env["QUEUE_FORECAST"], env["GITHUB_REPOSITORY"], env["QUEUE_KEY"], now, 0)
    # The Studio orders all participating runs. Only read our own run here,
    # so an earlier GitHub-hosted retry cannot block a free Studio.
    ordering = dict(env, QUEUE_SERIAL="false") if shared == "true" else env
    began, older = query("Workflow order", lambda: order.position(ordering, int(time.time())))
    deadline = began + limit
    if attempt > 1:
        _, original, last, _ = ticket(env["QUEUE_TICKET"])
        plan.valid(original == deadline and ts >= last)

    if shared == "true":
        now = int(time.time())
        issued, delay = shared_turn(env, began, now, attempt)
        if delay:
            return retry(0, 0, now, deadline, attempt, ts, turn_delay=delay)

    # A coordinator can go offline right after publishing an idle report.
    # Wait outside the admission lock for one new environment snapshot.
    # Never use a ticket or an earlier attempt as proof the host is online.
    if require_new == "true" and ts <= began:
        now = int(time.time())
        # An early turn recheck can precede the normal capacity refresh.
        if (attempt >= PASSES or deadline - now <= plan.STARTUP or
                (attempt > 1 and (shared == "false" or now >= ts + REPORT_CYCLE))):
            print("::notice::No report newer than this attempt. Using original runners.")
            return {}
        wake = min(deadline - plan.STARTUP, max(now, ts + REPORT_CYCLE))
        print("::notice::Rechecking for a signed report newer than this attempt.")
        return {"retry": json.dumps([wake, deadline, ts, 0], separators=(",", ":"))}
    if attempt > 1 and shared == "false":
        # The previous run may finish before the environment refreshes.
        if ts == last and not older:
            return retry(older, 45, int(time.time()), deadline, attempt, ts)
    if older:
        return retry(older, 0, int(time.time()), deadline, attempt, ts, handoff=handoff)
    tasks, idle_only = plan.job_plan(env, studio_first=True)
    pair = admit.share_option(env, tasks)
    claims = query("Reservations", lambda: reservations.reservations(env, int(time.time())))
    now = int(time.time())
    plan.valid(-15 <= now - ts <= plan.MAX_AGE)
    if shared == "true":
        plan.valid(-15 <= now - issued <= plan.MAX_AGE)
    free = admit.available(pools, claims)
    routes, counts, eta = spread(tasks, free, pair, idle_only)
    if not counts or (limit and now >= deadline):
        return {}
    if eta:
        expected = max(duration for key, (pool, duration, _) in tasks.items()
                       if pool and key not in idle_only)
        return retry(0, eta, now, deadline, attempt, ts, expected, began, owner=shared == "true")
    return admit.propose(env, counts, routes, now)


def main():
    try:
        result = pause(os.environ) if sys.argv[1:] == ["pause"] else allocate(os.environ)
    except admit.SAFE_ERRORS as exc:
        result = {}
        tb = exc.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        print(f"::warning::Queue or signed capacity unavailable ({type(exc).__name__}, line {tb.tb_lineno}). Using original runners.")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        for key, value in result.items():
            print(f"{key}={value}", file=out)


if __name__ == "__main__":
    main()
