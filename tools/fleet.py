#!/usr/bin/env python3
"""Coordinate a bounded pool of one-job Runski Linux VMs from one operator Mac."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

ALIAS = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"
RESERVED = {"self-hosted", "linux", "macos", "windows", "arm64", "arm", "x86",
            "x64", "runski-macos-arm64", "runski-linux", "runski-linux-arm64", "runski-rust"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def number(value, low, high):
    require(type(value) is int and low <= value <= high, f"expected an integer in {low}..{high}")


def config(data):
    fields = {"repository", "pool", "hosts", "idle", "profile", "labels", "lifetime"}
    require(isinstance(data, dict) and set(data) <= fields, "unknown fleet setting")
    repo = data["repository"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo)
            and repo.split("/")[1] not in {".", ".."}, "expected a GitHub owner/repo")
    require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", data["pool"]), "invalid pool name")
    require(data.setdefault("profile", "rust") in ("base", "rust"), "invalid profile")
    number(data.setdefault("lifetime", 120), 10, 1440)
    labels = data.setdefault("labels", [])
    require(isinstance(labels, list) and all(re.fullmatch(ALIAS, s) and s.lower() not in RESERVED
                                            for s in labels), "invalid or reserved extra label")
    require(isinstance(data["hosts"], list) and data["hosts"], "expected an SSH host allowlist")
    seen = set()
    for h in data["hosts"]:
        require(isinstance(h, dict) and set(h) <= {"alias", "slots", "cpus", "memory"}, "invalid host")
        alias = h["alias"]
        require(re.fullmatch(ALIAS, alias) and alias.lower() not in seen, "invalid or repeated SSH alias")
        seen.add(alias.lower())
        number(h["slots"], 1, 64)
        number(h.setdefault("cpus", 4), 2, 128)
        number(h.setdefault("memory", 8), 4, 1024)
    number(data.setdefault("idle", 1), 1, sum(h["slots"] for h in data["hosts"]))
    return data


@contextmanager
def locked(root, pool):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not root.is_symlink() and root.stat().st_uid == os.getuid()
            and not root.stat().st_mode & 0o077, "use a private fleet state directory")
    with (root / (pool + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("pool is already running on this coordinator") from None
        require(not any(root.glob(pool + ".*.active")), f"inspect unfinished reservations under {root}")
        yield


def api(repo, path, method, query):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", method,
                             "repos/" + repo + "/actions/runners" + path, "--jq", query,
                             *(["--paginate"] if method == "GET" else [])],
                            timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True)
    return result.stdout.strip()


def inventory(repo, prefix):
    rows = api(repo, "?per_page=100", "GET", '.runners[] | [.name, .busy] | @tsv')
    return {name: busy == "true" for line in rows.decode().splitlines()
            for name, busy in [line.split("\t")] if name.startswith(prefix)}


def command(cfg, host, name):
    args = ["linux", "--url", "https://github.com/" + cfg["repository"], "--name", name,
            "--cpus", str(host["cpus"]), "--memory", str(host["memory"]),
            "--profile", cfg["profile"], "--lifetime", str(cfg["lifetime"])]
    if cfg["labels"]:
        args += ["--labels", ",".join(cfg["labels"])]
    # Never relay guest output. Require the supervisor's final cleanup marker.
    check = ('last=$("$HOME/.local/bin/runski" ' + shlex.join(args) +
             ' | /usr/bin/tail -n 1); rc=$?; [[ "$last" == RUNSKI_LINUX_CLEAN=1 ]] || exit 125; '
             'echo "RUNSKI_CLEAN_$rc"')
    return ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oForwardAgent=no",
            "-oClearAllForwardings=yes", "-oConnectTimeout=12", "-oServerAliveInterval=15",
            "-oServerAliveCountMax=3", "-oControlMaster=no", "-oControlPath=none",
            *(["-F", str(cfg["ssh_config"])] if cfg.get("ssh_config") else []),
            "--", host["alias"],
            "/bin/bash -o pipefail -c " + shlex.quote(check)]


@dataclass
class Slot:
    host: dict
    proc: object = None
    name: str = ""
    ready: float = 0
    failures: int = 0
    retired: Path = None
    notified: bool = False

    def reconcile(self, runners):
        if not self.retired:
            return
        name = self.retired.stem
        if name not in runners:
            self.retired.unlink()
            self.retired = None
            self.notified = False
        elif not self.notified:
            print(f"{self.host['alias']}: slot paused for {name} after VM teardown. "
                  "If the registration persists, verify it is offline and remove only that exact "
                  "runner in GitHub Actions settings. This slot resumes when it disappears.",
                  file=sys.stderr)
            self.notified = True

    def backoff(self):
        self.failures = min(6, self.failures + 1)
        self.ready = time.monotonic() + min(300, 10 * 2 ** (self.failures - 1))

    def start(self, cfg, prefix, root):
        token = api(cfg["repository"], "/registration-token", "POST", ".token")
        require(token and token != b"null" and not re.search(rb"\s", token), "registration token unavailable")
        self.name = prefix + secrets.token_hex(10)
        self.lease = root / (self.name + ".active")
        # Write before spawning. On a crash a subsequent invocation must stop for reconciliation.
        with self.lease.open("x") as f:
            f.write(cfg["repository"] + " " + self.host["alias"] + "\n")
        clean_env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")
                     if k in os.environ}
        try:
            self.proc = subprocess.Popen(command(cfg, self.host, self.name), env=clean_env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            self.lease.unlink()
            raise
        try:
            with self.proc.stdin as stream:
                stream.write(token + b"\n")
        except BrokenPipeError:
            pass  # Inspect SSH's exit on the next pass.
        print(f"{self.host['alias']}: started {self.name}", flush=True)


def run(cfg, root, once, stop):
    prefix = cfg["pool"] + "."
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
    try:
        while not stop.is_set():
            for s in slots:
                code = s.proc.poll() if s.proc else None
                if code is None:
                    continue
                with s.proc.stdout as output:
                    ack = re.fullmatch(rb"RUNSKI_CLEAN_([0-9]{1,3})", output.read(128).strip())
                s.proc = None
                if code or not ack:
                    raise RuntimeError(f"{s.name}: unconfirmed SSH or VM cleanup. Inspect {s.lease}")
                code = int(ack[1])
                if once:
                    s.lease.unlink()
                else:
                    # Keep the reservation across outages and coordinator restarts.
                    s.retired = s.lease.rename(s.lease.with_suffix(".retired"))
                print(f"{s.name}: supervisor exited {code}", flush=True)
                if code:
                    failed = True
                    s.backoff()
                else:
                    s.failures = 0
            active = {s.name for s in slots if s.proc}
            if once and all(s.name for s in slots):
                if not active:
                    return int(failed)
                stop.wait(2)
                continue
            try:
                runners = inventory(cfg["repository"], prefix)
            except (OSError, subprocess.SubprocessError):
                if once:
                    raise
                print("Runner inventory unavailable. Pausing new starts.", file=sys.stderr)
                stop.wait(30)
                continue
            for s in slots:
                s.reconcile(runners)
            retired = {s.retired.stem for s in slots if s.retired}
            if once and retired:
                raise RuntimeError("Not all slots are ready. Check the named registrations above.")
            unknown = set(runners) - active - retired
            if unknown:
                # GitHub may briefly list a completed runner. Never remove a registration by prefix.
                if once:
                    raise RuntimeError("Existing pool registrations. Check GitHub before starting.")
                print("Waiting for prior pool registrations to clear.", file=sys.stderr)
                stop.wait(30)
                continue
            # Booting or offline SSH children consume a slot and an idle reservation.
            needed = target - sum(not runners.get(name, False) for name in active)
            for s in slots:
                if stop.is_set() or needed <= 0:
                    break
                if s.proc or s.retired or s.ready > time.monotonic():
                    continue
                try:
                    s.start(cfg, prefix, root)
                except (OSError, subprocess.SubprocessError):
                    if once:
                        raise
                    s.backoff()
                    print("Provisioning unavailable. Backing off.", file=sys.stderr)
                    break
                needed -= 1
            stop.wait(2 if once else 15)
    finally:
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
    parser.add_argument("--ssh-config", type=Path, help="Absolute path to the operator's trusted SSH config")
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check", "once", "serve"):
        mode.add_argument("--" + name, action="store_true")
    args = parser.parse_args()
    cfg = config(json.loads(args.config.read_text()))
    if args.ssh_config is not None:
        require(args.ssh_config.is_absolute() and args.ssh_config.is_file(),
                "--ssh-config requires an absolute path to a file")
        cfg["ssh_config"] = args.ssh_config
    if args.check:
        for host in cfg["hosts"]:
            print(f"{host['alias']}: {host['slots']} slots, {host['cpus']} CPUs and {host['memory']} GiB each")
        return 0
    os.umask(0o077)
    root = Path.home() / ".runski-fleet"
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with locked(root, cfg["pool"]):
        return run(cfg, root, args.once, stop)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__)
