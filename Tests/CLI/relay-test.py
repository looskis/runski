"""Test the relay on loopback with temporary leases, a fake Lima CLI and no GitHub access."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import io
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))
import relay

spec = importlib.util.spec_from_file_location("worker", TOOLS / "relay-host.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
NAME = "build." + "a" * 20
REPO = "example/app"
LOCAL = "127.0.0.1"


class Relay(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.job = dict(runner_name=NAME, labels=["self-hosted", "Linux", "ARM64", "build"],
                        status="in_progress")
        self.lease = self.root / (NAME + ".active")
        self.lease.write_text(REPO + " mac1\n")
        self.lease.chmod(0o600)
        self.args = SimpleNamespace(run_id="123", branch="try", sha="a" * 40, workflow=".github/workflows/test.yml")
        self.run_info = dict(repository={"full_name": REPO}, head_repository={"full_name": REPO},
                             event="workflow_dispatch", head_branch="try", path=self.args.workflow,
                             head_sha=self.args.sha, id=123, run_attempt=1, status="in_progress")

    def test_disjoint_early_pool(self):
        cfg = relay.fleet["config"](dict(repository=REPO, pool="first", hosts=[dict(alias="mac2", slots=1)]))
        self.assertEqual(relay.endpoints(cfg, "mac1", "early"), (["mac1", "mac2"], ["mac2"]))
        with self.assertRaises(ValueError):
            relay.endpoints(cfg, "mac1", None)
        for source in ("mac2", "Mac2", "localhost", "../mac", "-oProxyCommand=bad"):
            with self.assertRaises(ValueError):
                relay.endpoints(cfg, source, "early")

    def test_two_remote_consumers_while_source_keeps_compiling(self):
        cfg = relay.fleet["config"](dict(repository=REPO, pool="pair",
                                       hosts=[dict(alias=h, slots=1) for h in ("mac2", "mac3")]))
        aliases, targets = relay.endpoints(cfg, "mac1", "middle")
        self.assertEqual(aliases, ["mac1", "mac2", "mac3"])
        self.assertEqual(targets, ["mac2", "mac3"])

    def test_shared_consumer_pool(self):
        cfg = relay.fleet["config"](dict(repository=REPO, pool="last",
                                       hosts=[dict(alias=h, slots=1) for h in ("mac1", "mac3")]))
        for phase in (None, "remaining"):
            self.assertEqual(relay.endpoints(cfg, "mac1", phase), (["mac1", "mac3"], ["mac1", "mac3"]))

    def test_files_cannot_cross_phases(self):
        self.assertEqual(worker.bundle_prefix("123", None), "/tmp/runski-123-1")
        for phase in ("early", "middle", "remaining"):
            self.assertEqual(worker.bundle_prefix("123", phase), "/tmp/runski-123-1-" + phase)
        for phase in ("", "early/../../x", ".ack", "late", 1):
            with self.assertRaises(ValueError):
                worker.bundle_prefix("123", phase)

    def test_run_is_bound_to_reviewed_dispatch(self):
        relay.validate_run(self.run_info, self.args, REPO)
        for key, value in dict(repository={"full_name": "other/app"}, head_repository={"full_name": "fork/app"},
                               event="pull_request", head_branch="elsewhere", path="other.yml", head_sha="b"*40,
                               id=124, run_attempt=2, status="completed").items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                relay.validate_run(dict(self.run_info, **{key: value}), self.args, REPO)

    def test_assignment_needs_single_private_lease(self):
        check = lambda: relay.assigned(self.job, "build", REPO, {"mac1", "mac2"}, self.root)
        self.assertEqual(check(), ("mac1", NAME))
        for record in (REPO + " mac3\n", "other/app mac1\n", REPO + " mac1\nextra"):
            self.lease.write_text(record)
            with self.assertRaises(ValueError):
                check()
        self.lease.write_text(REPO + " mac1\n")
        self.lease.chmod(0o644)
        with self.assertRaises(ValueError):
            check()
        self.lease.rename(self.root / "other")
        self.lease.symlink_to("other")
        with self.assertRaises(ValueError):
            check()

    def test_wrong_job_or_pool(self):
        for key, value in (("runner_name", "../other"), ("runner_name", "test." + "b"*20),
                           ("status", "queued"), ("labels", ["build"])):
            with self.assertRaises(ValueError):
                relay.assigned(dict(self.job, **{key: value}), "build", REPO, {"mac1"}, self.root)

    def test_ambiguous_host_assignment(self):
        rows = dict(total_count=2, jobs=[self.job, self.job])
        with patch.object(relay, "api", return_value=rows), patch.object(Path, "home", return_value=self.root), \
                patch.object(relay, "assigned", return_value=("mac1", NAME)), self.assertRaises(ValueError):
            relay.wait_assignments(self.args, REPO, "build", {"mac1": None, "mac2": None})

    def test_exact_private_lab(self):
        lab = self.root / "runski.abcdefgh"
        lab.mkdir(mode=0o700)
        (lab / "guest").write_text(NAME + " 123\n")
        self.assertEqual(worker.find_lab(NAME, self.root), lab)
        other = self.root / "runski.12345678"
        other.symlink_to(lab)
        lab.chmod(0o755)
        with self.assertRaises(ValueError):
            worker.find_lab(NAME, self.root)
        lab.chmod(0o700)
        other.unlink()
        other.mkdir(mode=0o700)
        (other / "guest").write_text(NAME + " 124\n")
        with self.assertRaises(ValueError):
            worker.find_lab(NAME, self.root)

    def test_reject_unsafe_network(self):
        with patch.object(subprocess, "check_output", return_value="interface: en0\n"):
            for ip in ("192.168.1.2", "169.254.1.2"):
                with self.assertRaises(ValueError):
                    worker.check_route(ip)
        with patch.object(subprocess, "check_output", return_value="inet 169.254.2.3\ninet 169.254.1.2\nstatus: active"):
            with self.assertRaises(ValueError):
                worker.bridge()

    def test_opaque_stream_limits(self):
        with patch.object(worker, "LIMIT", 4):
            for i, (data, count) in enumerate(((b"", None), (b"ab", 4), (b"12345", None))):
                with self.assertRaises(ValueError):
                    worker.store(self.root / str(i), io.BytesIO(data).read, count)

    def test_guest_bytes_are_never_executed(self):
        lab = self.root / "lab"
        binary = lab / "tools/bin/limactl"
        binary.parent.mkdir(parents=True)
        binary.write_text("""#!/bin/sh
