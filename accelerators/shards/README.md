# Parallel test shards

Use this composite action inside one disposable Runski Linux job. The build runs once in the checkout while Docker prepares the test image and optional PostgreSQL instances. A slice starts when its service is ready and both the build and any input preparation have succeeded. One failing test slice leaves its siblings running. The action waits for every slice and reports a failure if any slice fails.

Run only reviewed plans on trusted revisions. All commands run with Bash `-euo pipefail`, and the job user has Docker access inside the guest. Keep registration credentials and discovery tokens out of this step. Use `persist-credentials: false` for checkout. Pin the action and images to reviewed revisions in production.

```yaml
- uses: looskis/runski/accelerators/shards@REVIEWED_COMMIT_SHA
  with:
    output: ${{ runner.temp }}/shard-results
    plan: |
      {
        "build": "cargo nextest archive --locked --workspace --archive-file \"$RUNSKI_BUNDLE/tests.tar.zst\"",
        "verify": "cargo test --locked --workspace --doc",
        "test": "cargo-nextest nextest run --archive-file \"$RUNSKI_BUNDLE/tests.tar.zst\" --extract-to \"$PWD\" --partition \"$TEST_SLICE\" --no-fail-fast --retries 0",
        "testImage": "ubuntu:24.04",
        "partitionEnv": "TEST_SLICE",
        "shards": 3,
        "workers": {"budget": 9, "min": 2, "max": 4, "weights": [100, 60, 10]},
        "postgres": {"image": "postgres:15", "user": "fixture", "database": "sample", "urlEnv": "DATABASE_URL"}
      }
```

Replace `REVIEWED_COMMIT_SHA` with the chosen Runski revision. Set `working-directory` to change the source root. The CLI accepts the same JSON in a file.

```sh
python3 -I -B /path/to/accelerators/shards/run.py --plan plan.json --output "$RUNNER_TEMP/shard-results"
```

## Image pulls

All slices in both stages share one pull per missing image. If Docker reports
HTTP 429, TOOMANYREQUESTS or an exceeded data limit, Runski retries the same
reference up to three times after 5, 15 and 40 seconds, with 0–2 seconds of
jitter per wait. An image `public.ecr.aws/docker/library/NAME@sha256:…` has a
copy with the same digest at `mirror.gcr.io/library`. Runski then tries that
copy before each wait. The build continues during backoff. Cancellation
interrupts the wait. Other pull errors and exhausted retries fail the affected
slices. Builds, database startup and tests are never retried by this policy.

## Plan

- `build` must populate the existing `$RUNSKI_BUNDLE` directory. Place any helper executables there and preserve their executable bits. Complete all bundle writes before returning.
- Optional `prepare` runs once alongside the build in a fresh copy of the tracked sources. Populate the empty `$RUNSKI_PREPARED` directory and finish all writes before returning. A failure or an empty output blocks every slice. Omit this key to skip the source copy and extra mount.
- Optional `verify` runs once in the original checkout after a successful build, alongside the slices. Use it for independent checks such as Rust doctests that need the build tree. Runski unsets `RUNSKI_BUNDLE` for this command. Leave the bundle untouched. The action waits for verification and all slices even if one fails.
- `test` runs once per slice, with the bundle mounted read-only. Use the variable named by `partitionEnv` in the command or in the called test script. Runski passes every `slice:i/N` exactly once, starting at 1. The test script is responsible for honoring the partition and preserving the suite's checks and filters.
- `shards` ranges from 1 to 64. Set `workers.min` and `workers.max` per slice. The total `workers.budget` must fit those bounds. These three worker settings accept positive integers up to 4096. Each slice starts at the minimum. Each extra slot goes to the uncapped slice with the largest weight divided by its current slots. Ties go to the lower slice number. Optional `weights` are positive integers in slice order, for example previous test durations. Omitting them gives equal weight. The example assigns 4, 3 and 2 to `NEXTEST_TEST_THREADS`. This controls test concurrency. CPU affinity stays unchanged.
- Omit `postgres` for tests without a database. Each service uses an official PostgreSQL-compatible image, a random password, its own 4 GiB tmpfs and a loopback listener inside that slice's network namespace. The service exposes no host port. Read the connection string from the variable named by `urlEnv`. Never use a persistent data directory here. Durability settings are disabled for disposable fixtures. Startup requires a successful authenticated TCP query. Add other server settings as strings in the optional `settings` object. `"settings": {"jit": "off"}` often helps: planner estimates for small, never analyzed test tables can start a compilation that takes longer than the query.
- Set `output` to a new directory to save `report.json`. The report includes build status, each slice's worker count, status, and timings in seconds from launch. When configured, `prepare` and `verify` report their exit status and timings. Verification runs independently of preparation and reports a skipped reason if the build failed. The command returns the first failure in order of build, preparation, verification, then slice number. Infrastructure and cleanup errors also fail the action.

