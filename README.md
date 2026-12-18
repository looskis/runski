# runski

**Use the idle Macs you already own as GitHub Actions runners.** No changes to your
workflows beyond `runs-on`, no GitHub-hosted macOS minutes on the bill.

```
brew install ... (coming)        # or: swift build -c release
runski register --url https://github.com/acme/app --token AXXXXXXXXXXXX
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
* **Secure Enclave–backed**: the runner credential and any local secrets are
  sealed with a key that never leaves the chip (`runski secrets set …`);
* **a proper daemon**: launchd `KeepAlive`, restarts on crash, survives reboots,
  keeps the Mac awake during jobs, optionally goes offline while you are typing;
* **fleet-friendly** with the `looskis/pick-runner` action that falls back to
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

Get a registration token from **Settings → Actions → Runners → New self-hosted
runner** (repository, organization or enterprise), or let runski mint one from a
PAT with `--pat`.

```bash
runski register --url https://github.com/acme/app --token AXXXX \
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

For persistent use, register from the macOS runner user's signed-in session.
A Mac can advertise a Secure Enclave while key operations are unavailable over
SSH. In that case Runski reports the access error instead of creating a
software vault. Sign in to macOS as the runner user, unlock the session and
try again. Status and secret listing do not initialize a vault.

Existing vaults retain their backend. A software vault stores its key alongside
the ciphertext. Never delete its key while registered runners or secrets depend
on it. To change backend, register in a new home and provision secrets there.
Machines without Secure Enclave support retain the documented software fallback.

## Local secrets (never leave the Mac)

```bash
echo -n "hunter2" | runski secrets set SIGNING_PASSWORD
```

Every job then sees `$SIGNING_PASSWORD` in its environment, masked in all logs.
The value is sealed with the Secure Enclave and cannot be copied to another
machine.

## Only when idle

```bash
runski config --idle-seconds 600
```

The runner drops offline while someone is using the Mac and comes back after ten
minutes of no keyboard/mouse input. Jobs already running are never interrupted.
Pair it with `looskis/pick-runner` so queued jobs fall back to hosted runners.

## Ship logs elsewhere

```bash
runski config --log-sink https://logs.example.com/ingest \
  --log-sink-header 'Authorization: Bearer …'
```

Every job also writes a local file under `~/.runski/logs/jobs/`.

## Limitations

* Docker container actions, `container:` jobs and `services:` are not supported
  (GitHub's own macOS runners cannot run them either).
* Problem matchers (`::add-matcher`) are accepted but not applied.
* Self-hosted runners execute untrusted code from workflows: use them for private
  repositories, as GitHub recommends.

## Development

```bash
swift test
```

Protocol details were taken from `actions/runner` v2.337.0 and the Go
reimplementation `github-act-runner`; see `docs/DESIGN.md`.
