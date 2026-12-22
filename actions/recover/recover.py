"""Recover one test-only workflow after GitHub reports loss of its runner.

Run only in a trusted, checkout-free job. Fetch metadata from fixed GitHub
endpoints. Never fetch a candidate tree, job log, artifact, or event-supplied URL.
"""
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
import re
import sys
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


# The one waiting job of studio-queue.yml, or a selector of an older router.
SELECTOR = re.compile(r"Studio (first|selective) attempt / (?:turn|(?:initial|retry[1-5]) / select)")
GUEST = re.compile(r"([a-z0-9][a-z0-9-]{0,23})\.[a-f0-9]{20}")
MAX_BYTES = 4 * 1024 * 1024
POOL = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
# GitHub's own words for a hosted runner that it stopped, lost or never started,
# and for a service container that it could not download before the first step.
HOSTED = re.compile(r"(?:The operation was canceled\.|The runner has received a shutdown signal\..{0,400}|"
                    r"The hosted runner(?:: [\w .-]{1,80})? lost communication with the server\..{0,400}|"
                    r"The job was not acquired by Runner of type hosted even after multiple attempts\.?)", re.S)
SERVICES = re.compile(r"Docker pull failed with exit code [0-9]{1,3}\.?")
GENERIC = {"linux", "macos", "arm64", "self-hosted", "runski-linux", "runski-macos",
           "runski-linux-arm64", "runski-macos-arm64", "runski-rust", "runski-web", "runski-rosetta"}


class Skip(Exception):
    """An expected reason to leave the original result in place."""


def require(condition, reason):
    if not condition:
        raise Skip(reason)


def number(value):
    require(type(value) is int and 0 < value < 10**20, "Invalid GitHub identifier")
    return value


def decimal(text):
    require(re.fullmatch(r"[1-9][0-9]{0,19}", text), "Invalid numeric input")
    return int(text)


def mapping(raw):
    def unique(items):
        obj = dict(items)
        require(len(obj) == len(items), "Duplicate recovery mapping")
        return obj

    require(0 < len(raw) <= 4096, "Invalid recovery mapping length")
    obj = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(obj, dict) and len(obj) <= 32, "Invalid recovery mapping")
    return obj


@dataclass(frozen=True)
class Policy:
    retry: str = "full"
    main_push: bool = False
    hosted: bool = False
    aliases: dict = field(default_factory=dict)
    checks: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env):
        retry = env.get("RECOVERY_RETRY", "full")
        push = env.get("RECOVERY_MAIN_PUSH", "false")
        hosted = env.get("RECOVERY_HOSTED", "false")
        require(retry in ("full", "failed") and {push, hosted} <= {"true", "false"}, "Invalid retry options")
        aliases = mapping(env.get("RECOVERY_ALIASES", "{}"))
        require(all(POOL.fullmatch(k) and isinstance(v, str) and ALIAS.fullmatch(v)
                    and v not in GENERIC and not v.startswith("runski-lease-") for k, v in aliases.items())
                and len(set(aliases.values())) == len(aliases), "Invalid pool aliases")
        checks = mapping(env.get("RECOVERY_CHECKS", "{}"))
        for gate, parents in checks.items():
            require(0 < len(gate) <= 128 and isinstance(parents, list) and 1 <= len(parents) <= 16
                    and all(isinstance(p, str) and 0 < len(p) <= 128 and p not in checks for p in parents),
                    "Invalid dependent check")
        return cls(retry, push == "true", hosted == "true", aliases, checks)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class GitHub:
    def __init__(self, repo, token):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
                and repo.split("/")[1] not in (".", "..") and token, "Invalid repository or missing token")
        self.base = "https://api.github.com/repos/" + repo
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                        "User-Agent": "runski-workflow-recovery"}

    def get(self, path):
        req = Request(self.base + path, headers=self.headers)
        for delay in (0, 2, 5):
            if delay:
                time.sleep(delay)
            try:
                with build_opener(NoRedirect()).open(req, timeout=10) as response:
                    data = response.read(MAX_BYTES + 1)
                    require(len(data) <= MAX_BYTES, "Incomplete GitHub metadata")
                    return json.loads(data)
            except HTTPError as error:
                error.close()
                if error.code < 500:
                    raise
            except (OSError, HTTPException):
                pass
        raise OSError("GitHub read unavailable")

    def rerun(self, run_id, retry="full"):
        # Retrying a write after an ambiguous transport failure could enqueue
        # an extra attempt. Let GitHub surface the error to the operator.
        endpoint = {"full": "rerun", "failed": "rerun-failed-jobs"}[retry]
        path = f"/actions/runs/{number(run_id)}/{endpoint}"
        req = Request(self.base + path, headers=self.headers, method="POST", data=b"")
        with build_opener(NoRedirect()).open(req, timeout=12) as response:
            if response.status != 201:
                raise OSError("Rerun not confirmed")


