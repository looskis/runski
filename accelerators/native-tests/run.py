"""Run a complete Cargo workspace's native libtest binaries concurrently."""

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from itertools import count
from queue import PriorityQueue
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

# -I omits the action directory from the module search path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from planner import history_from_path, plan


def require(condition, message):
    if not condition:
        raise ValueError(message)


def feature_flags(args):
    """Never allow target selection, a test filter or arbitrary Cargo options."""
    require(isinstance(args, list) and all(isinstance(x, str) for x in args), "Expected Cargo arguments")
    it = iter(args)
    for option in it:
        if option in ("--no-default-features", "--all-features"):
            continue
        if option in ("--features", "-F"):
            features = next(it, None)
        elif option.startswith("--features="):
            features = option.split("=", 1)[1]
        else:
            raise ValueError("Only Cargo feature flags are supported")
        require(features is not None and not features.startswith("-") and "\x00" not in features,
                "Expected a feature list")
    return args


def check_harness(path):
    # Cargo emits profile.test=true even for harness=false. Never probe a
    # custom executable with --list: it may just run its own main function.
    source = path.read_text(encoding="utf8")
    try:
        import tomllib
    except ImportError:
        # System Python on older macOS images has no TOML library. Require
        # implicit harness defaults there, including for escaped TOML keys.
        require("harness" not in source and not re.search(r"\\[uU]", source),
                f"Use Python 3.11+ to verify explicit harness settings in {path}")
        return
    data = tomllib.loads(source)
    targets = [data.get("lib", {})]
    for kind in ("bin", "test", "example", "bench"):
        targets.extend(data.get(kind, []))
    require(all(target.get("harness", True) is True for target in targets),
            f"Custom test harness in {path}, use Cargo directly")


def identity(package, target):
    return "/".join([package["name"], "+".join(target["kind"]), target["name"]])


def dependency_gate(package, key, nodes, names):
    # required-features uses the manifest key. Cargo's resolved edge instead
    # names the dependency's library, which can differ from its package.
    matches = set()
    for dep in package["dependencies"]:
        alias = dep.get("rename")
        if (alias or dep["name"]) != key:
            continue
        for edge in nodes[package["id"]]["deps"]:
            if names[edge["pkg"]] != dep["name"]:
                continue
            if alias and edge["name"] != alias.replace("-", "_"):
                continue
            matches.add(edge["pkg"])
    require(len(matches) <= 1, f"Ambiguous required-features dependency {key} in {package['name']}")
    # An optional dependency may be absent from the current host's graph.
    return nodes[matches.pop()]["features"] if matches else ()


def enabled(target, package, nodes, names):
    # Cargo may emit no artifacts at all for a package whose only binary
    # is gated. Check its independently resolved features, not the build log.
    for feature in target.get("required-features", []):
        dep, sep, name = feature.partition("/")
        if sep:
            if name not in dependency_gate(package, dep, nodes, names):
                return False
        elif feature not in nodes[package["id"]]["features"]:
            return False
    return True


