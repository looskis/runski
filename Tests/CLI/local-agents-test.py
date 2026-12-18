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
            self.assertEqual(agent["ExitTimeOut"], 150)
            self.assertEqual(agent["Umask"], 0o077)
        self.assertNotIn("--retire-expired", self.generate(self.pool("p4"))[0]["ProgramArguments"])

    def test_reboot_recovery_is_opt_in_and_only_for_local_pools(self):
        path = self.pool("build")
        for agent in self.generate(path):
            self.assertNotIn("--recover-after-reboot", agent["ProgramArguments"])
        agents = list(AGENTS["definitions"]([path], self.home, "test", retire=True, recover=True))
        pool, publisher = [a["ProgramArguments"] for a in agents]
        for option in ("--local", "--serve", "--recover-after-reboot", "--retire-expired"):
            self.assertIn(option, pool)
        self.assertNotIn("--recover-after-reboot", publisher)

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
