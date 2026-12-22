import json
from pathlib import Path
import plistlib
import runpy
import tempfile
import unittest

AGENTS = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/local-agents.py"))


class LocalAgents(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "test user"
        self.home.mkdir()

    def pool(self, name, repo="example/repo", alias="localhost"):
        f = self.home / (name + ".json")
        f.write_text(json.dumps(dict(pool=name, repository=repo, hosts=[dict(alias=alias, slots=1)])))
        return f

    def generate(self, *paths, retire=False):
        return list(AGENTS["definitions"](paths, self.home, "test", retire))

    def test_shared_turn_requires_private_config_and_local_pools(self):
        pools = [self.pool("x"), self.pool("y", "other/repo")]
        config = self.home.resolve() / "turns.json"

        def render(forecast=True):
            return list(AGENTS["definitions"](pools, self.home, "test", forecast=forecast,
                                              shared_turns=config))

        data = {"example/repo": {"workflow": "ci.yml", "seconds": 250}}
        config.write_text(json.dumps(data))
        config.chmod(0o600)
        plain = list(AGENTS["definitions"](pools, self.home, "test", forecast=True))
        agents = render()
        self.assertEqual(plain, agents[:-1])
        self.assertEqual(agents[-1]["Label"], "dev.runski.local.shared-turn")
        self.assertIn(str(config), agents[-1]["ProgramArguments"])
        args = agents[-1]["ProgramArguments"]
        self.assertEqual(args[args.index("--pools") + 1], str(self.home.resolve()))
        self.assertNotIn("GH_TOKEN", agents[-1]["EnvironmentVariables"])
        # The coordinator reads the pools itself. Only older callers need forecasts.
        self.assertEqual(render(False)[-1], agents[-1])
        self.assertFalse([a for a in render(False) if ".forecast." in a["Label"]])
        config.chmod(0o644)
        with self.assertRaises(ValueError):
            render()
        config.chmod(0o600)
        config.write_text(json.dumps({"unknown/repo": data["example/repo"]}))
        with self.assertRaises(ValueError):
            render()

    def test_shares_one_publisher_per_repo(self):
        agents = self.generate(self.pool("p1"), self.pool("p2"), self.pool("p3", "example/two"), retire=True)
        self.assertEqual(5, len(agents))
        for i, agent in enumerate(agents):
            argv = agent["ProgramArguments"]
            env = agent["EnvironmentVariables"]
            self.assertEqual("--local" in argv, i < 3)
            self.assertEqual("--retire-expired" in argv, i < 3)
            self.assertEqual("RUNSKI_BIN" in env, i >= 3)
            self.assertNotIn("--ssh-config", argv)
            self.assertNotIn("GH_TOKEN", env)
            self.assertNotIn("SSH_AUTH_SOCK", env)
            self.assertEqual(agent["ExitTimeOut"], 60)
            self.assertEqual(agent["Umask"], 0o077)
        self.assertNotIn("--retire-expired", self.generate(self.pool("p4"))[0]["ProgramArguments"])

    def test_capacity_report_is_optional(self):
        paths = [self.pool("one"), self.pool("two", "example/two")]
        agents = list(AGENTS["definitions"](paths, self.home, "test", forecast=True, capacity=False))
        self.assertEqual([a["Label"].split(".")[3] for a in agents], ["pool", "pool", "forecast", "forecast"])
        plain = list(AGENTS["definitions"](paths, self.home, "test", forecast=True))
        self.assertEqual([a for a in plain if ".discovery." not in a["Label"]], agents)

    def test_one_service_keeps_the_actions_of_every_repository_with_linux_guests(self):
        mac = self.pool("native", "example/mac")
        mac.write_text(json.dumps(dict(json.loads(mac.read_text()), platform="macos",
                                       image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64)))
        paths = [self.pool("two", "example/two"), self.pool("one"), self.pool("more"), mac]
        plain = list(AGENTS["definitions"](paths, self.home, "test"))
        agents = list(AGENTS["definitions"](paths, self.home, "test", archives=True))
        added = [a for a in agents if a not in plain]
        self.assertEqual([a["Label"] for a in added], ["dev.runski.local.actions"])
        self.assertEqual(len(agents), len(plain) + 1)
        self.assertEqual(added[0]["ProgramArguments"][-3:], ["example/repo", "example/two", "--serve"])
        self.assertEqual(list(AGENTS["definitions"]([mac], self.home, "test", archives=True)),
                         list(AGENTS["definitions"]([mac], self.home, "test")))

    def test_reboot_recovery_is_opt_in_and_only_for_local_pools(self):
        path = self.pool("build")
        for agent in self.generate(path):
            self.assertNotIn("--recover-after-reboot", agent["ProgramArguments"])
        agents = list(AGENTS["definitions"]([path], self.home, "test", retire=True, recover=True))
        pool, publisher = [a["ProgramArguments"] for a in agents]
        for option in ("--local", "--serve", "--recover-after-reboot", "--retire-expired"):
            self.assertIn(option, pool)
        self.assertNotIn("--recover-after-reboot", publisher)

    def test_prewarm_only_applies_to_the_named_mac_pool(self):
        linux = self.pool("build")
        mac = self.pool("native")
        data = json.loads(mac.read_text())
        data.update(platform="macos", image="ghcr.io/cirruslabs/macos-example@sha256:" + "a" * 64)
        mac.write_text(json.dumps(data))

        def render(name, retire=True):
            return list(AGENTS["definitions"]([linux, mac], self.home, "test",
                                              retire=retire, forecast=True, prewarm_macos=name))
        plain = render(None)
        ready = render("native")
        self.assertEqual(len(ready), 4)
        self.assertEqual(ready[1]["ProgramArguments"], plain[1]["ProgramArguments"] + ["--prewarm-macos"])
        for i in (0, 2, 3):
            self.assertEqual(plain[i], ready[i])
        for invalid, retire in [("build", True), ("missing", True), ("native", False)]:
            with self.assertRaises(ValueError):
                render(invalid, retire)
        data["hosts"][0]["slots"] = 2
        mac.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            render("native")

    def test_forecasts_are_opt_in_and_leave_all_existing_agents_unchanged(self):
        paths = [self.pool("one"), self.pool("two"), self.pool("three", "Example/Other")]
        plain = self.generate(*paths)
        durations = self.home / "expected times.json"
        for optional in (None, durations):
            agents = list(AGENTS["definitions"](paths, self.home, "test", forecast=True, durations=optional))
            prefix = "dev.runski.local.forecast."
            self.assertEqual([a for a in agents if not a["Label"].startswith(prefix)], plain)
            forecasts = [a for a in agents if a["Label"].startswith(prefix)]
            self.assertEqual(2, len(forecasts))
            for agent, repo in zip(forecasts, ["example/repo", "Example/Other"]):
                self.assertEqual(agent["Label"], prefix + repo.lower().replace("/", "."))
                args = agent["ProgramArguments"]
                self.assertEqual(Path(args[4]).name, "publish-forecast.py")
                self.assertEqual(args[5:], [repo, "--configs", str(self.home.resolve()), "--state",
                                            str(self.home / ".runski-fleet"), "--serve"]
                                 + (["--durations", str(optional)] if optional else []))
                self.assertEqual(agent["EnvironmentVariables"]["RUNSKI_BIN"], str(self.home / ".local/bin/runski"))

    def test_forecast_requires_single_config_folder_and_absolute_durations(self):
        first = self.pool("one")
        folder = self.home / "other"
        folder.mkdir()
        second = self.pool("two").rename(folder / "two.json")
        self.assertEqual(len(self.generate(first, second)), 3)
        for paths, options in (([first, second], dict(forecast=True)),
                               ([first], dict(forecast=True, durations=Path("relative.json"))),
                               ([first], dict(durations=self.home / "times.json"))):
            with self.assertRaises(ValueError):
                list(AGENTS["definitions"](paths, self.home, "test", **options))

    def test_rejects_bad_inputs(self):
        first = self.pool("a")
        for bad in (first, self.pool("b", alias="other"), self.pool("c", "Example/Repo")):
            with self.assertRaises(ValueError):
                self.generate(first, bad)

    def test_staging_preserves_existing_files(self):
        target = self.home / "stage"
        defs = self.generate(self.pool("build"))
        AGENTS["stage"](target, defs)
        for entry in defs:
            file = target / (entry["Label"] + ".plist")
            self.assertEqual(plistlib.loads(file.read_bytes()), entry)
        with self.assertRaises(FileExistsError):
            AGENTS["stage"](target, defs)


if __name__ == "__main__":
    unittest.main()