def same_repo(obj, repo, rid):
    return (isinstance(obj, dict) and obj.get("full_name") == repo and obj.get("id") == rid
            and obj.get("private") is True)


def source(run, repo, rid, workflow, target, policy):
    require(number(run["id"]) == target and run["status"] == "completed"
            and run["conclusion"] == "failure" and number(run["run_attempt"]) == 1,
            "Only a failed, completed first attempt is eligible")
    require(run["path"] == workflow["path"] and run["workflow_id"] == workflow["id"]
            and (run["event"] in ("pull_request", "workflow_dispatch")
                 or (policy.main_push and run["event"] == "push" and run["head_branch"] == "main")),
            "Unrelated workflow or event")
    require(all(same_repo(run[k], repo, rid) for k in ("repository", "head_repository")),
            "Foreign or unavailable source repository")
    actor = run["actor"]["login"]
    require(actor and actor.lower() != "dependabot[bot]", "Ineligible actor")
    sha, branch = run["head_sha"], run["head_branch"]
    require(re.fullmatch(r"[0-9a-f]{40}", sha) and branch and len(branch) <= 255,
            "Missing commit or branch")
    if run["event"] == "pull_request":
        pulls = run["pull_requests"]
        require(isinstance(pulls, list) and len(pulls) <= 1, "Ambiguous pull request")
        return sha, branch, number(pulls[0]["number"]) if pulls else 0
    return sha, branch, None


def check_tip(api, identity, repo, rid, run):
    sha, branch, pr = identity
    if pr is not None:
        def when(value):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))

        created = when(run["created_at"])
        # When GitHub omits the PR number, check even closed PRs from this
        # branch. A second PR to another base may have outlived this run's PR.
        if not pr:
            head = quote(repo.split("/")[0] + ":" + branch, safe="")
            history = api.get(f"/pulls?state=all&head={head}&per_page=20")
            require(isinstance(history, list) and len(history) < 20, "Incomplete PR history")
            matches = [p for p in history if when(p["created_at"]) <= created
                       and (p["closed_at"] is None or when(p["closed_at"]) >= created)]
            require(len(matches) == 1 and matches[0]["state"] == "open", "Cannot identify a single open PR")
            pr = number(matches[0]["number"])
        item = api.get(f"/pulls/{pr}")
        require(item["number"] == pr and item["state"] == "open" and item["merged_at"] is None
                and when(item["created_at"]) <= created
                and item["head"]["ref"] == branch and item["head"]["sha"] == sha
                and all(same_repo(item[k]["repo"], repo, rid) for k in ("head", "base"))
                and item["user"]["login"].lower() != "dependabot[bot]", "PR closed, replaced or moved")
    else:
        require(all(part not in ("", ".", "..") for part in branch.split("/")), "Invalid branch")
        item = api.get("/git/ref/heads/" + quote(branch, safe="/"))
        require(item["ref"] == "refs/heads/" + branch and item["object"]["type"] == "commit",
                "Invalid branch reference")
        head = item["object"]["sha"]
        if head != sha:
            # Some merge gates require a verdict for every commit on main.
            # A dispatch must still be current. A force-pushed commit is stale.
            require(run["event"] == "push" and re.fullmatch(r"[0-9a-f]{40}", head), "Branch moved")
            diff = api.get(f"/compare/{sha}...{head}?per_page=1")
            require(diff["status"] == "ahead" and diff["merge_base_commit"]["sha"] == sha,
                    "Commit no longer on main")


