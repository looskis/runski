"""Offline tests of signed capacity receipts. No access to live GitHub."""
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reservations as r

NOW = 1900000000
ENV = dict(QUEUE_KEY="23" * 32, QUEUE_TOKEN="test-token", GITHUB_REPOSITORY="example/project",
           GITHUB_RUN_ID="901", GITHUB_RUN_ATTEMPT="1")


def artifact(run, n, *, env=ENV, counts=None, ts=NOW, **changes):
    name = r.hold(dict(env, GITHUB_RUN_ID=str(run)), counts or {"build": 2}, ts)
    return dict(dict(name=name, id=n, expired=False, created_at=timestamp(NOW-ts), workflow_run=dict(id=run)), **changes)


def timestamp(age):
    return datetime.fromtimestamp(NOW - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def page(*rows, total=None):
    return dict(artifacts=list(rows), total_count=len(rows) if total is None else total)


class Reservations(unittest.TestCase):
    def setUp(self):
        self.read = patch.object(r, "read_page").start()
        self.addCleanup(patch.stopall)

    def test_canonical_deterministic_and_portable(self):
        a = r.hold(ENV, {"build": 3, "checks": 1}, NOW)
        self.assertEqual(a, r.hold(ENV, {"checks": 1, "build": 3}, NOW))
        self.assertRegex(a, r"^[a-zA-Z0-9_.-]{1,239}$")
        for value in (ENV["GITHUB_REPOSITORY"], ENV["QUEUE_KEY"], ENV["QUEUE_TOKEN"]):
            self.assertNotIn(value, a)
        self.assertNotEqual(a, r.hold(dict(ENV, GITHUB_RUN_ATTEMPT="2"), {"build": 3, "checks": 1}, NOW))
        self.read.assert_not_called()

    def test_own_receipt_requires_explicit_opt_in(self):
        ours = artifact(901, 1)
        old = artifact(900, 2, ts=NOW-74)
        other = artifact(902, 3, env=dict(ENV, GITHUB_RUN_ATTEMPT="4"))
        rows = [other, ours, old, dict(old, id=55), artifact(7, 4, ts=NOW-75),
                artifact(9, 5, ts=NOW+6), artifact(8, 6, expired=True)]
        for inventory in (rows, rows[::-1]):
            self.read.return_value = page(*inventory)
            claims = r.reservations(ENV, NOW)
            self.assertEqual(claims, [
                dict(run=900, attempt=1, ts=NOW-74, counts={"build": 2}, name=old["name"]),
                dict(run=902, attempt=4, ts=NOW, counts={"build": 2}, name=other["name"]),
            ])
            all_claims = r.reservations(ENV, NOW, include_self=True)
            self.assertEqual([claim["name"] for claim in all_claims], [old["name"], ours["name"], other["name"]])

    def test_foreign_forged_expired_and_unbound(self):
        sig = artifact(301, 1)["name"]
        body = artifact(301, 2, counts={"build": 4})["name"]
        self.read.return_value = page(
            artifact(301, 1, name=body.rsplit(".", 1)[0] + "." + sig.rsplit(".", 1)[1]),
            artifact(302, 2, name=sig),
            artifact(303, 3, env=dict(ENV, QUEUE_KEY="be" * 32)),
            artifact(304, 4, env=dict(ENV, GITHUB_REPOSITORY="another/repo")),
            artifact(305, 5, workflow_run=None),
            artifact(306, 6, workflow_run={"id": 306, "repository_id": 3, "head_repository_id": 5}),
            artifact(307, 7, name="not-a-reservation"),
            artifact(308, 8, name=sig.replace(".301.1.", ".308.2.")),
            artifact(309, 9, name=sig.replace(".301.1.", ".309.1.").replace(sig.split(".")[4], "A")),
            artifact(310, 10, name=sig + "x" * 250),
        )
        self.assertEqual(r.reservations(ENV, NOW), [])

    def test_reject_bad_inputs(self):
        for counts in [{}, [], {"bad pool": 1}, {"test": 0}, {"test": False}, {"test": 65},
                       {f"slot-{i}": 1 for i in range(20)}]:
            with self.assertRaises(ValueError):
                r.hold(ENV, counts, NOW)
        for update in [dict(QUEUE_KEY="secret"), dict(GITHUB_REPOSITORY="owner/.."),
                       dict(GITHUB_RUN_ID="1\n"), dict(GITHUB_RUN_ATTEMPT="0"), dict(QUEUE_TOKEN="")]:
            with self.assertRaises(ValueError) as error:
                r.reservations(dict(ENV, **update), NOW)
            self.assertNotIn(ENV["QUEUE_KEY"], str(error.exception))
        self.read.assert_not_called()

    def test_large_inventory_needs_a_convincing_old_tail(self):
        recent = [dict(id=10000-i, name="report", created_at=timestamp(i)) for i in range(100)]
        rows = [dict(row, created_at=timestamp(700+i)) if i >= 100-r.OLD_TAIL else row
                for i, row in enumerate(recent)]
        rows[0] = artifact(321, 10000, ts=NOW+5)
        # Earlier timestamps can be out of order even when IDs decrease.
        rows[3]["created_at"] = timestamp(350)
        rows[4]["created_at"] = timestamp(7)
        self.read.return_value = page(*rows, total=3931)
        self.assertEqual([c["run"] for c in r.reservations(ENV, NOW)], [321])
        self.read.assert_called_once()
        for replacement in [dict(rows[2], id=999997), dict(rows[2], created_at="invalid"),
                            dict(rows[2], created_at=timestamp(-8))]:
            with self.assertRaises(ValueError):
                self.read.return_value = page(*rows[:2], replacement, *rows[3:], total=3931)
                r.reservations(ENV, NOW)
        self.read.side_effect = [page(*(dict(row, id=row["id"] - 100*i)
                                        for row in recent), total=3931) for i in range(r.MAX_PAGES)]
        with self.assertRaises(ValueError):
            r.reservations(ENV, NOW)

    def test_short_history_requires_the_same_full_head_and_an_old_tail(self):
        rows = [artifact(321, 1000), artifact(901, 999)]
        rows.extend(dict(id=998-i, name="old", created_at=timestamp(600+i)) for i in range(57))
        history = page(*rows, total=60)
        self.read.return_value = history
        self.assertEqual([c["run"] for c in r.reservations(ENV, NOW)], [321])
        self.assertEqual(self.read.call_count, 2)
        self.read.assert_called_with(ENV["GITHUB_REPOSITORY"], ENV["QUEUE_TOKEN"], 1, size=59)
        self.assertEqual([c["run"] for c in r.reservations(ENV, NOW, include_self=True)], [321, 901])
        for changed in (page(*rows, total=61), page(*rows[:-1], total=60), None,
                        page(artifact(322, 1001), *rows[1:], total=60)):
            self.read.side_effect = [history, changed]
            with self.assertRaises(ValueError):
                r.reservations(ENV, NOW)

    def test_short_page_cannot_hide_recent_or_unordered_entries(self):
        rows = [dict(id=100-i, name="old", created_at=timestamp(600+i)) for i in range(30)]
        for short in (rows[:19], rows[:11]+[dict(rows[11], created_at=timestamp(5))]+rows[12:],
                      rows[:-1]+[dict(rows[-1], id=105)], rows[:-1]+[rows[0]],
                      rows[:-1]+[dict(rows[-1], created_at="bad")]):
            self.read.side_effect = [page(*short, total=60)]
            with self.assertRaises(ValueError):
                r.reservations(ENV, NOW)

    def test_short_later_page_still_fails(self):
        first = [dict(id=200-i, name="new", created_at=timestamp(1)) for i in range(100)]
        last = [dict(id=100-i, name="old", created_at=timestamp(600)) for i in range(29)]
        self.read.side_effect = [page(*first, total=130), page(*last, total=130)]
        with self.assertRaises(ValueError):
            r.reservations(ENV, NOW)

    def test_repo_identity(self):
        self.read.return_value = page(artifact(101, 1, workflow_run=dict(id=101, repository_id=17, head_repository_id=17)))
        self.assertEqual(r.reservations(dict(ENV, GITHUB_REPOSITORY_ID="83"), NOW), [])
        self.assertEqual(len(r.reservations(dict(ENV, GITHUB_REPOSITORY_ID="17"), NOW)), 1)

    def test_full_repository_listing_or_error(self):
        rows = [dict(id=i, name="report", created_at=timestamp(1)) for i in range(200, 100, -1)]
        first = page(*rows, total=101)
        self.read.side_effect = [first, page(artifact(321, 100), total=101)]
        self.assertEqual([c["run"] for c in r.reservations(ENV, NOW)], [321])
        for pages in ([first, page(total=101)], [first, page(rows[0], total=101)],
                      [first, page(total=100)], [page(total=9000)],
                      [None], [page(total=True)], [page({"id": 1})]):
            self.read.side_effect = pages
            with self.assertRaises(ValueError):
                r.reservations(ENV, NOW)


class Transport(unittest.TestCase):
    @patch.object(r, "build_opener")
    def test_only_fixed_origin_no_redirects_and_bounded_reads(self, opener):
        http = opener.return_value.open
        http.return_value = io.BytesIO(json.dumps(page()).encode())
        self.assertEqual(r.reservations(dict(ENV, GITHUB_API_URL="https://invalid.invalid"), NOW), [])
        request = http.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/example/project/actions/artifacts?per_page=100&page=1")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, None, None, None, None))
        for raw in [b"not-json", b" " * r.MAX_PAGE_BYTES + b"{}"]:
            http.return_value = io.BytesIO(raw)
            with self.assertRaises(ValueError):
                r.reservations(ENV, NOW)
        http.side_effect = HTTPError("bad", 403, ENV["QUEUE_TOKEN"], {}, io.BytesIO(b"private"))
        with self.assertRaises(ValueError) as error:
            r.reservations(ENV, NOW)
        self.assertNotIn(ENV["QUEUE_TOKEN"], str(error.exception))
        self.assertNotIn("private", str(error.exception))


if __name__ == "__main__":
    unittest.main()
