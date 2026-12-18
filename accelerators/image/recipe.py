"""Transform a reviewed cargo-chef builder, preserving the application and runtime."""
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess


TRIPLE = "x86_64-unknown-linux-gnu"
TOOLS = r"""ARG BUILDARCH
RUN case "$BUILDARCH" in \
      arm64) host=aarch64; apt-get update -qq \
        && apt-get install -y --no-install-recommends gcc-x86-64-linux-gnu libc6-dev-amd64-cross \
        && rm -rf /var/lib/apt/lists/* ;; \
      amd64) host=x86_64 ;; \
      *) exit 1 ;; \
    esac \
 && rustup target add x86_64-unknown-linux-gnu \
 && rustc -vV | grep -Fx "host: $host-unknown-linux-gnu" \
 && command -v x86_64-linux-gnu-gcc && command -v x86_64-linux-gnu-ar
ENV CC_x86_64_unknown_linux_gnu=x86_64-linux-gnu-gcc \
    AR_x86_64_unknown_linux_gnu=x86_64-linux-gnu-ar \
    CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=x86_64-linux-gnu-gcc
"""


def instructions(stage):
    lines = stage.replace("\\\n", " ").splitlines()
    return [" ".join(line.split()) for line in lines
            if line.strip() and not line.lstrip().startswith("#")]


def recipe(raw, digest, target, jobs):
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Review the changed Dockerfile before updating its SHA-256")
    if not re.fullmatch(r"[1-9][0-9]*", jobs):
        raise ValueError("jobs must be a positive integer")
    if not re.fullmatch(r"[a-zA-Z][\w.-]*", target):
        raise ValueError("Expected a named runtime stage")

    # Only the initial cargo-chef stages can be replaced. Keep later stages verbatim.
    header, rust, planner, build, *rest = re.split(r"(?m)(?=^FROM )", raw.decode())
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
    return header + prefix + TOOLS + compile_steps[0] + "\n" + build[first_copy:start] + command + runtime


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
    source = recipe(path.read_bytes(), env["IMAGE_DOCKERFILE_SHA256"], target, env["IMAGE_JOBS"])
    flags = ["--pull", "--no-cache"] if env["IMAGE_COLD"] == "true" else []
    subprocess.run([
        "docker", "buildx", "build", "--file", "-", "--platform", "linux/amd64",
        "--target", target, "--load", "--tag", tag, *flags, ".",
    ], input=source.encode(), check=True)
    platform = subprocess.check_output([
        "docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", tag,
    ], text=True).strip()
    if platform != "linux/amd64":
        raise RuntimeError(f"Expected linux/amd64, loaded {platform}")


if __name__ == "__main__":
    main()