def lost_worker(api, job, policy):
    name = job["runner_name"]
    match = GUEST.fullmatch(name or "")
    labels = {s.lower() for s in job["labels"]}
    require(match and number(job["runner_id"]), "Missing Runski worker identity")
    platform = labels & {"linux", "macos"}
    require(len(platform) == 1, "Ambiguous worker platform")
    os_name = platform.pop()
    pool_label = policy.aliases.get(match[1], match[1])
    require({"self-hosted", "arm64", f"runski-{os_name}-arm64", pool_label} <= labels
            and not labels.intersection({"x64", "windows", "runski-macos-arm64" if os_name == "linux"
                                         else "runski-linux-arm64"}), "Failure outside a Runski pool")
    check = number(job["id"])
    require(job["check_run_url"] == api.base + f"/check-runs/{check}", "Unexpected check run")
    # A failed job that lost its runner mid-step has an unfinished step in
    # GitHub's job record. Do not retry a previous failed test on the same VM.
    steps = job["steps"]
    require(any(s["status"] == "in_progress" and s["conclusion"] is None for s in steps)
            and all(s["conclusion"] in (None, "skipped", "success") for s in steps),
            "No interrupted step or another step already failed")
    notes = api.get(f"/check-runs/{check}/annotations?per_page=100")
    require(isinstance(notes, list) and len(notes) < 100, "Incomplete check annotations")
    failures = [a for a in notes if a["annotation_level"] == "failure"]
    require(failures and all(disconnect(a, name) for a in failures),
            "The failure is not exclusively a runner disconnect")


def lost_hosted(api, job):
    check = number(job["id"])
    require(job["check_run_url"] == api.base + f"/check-runs/{check}", "Unexpected check run")
    # A runner that GitHub stopped leaves a cancelled or unfinished step. A failed
    # step may only be the service containers, which start before the job's own steps.
    steps = job["steps"]
    stopped = [s for s in steps if s["conclusion"] not in ("skipped", "success", None)]
    services = any(s["conclusion"] == "failure" for s in stopped)
    require(all(s["conclusion"] == "cancelled" or s["name"] == "Initialize containers" for s in stopped)
            and (stopped or not steps or any(s["status"] == "in_progress" for s in steps)),
            "A step of a hosted job failed")
    notes = api.get(f"/check-runs/{check}/annotations?per_page=100")
    require(isinstance(notes, list) and len(notes) < 100, "Incomplete check annotations")
    failures = [a for a in notes if a["annotation_level"] == "failure"]
    require(failures and all(a.get("path") == ".github" and not a.get("title")
                             and (HOSTED.fullmatch(a["message"]) or services and SERVICES.fullmatch(a["message"]))
                             for a in failures), "The failure is not exclusively a lost hosted runner")


def disconnect(note, name):
    # Match GitHub's runner diagnostic, never test output or generic timeouts.
    text = note["message"]
    return (note.get("path") == ".github" and not note.get("title")
            and note.get("start_line") == note.get("end_line") == 1 and
            (text.startswith(f"The self-hosted runner: {name} lost communication with the server.")
             or text.startswith("The self-hosted runner lost communication with the server.")))


