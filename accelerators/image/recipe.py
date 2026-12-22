"""Transform a reviewed cargo-chef builder, preserving the application and runtime."""
from hashlib import sha256
import json
import os
import platform as host
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit


TRIPLE = "x86_64-unknown-linux-gnu"
TOOLS = r"""ARG BUILDARCH
RUN set -eu; \
    case "$BUILDARCH" in \
      arm64) host=aarch64; \
        (apt-get update -qq \
         && apt-get install -y --no-install-recommends gcc-x86-64-linux-gnu libc6-dev-amd64-cross \
         && rm -rf /var/lib/apt/lists/*) & apt_pid=$! ;; \
      amd64) host=x86_64 ;; \
      *) exit 1 ;; \
    esac; \
    status=0; \
    rustup target add x86_64-unknown-linux-gnu || status=$?; \
    if [ "$BUILDARCH" = arm64 ]; then wait "$apt_pid" || status=$?; fi; \
    test "$status" -eq 0 \
 && rustc -vV | grep -Fx "host: $host-unknown-linux-gnu" \
 && command -v x86_64-linux-gnu-gcc && command -v x86_64-linux-gnu-ar
ENV CC_x86_64_unknown_linux_gnu=x86_64-linux-gnu-gcc \
    AR_x86_64_unknown_linux_gnu=x86_64-linux-gnu-ar \
    CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=x86_64-linux-gnu-gcc
"""


class Unsupported(ValueError):
    """The Dockerfile has another shape than the one this action can change safely."""


def instructions(stage):
    lines = stage.replace("\\\n", " ").splitlines()
    return [" ".join(line.split()) for line in lines
            if line.strip() and not line.lstrip().startswith("#")]


def recipe(raw, digest, target, jobs, *, dependencies=False):
    if digest and sha256(raw).hexdigest() != digest:
        raise ValueError("Review the changed Dockerfile before updating its SHA-256")
    if not re.fullmatch(r"[1-9][0-9]*", jobs):
        raise ValueError("jobs must be a positive integer")
    if not re.fullmatch(r"[a-zA-Z][\w.-]*", target):
        raise ValueError("Expected a named runtime stage")
    try:
        return rewrite(raw.decode(), target, jobs, dependencies)
    except (IndexError, ValueError) as reason:
        raise Unsupported(reason) from reason


def rewrite(source, target, jobs, dependencies):
    # Only the initial cargo-chef stages can be replaced. Keep later stages verbatim.
    header, rust, planner, build, *rest = re.split(r"(?m)(?=^FROM )", source)
    runtime = "".join(rest)
    if not re.search(rf"^FROM \S+ AS {re.escape(target)}$", runtime, re.M):
        raise ValueError("Expected the selected target after the Rust build stage")
    base = re.match(r"FROM rust:\S+ AS ([\w.-]+)\n", rust)
    install = re.search(r"^RUN cargo install cargo-chef --locked --version [\d.]+$", rust, re.M)
    if not base or not install or instructions(rust[install.end():]):
        raise ValueError("Expected a Rust stage ending in a pinned cargo-chef install")

    # Reject extra checks in the removed planner/cook steps, even after re-pinning.
    prepare = instructions(planner)
    compile_steps = instructions(build)
    parent = f"FROM {base[1]} AS "
    if not (prepare[0].startswith(parent) and compile_steps[0].startswith(parent)):
        raise ValueError("Expected planner and build to inherit the Rust stage")
    name = prepare[0][len(parent):]
    if (prepare[-1] != "RUN cargo chef prepare --recipe-path recipe.json"
            or not prepare[1:-1]
            or any(not line.startswith("COPY ") or line not in compile_steps[3:]
                   for line in prepare[1:-1])
            or compile_steps[1] != f"COPY --from={name} /src/recipe.json recipe.json"):
        raise ValueError("Unsupported cargo-chef planner or unmatched build inputs")

    cook = "RUN cargo chef cook --locked --release --recipe-path recipe.json"
    compile_cmd = "RUN cargo build --locked --release"
    selectors = compile_steps[2].removeprefix(cook)
    if (not compile_steps[2].startswith(cook)
            or not re.fullmatch(r"(?:(?: -p| --bin) [\w.-]+)*", selectors)
            or compile_steps[-1].partition(" && ")[0] != compile_cmd + selectors
            or compile_steps[3].split()[0] != "COPY"):
        raise ValueError("Expected matching locked release cook and build selectors")

    first_copy = build.index("\nCOPY ", build.index("\n" + cook)) + 1
    start = build.index("\n" + compile_cmd, first_copy) + 1
    if "target/release/" not in build[start:]:
        raise ValueError("Expected the build step to export release binaries")
    prefix = rust[:install.start()].replace("FROM rust:", "FROM --platform=$BUILDPLATFORM rust:", 1)
    command = build[start:].replace(compile_cmd, f"{compile_cmd} --target {TRIPLE} --jobs {jobs}", 1)
    command = command.replace("target/release/", f"target/{TRIPLE}/release/")
    if dependencies:
        # Restore the reviewed planner and cook stages. Keep their artifacts
        # in a normal image layer so they survive a fresh BuildKit daemon.
        # Cross-compile both dummy dependencies and the application identically.
        start_cook = build.index("\n" + cook) + 1
        cooked = f"{cook} --target {TRIPLE} --jobs {jobs}{selectors}\n"
        return (header + prefix + TOOLS + rust[install.start():] + planner
                + build[:start_cook] + cooked + build[first_copy:start] + command + runtime)
    return header + prefix + TOOLS + compile_steps[0] + "\n" + build[first_copy:start] + command + runtime