### Preparing shared inputs

For example, use these fields in a plan to populate an npm cache while compiling and give each slice its own writable copy. Each slice still installs dependencies from the lockfile.

```json
{
  "prepare": "npm ci --ignore-scripts --cache \"$RUNSKI_PREPARED\"",
  "test": "cp -R \"$RUNSKI_PREPARED/.\" \"$npm_config_cache/\"; npm ci --ignore-scripts --prefer-offline; npm test"
}
```

Preparation runs as the job user with a private `HOME` and `TMPDIR`. It inherits only `PATH` from the workflow environment. Use trusted commands and keep credentials out of the output. Each test container receives `RUNSKI_PREPARED=/runski/prepared` with the directory mounted read-only. The build and verification commands have no `RUNSKI_PREPARED` variable. Prepared files last only for the current job.

`staged.py --fast-archive` uses zstd level -3 without long-distance
matching for disposable archives shared only inside the job. Use this
when storage is plentiful and packing time matters. Both phases keep
the same selectors and independent inventory check. The default keeps
level 1 with long-distance matching.

## Adaptive nextest schedules

The default preserves fixed worker weights. To measure or tune a suite, use the standard
nextest console output with one complete summary per slice. The history path never changes
the set of tests, partition arguments, retry settings or result checks.

- `inventory: 'true'` verifies the PASS ordinals, totals and full summary for every
  slice. Each exact `<binary-id> <test-name>` must occur only once across the run.
  A successful report includes `inventory.count` and `inventory.sha256`, computed over
  the sorted IDs, each followed by a newline. Compare the digest and count against a
  known full run when benchmarking the same revision. A valid summary alone cannot
  detect a test filtered out by the caller.
- For cross-job history, use `cache: read-write` on trusted private push builds and
  `cache: read-only` on internal pull requests. Use a different `cache-scope` per
  suite and partition scheme. The action caches a small timing file containing
  test identities and durations. Avoid secrets in test names. The cache is optional,
  and its contents are validated before scheduling. The `history-hit` action output
  indicates a restore. The `adaptive` field in the report describes what was applied.
- For manual use, supply `--history /absolute/path/history.json` to the CLI or
  `history: ${{ runner.temp }}/timings/history.json` to the action with caching off.
  Keep this private file outside the checkout. Both modes enable inventory verification.
  The first run uses the supplied worker settings and writes new timings only on success.
  Missing, malformed or differently partitioned history falls back to the plan.
- For a nextest archive named `tests.tar.zst`, add `"nextestArchive": "tests.tar.zst"`
  to the JSON plan. This optional hint enables membership checks for the `ci` profile.
  Runski reads only the two leading metadata entries using zstd and invokes
  `cargo-nextest nextest list` against the existing build tree. One listing checks
  the inventory and first slice. If either differs, Runski asks nextest to remap
  the remaining slices and joins timings by exact ID. New cases use the mean of the
  matching timings. Failed listings, inconsistent partitions or less than half
  overlap retain the original worker allocation. Keep the build tree available
  until the build step completes. Without this hint, weights follow historical slices.
- The sum of measured case durations in each slice becomes its weight. The existing
  worker budget, per-slice minimum and maximum stay in effect. The scheduler also
  appends exact `test(=name)` priority hints for long-running cases to the end of
  `$RUNSKI_BUNDLE/priorities.toml`. Existing overrides stay first. The test command
  must load that file with the `ci` profile to use the hints, for example
  `--profile ci --tool-config-file "timing:$RUNSKI_BUNDLE/priorities.toml"`.
  Only simple test identifiers with durations of five seconds or more can contribute
  to priority hints, up to three per worker and 16 per slice. Other cases retain
  their normal schedule.

