"""Build a single archive while preparing one disposable service per test slice."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time

# Isolated execution (-I) excludes the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import history
import staged

# Every database is disposable and answers only inside its slice.
SERVER = {"listen_addresses": "127.0.0.1", "fsync": "off", "synchronous_commit": "off", "full_page_writes": "off"}


def fields(obj, required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= obj.keys() <= set(required) | set(optional):
        raise ValueError(f"Expected fields {required}, optional {optional}")


def positive(value, limit):
    if type(value) is not int or not 1 <= value <= limit:
        raise ValueError(f"Expected integer in 1..{limit}")
    return value


def allocate(n, pool):
    """Match Runski's workerPool score, breaking equal scores in slice order."""
    fields(pool, ("budget", "min", "max"), ("weights",))
    budget, minimum, maximum = (positive(pool[k], 4096) for k in ("budget", "min", "max"))
    weights = pool.get("weights", [1] * n)
    if not isinstance(weights, list) or len(weights) != n:
        raise ValueError("Supply one weight per shard")
    for weight in weights:
        positive(weight, 2**31 - 1)
    if not n * minimum <= budget <= n * maximum:
        raise ValueError("Worker budget must fit the shard bounds")
    counts = [minimum] * n
    for _ in range(budget - n * minimum):
        best = None
        for i in range(n):
            if counts[i] < maximum and (best is None or weights[i] * counts[best] > weights[best] * counts[i]):
                best = i
        counts[best] += 1
    return counts


def validate(plan):
    fields(plan, ("build", "test", "testImage", "shards", "partitionEnv", "workers"),
           ("postgres", "guestTools", "nextestArchive", "prepare", "verify"))
    if "nextestArchive" in plan:
        name = plan["nextestArchive"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*[.]tar[.]zst", name):
            raise ValueError("Expected a nextest .tar.zst filename within the archive directory")
    if type(plan.get("guestTools", True)) is not bool:
        raise ValueError("guestTools must be a boolean")
    for key in ("build", "test", "prepare", "verify"):
        if key not in plan:
            continue
        command = plan[key]
        if not isinstance(command, str) or not command.strip() or "\x00" in command:
            raise ValueError(f"Expected Bash command in {key}")
    names, images = [plan["partitionEnv"]], [plan["testImage"]]
    if "postgres" in plan:
        pg = plan["postgres"]
        fields(pg, ("image", "user", "database", "urlEnv"), ("settings",))
        settings = pg.get("settings", {})
        if not isinstance(settings, dict):
            raise ValueError("postgres.settings must be an object")
        for name, value in settings.items():
            if (not re.fullmatch(r"[a-z][a-z0-9_.]{0,62}", name) or name in SERVER
                    or not isinstance(value, str) or not re.fullmatch(r"[\x20-\x7e]{1,200}", value)):
                raise ValueError(f"Invalid postgres.settings.{name}")
        for k in ("user", "database"):
            if not isinstance(pg[k], str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,62}", pg[k]):
                raise ValueError(f"Invalid postgres.{k}")
        names.append(pg["urlEnv"])
        images.append(pg["image"])
    for image in images:
        if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]+", image):
            raise ValueError("Expected Docker image reference")
    reserved = {"HOME", "PATH", "USER", "SHELL", "TMPDIR", "CARGO_HOME", "RUSTUP_HOME",
                "NEXTEST_TEST_THREADS", "RUNSKI_BUNDLE", "RUNSKI_PREPARED", "RUNSKI_PHASE",
                "BASH_ENV", "ENV", "LD_PRELOAD",
                "RUSTUP_TOOLCHAIN", "RUSTUP_AUTO_INSTALL", "CARGO_NET_OFFLINE"}
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) or name in reserved:
            raise ValueError("Expected distinct, uppercase custom environment variable names")
        reserved.add(name)
    return allocate(positive(plan["shards"], 64), plan["workers"])


