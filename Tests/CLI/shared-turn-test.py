"""Offline tests of the shared turn, against a simulated GitHub and the real waiting job."""
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


turn = module("shared_turn", "tools/shared-turn.py")
waiting = module("waiting_job", "actions/turn/turn.py")
A, B, C = "Example/api", "Example/ui", "Other/worker"
CONFIG = {repo: dict(workflow=f"ci-{i}.yml", seconds=200) for i, repo in enumerate((A, B, C))}
CONFIG[B]["also"] = ["docs.yml"]
HOSTED_JOBS = {"build": "ubuntu-latest", "mac": "macos-15"}
NOW = 1900000000
KEY = "7" * 64
SIGNED = dict(v=1, repo=A, ts=NOW, pools={"turn-12": [0]}, sig="a" * 64)


def sign(repo, ts, digest):
    return hmac.digest(bytes.fromhex(KEY), f"runski-forecast-v1\n{repo}\n{ts}\n{digest}".encode(), "sha256").hex()


def authenticate(data):
    pools = json.dumps(data["pools"], sort_keys=True, separators=(",", ":")).encode()
    return dict(data, sig=sign(data["repo"], data["ts"], hashlib.sha256(pools).hexdigest()))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, labels="ubuntu-latest", status="in_progress", conclusion=None, attempt=1, **extra):
    return dict(name=name, labels=labels.split(), status=status, conclusion=conclusion, run_attempt=attempt, **extra)


def selector(workers=None, done=False, attempt=1):
    steps = [dict(name="Run looskis/runski/actions/turn", conclusion="success" if done or workers else None)]
    if workers:
        steps.append(dict(name=f"Assigned {workers} Studio workers", conclusion="success"))
    return job(turn.SELECTOR, "ubuntu-slim", "completed" if done else "in_progress",
               "success" if done else None, attempt, steps=steps)


def studio_jobs(total, done=0):
    return [job(f"lane {n}", "self-hosted Linux ARM64", *(("completed", "success") if n < done else ("in_progress",)))
            for n in range(total)]


class GitHub:
    """Private repositories with runs, jobs, refs and one environment variable."""

    def __init__(self):
        self.now, self.rows, self.jobs, self.refs, self.values = NOW, {}, {}, {}, {}
        self.idle = {repo: {"main": 3} for repo in CONFIG}
        self.broken, self.missing, self.reads, self.writes = set(), set(), [], []

    def run(self, repo, run_id, jobs=None, age=0, file=None, **fields):
        row = dict(id=run_id, repository=dict(full_name=repo, private=True), head_repository=dict(full_name=repo),
                   event="pull_request", actor=dict(login="builder"), head_sha="c" * 40,
                   path=".github/workflows/" + (file or CONFIG[repo]["workflow"]), created_at=iso(self.now - age),
                   run_started_at=iso(self.now - age), status="in_progress", conclusion=None, run_attempt=1)
        self.rows[repo, run_id] = {**row, **fields}
        self.jobs[repo, run_id] = [selector()] if jobs is None else jobs

    def finish(self, repo, run_id, result="success"):
        self.rows[repo, run_id].update(status="completed", conclusion=result)

    def read(self, repo, path):
        self.reads.append((repo, path))
        if repo in self.broken:
            raise OSError("offline")
        rows = [row for (owner, _), row in self.rows.items() if owner == repo]
        if path == "":
            return dict(full_name=repo, private=True, archived=False)
        if path.startswith(turn.BASE):
            value = self.values.get(repo)
            found = [dict(name=turn.VARIABLE, value=value)] if value else []
            return dict(total_count=len(found), variables=found)
        if path.startswith("/git/matching-refs/"):
            prefix = "refs/" + path.split("matching-refs/")[1].split("?")[0]
            return [dict(ref=ref) for owner, ref in self.refs if owner == repo and ref.startswith(prefix)]
        if match := re.fullmatch(r"/actions/workflows/([\w.-]+)/runs\?.*", path):
            if match[1] in self.missing:
                raise turn.forecast["Invalid"]("404")
            return dict(workflow_runs=[r for r in rows if r["path"].endswith("/" + match[1])][:20])
        if path.startswith("/actions/runs?status=in_progress"):
            return dict(workflow_runs=[r for r in rows if r["status"] == "in_progress"])
        if match := re.fullmatch(r"/actions/runs/(\d+)(/attempts/\d+/jobs\?per_page=100)?", path):
            if not match[2]:
                return self.rows[repo, int(match[1])]
            jobs = self.jobs[repo, int(match[1])]
            return dict(total_count=len(jobs), jobs=jobs)
        raise AssertionError(path)

    def send(self, repo, path, method, data):
        self.writes.append((repo, method, path))
        if repo in self.broken:
            raise subprocess.CalledProcessError(1, "gh")
        if (path, method) == ("/git/refs", "POST"):
            self.refs[repo, data["ref"]] = data["sha"]
        elif method == "DELETE":
            del self.refs[repo, path.removeprefix("/git/")]
        else:
            self.values[repo] = data["value"]

    def snapshot(self, repo, *_args, **_options):
        return dict(pools={pool: [0] * n + [86400] for pool, n in self.idle[repo].items()})


