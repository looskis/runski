<h1>
  <a name="runski"></a>
  <picture>
    <source media="(max-width: 640px)" srcset="docs/brand/runski-compact.jpg">
    <img src="docs/brand/runski.jpg" width="100%" alt="Runski CI — Build on Apple Silicon.">
  </picture>
</h1>

**Managed Linux ARM64 preview** · [Install Runski CI](https://github.com/apps/runski-ci/installations/new) for a GitHub organization, then set `runs-on: runski-linux-arm64` on one job. [See the example, permissions and limits](docs/GITHUB-APP.md).

[JavaScript builds and tests](actions/javascript) support independent workspace targets, test shards and verified comparisons against a single worker.

## Run on your own Macs

**Use the idle Macs you already own as GitHub Actions runners.** No changes to your
workflows beyond `runs-on`, no GitHub-hosted macOS minutes on the bill.

```
brew install ... (coming)        # or: swift build -c release
runski vault init
gh api -X POST repos/acme/app/actions/runners/registration-token --jq .token |
  runski register --require-secure-enclave --url https://github.com/acme/app --token-stdin
runski daemon install            # starts at login, restarts on crash
```

```yaml
jobs:
  test:
    runs-on: [self-hosted, runski]     # ← the only change
    steps:
      - uses: actions/checkout@v4
      - run: xcodebuild -scheme App test
```

## What it is

`runski` is a native Swift reimplementation of the GitHub Actions runner for
macOS. It registers with GitHub exactly like `actions/runner`, long-polls GitHub's
job queue, executes the job with the same semantics (expressions, contexts,
`if:`, `continue-on-error`, workflow commands, `GITHUB_OUTPUT`/`GITHUB_ENV`,
composite and JavaScript actions, pre/post steps) and streams logs back so the
Actions UI is indistinguishable from a hosted run.

Compared with the official runner it is:

* **one 5 MB binary**, no .NET runtime; `run:` steps need nothing but a shell;
* **Secure Enclave–backed**: on supported Macs a hardware key protects
  persistent credentials and local secrets. Use `--require-secure-enclave`
  to reject a software vault;
* **a proper daemon**: a per-user launchd agent that restarts on crash and starts at login,
  keeps the Mac awake during jobs, optionally goes offline while you are typing;
* **fleet-friendly** with the [runner picker](actions/pick-runner) that falls back to
  hosted runners when no Mac is online.

See [docs/DESIGN.md](docs/DESIGN.md) for how dispatch, concurrency and
dependencies work.

## Install

Requires macOS 14+ and Xcode command line tools to build.

```bash
git clone https://github.com/looskis/runski && cd runski
swift build -c release
sudo cp .build/release/runski /usr/local/bin/
```

## Register

For a persistent registration, pipe a short-lived GitHub registration
token directly to Runski so the token stays out of process arguments.
Choose exactly one of `--token-stdin`, `--token`, or `--pat`. The example
uses an authenticated GitHub CLI with permission to register a runner.

```bash
gh api -X POST repos/acme/app/actions/runners/registration-token --jq .token |
  runski register --url https://github.com/acme/app --token-stdin --name my-mac \
    --labels xcode16,arm64 --slots 2
```

`--slots 2` registers `my-mac` and `my-mac-2` so two jobs can run at once.

## Run

```bash
runski run                 # foreground
runski daemon install      # LaunchAgent: starts at login, restarts if it crashes
runski status
runski logs
```

## Switch providers

For a managed Linux job, [install the GitHub App](docs/GITHUB-APP.md) and
select the repository. Runski CI provisions a fresh Linux ARM64 VM for
each job. The instructions below cover workers you operate yourself.

Register each worker with the repository or an organization that grants
that repository access. GitHub matches all requested labels. Register
native Mac workers with `--labels runski-macos-arm64` on Apple Silicon.
Add `runski-rust` only when that Mac has the required build tools.

| Target | Example selector |
| --- | --- |
| GitHub-hosted Linux | `runs-on: ubuntu-latest` |
| Runski Ubuntu VM | `runs-on: runski-linux-arm64` |
| GitHub-hosted macOS | `runs-on: macos-15` |
| Runski on Apple Silicon | `runs-on: runski-macos-arm64` |

To run the CI of several repositories on one Mac, follow
[the Studio guide](docs/STUDIO.md). One file describes all pools, one command
installs or moves them, and each run waits only while that is faster than
GitHub's runners. For independent pools, the [queue router](docs/QUEUE.md)
compares estimated finish times and rechecks signed capacity.
For repeatable CI, [worker recovery](actions/recover/README.md) can retry
failed jobs and their dependents on hosted runners if a Linux or macOS
guest loses contact during an active step.
Use the [runner picker](actions/pick-runner/README.md) for a variable-driven
switch and fallback before dispatch. Hard-coded labels queue when no runner
matches. [Linux workers](docs/LINUX.md) receive native Docker jobs, including
services and artifacts. The [fleet coordinator](docs/FLEET.md) provisions
one-job Linux and [macOS guests](docs/MACOS-VM.md) across Macs. Use
[local mode](docs/FLEET.md#run-everything-on-one-mac) to run the coordinator,
signed discovery and disposable workers together on one Mac. For trusted host jobs, configure
[operator-owned Rust profiles](docs/PROFILES.md) to set scoped Cargo caches,
thread counts and optional compiler hooks. The Mac runner is a user process
with that account's access. Keep untrusted pull requests on hosted runners.

## Workflow accelerators

Choose an accelerator in the job that needs it. Each action runs in the job's
guest and can be pinned to a reviewed commit of this repository. The runner
label alone does not change a build command.

* [Rust tests](accelerators/rust/README.md) build a verified ARM64 compiler
  driver for a selected package. Reuse compiled dependencies across guests
  while rebuilding workspace code and test binaries.
* [Native Rust tests](accelerators/native-tests/README.md) schedule independent
  Cargo test binaries in a macOS or Linux guest. The runner checks selected
  and ignored test IDs and can run a separate verification script at the same
  time. Use this when suites can safely share one machine.
* [Test shards](accelerators/shards/README.md) run isolated Linux test slices
  with optional PostgreSQL services. Start long integrations while the
  remaining targets build. Timing history adjusts workers and priorities.
* [Parallel lint](accelerators/lint/README.md) overlaps debug and release
  Clippy with documentation work and preserves the reviewed checks.
* [Container images](accelerators/image/README.md) cross-compile a reviewed
  Rust build on ARM64, restore optional BuildKit layers and load the amd64
  runtime image for testing.

All three persistent caches are opt-in. Use a separate scope per workload.
Enable writes on a trusted default branch and read-only restores on internal
PRs. Each job still starts on a fresh guest. Measure the first cache fill
and subsequent builds separately. Check the passing inventory digest and
run the image smoke checks even on exact hits. Budget for both dependency
archives and intermediate image layers in the repository cache quota.

Keep private package names, check commands and test weights in the consuming
workflow. The [selector](actions/pick-runner/README.md) runs on a hosted
worker and receives a repository-scoped discovery secret. Build steps need
neither that secret nor the operator's GitHub credentials.

## Local pipelines

Use `runski pipeline` to schedule parallel tasks inside one job or on a
local Mac. Define the commands and dependencies in a trusted YAML or JSON
file. See [Local pipelines](docs/PIPELINES.md) for the format and report.

```bash
runski pipeline --file plan.yml --check
runski pipeline --file plan.yml --output run-001
```

## Headless jobs and vault access

For a disposable GitHub.com repository job over SSH, use `run-once`. Pipe a
short-lived repository registration token to stdin from a trusted coordinator.
The runner keeps its identity in memory, uses a private temporary work directory
and never opens the persistent vault or exposes local secrets.

```bash
gh api -X POST repos/acme/app/actions/runners/registration-token --jq .token |
  ssh studio '~/.local/bin/runski run-once --url https://github.com/acme/app --name studio-ci'
```

Wait for the runner to come online before dispatching the job. GitHub removes
the ephemeral registration when the job finishes. If interrupted before
dispatch, remove the offline registration on GitHub. Check the job conclusion
on GitHub. A successful process exit indicates the result was reported.

## Persistent hardware vault

Use the account that will run the per-user LaunchAgent. Run the hardware
check before obtaining a short-lived registration token.

```bash
runski vault init --wait-seconds 120
runski vault check
```

`init` opens the existing hardware key or creates one in a fresh runner
home. It tests a random seal and open, then starts a separate copy of
Runski to reopen the saved key and repeat the check. By default it fails
immediately. The optional wait retries only macOS access denial (-25308).
No runner registration, saved passwords or GitHub connection are needed.
Use the same `--home` or `RUNSKI_HOME` for every command.

`check` requires the original hardware key and writes nothing. It tests
the private-key operation without reading any runner or job secret.
`status` only reports the saved backend. To require hardware at the point
of use, add `--require-secure-enclave` to `register` and `secrets set`.
Both refuse an existing software vault or missing hardware in strict mode.
The existing software backend is still available on unsupported machines
when strict mode is off. Its key is stored alongside the encrypted files.
Never delete or replace an existing key to change backends. Provision a
fresh home and register there.

### When macOS reports -25308

A Mac can advertise Secure Enclave support while the current session lacks
access. Runski keeps CryptoKit's device-only protection after first unlock
and never creates a software replacement when hardware creation is denied.
For first use, sign in to macOS as the runner user and unlock that session.
Run `vault init` there, then `vault check` in the actual execution context.
If access is still denied over SSH, run the persistent agent in the user's
signed-in session. The agent starts at login. It cannot promise operation
before login after a restart. See [Apple's guidance on command-line
tools](https://developer.apple.com/forums/thread/724013) and [CryptoKit's
access-control default](https://developer.apple.com/documentation/cryptokit/secureenclave/p256/keyagreement/privatekey/init(compactrepresentable:accesscontrol:authenticationcontext:)).

Persistent startup checks registered identities before polling GitHub.
An unreadable credential blocks startup. With local secrets enabled, a
job fails during setup if Runski cannot load them. No workflow step runs
with a silently empty secret set. `run-once` remains independent of the
vault.

## Local secrets

```bash
runski secrets set --require-secure-enclave SIGNING_PASSWORD
```

Provide the value on standard input. Local secrets are exposed to job
processes when enabled. Only use trusted workflows with those secrets.
Use `runski config --no-local-secrets` to disable injection.

## Only when idle

```bash
runski config --idle-seconds 600
```

The runner drops offline while someone is using the Mac and comes back after ten
minutes of no keyboard/mouse input. Jobs already running are never interrupted.
Pair it with [the runner picker](actions/pick-runner) to select a hosted fallback before a job queues.

## Ship logs elsewhere

```bash
runski config --log-sink https://logs.example.com/ingest \
  --log-sink-header 'Authorization: Bearer …'
```

Every job also writes a local file under `~/.runski/logs/jobs/`.

## Limitations

* Use `runski linux` for Docker container actions, `container:` jobs and
  `services:`. Native macOS jobs reject these requests.
* Problem matchers (`::add-matcher`) are accepted but not applied.
* Self-hosted runners execute untrusted code from workflows: use them for private
  repositories, as GitHub recommends.

## Development

```bash
swift test
for file in Tests/CLI/*-test.py actions/*/test_*.py; do python3 -B "$file" || break; done
```

Protocol details were taken from `actions/runner` v2.337.0 and the Go
reimplementation `github-act-runner`; see `docs/DESIGN.md`.
