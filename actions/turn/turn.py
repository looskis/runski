"""Wait for a shared Studio's live answer, then choose a runner for each job.

The Studio answers every waiting run through short-lived, signed Git refs. This
job only reads them. It chooses hosted runners at once when the Studio is
offline or when they would finish first.
"""
import hashlib
import hmac
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "queue"))
import admit
import plan
import priority

REFS = "refs/runski/turn/"
DOMAIN = "runski-turn-v2"
# The Studio renews an answer every 25 to 40 seconds.
FRESH = 90
# While online, it also refreshes a report that this job received at its start.
ONLINE = 150
FIRST_ANSWER = 45
# Replacement workers start in about 20 seconds.
WORKERS = 90
POLL = 2
# Going to the Studio must save at least this much.
MARGIN = 20
# GitHub ends this job after 15 minutes.
LONGEST = 780


def notice(text, kind="notice"):
    print(f"::{kind} title=Studio::{text}", flush=True)


class Answers:
    """The newest valid answer to this attempt. Unchanged reads use no GitHub quota."""

    def __init__(self, env):
        self.repo, self.key, self.token = env["GITHUB_REPOSITORY"], env["QUEUE_KEY"], env["QUEUE_TOKEN"]
        self.run, self.attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
        plan.valid(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", self.repo) and re.fullmatch(plan.HEX, self.key)
                   and all(re.fullmatch(r"[1-9][0-9]{0,18}", n) for n in (self.run, self.attempt)))
        self.prefix = f"{REFS}{self.run}/{self.attempt}/"
        self.etag = self.latest = None

    def verify(self, ref, now):
        match = re.fullmatch(re.escape(self.prefix) +
                             r"([0-9]{10})\.((?:go|wait)\.[a-z0-9_.-]{1,180})\.([a-f0-9]{64})", ref)
        if not match:
            return None
        ts, body = int(match[1]), match[2]
        digest = hashlib.sha256(f"{DOMAIN}\n{self.run}\n{self.attempt}\n{body}".encode()).hexdigest()
        signed = f"runski-forecast-v1\n{self.repo}\n{ts}\n{digest}".encode()
        good = hmac.compare_digest(hmac.digest(bytes.fromhex(self.key), signed, "sha256").hex(), match[3])
        return (ts, body) if good and -15 <= now - ts <= FRESH else None

    def poll(self, now):
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
                   "User-Agent": "runski-turn", **({"If-None-Match": self.etag} if self.etag else {})}
        url = f"https://api.github.com/repos/{self.repo}/git/matching-refs/{self.prefix[5:]}"
        try:
            with build_opener(plan.NoRedirect()).open(Request(url, headers=headers), timeout=6) as response:
                rows = json.loads(response.read(262144))
                refs = [row["ref"] for row in rows]
                self.etag = response.headers.get("ETag")
        except HTTPError as error:
            error.close()  # Normally 304, unchanged.
            return
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            return
        found = [answer for answer in (self.verify(str(ref), now) for ref in refs) if answer]
        self.latest = max([*found, *([self.latest] if self.latest else [])], default=None)


def saving(tasks, pair, idle_only):
    """Seconds saved by running every main job on the Studio now, even beside its hosted jobs."""
    hosted = max(spec[2] for spec in tasks.values())
    studio = max(spec[2] if not spec[0] or name in idle_only else spec[1] for name, spec in tasks.items())
    return hosted - max(studio, pair[2] if pair else 0)


def workers(body):
    """Idle workers by pool, as reported with the turn."""
    free = {}
    for item in body.split(".")[1:]:
        if item != "none":
            pool, _, count = item.rpartition("_")
            plan.valid(re.fullmatch(plan.POOL, pool) and pool not in free and re.fullmatch(r"[1-9][0-9]?", count))
            free[pool] = int(count)
    return free