set -eu
test "$6" = sudo
test "$9" = ciworker
shift 10
test "$1" = sh
test "$4" = _
test "$5" = /tmp/runski-123-1
exec "$1" "$2" "$3" "$4" "$HOME" "${6:-}"
""")
        binary.chmod(0o700)
        payload = b"\x00\xff\r\n" + b"x" * 700000
        (lab / "home.out").write_bytes(payload)
        path = self.root / "blob"
        with patch.object(worker, "find_lab", return_value=lab):
            meta = worker.guest(path, "export", NAME, "123")
            self.assertEqual(meta["sha256"], hashlib.sha256(payload).hexdigest())
            worker.guest(path, "ack", NAME, "123", meta["sha256"])
            self.assertEqual((lab / "home.ack").read_text(), meta["sha256"] + "\n")
            worker.guest(path, "import", NAME, "123")
            self.assertEqual((lab / "home.in").read_bytes(), payload)
            with self.assertRaises(ValueError):
                worker.guest(path, "import", NAME, "../1")

    def exercise_tls(self, failure=None):
        source, target = self.root / "source", self.root / "copy"
        data = b"\x00\xff\x02" * 120000
        source.write_bytes(data)
        meta = dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        if failure == "digest":
            meta["sha256"] = "0" * 64
        queue = Queue()
        with patch.object(worker, "check_route"), patch.object(worker, "reply", lambda **p: queue.put(p)), \
                ThreadPoolExecutor(1) as pool:
            future = pool.submit(worker.listen, target, LOCAL, LOCAL, meta)
            peer = queue.get(timeout=10)
            if failure == "token":
                peer["token"] = "00" * 32
            if failure:
                with self.assertRaises((ValueError, OSError)):
                    worker.push(source, LOCAL, peer)
                with self.assertRaises(ValueError):
                    future.result(timeout=10)
            else:
                worker.push(source, LOCAL, peer)
                future.result(timeout=10)
                self.assertEqual(target.read_bytes(), data)
            self.assertEqual(set(self.root.iterdir()) - {self.lease, source, target}, set())

    def test_tls_copy(self):
        self.exercise_tls()

    def test_invalid_token(self):
        self.exercise_tls("token")

    def test_invalid_digest(self):
        self.exercise_tls("digest")


if __name__ == "__main__":
    unittest.main()
