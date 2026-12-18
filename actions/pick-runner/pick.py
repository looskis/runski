"""Pick a pool once for a group of jobs. No API response bodies in logs."""
import json
import os
import re
import sys
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class DiscoveryError(Exception):
    """Only raise with a fixed reason code safe for public logs."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_page(url, token):
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "User-Agent": "runski-pick-runner",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as error:
        error.close()
        if error.code == 429 or (error.code == 403 and
                                 (error.headers.get("X-RateLimit-Remaining") == "0" or error.headers.get("Retry-After"))):
            raise DiscoveryError("rate-limited") from None
        if error.code in (401, 403):
            raise DiscoveryError("permission-denied") from None
        if error.code == 404:
            raise DiscoveryError("not-found-or-denied") from None
        raise DiscoveryError("api-error") from None
    except (HTTPException, OSError, ValueError, RecursionError):
        raise DiscoveryError("api-error") from None


def inventory(endpoint, token):
    # Never select from a partial listing. Registration IDs identify slots,
    # even when several share one Mac or a runner name.
    runners = {}
    total = None
    page = 1
    while True:
        data = read_page(f"{endpoint}?per_page=100&page={page}", token)
        if not isinstance(data, dict) or type(data.get("total_count")) is not int or not isinstance(data.get("runners"), list):
            raise DiscoveryError("invalid-response")
        if total is None:
            total = data["total_count"]
        if total != data["total_count"]:
            raise DiscoveryError("inventory-changed")
        for row in data["runners"]:
            if (not isinstance(row, dict) or type(row.get("id")) is not int
                    or not isinstance(row.get("name"), str) or row.get("status") not in ("online", "offline")
                    or type(row.get("busy")) is not bool or not isinstance(row.get("labels"), list)
                    or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                           for label in row["labels"])):
                raise DiscoveryError("invalid-response")
            if row["id"] in runners:
                raise DiscoveryError("inventory-changed")
            runners[row["id"]] = row
        if len(runners) == total:
            return runners.values()
        if len(runners) > total or not data["runners"]:
            raise DiscoveryError("invalid-response")
        page += 1


def labels(items):
    if not isinstance(items, list) or not items:
        raise ValueError
    result = {}
    for item in items:
        if not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_. +:/-]*", item.strip(" ")):
            raise ValueError
        label = item.strip(" ")
        result.setdefault(label.lower(), label)
    return list(result.values())


def capacity(endpoint, token, wanted):
    online = []
    idle = []
    keys = {s.lower() for s in wanted}
    for row in inventory(endpoint, token):
        if row["status"] == "online" and keys <= {label["name"].lower() for label in row["labels"]}:
            online.append(row)
            if not row["busy"]:
                idle.append(row)
    return online, idle


def choose(env):
    provider = env["PICK_PROVIDER"]
    scope = env["PICK_SCOPE"]
    require_idle = env["PICK_REQUIRE_IDLE"]
    minimum = env["PICK_MIN_IDLE"]
    if (provider not in ("github", "auto", "runski") or scope not in ("repo", "org")
            or require_idle not in ("true", "false") or not re.fullmatch(r"0|[1-9][0-9]{0,5}", minimum)):
        raise ValueError
    minimum = max(int(minimum), int(require_idle == "true"))
    wanted = labels(["self-hosted"] + env["PICK_LABELS"].split(","))
    raw = env["PICK_FALLBACK"].strip(" ")
    hosted = labels(json.loads(raw) if raw.startswith("[") else [raw])
    if len(wanted) == 1 or any(label.lower() in ("self-hosted", "runski") for label in hosted):
        raise ValueError

    online, idle = [], []
    reason = "forced-github"
    token = env.get("PICK_TOKEN", "")
    if provider != "github":
        base = env["GITHUB_API_URL"].rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError
        path = "orgs/" + env["GITHUB_REPOSITORY_OWNER"] if scope == "org" else "repos/" + env["GITHUB_REPOSITORY"]
        endpoint = f"{base}/{path}/actions/runners"
        try:
            if not token.strip():
                raise DiscoveryError("missing-token")
            online, idle = capacity(endpoint, token, wanted)
            # An idle slot can be claimed while we enumerate a fleet. Refresh
            # positive idle decisions once. Only GitHub can assign a runner.
            if minimum and len(idle) >= minimum:
                online, idle = capacity(endpoint, token, wanted)
            if not online:
                reason = "offline"
            elif len(idle) < minimum:
                reason = "insufficient-capacity" if idle else "busy"
            else:
                reason = "selected"
        except DiscoveryError as error:
            reason = str(error)
            online, idle = [], []
            print(f"::warning::Runner discovery failed ({reason}). Check runner read access and scope.")

    selected = reason == "selected"
    if provider == "runski" and not selected:
        raise DiscoveryError(reason)
    name = (idle or online)[0]["name"] if selected else ""
    if not name.isprintable():
        name = ""
    return {
        "runs-on": json.dumps(wanted if selected else hosted, separators=(",", ":")),
        "self-hosted": str(selected).lower(),
        "runner": name,
        "provider": "runski" if selected else "github",
        "reason": reason,
        "online": str(len(online)),
        "idle": str(len(idle)),
    }


def main():
    try:
        values = choose(os.environ)
        token = os.environ.get("PICK_TOKEN")
        if token and any(token in value for value in values.values()):
            raise ValueError
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for key, value in values.items():
                print(f"{key}={value}", file=out)
        print(f"::notice::Runner provider {values['provider']} ({values['reason']})")
        return 0
    except DiscoveryError as error:
        print(f"::error::Runski required but unavailable ({error}).")
    except (ValueError, KeyError, RecursionError, OSError):
        print("::error::Invalid picker inputs or Actions environment. Check the pick-runner README.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
