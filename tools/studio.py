#!/usr/bin/env python3
"""Install, update and inspect one shared Studio from a single reviewed file.

Run this on the Studio from a Runski checkout, in Terminal or over SSH. Every
installation is a complete copy, so going back works like going forward. A
switch never interrupts a job. Each pool first gives up its idle registrations,
and GitHub refuses that for a worker that has a job.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
fleet = runpy.run_path(str(HERE / "fleet.py"))
HOME = Path.home()
STATE = HOME / ".runski-fleet"
SHARE = HOME / ".local/share/runski"
CACHE = HOME / "Library/Caches/dev.runski"
KEYS = HOME / ".runski-discovery"
AGENTS = HOME / "Library/LaunchAgents"
RELEASES = SHARE / "releases"
DOMAIN = f"gui/{os.getuid()}"
PREFIX = "dev.runski.local."
FIELDS = {"pools", "remote-pools", "turns", "seconds", "forecasts", "prewarm-macos"}
SCRIPTS = ("fleet.py", "shared-turn.py", "action-archives.py", "publish-forecast.py", "publish-capacity.py",
           "local-agents.py", "studio.py", "macos-worker.sh")
TART = ("https://github.com/cirruslabs/tart/releases/download/2.43.0/tart.tar.gz",
        "5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411")
TROUBLE = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
# A long job may still be running when a switch starts.
PATIENCE = 5400
READY = 600


class Stop(Exception):
    """A problem the operator can act on."""


def say(text):
    print(text, flush=True)


def output(*args, **options):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, **{"timeout": 60, **options}).stdout


def environment():
    return dict(HOME=str(HOME), USER=os.environ["USER"], LOGNAME=os.environ["USER"],
                PATH=f"{HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")


# --- The reviewed file -------------------------------------------------------

def load(path):
    """Validate the whole file before anything on this Mac changes."""
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or set(data) - FIELDS or not data.get("pools"):
        raise Stop(f"{path}: expected pools and optional " + ", ".join(sorted(FIELDS - {"pools"})))
    names, repos = set(), {}
    for pool in data["pools"]:
        checked = fleet["config"](json.loads(json.dumps(pool)))
        if [host["alias"] for host in checked["hosts"]] != ["localhost"]:
            raise Stop(f"{pool['pool']}: use exactly one host named localhost")
        if checked["pool"] in names or repos.setdefault(checked["repository"].lower(), checked["repository"]) != checked["repository"]:
            raise Stop(f"{pool['pool']}: repeated pool name or inconsistent repository spelling")
        names.add(checked["pool"])
    if data.get("prewarm-macos", next(iter(names))) not in names:
        raise Stop("prewarm-macos names an unknown local pool")
    # The SSH fleet runs on this coordinator under its own lifecycle. Include
    # its leases in discovery without giving local cleanup authority over them.
    local_labels = {label.lower() for pool in data["pools"] for label in pool.get("labels", [])}
    for pool in data.get("remote-pools", []):
        checked = fleet["config"](json.loads(json.dumps(pool)))
        name = checked["pool"]
        if name in names or checked["repository"] not in repos.values():
            raise Stop(f"{name}: use a distinct remote pool for a repository with a local pool")
        if "localhost" in fleet["discovery_hosts"](checked):
            raise Stop(f"{name}: remote pools need SSH aliases")
        if checked["labels"] != [name] or name in local_labels:
            raise Stop(f"{name}: give only this remote pool its own name as a routing label")
        names.add(name)
    for repo in repos.values():
        if sum(p["repository"] == repo for p in [*data["pools"], *data.get("remote-pools", [])]) > 32:
            raise Stop(f"{repo}: discovery supports at most 32 pools per repository")
    turns = runpy.run_path(str(HERE / "shared-turn.py"))["config"](data["turns"]) if "turns" in data else {}
    for repo in set(turns) - set(repos.values()):
        raise Stop(f"{repo} shares the Studio but has no pool")
    for pool in set(data.get("seconds", {})) - names:
        raise Stop(f"seconds names an unknown pool {pool}")
    return data


def repositories(data):
    return sorted({pool["repository"] for pool in data["pools"]})


def identify(data):
    """Name an installation by its configuration and the sources that produce it."""
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode())
    root = HERE.parent
    files = [root / "Package.swift", root / "Package.resolved", *(HERE / name for name in SCRIPTS),
             *sorted((root / "Sources").rglob("*.swift"))]
    for path in files:
        if path.exists():
            digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()[:12]


# --- One complete, unchanging installation ------------------------------------

def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def store(path, content):
    path.write_bytes(content if isinstance(content, bytes) else (json.dumps(content, indent=2) + "\n").encode())
    path.chmod(0o600)
    return path


def build(data):
    """Write programs, configuration and service definitions into a new folder."""
    name = identify(data)
    folder = RELEASES / name
    if (folder / "complete").exists():
        return folder
    say("Building Runski")
    done = subprocess.run(["/usr/bin/swift", "build", "-c", "release", "--product", "runski", "--package-path", str(HERE.parent)],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if done.returncode:
        raise Stop("Runski did not build:\n" + done.stdout[-3000:])
    if folder.exists():
        shutil.rmtree(folder)
    for part in (SHARE, RELEASES, folder, folder / "tools", folder / "pools", folder / "agents", STATE, STATE / "logs",
                 STATE / "shared-turn"):
        private(part)
    for script in SCRIPTS:
        shutil.copyfile(HERE / script, folder / "tools" / script)
        (folder / "tools" / script).chmod(0o700)
    shutil.copyfile(HERE.parent / ".build/release/runski", folder / "runski")
    (folder / "runski").chmod(0o700)
    store(folder / "studio.json", data)
    paths = [store(folder / "pools" / (pool["pool"] + ".json"), pool) for pool in data["pools"]]
    # Publishers scan this folder. Only paths in the local list get an agent.
    for pool in data.get("remote-pools", []):
        store(folder / "pools" / (pool["pool"] + ".json"), pool)
    seconds = store(folder / "seconds.json", data["seconds"]) if data.get("seconds") else None
    turns = store(folder / "turns.json", data["turns"]) if data.get("turns") else None
    forecasts = data.get("forecasts", False)
    agents = runpy.run_path(str(folder / "tools/local-agents.py"))["definitions"](
        paths, HOME, os.environ["USER"], retire=True, recover=True, forecast=forecasts,
        durations=seconds if forecasts else None, prewarm_macos=data.get("prewarm-macos"), shared_turns=turns, capacity=False,
        archives=True)
    for agent in agents:
        # Nothing outside this folder decides which version runs.
        agent["EnvironmentVariables"].update(RUNSKI_BIN=str(folder / "runski"),
                                             RUNSKI_MAC_WORKER=str(folder / "tools/macos-worker.sh"))
        store(folder / "agents" / (agent["Label"] + ".plist"), plistlib.dumps(agent))
    store(folder / "complete", dict(created=int(time.time()), commit=output(
        "/usr/bin/git", "-C", str(HERE.parent), "describe", "--always", "--dirty", "--tags").strip()))
    return folder


def prepare_macos(folder, cfg):
    """Install Tart and the pinned macOS image, then build this pool's own clean copy."""
    app, storage, marker = SHARE / "tart.app", private(SHARE / "tart"), SHARE / f"prepared-{cfg['pool']}.json"
    tart = app / "Contents/MacOS/tart"
    if not tart.exists():
        say("Installing Tart")
        with tempfile.TemporaryDirectory(dir=SHARE) as tmp:
            file = Path(tmp) / "tart.tar.gz"
            subprocess.run(["/usr/bin/curl", "--proto", "=https", "--proto-redir", "=https", "--retry", "3", "-fsSL",
                            TART[0], "-o", str(file)], check=True, timeout=900)
            if hashlib.sha256(file.read_bytes()).hexdigest() != TART[1]:
                raise Stop("The Tart download does not match its pinned digest")
            subprocess.run(["/usr/bin/tar", "-C", tmp, "-xzf", str(file)], check=True, timeout=300)
            subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(Path(tmp) / "tart.app")],
                           check=True, timeout=300)
            (Path(tmp) / "tart.app").rename(app)
    selected = json.loads(marker.read_text()) if marker.exists() else {}
    if selected.get("source") == cfg["image"] and (storage / "vms" / selected["base"]).is_dir():
        return
    say(f"{cfg['pool']}: downloading its macOS image. The first time can take an hour")
    subprocess.run([str(tart), "pull", cfg["image"]], stdin=subprocess.DEVNULL, check=True, env=dict(
        HOME=str(HOME), PATH="/usr/bin:/bin:/usr/sbin:/sbin", TART_HOME=str(storage), TART_NO_AUTO_PRUNE="1"))
    if cfg["profile"] != "rust":
        return  # Only Rust pools start from a prepared copy.
    say(f"{cfg['pool']}: preparing its macOS guest")
    done = subprocess.run([str(folder / "tools/macos-worker.sh"), "--prepare-image", cfg["pool"], cfg["image"]],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    receipt = re.search(r"^Verified (/.+\.json)$", done.stdout, re.M)
    if done.returncode or not receipt:
        raise Stop("The macOS guest could not be prepared:\n" + done.stdout[-3000:])
    store(marker, json.loads(Path(receipt[1]).read_text()))


def prepare(folder, data):
    """Build missing guest disks first, so new workers start in seconds after the switch."""
    if linux := sorted({pool["repository"] for pool in data["pools"] if pool.get("platform") != "macos"}):
        say("Downloading the actions that the workflows use")
        # Only a head start. The service repeats it, and a job can always download its own.
        subprocess.run([sys.executable, "-I", "-B", str(folder / "tools/action-archives.py"), *linux],
                       stdin=subprocess.DEVNULL, env=environment())
    for pool in data["pools"]:
        cfg = dict(fleet["config"](json.loads(json.dumps(pool))), local=True)
        if cfg["platform"] == "macos":
            prepare_macos(folder, cfg)
        if not cfg.get("prepared"):
            continue
        say(f"{cfg['pool']}: checking its {cfg['profile']} guest disk")
        name = f"{cfg['pool']}.{secrets.token_hex(10)}"
        args = fleet["command"](cfg, cfg["hosts"][0], name)
        result = subprocess.run([str(folder / "runski"), *args[1:], "--prepare-only"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=1800)
        if result.returncode:
            raise Stop("The guest disk could not be prepared:\n" + result.stdout[-3000:])


# --- Services ------------------------------------------------------------------

def launchctl(*args, check=True):
    # launchd can refuse a service for a moment after its predecessor stopped.
    for attempt in range(6):
        done = subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=240)
        if not check or not done.returncode:
            return done
        time.sleep(2)
    raise Stop(f"launchctl {' '.join(args)}: {done.stdout.strip()}")


def loaded(label):
    return launchctl("print", f"{DOMAIN}/{label}", check=False).returncode == 0


def installed():
    return {path.stem: path for path in sorted(AGENTS.glob(PREFIX + "*.plist"))}


def current():
    """The installation most services belong to, or none."""
    folders = [match[1] for path in installed().values()
               if (match := re.search(rf"{re.escape(str(RELEASES))}/([^/<]+)/", path.read_text()))]
    return RELEASES / max(set(folders), key=folders.count) if folders else None


def pool_of(path):
    """The pool that a service definition runs, from any earlier version."""
    args = plistlib.loads(path.read_bytes())["ProgramArguments"]
    index = next((i for i, arg in enumerate(args) if arg.endswith("/fleet.py")), None)
    return None if index is None else json.loads(Path(args[index + 1]).read_text())


def drain(cfg, deadline):
    """Wait for running jobs and starting guests, then give up every idle registration."""
    repo, name, told, patience = cfg["repository"], cfg["pool"], 0, time.monotonic() + 180
    while True:
        leases = {path.stem for path in STATE.glob(name + ".*.active")}
        rows = fleet["registrations"](repo, name + ".")
        busy = [row["name"] for row in rows.values() if row["busy"]]
        starting = leases - set(rows) if time.monotonic() < patience else ()
        if not busy and not starting:
            for row in rows.values():
                try:
                    fleet["api"](repo, f"/{row['id']}", "DELETE", None)
                except subprocess.CalledProcessError:
                    busy.append(row["name"])  # It just received a job, or it is already gone.
            if not busy:
                return
        if time.monotonic() > deadline:
            raise Stop(f"{name}: {len(busy)} jobs are still running. Nothing was interrupted.")
        if busy and time.monotonic() - told > 60:
            told = time.monotonic()
            say(f"{name}: waiting for {len(busy)} running jobs")
        time.sleep(5)


def switch(label, old, new, deadline):
    """Replace one service. Return after the old one confirmed its shutdown."""
    if old and loaded(label):
        cfg = pool_of(old)
        if cfg:
            drain(cfg, deadline)
        launchctl("bootout", f"{DOMAIN}/{label}", check=False)
        limit = time.monotonic() + 180
        while loaded(label):
            if time.monotonic() > limit:
                raise Stop(f"{label} did not stop")
            time.sleep(0.5)
        # A guest can outlive its coordinator for a moment.
        while cfg and (left := sorted(STATE.glob(cfg["pool"] + ".*.active"))):
            fleet["settle_leases"](STATE, cfg)
            if left[0].exists() and time.monotonic() > limit:
                raise Stop(f"{cfg['pool']}: check for a leftover VM, then remove {left[0]}")
            time.sleep(1)
    target = AGENTS / (label + ".plist")
    if not new:
        target.unlink(missing_ok=True)
        say(f"{label.removeprefix(PREFIX)}: removed")
        return
    store(target, new.read_bytes())
    launchctl("bootstrap", DOMAIN, str(target))
    say(f"{label.removeprefix(PREFIX)}: started")


def activate(folder):
    """Move every changed service to this installation. Untouched services keep running."""
    wanted = {path.stem: path for path in (folder / "agents").glob("*.plist")}
    have = installed()
    if have and not current():
        # First use on a Mac that was set up by hand. Keep a way back.
        backup = private(private(RELEASES) / time.strftime("before-%Y%m%d-%H%M%S"))
        private(backup / "agents")
        for label, path in have.items():
            store(backup / "agents" / path.name, path.read_bytes())
        store(backup / "complete", dict(created=int(time.time()), commit="earlier setup"))
        say(f"Saved the earlier services as {backup.name}")
    changed = [label for label in sorted({*wanted, *have}) if label not in wanted or label not in have
               or wanted[label].read_bytes() != have[label].read_bytes() or not loaded(label)]
    if not changed:
        say("Every service already runs this version")
        return
    deadline = time.monotonic() + PATIENCE
    pools = [label for label in changed if label.startswith(PREFIX + "pool.")]
    AGENTS.mkdir(exist_ok=True)
    file = STATE / "shared-turn/pause.json"
    earlier = file.read_bytes() if file.exists() else None
    try:
        if pools:
            pause(PATIENCE // 60, quiet=True)
        # The coordinator goes first. It understands the pause.
        for label in sorted(set(changed) - set(pools), key=lambda name: (not name.endswith("shared-turn"), name)):
            switch(label, have.get(label), wanted.get(label), deadline)
        problems = []

        def move(label):
            try:
                switch(label, have.get(label), wanted.get(label), deadline)
            except (Stop, *TROUBLE) as error:
                problems.append(f"{label}: {error or type(error).__name__}")
        with ThreadPoolExecutor(4) as workers:
            list(workers.map(move, pools))
        if problems:
            raise Stop("\n".join(problems))
    finally:
        # Keep a pause that the operator set before.
        store(file, earlier) if earlier else resume(quiet=True)


def verify(data):
    """Wait until every pool has its idle workers online."""
    missing, deadline = {}, time.monotonic() + READY
    while True:
        missing.clear()
        for repo in repositories(data):
            rows = fleet["runner_rows"](repo)
            for pool in (pool for pool in data["pools"] if pool["repository"] == repo):
                online = sum(row["status"] == "online" and row["name"].startswith(pool["pool"] + ".") for row in rows)
                if online < pool.get("idle", 1):
                    missing[pool["pool"]] = f"{online} of {pool.get('idle', 1)}"
        if not missing:
            say(f"All {len(data['pools'])} pools are online")
            return
        if time.monotonic() > deadline:
            raise Stop("Workers are missing: " + ", ".join(f"{k} ({v})" for k, v in sorted(missing.items())) +
                       f". See {STATE / 'logs'}. To go back, run studio.py restore.")
        time.sleep(5)


# --- Checks ----------------------------------------------------------------------

def inspect(data):
    """Return (problems, advice) for this Mac. Neither changes anything."""
    problems, advice = [], []
    if platform.system() != "Darwin" or platform.machine() != "arm64" or os.getuid() == 0:
        return ["Use the operator account on an Apple Silicon Mac"], []
    if launchctl("print", DOMAIN, check=False).returncode:
        problems.append("Sign in to this Mac's desktop first. Workers run in that session")
    cpus, memory = os.cpu_count(), int(output("/usr/sbin/sysctl", "-n", "hw.memsize") or 0) >> 30
    for pool in data["pools"]:
        host = pool["hosts"][0]
        if host.get("cpus", 4) > cpus or host.get("memory", 8) > memory:
            problems.append(f"{pool['pool']} needs {host.get('cpus', 4)} CPUs and {host.get('memory', 8)} GiB. "
                            f"This Mac has {cpus} and {memory}")
    if any(pool.get("rosetta") for pool in data["pools"]) and not Path("/Library/Apple/usr/libexec/oah/RosettaLinux/rosetta").exists():
        problems.append("Rosetta is missing. Run: softwareupdate --install-rosetta --agree-to-license")
    if not github_cli():
        problems.append("GitHub CLI is missing. Install it, for example with: brew install gh. Then run: gh auth login")
    free = shutil.disk_usage(HOME).free >> 30
    if free < 200:
        advice.append(f"Only {free} GiB are free. Guests and caches can need 200")
    power = output("/usr/bin/pmset", "-g")
    if not re.search(r"^\s*sleep\s+0\b", power, re.M):
        advice.append("The Mac can fall asleep. Run: sudo pmset -a sleep 0")
    if re.search(r"^\s*autorestart\s+0\b", power, re.M):
        advice.append("The Mac stays off after a power cut. Run: sudo pmset -a autorestart 1")
    if "FileVault is On" in output("/usr/bin/fdesetup", "status"):
        advice.append("FileVault is on. After a restart, runs use GitHub until someone signs in to this Mac")
    return problems, advice


def github_cli():
    """Services find gh in ~/.local/bin. Homebrew's folder is not on their path."""
    local = HOME / ".local/bin/gh"
    return str(local) if local.exists() else shutil.which("gh", path="/opt/homebrew/bin:/usr/local/bin")


def rivals(data):
    """Registrations of these pools that another Mac left behind or still serves."""
    result = []
    for repo in repositories(data):
        pools = "|".join(re.escape(pool["pool"]) for pool in data["pools"] if pool["repository"] == repo)
        for row in fleet["runner_rows"](repo):
            if re.fullmatch(rf"(?:{pools})\.[0-9a-f]{{20}}", row["name"]) and not any(STATE.glob(row["name"] + ".*")):
                result.append((repo, row))
    return result


def connect(folder, data, take_over):
    """Give every repository a routing environment and this Mac's signing key."""
    limit = time.monotonic() + 60
    while foreign := rivals(data):
        alive = sorted({row["name"].split(".")[0] for _, row in foreign if row["status"] == "online" or row["busy"]})
        # GitHub can list a finished worker of this Mac for a moment.
        if (take_over and not alive) or time.monotonic() > limit:
            break
        time.sleep(5)
    if foreign and alive:
        raise Stop("Another Mac still serves " + ", ".join(alive) + ". Run studio.py remove there first")
    if foreign and not take_over:
        raise Stop("Another Mac left offline workers behind. Add --take-over if this Mac replaces it")
    for repo, row in foreign:
        fleet["api"](repo, f"/{row['id']}", "DELETE", None)
    for repo in repositories(data):
        probe = subprocess.run([str(folder / "runski"), "discovery", "sign-forecast", "--repo", repo, "--timestamp",
                                str(int(time.time())), "--digest", "0" * 64], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if probe.returncode or take_over:
            for option in ([], ["--replace-existing"]) if take_over else ([],):
                result = subprocess.run([str(folder / "runski"), "discovery", "install", "--repo", repo, *option],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, timeout=120)
                if not result.returncode:
                    break
            if result.returncode:
                raise Stop(f"{repo}: {result.stdout.strip()[-300:]}\nAdd --take-over if this Mac replaces another Studio")
            say(f"{repo}: installed this Mac's signing key")
        path = f"repos/{repo}/environments/runski-routing"
        if subprocess.run(["gh", "api", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=30).returncode:
            subprocess.run(["gh", "api", "--method", "PUT", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=True)
            say(f"{repo}: created the runski-routing environment")


def differences(before, after):
    old = {pool["pool"]: pool for pool in (before or {}).get("pools", ())}
    new = {pool["pool"]: pool for pool in after["pools"]}
    for name in sorted({*old, *new}):
        if name not in new:
            yield f"- pool {name}"
        elif name not in old:
            yield f"+ pool {name}"
        elif old[name] != new[name]:
            fields = [k for k in sorted({*old[name], *new[name]}) if old[name].get(k) != new[name].get(k)]
            yield f"~ pool {name}: " + ", ".join(f"{k} {json.dumps(old[name].get(k))} -> {json.dumps(new[name].get(k))}" for k in fields)
    for field in sorted(FIELDS - {"pools"}):
        if (before or {}).get(field) != after.get(field):
            yield f"~ {field}"


# --- Commands --------------------------------------------------------------------

def check(args):
    data = load(args.file)
    problems, advice = inspect(data)
    folder, name = current(), identify(data)
    before = json.loads((folder / "studio.json").read_text()) if folder and (folder / "studio.json").exists() else None
    for line in differences(before, data):
        say(line)
    if folder and folder.name == name:
        say(f"Installed: {name}, up to date")
    else:
        say(f"Installed: {folder.name if folder else 'nothing from this tool'}. This file and checkout give {name}")
    for text in problems:
        say("PROBLEM  " + text)
    for text in advice:
        say("advice   " + text)
    return 1 if problems else 0


def install(args):
    data = load(args.file)
    problems, advice = inspect(data)
    for text in advice:
        say("advice   " + text)
    if problems:
        raise Stop("\n".join(problems))
    folder = build(data)
    connect(folder, data, args.take_over)
    prepare(folder, data)
    activate(folder)
    verify(data)
    say(f"Installed {folder.name}")


def restore(args):
    known = sorted((path.parent for path in RELEASES.glob("*/complete")), key=lambda p: (p / "complete").stat().st_mtime)
    if not args.release:
        for folder in known:
            meta = json.loads((folder / "complete").read_text())
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["created"]))
            say(f"{'*' if folder == current() else ' '} {folder.name:24} {when}  {meta['commit']}")
        return
    folder = RELEASES / args.release
    if folder not in known:
        raise Stop(f"Unknown installation {args.release}")
    activate(folder)
    if (folder / "studio.json").exists():
        verify(json.loads((folder / "studio.json").read_text()))
    say(f"Restored {folder.name}")


def remove(args):
    have, deadline = installed(), time.monotonic() + PATIENCE
    pause(PATIENCE // 60, quiet=True)
    # Pools first, so no run gets a turn on workers that are about to leave.
    for label in sorted(have, key=lambda name: (not name.startswith(PREFIX + "pool."), name)):
        switch(label, have[label], None, deadline)
    resume(quiet=True)
    if not args.erase:
        say("Stopped. Keys, caches and earlier versions are still on this Mac. Use --erase before giving it away")
        return
    if any(STATE.glob("*.active")) or any(STATE.glob("*.standby")):
        raise Stop(f"Check for leftover VMs first. See {STATE}")
    for path in (KEYS, CACHE, STATE, SHARE):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
            say(f"Deleted {path}")
    say("Sign out of GitHub CLI with: gh auth logout")


def pause(minutes, quiet=False):
    folder = private(STATE / "shared-turn")
    fresh = store(folder / "pause.new", dict(until=int(time.time()) + minutes * 60))
    fresh.rename(folder / "pause.json")
    if not quiet:
        say(f"New runs wait or use GitHub for {minutes} minutes. The current run finishes normally")


def resume(quiet=False):
    (STATE / "shared-turn/pause.json").unlink(missing_ok=True)
    if not quiet:
        say("The Studio accepts new runs")


def status(args):
    """Read only local records, so this also works over SSH."""
    folder, now = current(), int(time.time())
    say(f"Version  {folder.name if folder else 'set up by hand'}")
    stopped = [label.removeprefix(PREFIX) for label in installed() if "state = running" not in
               launchctl("print", f"{DOMAIN}/{label}", check=False).stdout]
    say(f"Services {len(installed())}, " + ("all running" if not stopped else "NOT RUNNING: " + ", ".join(stopped)))
    try:
        queue = json.loads((STATE / "shared-turn/status.json").read_text())
        age = now - queue["ts"]
        runs = [f"{run['repo']} run {run['run']} for {now - run['granted']}s" for run in queue.get("owners", ())]
        say("Queue    " + ("" if age < 150 else f"STALE for {age}s, ") + ("paused, " if queue.get("paused") else "") +
            f"{', '.join(runs) or 'free'}, {len(queue['queue'])} waiting")
        lines = (STATE / "shared-turn/turns.jsonl").read_text().splitlines()[-5:]
        for turn in map(json.loads, lines):
            say(f"         {time.strftime('%H:%M', time.localtime(turn['granted']))} {turn['repo']} waited "
                f"{turn['granted'] - turn['created']}s, used {turn['released'] - turn['granted']}s, {turn['workers']} workers")
    except FileNotFoundError:
        pass
    for path in installed().values():
        if cfg := pool_of(path):
            active = len(list(STATE.glob(cfg["pool"] + ".*.active")))
            say(f"Pool     {cfg['pool']:20} {active} of {cfg['hosts'][0]['slots']} VMs, {cfg.get('idle', 1)} kept idle")
    warm = CACHE / "linux/warm"
    for disk in sorted(warm.glob("*.raw")):
        info = disk.stat()
        say(f"Cache    {disk.stem:20} {info.st_blocks * 512 >> 30} GiB, {(now - int(info.st_mtime)) // 3600} hours old")
    say(f"Disk     {shutil.disk_usage(HOME).free >> 30} GiB free")


def relay():
    """Repeat this command in the desktop session. Only there can GitHub CLI open the login Keychain."""
    label, folder = "dev.runski.once." + secrets.token_hex(4), Path(tempfile.mkdtemp())
    log, code = folder / "log", folder / "code"
    job = dict(Label=label, RunAtLoad=True, StandardOutPath=str(log), StandardErrorPath=str(log), WorkingDirectory=os.getcwd(),
               EnvironmentVariables=dict(environment(), RUNSKI_DESKTOP="1"),
               ProgramArguments=["/bin/bash", "-c", '"$@"; echo $? > "$0"', str(code), "/usr/bin/python3", "-I", "-B", "-u",
                                 str(Path(__file__).resolve()), *sys.argv[1:]])
    path = store(folder / "job.plist", plistlib.dumps(job))
    launchctl("bootstrap", DOMAIN, str(path))
    # A lost SSH connection leaves the command running. It never stops halfway.
    shown, result = 0, ""
    while not result:
        result = code.read_text().strip() if code.exists() else ""
        text = log.read_bytes() if log.exists() else b""
        sys.stdout.buffer.write(text[shown:])
        sys.stdout.buffer.flush()
        shown = len(text)
        if not result:
            time.sleep(0.3)
    launchctl("bootout", f"{DOMAIN}/{label}", check=False)
    shutil.rmtree(folder)
    return int(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("check", help="compare a file with this Mac and change nothing")
    sub.add_argument("file", type=Path)
    sub = commands.add_parser("install", help="install or update")
    sub.add_argument("file", type=Path)
    sub.add_argument("--take-over", action="store_true", help="this Mac replaces another Studio")
    commands.add_parser("status", help="show services, queue, pools and caches")
    sub = commands.add_parser("pause", help="hold new runs, for example before using the Mac yourself")
    sub.add_argument("minutes", type=int, nargs="?", default=60, choices=range(1, 1441), metavar="minutes")
    commands.add_parser("resume", help="end a pause")
    sub = commands.add_parser("restore", help="list earlier installations or go back to one")
    sub.add_argument("release", nargs="?")
    sub = commands.add_parser("remove", help="finish running jobs, then stop everything")
    sub.add_argument("--erase", action="store_true", help="also delete keys, caches, state and versions")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command in ("install", "remove") or getattr(args, "release", None):
        if "SSH_CONNECTION" in os.environ and "RUNSKI_DESKTOP" not in os.environ:
            return relay()
        os.environ.update(environment())
        local, found = HOME / ".local/bin/gh", github_cli()
        if found and not local.exists():
            local.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            local.symlink_to(found)
        if not found or subprocess.run(["gh", "api", "user"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=30).returncode:
            raise Stop("GitHub CLI is missing or not signed in. Install it and run gh auth login in this Mac's Terminal")
    actions = dict(check=check, install=install, status=status, restore=restore, remove=remove,
                   pause=lambda a: pause(a.minutes), resume=lambda a: resume())
    return actions[args.command](args) or 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as stop:
        sys.exit(str(stop))
    except TROUBLE as error:
        sys.exit(f"Stopped ({type(error).__name__}): {error}" if isinstance(error, (ValueError, OSError)) else f"Stopped ({type(error).__name__})")
