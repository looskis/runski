"""Offline tests of exclusive, durable admission across independent repositories."""
import contextlib
from datetime import datetime, timezone
import fcntl
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

file = Path(__file__).resolve().parents[2] / "tools/shared-turn.py"
spec = importlib.util.spec_from_file_location("shared_turn", file)
turn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(turn)
A, B, C = "Example/api", "Example/ui", "Other/worker"
CONFIG = {repo: dict(workflow=f"ci-{i}.yml", seconds=220) for i, repo in enumerate((A, B, C))}
HOSTED_JOBS = {"build": "ubuntu-latest", "mac": "macos-15"}
HOSTED = {**CONFIG, A: {**CONFIG[A], "hosted-jobs": HOSTED_JOBS}}
NOW = 1900000000
SIGNED = dict(v=1, repo=A, ts=NOW, pools={"turn-12": [0]}, sig="a" * 64)


def run(repo, run_id, created=NOW, **overrides):
    row = dict(id=run_id, repository=dict(full_name=repo, private=True),
               head_repository=dict(full_name=repo), event="pull_request", actor=dict(login="builder"),
               path=".github/workflows/" + CONFIG[repo]["workflow"],
               created_at=datetime.fromtimestamp(created, timezone.utc).isoformat(),
               status="in_progress", conclusion=None, run_attempt=1)
    return {**row, **overrides}


def job(name, label, **overrides):
    row = dict(name=name, run_id=1, run_attempt=1, status="in_progress", conclusion=None, labels=[label])
    return {**row, **overrides}


SELECTOR = job(turn.ROUTE + " / initial / select", "ubuntu-slim", status="completed", conclusion="success")
BUILD = job("build", "ubuntu-latest", status="completed", conclusion="success")
MAC = job("mac", "macos-15")


