"""Offline tests of the private-repository capacity publisher."""
import argparse
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch, call

file = Path(__file__).resolve().parents[2] / "tools/publish-capacity.py"
spec = importlib.util.spec_from_file_location("publisher", file)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
REPO = "Org/repo"
META = {"private": True, "full_name": REPO}
NOW = 1900000000
VALUE = {"v": 1, "repo": REPO, "ts": NOW, "linux": 1, "macos": 0}
VAR = "/actions/variables/RUNSKI_CAPACITY"
SIGNED = dict(VALUE, sig="a"*64)


def runner(i, platform="Linux", *extra, **changes):
    labels = ["self-hosted", platform, "ARM64", "runski-rust", "runski-" + platform + "-arm64", *extra]
    row = dict(id=i, name="must-not-leak", status="online", busy=False,
               labels=[dict(name=label) for label in labels])
    return {**row, **changes}


def batch(*rows, total=None):
    return {"total_count": len(rows) if total is None else total, "runners": list(rows)}


class Capacity(unittest.TestCase):
    def setUp(self):
        self.api = patch.object(p, "api").start()
        self.addCleanup(patch.stopall)
        patch.object(p, "authenticate", side_effect=lambda row: dict(row, sig="a"*64)).start()
        patch.object(p.time, "time", return_value=NOW).start()

    def test_identity(self):
        self.assertEqual(p.repository(REPO), REPO)
        for name in ("a/..", "a/b/c", "a/b%2Fc", "https://github.com/a/b", "a/b?x", "a/b\n"):
            with self.assertRaises(argparse.ArgumentTypeError):
                p.repository(name)
        for meta in (dict(META, private=False), dict(META, full_name="Other/repo"), dict(META, archived=True)):
            self.api.side_effect = [meta]
            with self.assertRaises(p.Invalid):
                p.snapshot(REPO)

    def test_dry_run_and_labels(self):
        rows = batch(runner(1, "Linux", "private"), runner(2, "macOS"), runner(3, busy=True),
                     runner(4, status="offline"), runner(5, labels=[{"name": "runski-linux-arm64"}]))
        self.api.side_effect = [META, rows]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            p.run(REPO)
        self.assertEqual(json.loads(output.getvalue()), dict(VALUE, macos=1))
        self.assertEqual(self.api.call_count, 2)

    def test_pagination_and_inconsistency(self):
        hundred = batch(*map(runner, range(1, 101)), total=101)
        self.api.side_effect = [META, hundred, batch(runner(101), total=101)]
        self.assertEqual(p.snapshot(REPO)["linux"], 101)
        self.api.assert_called_with(REPO, "/actions/runners?per_page=100&page=2")
        for last in (batch(total=101), batch(runner(2), total=101), batch(runner(101), total=102)):
            self.api.side_effect = [META, hundred, last]
            with self.assertRaises(p.Invalid):
                p.snapshot(REPO)

    def test_reject_partial_or_malformed(self):
        for item in (batch(runner(1), total=3), batch(runner(1, busy=0)), batch(runner(True)),
                     batch(runner(1, labels=[None])), batch(runner(1), runner(1, busy=True)),
                     batch(total=10001), batch(total=False)):
            self.api.side_effect = [META, item]
            with self.assertRaises(p.Invalid):
                p.snapshot(REPO)

    def test_create_and_refresh_exact_variable(self):
        for old, path, verb in [(None, "/actions/variables", "POST"),
                                (dict(name=p.VARIABLE, value=json.dumps(SIGNED)), VAR, "PATCH")]:
            self.api.side_effect = [META, batch(runner(1)), old, None]
            p.run(REPO, once=True)
            repo, actual, method, data = self.api.call_args.args
            self.assertEqual((repo, actual, method), (REPO, path, verb))
            self.assertEqual(set(data), {"name", "value"})
            self.assertEqual(data["name"], p.VARIABLE)
            self.assertEqual(json.loads(data["value"]), SIGNED)

    def test_foreign_value_preserved(self):
        for foreign in (dict(SIGNED, sig="not-a-tag"), dict(SIGNED, repo="Org/other"), dict(SIGNED, linux=True), dict(VALUE, v=2),
                        dict(VALUE, extra="bad"), dict(VALUE, ts=NOW+5), dict(VALUE, v=True), {}):
            self.api.reset_mock()
            self.api.side_effect = [dict(name=p.VARIABLE, value=json.dumps(foreign))]
            with self.assertRaises(p.Invalid):
                p.publish(SIGNED)
            self.api.assert_called_once_with(REPO, VAR)

    def test_refresh_change_and_backoff(self):
        samples = [VALUE, dict(VALUE, ts=NOW+15), dict(VALUE, ts=NOW+90), dict(VALUE, ts=NOW+105, linux=0)]
        with patch.object(p, "snapshot", side_effect=[p.Invalid(), p.Invalid(), *samples]), \
                patch.object(p, "publish") as publish, contextlib.redirect_stderr(io.StringIO()), \
                patch.object(p.time, "sleep", side_effect=[None]*5+[KeyboardInterrupt]) as sleep:
            with self.assertRaises(KeyboardInterrupt):
                p.run(REPO, serve=True)
        self.assertEqual(publish.call_args_list, [call(dict(samples[n],sig="a"*64)) for n in [0, 2, 3]])
        self.assertEqual(sleep.call_args_list, [call(t) for t in [30, 60, 15, 15, 15, 15]])


class Transport(unittest.TestCase):
    @patch.object(p.subprocess, "run")
    def test_sign_before_publishing(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, b"a"*64+b"\n")
        self.assertEqual(p.authenticate(VALUE), SIGNED)
        self.assertEqual(run.call_args.args[0][1:5], ["discovery", "sign", "--repo", REPO])
        run.return_value = subprocess.CompletedProcess([], 0, b"no signature")
        with self.assertRaises(p.Invalid):
            p.authenticate(VALUE)

    @patch.object(p.subprocess, "run")
    def test_explicit_host_no_error_body(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, b'{"status":"404"}')
        self.assertIsNone(p.api(REPO, VAR))
        self.assertEqual(run.call_args.args[0][:4], ["gh", "api", "--hostname", "github.com"])
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        run.return_value = subprocess.CompletedProcess([], 1, b'{"status":"403","message":"private"}')
        with self.assertRaises(p.Invalid) as error:
            p.api(REPO, VAR)
        self.assertNotIn("private", str(error.exception))


if __name__ == "__main__":
    unittest.main()
