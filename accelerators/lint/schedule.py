"""Schedule a reviewed four-command Rust lint function without evaluating shell."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
import re
import shlex
import subprocess
import time


def reviewed(name, digest):
    path = Path(name)
    if path.is_absolute() or not path.resolve().is_relative_to(Path.cwd()):
        raise ValueError("Expected a workspace-relative path")
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"Review changes to {name} before updating its SHA-256")
    return data


def commands(script, function, policy):
    if not re.fullmatch(r"[a-zA-Z_]\w*", function):
        raise ValueError("Invalid function name")
    matches = re.findall(rf"^{function}\(\) \{{\n(.*?)^\}}$", script.decode(), re.M | re.S)
    if len(matches) != 1:
        raise ValueError("Expected one matching shell function")
    lines = [shlex.split(line) for line in matches[0].splitlines()]
    clippy = ["cargo", "clippy", "--locked", "--workspace", "--all-targets"]
    warnings = ["--", "-D", "warnings"]
    docs = ["cargo", "doc", "--locked", "--workspace", "--no-deps"]
    if lines != [
        clippy + warnings,
        clippy + ["--release"] + warnings,
        ["python3", policy],
        ["RUSTDOCFLAGS=-D warnings", *docs],
    ]:
        raise ValueError("Unsupported lint commands or flags. Review the schedule.")
    return dict(dev=lines[0], release=lines[1], policy=lines[2], docs=docs)


def schedule(run):
    # Docs share the dev target lock. Start them as soon as that lock is free.
    with ThreadPoolExecutor(max_workers=1) as pool:
        release = pool.submit(run, "release")
        run("dev")
        run("docs")
        release.result()
    # The offline policy fixture may reuse dependencies and both target profiles.
    run("policy")


def main():
    env = os.environ
    if env.get("PYTHONOPTIMIZE") or not __debug__:
        raise ValueError("Policy checks require Python assertions")
    jobs = env["LINT_JOBS"]
    release_jobs = env.get("LINT_RELEASE_JOBS") or jobs
    for label, value in (("jobs", jobs), ("release-jobs", release_jobs)):
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise ValueError(f"{label} must be a positive integer")
    if not re.fullmatch(r"[a-zA-Z_]\w*", env["LINT_CRATE"]):
        raise ValueError("Expected a rustdoc crate name")
    policy = env["LINT_POLICY"]
    if policy.startswith("-"):
        raise ValueError("Expected a Python script path")
    reviewed(policy, env["LINT_POLICY_SHA256"])
    script = reviewed(env["LINT_SCRIPT"], env["LINT_SCRIPT_SHA256"])
    steps = commands(script, env["LINT_FUNCTION"], policy)
    root = Path.cwd()
    target = root / "target"
    settings = dict(env, CLIPPY_CONF_DIR=str(root), CARGO_TARGET_DIR=str(target))

    def run(key):
        if key == "policy":
            reviewed(policy, env["LINT_POLICY_SHA256"])
        child = dict(settings, CARGO_BUILD_JOBS=release_jobs if key == "release" else jobs)
        if key == "docs":
            child["RUSTDOCFLAGS"] = "-D warnings"
        print(f"Starting {key}", flush=True)
        start = time.monotonic()
        subprocess.run(steps[key], env=child, check=True)
        print(f"Passed {key} in {time.monotonic() - start:.1f}s", flush=True)

    schedule(run)
    if not (target / "doc" / env["LINT_CRATE"] / "index.html").is_file():
        raise RuntimeError("Missing rustdoc output for the requested crate")


if __name__ == "__main__":
    main()