def discover(metadata, output, ready=None):
    packages = {p["id"]: p for p in metadata["packages"] if p["id"] in metadata["workspace_members"]}
    require(len(packages) == len(metadata["workspace_members"]), "Missing workspace package")
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    names = {p["id"]: p["name"] for p in metadata["packages"]}
    expected, required_bins = set(), {}
    for package in packages.values():
        check_harness(Path(package["manifest_path"]))
        for target in package["targets"]:
            if "custom-build" not in target["kind"] and enabled(target, package, nodes, names):
                expected.add(identity(package, target))
                if target["kind"] == ["bin"]:
                    required_bins.setdefault(package["id"], set()).add(target["name"])

    binaries, paths, linked = {}, set(), []
    finished = False
    pending = {}
    for line in output.splitlines() if isinstance(output, str) else output:
        data = json.loads(line)
        require(not finished, "Unexpected Cargo output after build-finished")
        if data["reason"] == "build-finished":
            require(data["success"] is True, "Cargo did not finish a test build")
            finished = True
        elif data["reason"] == "build-script-executed":
            linked.extend(data.get("linked_paths", []))
        elif data["reason"] == "compiler-artifact" and not data["profile"]["test"]:
            # Integration tests use CARGO_BIN_EXE_* at runtime. A cached
            # executable on disk is insufficient evidence of a current build.
            pkg_id = data["package_id"]
            if ready and data.get("executable") and data["target"]["kind"] == ["bin"] and pkg_id in required_bins:
                executable = Path(data["executable"]).resolve(strict=True)
                require(executable.is_file() and os.access(executable, os.X_OK),
                        f"Missing integration binary: {executable}")
                required_bins[pkg_id].discard(data["target"]["name"])
                if not required_bins[pkg_id]:
                    for name in pending.pop(pkg_id, []):
                        ready(name, binaries[name], tuple(linked))
        elif data["reason"] == "compiler-artifact" and data["profile"]["test"]:
            pkg = packages[data["package_id"]]
            name = identity(pkg, data["target"])
            require(data.get("executable"), f"Missing test executable for {name}")
            binary = Path(data["executable"]).resolve(strict=True)
            require(name not in binaries and binary not in paths, f"Duplicate test target {name}")
            require(os.access(binary, os.X_OK) and binary.is_file(), f"Not executable: {binary}")
            binaries[name] = (binary, pkg)
            paths.add(binary)
            if ready:
                require(name in expected, f"Unexpected Cargo test target {name}")
                if data["target"]["kind"] in (["test"], ["bench"]) and required_bins.get(pkg["id"]):
                    pending.setdefault(pkg["id"], []).append(name)
                else:
                    ready(name, binaries[name], tuple(linked))
    require(finished and binaries, "Cargo did not finish a test build")
    require(not pending, "Missing runtime executable for integration tests")
    missing = expected.difference(binaries)
    require(not missing, f"Missing Cargo test targets: {sorted(missing)}")
    return binaries, linked


def runtime_env(binary, package, linked, libdir, threads):
    env = os.environ.copy()
    manifest = Path(package["manifest_path"])
    env.update(CARGO_MANIFEST_DIR=str(manifest.parent), CARGO_MANIFEST_PATH=str(manifest),
               RUST_TEST_THREADS=str(threads))
    env.setdefault("CARGO_HOME", str(Path.home() / ".cargo"))
    env.setdefault("CARGO", shutil.which("cargo") or "cargo")
    for key in ("name", "version", "description", "homepage", "repository", "license",
                "license_file", "readme", "rust_version"):
        env["CARGO_PKG_" + key.upper()] = package.get(key) or ""
    env["CARGO_PKG_AUTHORS"] = ":".join(package.get("authors", []))
    version, _, pre = package["version"].split("+")[0].partition("-")
    for key, value in zip(("MAJOR", "MINOR", "PATCH", "PRE"), [*version.split("."), pre]):
        env["CARGO_PKG_VERSION_" + key] = value

    profile = binary.parent.parent
    search = []
    for item in linked:
        path = Path(re.sub(r"^(native|dependency|framework|all|crate)=", "", item)).resolve()
        if path.is_relative_to(profile):
            search.append(str(path))
    search += [str(profile), str(profile / "deps"), str(libdir), str(libdir.parents[2])]
    key = "DYLD_FALLBACK_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
    existing = env.get(key)
    if existing:
        search.append(existing)
    elif sys.platform == "darwin":
        search += [str(Path.home() / "lib"), "/usr/local/lib", "/usr/lib"]
    env[key] = os.pathsep.join(dict.fromkeys(search))
    return env


def listed(raw):
    lines = raw.strip().splitlines()
    require(lines, "Empty libtest listing")
    summary = re.fullmatch(r"(\d+) tests?, 0 benchmarks?", lines.pop())
    require(summary, "Expected libtest listing with no benchmarks")
    names = set()
    for line in lines:
        if not line:
            continue
        name, sep, kind = line.rpartition(": ")
        require(sep and kind == "test" and name and name.isprintable() and name not in names,
                f"Malformed or duplicate test entry: {line}")
        names.add(name)
    require(len(names) == int(summary[1]), "Incomplete libtest listing")
    return names


