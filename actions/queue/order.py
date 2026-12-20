"""Order live runs of the caller workflow. Only the Actions read API is used."""
from datetime import datetime
from http.client import HTTPException
import json
import re
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Query pre-execution states first, then running workflows. An older run that
# starts during the scan should still be visible in the last query. Status
# filters also find reruns of old commits without an arbitrary creation cutoff.
ACTIVE = ("requested", "waiting", "pending", "queued", "in_progress")
EVENTS = ("push", "pull_request", "workflow_dispatch")
PAGE = 100
MAX_PAGES = 3
MAX_BYTES = 4 * 1024 * 1024


def require(ok):
    if not ok:
        raise ValueError("Invalid workflow queue metadata")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _context(env):
    repo, token = env.get("GITHUB_REPOSITORY"), env.get("QUEUE_TOKEN")
    require(isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            and repo.split("/")[1] not in (".", "..")
            and isinstance(token, str) and re.fullmatch(r"[!-~]+", token))
    return repo, token


def _read(repo, token, path):
    request = Request(f"https://api.github.com/repos/{repo}/actions/{path}", headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "runski-workflow-order",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=4) as response:
            raw = response.read(MAX_BYTES + 1)
        require(len(raw) <= MAX_BYTES)
        data = json.loads(raw)
        require(isinstance(data, dict))
        return data
    except HTTPError as error:
        error.close()
    except (HTTPException, OSError, ValueError, RecursionError):
        pass
    raise ValueError("Workflow queue unavailable")


def _id(value):
    require(type(value) is int and 0 < value < 10**20)
    return value


def _number(env, name):
    value = env.get(name)
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value))
    return int(value)


def _at(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", value))
    try:
        ts = int(datetime.fromisoformat(value[:-1] + "+00:00").timestamp())
    except (ValueError, OSError, OverflowError):
        raise ValueError("Invalid workflow timestamp") from None
    require(ts > 0)
    return ts


def _started(row):
    created = _at(row.get("created_at"))
    started = row.get("run_started_at")
    if _id(row.get("run_attempt")) == 1 or started is None:
        return created
    attempt = _at(started)
    require(attempt >= created)
    return attempt


def _eligible(row, repo):
    require(isinstance(row, dict) and isinstance(row.get("repository"), dict)
            and row["repository"].get("full_name") == repo)
    if row.get("event") not in EVENTS or row.get("status") not in ACTIVE or row.get("conclusion") is not None:
        return False
    head = row.get("head_repository")
    actor = row.get("actor")
    return (isinstance(head, dict) and head.get("full_name") == repo
            and isinstance(actor, dict) and isinstance(actor.get("login"), str)
            and actor["login"] and actor["login"].lower() != "dependabot[bot]")


def _list(repo, token, workflow, status):
    total = None
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        data = _read(repo, token, f"workflows/{workflow}/runs?status={status}&per_page={PAGE}&page={page}")
        count, rows = data.get("total_count"), data.get("workflow_runs")
        require(type(count) is int and 0 <= count <= PAGE * MAX_PAGES and isinstance(rows, list))
        if total is None:
            total = count
        require(total == count and len(rows) == min(PAGE, total - len(seen)))
        for row in rows:
            require(isinstance(row, dict) and _id(row.get("workflow_id")) == workflow)
            run = _id(row.get("id"))
            require(run not in seen)
            seen.add(run)
            yield run, row
        if len(seen) == total:
            return
    raise ValueError("Workflow queue exceeds scan limit")


def _abandoned(row, repo, token, now):
    """An old queue entry with no jobs can survive long after the PR was closed."""
    def stale(record):
        return (record.get("status") == "queued" and "updated_at" in record
                and now - max(_started(record), _at(record["updated_at"])) >= 3600)

    if not stale(row):
        return False
    run = _id(row["id"])
    current = _read(repo, token, f"runs/{run}")
    require(_id(current.get("id")) == run and current.get("workflow_id") == row["workflow_id"])
    if current.get("status") == "completed":
        return True
    require(_eligible(current, repo))
    if not stale(current) or current["run_attempt"] != row["run_attempt"]:
        return False
    attempt = _id(current["run_attempt"])
    jobs = _read(repo, token, f"runs/{run}/attempts/{attempt}/jobs?per_page=1")
    total = jobs.get("total_count")
    require(type(total) is int and total >= 0 and isinstance(jobs.get("jobs"), list)
            and len(jobs["jobs"]) == min(1, total))
    if total == 0:
        print(f"::notice::Ignoring stale queued attempt {run}/{attempt} with no jobs.")
        return True
    return False


def position(env, now):
    """Return this attempt's starting epoch and the oldest eligible predecessor ID, or zero."""
    repo, token = _context(env)
    run = _number(env, "GITHUB_RUN_ID")
    attempt = _number(env, "GITHUB_RUN_ATTEMPT")
    serial = env.get("QUEUE_SERIAL")
    require(serial in ("true", "false") and type(now) is int and now > 0)
    row = _read(repo, token, f"runs/{run}")
    require(_id(row.get("id")) == run and _id(row.get("run_attempt")) == attempt and _eligible(row, repo))
    start = _started(row)
    require(start <= now + 15)
    if serial == "false":
        return start, 0
    workflow = _id(row.get("workflow_id"))
    first = (start, run)
    for status in ACTIVE:
        for other, row in _list(repo, token, workflow, status):
            if other != run and _eligible(row, repo) and not _abandoned(row, repo, token, now):
                first = min(first, (_started(row), other))
    return start, first[1] if first[1] != run else 0


def predecessor(env, run_id, caller_start=None):
    """Return (active, completion timestamp). Only a new selector can grant a slot."""
    repo, token = _context(env)
    row = _read(repo, token, f"runs/{_id(run_id)}")
    require(_id(row.get("id")) == run_id)
    active = bool(_eligible(row, repo) and not _abandoned(row, repo, token, int(time.time())))
    # A rerun can replace a completed attempt between polls, keeping the
    # same ID but now queued behind us. Let admission rescan the order.
    if active and caller_start is not None:
        active = (_started(row), run_id) < (caller_start, _number(env, "GITHUB_RUN_ID"))
    finished = None
    if caller_start is not None and row.get("status") == "completed" and row.get("updated_at") is not None:
        finished = _at(row["updated_at"])
    return active, finished
