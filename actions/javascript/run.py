"""Plan on GitHub, execute a single slot in a disposable job, and verify fan-in."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from matrix import TESTS, TOOLS, plan

CONFIG = Path(".github/runski/javascript.json")
TEMP = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
RESULT = TEMP / "runski-js-result"
REPORT = TEMP / "runski-js-test.json"
SIMPLE = {
    "turbo build": "turbo",
    "turbo run build": "turbo",
    "nx run-many --target=build": "nx",
    "nx run-many -t build": "nx",
    "tsc -b": "typescript",
    "vitest run": "vitest",
    "jest": "jest",
    "playwright test": "playwright",
}
LABELS = {
    "standard": "runski-linux-arm64",
    "large": "runski-linux-arm64-10",
    "github": "ubuntu-24.04",
}


def require(ok, why):
    if not ok:
        raise ValueError(why)


def read(path):
    return json.loads(path.read_text())


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package():
    return read(Path("package.json")) if Path("package.json").is_file() else {}


def config():
    if not CONFIG.is_file():
        return {}
    data = read(CONFIG)
    require(
        isinstance(data, dict) and data.get("tool") in TOOLS, "invalid JavaScript tool"
    )
    require(
        set(data) <= {"tool", "targets", "estimates", "outputs"},
        "unknown planning field",
    )
    return data


def pm():
    value = package().get("packageManager", "")
    if Path("pnpm-lock.yaml").is_file():
        require(
            re.fullmatch(r"pnpm@\d+\.\d+\.\d+(\+sha\d+\.[a-f0-9]+)?", value),
            "pin pnpm in packageManager",
        )
        return "pnpm"
    if Path("bun.lock").is_file() or Path("bun.lockb").is_file():
        require(re.fullmatch(r"bun@\d+\.\d+\.\d+", value), "pin bun in packageManager")
        return "bun"
    require(not Path("yarn.lock").exists(), "use an npm, pnpm or Bun lockfile")
    return "npm"


def run(args, capture=False):
    result = subprocess.run(
        args, check=True, text=True, stdout=subprocess.PIPE if capture else None
    )
    return result.stdout


def install():
    manager = pm()
    if manager != "npm":
        dest = TEMP / "runski-package-manager"
        name = package()["packageManager"].split("+")[0]
        if manager == "bun":
            arch = {"x86_64": "x64", "aarch64": "aarch64"}[os.uname().machine]
            name = "@oven/bun-linux-" + arch + "@" + name.split("@")[1]
        run(
            [
                "npm",
                "install",
                "--prefix",
                str(dest),
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                name,
            ]
        )
        tail = dest / "node_modules"
        folder = (
            tail / ".bin"
            if manager == "pnpm"
            else tail / name.rsplit("@", 1)[0] / "bin"
        )
        os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]
        run([manager, "install", "--frozen-lockfile"])
    elif Path("package-lock.json").exists() or Path("npm-shrinkwrap.json").exists():
        run(["npm", "ci", "--no-audit", "--no-fund"])
    else:
        require(
            not any(
                package().get(k)
                for k in ("dependencies", "devDependencies", "workspaces")
            ),
            "commit a lockfile before running CI",
        )
    os.environ["PATH"] = (
        str(Path.cwd() / "node_modules/.bin") + os.pathsep + os.environ["PATH"]
    )


def detect(command, cfg):
    if command == "auto" and cfg:
        return cfg["tool"], []
    scripts = package().get("scripts", {})
    if command == "auto":
        command = pm() + " run " + ("build" if "build" in scripts else "test")
    actual = command
    for prefix in ("pnpm ", "npm exec -- ", "bun "):
        if command.startswith(prefix) and command[len(prefix) :] in SIMPLE:
            actual = command[len(prefix) :]
    if actual in SIMPLE:
        return SIMPLE[actual], actual.split()
    match = re.fullmatch(r"(npm|pnpm|bun) (?:run )?([a-zA-Z0-9][\w:.-]*)", command)
    require(
        match and match[1] == pm() and match[2] in scripts,
        "expected a supported tool command or a package script",
    )
    key = match[2]
    tool = (
        None
        if "pre" + key in scripts or "post" + key in scripts
        else SIMPLE.get(scripts[key])
    )
    if tool and key in ("build", "test"):
        return tool, scripts[key].split()
    return "script", [pm(), "run", key]


def solution():
    """Only split a plain solution when every referenced project is a leaf."""
    root = read(Path("tsconfig.json"))
    if set(root) != {"files", "references"} or root["files"] != []:
        return None
    nodes = []
    for ref in root["references"]:
        p = Path(ref["path"])
        require(
            not p.is_absolute() and ".." not in p.parts, "project outside workspace"
        )
        ts = read(p / "tsconfig.json")
        if ts.get("references") or ts.get("extends"):
            return None
        nodes.append(
            {
                "id": p.as_posix(),
                "needs": [],
                "outputs": [(p / ts["compilerOptions"]["outDir"]).as_posix()]
                if ts.get("compilerOptions", {}).get("outDir")
                else [],
            }
        )
    return {"targets": nodes} if nodes else None


def make_plan(command, workers, profile, benchmark):
    require(profile in LABELS, "unsupported runner profile")
    manager = pm()
    slots = (
        4
        if workers == "auto"
        and (
            profile != "standard"
            or os.environ.get("GITHUB_REPOSITORY_OWNER") == "looskis"
        )
        else (1 if workers == "auto" else int(workers))
    )
    require(1 <= slots <= 4, "select one to four workers")
    cfg = config()
    kind, single = detect(command, cfg)
    if cfg:
        require(cfg["tool"] == kind, "command conflicts with checked-in graph")
    data = cfg
    if kind in TESTS:
        require(not cfg.get("outputs"), "test shards collect native reports")
    if kind in ("turbo", "nx"):
        install()
        args = (
            ["turbo", "run", "build", "--dry=json"]
            if kind == "turbo"
            else ["nx", "run-many", "--target=build", "--graph=stdout"]
        )
        data = json.loads(run(args, True))
    elif kind == "typescript" and not cfg:
        try:
            data = solution()
        except (OSError, json.JSONDecodeError, KeyError):
            data = None
        if not data:
            kind = "script"
    if kind in TOOLS - TESTS - {"typescript", "nx", "turbo"}:
        require(
            isinstance(cfg.get("targets"), list),
            "declare targets in .github/runski/javascript.json",
        )
    if kind == "script":
        jobs = [{"slot": 0, "argv": single}]
        serial = jobs[0]
    else:
        jobs = plan(kind, data, slots, cfg.get("estimates"))
        serial = plan(kind, data, 1, cfg.get("estimates"))[0]
    if benchmark:
        require(len(jobs) > 1, "benchmark requires at least two independent slots")
    declared = {
        t["id"]: t.get("outputs", [])
        for t in (data or {}).get("targets", [])
        if isinstance(t, dict) and "id" in t
    }
    for job in [*jobs, serial]:
        if manager != "pnpm" and job["argv"][0] == "pnpm" and kind != "script":
            require(manager == "npm", "explicit package graphs require npm or pnpm")
            job["argv"] = [
                "npm",
                "run",
                "build",
                *("--workspace=" + t for t in job["tasks"]),
            ]
        outputs = [out for t in job.get("tasks", []) for out in declared.get(t, [])]
        if cfg.get("outputs"):
            for t in job.get("tasks", [""]):
                for pattern in cfg["outputs"]:
                    outputs.append(
                        pattern.replace(
                            "{target}", t.split("#")[0].removesuffix(":build")
                        )
                    )
        if benchmark:
            if kind == "turbo":
                job["argv"] += ["--force", "--cache=local:"]
            if kind == "nx":
                job["argv"].append("--skip-nx-cache")
        for item in outputs:
            safe(item)
        require(len(outputs) == len(set(outputs)), "overlapping outputs")
        job["outputs"] = outputs
        if benchmark and kind not in TESTS:
            require(
                outputs
                and (
                    cfg.get("outputs")
                    or all(declared.get(t) for t in job.get("tasks", []))
                ),
                "benchmark requires outputs for each target",
            )
    if benchmark and kind in TESTS:
        serial["argv"] = [a for a in serial["argv"] if not a.startswith("--shard=")]
    return {
        "kind": kind,
        "jobs": jobs,
        "serial": serial,
        "benchmark": benchmark,
        "runner": LABELS[profile],
    }


def safe(value):
    require(
        isinstance(value, str)
        and re.fullmatch(r"[\w@.-]+(?:/[\w@.-]+)*", value)
        and all(
            not p.startswith(".") and p != "node_modules" for p in value.split("/")
        ),
        "unsafe output path, choose explicit non-hidden build directories",
    )
    return Path(value)


def test_ids(kind, report):
    rows = []
    if kind == "playwright":

        def visit(suite, parents):
            for spec in suite.get("specs", []):
                for test in spec["tests"]:
                    require(
                        spec["ok"]
                        and len(test["results"]) == 1
                        and test["results"][0]["status"] == "passed",
                        "test skipped or retried",
                    )
                    rows.append(
                        [spec["file"], *parents, spec["title"], test["projectName"]]
                    )
            for sub in suite.get("suites", []):
                visit(sub, parents + [sub["title"]])

        visit(report, [])
    else:
        for f in report["testResults"]:
            name = (
                Path(f["name"]).resolve().relative_to(Path.cwd().resolve()).as_posix()
            )
            for t in f["assertionResults"]:
                require(t["status"] == "passed", "test skipped or failed")
                rows.append([name, t["fullName"]])
    require(rows, "no tests ran")
    return [hashlib.sha256(json.dumps(row).encode()).hexdigest() for row in rows]


def execute(spec, slot):
    job = spec["serial"] if slot == "serial" else spec["jobs"][int(slot)]
    require(slot == "serial" or str(job["slot"]) == slot, "unexpected slot")
    start = time.monotonic()
    install()
    args = job["argv"][:]
    test = spec["kind"] in TESTS
    if test:
        if spec["runner"] == "runski-linux-arm64":
            args = [
                arg.replace("--maxWorkers=8", "--maxWorkers=4").replace(
                    "--workers=8", "--workers=4"
                )
                for arg in args
            ]
        if spec["kind"] == "playwright":
            os.environ["PLAYWRIGHT_JSON_OUTPUT_FILE"] = str(REPORT)
            args += ["--reporter=json", "--retries=0"]
        else:
            args += [
                "--reporter=json" if spec["kind"] == "vitest" else "--json",
                "--outputFile=" + str(REPORT),
            ]
    run(args)
    tests = test_ids(spec["kind"], read(REPORT)) if test else []
    RESULT.mkdir()
    for value in job["outputs"]:
        out = safe(value)
        require(
            out.resolve() == Path.cwd() / out and out.is_dir(),
            "missing or linked output",
        )
        files = [f for f in out.rglob("*") if not f.is_dir()]
        require(files, "empty output")
        for f in files:
            safe(f.as_posix())
            require(f.is_file() and f.resolve() == Path.cwd() / f, "linked output")
            target = RESULT / "files" / f
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, target)
    record = {
        "slot": slot,
        "sha": os.environ["GITHUB_SHA"],
        "tests": tests,
        "tasks": job.get("tasks", []),
        "files": manifest(RESULT),
        "elapsed_ms": round((time.monotonic() - start) * 1000),
    }
    (RESULT / "receipt.json").write_text(json.dumps(record))
    print("Verified", len(record["files"]), "files and", len(tests), "tests")


def manifest(root):
    base = root / "files"
    return {
        p.relative_to(base).as_posix(): digest(p)
        for p in base.rglob("*")
        if p.is_file()
    }


def verify(spec, folder):
    expected = {str(j["slot"]): j for j in spec["jobs"]}
    if spec["benchmark"]:
        expected["serial"] = spec["serial"]
    seen = set()
    outputs = {}
    names = []
    reference = None
    for d in folder.iterdir():
        r = read(d / "receipt.json")
        slot = r["slot"]
        require(
            slot in expected
            and slot not in seen
            and r["sha"] == os.environ["GITHUB_SHA"],
            "stale or duplicate receipt",
        )
        seen.add(slot)
        job = expected[slot]
        require(
            job.get("tasks", []) == r["tasks"] and manifest(d) == r["files"],
            "wrong tasks or files",
        )
        require(
            all(any(f.startswith(p + "/") for f in r["files"]) for p in job["outputs"]),
            "missing declared output",
        )
        if slot == "serial":
            reference = r
        else:
            require(not outputs.keys() & r["files"].keys(), "colliding files")
            outputs.update(r["files"])
            names.extend(r["tests"])
    require(seen == expected.keys(), "missing slots")
    require(len(names) == len(set(names)), "duplicate test identities")
    if spec["kind"] in TESTS:
        require(names, "missing tests")
    if spec["benchmark"]:
        require(
            (names or outputs)
            and reference["files"] == outputs
            and sorted(reference["tests"]) == sorted(names),
            "baseline mismatch",
        )
    msg = f"Verified {len(spec['jobs'])} slots with {len(outputs)} files and {len(names)} passing tests."
    print(msg)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as log:
        print(msg, file=log)


def main():
    mode = sys.argv[1]
    if mode == "plan":
        spec = make_plan(
            os.environ["JS_COMMAND"],
            os.environ["JS_WORKERS"],
            os.environ["JS_PROFILE"],
            os.environ["JS_BENCHMARK"] == "true",
        )
        data = json.dumps(spec, separators=(",", ":"), ensure_ascii=True)
        require(len(data) < 60000, "plan too large")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("spec=" + data, file=out)
            print(
                "matrix="
                + json.dumps({"slot": [str(j["slot"]) for j in spec["jobs"]]}),
                file=out,
            )
            print("runner=" + spec["runner"], file=out)
    elif mode == "run":
        execute(json.loads(os.environ["JS_SPEC"]), os.environ["JS_SLOT"])
    elif mode == "verify":
        verify(json.loads(os.environ["JS_SPEC"]), TEMP / "runski-js-receipts")
    else:
        raise ValueError("unknown mode")


if __name__ == "__main__":
    main()
