"""Test recovery decisions and the exact network write with no live credentials."""
import contextlib
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recover as r

REPO = "Example/service"
SOURCE = dict(full_name=REPO, id=123, private=True)
HEAD = "a" * 40
PATH = ".github/workflows/check.yml"
BASE = "https://api.github.com/repos/" + REPO
RUN = "/actions/runs/1234"
GUEST = "large." + "4" * 20
MESSAGE = f"The self-hosted runner: {GUEST} lost communication with the server. Verify the machine is running."
ENV = dict(GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID="123", RECOVERY_TOKEN="test-value",
           RECOVERY_WORKFLOW="check.yml", RECOVERY_RUN="1234")


def job(i, result="failure", **changes):
    data = dict(id=i, run_id=1234, run_attempt=1, status="completed", conclusion=result, head_sha=HEAD,
                name="Build", labels=["self-hosted", "Linux", "ARM64", "runski-linux-arm64", "large"],
                runner_id=42, runner_name=GUEST, check_run_url=f"{BASE}/check-runs/{i}",
                steps=[dict(status="completed", conclusion="success"),
                       dict(status="in_progress", conclusion=None), dict(status="pending", conclusion=None)])
    return {**data, **changes}


def note(message=MESSAGE, **changes):
    return {**dict(path=".github", title="", start_line=1, end_line=1,
                   annotation_level="failure", message=message), **changes}


