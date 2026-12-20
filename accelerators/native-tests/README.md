# Concurrent native Rust tests

Use this opt-in action on a disposable macOS or Linux guest with Python 3.9+
and a native stable Rust toolchain. It is suitable for independent Rust
libtest binaries that can safely share one machine. Each binary runs in its
own Cargo package directory. Tests that need exclusive access to devices,
shared databases, files, or fixed ports require isolation or a serial plan.
Use trusted code only. Keep credentials out of the job.

```yaml
- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0
  with:
    persist-credentials: false
- uses: looskis/runski/accelerators/native-tests@REVIEWED_COMMIT_SHA
  with:
    jobs: '3'
    test-threads: '4'
    first: |
      process_contract
      startup
    report: ${{ runner.temp }}/native.json
```

The build is `cargo test --locked --workspace --all-targets --no-run`.
Only the optional JSON array `cargo-args` can extend it, with Cargo feature
flags such as `["--features", "sample/extended"]`. Set the toolchain, compiler
wrapper and Cargo build parallelism in advance. Use the normal workspace
root, or set `working-directory` to the root of a separate Cargo workspace.
The optional `first` list accepts target names in expected longest-first
order. Dashes and underscores compare equally. Unmatched hints do nothing.
Every discovered executable runs once unless explicitly partitioned below. A pool of three binaries at four
threads each can execute twelve tests at a time, in addition to any threads
the tests create themselves.

`alongside` may name a trusted executable script relative to the selected
workspace. It starts when the action starts. The runner waits for its
completion even on Cargo failure. The script runs directly, with no shell
interpolation or arguments. It inherits the job environment. Use an
independent build tree, avoid modifying shared inputs, and handle failures
inside the script. A failure in either branch fails the action.

## Optional scheduling

For example, to split two independent targets, add these
inputs under `with`. The CLI equivalents are `--overlap`, `--history PATH`,
`--split ID` (repeatable), and `--shards N`.

```yaml
overlap: 'true'
history: ci/native-times.json
split: |
  example/test/process_contract
  example/bin/example
shards: '3'
```

The history file contains reviewed durations in seconds and optional
shard caps. Use target IDs from the report and case IDs from the inventory.

```json
{
  "targets": {"example/test/process_contract": 120, "example/bin/example": 80},
  "cases": {"example/test/process_contract::retry_budget": 60},
  "shard_caps": {"example/bin/example": 2}
}
```

Use the elapsed time from a complete unpartitioned run for each target.
Give known long cases their own estimates. The scheduler gives explicit
`first` entries precedence over historical times when work is waiting.
A missing, invalid or stale estimate never removes a test. To change the
hints, edit the file after comparing successful runs on comparable machines.

`split` is a newline-separated list. A bare target name matches every
target with that name, treating dashes and underscores as equivalent.
Prefer full package/kind/name IDs to limit the opt-in to one target.
An optional `shard_caps` map uses exact target IDs and integers from 1 to
256. Each cap can only reduce the global `shards` limit. The example allows
up to three groups for the integration target and two for the binary.
A cap of one keeps a target whole. A cap alone cannot opt in a target or
replace timing evidence. Invalid caps invalidate the entire history file.
The planner also limits groups to the number of runnable cases and
one group per 20 seconds of estimated work rounded up. It assigns long
cases first and balances remaining work across groups. Without timing
evidence, or when exact filters are too large, the target runs whole.
Each group consumes one of the shared `jobs` slots. Use this only when
cases tolerate concurrent copies of the same executable. Shards run the
same live inventory with exact filters, including every ignored case
once in the accounting. A changed status, duplicate, missing case, or
unexpected number of filtered cases fails the run.

`overlap` starts listing and running binaries as Cargo reports them.
Integration tests wait for Cargo to report the package's enabled
application binaries too. An unsuccessful or incomplete build fails the
job even if some tests have already passed. Use this mode only if tests
can run while unrelated artifacts are still being built. Inventory-only
mode always waits for the complete build.

## CLI and reports

```sh
python3 -I -B /path/to/accelerators/native-tests/run.py \
  --jobs 3 --test-threads 4 --first process_contract \
  --alongside scripts/offline-checks.sh --report "$RUNNER_TEMP/native.json" \
  -- --features sample/extended
```

Use a new report filename in an existing directory. The report provides
`exit`, wall time `elapsed_s`, Cargo and test time `tests_s`, and optional
`alongside` status and duration. On a successful build, `build_s` includes
discovery. Each row in `targets` has a stable package/kind/target ID, exit
code and elapsed time from the first group starting to the last group
finishing. `shards` lists each process's start offset, run time and case
counts. With overlap enabled a start offset can be less than `build_s`.
Target timings include any queue gaps between groups and can overlap.

The runner enumerates each binary's full list and its ignored subset using
libtest list mode before executing default tests. It reconciles names,
statuses and totals, including zero-test targets. It rejects missing or
repeated results, unexpected skips, incorrect filter counts, inconsistent summaries
and nonzero exits. Ignored cases are only listed. Failed tests leave their
siblings running. Interruption cancels active process groups.

`inventory.selected`, `inventory.ignored` and `inventory.passed` contain sorted
test IDs. The SHA-256 digest covers the JSON pair of selected and ignored
lists with compact separators and ASCII escapes. Always require a successful
process and `exit == 0` before consuming results. The CLI's `--inventory-only`
mode builds and lists targets without running tests. It rejects `--alongside`
and returns an empty passed list. To compare schedules, use the same source,
features and toolchain, check the digest, and compare actual passing IDs.

## Boundaries

- The runner expects standard libtest output, as exercised with Rust 1.95.
  Custom harnesses, benchmark cases and user-supplied test filters are unsupported.
  Python before 3.11 conservatively rejects manifests that mention harness
  settings or escaped Unicode keys. Cargo controls feature-gated targets.
- Use native builds with no target runner or cross-target configuration.
  The process inherits the caller's environment and sets Cargo package
  metadata and native runtime library paths. Explicitly export any custom
  runtime variables the suite needs. Cargo-only runtime hooks or build-script
  overrides may require a dedicated workflow.
- As with Cargo's all-targets build, schedule doctests separately if required.
  Validate a new workspace with a serial baseline before adopting this plan.

Run `python3 -I -B -m unittest discover -s accelerators/native-tests`.
The integration cases use a temporary offline Rust workspace with no
dependencies and automatically skip when the Rust toolchain is unavailable.
