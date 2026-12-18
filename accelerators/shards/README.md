# Parallel test shards

Use this composite action inside one disposable Runski Linux job. The build runs once in the checkout while Docker prepares the test image and optional PostgreSQL instances. A slice starts when its service is ready and the build has succeeded. One failing test slice leaves its siblings running. The action waits for every slice and reports a failure if any slice fails.

Run only reviewed plans on trusted revisions. Both commands are executable Bash, and the job user has Docker access inside the guest. Keep registration credentials and discovery tokens out of this step. Use `persist-credentials: false` for checkout. Pin the action and images to reviewed revisions in production.

```yaml
- uses: looskis/runski/accelerators/shards@REVIEWED_COMMIT_SHA
  with:
    output: ${{ runner.temp }}/shard-results
    plan: |
      {
        "build": "cargo nextest archive --locked --workspace --archive-file \"$RUNSKI_BUNDLE/tests.tar.zst\" && cargo test --locked --workspace --doc",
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

## Plan

- `build` must populate the existing `$RUNSKI_BUNDLE` directory. Place any helper executables there and preserve their executable bits. Include unpartitioned checks such as doctests in the build if your suite needs them.
- `test` runs once per slice, with the bundle mounted read-only. Use the variable named by `partitionEnv` in the command or in the called test script. Runski passes every `slice:i/N` exactly once, starting at 1. The test script is responsible for honoring the partition and preserving the suite's checks and filters. Both commands run with Bash `-euo pipefail`.
- `shards` ranges from 1 to 64. Set `workers.min` and `workers.max` per slice. The total `workers.budget` must fit those bounds. These three worker settings accept positive integers up to 4096. Each slice starts at the minimum. Each extra slot goes to the uncapped slice with the largest weight divided by its current slots. Ties go to the lower slice number. Optional `weights` are positive integers in slice order, for example previous test durations. Omitting them gives equal weight. The example assigns 4, 3 and 2 to `NEXTEST_TEST_THREADS`. This controls test concurrency. CPU affinity stays unchanged.
- Omit `postgres` for tests without a database. Each service uses an official PostgreSQL-compatible image, a random password, its own 4 GiB tmpfs and a loopback listener inside that slice's network namespace. The service exposes no host port. Read the connection string from the variable named by `urlEnv`. Never use a persistent data directory here. Durability settings are disabled for disposable fixtures. Startup requires a successful authenticated TCP query.
- Set `output` to a new directory to save `report.json`. The report includes build status, each slice's worker count, status, and timings in seconds from launch. The command returns the build failure or the first failing slice's status in slice order. Infrastructure and cleanup errors also fail the action.

## Runtime

Use a non-root job user with local Docker access, Python 3.10+, Bash, Git and tar. The Rust guest profile supplies the build tools. The default `guestTools: true` expects an Ubuntu guest and a matching merged-/usr test image. It mounts guest `/usr`, CA certificates, alternatives, and installed Rust tools and dependency caches read-only. Set `CARGO_HOME` on the whole action step for a custom cache. Installed toolchains honor `RUSTUP_TOOLCHAIN` from the build step. Use `guestTools: false` with a self-contained test image containing Bash, tar and all runtime dependencies. Arbitrary workflow environment variables are not forwarded to the test container.

Each non-root test runs with a private home, npm cache, 2 GiB temporary filesystem and 8 GiB tmpfs checkout at the original absolute build path. This preserves compiled manifest paths. Runski snapshots tracked files before the archive build. Initialize needed submodules before this step. Untracked files, Git metadata and build outputs are excluded. Place generated inputs in the bundle. The tmpfs sizes are limits, and the guest must have sufficient memory for the concurrent working sets. Containers and their volumes are removed when slices finish, including on archive failure and handled termination signals.

Run the tests from the Runski repository root. The integration test starts local Docker containers using `postgres:15`.

```sh
python3 -I -B accelerators/shards/test_shards.py
RUNSKI_SHARD_INTEGRATION=1 python3 -I -B accelerators/shards/test_shards.py
```
