"""Pick a pool once for a group of jobs. No API response bodies in logs."""
import hmac
import json
import os
import re
import sys
import time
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


def distinct_keys(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def signed_idle(env, wanted):
    raw = env.get("PICK_CAPACITY", "")
    key = env.get("PICK_DISCOVERY_KEY", "")
    if not raw or not key:
        raise DiscoveryError("incomplete-snapshot")
    if len(raw) > 512 or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise DiscoveryError("invalid-snapshot")
    try:
        data = json.loads(raw, object_pairs_hook=distinct_keys)
    except (ValueError, RecursionError):
        raise DiscoveryError("invalid-snapshot") from None
    if (not isinstance(data, dict) or set(data) != {"v", "repo", "ts", "linux", "macos", "sig"}
            or type(data["v"]) is not int or data["v"] != 1
            or type(data["ts"]) is not int or data["ts"] <= 0
            or not isinstance(data["repo"], str) or not data["repo"]
            or data["repo"] != env.get("GITHUB_REPOSITORY")
            or not isinstance(data["sig"], str) or not re.fullmatch(r"[a-f0-9]{64}", data["sig"])
            or any(type(data[k]) is not int or not 0 <= data[k] <= 10000 for k in ("linux", "macos"))):
        raise DiscoveryError("invalid-snapshot")
    payload = "runski-capacity-v1\n{repo}\n{ts}\n{linux}\n{macos}".format(**data).encode()
    digest = hmac.digest(bytes.fromhex(key), payload, "sha256").hex()
    if not hmac.compare_digest(digest, data["sig"]):
        raise DiscoveryError("invalid-snapshot")
    if not -15 <= int(time.time()) - data["ts"] <= 180:
        raise DiscoveryError("stale-snapshot")
    if env["PICK_SCOPE"] == "repo":
        for os_name in ("linux", "macos"):
            required = {"self-hosted", os_name, "arm64", f"runski-{os_name}-arm64", "runski-rust"}
            if {x.lower() for x in wanted} == required:
                return data[os_name]
    raise DiscoveryError("unsupported-pool")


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
    snapshot = env.get("PICK_CAPACITY") or env.get("PICK_DISCOVERY_KEY")
    reported = 0
    if provider != "github" and snapshot:
        try:
            reported = signed_idle(env, wanted)
            reason = "selected" if reported >= max(1, minimum) else "insufficient-capacity"
        except DiscoveryError as error:
            reason = str(error)
            print(f"::warning::Runner discovery failed ({reason}). Check signed capacity.")
    elif provider != "github":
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
    name = (idle or online)[0]["name"] if selected and not snapshot else ""
    if not name.isprintable():
        name = ""
    return {
        "runs-on": json.dumps(wanted if selected else hosted, separators=(",", ":")),
        "self-hosted": str(selected).lower(),
        "runner": name,
        "provider": "runski" if selected else "github",
        "reason": reason,
        "online": str(reported if snapshot else len(online)),
        "idle": str(reported if snapshot else len(idle)),
    }


def main():
    try:
        values = choose(os.environ)
        token = os.environ.get("PICK_TOKEN")
        key = os.environ.get("PICK_DISCOVERY_KEY", "")
        if token and any(token in value for value in values.values()):
            raise ValueError
        if re.fullmatch(r"[a-f0-9]{64}", key) and any(key in value for value in values.values()):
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
