"""No registry access required."""
import base64
from hashlib import sha256, sha512
import importlib.util
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

file = Path(__file__).resolve().parents[2] / "tools/yarn-bundle.py"
spec = importlib.util.spec_from_file_location("builder", file)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

DATA = b"synthetic package archive"


def entry(path, host="registry.yarnpkg.com", body=DATA):
    digest = base64.b64encode(sha512(body).digest()).decode()
    return f'  resolved "https://{host}/{path}#{"f" * 40}"\n  integrity sha512-{digest}\n'


class Bundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lock = self.root / "yarn.lock"
        self.other = self.root / "another.lock"
        self.out = self.root / "mirror.tar"
        self.pkg = "example/-/example-1.0.0.tgz"
        self.lock.write_text(entry(self.pkg))

    def mock_download(self, command, **kwargs):
        self.assertEqual(command[:2], ["curl", "-q"])
        self.assertNotIn("--location", command)
        self.assertTrue(command[-1].startswith("https://registry.npmjs.org/"))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        Path(command[-2]).write_bytes(DATA)

    def test_verified_scoped_flat_deduplicated_and_deterministic(self):
        self.other.write_text(entry(self.pkg, host="registry.npmjs.org") +
                              entry("@team/name/-/name-1.0.0.tgz") +
                              entry(self.pkg, host="private.invalid"))
        again = self.root / "other.tar"
        with patch.object(builder.subprocess, "run", side_effect=self.mock_download) as fetch:
            builder.build([self.lock, self.other], self.out, 2)
            builder.build([self.other, self.lock], again, 1)
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(sha256(self.out.read_bytes()).digest(), sha256(again.read_bytes()).digest())
        with tarfile.open(self.out) as archive:
            self.assertEqual(archive.getnames(), ["@team-name-1.0.0.tgz", "example-1.0.0.tgz"])
            for member in archive:
                self.assertEqual(member.mode, 0o600)
                self.assertEqual(archive.extractfile(member).read(), DATA)

    def test_unsupported_sources_are_never_fetched(self):
        self.lock.write_text(entry(self.pkg, "registry.npmjs.org.example") +
                             entry(self.pkg, "registry.npmjs.org@private.invalid") +
                             entry(self.pkg + "?auth=example") +
                             entry(self.pkg).replace("sha512", "sha1"))
        with patch.object(builder.subprocess, "run") as fetch:
            with self.assertRaises(ValueError):
                builder.build([self.lock], self.out, 1)
        fetch.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_conflict_traversal_corruption_and_partial_fetch(self):
        for clash in [entry(self.pkg, body=b"different"), entry("../-/example-1.0.0.tgz")]:
            self.other.write_text(clash)
            with self.assertRaises(ValueError):
                builder.packages([self.lock, self.other])
        self.lock.write_text(entry(self.pkg, body=b"different"))
        with patch.object(builder.subprocess, "run", side_effect=self.mock_download):
            with self.assertRaises(ValueError):
                builder.build([self.lock], self.out, 1)
        with patch.object(builder.subprocess, "run", side_effect=subprocess.CalledProcessError(7, "curl")):
            with self.assertRaises(subprocess.CalledProcessError):
                builder.build([self.lock], self.out, 1)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