class Runner:
    def __init__(self, plan, work, history_path=None, inventory=False):
        self.plan = plan
        self.work = work
        self.phase = None
        self.workspace_history = None
        self.started = time.monotonic()
        self.prefix = "runski-" + secrets.token_hex(8)
        self.active = set()
        self.copies = {}
        self.cancelled = 0
        self.cancel_event = threading.Event()
        self.history_path = history_path
        self.previous = history.load(history_path, plan["shards"]) if history_path else None
        self.samples = {}
        if history_path or inventory:
            n = plan["shards"]
            self.samples = {f"slice:{i}/{n}": history.Slice() for i in range(1, n + 1)}
        self.hints = 0
        self.membership = "historical" if self.previous else "unavailable"

    def elapsed(self):
        return round(time.monotonic() - self.started, 3)

    def cancel(self, signum, _frame):
        self.cancelled = 128 + signum
        self.cancel_event.set()
        for proc in self.active.copy():
            self.stop(proc)

    @staticmethod
    def stop(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def command(self, label, args, env=None, password="", quiet=False, cwd=None, on_line=None):
        if self.cancelled:
            return self.cancelled
        with subprocess.Popen(args, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, start_new_session=True) as proc:
            self.active.add(proc)
            try:
                if self.cancelled:
                    self.stop(proc)
                for raw in proc.stdout:
                    if not quiet:
                        line = raw.decode(errors="replace").rstrip("\r\n")
                        if password:
                            line = line.replace(password, "***")
                        if on_line:
                            on_line(line)
                        if label in self.samples:
                            self.samples[label].observe(line)
                        print(f"[{label}] {line}", flush=True)
                code = proc.wait()
                return 128 - code if code < 0 else code
            finally:
                self.active.discard(proc)

    def prepare(self, image):
        if not self.command("image", ["docker", "image", "inspect", image], quiet=True):
            return

        def observe(line):
            nonlocal throttled
            if re.search(r"\b(?:429 Too Many Requests\b|TOOMANYREQUESTS:|Data limit exceeded\b)", line, re.IGNORECASE):
                throttled = True

        # The registry may limit requests or data. A copy with the same digest is the
        # same image. Without one, give the registry a minute while compilation continues.
        library = re.fullmatch(r"public\.ecr\.aws/docker/library/([a-z0-9._-]+)(?::[^@]+)?(@sha256:[0-9a-f]{64})", image)
        copy = library and f"mirror.gcr.io/library/{library[1]}{library[2]}"
        for delay in (5, 15, 40, None):
            throttled = False
            if not self.command("image", ["docker", "pull", image], on_line=observe):
                return
            limited = throttled
            if copy and limited and not self.cancelled:
                print(f"[image] Registry limit for {image}. Pulling {copy} instead.", flush=True)
                if not self.command("image", ["docker", "pull", copy]):
                    self.copies[image] = copy
                    return
            if self.cancelled or not limited or delay is None:
                break
            wait = delay + secrets.randbelow(3)
            print(f"[image] Registry rate limited {image}. Retrying pull in {wait}s.", flush=True)
            if self.cancel_event.wait(wait):
                break
        raise RuntimeError(f"Failed to pull {image}")

    def prepare_inputs(self):
        """Populate a job-local seed from the same tracked files as the slices."""
        start = self.elapsed()
        source, home, output = (self.work / name for name in ("prepare-src", "prepare-home", "prepared"))
        try:
            for directory in (source, home, output):
                directory.mkdir(mode=0o700)
            # No job tokens, user configuration, or build variables in the preparation environment.
            env = dict(PATH=os.environ.get("PATH", os.defpath), HOME=str(home), TMPDIR=str(home),
                       RUNSKI_PREPARED=str(output))
            status = self.command("prepare", ["tar", "--no-same-owner", "-xf", str(self.work / "sources.tar")],
                                  env=env, cwd=source)
            if not status:
                status = self.command("prepare", ["bash", "-euo", "pipefail", "-c", self.plan["prepare"]],
                                      env=env, cwd=source)
            if not status and (output.is_symlink() or not output.is_dir() or not any(output.iterdir())):
                print("[prepare] Expected a nonempty output directory", file=sys.stderr)
                status = 1
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[prepare] {exc}", file=sys.stderr)
            status = 1
        if status and not self.cancelled:
            # The build may go on for minutes before the slices report this.
            print(f"[prepare] Failed with exit status {status}. No slice will run.", flush=True)
        return {"exit": status, "start_s": start, "end_s": self.elapsed()}

    def build(self):
        bundle = self.work / "bundle"
        bundle.mkdir()
        env = dict(os.environ, RUNSKI_BUNDLE=str(bundle))
        env.pop("RUNSKI_PREPARED", None)
        env.pop("RUNSKI_PHASE", None)
        if self.phase:
            env["RUNSKI_PHASE"] = self.phase
        status = self.command("build", ["bash", "-euo", "pipefail", "-c", self.plan["build"]], env=env)
        if status == 0 and not any(bundle.iterdir()):
            print("[build] No archive output", file=sys.stderr)
            status = 1
        if status == 0 and self.previous:
            selected = self.previous
            if "nextestArchive" in self.plan:
                selected, self.membership = history.remap(
                    bundle / self.plan["nextestArchive"], selected, self.workspace_history)
            if selected:
                pool = dict(self.plan["workers"], weights=history.weights(selected))
                self.counts = allocate(self.plan["shards"], pool)
                self.hints = history.prioritize(bundle, selected, self.counts)
            print(f"[build] Timing history: {self.membership}, {self.hints} priority hints", flush=True)
        return {"exit": status, "end_s": self.elapsed()}

    def verify(self, build):
        if build.result()["exit"]:
            return {"exit": 1, "skipped": "archive failed"}
        env = os.environ.copy()
        env.pop("RUNSKI_BUNDLE", None)
        env.pop("RUNSKI_PREPARED", None)
        env.pop("RUNSKI_PHASE", None)
        start = self.elapsed()
        try:
            status = self.command("verify", ["bash", "-euo", "pipefail", "-c", self.plan["verify"]],
                                  env=env)
            if not status and self.phase == "remaining":
                # Enumerate the default workspace while tests are running.
                # This list uses neither stage selectors nor partitions.
                status = self.command("inventory", [
                    "bash", "-euo", "pipefail", "-c",
                    'cargo nextest list --locked --workspace --profile ci --message-format json > "$1"',
                    "inventory", str(self.work / "all-tests.json")], env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[verify] {exc}", file=sys.stderr)
            status = 1
        return {"exit": status, "start_s": start, "end_s": self.elapsed()}

    @contextmanager
    def container(self, name):
        # Also remove partially started containers, anonymous volumes and cancelled jobs.
        try:
            yield
        finally:
            result = subprocess.run(["docker", "rm", "-fv", name], capture_output=True, timeout=30)
            if result.returncode and b"No such container" not in result.stderr:
                raise RuntimeError(f"Could not remove {name}")

    def postgres(self, name, pg, password):
        env = dict(os.environ, POSTGRES_PASSWORD=password, PGPASSWORD=password)
        args = ["docker", "run", "-d", "--name", name,
                "--tmpfs", "/var/lib/postgresql/data:rw,size=4g",
                "-e", "POSTGRES_PASSWORD", "-e", f"POSTGRES_USER={pg['user']}",
                "-e", f"POSTGRES_DB={pg['database']}", "-e", "PGDATA=/var/lib/postgresql/data",
                "-e", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
                self.copies.get(pg["image"], pg["image"])]
        for setting, value in {**pg.get("settings", {}), **SERVER}.items():
            args += ["-c", f"{setting}={value}"]
        if self.command(name, args, env, password):
            raise RuntimeError("Could not start PostgreSQL")
        # The entrypoint runs a temporary Unix-socket-only server during init.
        # Verify a real password-authenticated TCP query against the final server.
        ready = """set -eu
test "$(stat -f -c %T "$PGDATA")" = tmpfs
for i in $(seq 90); do
    if psql -X -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "SHOW fsync" 2>/dev/null |
       grep -qx off; then exit 0; fi
    sleep 1
done
exit 1"""
        if self.command(name, ["docker", "exec", "-e", "PGPASSWORD", name, "sh", "-c", ready],
                        env, password):
            raise RuntimeError("PostgreSQL readiness failed")
        return f"postgres://{pg['user']}:{password}@127.0.0.1:5432/{pg['database']}"

    def test_args(self, name, variables, service):
        uid, gid, root = os.getuid(), os.getgid(), Path.cwd()
        # Docker's --init lives under /sbin, which the guest /usr overlay
        # would hide on merged-/usr distributions.
        args = ["docker", "run", "--name", name, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--user", f"{uid}:{gid}",
                "--tmpfs", f"{root}:rw,exec,nosuid,nodev,size=8g,uid={uid},gid={gid},mode=0700",
                "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=2g,mode=1777", "--workdir", str(root)]
        if service:
            args += ["--network", f"container:{service}"]
        mounts = [(self.work / "sources.tar", "/runski/sources.tar"),
                  (self.work / "bundle", "/runski/bundle"), (self.work / "passwd", "/etc/passwd")]
        if "prepare" in self.plan:
            variables["RUNSKI_PREPARED"] = "/runski/prepared"
            mounts.append((self.work / "prepared", variables["RUNSKI_PREPARED"]))
        if self.plan.get("guestTools", True):
            # Match the Linux guest's linker, shared libraries and tools. Never
            # expose the runner installation, Docker socket or Cargo credentials.
            mounts += [(p, p) for p in ("/usr", "/etc/ssl/certs", "/etc/alternatives")]
            rustup = Path(os.getenv("RUSTUP_HOME", Path.home() / ".rustup"))
            cargo = Path(os.getenv("CARGO_HOME", Path.home() / ".cargo"))
            if rustup.is_dir():
                mounts.append((rustup, "/runski/rustup"))
                variables["RUSTUP_HOME"] = "/runski/rustup"
                variables["RUSTUP_AUTO_INSTALL"] = "0"
                if os.getenv("RUSTUP_TOOLCHAIN"):
                    variables["RUSTUP_TOOLCHAIN"] = os.environ["RUSTUP_TOOLCHAIN"]
            for source, dest in ((Path.home() / ".cargo/bin", "bin"),
                                 (cargo / "registry", "registry"), (cargo / "git", "git")):
                if source.is_dir():
                    mounts.append((source, "/runski/" + dest))
        for src, dest in mounts:
            args += ["--mount", f"type=bind,src={src},dst={dest},readonly"]
        for key in variables:
            args += ["-e", key]
        setup = """mkdir -p "$CARGO_HOME" "$npm_config_cache"
for cache in registry git; do
    if [[ -d /runski/$cache ]]; then ln -s "/runski/$cache" "$CARGO_HOME/$cache"; fi
done
export PATH="/runski/bin:/usr/local/go/bin:$PATH"
tar --no-same-owner -xf /runski/sources.tar
"""
        return args + ["--entrypoint", "/bin/bash",
                       self.copies.get(self.plan["testImage"], self.plan["testImage"]), "-euo", "pipefail",
                       "-c", setup + self.plan["test"]]

    def shard(self, index, threads, build, images, prepared):
        slice_id = f"slice:{index}/{self.plan['shards']}"
        row = dict(partition=slice_id, workers=threads, exit=1)
        prefix = f"{self.prefix}-{index}"
        pg = self.plan.get("postgres")
        password = secrets.token_hex(24)
        variables = {self.plan["partitionEnv"]: slice_id, "NEXTEST_TEST_THREADS": str(threads),
                     "HOME": "/tmp/home", "USER": "worker", "TMPDIR": "/tmp",
                     "npm_config_cache": "/tmp/npm", "RUNSKI_BUNDLE": "/runski/bundle",
                     "CARGO_HOME": "/tmp/home/.cargo", "CARGO_NET_OFFLINE": "true"}
        try:
            with self.container(prefix + "-db") if pg else nullcontext():
                if pg:
                    images[pg["image"]].result()
                    variables[pg["urlEnv"]] = self.postgres(prefix + "-db", pg, password)
                    row["service_ready_s"] = self.elapsed()
                images[self.plan["testImage"]].result()
                if build.result()["exit"]:
                    row["skipped"] = "archive failed"
                    return row
                if prepared and prepared.result()["exit"]:
                    row["skipped"] = "preparation failed"
                    return row
                # The archive build resolves history against the current inventory.
                threads = self.counts[index - 1]
                row["workers"] = threads
                variables["NEXTEST_TEST_THREADS"] = str(threads)
                print(f"[{slice_id}] starting with {threads} workers", flush=True)
                with self.container(prefix + "-test"):
                    row["test_start_s"] = self.elapsed()
                    args = self.test_args(prefix + "-test", variables, prefix + "-db" if pg else None)
                    row["exit"] = self.command(slice_id, args, dict(os.environ, **variables), password)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"[{slice_id}] {exc}", file=sys.stderr)
            row["exit"] = row["exit"] or 1
        finally:
            row["end_s"] = self.elapsed()
        return row

    def execute(self, counts=None, after_build=None, source=None, images=None):
        if counts is None:
            counts = validate(self.plan)
        self.counts = counts
        # Every stage sees the same checkout, even if a build generates files.
        if source is not None:
            os.link(source, self.work / "sources.tar")
        else:
            files = subprocess.check_output(["git", "ls-files", "--recurse-submodules", "-z"])
            if not files:
                raise ValueError("Expected a nonempty Git checkout")
            subprocess.run(["tar", "-cf", str(self.work / "sources.tar"), "--no-recursion",
                            "--null", "-T", "-"], input=files, check=True)
        (self.work / "passwd").write_text(
            f"root:x:0:0:root:/root:/bin/bash\nworker:x:{os.getuid()}:{os.getgid()}::/tmp/home:/bin/bash\n")
        requested = {self.plan["testImage"]}
        if "postgres" in self.plan:
            requested.add(self.plan["postgres"]["image"])
        prepare = "prepare" in self.plan
        with ThreadPoolExecutor(max_workers=len(counts) + len(requested) + 1 + int(prepare)) as pool:
            build = pool.submit(self.build)
            prepared = pool.submit(self.prepare_inputs) if prepare else None
            if images is None:
                images = {image: pool.submit(self.prepare, image) for image in requested}
            tasks = [pool.submit(self.shard, i, threads, build, images, prepared)
                     for i, threads in enumerate(counts, 1)]
            # Use the caller thread while every slice has its own worker.
            verify = self.verify(build) if "verify" in self.plan else None
            if after_build and not build.result()["exit"] and not self.cancelled:
                after_build(images)
            rows = [task.result() for task in tasks]
        status = self.cancelled or build.result()["exit"] or (prepared.result()["exit"] if prepared else 0)
        status = status or (verify["exit"] if verify else 0)
        status = status or next((r["exit"] for r in rows if r["exit"]), 0)
        report = {"exit": status, "build": build.result(), "shards": rows, "elapsed_s": self.elapsed()}
        if prepared:
            report["prepare"] = prepared.result()
        if verify is not None:
            report["verify"] = verify
        if self.samples:
            report["adaptive"] = {"restored": bool(self.previous), "priorities": self.hints,
                                  "membership": self.membership}
            if not status:
                try:
                    slices = [sample.finish() for sample in self.samples.values()]
                    report["inventory"] = history.inventory(slices, self.plan["shards"])
                    if self.history_path:
                        history.save(self.history_path, slices)
                except ValueError:
                    print("Incomplete or duplicate nextest inventory.", file=sys.stderr)
                    report["exit"] = 1
        return report


class Stages:
    """Start the remaining build as soon as the early bundle is immutable."""

    def __init__(self, plan, work, path):
        later = plan.copy()
        first = later.pop("early")
        fields(first, ("shards", "workers"))
        if "verify" not in later or "nextestArchive" not in later:
            raise ValueError("Staged plans require verify and nextestArchive")
        early = dict(later, **first)
        del early["verify"]
        self.counts = [validate(early), validate(later)]
        n = early["shards"]
        self.total = positive(n + later["shards"], 64)
        self.path = path
        self.expected = work / "remaining" / "all-tests.json"
        timings = history.load(path, self.total) if path else None
        self.runners = []
        for phase, part in (("early", early), ("remaining", later)):
            folder = work / phase
            folder.mkdir(mode=0o700)
            runner = Runner(part, folder, inventory=True)
            runner.phase = phase
            if timings:
                runner.workspace_history = timings
                runner.previous = timings[:n] if phase == "early" else timings[n:]
                runner.membership = "historical"
            self.runners.append(runner)

    def cancel(self, signum, frame):
        for runner in self.runners:
            runner.cancel(signum, frame)

    def execute(self):
        early, later = self.runners
        remaining = None

        def start_remaining(images):
            nonlocal remaining
            print("[remaining] Starting build while early tests run", flush=True)
            later.started = time.monotonic()
            # Both stages use the same images. Share pending pulls and
            # their retry budget, never the per-slice database containers.
            remaining = later.execute(self.counts[1], source=early.work / "sources.tar", images=images)

        first = early.execute(self.counts[0], start_remaining)
        status = first["exit"] or (remaining["exit"] if remaining else 1)
        report = {"exit": status, "early": first, "remaining": remaining}
        if not report["exit"]:
            try:
                expected = staged.inventory(self.expected)
                slices = [sample.finish() for runner in self.runners for sample in runner.samples.values()]
                # history.inventory rejects duplicates, including across stages.
                actual = history.inventory(slices, self.total)
                seen = {name for group in slices for name in group}
                if seen != expected:
                    raise ValueError(f"missing {len(expected - seen)}, unexpected {len(seen - expected)}")
                report["inventory"] = actual
                if self.path:
                    history.save(self.path, slices)
            except ValueError as exc:
                print(f"Workspace inventory failed: {exc}", file=sys.stderr)
                report["exit"] = 1
        report["elapsed_s"] = early.elapsed()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="new directory for report.json")
    parser.add_argument("--inventory", action="store_true", help="require complete nextest inventory")
    parser.add_argument("--history", type=Path, help="learn ci-profile priorities from this timing file")
    args = parser.parse_args()
    if args.history and (not args.history.is_absolute() or args.history.is_symlink()
                         or args.history.resolve().is_relative_to(Path.cwd())):
        raise ValueError("History must be an absolute non-symlink path outside the checkout")
    plan = json.loads(args.plan.read_text())
    if os.getuid() == 0:
        raise RuntimeError("Run as the unprivileged Linux job user")
    if args.output:
        args.output.mkdir(mode=0o700, parents=True)
    with tempfile.TemporaryDirectory(prefix="runski-shards-", dir=os.getenv("RUNNER_TEMP")) as tmp:
        work = Path(tmp).resolve()
        if isinstance(plan, dict) and "early" in plan:
            runner = Stages(plan, work, args.history)
        else:
            validate(plan)
            runner = Runner(plan, work, args.history, args.inventory)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, runner.cancel)
        report = runner.execute()
    if args.output:
        (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    return report["exit"]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"shards: {error}")