class Scheduler(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.lock = self.root / "scheduler.lock"
        self.lock.touch(mode=0o600)
        self.path = self.root / "owner.json"
        self.rows, self.skip, self.ignored = [], set(), set()
        self.missing = set()
        self.jobs = {}
        self.api = patch.object(turn, "read", side_effect=self.read).start()
        self.calls = patch.object(subprocess, "run", side_effect=AssertionError("unexpected command")).start()
        patch.object(turn.time, "time", return_value=NOW).start()
        self.addCleanup(patch.stopall)

    def read(self, repo, path):
        rows = [r for r in self.rows if r["repository"]["full_name"] == repo]
        if path.startswith("/actions/workflows/" + CONFIG[repo]["workflow"] + "/runs?"):
            return dict(workflow_runs=rows)
        for row in rows:
            url = "/actions/runs/" + str(row["id"])
            if path == url:
                return row
            if path == url + "/attempts/1/jobs?per_page=100":
                if row["id"] in self.jobs:
                    jobs = self.jobs[row["id"]]
                    return dict(total_count=len(jobs), jobs=jobs)
                if row["id"] in self.missing:
                    return dict(total_count=0, jobs=[])
                skip = row["id"] in self.skip
                job = dict(name=turn.ROUTE if skip else turn.ROUTE + " / initial / select",
                           conclusion="skipped" if skip else None)
                return dict(total_count=1, jobs=[job])
        self.fail((repo, path))

    def tick(self, now=NOW, configs=CONFIG):
        with contextlib.redirect_stdout(io.StringIO()):
            return turn.assign(configs, self.path, now, self.ignored)

    def test_fifo_with_simultaneous_arrivals_and_restart_between_every_poll(self):
        self.rows = [run(A, 12), run(B, 8), run(C, 11, NOW-1), run(B, 15)]
        for ordinal, (repo, run_id) in enumerate(((C, 11), (B, 8), (A, 12), (B, 15))):
            for elapsed in range(0, 60, 12):
                now = NOW + ordinal * 60 + elapsed
                self.ignored.clear()
                self.rows.reverse()
                owner = self.tick(now)
                self.assertEqual((owner["repo"], owner["run"]), (repo, run_id))
                self.assertEqual(turn.restore(self.path, CONFIG), owner)
                signals = {r: turn.signal_for(r, owner, CONFIG, now) for r in CONFIG}
                self.assertEqual(signals[repo], {"turn-" + str(run_id): [0]})
                self.assertTrue(all("waiting" in signals[r] for r in CONFIG if r != repo))
            row = next(r for r in self.rows if r["id"] == run_id)
            row.update(status="completed", conclusion="cancelled" if ordinal == 1 else "success")
        self.assertIsNone(self.tick(NOW + 240))
        self.assertIsNone(turn.restore(self.path, CONFIG))

    def test_active_owner_outlives_window_even_if_missing_from_discovery(self):
        self.rows = [run(A, 9)]
        old = self.tick()
        self.api.reset_mock()
        self.api.side_effect = lambda repo, path: run(A, 9)
        self.assertEqual(self.tick(NOW + turn.WINDOW + 500), old)
        self.api.assert_called_once_with(A, "/actions/runs/9")

    def test_authoritative_run_read_pins_identity_and_fails_closed(self):
        self.rows = [run(A, 1), run(B, 2)]
        owner = self.tick()
        for response in (OSError("offline"), run(A, 2), run(A, 1, created=NOW-1),
                         run(B, 1), run(A, 1, status="completed"), run(A, 1, status="unknown"),
                         run(A, 1, path=".github/workflows/other.yml")):
            self.api.side_effect = [response]
            with self.assertRaises((ValueError, OSError)):
                self.tick()
            self.assertEqual(turn.restore(self.path, CONFIG), owner)

    def test_hosted_rerun_releases_existing_turn(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.assertEqual(self.tick()["run"], 1)
        self.rows[0]["run_attempt"] = 2
        self.assertEqual(self.tick()["run"], 2)

    def test_hosted_fallback_releases_to_oldest_waiter_and_stays_released_on_restart(self):
        self.rows = [run(A, 1), run(B, 3), run(C, 2)]
        self.jobs[1] = [SELECTOR]
        self.assertEqual(self.tick(configs=HOSTED)["run"], 1)
        self.jobs[1] += [BUILD, MAC]
        # The first attempt is still running, entirely on hosted workers.
        owner = self.tick(NOW + 12, HOSTED)
        self.assertEqual(owner["run"], 2)
        self.assertEqual(turn.restore(self.path, HOSTED), owner)
        self.ignored.clear()
        self.rows[2].update(status="completed", conclusion="success")
        self.assertEqual(self.tick(NOW + 24, HOSTED)["run"], 3)
        self.ignored.clear()
        self.rows[1].update(status="completed", conclusion="success")
        self.assertIsNone(self.tick(NOW + 36, HOSTED))

    def test_hosted_placement_is_opt_in_and_accepts_exact_custom_label(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.jobs[1] = [SELECTOR, BUILD, MAC]
        self.assertEqual(self.tick()["run"], 1)
        self.assertEqual(self.tick(NOW + 12)["run"], 1)
        spec = {**CONFIG[A], "hosted-jobs": {"build": "example-32core", "mac": "macos-15"}}
        configs = turn.config({**CONFIG, A: spec})
        self.assertEqual(self.tick(NOW + 24, configs)["run"], 1)
        self.jobs[1] = [SELECTOR, job("build", "example-32core", status="queued"), MAC]
        self.assertEqual(self.tick(NOW + 36, configs)["run"], 2)
        for invalid in ({}, {"build": "self-hosted"}, {"build": "SELF-HOSTED"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                turn.config({A: {**spec, "hosted-jobs": invalid}})

    def test_ambiguous_or_mixed_assignments_keep_the_existing_owner(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.jobs[1] = [SELECTOR]
        owner = self.tick(configs=HOSTED)
        self.assertEqual(owner["run"], 1)
        cases = {
            "empty": [],
            "missing": [SELECTOR, BUILD],
            "no labels": [SELECTOR, BUILD, dict(MAC, labels=[])],
            "missing labels": [SELECTOR, BUILD, {k: v for k, v in MAC.items() if k != "labels"}],
            "different case": [SELECTOR, BUILD, dict(MAC, labels=["macOS-15"])],
            "extra label": [SELECTOR, BUILD, dict(MAC, labels=["macos-15", "other"])],
            "duplicate": [SELECTOR, BUILD, MAC, MAC],
            "conflict": [SELECTOR, BUILD, MAC, job("mac", "other")],
            "partial placement": [SELECTOR, BUILD, job("mac", "self-hosted")],
            "additional Studio job": [SELECTOR, BUILD, MAC, job("extra", "self-hosted")],
            "Studio alias": [SELECTOR, BUILD, MAC, job("extra", "Self-Hosted")],
            "bad row": [SELECTOR, BUILD, MAC, None],
            "boolean attempt": [SELECTOR, BUILD, dict(MAC, run_attempt=True)],
            "boolean run": [SELECTOR, BUILD, dict(MAC, run_id=True)],
            "wrong run": [SELECTOR, BUILD, dict(MAC, run_id=2)],
            "wrong attempt": [SELECTOR, BUILD, dict(MAC, run_attempt=2)],
            "skipped": [SELECTOR, BUILD, dict(MAC, status="completed", conclusion="skipped")],
            "waiting": [SELECTOR, BUILD, dict(MAC, status="waiting")],
        }
        for case, jobs in cases.items():
            with self.subTest(case=case):
                self.jobs[1] = jobs
                self.assertEqual(self.tick(NOW + 12, HOSTED), owner)
                self.assertEqual(turn.restore(self.path, HOSTED), owner)

    def test_incomplete_or_unavailable_hosted_proof_does_not_clear_owner(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.jobs[1] = [SELECTOR]
        owner = self.tick(configs=HOSTED)
        for response in (OSError("offline"), dict(total_count=4, jobs=[SELECTOR, BUILD, MAC])):
            self.api.side_effect = [self.rows[0], response]
            with self.assertRaises((OSError, ValueError)):
                self.tick(NOW + 12, HOSTED)
            self.assertEqual(turn.restore(self.path, HOSTED), owner)

    def test_skip_forced_hosted_forks_bots_old_runs_and_other_events(self):
        self.rows = [run(A, 1, event="workflow_dispatch"), run(A, 2, run_attempt=2),
                     run(B, 3, head_repository=dict(full_name="Fork/ui")),
                     run(C, 4, actor=dict(login="Dependabot[bot]")), run(B, 5, head_repository=None),
                     run(C, 6, NOW-turn.WINDOW), run(A, 7, event="workflow_run"),
                     run(B, 8, NOW+30), run(C, 9, event="push")]
        self.skip.add(1)
        self.assertEqual(self.tick()["run"], 9)

    def test_late_selector_is_rechecked_and_explicit_hosted_skips_never_own(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.missing.add(1)
        self.assertIsNone(self.tick())
        self.assertNotIn((A, 1), self.ignored)
        self.assertFalse(self.path.exists())
        self.missing.clear()
        self.skip.add(1)
        self.assertEqual(self.tick(NOW + 10)["run"], 2)

    def test_unexpanded_run_cannot_stall_other_repositories(self):
        self.rows = [run(A, 1), run(B, 2)]
        self.missing.add(1)
        self.assertIsNone(self.tick(NOW + 24))
        self.assertEqual(self.tick(NOW + 25)["run"], 2)
        self.missing.clear()
        self.rows[1].update(status="completed", conclusion="success")
        self.assertEqual(self.tick(NOW + 35)["run"], 1)

    def test_initial_selector_requires_pending_or_successful_result(self):
        for result in (None, "success", "skipped", "failure", "cancelled"):
            job = dict(name=turn.ROUTE + " / initial / select", conclusion=result)
            self.api.side_effect = [dict(jobs=[job], total_count=1)]
            self.assertIs(turn.bypassed(dict(repo=B, run=3)), result not in (None, "success"))

    def test_incomplete_job_inventory_cannot_issue_a_permit(self):
        self.api.side_effect = [dict(jobs=[], total_count=1)]
        with self.assertRaises(ValueError):
            turn.bypassed(dict(repo=B, run=3))

    def test_hint_limits_and_no_other_repository_in_signal(self):
        owner = dict(repo=A, run=12, created=NOW)
        self.assertEqual(turn.signal_for(B, None, CONFIG, NOW), {"idle": [0]})
        for age, seconds in ((0, 120), (145, 75), (999, 20)):
            self.assertEqual(turn.signal_for(C, owner, CONFIG, NOW+age), {"waiting": [seconds]})

    def test_config_rejects_case_collision_unknown_keys_and_invalid_paths(self):
        self.assertEqual(turn.config(CONFIG), CONFIG)
        for bad in ({}, {**CONFIG, A.lower(): CONFIG[A]}, {A: dict(CONFIG[A], seconds=True)},
                    {A: dict(CONFIG[A], workflow="../ci.yml")}, {A: dict(CONFIG[A], custom=0)}):
            with self.assertRaises(ValueError):
                turn.config(bad)

    def test_state_and_configuration_files_must_be_private_and_unaliased(self):
        self.path.write_text("null")
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            turn.restore(self.path, CONFIG)
        self.path.chmod(0o600)
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises(ValueError):
            turn.private(alias)
        self.path.write_text('{"repo":"Example/api","run":1,"run":2,"created":1}')
        with self.assertRaises(turn.ERRORS):
            turn.restore(self.path, CONFIG)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            turn.serve(CONFIG, self.root, check=True)

    def test_operator_lock_excludes_second_publisher_before_api_access(self):
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                turn.serve(CONFIG, self.root, check=True)
        self.api.assert_not_called()

    def test_rejected_incomplete_or_foreign_environment_variable_inventory(self):
        info = dict(full_name=A, private=True, archived=False)
        for meta, data in ((dict(info, private=False), []), (info, []),
                           (info, [dict(name=turn.VARIABLE, value=json.dumps(dict(SIGNED, repo=B)))])):
            self.api.side_effect = [meta, dict(total_count=1, variables=data)]
            with self.assertRaises(turn.ERRORS):
                turn.preflight(A)

    def test_write_accepts_only_fresh_repository_bound_environment_turn(self):
        for path, method, signed in ((turn.BASE, "DELETE", SIGNED), (turn.TARGET, "POST", SIGNED),
                                     (turn.BASE, "POST", dict(SIGNED, ts=NOW-30)),
                                     (turn.TARGET, "PATCH", dict(SIGNED, repo=C))):
            with self.assertRaises(turn.ERRORS):
                turn.write(A, path, method, signed)
        self.calls.assert_not_called()
        self.calls.side_effect = None
        for path, method in ((turn.BASE, "POST"), (turn.TARGET, "PATCH")):
            turn.write(A, path, method, SIGNED)
            args, kwargs = self.calls.call_args
            self.assertIn("repos/" + A + path, args[0])
            self.assertIn(method, args[0])
            self.assertNotIn(SIGNED["sig"], " ".join(args[0]))
            body = json.loads(kwargs["input"])
            self.assertEqual(body["name"], "RUNSKI_TURN")
            self.assertEqual(json.loads(body["value"]), SIGNED)

    def test_quota_reserve_protects_registration_and_health_requests(self):
        self.calls.side_effect = None
        for remaining, reset, allowed in [(5000, 3600, True), (700, 900, False),
                                          (700, 350, True), (149, 1, False)]:
            core = dict(limit=5000, remaining=remaining, reset=NOW + reset)
            self.calls.return_value.stdout = json.dumps({"resources": {"core": core}})
            self.assertEqual(turn.quota_available(), allowed)

    def test_low_quota_never_releases_the_existing_owner(self):
        self.rows = [run(A, 1)]
        prior = self.tick()
        with patch.object(turn, "quota_available", return_value=False), patch.object(
                turn.time, "sleep", side_effect=InterruptedError), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(InterruptedError):
                turn.serve(CONFIG, self.root)
        self.assertEqual(turn.restore(self.path, CONFIG), prior)
        self.calls.assert_not_called()

    def test_lost_publish_response_cannot_lose_ownership_and_preview_does_not_write(self):
        self.rows = [run(A, 1), run(B, 2)]
        with patch.object(turn, "quota_available", return_value=True), \
                patch.object(turn, "preflight", return_value=True), \
                patch.dict(turn.forecast, authenticate=lambda d: dict(d, sig="a" * 64)), \
                patch.object(turn, "write", side_effect=OSError("response lost")) as publish, \
                patch.object(turn.time, "sleep", side_effect=InterruptedError), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            turn.serve(CONFIG, self.root, check=True)
            publish.assert_not_called()
            self.assertFalse(self.path.exists())
            with self.assertRaises(InterruptedError):
                turn.serve(CONFIG, self.root)
            publish.assert_called_once()
        self.ignored.clear()
        self.rows.append(run(C, 3, NOW-1))
        self.assertEqual(self.tick()["run"], 1)


if __name__ == "__main__":
    unittest.main()