class DistributedWorkers(unittest.TestCase):
    def test_combined_lease_inventory_reaches_the_waiting_job(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            pools = state / "pools"
            pools.mkdir(mode=0o700)
            workers = {}
            for pool, hosts in (("build", ["localhost"]), ("satellites", ["a", "b", "c", "d"])):
                config = dict(repository=A, pool=pool, labels=[pool],
                              hosts=[dict(alias=h, slots=1) for h in hosts])
                path = pools / (pool + ".json")
                path.write_text(json.dumps(config))
                path.chmod(0o600)
                for i, host in enumerate(hosts):
                    name = f"{pool}.{i:020x}"
                    lease = state / (name + ".active")
                    lease.write_text(f"{A} {host}\n")
                    lease.chmod(0o600)
                    labels = ["self-hosted", "Linux", "ARM64", "runski-linux", "runski-linux-arm64", "runski-rust", pool]
                    workers[name] = dict(id=len(workers) + 1, busy=False, os="Linux", status="online",
                                         labels=[dict(name=label) for label in labels])
            studio = turn.Studio(CONFIG, state / "shared-turn", pools)
            jobs = {"tests": ("build", 100, 300), **{f"job{i}": ("satellites", 30, 80-i) for i in range(4)}}
            with patch.dict(turn.forecast["snapshot"].__globals__, inventory=lambda repo: workers):
                body = studio.workers(A)
                self.assertEqual(body, "go.build_1.satellites_4")
                self.assertEqual(waiting.allocate(body, jobs, None, set()), (dict.fromkeys(jobs, True), 5))
                # One disconnected guest cannot block a companion with a hosted fallback.
                workers[name]["status"] = "offline"
                body = studio.workers(A)
                self.assertEqual(body, "go.build_1.satellites_3")
                self.assertIsNone(waiting.allocate(body, jobs, None, set()))
                self.assertEqual(waiting.allocate(body, jobs, None, {"job3"}),
                                 ({**dict.fromkeys(jobs, True), "job3": False}, 4))


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "owner.json"
        self.hub = GitHub()
        self.configs = json.loads(json.dumps(CONFIG))
        for target in (patch.object(turn, "read", side_effect=lambda *a: self.hub.read(*a)),
                       patch.object(turn, "send", side_effect=lambda *a: self.hub.send(*a)),
                       patch.object(turn.time, "time", side_effect=lambda: self.hub.now),
                       patch.object(turn.os, "cpu_count", return_value=36),
                       patch.dict(turn.forecast, sign=sign, authenticate=authenticate, snapshot=self.hub.snapshot)):
            target.start()
        self.calls = patch.object(subprocess, "run", side_effect=AssertionError("unexpected command")).start()
        self.addCleanup(patch.stopall)
        self.restart()

    def restart(self):
        self.studio = turn.Studio(self.configs, self.root, self.root)

    def tick(self, seconds=0):
        self.hub.now += seconds
        self.said = io.StringIO()
        with contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(self.said):
            self.studio.tick(self.hub.now)
        runs = [owner["run"] for owner in self.studio.owners]
        return runs if len(runs) > 1 else runs[0] if runs else None

    def answer(self, repo, run_id, attempt=1):
        """Read an answer exactly as the waiting job does."""
        env = dict(GITHUB_REPOSITORY=repo, GITHUB_RUN_ID=str(run_id), GITHUB_RUN_ATTEMPT=str(attempt),
                   QUEUE_KEY=KEY, QUEUE_TOKEN="t")
        reader = waiting.Answers(env)
        found = [reader.verify(ref, self.hub.now) for owner, ref in self.hub.refs if owner == repo]
        return max(filter(None, found), default=(0, None))[1]

    def signal(self, repo):
        return json.loads(self.hub.values[repo])["pools"]


class Turns(Case):
    def test_first_run_learns_its_workers_and_others_their_wait(self):
        self.hub.run(A, 5, age=3)
        self.hub.run(B, 9, age=2)
        self.hub.run(C, 7, age=1)
        self.assertEqual(self.tick(), 5)
        self.assertEqual([self.answer(A, 5), self.answer(B, 9), self.answer(C, 7)], ["go.main_3", "wait.200", "wait.400"])
        # Each answer is bound to one repository, run and attempt.
        self.assertIsNone(self.answer(A, 9))
        self.assertIsNone(self.answer(A, 5, attempt=2))
        self.assertEqual(json.loads((self.root / "status.json").read_text())["queue"][1]["wait"], 400)

    def test_turn_moves_on_when_the_last_studio_job_ends_not_the_whole_run(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        self.hub.jobs[A, 1] = [selector(3, done=True), *studio_jobs(3), job("hosted extra")]
        self.assertEqual(self.tick(4), 1)
        self.assertIsNone(self.answer(A, 1))
        self.assertEqual(self.answer(B, 2), "wait.200")
        self.hub.jobs[A, 1] = [selector(3, done=True), *studio_jobs(3, done=2), job("hosted extra")]
        self.assertEqual(self.tick(140), 1)
        self.assertEqual(self.answer(B, 2), "wait.56")
        self.hub.jobs[A, 1] = [selector(3, done=True), *studio_jobs(3, done=3), job("hosted extra")]
        self.assertEqual(self.tick(4), 2)
        self.assertEqual(self.answer(B, 2), "go.main_3")
        # The finished turn now improves the estimate.
        self.assertEqual(self.studio.history.lengths(A), [148])

    def test_jobs_on_other_self_hosted_machines_do_not_count(self):
        self.root.chmod(0o700)
        pool = self.root / "main.json"
        pool.write_text(json.dumps(dict(repository=A, pool="main", labels=["Api-CI"],
                                        hosts=[dict(alias="localhost", slots=2, cpus=4, memory=8)])))
        pool.chmod(0o600)
        self.studio = turn.Studio(self.configs, self.root / "turns", self.root)
        (self.root / "turns").mkdir(mode=0o700)
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        here, other = "self-hosted Linux ARM64 runski-linux-arm64 runski-rust api-ci", "self-hosted Linux ARM64 mini"
        done = "completed", "success"
        # One that ends early must not end the turn for a job that still works here.
        self.hub.jobs[A, 1] = [selector(1, done=True), job("tests", here), job("lint", other, *done)]
        self.assertEqual(self.tick(130), 1)
        # One that takes long must not hold up the next run.
        self.hub.jobs[A, 1] = [selector(1, done=True), job("tests", here, *done), job("lint", other)]
        self.assertEqual(self.tick(130), 2)

    def test_jobs_that_have_not_been_created_yet_keep_the_turn(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        for jobs in ([selector(3)], [selector(3, done=True)], [selector(3, done=True), *studio_jobs(2, done=2)],
                     [selector(3, done=True), *studio_jobs(2, done=2), job("lane 3", "self-hosted", "completed", "skipped")]):
            self.hub.jobs[A, 1] = jobs
            self.assertEqual(self.tick(130), 1)
        self.hub.finish(A, 1, "cancelled")
        self.assertEqual(self.tick(130), 2)

    def test_hosted_choice_or_silence_frees_the_studio(self):
        self.hub.run(A, 1, age=3)
        self.hub.run(B, 2, age=2)
        self.hub.run(C, 3, age=1)
        self.tick()
        self.hub.jobs[A, 1] = [selector(done=True), job("lane 1")]
        self.assertEqual(self.tick(4), 2)
        self.assertEqual(self.tick(turn.UNANSWERED), 2)
        self.assertEqual(self.tick(4), 3)
        # It had its chance. Offering the turn forever would block everyone else.
        self.assertIsNone(self.answer(B, 2))
        self.hub.finish(C, 3)
        self.assertIsNone(self.tick(4))

    def test_restart_keeps_the_owner_and_removes_old_answers(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        before = set(self.hub.refs)
        self.restart()
        self.studio.collect()
        self.hub.run(C, 3, age=600)
        self.assertEqual(self.tick(10), 1)
        self.assertFalse(before & set(self.hub.refs))
        self.assertEqual([self.answer(A, 1), self.answer(B, 2)], ["go.main_3", "wait.390"])

    def test_an_update_keeps_the_owner_that_an_earlier_version_recorded(self):
        first = dict(repo=A, run=1, created=NOW - 60)
        second = dict(first, attempt=1, light=False, sha="c" * 40, granted=NOW - 60, workers=2, older=False)
        for owner, jobs in ((first, job(turn.OLDER, "ubuntu-slim", "completed", "success")), (second, selector(2, done=True))):
            self.path.touch(mode=0o600)
            self.path.write_text(json.dumps(owner))
            self.hub.run(A, 1, [jobs, *studio_jobs(2)], age=60)
            self.hub.run(A, 2, age=5)
            with self.subTest(owner):
                self.restart()
                self.assertEqual(self.tick(12), 1)
                self.assertEqual(self.answer(A, 2), f"wait.{140 - (self.hub.now - NOW)}")
                self.assertFalse(self.path.exists())
        self.path.write_text("null")  # An older version ran in between and found nothing to do.
        self.path.chmod(0o600)
        self.assertEqual(turn.restore(self.root, self.configs), [])
        self.path.unlink()
        self.assertEqual([owner["run"] for owner in turn.restore(self.root, self.configs)], [1])
        del self.configs[A]
        self.assertEqual(turn.restore(self.root, self.configs), [])

    def test_full_rerun_uses_the_studio_and_partial_rerun_does_not(self):
        self.hub.run(A, 1, [selector(attempt=2)], age=9000, run_attempt=2, run_started_at=iso(NOW - 5))
        self.hub.run(B, 2, [selector(3, done=True), job("lane 1", attempt=2)], run_attempt=2)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.answer(A, 1, attempt=2), "go.main_3")
        self.assertEqual(self.studio.queue, [])
        # A newer attempt replaces the owner.
        self.hub.rows[A, 1].update(run_attempt=3, run_started_at=iso(NOW))
        self.hub.jobs[A, 1] = [selector(attempt=3)]
        self.tick(4)
        self.assertEqual([owner["attempt"] for owner in self.studio.owners], [3])
        self.assertEqual(self.answer(A, 1, attempt=3), "go.main_3")

    def test_the_reusable_workflow_accepts_the_same_events(self):
        text = (ROOT / ".github/workflows/studio-queue.yml").read_text()
        self.assertEqual(set(re.findall(r"github\.event_name == '(\w+)'", text)), turn.EVENTS)

    def test_small_workflows_start_beside_the_turn_one_at_a_time(self):
        self.hub.idle[B] = {"docs": 1}
        self.hub.run(A, 1, age=4)
        self.hub.run(B, 2, age=3, file="docs.yml", event="schedule")
        self.hub.run(B, 3, age=2, file="docs.yml")
        self.assertEqual(self.tick(), 1)
        self.assertEqual([self.answer(B, 2), self.answer(B, 3)], ["go.docs_1", "wait.10"])
        self.assertEqual(self.studio.queue, [])
        self.hub.jobs[B, 2] = [selector(1, done=True), *studio_jobs(1)]
        self.tick(4)
        self.assertEqual([self.answer(B, 2), self.answer(B, 3)], [None, "wait.10"])
        self.tick(10)
        self.assertEqual(self.answer(B, 3), "go.docs_1")

    def test_a_small_workflow_that_github_does_not_know_yet_hides_nothing(self):
        self.hub.missing = {"docs.yml"}
        self.hub.run(B, 1, age=2)
        self.hub.run(B, 2, age=1, file="docs.yml")  # Still in the list of all active runs.
        self.assertEqual(self.tick(), 1)
        self.assertEqual([self.answer(B, 1), self.answer(B, 2)], ["go.main_3", "go.main_3"])
        self.hub.missing = {CONFIG[B]["workflow"]}
        self.hub.finish(B, 1)
        self.tick(4)
        self.assertIn("Run list unavailable", self.said.getvalue())

    def test_operator_pause_finishes_the_current_run_and_holds_the_rest(self):
        self.hub.run(A, 1, age=3)
        self.tick()
        self.hub.jobs[A, 1] = [selector(2, done=True), *studio_jobs(2)]
        (self.root / "pause.json").write_text(json.dumps(dict(until=NOW + 900)))
        self.hub.run(B, 2)
        self.hub.run(B, 3, file="docs.yml")
        self.assertEqual(self.tick(4), 1)
        self.assertEqual([self.answer(B, 2), self.answer(B, 3)], ["wait.896", "wait.896"])
        self.hub.finish(A, 1)
        self.assertIsNone(self.tick(56))
        self.assertEqual([self.answer(B, 2), self.signal(C)], ["wait.840", {"waiting": [120]}])
        self.assertTrue(json.loads((self.root / "status.json").read_text())["paused"])
        (self.root / "pause.json").write_text("{")
        self.assertIsNone(self.tick(4))
        (self.root / "pause.json").unlink()
        self.assertEqual(self.tick(4), 2)
        self.assertEqual(self.answer(B, 3), "go.main_3")

    def test_ignores_forks_bots_old_runs_other_events_and_skipped_routes(self):
        self.hub.run(A, 1, [job(turn.ROUTE, "", "completed", "skipped")])
        self.hub.run(A, 2, event="pull_request_target")
        self.hub.run(B, 3, head_repository=dict(full_name="Fork/ui"))
        self.hub.run(B, 4, head_repository=None)
        self.hub.run(C, 5, actor=dict(login="Dependabot[bot]"))
        self.hub.run(C, 6, age=turn.WINDOW)
        self.hub.run(C, 7, file="release.yml")
        self.hub.run(A, 8, [])
        self.assertIsNone(self.tick())
        self.assertFalse(self.hub.refs)
        self.hub.jobs[A, 8] = [selector()]
        self.assertEqual(self.tick(4), 8)

    def test_answers_are_renewed_before_they_expire_but_not_on_every_poll(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        created = lambda: sum(path == "/git/refs" for _, _, path in self.hub.writes)
        self.assertEqual(created(), 2)
        for _ in range(6):
            self.tick(4)
        self.assertEqual(created(), 2)
        self.tick(4)
        self.assertEqual(created(), 3)
        # Fewer idle workers must reach the waiting run at once.
        self.hub.idle[A] = {"main": 0}
        self.tick(4)
        self.assertEqual(self.answer(A, 1), "go.none")
        self.assertEqual(len(self.hub.refs), 2)

    def test_one_repository_outage_does_not_stop_the_others(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.hub.broken.add(A)
        with self.subTest("list"):
            self.assertEqual(self.tick(), 2)
            self.assertEqual(self.answer(B, 2), "go.main_3")
        self.hub.broken.clear()
        self.tick(4)
        self.assertEqual(self.answer(A, 1), "wait.196")

    def test_unreadable_owner_keeps_its_turn_for_a_while_and_others_keep_their_answers(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(B, 2, age=1)
        self.tick()
        for change in (dict(path=".github/workflows/other.yml"), dict(id=2), dict(status="unknown"),
                       dict(created_at=iso(NOW - 9)), dict(status="completed")):
            original = dict(self.hub.rows[A, 1])
            self.hub.rows[A, 1].update(change)
            with self.subTest(change):
                self.assertEqual(self.tick(4), 1)
                self.assertIn("Current turn unavailable", self.said.getvalue())
            self.hub.rows[A, 1] = original
        self.hub.broken.add(A)
        for _ in range(19):
            self.assertEqual(self.tick(30), 1)
            self.assertRegex(self.answer(B, 2), "wait")
        self.assertEqual([owner["run"] for owner in turn.restore(self.root, self.configs)], [1])
        self.assertEqual(self.tick(30), 2)

    def test_lost_answers_and_failed_deletes_are_retried(self):
        self.hub.run(A, 1)
        send, failures = self.hub.send, [2]

        def flaky(repo, path, method, data):
            if failures[0] and (method == "DELETE" or path == "/git/refs"):
                failures[0] -= 1
                raise subprocess.TimeoutExpired("gh", 12)
            send(repo, path, method, data)
        self.hub.send = flaky
        self.assertEqual(self.tick(), 1)
        self.assertIsNone(self.answer(A, 1))
        self.tick(4)
        self.tick(4)
        self.assertEqual(self.answer(A, 1), "go.main_3")
        failures[0] = 2
        self.hub.finish(A, 1)
        self.tick(4)
        self.assertEqual(len(self.hub.refs), 1)
        self.tick(4)
        self.tick(4)
        self.assertFalse(self.hub.refs)


class Overlap(Case):
    def setUp(self):
        super().setUp()
        self.configs[A]["cores"], self.configs[B]["cores"] = 16, 20

    def work(self, repo, run_id, total=3, done=0):
        self.hub.jobs[repo, run_id] = [selector(total, done=True), *studio_jobs(total, done)]

    def test_runs_that_fit_start_together_and_nobody_overtakes_the_oldest(self):
        self.hub.run(A, 1, age=5)
        self.hub.run(B, 2, age=4)
        self.hub.run(C, 3, age=3)  # Needs the whole Mac.
        self.hub.run(A, 4, age=2)
        self.hub.run(B, 5, age=1)
        self.assertEqual(self.tick(), [1, 2])
        self.assertEqual([self.answer(A, 1), self.answer(B, 2)], ["go.main_3", "go.main_3"])
        self.assertEqual([self.answer(C, 3), self.answer(A, 4), self.answer(B, 5)], ["wait.200", "wait.400", "wait.400"])
        self.work(A, 1)
        self.work(B, 2)
        self.tick(4)
        self.hub.finish(A, 1)
        self.assertEqual(self.tick(150), 2)
        self.assertEqual([self.answer(C, 3), self.answer(A, 4)], ["wait.46", "wait.246"])
        self.hub.finish(B, 2)
        self.assertEqual(self.tick(4), 3)
        self.hub.finish(C, 3)
        self.assertEqual(self.tick(4), [4, 5])
        # A restart keeps both.
        self.restart()
        self.assertEqual(self.tick(4), [4, 5])

    def test_next_run_of_a_repository_counts_workers_only_after_the_first_has_its_own(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(A, 2, age=1)
        for jobs in (None, [selector(3)], [selector(3, done=True), *studio_jobs(2)],
                     [selector(3, done=True), *studio_jobs(2), job("lane 3", "self-hosted", "queued")]):
            self.hub.jobs[A, 1] = jobs or self.hub.jobs[A, 1]
            self.assertEqual(self.tick(4), 1)
            self.assertEqual(self.answer(A, 2), "wait.10")
        self.work(A, 1)
        self.hub.idle[A] = {"main": 1}  # Replacements are still starting.
        self.assertEqual(self.tick(4), [1, 2])
        self.assertEqual(self.answer(A, 2), "go.main_1")
        # A third one does not fit, whatever its workers do.
        self.work(A, 2)
        self.hub.run(A, 3)
        self.assertEqual(self.tick(4), [1, 2])
        self.assertRegex(self.answer(A, 3), "wait.1[78]")
        self.hub.finish(A, 2)
        self.assertEqual(self.tick(turn.SLOWER), [1, 3])

    def test_a_job_that_never_starts_delays_the_next_run_only_briefly(self):
        self.hub.run(A, 1, age=2)
        self.hub.run(A, 2, age=1)
        self.tick()
        self.hub.jobs[A, 1] = [selector(3, done=True), *studio_jobs(2)]
        self.assertEqual(self.tick(turn.ARRIVED - 4), 1)
        self.assertEqual(self.tick(4), [1, 2])

    def test_a_smaller_mac_or_an_older_caller_gives_each_run_its_own_turn(self):
        self.hub.run(A, 1, [job(turn.OLDER, "ubuntu-slim")], age=3)
        self.hub.run(B, 2, age=2)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.signal(A), {"turn-1": [0]})
        self.hub.finish(A, 1)
        self.hub.run(A, 3, [job(turn.OLDER, "ubuntu-slim")], age=1)
        self.assertEqual(self.tick(4), 2)
        self.assertEqual(self.signal(A), {"waiting": [120]})
        self.hub.finish(A, 3)
        self.hub.run(A, 4)
        self.studio.cores = 24
        self.assertEqual(self.tick(4), 2)
        self.studio.cores = 12  # Less than one run's own number.
        self.hub.finish(B, 2)
        self.assertEqual(self.tick(4), 4)


class OlderCallers(Case):
    def setUp(self):
        super().setUp()
        self.configs[A]["hosted-jobs"] = HOSTED_JOBS
        self.select = job(turn.OLDER, "ubuntu-slim", "completed", "success", run_id=1)
        self.build = job("build", "ubuntu-latest", "completed", "success", run_id=1)
        self.mac = job("mac", "macos-15", run_id=1)

    def test_same_turn_through_the_variable(self):
        self.hub.run(A, 1, [job(turn.OLDER, "ubuntu-slim")], age=9)
        self.hub.run(A, 2, [job(turn.OLDER, "ubuntu-slim")], age=8)
        self.hub.run(B, 3, age=7)
        self.assertEqual(self.tick(), 1)
        self.assertEqual([self.signal(repo) for repo in (A, B, C)], [{"turn-1": [0]}, {"waiting": [120]}, {"waiting": [120]}])
        self.assertEqual({owner for owner, _ in self.hub.refs}, {B})
        # The next run in the same repository must learn the real wait once
        # this one has its workers, or it runs out of attempts too early.
        self.hub.jobs[A, 1] = [self.select, *studio_jobs(2)]
        self.tick(4)
        self.assertEqual(self.signal(A), {"waiting": [120]})
        self.tick(130)
        self.assertEqual(self.signal(A), {"waiting": [66]})
        self.hub.jobs[A, 1] = [self.select, *studio_jobs(2, done=2)]
        self.assertEqual(self.tick(20), 1)
        self.hub.finish(A, 1)
        self.assertEqual(self.tick(20), 2)
        self.assertEqual(self.signal(A), {"turn-2": [0]})

    def test_all_hosted_run_releases_its_turn(self):
        self.hub.run(A, 1, [self.select], age=3)
        self.hub.run(B, 2, age=2)
        self.assertEqual(self.tick(), 1)
        cases = {
            "missing": [self.select, self.build],
            "no labels": [self.select, self.build, dict(self.mac, labels=[])],
            "missing labels": [self.select, self.build, {k: v for k, v in self.mac.items() if k != "labels"}],
            "different case": [self.select, self.build, dict(self.mac, labels=["macOS-15"])],
            "extra label": [self.select, self.build, dict(self.mac, labels=["macos-15", "other"])],
            "duplicate": [self.select, self.build, self.mac, self.mac],
            "Studio job": [self.select, self.build, dict(self.mac, labels=["self-hosted"])],
            "extra Studio job": [self.select, self.build, self.mac, job("extra", "Self-Hosted")],
            "wrong run": [self.select, self.build, dict(self.mac, run_id=2)],
            "skipped": [self.select, self.build, dict(self.mac, status="completed", conclusion="skipped")],
            "waiting": [self.select, self.build, dict(self.mac, status="waiting")],
        }
        for case, jobs in cases.items():
            self.hub.jobs[A, 1] = jobs
            with self.subTest(case):
                self.assertEqual(self.tick(20), 1)
        self.hub.jobs[A, 1] = [self.select, self.build, self.mac]
        self.assertEqual(self.tick(20), 2)

    def test_failed_selection_never_takes_the_turn(self):
        for result in ("skipped", "failure", "cancelled"):
            self.hub.run(A, 1, [job(turn.OLDER, "ubuntu-slim", "completed", result)])
            self.restart()
            self.assertIsNone(self.tick())

    def test_report_refreshes_while_idle_and_names_no_other_repository(self):
        self.tick()
        stamps = [json.loads(self.hub.values[A])["ts"]]
        for _ in range(12):
            self.tick(4)
            stamps.append(json.loads(self.hub.values[A])["ts"])
        self.assertEqual(sorted(set(stamps)), [NOW, NOW + 40])
        self.hub.run(A, 777)
        self.tick(4)
        self.assertFalse(re.search("Example|api|777", json.dumps(self.signal(C))))
        self.assertEqual(waiting.online(dict(QUEUE_TURN=self.hub.values[C], GITHUB_REPOSITORY=C, QUEUE_KEY=KEY),
                                        self.hub.now + 100), self.hub.now)


class WaitingJob(Case):
    """Run the real job against the coordinator. Both only meet through signed refs."""
    PLAN = {"lint": dict(pool="main", studio=200, hosted=900), "test": dict(pool="main", studio=190, hosted=700)}

    def follow(self, repo, run_id, plan=None, events=(), offline=False, **env):
        """Return what the job chose and when, while the simulated world moves on."""
        events = sorted(events, key=lambda e: e[0])
        self.tick()
        began = self.hub.now

        def advance(seconds):
            for _ in range(int(seconds)):
                self.hub.now += 1
                while events and self.hub.now - began >= events[0][0]:
                    events.pop(0)[1]()
                if not offline and (self.hub.now - began) % 4 == 0:
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.studio.tick(self.hub.now)

        def poll(answers, now):
            found = [answers.verify(ref, now) for owner, ref in self.hub.refs if owner == repo]
            answers.latest = max([*filter(None, found), *([answers.latest] if answers.latest else [])], default=None)

        env = dict(GITHUB_REPOSITORY=repo, GITHUB_SHA="c" * 40, GITHUB_RUN_ID=str(run_id), GITHUB_RUN_ATTEMPT="1",
                   QUEUE_KEY=KEY, QUEUE_TOKEN="t", QUEUE_PLAN=json.dumps(plan or self.PLAN),
                   QUEUE_TURN=self.hub.values.get(repo, "{}"), **env)
        self.said = io.StringIO()
        with patch.object(waiting.Answers, "poll", poll), patch.object(waiting.time, "sleep", side_effect=advance), \
                contextlib.redirect_stdout(self.said):
            routes, count = waiting.decide(env)
        return sorted(k for k, on in routes.items() if on), count, self.hub.now - began

    def take(self, repo, run_id, total=2, done=0):
        self.hub.jobs[repo, run_id] = [selector(total, done=True), *studio_jobs(total, done)]

    def test_idle_studio_is_used_at_once(self):
        self.hub.run(A, 1)
        self.assertEqual(self.follow(A, 1), (["lint", "test"], 2, 0))

    def test_waits_for_exactly_as_long_as_the_studio_is_busy(self):
        self.hub.run(A, 1, age=1)
        self.tick()
        self.take(A, 1)
        self.hub.run(B, 2)
        routes, count, seconds = self.follow(B, 2, events=[(170, lambda: self.take(A, 1, done=2))])
        self.assertEqual((routes, count), (["lint", "test"], 2))
        self.assertLessEqual(170, seconds)
        self.assertLessEqual(seconds, 178)

    def test_long_queue_goes_to_hosted_runners_immediately(self):
        for n, repo in enumerate((A, C, A, C), 1):
            self.hub.run(repo, n, age=9 - n)
        self.hub.run(B, 9)
        self.assertEqual(self.follow(B, 9), ([], 0, 0))
        self.assertIn("Hosted runners finish first", self.said.getvalue())

    def test_offline_studio_costs_nothing(self):
        self.hub.run(A, 1)
        self.tick()
        self.hub.now += 200
        self.studio.tick = lambda now: None
        self.assertEqual(self.follow(A, 1, offline=True), ([], 0, 0))
        self.assertIn("offline", self.said.getvalue())

    def test_studio_that_dies_meanwhile_is_abandoned_when_its_answer_expires(self):
        self.hub.run(A, 1, age=1)
        self.tick()
        self.take(A, 1)
        self.hub.run(B, 2)
        routes, _, seconds = self.follow(B, 2, offline=True)
        self.assertEqual(routes, [])
        self.assertLessEqual(seconds, waiting.FRESH + 4)

    def test_overdue_run_cannot_hold_the_queue_past_the_limit(self):
        self.hub.run(A, 1, age=1)
        self.tick()
        self.take(A, 1)
        self.hub.run(B, 2)
        plan = {"lint": dict(pool="main", studio=200, hosted=4000)}
        routes, _, seconds = self.follow(B, 2, plan)
        self.assertEqual(routes, [])
        self.assertTrue(600 < seconds <= waiting.LONGEST, seconds)

    def test_missing_workers_do_not_strand_the_run(self):
        self.hub.idle[A] = {"main": 1}
        self.hub.run(A, 1)
        routes, _, seconds = self.follow(A, 1)
        self.assertEqual(routes, [])
        self.assertLessEqual(seconds, waiting.WORKERS + 4)
        # Replacement workers that become ready in time are used.
        self.hub.run(A, 2)
        self.hub.finish(A, 1)
        routes, _, seconds = self.follow(A, 2, events=[(21, lambda: self.hub.idle.update({A: {"main": 2}}))])
        self.assertEqual(routes, ["lint", "test"])
        self.assertLessEqual(seconds, 28)


class Operator(Case):
    def test_config_rejects_case_collision_unknown_keys_and_invalid_paths(self):
        self.assertEqual(turn.config(CONFIG), CONFIG)
        spec = CONFIG[A]
        for bad in ({}, {**CONFIG, A.lower(): spec}, {A: dict(spec, seconds=True)}, {A: dict(spec, workflow="../ci.yml")},
                    {A: dict(spec, custom=0)}, {A: dict(spec, also="docs.yml")}, {A: dict(spec, also=[spec["workflow"]])},
                    {A: dict(spec, cores=0)}, {A: dict(spec, cores="16")}, {A: {**spec, "hosted-jobs": {}}}, {A: {**spec, "hosted-jobs": {"build": "SELF-HOSTED"}}}):
            with self.subTest(bad), self.assertRaises(ValueError):
                turn.config(bad)

    def test_state_and_configuration_files_must_be_private_and_unaliased(self):
        self.path.write_text("null")
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            turn.restore(self.root, CONFIG)
        self.path.chmod(0o600)
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises(ValueError):
            turn.private(alias)
        self.path.write_text('{"repo":"Example/api","run":1,"run":2,"created":1}')
        with self.assertRaises(turn.ERRORS):
            turn.restore(self.root, CONFIG)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            turn.serve(CONFIG, self.root, self.root, check=True)

    def test_operator_lock_excludes_second_publisher_before_api_access(self):
        lock = self.root / "scheduler.lock"
        lock.touch(mode=0o600)
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                turn.serve(CONFIG, self.root, self.root, check=True)
        self.assertFalse(self.hub.reads)

    def test_check_reads_everything_and_changes_nothing(self):
        self.hub.run(A, 1)
        (self.root / "scheduler.lock").touch(mode=0o600)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            turn.serve(CONFIG, self.root, self.root, check=True)
        self.assertIn("Verified Example/api with 1 active runs and go.main_3", said.getvalue())
        self.assertFalse(self.hub.writes or list(self.root.glob("*.json")))

    def test_rejected_incomplete_or_foreign_environment_variable_inventory(self):
        info = dict(full_name=A, private=True, archived=False)
        for meta, data in ((dict(info, private=False), []), (info, []),
                           (info, [dict(name=turn.VARIABLE, value=json.dumps(dict(SIGNED, repo=B)))])):
            with patch.object(turn, "read", side_effect=[meta, dict(total_count=1, variables=data)]), \
                    self.assertRaises(turn.ERRORS):
                turn.preflight(A)

    def test_write_accepts_only_fresh_repository_bound_environment_turn(self):
        for path, method, signed in ((turn.BASE, "DELETE", SIGNED), (turn.TARGET, "POST", SIGNED),
                                     (turn.BASE, "POST", dict(SIGNED, ts=NOW - 30)),
                                     (turn.TARGET, "PATCH", dict(SIGNED, repo=C))):
            with self.assertRaises(turn.ERRORS):
                turn.write(A, path, method, signed)
        self.assertFalse(self.hub.writes)

    def test_git_writes_never_leave_the_answer_prefix(self):
        sha = "c" * 40
        for ref in ("refs/heads/main", "refs/tags/v1", turn.REFS + "1/1/", turn.REFS + "1/../../heads/main",
                    turn.REFS + "1/1/a/b", turn.REFS + "1/1/" + "a" * 251):
            for value in (sha, None):
                with self.subTest(ref), self.assertRaises(ValueError):
                    turn.change_ref(A, ref, value)
        with self.assertRaises(ValueError):
            turn.change_ref(A, turn.REFS + "1/1/go", "main")
        self.assertFalse(self.hub.writes)

    def test_values_go_through_standard_input(self):
        patch.stopall()
        with patch.object(subprocess, "run") as call:
            turn.send(A, turn.TARGET, "PATCH", dict(value="secret"))
            turn.send(A, "/git/" + turn.REFS + "1/1/x", "DELETE", None)
        (first, second) = call.call_args_list
        self.assertIn("repos/" + A + turn.TARGET, first[0][0])
        self.assertNotIn("secret", " ".join(first[0][0]))
        self.assertEqual(json.loads(first[1]["input"]), dict(value="secret"))
        self.assertNotIn("--input", second[0][0])

    def test_low_quota_slows_down_but_never_stops_answers(self):
        self.calls.side_effect = None
        for remaining, reset, seconds in ((5000, 3600, 4), (900, 900, 4), (400, 900, 10), (20, 900, 25), (0, 9, 25)):
            core = dict(limit=5000, remaining=remaining, reset=NOW + reset)
            self.calls.return_value.stdout = json.dumps({"resources": {"core": core}})
            self.assertEqual(turn.period(turn.allowance()), seconds)
        self.assertLess(turn.RENEW + 15 + 25, waiting.FRESH)
        self.assertLess(40 + 25, waiting.ONLINE)

    def test_history_survives_restart_and_stays_bounded(self):
        owner = dict(repo=A, run=1, granted=NOW, workers=2)
        with patch.object(turn.History, "KEEP", 3):
            history = turn.History(self.root / "turns.jsonl", CONFIG)
            for n in range(8):
                history.add(dict(owner, run=n), NOW + 100 + n)
            again = turn.History(self.root / "turns.jsonl", CONFIG)
        self.assertLessEqual(len(again.turns), 3)
        self.assertEqual(again.turns[-1]["released"], NOW + 107)
        self.assertEqual(again.remaining(dict(owner, granted=NOW), NOW + 5000), 60)


if __name__ == "__main__":
    os.umask(0o077)
    unittest.main()
