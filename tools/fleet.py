#!/usr/bin/env python3
"""Coordinate a bounded pool of one-job Runski Linux or macOS VMs from one operator Mac."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

ALIAS = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"
RESERVED = {"self-hosted", "linux", "macos", "windows", "arm64", "arm", "x86",
            "x64", "runski-macos", "runski-macos-arm64", "runski-linux", "runski-linux-arm64", "runski-rust", "runski-web",
            "runski-rosetta"}
LABS = Path("/tmp")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def number(value, low, high):
    require(type(value) is int and low <= value <= high, f"expected an integer in {low}..{high}")


def config(data):
    fields = {"repository", "pool", "hosts", "idle", "spare", "profile", "labels", "lifetime", "platform", "image", "rosetta",
              "prepared", "warm"}
    require(isinstance(data, dict) and set(data) <= fields, "unknown fleet setting")
    repo = data["repository"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo)
            and repo.split("/")[1] not in {".", ".."}, "expected a GitHub owner/repo")
    require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", data["pool"]), "invalid pool name")
    require(data.setdefault("profile", "rust") in ("base", "rust", "web"), "invalid profile")
    require(data.setdefault("platform", "linux") in ("linux", "macos"), "invalid platform")
    require(isinstance(data.get("rosetta", False), bool), "rosetta must be a boolean")
    require(isinstance(data.get("prepared", False), bool), "prepared must be a boolean")
    if "warm" in data:
        warm = data["warm"]
        require(isinstance(warm, dict) and set(warm) <= {"disk", "workflow", "branch"} and data.get("prepared"),
                "a warm cache disk needs a prepared pool, a disk limit and a workflow")
        number(warm["disk"], 20, 2048)
        require(re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", warm["workflow"])
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,99}", warm.setdefault("branch", "main")),
                "invalid warm disk workflow or branch")
    if data["platform"] == "macos":
        require(not {"rosetta", "prepared", "warm"} & set(data), "Linux disk and rosetta settings require a Linux pool")
        require(data["profile"] != "web", "web profile requires Linux")
        require(re.fullmatch(r"ghcr\.io/cirruslabs/macos-[a-z0-9._-]+@sha256:[0-9a-f]{64}",
                             data.get("image", "")), "expected a digest-pinned macOS Tart image")
    else:
        require("image" not in data, "image applies only to macOS pools")
    number(data.setdefault("lifetime", 120), 10, 1440)
    labels = data.setdefault("labels", [])
    require(isinstance(labels, list) and all(re.fullmatch(ALIAS, s) and s.lower() not in RESERVED
                                            for s in labels), "invalid or reserved extra label")
    require(isinstance(data["hosts"], list) and data["hosts"], "expected a host allowlist")
    seen = set()
    for h in data["hosts"]:
        require(isinstance(h, dict) and set(h) <= {"alias", "slots", "cpus", "memory"}, "invalid host")
        alias = h["alias"]
        require(re.fullmatch(ALIAS, alias) and alias.lower() not in seen, "invalid or repeated host alias")
        seen.add(alias.lower())
        number(h["slots"], 1, 64)
        number(h.setdefault("cpus", 4), 2, 128)
        number(h.setdefault("memory", 8), 4, 1024)
    number(data.setdefault("idle", 1), 1, sum(h["slots"] for h in data["hosts"]))
    number(data.setdefault("spare", data["idle"]), 1, data["idle"])
    return data


def discovery_hosts(cfg):
    """Slot limits for a single signed pool, after config() checked the aliases."""
    hosts = {host["alias"]: host["slots"] for host in cfg["hosts"]}
    require(sum(hosts.values()) <= 64, "discovery supports up to 64 slots per pool")
    if any(alias.lower() == "localhost" for alias in hosts):
        require(list(hosts) == ["localhost"], "keep local and SSH workers in separate pools")
    else:
        require("warm" not in cfg, "a warm cache disk requires --local")
    return hosts


def boot_identity():
    """Keep the hardware fingerprint and boot session on the operator Mac."""
    def read(*args):
        return subprocess.check_output(args, stdin=subprocess.DEVNULL, timeout=10)

    info = plistlib.loads(read("/usr/sbin/ioreg", "-ard1", "-c", "IOPlatformExpertDevice"))
    machine = uuid.UUID(info[0]["IOPlatformUUID"])
    boot = uuid.UUID(read("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid").decode().strip())
    start = re.match(rb"\{\s*sec\s*=\s*(\d+),", read("/usr/sbin/sysctl", "-n", "kern.boottime"))
    require(machine.int and boot.int and start and 0 < int(start[1]) <= time.time(), "cannot verify local boot identity")
    return hashlib.sha256(machine.bytes).hexdigest(), str(boot), int(start[1])


def private_file(path, limit=2048):
    meta = path.lstat()
    require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
            and meta.st_nlink == 1 and not meta.st_mode & 0o077 and meta.st_size < limit,
            f"inspect unsafe fleet record {path}")
    return meta


def record_boot(root, cfg, host, boot):
    marker = root / (cfg["pool"] + ".boot.json")
    record = dict(host=host, boot=boot, pool=cfg["pool"], repository=cfg["repository"],
                  platform=cfg["platform"])
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, marker)


def recover_local(root, cfg):
    """Archive proven previous-boot leases while holding the pool lock."""
    require(cfg.get("local") and len(cfg["hosts"]) == 1 and cfg["hosts"][0]["alias"] == "localhost",
            "reboot recovery requires one local host")
    host, boot, started = boot_identity()
    prefix = cfg["pool"] + "."
    marker = root / (prefix + "boot.json")
    previous = None
    if os.path.lexists(marker):
        private_file(marker)
        previous = json.loads(marker.read_text())
        require(isinstance(previous, dict) and previous.get("host") == host
                and previous.get("repository") == cfg["repository"]
                and previous.get("pool") == cfg["pool"] and previous.get("platform") == cfg["platform"]
                and isinstance(previous.get("boot"), str), f"inspect boot marker {marker}")
        old_id = uuid.UUID(previous["boot"])
        require(old_id.int and str(old_id) == previous["boot"], f"invalid boot identifier in {marker}")
    changed = previous is not None and previous["boot"] != boot
    prior, seen = set(), set()
    moved = []
    for suffix in ("prior", "prior-standby", "active", "retired", "standby"):
        for path in root.glob(prefix + "*." + suffix):
            info = private_file(path)
            standby = suffix in ("standby", "prior-standby")
            require(previous and re.fullmatch(re.escape(prefix) + r"[a-f0-9]{20}", path.stem)
                    and path.read_text() == cfg["repository"] + " localhost\n" and path.stem not in seen
                    and (not standby or cfg["platform"] == "macos"),
                    f"inspect local reservation {path}")
            seen.add(path.stem)
            archived = suffix in ("prior", "prior-standby")
            if not archived and not changed:
                continue
            # Also reject any newer lease from an older script run during this boot.
            require(info.st_mtime < started and getattr(info, "st_birthtime", 0) < started,
                    f"inspect current-boot reservation {path}")
            if not standby:
                prior.add(path.stem)
            if not archived:
                moved.append((path, ".prior-standby" if standby else ".prior"))
    # Validate the complete set before renaming anything. After an interruption,
    # .prior files survive and the old marker remains until the last rename.
    for path, suffix in moved:
        path.rename(path.with_suffix(suffix))
    if changed or previous is None:
        record_boot(root, cfg, host, boot)
    if moved:
        print(f"Archived {len(moved)} local reservations from a previous boot.", flush=True)
    return prior


def guests():
    """The folder and supervisor process of every local Linux guest, or None while any folder is unclear."""
    found = {}
    for lab in LABS.glob("runski.*"):
        try:
            name, pid = (lab / "guest").read_text().split()
            found[name] = lab, int(pid)
        except (OSError, ValueError):
            if os.path.lexists(lab):
                return None
    return found


def discard(lab):
    """Delete the VM and the folder of a supervisor that was killed."""
    if (lab / "lima/ci").exists():
        env = dict(HOME=str(lab / "home"), LIMA_HOME=str(lab / "lima"), TMPDIR=f"{lab}/tmp/",
                   PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        subprocess.run([str(lab / "tools/bin/limactl"), "delete", "--force", "ci"], env=env, timeout=60, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(lab)


def settle_leases(root, cfg):
    """Release the guests of a coordinator that died.

    A Linux supervisor names its folder after its guest and deletes that folder last.
    This stops guests without a job. A guest with a job keeps its lease until it is done.
    """
    leases = {path.stem: path for path in root.glob(cfg["pool"] + ".*.active")}
    if not leases or cfg.get("platform", "linux") != "linux" or (present := guests()) is None:
        return
    left, stopping = leases.keys() & present.keys(), set()
    rows = registrations(cfg["repository"], cfg["pool"] + ".") if left else {}
    for name in left:
        try:
            if name in rows:
                require(not rows[name]["busy"], "busy")
                api(cfg["repository"], f"/{rows[name]['id']}", "DELETE", None)  # Refused if it just received a job.
        except (ValueError, subprocess.CalledProcessError):
            continue
        lab, pid = present[name]
        supervisor = subprocess.run(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=10,
                                    text=True, errors="replace")
        if name in supervisor.stdout:
            os.killpg(pid, signal.SIGTERM)
        elif not supervisor.stdout:
            discard(lab)
        else:
            continue
        stopping.add(name)
    deadline = time.monotonic() + 10
    while stopping and time.monotonic() < deadline:
        present = guests()  # Unclear for a moment while a folder is being deleted.
        if present is not None:
            stopping &= present.keys()
        time.sleep(0.5)
    for name in leases.keys() - (leases if present is None else present.keys()):
        private_file(leases[name])
        leases[name].rename(leases[name].with_suffix(".retired"))
        print(f"Released {name}, a guest of a coordinator that stopped early", flush=True)


def prior_offline(cfg, prior, records):
    """Archived leases grant no authority to delete registrations or operate on guests."""
    ignored = set()
    expected = {"self-hosted", "arm64", "runski-" + cfg["platform"] + "-arm64"}
    for name in prior:
        row = records.get(name)
        if (not isinstance(row, dict) or row.get("name") != name or row.get("busy") is not False
                or row.get("status") != "offline" or not isinstance(row.get("os"), str)
                or row["os"].lower() != cfg["platform"] or not isinstance(row.get("labels"), list)):
            continue
        labels = row["labels"]
        if (all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels)
                and expected <= {label["name"].lower() for label in labels}):
            ignored.add(name)
    return ignored


@contextmanager
def locked(root, pool, cfg=None):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not root.is_symlink() and root.stat().st_uid == os.getuid()
            and not root.stat().st_mode & 0o077, "use a private fleet state directory")
    with (root / (pool + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("pool is already running on this coordinator") from None
        prior = set()
        if cfg and cfg.get("recover_after_reboot"):
            require(cfg["pool"] == pool, "recovery pool mismatch")
            prior = recover_local(root, cfg)
            settle_leases(root, cfg)
        # Only the process holding the original pipe may promote a standby.
        require(not any(root.glob(pool + ".*.standby")), f"inspect unfinished standby under {root}")
        require(not any(root.glob(pool + ".*.active")), f"inspect unfinished reservations under {root}")
        yield prior


class Reader:
    """Read GitHub through gh. An unchanged answer uses none of the hourly requests."""
    def __init__(self):
        self.answers = {}

    def get(self, path):
        tag, body, _ = self.answers.get(path, (None, None, 0))
        done = subprocess.run(["gh", "api", "--hostname", "github.com", "--include", path,
                               *(["--header", "If-None-Match: " + tag] if tag else [])],
                              timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
        head, _, latest = done.stdout.partition(b"\r\n\r\n")
        status, *fields = head.decode("latin-1").splitlines() or [""]
        if done.returncode == 0 and re.fullmatch(r"HTTP/[0-9.]+ 200\b.*", status):
            tag, body = next((f[6:] for f in fields if f.lower().startswith("etag: ")), None), latest
        elif not (tag and re.fullmatch(r"HTTP/[0-9.]+ 304\b.*", status)):
            raise OSError("GitHub read failed")
        now = time.monotonic()
        self.answers[path] = tag, body, now
        for old in [key for key, value in list(self.answers.items()) if now - value[2] > 1800]:
            self.answers.pop(old, None)
        return body


READER = Reader()


def runner_rows(repo):
    rows = []
    for page in range(1, 101):
        data = json.loads(READER.get(f"repos/{repo}/actions/runners?per_page=100&page={page}"))
        rows += data["runners"]
        if len(rows) >= data["total_count"] or not data["runners"]:
            return rows
    raise ValueError("incomplete runner inventory")


def api(repo, path, method, query):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", method,
                             "repos/" + repo + "/actions/runners" + path, *(["--jq", query] if query else [])],
                            timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True)
    return result.stdout.strip()


def inventory(repo, prefix):
    return {row["name"]: row["busy"] for row in runner_rows(repo) if row["name"].startswith(prefix)}


def registrations(repo, prefix):
    # Reject duplicates even across pages. Leftover runners are removed by these IDs.
    seen = set()
    records = {}
    for row in runner_rows(repo):
        name, rid = row["name"], row["id"]
        require(isinstance(name, str) and type(rid) is int and rid > 0
                and rid not in seen and name not in records and type(row["busy"]) is bool,
                "ambiguous runner inventory")
        seen.add(rid)
        if name.startswith(prefix):
            records[name] = row
    return records


def cleanup_marker(cfg):
    return "RUNSKI_" + cfg["platform"].upper() + "_CLEAN=1"


def command(cfg, host, name):
    url = "https://github.com/" + cfg["repository"]
    labels = ",".join(cfg["labels"])
    if cfg["platform"] == "macos":
        executable = ".local/share/runski/macos-worker.sh"
        args = [url, name, labels, str(host["cpus"]), str(host["memory"]), cfg["profile"],
                str(cfg["lifetime"]), cfg["image"]]
    else:
        executable = ".local/bin/runski"
        args = ["linux", "--url", url, "--name", name,
                "--cpus", str(host["cpus"]), "--memory", str(host["memory"]),
                "--profile", cfg["profile"], "--lifetime", str(cfg["lifetime"])]
        if cfg.get("rosetta"):
            args.append("--rosetta")
        if cfg.get("prepared"):
            args.append("--prepared")
        if cfg.get("warm"):
            args += ["--warm-disk", str(cfg["warm"]["disk"])]
        if labels:
            args += ["--labels", labels]
    if cfg.get("local"):
        # An operator can pin a worker build to one local agent without
        # upgrading other pools. No path comes from the pool JSON.
        setting = "RUNSKI_BIN" if cfg["platform"] == "linux" else "RUNSKI_MAC_WORKER"
        path = os.environ.get(setting, str(Path.home() / executable))
        require(Path(path).is_absolute(), f"use an absolute {setting} path")
        return [path, *args]
    # Never relay guest output. Require the supervisor's final cleanup marker.
    check = (f'last=$("$HOME/{executable}" ' + shlex.join(args) +
             f' | /usr/bin/tail -n 1); rc=$?; [[ "$last" == {cleanup_marker(cfg)} ]] || exit 125; '
             'echo "RUNSKI_CLEAN_$rc"')
    return ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oForwardAgent=no",
            "-oClearAllForwardings=yes", "-oConnectTimeout=12", "-oServerAliveInterval=15",
            "-oServerAliveCountMax=3", "-oControlMaster=no", "-oControlPath=none",
            *(["-F", str(cfg["ssh_config"])] if cfg.get("ssh_config") else []),
            "--", host["alias"],
            "/bin/bash -o pipefail -c " + shlex.quote(check)]


def accepted(cfg, name, run, attempt):
    """Whether this exact guest's job may set its pool's cache disk. None means GitHub is not done yet."""
    def read(path, query):
        done = subprocess.run(["gh", "api", "--hostname", "github.com", "--paginate", f"repos/{cfg['repository']}/{path}",
                               "--jq", query], timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True)
        return [json.loads(line) for line in done.stdout.splitlines()]

    warm, path = cfg["warm"], f"actions/runs/{run}/attempts/{attempt}"
    # Pull request jobs can write the same request. Only a trusted event in the
    # one chosen workflow, on the chosen branch of this repository, counts.
    [row] = read(path, "{path, event, branch: .head_branch, source: .head_repository.full_name} | @json")
    if (row["path"].split("@")[0] != warm["workflow"] or row["branch"] != warm["branch"]
            or row["event"] not in ("push", "schedule", "workflow_dispatch")
            or str(row["source"]).lower() != cfg["repository"].lower()):
        return False
    jobs = [job for job in read(path + "/jobs?per_page=100", ".jobs[] | {runner_name, status, conclusion} | @json")
            if job["runner_name"] == name]
    if len(jobs) != 1 or jobs[0]["status"] != "completed":
        return None
    return jobs[0]["conclusion"] == "success"


def settle_warm(cfg, folder):
    """Decide on cache disks that finished guests of this pool offered. Return whether one was kept."""
    waiting, kept = [], False
    for disk in (folder / "offers").glob(cfg["pool"] + ".*.raw"):
        offer = disk.with_suffix(".offer")
        age = time.time() - disk.stat().st_ctime
        match = offer.is_file() and re.fullmatch(r"([1-9][0-9]{0,18}) ([1-9][0-9]{0,3})\n", offer.read_text())
        if match:
            waiting.append((int(match[1]), int(match[2]), age, disk, offer))
        elif age > 900:  # Its supervisor stopped before it completed the offer.
            disk.unlink()
            offer.unlink(missing_ok=True)
    # Oldest first, so the latest verified job decides.
    for run, attempt, age, disk, offer in sorted(waiting):
        try:
            verdict = accepted(cfg, disk.stem, run, attempt)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            verdict = None
        if verdict is None and age < 900:
            continue
        if verdict:
            os.replace(disk, folder / (cfg["pool"] + ".raw"))
            kept = True
        else:
            disk.unlink()
        offer.unlink()
        print(f"{disk.stem}: {'kept' if verdict else 'discarded'} its cache disk", flush=True)
    return kept


class LocalOutput(threading.Thread):
    """Drain a supervisor pipe as it runs, retaining only the final marker."""
    def __init__(self, stream, cfg):
        super().__init__(daemon=True)
        self.stream = stream
        self.marker = b"\n" + cleanup_marker(cfg).encode() + b"\n"
        self.clean = False

    def run(self):
        tail = b"\n"
        try:
            with self.stream:
                while chunk := self.stream.read(65536):
                    tail = (tail + chunk)[-len(self.marker):]
        except OSError:
            return
        self.clean = tail == self.marker


def supervisor_env(cfg):
    clean = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME") if k in os.environ}
    if cfg.get("local"):
        return dict(clean, PATH="/usr/bin:/bin:/usr/sbin:/sbin")
    return dict(clean, **{k: os.environ[k] for k in ("PATH", "SSH_AUTH_SOCK") if k in os.environ})


class Refresh:
    """Renew a local pool's prepared disk once a night, while none of its guests has a job."""
    HOUR = 3

    def __init__(self, cfg):
        self.cfg = cfg if cfg.get("local") and cfg.get("prepared") else None
        self.proc = self.output = self.day = None

    def poll(self, busy):
        now = time.localtime()
        if self.proc:
            if self.proc.poll() is not None:
                self.finish()
        elif self.cfg and not busy and now.tm_hour == self.HOUR and self.day != now.tm_yday:
            self.day = now.tm_yday
            name = self.cfg["pool"] + "." + secrets.token_hex(10)
            self.proc = subprocess.Popen(command(self.cfg, self.cfg["hosts"][0], name) + ["--prepare-only"],
                                         env=supervisor_env(self.cfg), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            self.output = LocalOutput(self.proc.stdout, self.cfg)
            self.output.start()

    def finish(self):
        self.output.join(timeout=5)
        clean, code, self.proc = self.output.clean, self.proc.returncode, None
        print(f"Prepared disk refresh exited {code}" + ("" if clean else ". Inspect its VM and private lab in /tmp"),
              flush=True)
        if not clean:
            self.cfg = None

    def stop(self):
        if not self.proc:
            return
        for sig, seconds in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=seconds)
                break
            except subprocess.TimeoutExpired:
                continue
        self.finish()