def check_dependent(job, parents, lost):
    # Only allow a named, hosted result check explicitly reporting the loss
    # of its prerequisite. A failure of its actual proof step still vetoes.
    steps = job["steps"]
    require(job["labels"] in (["ubuntu-slim"], ["ubuntu-latest"])
            and any(parent in lost for parent in parents)
            and all(s["status"] == "completed" and s["conclusion"] in ("success", "failure", "skipped")
                    for s in steps)
            and [s["name"] for s in steps if s["conclusion"] == "failure"] == ["Report failed prerequisite"],
            "Independent or ambiguous result check failure")


def recover(api, repo, rid, filename, run_id, policy=None):
    policy = policy or Policy()
    require(re.fullmatch(r"[a-zA-Z0-9_-]+\.ya?ml", filename), "Invalid workflow file")
    workflow = api.get("/actions/workflows/" + filename)
    require(workflow["path"] == ".github/workflows/" + filename and workflow["state"] == "active"
            and number(workflow["id"]), "Wrong or disabled workflow")
    path = f"/actions/runs/{number(run_id)}"
    run = api.get(path)
    identity = source(run, repo, rid, workflow, run_id, policy)
    batch = api.get(path + "/attempts/1/jobs?per_page=100")
    jobs = batch["jobs"]
    require(isinstance(jobs, list) and number(batch["total_count"]) == len(jobs)
            and len({number(j["id"]) for j in jobs}) == len(jobs), "Incomplete job list")
    failed = []
    selectors = set()
    for job in jobs:
        require(job["run_id"] == run_id and job["run_attempt"] == 1 and job["status"] == "completed"
                and job["head_sha"] == identity[0], "Job does not belong to the original attempt")
        if job["conclusion"] == "failure":
            failed.append(job)
        elif job["conclusion"] == "success":
            selector = SELECTOR.fullmatch(job["name"])
            if selector and job["labels"] in (["ubuntu-latest"], ["ubuntu-slim"]):
                selectors.add(selector[1])
        else:
            require(job["conclusion"] == "skipped", "Canceled or ambiguous job result")
    workers = [job for job in failed if job["name"] not in policy.checks]
    require(workers, "No failed worker job")
    hosted = [job for job in workers if policy.hosted and "self-hosted" not in map(str.lower, job["labels"])]
    # A run that never asked the Studio has no selector, and its retry uses the same hosted runners.
    require(len(selectors) == 1 or not selectors and len(hosted) == len(workers),
            "Missing or conflicting selector")
    for job in workers:
        if job in hosted:
            lost_hosted(api, job)
        else:
            lost_worker(api, job, policy)
    lost = {job["name"] for job in workers}
    for job in failed:
        if job["name"] in policy.checks:
            check_dependent(job, policy.checks[job["name"]], lost)
    check_tip(api, identity, repo, rid, run)
    current = api.get(path)
    require(current["event"] == run["event"]
            and source(current, repo, rid, workflow, run_id, policy) == identity, "Run changed during verification")
    # Older callers only guarded the selector. Their failed jobs would reuse
    # a self-hosted assignment, so they must still receive a full rerun.
    retry = "full" if "first" in selectors else policy.retry
    api.rerun(run_id, retry)
    scope = "failed jobs and dependents" if retry == "failed" else "all jobs"
    print(f"Requested a rerun of {scope} for {run_id} after {len(workers)} lost runner(s).")


def main():
    env = os.environ
    try:
        repo = env["GITHUB_REPOSITORY"]
        api = GitHub(repo, env["RECOVERY_TOKEN"])
        recover(api, repo, decimal(env["GITHUB_REPOSITORY_ID"]),
                env["RECOVERY_WORKFLOW"], decimal(env["RECOVERY_RUN"]), Policy.from_env(env))
    except Skip as reason:
        print(f"Leaving original run unchanged. {reason}.")
    except (KeyError, ValueError, TypeError, OSError, AttributeError, HTTPException, RecursionError) as error:
        # Never include untrusted API output, authorization headers or job logs.
        print(f"::error::Recovery could not be confirmed ({type(error).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
