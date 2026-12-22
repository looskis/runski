"""Offline tests of the Studio installer, with simulated launchd and GitHub."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("studio", Path(__file__).resolve().parents[2] / "tools/studio.py")
studio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(studio)
REPO = "Example/api"
DATA = {"turns": {REPO: {"workflow": "ci.yml", "seconds": 200}}, "pools": [
    {"repository": REPO, "pool": "build", "labels": ["build"], "prepared": True, "idle": 2,
     "hosts": [{"alias": "localhost", "slots": 4, "cpus": 2, "memory": 4}]},
    {"repository": REPO, "pool": "docs", "profile": "base", "hosts": [{"alias": "localhost", "slots": 1}]}]}


def result(code=0, text=""):
    return types.SimpleNamespace(returncode=code, stdout=text)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name).resolve()
        share = home / ".local/share/runski"
        self.loaded, self.events, self.clock = set(), [], 0.0
        self.runners, self.busy_deletes = {}, set()
        places = dict(HOME=home, STATE=home / ".runski-fleet", SHARE=share, CACHE=home / "Library/Caches/dev.runski",
                      KEYS=home / ".runski-discovery", AGENTS=home / "Library/LaunchAgents", RELEASES=share / "releases")
        patch.multiple(studio, **places).start()
        patch.object(studio, "launchctl", side_effect=self.launchctl).start()
        patch.dict(studio.fleet, registrations=lambda repo, prefix: {
            row["name"]: dict(row) for row in self.runners.values() if row["name"].startswith(prefix)},
            runner_rows=lambda repo: [dict(row) for row in self.runners.values()], api=self.api).start()
        patch.object(studio.time, "monotonic", side_effect=lambda: self.clock).start()
        patch.object(studio.time, "sleep", side_effect=self.sleep).start()
        self.commands = patch.object(studio.subprocess, "run", side_effect=self.command).start()
        self.labs = home / "labs"
        patch.dict(studio.fleet["settle_leases"].__globals__, LABS=self.labs,
                   registrations=studio.fleet["registrations"], api=self.api).start()
        self.addCleanup(patch.stopall)
        (home / "Library/LaunchAgents").mkdir(parents=True)
        self.during = lambda: None

    def sleep(self, seconds):
        self.clock += seconds
        self.during()

    def launchctl(self, action, *args, check=True):
        label = args[-1].rsplit("/", 1)[-1].removesuffix(".plist")
        if action == "print":
            return result(0 if label in self.loaded else 113, "state = running")
        self.events.append((action, label.removeprefix(studio.PREFIX), (studio.STATE / "shared-turn/pause.json").exists()))
        (self.loaded.discard if action == "bootout" else self.loaded.add)(label)
        return result()

    def api(self, repo, path, method, query):
        self.assertEqual(method, "DELETE")
        number = int(path[1:])
        if self.runners[number]["busy"] or number in self.busy_deletes:
            raise subprocess.CalledProcessError(1, "gh")
        del self.runners[number]

    def command(self, args, **options):
        self.events.append(("run", " ".join(map(str, args)).replace(str(studio.RELEASES), "R"), None))
        return result(0, "v9.9.9")

    def runner(self, number, pool, busy=False, status="online"):
        self.runners[number] = dict(id=number, name=f"{pool}.{number:020x}", busy=busy, status=status)

    def quiet(self, call, *args, **options):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            value = call(*args, **options)
        self.said = said.getvalue()
        return value

    def folder(self, data=DATA):
        binary = studio.HERE.parent / ".build/release/runski"
        copy = studio.shutil.copyfile
        with patch.object(studio.shutil, "copyfile", side_effect=lambda a, b: b.write_text("runski") if a == binary else copy(a, b)):
            return self.quiet(studio.build, data)

    def by_hand(self, *names):
        """Services as an earlier manual setup left them."""
        for name in names:
            config = studio.STATE / "apps" / (name + ".json")
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps(dict(DATA["pools"][0], pool=name)))
            label = studio.PREFIX + "pool." + name
            (studio.AGENTS / (label + ".plist")).write_bytes(plistlib.dumps(dict(
                Label=label, ProgramArguments=["python3", "/old/fleet.py", str(config), "--local", "--serve"])))
            self.loaded.add(label)


class Files(Case):
    def load(self, data):
        path = self.home / "studio.json"
        path.write_text(json.dumps(data))
        return studio.load(path)

    def test_whole_file_is_checked_first(self):
        self.assertEqual(self.load(DATA), DATA)
        pool = DATA["pools"][0]
        for bad in ({}, {**DATA, "extra": 1}, {"pools": []}, {"pools": [pool, pool]}, {"pools": [dict(pool, hosts=[dict(alias="other", slots=1)])]},
                    {"pools": [pool, dict(pool, pool="x", repository="example/API")]}, {**DATA, "seconds": {"none": 4}},
                    {**DATA, "prewarm-macos": "none"}, {**DATA, "turns": {"Example/other": DATA["turns"][REPO]}},
                    {"pools": [dict(pool, unknown=1)]}):
            with self.subTest(bad), self.assertRaises((studio.Stop, ValueError)):
                self.load(bad)

    def test_installation_is_complete_private_and_pinned(self):
        folder = self.folder()
        self.assertEqual(folder.name, studio.identify(DATA))
        agents = {path.stem.removeprefix(studio.PREFIX): plistlib.loads(path.read_bytes()) for path in (folder / "agents").glob("*")}
        self.assertEqual(sorted(agents), ["actions", "pool.build", "pool.docs", "shared-turn"])
        for agent in agents.values():
            self.assertEqual(agent["EnvironmentVariables"]["RUNSKI_BIN"], str(folder / "runski"))
            self.assertEqual(agent["EnvironmentVariables"]["RUNSKI_MAC_WORKER"], str(folder / "tools/macos-worker.sh"))
            self.assertTrue(agent["ProgramArguments"][4].startswith(str(folder / "tools")))
        self.assertEqual(agents["shared-turn"]["ThrottleInterval"], 10)
        for path in folder.rglob("*"):
            self.assertFalse(path.stat().st_mode & 0o077, path)
        self.events.clear()
        self.assertEqual(self.folder(), folder)
        self.assertFalse(self.events)
        changed = json.loads(json.dumps(DATA))
        changed["pools"][0]["idle"] = 3
        self.assertNotEqual(studio.identify(changed), folder.name)
        self.assertEqual(list(studio.differences(DATA, changed)), ["~ pool build: idle 2 -> 3"])

    def test_remote_pool_is_visible_to_both_publishers_but_never_managed_as_local(self):
        remote = dict(repository=REPO, pool="satellites", labels=["satellites"], prepared=True,
                      hosts=[dict(alias="mini-a", slots=1), dict(alias="mini-b", slots=2)])
        data = self.load({**DATA, "remote-pools": [remote], "forecasts": True, "seconds": {"satellites": 90}})
        folder = self.folder(data)
        stored = folder / "pools/satellites.json"
        self.assertEqual(json.loads(stored.read_bytes()), remote)
        self.assertEqual(stored.stat().st_mode & 0o077, 0)
        agents = {p.stem.removeprefix(studio.PREFIX): plistlib.loads(p.read_bytes())["ProgramArguments"]
                  for p in (folder / "agents").glob("*.plist")}
        self.assertNotIn("pool.satellites", agents)
        for name in ("shared-turn", "forecast.example.api"):
            self.assertIn(str(stored.parent), agents[name])
        self.quiet(studio.prepare, folder, data)
        self.assertFalse(any("satellites" in event[1] for event in self.events))
        self.runner(1, "satellites")
        self.assertEqual(studio.rivals(data), [])

    def test_remote_pool_requires_isolated_labels_hosts_and_existing_owner(self):
        remote = dict(repository=REPO, pool="minis", labels=["minis"], hosts=[dict(alias="mini", slots=1)])
        for change in (dict(pool="build"), dict(repository="Example/other"), dict(labels=[]),
                       dict(labels=["minis", "build"]), dict(hosts=[dict(alias="localhost", slots=1)]),
                       dict(hosts=[dict(alias="a", slots=64), dict(alias="b", slots=1)]),
                       dict(prepared=True, warm={"disk": 30, "workflow": ".github/workflows/warm.yml"})):
            with self.subTest(change), self.assertRaises((studio.Stop, ValueError)):
                self.load({**DATA, "remote-pools": [dict(remote, **change)]})
        with self.assertRaises(studio.Stop):
            self.load({**DATA, "remote-pools": [remote, remote]})

    def test_guest_disks_are_prepared_before_the_switch(self):
        self.quiet(studio.prepare, self.folder(), DATA)
        runs = [event[1] for event in self.events if "--prepare-only" in event[1]]
        self.assertEqual(len(runs), 1)
        self.assertRegex(runs[0], r"^R/\w+/runski linux --url https://github.com/Example/api --name build\.[0-9a-f]{20} .*--prepared")
        # The first guests after the switch already find their actions.
        self.assertRegex(self.events[-2][1], r" -I -B R/\w+/tools/action-archives\.py Example/api$")

    def test_a_new_mac_gets_tart_and_its_own_macos_image_once(self):
        image = "ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64
        cfg = studio.fleet["config"](dict(repository=REPO, pool="mac", platform="macos", image=image,
                                          hosts=[dict(alias="localhost", slots=1)]))
        base, archive, prepared = "runski-base-" + "b" * 24, b"tart", 0

        def command(args, **options):
            args = list(map(str, args))
            self.events.append(("run", Path(args[0]).name, args[1:]))
            if args[0].endswith("curl"):
                Path(args[-1]).write_bytes(archive)
            elif args[0].endswith("tar"):
                tart = Path(args[2]) / "tart.app/Contents/MacOS/tart"
                tart.parent.mkdir(parents=True)
                tart.touch()
            elif args[0].endswith("macos-worker.sh"):
                receipt = studio.SHARE / (base + ".json")
                receipt.write_text(json.dumps(dict(pool="mac", source=image, base=base)))
                (studio.SHARE / "tart/vms" / base).mkdir(parents=True)
                return result(prepared, f"Preparing {base}\nVerified {receipt}\n")
            return result()

        self.commands.side_effect = command
        folder = studio.private(studio.RELEASES / "test")
        with self.assertRaisesRegex(studio.Stop, "pinned digest"):
            self.quiet(studio.prepare_macos, folder, cfg)
        self.assertFalse((studio.SHARE / "tart.app").exists())
        digest = studio.hashlib.sha256(archive).hexdigest()
        with patch.object(studio, "TART", (studio.TART[0], digest)):
            prepared = 1
            with self.assertRaisesRegex(studio.Stop, "could not be prepared"):
                self.quiet(studio.prepare_macos, folder, cfg)
            marker = studio.SHARE / "prepared-mac.json"
            self.assertFalse(marker.exists())
            prepared = 0
            (studio.SHARE / "tart/vms" / base).rmdir()
            self.quiet(studio.prepare_macos, folder, cfg)
        self.assertEqual(json.loads(marker.read_text()), dict(pool="mac", source=image, base=base))
        self.assertFalse(marker.stat().st_mode & 0o077)
        self.assertEqual([name for _, name, _ in self.events], ["curl", "curl", "tar", "codesign", "tart",
                                                                "macos-worker.sh", "tart", "macos-worker.sh"])
        self.events.clear()
        self.quiet(studio.prepare_macos, folder, cfg)
        self.assertFalse(self.events)


class Switching(Case):
    def test_running_jobs_finish_before_their_pool_moves(self):
        self.by_hand("build", "old")
        self.runner(1, "build", busy=True)
        self.runner(2, "build")
        self.runner(3, "old")

        def progress():
            if self.clock > 300:
                self.runners.get(1, {})["busy"] = False
        self.during = progress
        self.quiet(studio.activate, self.folder())
        self.assertFalse(self.runners)
        self.assertGreater(self.clock, 300)
        self.assertIn("build: waiting for 1 running jobs", self.said)
        steps = [event for event in self.events if event[0] != "run"]
        # The coordinator starts first. New runs are held during every pool switch.
        self.assertEqual(steps[0], ("bootstrap", "shared-turn", True))
        self.assertTrue(all(paused for _, _, paused in steps))
        self.assertLess(steps.index(("bootout", "pool.build", True)), steps.index(("bootstrap", "pool.build", True)))
        self.assertEqual(sorted(studio.installed()), [studio.PREFIX + name for name in ("actions", "pool.build", "pool.docs", "shared-turn")])
        self.assertFalse((studio.STATE / "shared-turn/pause.json").exists())

    def test_job_that_arrives_during_the_switch_is_never_interrupted(self):
        self.by_hand("build")
        self.runner(1, "build")
        self.busy_deletes.add(1)
        self.during = lambda: self.clock > 200 and self.busy_deletes.clear()
        self.quiet(studio.activate, self.folder())
        self.assertGreater(self.clock, 200)
        self.assertFalse(self.runners)
        self.by_hand("build")
        self.runner(1, "build", busy=True)
        self.events.clear()
        with self.assertRaisesRegex(studio.Stop, "Nothing was interrupted"):
            self.quiet(studio.activate, self.folder())
        self.assertNotIn("bootout", [event[0] for event in self.events])

    def test_second_installation_moves_only_what_changed_and_can_go_back(self):
        self.by_hand("build")
        before = (studio.AGENTS / (studio.PREFIX + "pool.build.plist")).read_bytes()
        first = self.folder()
        self.quiet(studio.activate, first)
        self.assertEqual(studio.current(), first)
        self.events.clear()
        self.quiet(studio.activate, first)
        self.assertFalse(self.events)
        saved = next(studio.RELEASES.glob("before-*"))
        self.quiet(studio.activate, saved)
        self.assertEqual((studio.AGENTS / (studio.PREFIX + "pool.build.plist")).read_bytes(), before)
        self.assertEqual(list(studio.installed()), [studio.PREFIX + "pool.build"])

    def test_leftover_machine_stops_the_switch_and_an_operator_pause_survives(self):
        self.by_hand("build")
        self.quiet(studio.pause, 30)
        paused = (studio.STATE / "shared-turn/pause.json").read_bytes()
        lease = studio.store(studio.STATE / "build.00000000000000000001.active", b"")
        lab = self.labs / "runski.aaaaaaaa"
        lab.mkdir(parents=True)
        (lab / "guest").write_text(lease.stem + " 1\n")
        with self.assertRaisesRegex(studio.Stop, "leftover VM"):
            self.quiet(studio.activate, self.folder())
        self.assertNotIn(("bootstrap", "pool.build", True), self.events)
        self.assertEqual((studio.STATE / "shared-turn/pause.json").read_bytes(), paused)

        def finish():
            if self.clock > 600:
                studio.shutil.rmtree(self.labs, ignore_errors=True)
        self.loaded.add(studio.PREFIX + "pool.build")
        self.clock, self.during = 400, finish
        self.quiet(studio.activate, self.folder())
        self.assertIn(("bootstrap", "pool.build", True), self.events)
        self.assertFalse(lease.exists())
        self.assertTrue(lease.with_suffix(".retired").exists())

    def test_starting_guest_is_not_interrupted(self):
        self.by_hand("build")
        lease = studio.store(studio.STATE / "build.00000000000000000001.active", b"")
        stopped = []

        def advance():
            if self.clock >= 20 and not self.runners and not stopped:
                self.runner(1, "build")
        self.during = advance
        launchctl = studio.launchctl.side_effect

        def stop(action, *args, **options):
            if action == "bootout" and args[-1].endswith("pool.build"):
                stopped.append((self.clock, dict(self.runners)))
                lease.unlink()
            return launchctl(action, *args, **options)
        studio.launchctl.side_effect = stop
        self.quiet(studio.activate, self.folder())
        self.assertEqual(stopped, [(20, {})])


class Moving(Case):
    def test_two_studios_can_never_serve_the_same_pools(self):
        folder = self.folder()
        self.runner(1, "build")
        with self.assertRaisesRegex(studio.Stop, "Another Mac still serves build. Run studio.py remove there first"):
            self.quiet(studio.connect, folder, DATA, True)
        self.runners[1]["status"] = "offline"
        with self.assertRaisesRegex(studio.Stop, "Add --take-over"):
            self.quiet(studio.connect, folder, DATA, False)
        self.assertIn(1, self.runners)
        self.runner(2, "other")
        self.events.clear()
        self.quiet(studio.connect, folder, DATA, True)
        self.assertEqual(list(self.runners), [2])
        self.assertTrue(any("discovery install --repo Example/api" in event[1] for event in self.events))

    def test_own_workers_are_not_mistaken_for_another_mac(self):
        folder = self.folder()
        self.runner(1, "build")
        (studio.STATE / (self.runners[1]["name"] + ".active")).touch()
        self.quiet(studio.connect, folder, DATA, False)
        self.assertFalse([event for event in self.events if "discovery install" in event[1]])

    def test_removal_finishes_jobs_and_erases_only_on_request(self):
        self.by_hand("build")
        self.runner(1, "build")
        self.quiet(studio.activate, self.folder())
        studio.KEYS.mkdir()
        self.quiet(studio.remove, types.SimpleNamespace(erase=False))
        self.assertFalse(studio.installed() or self.loaded)
        self.assertTrue(studio.KEYS.exists() and studio.RELEASES.exists())
        lease = studio.STATE / "build.00000000000000000001.active"
        lease.touch()
        with self.assertRaisesRegex(studio.Stop, "leftover"):
            self.quiet(studio.remove, types.SimpleNamespace(erase=True))
        lease.unlink()
        self.quiet(studio.remove, types.SimpleNamespace(erase=True))
        self.assertFalse(studio.KEYS.exists() or studio.STATE.exists() or studio.SHARE.exists())

    def test_check_names_what_this_mac_cannot_run(self):
        big = json.loads(json.dumps(DATA))
        big["pools"][0]["hosts"][0].update(cpus=128)
        answers = lambda *args, **_: str(64 << 30) if "hw.memsize" in args else (
            "FileVault is On.\n" if "status" in args else " sleep 1\n autorestart 0\n")
        with patch.object(studio, "output", side_effect=answers), patch.object(studio, "launchctl", return_value=result()), \
                patch.object(studio.shutil, "which", return_value=None), \
                patch.object(studio.platform, "system", return_value="Darwin"), \
                patch.object(studio.platform, "machine", return_value="arm64"):
            problems, advice = studio.inspect(big)
        self.assertRegex(" ".join(problems), "build needs 128 CPUs and 4 GiB.*GitHub CLI is missing")
        self.assertRegex(" ".join(advice), "pmset -a sleep 0.*pmset -a autorestart 1.*FileVault is on")

    def test_status_reads_only_local_records(self):
        self.by_hand("build")
        self.quiet(studio.activate, self.folder())
        now = int(studio.time.time())
        turn = dict(repo=REPO, run=4, created=now - 90, granted=now - 80, workers=2)
        studio.store(studio.STATE / "shared-turn/status.json", dict(ts=now, owners=[turn, dict(turn, run=5)], queue=[1]))
        studio.store(studio.STATE / "shared-turn/turns.jsonl", json.dumps(dict(turn, released=now)).encode())
        self.commands.reset_mock()
        self.quiet(studio.status, None)
        self.assertRegex(self.said, r"Services 4, all running\nQueue    Example/api run 4 for 8\ds, Example/api run 5 for 8\ds, 1 waiting\n.*waited 10s, used 80s, 2 workers")
        self.assertIn("0 of 4 VMs, 2 kept idle", self.said)
        self.commands.assert_not_called()


if __name__ == "__main__":
    os.umask(0o077)
    unittest.main()
