"""Offline tests of repository-scoped pool availability forecasts."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

file = Path(__file__).resolve().parents[2] / "tools/publish-forecast.py"
spec = importlib.util.spec_from_file_location("forecast", file)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
REPO = "Example/app"
INFO = dict(full_name=REPO, private=True, archived=False)
NOW = 1900000000
NAME = "build." + "a" * 20
VAR = "/environments/runski-routing/variables/RUNSKI_FORECAST"
DATA = dict(v=1, repo=REPO, ts=NOW, pools={"web": [135], "build": [0, 12, 86400]})
SIGNED = dict(DATA, sig="a" * 64)


def worker(name=NAME, i=1, platform="Linux", profile="rust", **changes):
    labels = ["self-hosted", platform, "ARM64", "runski-" + platform.lower(),
              "runski-" + platform.lower() + "-arm64", "large", "runski-lease-" + "c"*24]
    if profile != "base":
        labels.append("runski-" + profile)
    row = dict(name=name, id=i, status="online", busy=False, os=platform,
               labels=[dict(name=x) for x in labels])
    return {**row, **changes}


def batch(*rows, total=None):
    return dict(total_count=len(rows) if total is None else total, runners=list(rows))


class Forecast(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = self.root / "apps"
        self.cfg.mkdir(mode=0o700)
        self.api = patch.object(p, "api").start()
        self.clock = patch.object(p.time, "time", return_value=NOW).start()
        self.addCleanup(patch.stopall)
        self.history = {}
        self.config()
        self.lease()

    def write(self, file, data):
        file.write_text(data)
        file.chmod(0o600)
        return file

    def config(self, name="build", slots=1, platform="linux", profile="rust", **changes):
        data = dict(pool=name, repository=REPO, labels=["large"], platform=platform,
                    profile=profile, hosts=[dict(alias="localhost", slots=slots)])
        if platform == "macos":
            data["image"] = "ghcr.io/cirruslabs/macos-fixture@sha256:" + "b"*64
        data.update(changes)
        return self.write(self.cfg / (name + ".json"), json.dumps(data))

    def lease(self, name=NAME, age=20, owner=REPO, alias="localhost"):
        file = self.write(self.root / (name + ".active"), f"{owner} {alias}\n")
        os.utime(file, (NOW-age, NOW-age))
        return file

    def sample(self, *rows, durations=None):
        self.api.side_effect = [INFO, batch(*rows)]
        return p.snapshot(REPO, self.cfg, self.root, durations, self.history)["pools"]

    def test_profiles_sorted_slots_and_no_foreign_runs(self):
        self.config(slots=4)
        self.config("browser", profile="web")
        self.config("native", platform="macos")
        self.config("other", repository="Other/app")
        self.config("minimal", profile="base")
        self.config("ready", profile="web", prepared=True)
        self.lease("ready."+"b"*20, age=5)
        self.lease("build."+"b"*20, age=30)
        self.lease("build."+"c"*20, age=45)
        self.lease("browser."+"b"*20)
        self.lease("native."+"b"*20)
        self.lease("minimal."+"b"*20)
        self.lease("build."+"d"*20, owner="Other/app")
        self.lease("build."+"e"*20, alias="remote")
        self.lease("build.abc")
        got = self.sample(worker(), worker("minimal."+"b"*20, 2, profile="base"),
                          worker("build."+"d"*20, 3), worker("build."+"e"*20, 4),
                          worker("build.abc", 5), worker("build."+"f"*20, 6))
        self.assertEqual(got, {"build": [0, 70, 85, 86400], "native": [22],
                               "browser": [115], "minimal": [0], "ready": [20]})

    def test_busy_replacement_and_stuck_guard(self):
        durations = self.write(self.cfg / "estimates.json", '{"build":120}')
        self.assertEqual(self.sample(worker(busy=True), durations=durations)["build"], [235])
        self.clock.return_value = NOW + 90
        self.assertEqual(self.sample(worker(busy=True), durations=durations)["build"], [145])
        self.clock.return_value = NOW + 190
        self.assertEqual(self.sample(worker(busy=True), durations=durations)["build"], [86400])
        self.assertEqual(self.sample(worker(), durations=durations)["build"], [86400])
        self.assertEqual(self.sample()["build"], [86400])
        self.assertEqual(self.sample(worker(i=99))["build"], [86400])

    def test_ssh_hosts_are_counted_only_with_matching_leases(self):
        self.config(hosts=[dict(alias="mini-a", slots=2), dict(alias="mini-b", slots=1)])
        a, b, foreign, stranger = ["build." + digit*20 for digit in "bcde"]
        self.lease(a, alias="mini-a")
        self.lease(b, alias="mini-b")
        self.lease(foreign, alias="mini-a", owner="Other/app")
        self.lease(stranger, alias="mini-c")
        rows = [worker(), worker(a, 2), worker(b, 3), worker(foreign, 4), worker(stranger, 5)]
        # The original localhost lease and both foreign records are ignored.
        self.assertEqual(self.sample(*rows), {"build": [0, 0, p.UNKNOWN]})
        rows[2]["busy"] = True
        self.assertEqual(self.sample(*rows), {"build": [0, p.UNKNOWN, p.UNKNOWN]})
        rows[2]["busy"] = False
        self.assertEqual(self.sample(*rows), {"build": [0, p.UNKNOWN, p.UNKNOWN]})
        self.lease(a, alias="mini-b")
        with self.assertRaises(p.Invalid):  # Two leases on b even though a has free slots.
            self.sample(*rows)
        self.lease(b, alias="mini-a")
        self.assertEqual(self.sample(*rows), {"build": [p.UNKNOWN] * 3})

    def test_four_host_forecast_and_loss(self):
        self.config(hosts=[dict(alias=f"mini-{i}", slots=1) for i in range(4)])
        rows = []
        for i in range(4):
            name = "build." + str(i) * 20
            self.lease(name, alias=f"mini-{i}")
            rows.append(worker(name, i + 1))
        self.assertEqual(self.sample(*rows), {"build": [0] * 4})
        rows[0]["status"] = "offline"
        rows[1]["labels"].pop()
        self.assertEqual(self.sample(*rows[:-1]), {"build": [0] + [p.UNKNOWN] * 3})

    def test_large_pool_file_does_not_increase_lease_size_limit(self):
        path = self.config(hosts=[dict(alias=f"mini-{i}", slots=1, cpus=8, memory=10) for i in range(64)])
        self.assertGreater(path.stat().st_size, 2048)
        self.lease(alias="mini-0", age=0)
        self.clock.return_value = NOW + 0.75
        os.utime(self.root / (NAME + ".active"), (NOW + 0.5, NOW + 0.5))
        self.assertEqual(self.sample(worker()), {"build": [0] + [p.UNKNOWN] * 63})
        self.write(self.root / (NAME + ".active"), "x" * 2048)
        with self.assertRaises(ValueError):
            self.sample(worker())

    def test_unknown_and_offline_never_turn_idle(self):
        self.assertEqual(self.sample(worker(busy=True))["build"], [86400])
        self.history.clear()
        self.assertEqual(self.sample(worker(status="offline"))["build"], [95])
        self.assertEqual(self.sample(worker())["build"], [0])
        self.assertEqual(self.sample(worker(status="offline"))["build"], [86400])
        self.assertEqual(self.sample()["build"], [86400])
        self.history.clear()
        for age in (-25, 300):
            self.lease(age=age)
            self.assertEqual(self.sample()["build"], [86400])
        self.lease(age=60*120)
        self.assertEqual(self.sample(worker())["build"], [86400])
        self.lease().unlink()
        self.assertEqual(self.sample(worker())["build"], [86400])

    def test_label_platform_and_profile_mismatch(self):
        full = worker()["labels"]
        for row in (worker(os="Windows"), worker(profile="web"), worker(profile="base"),
                    worker(labels=full+[dict(name="unrelated")]), worker(labels=full[1:]),
                    worker(labels=[x for x in full if x["name"] != "large"])):
            self.history.clear()
            self.assertEqual(self.sample(row)["build"], [86400])
        self.history.clear()
        self.assertEqual(self.sample(worker(labels=[x for x in full if "lease-" not in x["name"]]))["build"], [0])

    def test_rosetta_requires_matching_configuration_and_runner(self):
        labels = worker(profile="base")["labels"]
        translated = labels + [dict(name="runski-rosetta")]
        self.config(profile="base", rosetta=True)
        for actual, expected in (
            (translated, 0),
            (labels, p.UNKNOWN),
            (translated + [dict(name="unrelated")], p.UNKNOWN),
            (translated + [dict(name="runski-lease-" + "f"*24)], p.UNKNOWN),
        ):
            with self.subTest(labels=actual):
                self.history.clear()
                self.assertEqual(self.sample(worker(labels=actual))["build"], [expected])
        self.config(profile="base")
        self.history.clear()
        self.assertEqual(self.sample(worker(labels=translated))["build"], [p.UNKNOWN])

    def test_bad_files_and_permissions(self):
        lease = self.lease()
        lease.chmod(0o644)
        with self.assertRaises(ValueError):
            self.sample(worker())
        lease.rename(self.root/"existing")
        lease.symlink_to(self.root/"existing")
        with self.assertRaises(ValueError):
            self.sample(worker())
        lease.unlink()
        self.cfg.chmod(0o755)
        with self.assertRaises(p.Invalid):
            self.sample()
        self.cfg.chmod(0o700)
        for contents in ('{"build":true}', '{"build":0}', '{"build":1,"build":3}', '["build"]'):
            with self.assertRaises(p.Invalid):
                self.sample(durations=self.write(self.root/"duration.json", contents))
        external = dict(alias="external", slots=1)
        for changes in [dict(hosts=[external, dict(alias="localhost", slots=1)]),
                        dict(hosts=[external, dict(alias="another", slots=64)]),
                        dict(hosts=[external], prepared=True, warm={"disk": 30, "workflow": ".github/workflows/a.yml"}),
                        dict(profile="unknown")]:
            self.config(**changes)
            with self.assertRaises((ValueError, p.Invalid)):
                self.sample()
        self.config()
        self.lease()
        self.lease("build." + "c"*20)
        with self.assertRaises(p.Invalid):
            self.sample()

    def test_identity_and_inventory(self):
        for name in ("a/b/c", "a/..", "a/b?foo", "a/b\n"):
            with self.assertRaises(argparse.ArgumentTypeError):
                p.repository(name)
        for changes in (dict(private=False), dict(archived=True), dict(full_name="Other/app")):
            self.api.side_effect = [dict(INFO, **changes)]
            with self.assertRaises(p.Invalid):
                p.snapshot(REPO, self.cfg, self.root, None, {})
        for bad in (batch(worker(), total=2), batch(total=False), batch(worker(), worker()),
                    batch(worker(), worker(i=2)), batch(worker(busy=0)), batch(worker(labels=[None])),
                    batch(worker(i=True)), batch(worker(status="unknown"))):
            self.api.side_effect = [bad]
            with self.assertRaises(p.Invalid):
                p.inventory(REPO)
        first = batch(*(worker(str(n), n) for n in range(1, 101)), total=101)
        self.api.side_effect = [first, batch(worker(i=101), total=101)]
        self.assertEqual(len(p.inventory(REPO)), 101)
        self.api.assert_called_with(REPO, "/actions/runners?per_page=100&page=2")

    def test_unpublished_preview(self):
        self.api.side_effect = [INFO, batch(worker())]
        with patch.object(p, "authenticate") as auth, contextlib.redirect_stdout(io.StringIO()) as out:
            p.run(REPO, self.cfg, self.root)
        auth.assert_not_called()
        self.assertEqual(json.loads(out.getvalue()), dict(v=1, repo=REPO, ts=NOW, pools={"build":[0]}))
        self.assertEqual(self.api.call_count, 2)

    def test_only_publish_to_owned_environment_variable(self):
        for old, path, action in ((None, VAR.rsplit("/",1)[0], "POST"),
                                  (dict(name=p.VARIABLE, value=json.dumps(SIGNED)), VAR, "PATCH")):
            self.api.side_effect = [old, None]
            p.publish(SIGNED)
            self.api.assert_called_with(REPO, path, action,
                                        dict(name="RUNSKI_FORECAST",value=json.dumps(SIGNED,separators=(",",":"))))
        for bad in [dict(SIGNED, repo="other/app"), dict(SIGNED, extra=1), dict(SIGNED, sig="A"*64),
                    dict(SIGNED, v=True), dict(SIGNED, ts=NOW+15), dict(SIGNED, pools={}),
                    *[dict(SIGNED, pools={"bad": slots}) for slots in ([3,0], [0]*65, [], [True], [86401])]]:
            self.api.reset_mock()
            self.api.side_effect = [dict(name=p.VARIABLE, value=json.dumps(bad))]
            with self.assertRaises(p.Invalid):
                p.publish(SIGNED)
            self.api.assert_called_once_with(REPO, VAR)

    def test_heartbeat_and_changes(self):
        def later(elapsed, slots):
            return dict(DATA, ts=NOW+elapsed, pools={"web":[135-elapsed], "build": slots})
        self.assertFalse(p.due(DATA, later(8, [0,4,86400])))
        self.assertTrue(p.due(DATA, later(8, [0,0,86400])))
        self.assertTrue(p.due(DATA, later(8, [0,4,85])))
        self.assertTrue(p.due(DATA, later(8, [0,4])))
        idle = dict(DATA, pools={"web":[0]})
        self.assertFalse(p.due(idle,dict(idle,ts=NOW+30)))
        self.assertTrue(p.due(idle,dict(idle,ts=NOW+45)))

    def test_server_metadata_refresh_and_failure_backoff(self):
        with patch.object(p, "snapshot", side_effect=[p.Invalid(), DATA, DATA, DATA]) as snap, \
                patch.object(p, "publish") as publish, patch.object(p, "authenticate", return_value=SIGNED), \
                patch.object(p.time, "monotonic", side_effect=[t for t in [0,30,45,210] for _ in range(2)]), \
                patch.object(p.time, "sleep", side_effect=[None]*3+[KeyboardInterrupt]) as sleep, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                p.run(REPO, self.cfg, self.root, serve=True)
        self.assertEqual([c.kwargs["check_repo"] for c in snap.call_args_list], [True,True,False,True])
        self.assertEqual(sleep.call_args_list, [call(30),call(15),call(15),call(15)])
        publish.assert_called_once_with(SIGNED)


class Transport(unittest.TestCase):
    @patch.object(p.subprocess, "run")
    def test_exact_canonical_digest_and_signer(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, b"a"*64+b"\n")
        self.assertEqual(p.authenticate(DATA), SIGNED)
        digest = hashlib.sha256(b'{"build":[0,12,86400],"web":[135]}').hexdigest()
        self.assertEqual(run.call_args.args[0][1:], ["discovery", "sign-forecast", "--repo", REPO,
                                                   "--timestamp", str(NOW), "--digest", digest])
        run.return_value = subprocess.CompletedProcess([], 0, b"BAD")
        with self.assertRaises(p.Invalid):
            p.authenticate(DATA)

    @patch.object(p.subprocess, "run")
    def test_transport_redacts_authentication_and_limits_404(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, b'{"status":"404"}')
        self.assertIsNone(p.api(REPO, VAR))
        self.assertNotIn("token", " ".join(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        with self.assertRaises(p.Invalid):
            p.api(REPO, "/actions/runners")
        with self.assertRaises(p.Invalid):
            p.api(REPO, "/other", "POST", dict(name=p.VARIABLE))


if __name__ == "__main__":
    unittest.main()