def allocate(body, tasks, pair, idle_only):
    """Place every main job, or none. Return the routes and the number of workers."""
    free = workers(body)
    slots = {pool: [0] * free.get(pool, 0) + [plan.UNKNOWN] * len(tasks) for pool, _, _ in tasks.values() if pool}
    routes, counts, delay = priority.spread(tasks, slots, pair, idle_only)
    return None if delay else (routes, sum(counts.values()))


def online(env, now):
    ts, _ = plan.forecast(env["QUEUE_TURN"], env["GITHUB_REPOSITORY"], env["QUEUE_KEY"], now, 0, ONLINE)
    return ts


def decide(env):
    """Return (routes, workers), empty when every job goes to a hosted runner."""
    began = int(time.time())
    raw = env.get("QUEUE_LIMIT") or str(LONGEST)
    plan.valid(re.fullmatch(r"[0-9]{1,3}", raw))
    limit = min(LONGEST, int(raw))
    answers = Answers(env)
    tasks, idle_only = plan.job_plan(env, studio_first=True)
    for name in sorted(name for name, spec in tasks.items() if not spec[0]):
        path = json.loads(env["QUEUE_PLAN"])[name]["pin"]["path"]
        notice(f"{name} uses a hosted runner because {path} no longer matches the Studio's prepared tools. "
               "Update its pin in this workflow after preparing them again.", "warning")
    if not any(spec[0] and name not in idle_only for name, spec in tasks.items()):
        return {}, 0
    pair = admit.share_option(env, tasks)
    gain = saving(tasks, pair, idle_only)
    try:
        online(env, began)
    except (ValueError, KeyError, TypeError, RecursionError):
        notice("The Studio is offline. Using hosted runners.")
        return {}, 0

    granted = said = None
    while True:
        now = int(time.time())
        waited = now - began
        answers.poll(now)
        if not answers.latest:
            if waited > min(FIRST_ANSWER, max(15, gain - MARGIN)):
                notice(f"No answer from the Studio after {waited}s. Using hosted runners.")
                return {}, 0
        else:
            ts, body = answers.latest
            if now - ts > FRESH:
                notice(f"The Studio stopped answering after {waited}s. Using hosted runners.")
                return {}, 0
            if body.startswith("wait."):
                granted = None
                eta = max(0, int(body[5:]) - max(0, now - ts))
                if eta > gain - MARGIN or waited + eta > limit:
                    notice(f"The Studio is busy for about {eta}s more, after {waited}s in the queue. "
                           "Hosted runners finish first.")
                    return {}, 0
                if said is None or abs(said - eta) >= 60:
                    said = eta
                    print(f"Another run has the Studio for about {eta}s more. Waiting saves up to {gain - eta}s.", flush=True)
            else:
                placed = allocate(body, tasks, pair, idle_only)
                if placed:
                    where = [", ".join(sorted(k for k, on in placed[0].items() if on is want and k != "shared"))
                             for want in (True, False)]
                    notice(f"Studio after {waited}s: {where[0]}." + (f" Hosted: {where[1]}." if where[1] else ""))
                    return placed
                if granted is None:
                    granted = now
                    print("This run has the Studio's turn. Waiting for enough idle workers.", flush=True)
                if now - granted > min(WORKERS, gain - MARGIN):
                    notice("The Studio has too few idle workers. Using hosted runners.")
                    return {}, 0
        time.sleep(POLL)


def main():
    try:
        routes, count = decide(os.environ)
    except admit.SAFE_ERRORS as exc:
        tb = exc.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        notice(f"Invalid plan or unreadable answer ({type(exc).__name__}, line {tb.tb_lineno}). Using hosted runners.",
               "warning")
        routes, count = {}, 0
    # A route names the attempt that owns it. A partial rerun keeps the old
    # output, so its jobs never wait for a worker that is already gone.
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print("routes=" + json.dumps({name: attempt for name, on in routes.items() if on}, separators=(",", ":")), file=output)
        print("workers=" + (str(count) if count else ""), file=output)


if __name__ == "__main__":
    main()
