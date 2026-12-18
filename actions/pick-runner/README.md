# Pick a runner pool

Run this composite action in a small GitHub-hosted selector job. It emits a
JSON array of labels for downstream `runs-on` expressions. One decision can
place an entire build and its test matrix on a compatible pool. It requires
Bash and Python 3.9+. Direct discovery also needs HTTPS access to the GitHub API. It uses the Python
standard library and does not check out project code.

## Switch providers

Set a repository variable named `CI_PROVIDER`. Values are lowercase.

| Value | Behavior |
| --- | --- |
| `github` | Always emit the configured hosted labels. No token or runner API call is needed. |
| `auto` (default) | Prefer matching Runski capacity. Fall back to hosted if unavailable or discovery fails. |
| `runski` | Require matching Runski capacity. Fail the selector if unavailable or discovery fails. |

Use `auto` to prefer Studios with a hosted fallback. Use `runski` only for jobs
that must run on that pool. The switch affects the next selection. Jobs that
GitHub already queued keep their original labels.

## One decision for a build and its shards

This example opts in on a protected main branch. Replace `REVIEWED_COMMIT_SHA`
with the full SHA of a reviewed Runski commit. Register each eligible slot
with both `runski` and `mac-build` labels and identical toolchains. Configure
the picker token as described below. Set `CI_PROVIDER=github` to return to
hosted runners without editing the workflow.

```yaml
name: Select a Mac pool
on:
  push:
    branches: [main]
  workflow_dispatch:
permissions:
  contents: read

jobs:
  where:
    runs-on: ubuntu-latest
    timeout-minutes: 3
    permissions: {}
    outputs:
      target: ${{ steps.pick.outputs.runs-on }}
      provider: ${{ steps.pick.outputs.provider }}
      reason: ${{ steps.pick.outputs.reason }}
    steps:
      - id: pick
        uses: looskis/runski/actions/pick-runner@REVIEWED_COMMIT_SHA
        with:
          provider: ${{ github.ref_protected && github.ref == 'refs/heads/main' && (vars.CI_PROVIDER || 'auto') || 'github' }}
          token: ${{ github.ref_protected && github.ref == 'refs/heads/main' && vars.CI_PROVIDER != 'github' && secrets.RUNNER_LIST_TOKEN || '' }}
          labels: runski,mac-build,macOS,ARM64
          fallback: macos-latest
          min-idle: '12'

  build:
    needs: where
    runs-on: ${{ fromJSON(needs.where.outputs.target) }}
    steps:
      - run: echo "Build here and publish the test archive"

  test:
    needs: [where, build]
    runs-on: ${{ fromJSON(needs.where.outputs.target) }}
    strategy:
      fail-fast: false
      matrix:
        shard: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
    steps:
      - run: echo "Fetch the archive and run shard ${{ matrix.shard }}"
```

Use a shared artifact store between jobs. GitHub can assign build and test to
different Studios and workspaces. With a single local Runski pipeline hosting
all tasks, request one idle registration and configure the local task scheduler
separately. To constrain GitHub to a particular Studio, assign a unique pool
label to its slots and include it in `labels`.

A group with different hosted targets can forward the same `provider` output
to every job and choose a hosted label per job. Keep build and test ABI and
artifact formats compatible. Labeling a Mac does not convert its shell to
Linux or provide service containers.

## Signed capacity for private repositories

A trusted coordinator can publish signed idle counts using
[the capacity publisher](../../tools/publish-capacity.py). The selector
checks them locally. Its workflow needs no runner-list token.
Use these inputs inside a trusted selector job with `permissions: {}`.

```yaml
- id: pick
  uses: looskis/runski/actions/pick-runner@REVIEWED_COMMIT_SHA
  with:
    provider: auto
    labels: Linux,ARM64,runski-linux-arm64,runski-rust
    min-idle: '1'
    fallback: ubuntu-latest
    capacity: ${{ vars.RUNSKI_CAPACITY || '{}' }}
    discovery-key: ${{ secrets.RUNSKI_DISCOVERY_KEY }}
```

Supplying either nonempty input selects signed discovery exclusively.
The `'{}'` default above keeps that behavior if the variable and secret
are both missing. With both inputs empty the original direct API path
remains available. Forced `github` skips both paths.