To seed a trusted history from a full, successful Runski job log, use the following command.
The importer accepts the per-line GitHub timestamps and strips ANSI colors.

```sh
python3 -I -B accelerators/shards/history.py --log /path/to/job.log \
  --shards 3 --history /path/to/timings/history.json
```

## Staged Rust test builds

For workspaces with long-running integration tests, start those suites while
Cargo builds the other targets. Add an `early` group and use the bundled helper
to partition the workspace by integration target name. Both groups use the
same test command, image and service configuration. Replace these fields
in the example plan above.

```json
{
  "early": {"shards": 2, "workers": {"budget": 4, "min": 2, "max": 2}},
  "shards": 4,
  "workers": {"budget": 12, "min": 2, "max": 4},
  "nextestArchive": "tests.tar.zst",
  "build": "python3 -I -B \"$GITHUB_ACTION_PATH/staged.py\" \"$RUNSKI_PHASE\" \"$RUNSKI_BUNDLE/tests.tar.zst\" long_running another_suite",
  "verify": "cargo test --locked --workspace --doc",
  "test": "cargo-nextest nextest run --profile ci --archive-file \"$RUNSKI_BUNDLE/tests.tar.zst\" --extract-to \"$PWD\" --partition \"$TEST_SLICE\" --no-fail-fast --retries 0"
}
```

- Use a locked workspace with a nextest `ci` profile. The helper uses exact,
  unique integration target names from Cargo metadata. It puts all other
  integration tests, library and binary tests in the remaining archive.
  Unsupported targets, additional default filters and missing requested
  names fail the job. Only ignored cases may be excluded.
- The top-level worker budget applies to the remaining group. In this example
  the two groups can run 16 test workers and six services at once. Both have
  independent bundles, partition numbers and optional preparation. Their
  builds run sequentially in the same checkout. The first group starts
  running tests when its archive is ready. The second build starts then too.
  The single verification runs alongside the second group.
- The action always requires complete per-slice nextest summaries and compares
  their combined passing IDs against a separate unfiltered workspace listing
  for the same profile. A duplicate, missing or unexpected ID fails the job.
  On success, the report has `early` and `remaining` reports plus a combined
  `inventory`. Each group's timings are relative to its own launch.
- Keep the same history scope when migrating the same suite and total slice
  count. Combined timings are saved
  in group order only after the independent inventory check succeeds.

## Runtime

Use a non-root job user with local Docker access, Python 3.10+, Bash, Git and tar. The Rust guest profile supplies the build tools. The default `guestTools: true` expects an Ubuntu guest and a matching merged-/usr test image. It mounts guest `/usr`, CA certificates, alternatives, and installed Rust tools and dependency caches read-only. Set `CARGO_HOME` on the whole action step for a custom cache. Installed toolchains honor `RUSTUP_TOOLCHAIN` from the build step. Use `guestTools: false` with a self-contained test image containing Bash, tar and all runtime dependencies. Arbitrary workflow environment variables are not forwarded to the test container.

Each non-root test runs with a private home, npm cache, 2 GiB temporary filesystem and 8 GiB tmpfs checkout at the original absolute build path. This preserves compiled manifest paths. Runski snapshots tracked files before the archive build. Initialize needed submodules before this step. Untracked files, Git metadata and build outputs are excluded. Place generated inputs in the bundle. The tmpfs sizes are limits, and the guest must have sufficient memory for the concurrent working sets. Containers and their volumes are removed when slices finish, including on archive failure and handled termination signals.

Run the tests from the Runski repository root. The integration test starts local Docker containers using `postgres:15`.

```sh
python3 -I -B accelerators/shards/test_shards.py
python3 -I -B accelerators/shards/test_history.py
python3 -I -B accelerators/shards/test_stages.py
python3 -I -B accelerators/shards/test_staged.py
RUNSKI_SHARD_INTEGRATION=1 python3 -I -B accelerators/shards/test_shards.py
```