def checked(raw, selected, ignored, filtered=0):
    summary = re.findall(r"^test result: ok\. (\d+) passed; 0 failed; (\d+) ignored; "
                         r"0 measured; (\d+) filtered out; finished in .+$", raw, re.MULTILINE)
    require(summary == [(str(len(selected)), str(len(ignored)), str(filtered))],
            "Missing or inconsistent test summary")
    found = set()
    names = selected | ignored
    for line in raw.splitlines():
        case = re.fullmatch(r"test (.+?) \.\.\. (ok|ignored(?:, .*)?)", line)
        if not case:
            continue
        name = case[1]
        if name not in names:
            name = name.removesuffix(" - should panic")
        expected = selected if case[2] == "ok" else ignored
        require(name in expected and name not in found, f"Unexpected status or duplicate: {line}")
        found.add(name)
    require(found == names, "Missing libtest results")


class ReadyGroups:
    """Prioritize work waiting for a slot, without delaying ready binaries."""

    def __init__(self, pool, priority):
        self.pool = pool
        self.priority = priority
        self.pending = PriorityQueue()
        self.serial = count()

    def submit(self, fn, name, *args):
        future = Future()
        self.pending.put((self.priority(name), next(self.serial), future, fn, name, args))
        self.pool.submit(self._next)
        return future

    def _next(self):
        _, _, future, fn, name, args = self.pending.get_nowait()
        try:
            future.set_result(fn(name, *args))
        except BaseException as exc:
            future.set_exception(exc)


