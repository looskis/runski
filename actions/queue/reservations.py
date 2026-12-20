"""Short-lived, repository-bound reservations carried by Actions artifact names."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime
import hmac
from http.client import HTTPException
import json
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

TTL = 75
PREFIX = "runski-hold-v1"
MAX_PAGE_BYTES = 1024 * 1024
MAX_PAGES = 3
OLD_TAIL = 20
LOOKBACK = 300
RECEIPT = re.compile(
    re.escape(PREFIX) + r"\.([1-9][0-9]{0,19})\.([1-9][0-9]{0,8})\.([1-9][0-9]{0,10})"
    r"\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]{43})"
)


def require(ok):
    if not ok:
        raise ValueError("Invalid reservation or incomplete artifact inventory")


def identity(env, now):
    repo = env.get("GITHUB_REPOSITORY", "")
    run, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
    key = env.get("QUEUE_KEY", "")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            and repo.split("/")[1] not in (".", "..") and re.fullmatch(r"[a-f0-9]{64}", key)
            and re.fullmatch(r"[1-9][0-9]{0,19}", run) and re.fullmatch(r"[1-9][0-9]{0,8}", attempt)
            and type(now) is int and 0 < now < 10**11)
    return repo, bytes.fromhex(key), int(run), int(attempt)


def encode(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def name_for(repo, key, run, attempt, ts, counts):
    require(isinstance(counts, dict) and 1 <= len(counts) <= 32
            and all(isinstance(k, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", k)
                    and type(n) is int and 1 <= n <= 64 for k, n in counts.items()))
    body = json.dumps(counts, sort_keys=True, separators=(",", ":")).encode("ascii")
    message = f"{PREFIX}\n{repo}\n{run}\n{attempt}\n{ts}\n".encode("ascii") + body
    tag = encode(hmac.digest(key, message, "sha256"))
    name = f"{PREFIX}.{run}.{attempt}.{ts}.{encode(body)}.{tag}"
    require(len(name) < 240)
    return name


def hold(env, counts, now):
    """Create a signed artifact name. A claim is effective only after upload."""
    repo, key, run, attempt = identity(env, now)
    return name_for(repo, key, run, attempt, now, counts)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_page(repo, token, page, size=100):
    url = f"https://api.github.com/repos/{repo}/actions/artifacts?per_page={size}&page={page}"
    request = Request(url, headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/vnd.github+json",
                                    "User-Agent": "runski-queue"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=6) as response:
            raw = response.read(MAX_PAGE_BYTES + 1)
        require(len(raw) <= MAX_PAGE_BYTES)
        return json.loads(raw)
    except HTTPError as error:
        error.close()
    except (HTTPException, OSError, ValueError, RecursionError):
        pass
    raise ValueError("Reservation inventory unavailable")


def creation_time(row):
    raw = row.get("created_at")
    require(isinstance(raw, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", raw))
    try:
        return datetime.fromisoformat(raw[:-1] + "+00:00").timestamp()
    except (ValueError, OSError, OverflowError):
        raise ValueError("Invalid artifact timestamp") from None


def reservations(env, now, include_self=False):
    """Read across branches, requiring a complete inventory or a verified old tail."""
    repo, key, current, _ = identity(env, now)
    token = env.get("QUEUE_TOKEN", "")
    require(token and not re.search(r"\s", token))
    total, seen, claims = None, set(), {}
    last_id, old_tail = None, 0
    for page in range(1, MAX_PAGES + 1):
        data = read_page(repo, token, page)
        require(isinstance(data, dict) and type(data.get("total_count")) is int
                and isinstance(data.get("artifacts"), list))
        if total is None:
            total = data["total_count"]
        require(0 <= total and total == data["total_count"])
        count = len(data["artifacts"])
        expected_rows = min(100, total - len(seen))
        # The total can exceed the number of visible artifacts. Require a
        # complete second read of the same prefix and a long old tail
        # before accepting a shorter first page.
        short = page == 1 and OLD_TAIL <= count < expected_rows
        require(count == expected_rows or short)
        for row in data["artifacts"]:
            require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                    and row["id"] not in seen and isinstance(row.get("name"), str))
            # Upload IDs descend. Timestamps can be slightly out of order,
            # so one old artifact cannot be used as the stopping condition.
            if total > 100 or short:
                require(last_id is None or row["id"] < last_id)
                last_id = row["id"]
                age = now - creation_time(row)
                require(age >= -5)
                old_tail = old_tail + 1 if age > LOOKBACK else 0
            seen.add(row["id"])
            name = row["name"]
            match = RECEIPT.fullmatch(name) if len(name) < 240 else None
            if not match or row.get("expired") is not False:
                continue
            run, attempt, ts = map(int, match.group(1, 2, 3))
            if not -5 <= now - ts < TTL or (run == current and not include_self):
                continue
            source = row.get("workflow_run")
            if not isinstance(source, dict) or type(source.get("id")) is not int or source["id"] != run:
                continue
            if "repository_id" in source or "head_repository_id" in source:
                origin, head = source.get("repository_id"), source.get("head_repository_id")
                if (type(origin) is not int or type(head) is not int or origin <= 0 or head != origin
                        or str(origin) != env.get("GITHUB_REPOSITORY_ID", str(origin))):
                    continue
            try:
                counts = json.loads(urlsafe_b64decode(match[4] + "==="))
                expected = name_for(repo, key, run, attempt, ts, counts)
            except (ValueError, RecursionError):
                continue
            if hmac.compare_digest(name, expected):
                claims[name] = dict(run=run, attempt=attempt, ts=ts, counts=counts, name=name)
        if short:
            require(old_tail >= OLD_TAIL)
            head = read_page(repo, token, 1, size=count)
            require(isinstance(head, dict) and type(head.get("total_count")) is int
                    and head["total_count"] == total and head.get("artifacts") == data["artifacts"])
        if len(seen) == total or old_tail >= OLD_TAIL:
            return sorted(claims.values(), key=lambda c: (c["ts"], c["run"], c["attempt"], c["name"]))
    raise ValueError("Reservation traffic exceeds the safe read window")
