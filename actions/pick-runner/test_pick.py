"""Exercise selection and error handling without network access."""
import contextlib
import hmac
import time
from email.message import Message
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pick


def slot(number, busy=False, status="online", labels=("self-hosted", "RunSKI", "ARM64"), name=None):
    return dict(id=number, name=name or f"mac-{number}", busy=busy, status=status,
                labels=[{"name": label} for label in labels])


def page(*rows, total=None):
    return {"total_count": len(rows) if total is None else total, "runners": list(rows)}


class Picker(unittest.TestCase):
    def setUp(self):
        self.env = dict(PICK_PROVIDER="auto", PICK_LABELS="runski", PICK_FALLBACK="macos-latest",
                        PICK_REQUIRE_IDLE="false", PICK_MIN_IDLE="0", PICK_SCOPE="repo",
                        PICK_TOKEN="private-token-do-not-print", GITHUB_API_URL="https://host.example/api/v3",
                        GITHUB_REPOSITORY="test/repo", GITHUB_REPOSITORY_OWNER="test")

    def run_picker(self, *pages, fail=False, **options):
        env = dict(self.env, **options)
        logs = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "out"
            env["GITHUB_OUTPUT"] = str(path)
            with patch.dict(pick.os.environ, env, clear=True), patch.object(pick, "read_page", side_effect=pages) as api:
                with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
                    outcome = pick.main()
                self.calls = [call.args[0] for call in api.call_args_list]
            self.logs = logs.getvalue()
            data = path.read_text() if path.exists() else ""
            self.assertNotIn(self.env["PICK_TOKEN"], self.logs + data)
            self.assertEqual(outcome, int(fail))
            if fail:
                self.assertIn("::error::", self.logs)
                self.assertEqual(data, "")
                return
            self.assertEqual(len(data.splitlines()), 7)
            return dict(line.split("=", 1) for line in data.splitlines())

    def test_defaults_accept_busy_prefer_idle(self):
        busy = slot(2, busy=True)
        one = self.run_picker(page(busy))
        self.assertEqual(one["runs-on"], '["self-hosted","runski"]')
        self.assertEqual(one["runner"], "mac-2")
        self.assertEqual(one["self-hosted"], "true")
        self.assertEqual(one["idle"], "0")
        self.assertEqual(self.calls, ["https://host.example/api/v3/repos/test/repo/actions/runners?per_page=100&page=1"])
        two = self.run_picker(page(busy, slot(1)))
        self.assertEqual(two["runner"], "mac-1")
        self.assertEqual(two["online"], "2")

    def test_labels_must_all_match_same_slot(self):
        rows = page(slot(1, labels=("runski", "arm64")), slot(2, labels=("self-hosted", "runski")),
                    slot(3, labels=("self-hosted", "arm64")), slot(4, status="offline"))
        options = {"PICK_LABELS": "self-hosted, Runski,ARM64,runski", "PICK_FALLBACK": '["ubuntu-latest"]'}
        result = self.run_picker(rows, **options)
        self.assertEqual(result["reason"], "offline")
        self.assertEqual(result["runs-on"], '["ubuntu-latest"]')
        self.assertEqual(result["runner"], "")
        self.assertNotIn("::warning::", self.logs)
        result = self.run_picker(page(slot(5)), **options)
        self.assertEqual(json.loads(result["runs-on"]), ["self-hosted", "Runski", "ARM64"])

    def test_org_pagination_multiple_slots_and_refresh(self):
        first = page(slot(3), slot(4, busy=True), total=3)
        second = page(slot(5), total=3)
        result = self.run_picker(first, second, first, second, PICK_SCOPE="org", PICK_MIN_IDLE="2")
        self.assertEqual(self.calls, [f"https://host.example/api/v3/orgs/test/actions/runners?per_page=100&page={n}"
                                     for n in (1, 2, 1, 2)])
        self.assertEqual((result["provider"], result["online"], result["idle"]), ("runski", "3", "2"))

    def test_busy_or_insufficient_capacity(self):
        busy = page(slot(1, busy=True))
        self.assertEqual(self.run_picker(busy, PICK_REQUIRE_IDLE="true")["reason"], "busy")
        self.assertEqual(self.run_picker(page(slot(1)), busy, PICK_MIN_IDLE="1")["reason"], "busy")
        twelve = page(*(slot(i) for i in range(12)))
        eleven = page(*(slot(i, busy=i == 0) for i in range(12)))
        result = self.run_picker(twelve, eleven, PICK_MIN_IDLE="12")
        self.assertEqual(result["reason"], "insufficient-capacity")
        self.assertEqual(result["idle"], "11")
        self.assertEqual(result["provider"], "github")

    def signed(self, **changes):
        key = "ab" * 32
        data = dict(v=1, repo="test/repo", linux=2, macos=1, ts=int(time.time()))
        data.update(changes)
        raw = f"runski-capacity-v1\n{data['repo']}\n{data['ts']}\n{data['linux']}\n{data['macos']}"
        data["sig"] = hmac.digest(bytes.fromhex(key), raw.encode(), "sha256").hex()
        return dict(PICK_CAPACITY=json.dumps(data), PICK_DISCOVERY_KEY=key,
                    PICK_LABELS="Linux,ARM64,runski-linux-arm64,runski-rust")

    def test_signed_selects_no_network(self):
        options = self.signed()
        result = self.run_picker(**options, PICK_MIN_IDLE="2", PICK_TOKEN="")
        self.assertEqual(self.calls, [])
        self.assertEqual((result["provider"], result["idle"], result["online"], result["runner"]),
                         ("runski", "2", "2", ""))
        self.assertNotIn(options["PICK_DISCOVERY_KEY"], self.logs + str(result))
        result = self.run_picker(**options, PICK_MIN_IDLE="3")
        self.assertEqual((result["provider"], result["reason"]), ("github", "insufficient-capacity"))
        options["PICK_LABELS"] = "RunSki-Rust,arm64,macOS,RunSki-macOS-Arm64"
        self.assertEqual(self.run_picker(**options)["idle"], "1")
        self.assertEqual(self.run_picker(**self.signed(linux=0))["provider"], "github")
        self.assertEqual(self.calls, [])

    def test_signed_boundary(self):
        with patch.object(pick.time, "time", return_value=1_800_000_000):
            for offset in (-180, 15):
                self.assertEqual(self.run_picker(**self.signed(ts=int(time.time())+offset))["provider"], "runski")
            for offset in (-181, 16):
                result = self.run_picker(**self.signed(ts=int(time.time())+offset))
                self.assertEqual((result["provider"], result["reason"]), ("github", "stale-snapshot"))

    def test_signed_failure_never_uses_api(self):
        valid = self.signed()
        tampered = json.loads(valid["PICK_CAPACITY"])
        tampered["linux"] += 1
        for invalid in [
            self.signed(v=True), self.signed(ts=False), self.signed(repo="Test/Repo"),
            self.signed(linux=10001), self.signed(macos=-1), self.signed(linux=True),
            self.signed(macos=3.0), self.signed(extra="value"),
            dict(valid, PICK_SCOPE="org"), dict(valid, PICK_LABELS=valid["PICK_LABELS"] + ",extra"),
            dict(valid, PICK_LABELS="linux,arm64,runski-linux-arm64"),
            dict(valid, PICK_DISCOVERY_KEY=""), dict(valid, PICK_DISCOVERY_KEY="ff"*32),
            dict(valid, PICK_DISCOVERY_KEY="0"),
            dict(valid, PICK_DISCOVERY_KEY="AB"*32), dict(valid, PICK_CAPACITY=json.dumps(tampered)),
            dict(valid, PICK_CAPACITY='{"v":1,' + valid["PICK_CAPACITY"][1:]),
            dict(valid, PICK_CAPACITY=""), dict(valid, PICK_CAPACITY="not-json"),
            dict(valid, PICK_CAPACITY="null"), dict(valid, PICK_CAPACITY="x"*513)
        ]:
            self.assertEqual(self.run_picker(**invalid)["provider"], "github")
            self.assertEqual(self.calls, [])
            self.run_picker(**invalid, PICK_PROVIDER="runski", fail=True)
            self.assertEqual(self.calls, [])
            self.assertNotIn(valid["PICK_DISCOVERY_KEY"], self.logs)
        forced = self.run_picker(**dict(valid, PICK_CAPACITY="invalid"), PICK_PROVIDER="github")
        self.assertEqual(forced["reason"], "forced-github")
        self.assertEqual(self.calls, [])

    def test_forced_provider(self):
        self.assertEqual(self.run_picker(PICK_PROVIDER="github")["reason"], "forced-github")
        self.assertEqual(self.calls, [])
        self.run_picker(page(), PICK_PROVIDER="runski", fail=True)
        self.assertIn("offline", self.logs)
        self.run_picker(PICK_PROVIDER="runski", PICK_TOKEN="", fail=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.run_picker(page(slot(2)), PICK_PROVIDER="runski")["provider"], "runski")

    def test_incomplete_inventories(self):
        first = page(slot(1), total=2)
        for last, reason in [(page(slot(1), total=2), "inventory-changed"),
                             (page(slot(2)), "inventory-changed"), (page(total=2), "invalid-response"),
                             (pick.DiscoveryError("permission-denied"), "permission-denied")]:
            result = self.run_picker(first, last)
            self.assertIn("::warning::", self.logs)
            self.assertEqual((result["provider"], result["reason"], result["idle"]), ("github", reason, "0"))
        self.assertEqual(self.run_picker(page({"status":"online"}))["reason"], "invalid-response")

    def test_http_errors_do_not_expose_details(self):
        for code, expected in [(401, "permission-denied"), (403, "permission-denied"),
                               (404, "not-found-or-denied"), (429, "rate-limited"), (500, "api-error")]:
            error = HTTPError("https://host.example", code, self.env["PICK_TOKEN"], Message(), io.BytesIO())
            with patch.object(pick, "build_opener") as stub:
                stub.return_value.open.side_effect = error
                with self.assertRaisesRegex(pick.DiscoveryError, "^" + expected + "$"):
                    pick.read_page("https://host.example", self.env["PICK_TOKEN"])
                self.assertIsInstance(stub.call_args.args[0], pick.NoRedirect)
        with patch.object(pick, "build_opener") as stub:
            stub.return_value.open.side_effect = URLError(self.env["PICK_TOKEN"])
            with self.assertRaisesRegex(pick.DiscoveryError, "^api-error$"):
                pick.read_page("https://host.example", self.env["PICK_TOKEN"])

    def test_output_injection_and_invalid_inputs(self):
        injected = self.run_picker(page(slot(1, name="runner\nextra=bad")))
        self.assertEqual(injected["runner"], "")
        self.run_picker(page(slot(1, name=self.env["PICK_TOKEN"])), fail=True)
        for name, value in [("LABELS", "self-hosted"), ("LABELS", "a,,b"), ("LABELS", "*"),
                            ("LABELS", "a\nvalue"), ("FALLBACK", '["self-hosted"]'),
                            ("FALLBACK", '["one",false]'), ("FALLBACK", "[]"),
                            ("FALLBACK", "macos\nrunner=evil"), ("FALLBACK", "["), ("SCOPE", "enterprise"),
                            ("REQUIRE_IDLE", "yes"), ("MIN_IDLE", "-1"), ("PROVIDER", "typo")]:
            self.run_picker(fail=True, **{"PICK_" + name: value})
            self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
