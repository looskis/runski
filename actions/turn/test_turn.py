"""Offline tests of the job that waits for a shared Studio."""
import contextlib
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import turn

KEY, NOW, REPO = "5" * 64, 1900000000, "Example/api"
PLAN = {"lint": dict(pool="big", studio=200, hosted=900), "test": dict(pool="big", studio=190, hosted=700),
        "docs": dict(pool="small", studio=30, hosted=40, wait=False)}


def sign(text):
    return hmac.digest(bytes.fromhex(KEY), text.encode(), "sha256").hex()


def answer(body, ts=NOW, repo=REPO, run=8, attempt=1, signature=None):
    digest = hashlib.sha256(f"runski-turn-v2\n{run}\n{attempt}\n{body}".encode()).hexdigest()
    signature = signature or sign(f"runski-forecast-v1\n{repo}\n{ts}\n{digest}")
    return f"refs/runski/turn/8/1/{ts}.{body}.{signature}"


def report(ts=NOW):
    pools = {"idle": [0]}
    digest = hashlib.sha256(json.dumps(pools, separators=(",", ":")).encode()).hexdigest()
    return json.dumps(dict(v=1, repo=REPO, ts=ts, pools=pools, sig=sign(f"runski-forecast-v1\n{REPO}\n{ts}\n{digest}")))


class Response(io.BytesIO):
    headers = {"ETag": 'W/"1"'}


