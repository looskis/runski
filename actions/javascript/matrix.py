"""Plan real CI jobs, or execute one deterministic slot *inside* a disposable runner."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from planner import Unit, buckets, turbo_units

PACKAGES = {
    "pnpm",
    "webpack",
    "rspack",
    "vite",
    "rolldown",
    "esbuild",
    "metro",
    "expo",
    "next",
    "turbopack",
}
TESTS = {"jest", "vitest", "playwright"}
TOOLS = PACKAGES | TESTS | {"turbo", "nx", "typescript", "bazel"}


def key(value, kind):
    pattern = {
        "typescript": r"[\w.-]+(?:/[\w.-]+)*",
        "bazel": r"//[\w./-]*:[\w.-]+",
    }.get(kind, r"(?:@[\w.-]+/)?[\w][\w.-]*")
    if (
        not re.fullmatch(pattern, value, flags=re.ASCII)
        or value.startswith("-")
        or ".." in value.split("/")
        or (
            kind == "bazel"
            and ("..." in value or value.endswith((":all", ":all-targets")))
        )
    ):
        raise ValueError(f"invalid {kind} target")
    return value


def graph(kind, data, estimates):
    if kind == "turbo":
        tasks = turbo_units(data, estimates)
        for task in tasks:
            package, action = task.key.split("#")
            key(package, kind)
            if action != "build":
                raise ValueError("expected a build-only task graph")
        return tasks
    if kind == "nx":
        raw = data.get("taskGraph", data)
        dependencies = raw["dependencies"]
        if any(raw.get("continuousDependencies", {}).values()):
            raise ValueError("continuous targets require separate supervision")
        if set(raw["tasks"]) != set(dependencies):
            raise ValueError("incomplete Nx graph")
        result = []
        for task_id, task in raw["tasks"].items():
            target = task["target"]
            project = key(target["project"], kind)
            if (
                target["target"] != "build"
                or task_id != project + ":build"
                or target.get("configuration")
            ):
                raise ValueError("expected unconfigured build targets")
            result.append(
                Unit(task_id, tuple(dependencies[task_id]), estimates.get(task_id, 1))
            )
        return result
    return [
        Unit(key(task["id"], kind), tuple(task["needs"]), estimates.get(task["id"], 1))
        for task in data["targets"]
    ]


def argv(kind, tasks):
    if kind == "turbo":
        return [
            "turbo",
            "run",
            "build",
            "--concurrency=8",
            *("--filter=" + t.split("#")[0] for t in tasks),
        ]
    if kind == "nx":
        projects = [t.removesuffix(":build") for t in tasks]
        return [
            "nx",
            "run-many",
            "--target=build",
            "--parallel=8",
            "--projects=" + ",".join(projects),
        ]
    if kind == "typescript":
        return ["tsc", "-b", *tasks]
    if kind == "bazel":
        return ["bazel", "build", "--jobs=8", *tasks]
    if kind in PACKAGES:
        width = {
            "next": 3,
            "turbopack": 4,
            "metro": 4,
            "expo": 3,
            "webpack": 8,
            "pnpm": 8,
        }.get(kind, 5)
        return [
            "pnpm",
            "--recursive",
            "--workspace-concurrency=" + str(width),
            "--fail-if-no-match",
            *("--filter=" + t for t in tasks),
            "run",
            "build",
        ]
    raise ValueError("unknown build tool")


def plan(kind, data, slots, estimates=None):
    """Commands are argv arrays. The CI matrix only needs the resulting slot numbers."""
    if kind not in TOOLS or type(slots) is not int or not 1 <= slots <= 64:
        raise ValueError("unsupported tool or slot count")
    if kind in TESTS:
        base = {
            "vitest": ["vitest", "run", "--maxWorkers=8"],
            "jest": ["jest", "--maxWorkers=8"],
            "playwright": ["playwright", "test", "--workers=8"],
        }[kind]
        return [
            {"slot": i, "argv": [*base, f"--shard={i + 1}/{slots}"]}
            for i in range(slots)
        ]
    tasks = graph(kind, data, estimates or {})
    # Sort the roots for reproducible plans across machines with different directory orders.
    assigned = buckets(sorted(tasks, key=lambda t: t.key), list(range(slots)))
    return [
        {"slot": i, "tasks": group, "argv": argv(kind, group)}
        for i, group in assigned.items()
    ]


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tool", choices=sorted(TOOLS))
    p.add_argument("--slots", type=int, default=4)
    p.add_argument("--graph", type=Path)
    p.add_argument("--estimates", type=Path)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--matrix", action="store_true")
    mode.add_argument("--run-slot", type=int)
    args = p.parse_args()
    if (args.tool in TESTS) == bool(args.graph):
        p.error("supply --graph for builds only")
    jobs = plan(
        args.tool,
        json.loads(args.graph.read_text()) if args.graph else None,
        args.slots,
        json.loads(args.estimates.read_text()) if args.estimates else {},
    )
    if args.run_slot is not None:
        if not 0 <= args.run_slot < len(jobs):
            p.error("invalid slot")
        sys.exit(
            subprocess.run(
                jobs[args.run_slot]["argv"], shell=False, check=False
            ).returncode
        )
    if args.matrix:
        print(json.dumps({"slot": [j["slot"] for j in jobs]}, separators=(",", ":")))
    else:
        print(json.dumps(jobs, indent=2))