def cache_policy(env):
    policy = env.get("IMAGE_CACHE", "off")
    if policy in ("off", "local"):
        return policy
    if policy not in ("read-only", "read-write") or env["IMAGE_CACHE_MODE"] not in ("min", "max"):
        raise ValueError("Invalid cache policy or mode")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,79}", env["IMAGE_CACHE_SCOPE"]):
        raise ValueError("Supply a stable lowercase cache-scope of 1 to 80 characters")

    # Never use a PR merge ref, tag or privileged pull_request_target as a
    # cache writer. GitHub isolates branch writes and permits default-branch reads.
    event = env.get("GITHUB_EVENT_NAME")
    repo = env.get("GITHUB_REPOSITORY")
    if not repo or event not in ("push", "workflow_dispatch", "pull_request"):
        return "off"
    data = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
    metadata = data.get("repository") or {}
    if metadata.get("private") is not True or metadata.get("full_name") != repo:
        return "off"
    if event == "pull_request":
        head = data["pull_request"]["head"].get("repo") or {}
        return "read-only" if head.get("full_name") == repo else "off"
    return policy if env.get("GITHUB_REF", "").startswith("refs/heads/") else "off"


def cache_flags(env, policy):
    if policy in ("off", "local") or (policy == "read-only" and env["IMAGE_COLD"] == "true"):
        return []
    endpoint = urlsplit(env.get("ACTIONS_RESULTS_URL", ""))
    if (not env.get("ACTIONS_RUNTIME_TOKEN") or endpoint.scheme != "https"
            or not (endpoint.hostname or "").endswith(".actions.githubusercontent.com")
            or endpoint.username or endpoint.password or endpoint.fragment or endpoint.query):
        raise ValueError("Missing or invalid GitHub Actions v2 cache runtime")
    arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}[host.machine()]
    mode = env["IMAGE_CACHE_MODE"]
    key = env["IMAGE_CACHE_SCOPE"]
    suffix = sha256((env["IMAGE_DOCKERFILE_SHA256"] + "/" + env["IMAGE_TARGET"]).encode()).hexdigest()[:24]
    scope = f"runski-v1-{key}-{arch}-amd64-{mode}-{suffix}"
    spec = f"type=gha,version=2,scope={scope}"
    flags = ["--progress", "plain"]
    if env["IMAGE_COLD"] == "false":
        flags += ["--cache-from", spec]
    if policy == "read-write":
        flags += ["--cache-to", f"{spec},mode={mode}"]
    return flags


def main():
    env = os.environ
    path = Path(env["IMAGE_DOCKERFILE"])
    if path.is_absolute() or not path.resolve().is_relative_to(Path.cwd()):
        raise ValueError("Expected a Dockerfile in the build context")
    # A Dockerfile sent on stdin uses the context's .dockerignore.
    if path.with_name(path.name + ".dockerignore").exists():
        raise ValueError("A Dockerfile-specific ignore file cannot be used with stdin")
    if env["IMAGE_COLD"] not in ("true", "false"):
        raise ValueError("cold must be true or false")
    target, tag = env["IMAGE_TARGET"], env["IMAGE_TAG"]
    policy = cache_policy(env)
    raw, digest = path.read_bytes(), env.get("IMAGE_DOCKERFILE_SHA256", "")
    env["IMAGE_DOCKERFILE_SHA256"] = digest or sha256(raw).hexdigest()
    dependencies = policy == "local" or (policy != "off" and env["IMAGE_CACHE_MODE"] == "max")
    try:
        source = recipe(raw, digest, target, env["IMAGE_JOBS"], dependencies=dependencies)
    except Unsupported as reason:
        # A pinned file waits for its review. Any other file still builds, with its own instructions.
        if digest:
            raise
        print(f"::warning title=No native Rust build::{reason}. Building the Dockerfile unchanged.", flush=True)
        source = raw.decode()
    flags = ["--pull", "--no-cache"] if env["IMAGE_COLD"] == "true" else []
    cache = cache_flags(env, policy)
    flags += cache
    if env.get("IMAGE_CACHE", "off") != "off":
        print(f"BuildKit layer cache: import={'--cache-from' in cache} export={'--cache-to' in cache} "
              f"dependency_layer={dependencies}", flush=True)
    # Buildx reads these from its environment. They never become build args,
    # generated Dockerfile contents, shell arguments or workflow outputs.
    runtime = {k: os.environ.pop(k) for k in ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RESULTS_URL") if k in os.environ}
    subprocess.run([
        "docker", "buildx", "build", "--file", "-", "--platform", "linux/amd64",
        "--target", target, "--load", "--tag", tag, *flags, ".",
    ], input=source.encode(), check=True, env={**os.environ, **(runtime if cache else {})})
    platform = subprocess.check_output([
        "docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", tag,
    ], text=True).strip()
    if platform != "linux/amd64":
        raise RuntimeError(f"Expected linux/amd64, loaded {platform}")


if __name__ == "__main__":
    main()
