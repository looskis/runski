"""Offline tests of the action archives, with a simulated GitHub."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("archives", Path(__file__).resolve().parents[2] / "tools/action-archives.py")
archives = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archives)
REPO = "Example/api"
FIRST, SECOND, THIRD = "1" * 40, "2" * 40, "3" * 40


def files(*texts):
    return {"entries": [{"object": {"text": text}} for text in texts]}


class Archives(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "actions"
        self.workflows = {REPO: {"workflows": files("  - uses: acme/build@v1\n  - uses: acme/tools/lint@v2 # note\n"), "actions": None}}
        # Repository and version to commit, then commit to the files of that archive.
        self.versions = {("acme/build", "v1"): FIRST, ("acme/tools", "v2"): SECOND, ("acme/cache", THIRD): THIRD}
        self.content = {FIRST: {"action.yml": "runs:\n  using: node24\n"}, THIRD: {"action.yml": "runs:\n  using: node24\n"},
                        SECOND: {"lint/action.yaml": f"runs:\n  steps:\n    - uses: 'acme/cache@{THIRD}'\n",
                                 "other/action.yml": "runs:\n  steps:\n    - uses: acme/unused@v1\n"}}
        self.asked, self.fetched = [], []
        patch.object(archives, "graphql", side_effect=self.graphql).start()
        patch.object(archives, "fetch", side_effect=self.fetch).start()
        self.addCleanup(patch.stopall)

    def graphql(self, query, **values):
        if values:
            return {"repository": self.workflows["{owner}/{name}".format(**values)]}
        rows = re.findall(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\) '
                          r'\{ object\(expression: "([^"]+)\^\{commit\}"\)', query)
        self.asked.append(sorted(f"{owner}/{name}@{version}" for _, owner, name, version in rows))
        found = {key: self.versions.get((f"{owner}/{name}", version)) for key, owner, name, version in rows}
        return {key: {"object": {"oid": sha}} if sha else None for key, sha in found.items()}

    def fetch(self, repo, sha, path):
        self.fetched.append(sha)
        if sha not in self.content:
            raise subprocess.CalledProcessError(22, "curl")
        with tarfile.open(path, "w:gz") as tar:
            for name, text in self.content[sha].items():
                info = tarfile.TarInfo(f"{repo.split('/')[1]}-{sha}/{name}")
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))

    def update(self, *repos):
        with contextlib.redirect_stderr(io.StringIO()) as notes:
            complete = archives.update(self.folder, repos or [REPO])
        return complete, notes.getvalue()

    def stored(self):
        return sorted(str(path.relative_to(self.folder)) for path in self.folder.glob("*/*"))

    def listed(self, repo=REPO):
        return (self.folder / (repo.replace("/", ".") + ".list")).read_text().splitlines()

    def test_finds_versioned_actions_only(self):
        text = """
    uses: acme/flow/.github/workflows/reusable.yml@v1
      - uses: acme/one@v1
      - name: Two
        uses: "acme/two/deep/path@release/2.x"  # note
      - uses: 'acme/three@%s'
      - uses: ./.github/actions/local
      - uses: docker://alpine:3
      - run: echo "uses: acme/four@v1"
      # uses: acme/five@v1
      - uses: ${{ matrix.action }}
""" % FIRST
        self.assertEqual(archives.named(text), {("acme/one", "", "v1"), ("acme/two", "/deep/path", "release/2.x"),
                                                ("acme/three", "", FIRST)})

    def test_keeps_actions_and_what_composite_actions_use(self):
        self.assertEqual(self.update(), (True, ""))
        expected = [f"acme_build/{FIRST}.tar.gz", f"acme_cache/{THIRD}.tar.gz", f"acme_tools/{SECOND}.tar.gz"]
        self.assertEqual((self.stored(), self.listed()), (expected, expected))
        self.assertEqual(self.asked, [["acme/build@v1", "acme/tools@v2"], [f"acme/cache@{THIRD}"]])
        # The next pass downloads nothing. A moved tag brings the new commit and drops the old one.
        self.fetched.clear()
        self.update()
        self.assertEqual(self.fetched, [])
        self.versions["acme/build", "v1"] = moved = "4" * 40
        self.content[moved] = self.content[FIRST]
        self.update()
        self.assertEqual((self.fetched, self.stored()), ([moved], sorted([f"acme_build/{moved}.tar.gz", *expected[1:]])))

    def test_reads_local_actions(self):
        self.workflows[REPO]["actions"] = {"entries": [{"object": files("runs:\n  steps:\n  - uses: acme/cache@" + THIRD)},
                                                       {"object": {}}]}
        self.workflows[REPO]["workflows"] = None
        self.update()
        self.assertEqual(self.listed(), [f"acme_cache/{THIRD}.tar.gz"])

    def test_one_unavailable_action_leaves_the_others(self):
        del self.content[FIRST], self.versions["acme/cache", THIRD]
        complete, notes = self.update()
        self.assertTrue(complete)
        self.assertEqual(notes, "Example/api: jobs download acme/build@v1 themselves\n")
        self.assertEqual((self.stored(), self.listed()), ([f"acme_tools/{SECOND}.tar.gz"],) * 2)
        # A damaged download never gets the name that the runner looks for.
        self.content[FIRST] = {}
        with patch.object(archives, "fetch", side_effect=lambda repo, sha, path: path.write_bytes(b"\x1f\x8bcut off")):
            self.assertIn("acme/build@v1", self.update()[1])
        self.assertEqual(self.listed(), [f"acme_tools/{SECOND}.tar.gz"])

    def test_an_outage_keeps_what_guests_still_need(self):
        self.workflows["Example/web"] = {"workflows": files("- uses: acme/build@v1"), "actions": None}
        self.update(REPO, "Example/web")
        self.assertEqual(self.listed("Example/web"), [f"acme_build/{FIRST}.tar.gz"])
        before = self.stored()
        self.workflows[REPO] = None
        complete, notes = self.update(REPO, "Example/web")
        self.assertEqual((complete, notes), (False, "Example/api: its workflows cannot be read now\n"))
        self.assertEqual((self.stored(), len(self.listed())), (before, 3))
        # A repository that left the configuration takes its files along.
        self.assertTrue(self.update("Example/web")[0])
        self.assertEqual(self.stored(), [f"acme_build/{FIRST}.tar.gz"])
        self.assertEqual([path.name for path in self.folder.glob("*.*")], ["Example.web.list"])


if __name__ == "__main__":
    unittest.main()