class Runner:
    def __init__(self, options):
        self.options = options
        self.active = set()
        self.history = history_from_path(getattr(options, "history", None))
        self.cancelled = 0

    def cancel(self, signum, _frame):
        self.cancelled = 128 + signum
        for proc in self.active.copy():
            self.stop(proc)

    @staticmethod
    def stop(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def invoke(self, args, *, cwd=None, env=None, log=None, stream=False):
        if self.cancelled:
            raise InterruptedError("Cancelled")
        with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if stream else None, start_new_session=True) as proc:
            self.active.add(proc)
            try:
                if self.cancelled:
                    self.stop(proc)
                if stream:
                    for line in proc.stdout:
                        print("[alongside] " + line.decode("utf8", errors="replace").rstrip(), flush=True)
                    proc.wait()
                    raw = ""
                else:
                    raw = proc.communicate()[0].decode("utf-8", errors="replace")
            finally:
                self.active.discard(proc)
            if log:
                print(f"[{log}]\n{raw}", flush=True)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, args)
            return raw

    def build_lines(self, args):
        """Read only Cargo's machine stream. Always reap Cargo on parse errors."""
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              start_new_session=True) as proc:
            self.active.add(proc)
            try:
                if self.cancelled:
                    raise InterruptedError("Cancelled")
                yield from proc.stdout
                if proc.wait():
                    raise subprocess.CalledProcessError(proc.returncode, args)
            finally:
                if proc.poll() is None:
                    self.stop(proc)
                self.active.discard(proc)

    def run_group(self, name, binary, env, cwd, group, total, suffix):
        selected, ignored = group
        command = [binary, "--color", "never", "--format", "pretty",
                   "--test-threads", str(self.options.test_threads)]
        if suffix:
            command += ["--exact", "--", *sorted(selected | ignored)]
        start = time.monotonic()
        result = self.invoke(command, cwd=cwd, env=env, log=name + suffix)
        checked(result, selected, ignored, total - len(selected) - len(ignored))
        return {"elapsed_s": round(time.monotonic() - start, 3), "selected": len(selected),
                "ignored": len(ignored), "started_s": round(start - self.started, 3)}

    def target(self, name, artifact, linked, pool):
        # Listing is serialized separately from the bounded execution pool.
        # A slow test must not hold a worker slot while awaiting its siblings.
        binary, pkg = artifact
        env = runtime_env(binary, pkg, linked, self.libdir, self.options.test_threads)
        cwd = str(Path(pkg["manifest_path"]).parent)
        print(f"[{name}] listing", flush=True)
        names = listed(self.invoke([binary, "--list", "--color", "never"], cwd=cwd, env=env))
        ignored = listed(self.invoke([binary, "--list", "--ignored", "--color", "never"], cwd=cwd, env=env))
        require(ignored <= names, "Ignore list outside target inventory")
        selected = names - ignored
        work = []
        if not self.options.inventory_only:
            key = name.rsplit("/", 1)[-1].replace("-", "_")
            count = self.options.shards if key in self.split or name in self.split else 1
            groups = plan(name, selected, ignored, shards=count, history=self.history)
            for expected, parts in ((selected, [x for x, _ in groups]), (ignored, [x for _, x in groups])):
                require(parts and set().union(*parts) == expected and sum(map(len, parts)) == len(expected),
                        f"Incomplete or duplicate shard plan for {name}")
            for i, group in enumerate(groups):
                suffix = f" {i+1}/{len(groups)}" if len(groups) > 1 else ""
                work.append(pool.submit(self.run_group, name, binary, env, cwd, group, len(names), suffix))
        return work, selected, ignored

    def collect(self, name, scheduled):
        info = {"id": name, "exit": 1}
        try:
            work, selected, ignored = scheduled.result()
            times = [f.result() for f in work]
            if times:
                start = min(t["started_s"] for t in times)
                end = max(t["started_s"] + t["elapsed_s"] for t in times)
                info.update(started_s=start, elapsed_s=round(end-start, 3), shards=times)
            info.update(exit=0, selected=len(selected), ignored=len(ignored),
                        passed=0 if self.options.inventory_only else len(selected))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            info["error"] = str(exc)
            print(f"[{name}] {exc}", file=sys.stderr, flush=True)
            selected, ignored = set(), set()
        info.setdefault("elapsed_s", 0)
        print(f"[{name}] exit={info['exit']} elapsed_s={info['elapsed_s']}", flush=True)
        return info, selected, ignored

    def alongside(self, path):
        start = time.monotonic()
        try:
            self.invoke([path], stream=True)
            status = 0
        except subprocess.CalledProcessError as exc:
            status = exc.returncode if exc.returncode > 0 else 128 - exc.returncode
        except OSError as exc:
            print(f"[alongside] {exc}", file=sys.stderr)
            status = 1
        elapsed = round(time.monotonic() - start, 3)
        print(f"[alongside] exit={status} elapsed_s={elapsed}", flush=True)
        return {"exit": status, "elapsed_s": elapsed}

    def execute(self):
        start = time.monotonic()
        path = self.options.alongside
        if path is not None:
            require(not self.options.inventory_only, "Inventory-only cannot run alongside checks")
            require(not path.is_absolute() and ".." not in path.parts, "Expected a workspace-relative script")
            path = path.resolve(strict=True)
            require(path.is_relative_to(Path.cwd()) and path.is_file() and os.access(path, os.X_OK),
                    "Expected an executable inside the workspace")
        # The executor joins the sibling even on compile, inventory or launch errors.
        with ThreadPoolExecutor(max_workers=1) as executor:
            side = executor.submit(self.alongside, path) if path is not None else None
            try:
                report = self.tests()
            except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as exc:
                print(f"native-tests: {exc}", file=sys.stderr)
                report = {"exit": 1, "error": str(exc)}
            report["tests_s"] = round(time.monotonic() - start, 3)
            if side:
                report["alongside"] = side.result()
                report["exit"] = report["exit"] or report["alongside"]["exit"]
        report["elapsed_s"] = round(time.monotonic() - start, 3)
        report["exit"] = self.cancelled or report["exit"]
        return report

    def tests(self):
        start = time.monotonic()
        args = self.options
        host, libdir = self.invoke(["rustc", "--print", "host-tuple", "--print", "target-libdir"]).splitlines()
        self.libdir = Path(libdir)
        metadata = json.loads(self.invoke(["cargo", "metadata", "--locked", "--format-version", "1",
                                          "--filter-platform", host, *args.cargo]))
        command = ["cargo", "test", "--locked", "--workspace", "--all-targets", "--no-run",
                   "--message-format", "json-render-diagnostics", *args.cargo]
        self.started = start
        self.split = {s if '/' in s else s.replace("-", "_") for s in args.split}
        hints = [hint.replace("-", "_") for hint in args.first]

        def priority(name):
            key = name.rsplit("/", 1)[-1].replace("-", "_")
            seconds = self.history.get("targets", {}).get(name, 0)
            return (hints.index(key) if key in hints else len(hints), -seconds, name)

        scheduled = {}
        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            pool = ReadyGroups(executor, priority)
            with ThreadPoolExecutor(max_workers=1) as listing:
                def enqueue(name, artifact, linked):
                    scheduled[name] = listing.submit(self.target, name, artifact, linked, pool)

                if args.overlap and not args.inventory_only:
                    with closing(self.build_lines(command)) as lines:
                        binaries, linked = discover(metadata, lines, enqueue)
                else:
                    binaries, linked = discover(metadata, self.invoke(command))
                build = round(time.monotonic() - start, 3)
                order = sorted(binaries, key=priority)
                for name in order:
                    if name not in scheduled:
                        enqueue(name, binaries[name], linked)
                print(f"Built {len(order)} test targets in {build}s. Concurrency: {args.jobs}.", flush=True)
            rows = [self.collect(name, scheduled[name]) for name in order]
        code = self.cancelled or int(any(row["exit"] for row, _, _ in rows))
        report = dict(exit=code, targets=[row for row, _, _ in rows], build_s=build,
                      inventory_only=args.inventory_only)
        if not code:
            passed = sorted(f"{row['id']}::{case}" for row, group, _ in rows for case in group)
            ignored = sorted(f"{row['id']}::{case}" for row, _, group in rows for case in group)
            require(passed and len(set(passed + ignored)) == len(passed + ignored), "No tests or duplicate IDs")
            signature = json.dumps([passed, ignored], separators=(",", ":")).encode()
            report["inventory"] = dict(selected=passed, ignored=ignored, passed=[] if args.inventory_only else passed,
                                       sha256=sha256(signature).hexdigest())
        return report