def registration_token(cfg):
    token = api(cfg["repository"], "/registration-token", "POST", ".token")
    require(token and token != b"null" and not re.search(rb"\s", token), "registration token unavailable")
    return token


def check_prewarm(cfg, once):
    require(not once and cfg.get("local") and cfg.get("retire_expired") and not cfg.get("ssh_config")
            and cfg["platform"] == "macos" and len(cfg["hosts"]) == 1
            and cfg["hosts"][0]["alias"] == "localhost" and cfg["hosts"][0]["slots"] == 1,
            "--prewarm-macos requires --local --serve --retire-expired and exactly one macOS slot")


@dataclass
class Slot:
    host: dict
    proc: object = None
    name: str = ""
    ready: float = 0
    failures: int = 0
    retired: Path = None
    leftover: float = None
    notified: bool = False
    output: LocalOutput = None
    standby_stat: object = None
    record: str = ""
    started: float = 0
    offline: float = None
    spared: bool = False
    replaced: bool = False

    def reconcile(self, cfg, runners, records=None):
        """Free this slot once GitHub no longer lists the runner of its finished VM."""
        if not self.retired:
            return
        name, now = self.retired.stem, time.monotonic()
        automatic = cfg.get("retire_expired")
        if name in runners:
            if self.leftover is None:
                self.leftover = now
            row = (records or {}).get(name, {})
            if (automatic and now - self.leftover >= 15
                    and row.get("busy") is False and row.get("status") == "offline"):
                # This lease proves that the VM is gone, and no other VM ever had its random
                # name. GitHub drops a used runner itself and refuses to remove one with a job.
                try:
                    api(cfg["repository"], f"/{row['id']}", "DELETE", None)
                    del runners[name]
                    print(f"{self.host['alias']}: removed the leftover runner {name}", flush=True)
                except (OSError, subprocess.SubprocessError):
                    pass  # Try again on the next pass.
        if name not in runners:
            self.retired.unlink()
            self.retired = self.leftover = None
            self.notified = False
        elif not self.notified and now - self.leftover >= (300 if automatic else 0):
            print(f"{self.host['alias']}: slot paused for {name} after VM teardown. "
                  "If the registration persists, verify it is offline and remove only that exact "
                  "runner in GitHub Actions settings. This slot resumes when it disappears.",
                  file=sys.stderr)
            self.notified = True

    def outdated(self, cfg, row, renewed):
        """Whether an idle VM should make room for a new one. It keeps the cache disk it started with."""
        now = time.monotonic()
        self.offline = None if row.get("status") == "online" else self.offline or now
        # A VM ends at its lifetime, even in the middle of a job it started late.
        return row.get("busy") is False and (self.started < renewed or now - self.started > cfg["lifetime"] * 45
                                             or self.offline is not None and now - self.offline > 600)

    def replace(self, cfg, row):
        try:
            api(cfg["repository"], f"/{row['id']}", "DELETE", None)  # Refused if it just received a job.
        except (OSError, subprocess.SubprocessError):
            return
        self.replaced = True
        print(f"{self.host['alias']}: replacing the idle VM {self.name}", flush=True)
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def backoff(self):
        self.failures = min(6, self.failures + 1)
        self.ready = time.monotonic() + min(300, 10 * 2 ** (self.failures - 1))

    def start(self, cfg, prefix, root, *, standby=False):
        if standby:
            check_prewarm(cfg, False)
            require(not any(root.glob(prefix + "*.standby")), "inspect previous standby")
        else:
            token = registration_token(cfg)
        self.name = prefix + secrets.token_hex(10)
        self.lease = root / (self.name + (".standby" if standby else ".active"))
        if standby:
            require(not any(root.glob(self.name + ".*")), "conflicting standby identity")
        self.notified = self.spared = self.replaced = False
        self.offline, self.started = None, time.monotonic()
        self.record = cfg["repository"] + " " + self.host["alias"] + "\n"
        # Write before spawning. On a crash a subsequent invocation must stop for reconciliation.
        with self.lease.open("x") as f:
            f.write(self.record)
            if standby:
                os.fchmod(f.fileno(), 0o600)
                f.flush()
                os.fsync(f.fileno())
                self.standby_stat = os.fstat(f.fileno())
        clean_env = supervisor_env(cfg)
        argv = command(cfg, self.host, self.name)
        if standby:
            argv.append("--standby")
        try:
            self.proc = subprocess.Popen(argv, env=clean_env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            self.lease.unlink()
            raise
        if cfg.get("local"):
            self.output = LocalOutput(self.proc.stdout, cfg)
            self.output.start()
        if standby:
            print(f"{self.host['alias']}: preparing standby {self.name}", flush=True)
        else:
            self.register(token)

    def register(self, token):
        try:
            with self.proc.stdin as stream:
                stream.write(token + b"\n")
        except BrokenPipeError:
            pass  # Inspect the child exit on the next pass.
        print(f"{self.host['alias']}: started {self.name}", flush=True)

    def verify_standby(self):
        info = private_file(self.lease)
        require(self.lease.name == self.name + ".standby" and os.path.samestat(info, self.standby_stat)
                and info.st_mtime_ns == self.standby_stat.st_mtime_ns
                and self.lease.read_text() == self.record,
                f"inspect changed standby lease {self.lease}")

    def promote(self, cfg, stop):
        def check_reservations():
            self.verify_standby()
            root, prefix = self.lease.parent, cfg["pool"] + "."
            require(list(root.glob(prefix + "*.standby")) == [self.lease]
                    and not any(root.glob(prefix + "*.active"))
                    and not any(root.glob(prefix + "*.retired")), "unexpected pool reservation")

        check_reservations()
        if stop.is_set() or self.proc.poll() is not None:
            return False
        token = registration_token(cfg)
        check_reservations()
        if stop.is_set() or self.proc.poll() is not None:
            return False
        # The forecast's lease age and the lifetime both start at admission. A
        # crash after the rename leaves the ordinary active reservation.
        path = self.lease.with_suffix(".active")
        require(not os.path.lexists(path), f"inspect existing reservation {path}")
        self.lease = self.lease.rename(path)
        self.standby_stat = None
        os.utime(self.lease, follow_symlinks=False)
        self.started = time.monotonic()
        self.register(token)
        return True

    def finish(self, code, once):
        if self.standby_stat:
            self.proc.stdin.close()
        if self.output:
            self.output.join(timeout=5)
            clean = code >= 0 and self.output.clean
            self.output = None
        else:
            with self.proc.stdout as output:
                ack = re.fullmatch(rb"RUNSKI_CLEAN_([0-9]{1,3})\n?", output.read(128))
            clean = code == 0 and ack and int(ack[1]) <= 255
            if clean:
                code = int(ack[1])
        self.proc = None
        if not clean:
            raise RuntimeError(f"{self.name}: unconfirmed VM cleanup. Inspect {self.lease}")
        if self.standby_stat:
            self.verify_standby()
            self.lease.unlink()
            print(f"{self.name}: unregistered standby exited {code}", flush=True)
            return code
        if once:
            self.lease.unlink()
        else:
            # Keep the reservation across outages and coordinator restarts.
            self.retired = self.lease.rename(self.lease.with_suffix(".retired"))
        print(f"{self.name}: supervisor exited {code}", flush=True)
        return code


def stop_local(slots, once):
    # Linux uses a shell with foreground helpers. Signal its whole session's
    # process group so the shell can run its cleanup trap without waiting on
    # provisioning. Give all supervisors the same window to remove their VMs.
    active = [s for s in slots if s.proc]
    for s in active:
        if s.proc.poll() is None:
            try:
                os.killpg(s.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    # launchd kills a service 60 seconds after it asked it to stop.
    deadline = time.monotonic() + 40
    for s in active:
        try:
            code = s.proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(s.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = s.proc.wait()
        try:
            s.finish(code, once)
        except (OSError, RuntimeError, ValueError):
            print(f"{s.name}: verify teardown before clearing {s.lease}", file=sys.stderr)


def wait_for_refresh(stop, seconds, watch=()):
    """Wake on a local supervisor exit without polling GitHub more often while it runs."""
    children = [slot.proc for slot in watch if slot.proc]
    if not children:
        stop.wait(seconds)
        return
    deadline = time.monotonic() + seconds
    while not stop.is_set():
        if any(child.poll() is not None for child in children):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0 or stop.wait(min(0.25, remaining)):
            return


def run(cfg, root, once, stop, prior=frozenset()):
    prefix = cfg["pool"] + "."
    prewarm = cfg.get("prewarm_macos", False)
    if prewarm:
        check_prewarm(cfg, once)
    require(not any(root.glob(prefix + "*.standby")), f"inspect unfinished standby under {root}")
    standby = None
    standby_failed = False
    slots = [Slot(h) for i in range(max(h["slots"] for h in cfg["hosts"]))
             for h in cfg["hosts"] if i < h["slots"]]
    # A supervisor can finish before receiving a job. Its VM is gone but
    # GitHub may retain the registration. Restore only exact, owned leases.
    for path in root.glob(prefix + "*.retired"):
        owner = path.read_text().split()
        require(len(owner) == 2 and owner[0] == cfg["repository"]
                and re.fullmatch(re.escape(prefix) + r"[0-9a-f]{20}", path.stem),
                f"inspect stale registration record {path}")
        slot = next((s for s in slots if not s.retired and s.host["alias"] == owner[1]), None)
        require(slot is not None, f"host or capacity changed; inspect {path}")
        slot.retired = path
    target = len(slots) if once else cfg["idle"]
    failed = False
    uncertain = None
    refresh = Refresh({} if once else cfg)
    warm = Path.home() / "Library/Caches/dev.runski/linux/warm" if cfg.get("warm") and cfg.get("local") else None
    renewed = 0
    try:
        while not stop.is_set():
            if standby:
                code = standby.proc.poll()
                if code is not None:
                    try:
                        standby.finish(code, False)
                    except (OSError, RuntimeError, ValueError):
                        # Never interrupt a real job just to reconcile a spare.
                        standby_failed = True
                        print(f"Verify standby cleanup before clearing {standby.lease}", file=sys.stderr)
                    standby = None
            for s in slots:
                code = s.proc.poll() if s.proc else None
                if code is None:
                    continue
                try:
                    code = s.finish(code, once)
                except RuntimeError as error:
                    if cfg.get("local") or len(cfg["hosts"]) == 1:
                        raise
                    # A broken SSH connection says nothing about the other
                    # Macs. Stop launching, keep the lease and let peers finish.
                    uncertain = error
                    print(str(error), file=sys.stderr, flush=True)
                    continue
                if code and not s.replaced:
                    failed = True
                    s.backoff()
                else:
                    s.failures = 0
            active = {s.name for s in slots if s.proc}
            if uncertain:
                if not active:
                    raise uncertain
                stop.wait(2)
                continue
            if not active and standby_failed:
                raise RuntimeError("Unconfirmed standby cleanup. Inspect the pool before restarting.")
            if once and all(s.name for s in slots):
                if not active:
                    return int(failed)
                stop.wait(2)
                continue
            try:
                records = None
                if cfg.get("retire_expired") or prior:
                    records = registrations(cfg["repository"], prefix)
                    runners = {name: row["busy"] for name, row in records.items()}
                else:
                    runners = inventory(cfg["repository"], prefix)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                if once:
                    raise
                print("Runner inventory unavailable. Pausing new starts.", file=sys.stderr)
                stop.wait(30)
                continue
            # Each guest's job triggers at most one preparation.
            owner = slots[0]
            row = records.get(owner.name, {}) if prewarm else {}
            prepare = (not standby and not standby_failed and owner.proc and not owner.spared
                       and row.get("busy") is True and row.get("status") == "online")
            for s in slots:
                s.reconcile(cfg, runners, records)
            refresh.poll(any(runners.values()))
            if warm:
                try:
                    if settle_warm(cfg, warm):
                        renewed = time.monotonic()
                except OSError:  # Never stop a pool over its cache.
                    print(f"Inspect the cache disk offers under {warm}", file=sys.stderr)
            retired = {s.retired.stem for s in slots if s.retired}
            if once and retired:
                raise RuntimeError("Not all slots are ready. Check the named registrations above.")
            unknown = set(runners) - active - retired
            if prior:
                unknown -= prior_offline(cfg, prior, records)
            if unknown:
                # GitHub may briefly list a completed runner. Never remove a registration by prefix.
                if once:
                    raise RuntimeError("Existing pool registrations. Check GitHub before starting.")
                print("Waiting for prior pool registrations to clear.", file=sys.stderr)
                stop.wait(30)
                continue
            if prepare and not stop.is_set() and owner.proc.poll() is None:
                owner.spared = True
                standby = Slot(owner.host)
                try:
                    standby.start(cfg, prefix, root, standby=True)
                except (OSError, RuntimeError, ValueError):
                    if standby.proc:
                        stop_local([standby], False)
                    standby_failed = any(root.glob(prefix + "*.standby"))
                    standby = None
                    print("Standby preparation unavailable. Leaving the active guest alone.", file=sys.stderr)
            # Booting children consume a slot and an idle reservation. Idle ones that are
            # due for replacement do not, so each leaves only after its replacement is
            # online, or when no slot is free, and never while this pool has a job.
            old = [s for s in slots if cfg.get("local") and cfg.get("retire_expired") and s.proc and not s.replaced
                   and s.name in runners and s.outdated(cfg, records[s.name], renewed)]
            current = [s.name for s in slots if s.proc and s not in old and not s.replaced]
            # Many virtual CPUs that boot beside a guest at full load can slow both down for minutes.
            wanted = cfg["spare"] if not once and any(runners.values()) else target
            needed = wanted - sum(not runners.get(name, False) for name in current)
            if (old and not any(runners.values()) and not any(s.replaced and s.proc for s in slots)
                    and (needed <= 0 or all(s.proc or s.retired for s in slots))
                    and all(records.get(name, {}).get("status") == "online" for name in current)):
                old[0].replace(cfg, records[old[0].name])
            for index, s in enumerate(slots):
                if stop.is_set() or needed <= 0:
                    break
                if s.proc or s.retired or s.ready > time.monotonic():
                    continue
                try:
                    if standby:
                        # The former active guest has confirmed cleanup, and
                        # this fresh inventory no longer lists its registration.
                        if not standby.promote(cfg, stop):
                            continue
                        slots[index], standby = standby, None
                    else:
                        s.start(cfg, prefix, root)
                except (OSError, subprocess.SubprocessError):
                    if once:
                        raise
                    s.backoff()
                    print("Provisioning unavailable. Backing off.", file=sys.stderr)
                    break
                needed -= 1
            # A finished guest can free its slot only through finish() and
            # fresh registration reconciliation at the top of the loop.
            # Keep the first provisioning interval even if a new supervisor
            # exits immediately, so repeated short launches cannot spin.
            watch = []
            interval = 2 if once else 15
            if not once and cfg.get("local") and cfg["platform"] == "macos":
                watch = [s for s in slots if s.name in active]
                if standby:
                    watch.append(standby)
            elif (not once and cfg.get("local") and len(active) == len(slots)
                  and set(runners) == active):
                # No room for another VM until a supervisor exits. Wake on
                # that local event. Never slow down reconciliation while a
                # runner is registering or being retired.
                watch = slots
                interval = 60
            wait_for_refresh(stop, interval, watch)
    finally:
        refresh.stop()
        if standby:
            slots.append(standby)
        if cfg.get("local"):
            stop_local(slots, once)
        for s in slots:
            if s.proc and s.proc.poll() is None:
                s.proc.terminate()
                try:
                    s.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    s.proc.kill()
                    s.proc.wait()
                print(f"{s.name}: verify teardown before clearing {s.lease}", file=sys.stderr)
            if s.proc:
                s.proc.stdout.close()
    return 130


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--ssh-config", type=Path, help="Absolute path to the operator's trusted SSH config")
    transport.add_argument("--local", action="store_true",
                           help="Run VM supervisors on this Mac. Requires a single host named localhost.")
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check", "once", "serve"):
        mode.add_argument("--" + name, action="store_true")
    parser.add_argument("--retire-expired", action="store_true",
                        help="In serve mode, replace idle local VMs well before their lifetime ends, and remove the "
                             "offline runners that finished VMs left behind")
    parser.add_argument("--prewarm-macos", action="store_true",
                        help="Prepare an unregistered standby for one local macOS slot during a busy job")
    parser.add_argument("--recover-after-reboot", action="store_true",
                        help="Resume local pools after a verified host reboot, or after this coordinator died, "
                             "without removing old runners")
    args = parser.parse_args()
    if args.recover_after_reboot and not (args.local and args.serve):
        parser.error("--recover-after-reboot requires --local --serve")
    if args.retire_expired and not args.serve:
        parser.error("--retire-expired requires --serve")
    cfg = config(json.loads(args.config.read_text()))
    if args.local:
        require(len(cfg["hosts"]) == 1 and cfg["hosts"][0]["alias"] == "localhost",
                "--local requires exactly one host with alias localhost")
        cfg["local"] = True
    require(args.local or "warm" not in cfg, "a warm cache disk requires --local")
    if args.recover_after_reboot:
        cfg["recover_after_reboot"] = True
    if args.retire_expired:
        cfg["retire_expired"] = True
    if args.prewarm_macos:
        check_prewarm(cfg, not args.serve)
        cfg["prewarm_macos"] = True
    if args.ssh_config is not None:
        require(args.ssh_config.is_absolute() and args.ssh_config.is_file(),
                "--ssh-config requires an absolute path to a file")
        cfg["ssh_config"] = args.ssh_config
    if args.check:
        for host in cfg["hosts"]:
            print(f"{host['alias']}: {host['slots']} {cfg['platform']} slots, {host['cpus']} CPUs and {host['memory']} GiB each")
        return 0
    os.umask(0o077)
    root = Path.home() / ".runski-fleet"
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    with locked(root, cfg["pool"], cfg) as prior:
        return run(cfg, root, args.once, stop, prior)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__)
