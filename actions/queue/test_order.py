"""Offline coverage of workflow age, queue ordering and the read-only API."""
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import order

NOW = 1900000000
ENV = dict(GITHUB_REPOSITORY="example/project", GITHUB_RUN_ID="41", GITHUB_RUN_ATTEMPT="1",
           QUEUE_TOKEN="test-token", QUEUE_SERIAL="true")


def stamp(age):
    return datetime.fromtimestamp(NOW - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(number=41, age=60, **options):
    repo = {"full_name": ENV["GITHUB_REPOSITORY"]}
    record = dict(repository=repo, head_repository=repo, id=number, workflow_id=22, actor={"login": "tester"},
                  event="pull_request", status="in_progress", conclusion=None, run_attempt=1,
                  created_at=stamp(age), run_started_at=stamp(10))
    return {**record, **options}


def page(*rows, count=None):
    return {"total_count": len(rows) if count is None else count, "workflow_runs": list(rows)}


class Order(unittest.TestCase):
    def setUp(self):
        self.read = patch.object(order, "_read").start()
        self.addCleanup(patch.stopall)

    def inspect(self, *rows, current=None, **updates):
        current = current or run()
        sets = [page(*[x for x in rows if x["status"] == status]) for status in order.ACTIVE]
        self.read.side_effect = [current, *sets]
        return order.position(dict(ENV, **updates), NOW)

    def test_serial_disabled_fetches_only_the_callers_age(self):
        self.assertEqual(self.inspect(run(1, 120), QUEUE_SERIAL="false"), (NOW-60, 0))
        self.read.assert_called_once_with(ENV["GITHUB_REPOSITORY"], ENV["QUEUE_TOKEN"], "runs/41")

    def test_earliest_active_by_creation_then_run_id(self):
        for state in order.ACTIVE:
            with self.subTest(state=state):
                self.assertEqual(self.inspect(run(), run(8, 10), run(88, 60), run(40, 60, status=state)),
                                 (NOW-60, 40))
        result = self.inspect(run(5, 75), run(6, 111, event="workflow_dispatch", status="waiting"),
                              run(1, 110, event="push"))
        self.assertEqual(result, (NOW-60, 6))
        self.assertEqual(self.inspect(run(1, age=10), run(100)), (NOW-60, 0))

    def test_unrelated_runs_do_not_occupy_the_lane(self):
        for updates in (dict(head_repository=dict(full_name="fork/project")), dict(head_repository=None),
                        dict(actor={"login": "dependabot[bot]"}), dict(status="completed", conclusion="cancelled"),
                        dict(event="schedule"), dict(event="pull_request_target")):
            with self.subTest(**updates):
                self.assertEqual(self.inspect(run(1, 300, **updates)), (NOW-60, 0))
        for updates in (dict(id=100), dict(run_attempt=2), dict(created_at=stamp(-90)), dict(head_repository=None),
                        dict(repository={"full_name": "another/repo"}), dict(created_at="invalid")):
            with self.subTest(**updates), self.assertRaises(ValueError):
                self.inspect(current=run(**updates))

    def test_attempts_use_their_actual_start_or_creation_as_fallback(self):
        rerun = run(1, age=6000, run_attempt=2, run_started_at=stamp(3))
        self.assertEqual(self.inspect(rerun), (NOW-60, 0))
        self.assertEqual(self.inspect(run(5, 500), current=run(age=6000, run_attempt=3), GITHUB_RUN_ATTEMPT="3"),
                         (NOW-10, 5))
        self.assertEqual(self.inspect(current=run(run_attempt=2, run_started_at=None), GITHUB_RUN_ATTEMPT="2"),
                         (NOW-60, 0))
        with self.assertRaises(ValueError):
            self.inspect(run(3, run_attempt=2, run_started_at=stamp(100)))

    def test_status_filter_transitions_and_page_integrity(self):
        # Runs can transition between status requests.
        prev = run(3, 100)
        self.read.side_effect = [run(), page(), page(), page(), page(dict(prev, status="queued")), page(prev)]
        self.assertEqual(order.position(ENV, NOW), (NOW-60, 3))
        first = page(*[run(i+100, 1) for i in range(100)], count=101)
        self.read.side_effect = [run(), first, page(prev, count=101), *[page() for _ in range(4)]]
        self.assertEqual(order.position(ENV, NOW), (NOW-60, 3))
        for bad in ([page(count=1)], [page(count=True)], [page(count=301)], [page(run(workflow_id=88))],
                    [first, page(prev, count=102)], [first, page(run(101), count=101)]):
            with self.assertRaises(ValueError):
                self.read.side_effect = [run(), *bad]
                order.position(ENV, NOW)

    def test_old_queued_record_requires_a_fresh_empty_attempt(self):
        old = run(9, 7200, status="queued", updated_at=stamp(7200))
        self.read.side_effect = [run(), page(), page(), page(), page(old), old,
                                 dict(total_count=0, jobs=[]), page(run(3, 200))]
        self.assertEqual(order.position(ENV, NOW), (NOW-60, 3))
        self.assertEqual(self.read.call_args_list[-2].args[2], "runs/9/attempts/1/jobs?per_page=1")
        self.read.side_effect = [old, dict(total_count=1, jobs=[{"id": 1}])]
        self.assertFalse(order._abandoned(old, ENV["GITHUB_REPOSITORY"], "stub", NOW))
        for bad in (dict(total_count=False, jobs=[]), dict(total_count=0, jobs=[{}]), {}):
            self.read.side_effect = [old, bad]
            with self.assertRaises(ValueError):
                order._abandoned(old, ENV["GITHUB_REPOSITORY"], "stub", NOW)

    def test_never_ignore_active_recent_or_changed_attempts(self):
        old = run(9, 7200, status="queued", updated_at=stamp(7200))
        for item in (dict(old, status="in_progress"), dict(old, updated_at=stamp(50)),
                     dict(old, run_attempt=2, run_started_at=stamp(10))):
            self.assertFalse(order._abandoned(item, ENV["GITHUB_REPOSITORY"], "stub", NOW))
            self.read.side_effect = [item]
            self.assertFalse(order._abandoned(old, ENV["GITHUB_REPOSITORY"], "stub", NOW))
        with patch.object(order.time, "time", return_value=NOW):
            self.read.side_effect = [old, old, dict(total_count=0, jobs=[])]
            self.assertEqual(order.predecessor(ENV, 9), (False, None))

    def test_poll_exact_predecessor(self):
        self.read.side_effect = [run(5, status="queued"), run(5, status="completed", conclusion="cancelled"), run(3)]
        self.assertEqual(order.predecessor(ENV, 5), (True, None))
        self.assertEqual(order.predecessor(ENV, 5), (False, None))
        with self.assertRaises(ValueError):
            order.predecessor(ENV, 5)
        self.assertEqual(self.read.call_args.args[-1], "runs/5")

    def test_only_completed_predecessors_supply_a_handoff_timestamp(self):
        self.read.side_effect = [run(5, updated_at=stamp(9)),
                                 run(5, status="completed", conclusion="failure", updated_at=stamp(7)),
                                 run(5, status="completed", updated_at="invalid")]
        self.assertEqual(order.predecessor(ENV, 5), (True, None))
        self.assertEqual(order.predecessor(ENV, 5, NOW), (False, NOW - 7))
        with self.assertRaises(ValueError):
            order.predecessor(ENV, 5, NOW)

    def test_newer_rerun_of_predecessor_cannot_block_the_waiter(self):
        self.read.side_effect = [run(5, age=600, run_attempt=2, run_started_at=stamp(age))
                                 for age in (70, 60, 5)]
        self.assertEqual(order.predecessor(ENV, 5, NOW-60), (True, None))
        self.assertEqual(order.predecessor(ENV, 5, NOW-60), (True, None))
        self.assertEqual(order.predecessor(ENV, 5, NOW-60), (False, None))

    def test_malformed_inputs_never_make_a_request(self):
        for update in [dict(GITHUB_REPOSITORY="../bad"), dict(GITHUB_RUN_ID="4/../../"),
                       dict(GITHUB_RUN_ATTEMPT="0"), dict(QUEUE_TOKEN="bad\nheader"), dict(QUEUE_SERIAL="yes")]:
            with self.assertRaises(ValueError):
                order.position(dict(ENV, **update), NOW)
        for invalid in (True, "5", -1, 0, None):
            with self.assertRaises(ValueError):
                order.predecessor(ENV, invalid)
        self.read.assert_not_called()


class Transport(unittest.TestCase):
    @patch.object(order, "build_opener")
    def test_fixed_endpoint_and_redacted_failures(self, opener):
        request = opener.return_value.open
        request.return_value = io.BytesIO(json.dumps(run()).encode())
        self.assertEqual(order.predecessor(dict(ENV, GITHUB_API_URL="https://invalid.invalid"), 41), (True, None))
        arg = request.call_args.args[0]
        self.assertEqual(arg.full_url, "https://api.github.com/repos/example/project/actions/runs/41")
        self.assertEqual(arg.get_method(), "GET")
        self.assertEqual(arg.get_header("Authorization"), "Bearer test-token")
        self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, None, None, None, None))
        for raw in (b"[0]", b"not-json", b"x"*(order.MAX_BYTES+1)):
            with self.assertRaises(ValueError):
                request.return_value = io.BytesIO(raw)
                order.predecessor(ENV, 41)
        for failure in (HTTPError("private", 403, ENV["QUEUE_TOKEN"], {}, io.BytesIO(b"private")),
                        TimeoutError("private")):
            request.side_effect = failure
            with self.assertRaisesRegex(ValueError, "^Workflow queue unavailable$"):
                order.predecessor(ENV, 41)


if __name__ == "__main__":
    unittest.main()
