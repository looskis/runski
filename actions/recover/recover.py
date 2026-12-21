"""Recover one test-only workflow after GitHub reports loss of a Runski guest.

Run only in a trusted, checkout-free job. Fetch metadata from fixed GitHub
endpoints. Never fetch a candidate tree, job log, artifact, or event-supplied URL.
"""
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


SELECTOR = re.compile(r"Studio first attempt / (?:initial|retry[1-5]) / select")
GUEST = re.compile(r"([a-z0-9][a-z0-9-]{0,23})\.[a-f0-9]{20}")
MAX_BYTES = 4 * 1024 * 1024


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

    def rerun(self, run_id):
        # Retrying a write after an ambiguous transport failure could enqueue
        # an extra attempt. Let GitHub surface the error to the operator.
        path = f"/actions/runs/{number(run_id)}/rerun"
        req = Request(self.base + path, headers=self.headers, method="POST", data=b"")
        with build_opener(NoRedirect()).open(req, timeout=12) as response:
            if response.status != 201:
                raise OSError("Rerun not confirmed")


def same_repo(obj, repo, rid):
    return (isinstance(obj, dict) and obj.get("full_name") == repo and obj.get("id") == rid
            and obj.get("private") is True)


def source(run, repo, rid, workflow, target):
    require(number(run["id"]) == target and run["status"] == "completed"
            and run["conclusion"] == "failure" and number(run["run_attempt"]) == 1,
            "Only a failed, completed first attempt is eligible")
    require(run["path"] == workflow["path"] and run["workflow_id"] == workflow["id"]
            and run["event"] in ("pull_request", "workflow_dispatch"), "Unrelated workflow or event")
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


def check_tip(api, identity, repo, rid, created):
    sha, branch, pr = identity
    if pr is not None:
        # GitHub sometimes omits pull_requests from the REST run payload.
        # Never guess between multiple PRs or adopt a PR opened after the run.
        if not pr:
            head = quote(repo.split("/")[0] + ":" + branch, safe="")
            matches = api.get(f"/pulls?state=open&head={head}&per_page=2")
            require(isinstance(matches, list) and len(matches) == 1, "Cannot identify a single open PR")
            pr = number(matches[0]["number"])
        item = api.get(f"/pulls/{pr}")
        require(item["number"] == pr and item["state"] == "open" and item["merged_at"] is None
                and datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
                <= datetime.fromisoformat(created.replace("Z", "+00:00"))
                and item["head"]["ref"] == branch and item["head"]["sha"] == sha
                and all(same_repo(item[k]["repo"], repo, rid) for k in ("head", "base"))
                and item["user"]["login"].lower() != "dependabot[bot]", "PR closed, replaced or moved")
    else:
        require(all(part not in ("", ".", "..") for part in branch.split("/")), "Invalid branch")
        item = api.get("/git/ref/heads/" + quote(branch, safe="/"))
        require(item["ref"] == "refs/heads/" + branch and item["object"]["type"] == "commit"
                and item["object"]["sha"] == sha, "Manual branch moved")


def lost_worker(api, job):
    name = job["runner_name"]
    match = GUEST.fullmatch(name or "")
    labels = {s.lower() for s in job["labels"]}
    require(match and number(job["runner_id"])
            and {"self-hosted", "linux", "arm64", "runski-linux-arm64", match[1]} <= labels,
            "Failure outside a Runski Linux pool")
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


def disconnect(note, name):
    # Match GitHub's runner diagnostic, never test output or generic timeouts.
    text = note["message"]
    return (note.get("path") == ".github" and not note.get("title")
            and note.get("start_line") == note.get("end_line") == 1 and
            (text.startswith(f"The self-hosted runner: {name} lost communication with the server.")
             or text.startswith("The self-hosted runner lost communication with the server.")))


def recover(api, repo, rid, filename, run_id):
    require(re.fullmatch(r"[a-zA-Z0-9_-]+\.ya?ml", filename), "Invalid workflow file")
    workflow = api.get("/actions/workflows/" + filename)
    require(workflow["path"] == ".github/workflows/" + filename and workflow["state"] == "active"
            and number(workflow["id"]), "Wrong or disabled workflow")
    path = f"/actions/runs/{number(run_id)}"
    run = api.get(path)
    identity = source(run, repo, rid, workflow, run_id)
    batch = api.get(path + "/attempts/1/jobs?per_page=100")
    jobs = batch["jobs"]
    require(isinstance(jobs, list) and number(batch["total_count"]) == len(jobs)
            and len({number(j["id"]) for j in jobs}) == len(jobs), "Incomplete job list")
    failed = []
    opted_in = False
    for job in jobs:
        require(job["run_id"] == run_id and job["run_attempt"] == 1 and job["status"] == "completed"
                and job["head_sha"] == identity[0], "Job does not belong to the original attempt")
        if job["conclusion"] == "failure":
            failed.append(job)
        elif job["conclusion"] == "success":
            if SELECTOR.fullmatch(job["name"]) and job["labels"] in (["ubuntu-latest"], ["ubuntu-slim"]):
                opted_in = True
        else:
            require(job["conclusion"] == "skipped", "Canceled or ambiguous job result")
    require(opted_in and failed, "Missing first-attempt selector or failed job")
    for job in failed:
        lost_worker(api, job)
    check_tip(api, identity, repo, rid, run["created_at"])
    require(source(api.get(path), repo, rid, workflow, run_id) == identity, "Run changed during verification")
    api.rerun(run_id)
    print(f"Requested one full rerun of {run_id} after {len(failed)} lost worker(s).")


def main():
    env = os.environ
    try:
        repo = env["GITHUB_REPOSITORY"]
        api = GitHub(repo, env["RECOVERY_TOKEN"])
        recover(api, repo, decimal(env["GITHUB_REPOSITORY_ID"]),
                env["RECOVERY_WORKFLOW"], decimal(env["RECOVERY_RUN"]))
    except Skip as reason:
        print(f"Leaving original run unchanged. {reason}.")
    except (KeyError, ValueError, TypeError, OSError, AttributeError, HTTPException, RecursionError) as error:
        # Never include untrusted API output, authorization headers or job logs.
        print(f"::error::Recovery could not be confirmed ({type(error).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