class Fake:
    base = BASE

    def __init__(self):
        self.run = dict(status="completed", conclusion="failure", run_attempt=1, event="pull_request",
                        created_at="2026-02-02T03:05:06Z",
                        repository=SOURCE.copy(), head_repository=SOURCE.copy(), actor={"login": "dev"},
                        head_branch="ci/test", head_sha=HEAD, path=PATH, id=1234, workflow_id=76,
                        pull_requests=[{"number": 45}])
        self.matches = []
        self.comparison = {"status": "ahead", "merge_base_commit": {"sha": HEAD}}
        self.pr = dict(number=45, state="open", merged_at=None, created_at="2026-02-01T03:05:06Z",
                       head=dict(repo=SOURCE.copy(), ref="ci/test", sha=HEAD),
                       base=dict(repo=SOURCE.copy()), user={"login": "dev"})
        self.workflow = dict(id=76, path=PATH, state="active")
        self.branch = dict(ref="refs/heads/ci/test", object=dict(type="commit", sha=HEAD))
        self.jobs = [job(1, "success", name="Studio first attempt / initial / select", labels=["ubuntu-slim"]),
                     job(2, "skipped"), job(3)]
        self.notes = [note()]
        self.gets = []
        self.writes = []
        self.modes = []

    def get(self, path):
        self.gets.append(path)
        return {
            "/actions/workflows/check.yml": self.workflow,
            RUN: self.run,
            RUN + "/attempts/1/jobs?per_page=100": dict(total_count=len(self.jobs), jobs=self.jobs),
            "/pulls?state=all&head=Example%3Aci%2Ftest&per_page=20": self.matches,
            "/pulls/45": self.pr, "/git/ref/heads/ci/test": self.branch,
            "/git/ref/heads/main": self.branch,
            f"/compare/{HEAD}...{'b'*40}?per_page=1": self.comparison,
            "/check-runs/3/annotations?per_page=100": self.notes,
            "/check-runs/4/annotations?per_page=100": self.notes,
        }[path]

    def rerun(self, value, retry):
        self.writes.append(value)
        self.modes.append(retry)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.case = Fake()

    def apply(self, case, **env):
        policy = r.Policy.from_env(env)
        r.recover(case, REPO, 123, "check.yml", 1234, policy)

    def reject(self, case, **env):
        with self.assertRaises(r.Skip):
            self.apply(case, **env)
        self.assertFalse(case.writes)

    def test_one_full_retry_for_multiple_lost_guests(self):
        self.case.jobs.append(job(4))
        self.case.jobs[0].update(name="Studio first attempt / retry4 / select", labels=["ubuntu-latest"])
        self.case.notes.extend([note(annotation_level="warning"), note(annotation_level="notice")])
        self.apply(self.case)
        self.assertEqual(self.case.writes, [1234])
        self.assertEqual(self.case.modes, ["full"])
        self.assertEqual(self.case.gets[-2:], ["/pulls/45", RUN])

    def test_failed_only_mode_handles_multiple_lost_platforms_in_one_post(self):
        c = self.case
        c.jobs[0]["name"] = "Studio selective attempt / retry1 / select"
        c.notes = [note(MESSAGE.replace(": " + GUEST, ""))]
        c.jobs.append(job(4, runner_name="native." + "f"*20,
                          labels=["self-hosted", "macOS", "ARM64", "runski-macos-arm64", "mac-vm"]))
        self.reject(c)
        self.apply(c, RECOVERY_RETRY="failed", RECOVERY_ALIASES='{"native":"mac-vm"}')
        self.assertEqual(c.writes, [1234])
        self.assertEqual(c.modes, ["failed"])

    def test_the_live_queue_retries_only_the_lost_jobs(self):
        c = self.case
        c.jobs[0]["name"] = "Studio selective attempt / turn"
        self.apply(c, RECOVERY_RETRY="failed")
        self.assertEqual(c.modes, ["failed"])

    def test_older_workflows_cannot_reuse_their_studio_route_on_retry(self):
        c = self.case
        self.apply(c, RECOVERY_RETRY="failed")
        self.assertEqual(c.modes, ["full"])
        c.writes.clear()
        c.jobs.append(job(5, "success", name="Studio selective attempt / initial / select",
                          labels=["ubuntu-latest"]))
        self.reject(c, RECOVERY_RETRY="failed")

    def test_require_matching_pool_binding_platform_and_arch(self):
        for labels in (["macOS", "runski-linux-arm64", "native"], ["macOS", "linux", "runski-macos-arm64", "native"],
                       ["macOS", "runski-macos-arm64", "native", "x64"], ["macOS", "runski-macos-arm64"],
                       ["macOS", "runski-macos-arm64", "unrelated"], ["windows", "runski-linux-arm64", "native"]):
            c = Fake()
            c.jobs[-1].update(runner_name="native." + "f"*20, labels=["self-hosted", "ARM64", *labels])
            self.reject(c, RECOVERY_ALIASES='{"native":"mac-vm"}')
        c = Fake()
        c.jobs[-1]["labels"][-1] = "build-worker"
        self.reject(c)
        self.reject(c, RECOVERY_ALIASES='{"wrong":"build-worker"}')
        self.apply(c, RECOVERY_ALIASES='{"large":"build-worker"}')
        self.assertEqual(c.writes, [1234])

    def test_main_push_requires_explicit_opt_in_and_preserved_ancestry(self):
        c = self.case
        c.run.update(event="push", pull_requests=[])
        self.reject(c, RECOVERY_MAIN_PUSH="true")  # Original branch is not main.
        c.run["head_branch"] = "main"
        c.branch["ref"] = "refs/heads/main"
        self.reject(c)
        self.apply(c, RECOVERY_MAIN_PUSH="true")
        self.assertEqual(c.writes, [1234])
        c.writes.clear()
        c.branch["object"]["sha"] = "b"*40
        self.apply(c, RECOVERY_MAIN_PUSH="true")
        self.assertEqual(c.writes, [1234])
        c.writes.clear()
        c.comparison["status"] = "diverged"
        self.reject(c, RECOVERY_MAIN_PUSH="true")
        c.comparison.update(status="ahead", merge_base_commit={"sha": "d"*40})
        self.reject(c, RECOVERY_MAIN_PUSH="true")
        c.run["event"] = "workflow_dispatch"
        self.reject(c, RECOVERY_MAIN_PUSH="true")

    def test_allow_known_downstream_failure_only_with_its_lost_parent(self):
        c = self.case
        c.jobs[0]["name"] = "Studio selective attempt / initial / select"
        gate = job(4, name="validation", labels=["ubuntu-slim"], runner_name="GitHub Actions",
                   steps=[dict(status="completed", name="Report failed prerequisite", conclusion="failure"),
                          dict(status="completed", name="Verify proof", conclusion="skipped")])
        c.jobs.append(gate)
        options = dict(RECOVERY_CHECKS='{"validation":["Compile","Build"]}', RECOVERY_RETRY="failed")
        self.reject(c)
        self.reject(c, RECOVERY_CHECKS='{"validation":["Other"]}')
        self.apply(c, **options)
        self.assertEqual(c.modes, ["failed"])
        c.writes.clear()
        gate["labels"] = ["self-hosted"]
        self.reject(c, **options)
        gate["labels"] = ["ubuntu-slim"]
        gate["steps"][1]["conclusion"] = "failure"
        self.reject(c, **options)
        gate["steps"][0]["conclusion"] = "skipped"
        self.reject(c, **options)
        gate["steps"][0]["conclusion"] = "failure"
        gate["steps"][1]["conclusion"] = "skipped"
        c.notes = [note("Assertion failed")]
        self.reject(c, **options)
        c.jobs[-2]["conclusion"] = "success"
        self.reject(c, **options)

    def hosted(self, message, *steps, **changes):
        """A failed hosted job, with GitHub's annotation and its step results."""
        c = Fake()
        c.jobs[-1].update(labels=["ubuntu-latest"], runner_name="GitHub Actions 1000", steps=[
            dict(name=name, status="in_progress" if result is None else "completed", conclusion=result)
            for name, result in steps], **changes)
        c.jobs[0]["name"] = "Studio selective attempt / turn"
        c.notes = [note(message, start_line=775, end_line=775), note("Old Node.js", annotation_level="warning")]
        return c

    def test_retry_hosted_runners_that_github_lost_only_on_request(self):
        ran = ("Set up job", "success")
        cases = [
            ("The operation was canceled.", ran, ("Run tests", "cancelled"), ("Post", "skipped")),
            ("The runner has received a shutdown signal. This can happen when the runner service is stopped, or a "
             "manually started runner is canceled.", ran, ("Run tests", "cancelled")),
            ("The hosted runner: GitHub Actions 14 lost communication with the server. Anything in your workflow "
             "that terminates the runner process can cause this error.", ran, ("Run tests", None)),
            ("The hosted runner lost communication with the server. Verify.", ran, ("Run tests", None)),
            ("The job was not acquired by Runner of type hosted even after multiple attempts",),
            ("Docker pull failed with exit code 1", ran, ("Initialize containers", "failure"), ("Test", "skipped")),
        ]
        for message, *steps in cases:
            with self.subTest(message=message):
                self.reject(self.hosted(message, *steps), RECOVERY_RETRY="failed")
                c = self.hosted(message, *steps)
                self.apply(c, RECOVERY_RETRY="failed", RECOVERY_HOSTED="true")
                self.assertEqual((c.writes, c.modes), ([1234], ["failed"]))
                # Without a selector the whole run used hosted runners.
                c = self.hosted(message, *steps)
                c.jobs[0]["conclusion"] = "skipped"
                self.apply(c, RECOVERY_HOSTED="true")
                self.assertEqual(c.modes, ["full"])
        self.reject(self.hosted(cases[0][0], *cases[0][1:]), RECOVERY_HOSTED="yes")

    def test_hosted_test_failures_are_never_retried(self):
        lost, shut = "The hosted runner lost communication with the server.", "The operation was canceled."
        for message, *steps in [
            ("Process completed with exit code 1.", ("Run tests", "failure")),
            (shut, ("Run tests", "failure"), ("Upload", "cancelled")),
            (shut, ("Run tests", "success")),
            ("Docker pull failed with exit code 1", ("Run tests", "failure")),
            ("Docker pull failed with exit code 1", ("Run tests", "cancelled")),
            ("The action 'Run tests' has timed out after 10 minutes.", ("Run tests", "cancelled")),
            ("test said: " + lost, ("Run tests", None)),
            (lost + "\nassertion failed " + "x" * 500, ("Run tests", None)),
        ]:
            with self.subTest(message=message):
                self.reject(self.hosted(message, *steps), RECOVERY_HOSTED="true")
        c = self.hosted(shut, ("Run tests", "cancelled"))
        c.notes.append(note("Process completed with exit code 1."))
        self.reject(c, RECOVERY_HOSTED="true")
        for change in (dict(title="Failure"), dict(path="src/test.py")):
            c = self.hosted(shut, ("Run tests", "cancelled"))
            c.notes[0].update(change)
            self.reject(c, RECOVERY_HOSTED="true")
        # One lost runner never excuses another job's failure, and a Studio job still needs its selector.
        c = self.hosted(shut, ("Run tests", "cancelled"))
        c.jobs.append(job(4, steps=[dict(status="completed", conclusion="failure")]))
        self.reject(c, RECOVERY_HOSTED="true")
        c = Fake()
        c.jobs[0]["conclusion"] = "skipped"
        self.reject(c, RECOVERY_HOSTED="true")

    def test_reject_invalid_recovery_options_before_get(self):
        for env in [dict(RECOVERY_RETRY="unknown"), dict(RECOVERY_MAIN_PUSH="yes"),
                    dict(RECOVERY_ALIASES='{"a":"linux"}'), dict(RECOVERY_ALIASES='{"a":"mac-vm","a":"web"}'),
                    dict(RECOVERY_ALIASES='{"a":"mac-vm","b":"mac-vm"}'), dict(RECOVERY_CHECKS='[]'),
                    dict(RECOVERY_CHECKS='{"verdict":["verdict"]}'), dict(RECOVERY_CHECKS='{"lint":"test"}'),
                    dict(RECOVERY_CHECKS='{"gate":[]}')]:
            self.reject(self.case, **env)
        self.assertEqual(self.case.gets, [])

    def test_manual_commit_must_still_be_current(self):
        self.case.run.update(event="workflow_dispatch", pull_requests=[])
        self.apply(self.case)
        self.assertEqual(self.case.writes, [1234])
        self.case.writes.clear()
        self.case.branch["object"]["sha"] = "b" * 40
        self.reject(self.case)

    def test_do_not_use_provided_links_or_older_attempts(self):
        for change in [dict(conclusion="cancelled"), dict(conclusion="timed_out"), dict(conclusion="success"),
                       dict(run_attempt=2), dict(status="in_progress"), dict(event="push"),
                       dict(event="workflow_call"), dict(event="pull_request_target"),
                       dict(id=99), dict(workflow_id=99), dict(path=".github/workflows/deploy.yml"),
                       dict(head_repository={**SOURCE, "id": 991}), dict(head_repository=None),
                       dict(repository={**SOURCE, "private": False}), dict(actor={"login": "dependabot[bot]"}),
                       dict(pull_requests=[]), dict(pull_requests=[{"number": 45}]*2)]:
            with self.subTest(change=change):
                c = Fake()
                c.run.update(change)
                self.reject(c)
        self.case.workflow["state"] = "disabled_manually"
        self.reject(self.case)

    def test_closed_replaced_or_untrusted_pr(self):
        for change in [dict(state="closed"), dict(merged_at="yesterday"), dict(number=46),
                       dict(created_at="2026-02-05T03:05:06Z"),
                       dict(user={"login": "dependabot[bot]"})]:
            c = Fake()
            c.pr.update(change)
            self.reject(c)
        for key, value in {"sha": "b" * 40, "ref": "another", "repo": {**SOURCE, "id": 3}}.items():
            c = Fake()
            c.pr["head"][key] = value
            self.reject(c)

    def test_no_pr_in_run_requires_one_matching_current_pr(self):
        self.case.run["pull_requests"] = []
        active = dict(number=45, state="open", created_at="2026-01-01T01:00:00Z", closed_at=None)
        self.case.matches = [active, dict(active, number=46)]
        self.reject(self.case)
        self.case.matches.pop()
        self.case.matches.append(dict(active, number=47, state="closed", closed_at="2026-01-03T00:00:00Z"))
        self.apply(self.case)
        self.assertEqual(self.case.writes, [1234])
        self.case.writes.clear()
        self.case.pr["head"]["sha"] = "b" * 40
        self.reject(self.case)

    def test_closed_pr_cannot_be_replaced_with_another_pr_on_the_same_branch(self):
        self.case.run["pull_requests"] = []
        active = dict(number=45, state="open", created_at="2026-01-01T01:00:00Z", closed_at=None)
        self.case.matches = [active, dict(active, number=46, state="closed", closed_at="2026-02-03T00:00:00Z")]
        self.reject(self.case)
        self.case.matches = [active] + [dict(active, number=i, state="closed", closed_at="2026-01-02T00:00:00Z")
                                        for i in range(19)]
        self.reject(self.case)

    def test_any_other_failure_or_ambiguous_result_vetoes_recovery(self):
        for extra in [job(4, "cancelled"), job(4, "timed_out"), job(4, "action_required"),
                      job(4, "failure", labels=["ubuntu-latest"]), job(4, run_id=123),
                      job(4, run_attempt=2), job(4, head_sha="c" * 40), job(4, status="queued"),
                      job(4, runner_name=None), job(4, runner_name="other." + "4" * 20),
                      job(4, check_run_url="https://example.invalid"), job(3)]:
            c = Fake()
            c.jobs.append(extra)
            self.reject(c)

    def test_no_retry_for_assertions_timeouts_or_unrelated_text(self):
        for notes in [[], [note("Process completed with exit code 1.")], [note("The operation was canceled.")],
                      [note("Job exceeded the maximum execution time.")], [note("Log output: " + MESSAGE)],
                      [note(), note("Assertion failed")], [note(path="test.js")],
                      [note(MESSAGE.replace(GUEST, "other"))], [note()]*100,
                      [note(title="test failure")], [note(start_line=2)]]:
            c = Fake()
            c.notes = notes
            self.reject(c)

    def test_note_alone_never_retries_a_completed_or_failed_step(self):
        for outcome in ("failure", "timed_out", "cancelled"):
            c = Fake()
            c.jobs[-1]["steps"][0]["conclusion"] = outcome
            self.reject(c)
        for steps in ([], [dict(status="completed", conclusion="success")],
                      [dict(status="completed", conclusion="failure")]):
            c = Fake()
            c.jobs[-1]["steps"] = steps
            self.reject(c)

    def test_disconnect_without_name(self):
        self.case.notes = [note(MESSAGE.replace(": " + GUEST, ""))]
        self.apply(self.case)
        self.assertEqual(self.case.writes, [1234])

    def test_require_the_first_attempt_contract(self):
        for name in ["route / initial / select", "Studio first attempt", "Studio first attempt / retry1 / pause",
                     "route / turn", "Studio selective attempt / turn / select"]:
            c = Fake()
            c.jobs[0]["name"] = name
            self.reject(c)
        c = Fake()
        c.jobs[0]["conclusion"] = "skipped"
        self.reject(c)
        c = Fake()
        c.jobs.pop()
        self.reject(c)

    def test_incomplete_response_never_retries(self):
        def get(path):
            value = Fake.get(self.case, path)
            if path.endswith("jobs?per_page=100"):
                value["total_count"] += 1
            return value
        self.case.get = get
        self.reject(self.case)

    def test_manual_retry_racing_the_controller_wins(self):
        def get(path):
            value = Fake.get(self.case, path)
            if path == RUN and self.case.gets.count(RUN) == 2:
                return {**value, "run_attempt": 2}
            return value
        self.case.get = get
        self.reject(self.case)

    def test_write_endpoint_is_fixed_and_never_retried(self):
        client = r.GitHub(REPO, "test-value")
        with patch.object(r, "build_opener") as factory:
            send = factory.return_value.open
            send.side_effect = TimeoutError("ambiguous POST")
            with self.assertRaises(TimeoutError):
                client.rerun(1234)
            send.assert_called_once()
            req = send.call_args.args[0]
            self.assertEqual((req.get_method(), req.full_url), ("POST", BASE + RUN + "/rerun"))

    def test_failed_jobs_endpoint_is_selected_explicitly(self):
        client = r.GitHub(REPO, "test-value")
        with patch.object(r, "build_opener") as factory:
            send = factory.return_value.open
            send.return_value.__enter__.return_value.status = 201
            client.rerun(1234, "failed")
            send.assert_called_once()
            req = send.call_args.args[0]
            self.assertEqual((req.get_method(), req.full_url), ("POST", BASE + RUN + "/rerun-failed-jobs"))

    def test_inputs_cannot_change_the_request_origin(self):
        for change in [dict(GITHUB_REPOSITORY="../path"), dict(RECOVERY_RUN="../bad"),
                       dict(RECOVERY_WORKFLOW="../another.yml"), dict(GITHUB_REPOSITORY_ID="")]:
            with patch.dict(os.environ, {**ENV, **change}), patch.object(r, "build_opener") as op:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(r.main(), 0)
                op.assert_not_called()

    def test_no_untrusted_exception_text_or_token_in_output(self):
        stream = io.StringIO()
        with patch.dict(os.environ, ENV), patch.object(r.GitHub, "get", side_effect=ValueError("test-value")):
            with contextlib.redirect_stdout(stream):
                self.assertEqual(r.main(), 1)
        self.assertNotIn("test-value", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