Signed discovery accepts only repository scope and exactly the label
set above or `macOS,ARM64,runski-macos-arm64,runski-rust`. The action
adds `self-hosted` automatically. The coordinator signs the exact
repository name, Unix timestamp and both idle counts. Snapshots more than
180 seconds old or over 15 seconds in the future are rejected. Invalid,
incomplete or stale data triggers hosted fallback in `auto` and fails in
strict mode. Even with a zero minimum, a positive idle count is necessary.
These counts can change before dispatch.

The 32-byte signing key must be unique per repository. Restrict it to
the trusted coordinator and trusted workflow steps. Anyone with it can
sign an availability report for that repository. It grants no direct
GitHub API or worker access. Keep the key out of untrusted workflows and
never store it in an Actions variable.

## Access and trust

The default `github.token` often lacks runner-list permissions. Use a narrowly
scoped GitHub App installation token or fine-grained token for discovery.
For `repo` scope, GitHub requires [repository Administration read](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-a-repository).
For `org`, it requires [organization Self-hosted runners read](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-an-organization).
Organization inventory can include runners restricted to other repositories
or workflows. Scope a dedicated label to an accessible runner group and
verify its repository and workflow allowlists before using `org`.

Keep the selector and its credentials in a trusted workflow. Use GitHub
runner-group restrictions and [protected environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)
where appropriate. Force `github` and withhold the discovery token on untrusted
events. A condition in editable workflow YAML alone cannot protect your
runners from untrusted code. Do not use a privileged workflow to run
unreviewed pull request code. Use a separate trusted policy for signing and
deployment. Set an explicit provider for jobs with mandatory isolation.

## Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `provider` | `auto` | Provider switch above. |
| `labels` | `runski` | Comma-separated labels. Every label and `self-hosted` must be present on each matching registration, ignoring case. |
| `fallback` | `macos-latest` | Hosted label or JSON array of hosted labels. Supply a target available to the repository. |
| `require-idle` | `false` | `true` requires at least one idle slot. Default allows a busy online pool to queue work. |
| `min-idle` | `0` | Minimum number of idle matching registrations. A positive value implies `require-idle`. |
| `scope` | `repo` | `repo` or `org` inventory, using GitHub's repository or owner context. |
| `token` | `github.token` | Runner-list read token for direct API discovery. |
| `capacity` | Empty | JSON snapshot from the coordinator. |
| `discovery-key` | Empty | Shared 64-character lowercase hex signing key for the snapshot. |

A slot is a registration, not a physical Mac. Counts combine compatible slots
across machines. Labels are cumulative. You cannot satisfy them by combining
different capabilities on separate machines. Use a specific capability label
and size the slot count to the machine's CPU and memory budget.

When idle capacity is required the picker refreshes a positive decision once.
This narrows the race between inspection and dispatch. The API provides a
snapshot only. GitHub [routes the jobs](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/use-in-a-workflow).
It does not reserve capacity for future shards. If a Studio goes offline or
another workflow takes the slots later, the job can queue. Cancel and rerun
with `CI_PROVIDER=github` if necessary. Consider a workflow concurrency group
for competing runs that share a pool.

## Outputs and diagnosis

| Output | Meaning |
| --- | --- |
| `runs-on` | JSON label array for `fromJSON()`. |
| `self-hosted` | `true` for Runski, `false` for hosted. |
| `runner` | Representative matching runner name, preferring idle, or empty. Always empty in signed mode. GitHub makes the actual assignment. Treat the name as data. |
| `provider` | Selected provider, `github` or `runski`. |
| `online`, `idle` | Matching online and idle slot counts. Signed mode reports idle for both as a lower bound on online capacity. Both are zero if discovery was skipped or failed. |
| `reason` | Decision or discovery status below. |

* `forced-github`, `selected`, `offline`, `busy` and `insufficient-capacity` are
  normal routing decisions. `offline` includes zero compatible registrations.
* `missing-token`, `permission-denied` and `not-found-or-denied` warrant
  checking credentials and inventory scope. A 404 can mask denied access.
* `rate-limited`, `api-error`, `invalid-response` and `inventory-changed`
  indicate incomplete discovery. The action discards partial listings.
* `invalid-snapshot`, `incomplete-snapshot`, `stale-snapshot` and
  `unsupported-pool` indicate that signed capacity cannot be used.
* Discovery failures emit warnings. Strict selection and invalid input fail
  without emitting a target. Logs omit API bodies, tokens and runner names.

Run `bash actions/pick-runner/test.sh` for an offline smoke test and simulated
API tests. Publish the complete action directory together, including `pick.py`.