def limit(value):
    size = int(value)
    if not 1 <= size <= 256:
        raise argparse.ArgumentTypeError("expected an integer from 1 to 256")
    return size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=limit, default=4)
    parser.add_argument("--test-threads", type=limit, default=4)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--inventory-only", action="store_true")
    parser.add_argument("--alongside", type=Path)
    parser.add_argument("--first", action="append", default=[])
    parser.add_argument("--cargo-json")
    parser.add_argument("--history", type=Path)
    parser.add_argument("--split", action="append", default=[])
    parser.add_argument("--shards", type=limit, default=1)
    parser.add_argument("--overlap", action="store_true")
    parser.add_argument("cargo", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.cargo_json is not None:
        require(not args.cargo, "Specify Cargo arguments once")
        args.cargo = json.loads(args.cargo_json)
    elif args.cargo[:1] == ["--"]:
        args.cargo = args.cargo[1:]
    feature_flags(args.cargo)
    runner = Runner(args)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, runner.cancel)
    with args.report.open("x", encoding="utf8") as f:
        report = runner.execute()
        json.dump(report, f, sort_keys=True)
        f.write("\n")
    if "inventory" in report:
        inv = report["inventory"]
        print(f"Selected {len(inv['selected'])}, passed {len(inv['passed'])}, ignored {len(inv['ignored'])}, "
              f"inventory sha256={inv['sha256']}", flush=True)
    return runner.cancelled or report["exit"]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as error:
        sys.exit(f"native-tests: {error}")