class Waiting(unittest.TestCase):
    def setUp(self):
        self.now, self.refs = NOW, {}
        self.env = dict(GITHUB_REPOSITORY=REPO, GITHUB_SHA="c" * 40, GITHUB_RUN_ID="8", GITHUB_RUN_ATTEMPT="1",
                        QUEUE_KEY=KEY, QUEUE_TOKEN="token", QUEUE_PLAN=json.dumps(PLAN), QUEUE_TURN=report())
        self.requests = []
        opener = patch.object(turn, "build_opener").start()
        opener.return_value.open.side_effect = self.fetch
        patch.object(turn.time, "time", side_effect=lambda: self.now).start()
        patch.object(turn.time, "sleep", side_effect=self.sleep).start()
        self.pins = patch.object(turn.plan, "matches", return_value=True).start()
        self.addCleanup(patch.stopall)

    def sleep(self, seconds):
        self.now += seconds

    def fetch(self, request, timeout):
        """Answers become visible at their time, like refs that the Studio creates while a job waits."""
        self.requests.append(request)
        visible = [dict(ref=ref) for ts, ref in self.refs.items() if ts <= self.now]
        return Response(json.dumps(visible).encode())

    def decide(self, **env):
        self.said = io.StringIO()
        with contextlib.redirect_stdout(self.said):
            routes, count = turn.decide({**self.env, **env})
        return {k for k, on in routes.items() if on}, count, self.now - NOW

    def test_waits_through_several_answers_and_takes_the_reported_workers(self):
        self.refs = {NOW: answer("wait.60"), NOW + 40: answer("wait.18", NOW + 40), NOW + 62: answer("go.big_2.small_1", NOW + 62)}
        self.assertEqual(self.decide(), ({"lint", "test", "docs"}, 3, 62))
        self.assertIn("Waiting saves up to 640s", self.said.getvalue())
        request = self.requests[-1]
        self.assertEqual(request.full_url, "https://api.github.com/repos/Example/api/git/matching-refs/runski/turn/8/1/")
        self.assertEqual(request.get_header("If-none-match"), 'W/"1"')

    def test_companion_job_never_waits(self):
        self.refs = {NOW: answer("go.big_2")}
        self.assertEqual(self.decide(), ({"lint", "test"}, 2, 0))
        self.assertIn("Hosted: docs", self.said.getvalue())

    def test_sharing_one_worker_when_only_one_is_idle(self):
        share = json.dumps(dict(job="lint", seconds=260, pins={"a": "b" * 64}, **{"with": "test"}))
        self.refs = {NOW: answer("go.big_1")}
        self.assertEqual(self.decide(QUEUE_SHARE=share)[:2], ({"lint", "test", "shared"}, 1))
        self.refs = {NOW: answer("go.big_2")}
        self.assertEqual(self.decide(QUEUE_SHARE=share)[:2], ({"lint", "test"}, 2))

    def test_forged_foreign_expired_or_malformed_answers_are_ignored(self):
        good = answer("go.big_2")
        for bad in (answer("go.big_2", signature="0" * 64), answer("go.big_2", run=9), answer("go.big_2", attempt=2),
                    answer("go.big_2", repo="Example/ui"), answer("go.big_2", NOW - 91), answer("go.big_2", NOW + 300),
                    good.replace("big_2", "big_9"), good.replace("/8/1/", "/8/2/"), good + "/x", answer("stop.1")):
            self.now, self.refs = NOW, {NOW: bad}
            with self.subTest(bad):
                self.assertEqual(self.decide()[:2], (set(), 0))
                self.assertLessEqual(self.now - NOW, turn.FIRST_ANSWER + turn.POLL)
                self.assertIn("No answer", self.said.getvalue())

    def test_hosted_runners_win_when_the_wait_costs_more_than_it_saves(self):
        for eta, chosen in ((679, True), (681, False)):
            self.now, self.refs = NOW, {NOW: answer(f"wait.{eta}"), NOW + 2: answer("go.big_2", NOW + 2)}
            with self.subTest(eta):
                self.assertEqual(bool(self.decide()[0]), chosen)
        self.now, self.refs = NOW, {NOW: answer("wait.30")}
        self.assertEqual(self.decide(QUEUE_LIMIT="20"), (set(), 0, 0))

    def test_changed_pinned_file_is_reported_and_only_moves_its_own_job(self):
        self.pins.side_effect = lambda repo, sha, path, digest, token: path != "tools.toml"
        pinned = {**PLAN, "lint": dict(PLAN["lint"], pin=dict(path="tools.toml", sha256="a" * 64)),
                  "test": dict(PLAN["test"], hosted=1500)}
        self.refs = {NOW: answer("go.big_1")}
        self.assertEqual(self.decide(QUEUE_PLAN=json.dumps(pinned))[:2], ({"test"}, 1))
        self.assertIn("::warning title=Studio::lint uses a hosted runner because tools.toml", self.said.getvalue())
        only = {"lint": pinned["lint"]}
        self.requests.clear()
        self.assertEqual(self.decide(QUEUE_PLAN=json.dumps(only))[:2], (set(), 0))
        self.assertFalse(self.requests)

    def test_offline_studio_or_missing_key_never_waits(self):
        for env in (dict(QUEUE_TURN="{}"), dict(QUEUE_TURN=report(NOW - 151)),
                    dict(QUEUE_TURN=report().replace(REPO, "Example/ui"))):
            with self.subTest(env):
                self.assertEqual(self.decide(**env), (set(), 0, 0))
        self.assertFalse(self.requests)

    def test_unreachable_github_ends_in_hosted_runners(self):
        self.fetch = None
        for error in (OSError("offline"), HTTPError("u", 304, "", {}, io.BytesIO()), HTTPError("u", 500, "", {}, io.BytesIO())):
            self.now = NOW
            turn.build_opener.return_value.open.side_effect = error
            self.assertEqual(self.decide()[:2], (set(), 0))

    def outputs(self, **env):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "output")
            with patch.dict(os.environ, {**self.env, **env, "GITHUB_OUTPUT": str(path)}), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                turn.main()
            self.said = said.getvalue()
            return dict(line.split("=", 1) for line in path.read_text().splitlines())

    def test_routes_name_their_attempt_so_a_partial_rerun_cannot_reuse_them(self):
        self.refs = {NOW: answer("go.big_2")}
        self.assertEqual(self.outputs(), dict(routes='{"lint":1,"test":1}', workers="2"))
        digest = answer("go.big_2", attempt=3).replace("/8/1/", "/8/3/")
        self.refs = {NOW: digest}
        self.assertEqual(self.outputs(GITHUB_RUN_ATTEMPT="3"), dict(routes='{"lint":3,"test":3}', workers="2"))

    def test_every_error_falls_back_without_showing_private_values(self):
        for env in (dict(QUEUE_PLAN="{"), dict(QUEUE_KEY=""), dict(QUEUE_LIMIT="-1"), dict(QUEUE_PLAN="[]")):
            with self.subTest(env):
                self.assertEqual(self.outputs(**env), dict(routes="{}", workers=""))
                self.assertIn("::warning title=Studio::Invalid plan", self.said)
                self.assertNotIn(KEY, self.said)


if __name__ == "__main__":
    unittest.main()
