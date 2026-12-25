<img src="brand/runski-github.png" alt="Runski running hare" width="96" height="96">

# Runski CI for GitHub Actions

Run a Linux ARM64 job on Apple Silicon without setting up a server. The
capped preview supports public and private repositories owned by GitHub
organizations. Personal repositories, macOS jobs and Docker jobs are outside
this preview. To run on your own Mac, use the [Swift runner](../README.md#install).

## Connect a repository

1. As an organization owner, [install Runski CI](https://github.com/apps/runski-ci/installations/new)
   on the organization that owns the repository.
2. Choose **Only select repositories**, select a repository and review
   the permissions below. Allow self-hosted runners in your Actions policy.
3. Set `runs-on: runski-linux-arm64` on one job. Use that single label
   exactly. A matrix creates separate jobs. A single job uses one VM.

For a first test, save this as `.github/workflows/arm64.yml` on your
default branch. In **Actions**, select **ARM64 smoke test** and choose
**Run workflow**. This example needs no checkout or secrets.

```yaml
name: ARM64 smoke test
on: workflow_dispatch
permissions: {}
jobs:
  smoke:
    runs-on: runski-linux-arm64
    timeout-minutes: 5
    steps:
      - run: |
          test "$(uname -m)" = aarch64
          node --version
          python3 --version
```

For a build, grant the job `contents: read` and add `actions/checkout`
with `persist-credentials: false`. Your workflow controls checkout, job
permissions and secrets. Check the job log and runner name in GitHub Actions.

## What happens after installation

The service polls GitHub for queued jobs. On first use it creates a
runner group reserved for the selected repository. For a public repository
it enables public access on that group only. GitHub matches queued jobs by
labels and group access. Avoid using the same label for unrelated runners.

Each job gets a fresh ARM64 Debian VM with GitHub's single-job runner,
Git, Node.js 22, npm, Python 3, venv, GCC, G++ and Make. The guest runs
as an unprivileged user. The VM and its writable filesystem are discarded
when the runner exits or reaches its time limit.

| Preview limit | Allowance |
| --- | --- |
| Organization | One active job and up to eight runner starts per UTC day |
| Shared pool | Four workers and up to 48 starts per UTC day across all organizations |
| VM | Four vCPUs, 6 GiB of RAM, 3 GiB of temporary writable storage backed by RAM |
| Time | Ten minutes from VM launch, including runner startup and cleanup |
| Network | 512 MiB of combined upload and download per VM |

Use short jobs. Set `timeout-minutes` below ten to leave time for setup
and cleanup. The HTTPS proxy permits selected GitHub, Actions, Azure Blob
Storage, npm and PyPI endpoints. Tools must honor the supplied proxy
settings. Direct internet, LAN, SSH, privileged containers, Docker
services and arbitrary package mirrors are unavailable.

## Four-way CI for enabled repositories

The parallel pilot requires operator approval for a specific organization and
repository. Confirm access and at least four remaining starts before using it.
Ordinary installations keep the limits above. Without access, parallel jobs
stay queued. Keep your existing workflow available while evaluating the pilot.

Call the reusable workflow from a job in your repository. Pin the reference
to a reviewed commit for production use.

```yaml
name: Unit tests
on: pull_request
permissions:
  contents: read
jobs:
  unit:
    uses: looskis/runski/.github/workflows/parallel.yml@main
```

Commit a Bash script at `.github/runski/shard.sh` to install your dependencies
and select the work for that VM. The workflow supplies a one-based index and
a total of four. For example, a project with an npm lockfile and Vitest can use

```bash
npm ci
./node_modules/.bin/vitest run --shard="$RUNSKI_SHARD_INDEX/$RUNSKI_SHARD_COUNT"
```

Each shard gets a separate clean checkout and a disposable 10-vCPU, 10 GiB
ARM64 Linux VM. Files and processes stay local to the shard. All four jobs
can run concurrently, subject to capacity. Each counts as one start. Each
shard has an 18-minute job timeout and uses the same network allowlist as
ordinary jobs. A small GitHub-hosted Linux job collects the matrix result
with no checkout or token permissions. Require the **Runski result** check
shown by GitHub for your caller. The four shard logs remain visible. A
failure, cancellation or skipped matrix cannot pass the result check.
Avoid passing secrets to this workflow.

## Permissions and trust

| App permission | Purpose |
| --- | --- |
| Repository metadata and Actions, read | Find eligible repositories, workflow runs, jobs and labels |
| Organization self-hosted runners, read and write | Create dedicated groups, provision single-use runners and clean up registrations |

The runner permission applies across the organization even when you select
one repository. The app does not request repository contents or workflow
write access. The runner executes code on infrastructure operated by Runski
and receives whatever your workflow makes available, including checked-out
private code and job credentials. Use least-privilege tokens, review fork
approval settings, and keep production secrets out of preview jobs. See
[GitHub's guidance for self-hosted runners](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners).

## If a job stays queued

Polling takes time, especially with many repositories or active runs.
Confirm the installation covers this repository, the job requests exactly
`runski-linux-arm64`, and organization policy allows its runner group.
Capacity, quota or a controller outage can leave a job queued. GitHub's
step timeout does not provide a fallback while waiting for a runner.
Cancel the waiting run, change the label to `ubuntu-latest` if the job
supports x86-64, and trigger a new run.

To disconnect, change the workflow labels, cancel outstanding jobs and
remove the repository from the installation. An organization owner can
delete the empty Runski group in **Settings → Actions → Runner groups**.
