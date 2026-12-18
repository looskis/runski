# Local pipelines

Run several dependent tasks on one Mac from a single Actions step or a local
terminal. Runski takes a trusted YAML or JSON file, launches ready tasks up to
a concurrency limit and writes a report. A pipeline can use the tools and
files already present on the host. It needs no runner registration or vault.

## Example

Save the following as `plan.yml` next to a Swift package.

```yaml
version: 1
parallelism: 2
env:
  CI: "true"
tasks:
  build:
    command: [/usr/bin/env, swift, build, -j, "4"]
  metadata:
    command: [/usr/bin/env, swift, --version]
  test:
    needs: [build]
    command: [/usr/bin/env, swift, test, -j, "4"]
    env:
      LANG: en_US.UTF-8
```

Run both commands from that directory.

```bash
runski pipeline --file plan.yml --check
runski pipeline --file plan.yml --output run-001
```

An Actions job can invoke the same CLI from a `run` step on a Mac where
`runski` is on PATH. Give each invocation a fresh output path. GitHub still
controls job placement, permissions, job dependencies and the job timeout.
Tasks in a local plan share the one job and the current working directory.
Choose separate output paths or explicit dependencies for tools that write
to the same locations.

## Plan format

* Use one document with `version: 1`, `parallelism` from 1 through 128 and
  a nonempty `tasks` mapping. Parallelism counts running task processes.
  Each tool may also need its own thread or memory limit.
* Task names start with an ASCII letter or digit. Subsequent characters can
  also be underscores, dots or hyphens. The limit is 128 characters. Names
  must be unique even when compared case-insensitively.
* Each `command` is a nonempty list of strings. Its first element must be an
  absolute executable path. The remaining strings are literal arguments.
  To search PATH, use `/usr/bin/env` as the first element. To run shell code,
  name a shell explicitly and supply its arguments. Quote numbers, booleans
  and other YAML scalars that should be strings.
* Optional `needs` lists the distinct names of prerequisite tasks. Every
  dependency must exist and the graph must be acyclic. A failed task skips
  downstream tasks. Independent branches continue.
* Optional `env` mappings at plan and task level add environment variables.
  Names use ASCII letters, digits and underscores, starting with a letter
  or underscore. Values are literal strings. A task setting overrides a
  plan setting which overrides the inherited process environment.
* `--check` validates syntax and dependencies without creating files or
  launching processes. Executable availability is checked at launch.

## Divide a worker budget

Use the optional `workerPool` to split a fixed number of workers among tasks
that can run multiple threads or processes. Set `weight` on each participating
task to its estimated work, such as its previous runtime in milliseconds at
a common worker count. This example prints each assignment in its task log.

```yaml
version: 1
parallelism: 3
workerPool: {budget: 9, min: 2, max: 4, env: RUNSKI_WORKERS}
tasks:
  first:
    weight: 100
    command: [/usr/bin/printenv, RUNSKI_WORKERS]
  second:
    weight: 60
    command: [/usr/bin/printenv, RUNSKI_WORKERS]
  third:
    weight: 10
    command: [/usr/bin/printenv, RUNSKI_WORKERS]
```

Runski gives each weighted task its minimum, then assigns each remaining
worker to the task with the largest `weight / assigned workers` ratio below
its cap. The lexicographically first task name wins a tie. Here the counts
are 4, 3 and 2. They remain fixed for the whole plan, even if dependencies
or `parallelism` keep some tasks from running together.

The tool must use the assigned count. For example, pass an environment
variable your tool already reads or run a script that passes
`"$RUNSKI_WORKERS"` to its worker flag. Runski only injects the named
variable into weighted tasks. A plan or weighted task may not also set it
in its own `env` mapping. Other tasks keep their normal environment.

All four pool fields are required. Use decimal integers from 1 to 4096
for `min`, `max` and `budget` and from 1 to 2147483647 for each weight.
At least one task must participate. With N weighted tasks, the budget must
be between N × `min` and N × `max`, inclusive.

## Outputs and interruption

The output directory must be new and its parent must already exist.
Runski creates it with mode 0700. Each launched task has a combined stdout
and stderr log named `<task>.log`. The CLI prints task names, outcomes and
durations only. A nonzero task exit, a launch failure or cancellation fails
the pipeline. On SIGINT or SIGTERM, Runski stops scheduling, signals the
running process groups and escalates to SIGKILL after one second.

`report.json` records `version`, `success`, `elapsed_s` and a `tasks` mapping.
Each task records `status` (`success`, `failure`, `skipped` or `cancelled`).
Tasks that started also record `start_s`, `end_s` and `duration_s`. Times are
monotonic seconds relative to pipeline start. `exit` records a completed
process's exit code or 128 plus its terminating signal. An `error` describes
a launch problem. Skipped tasks have no process, log or timing fields.

## Trust boundary

Only run reviewed plans and programs. They have the caller's privileges
and inherit the caller's environment. A pipeline provides scheduling, with
no sandbox or automatic log redaction. Keep credentials out of command
arguments and plans. Treat raw log files as private, especially when
running inside an Actions job. Use an isolated environment for untrusted
code. Jobs that start detached services or remote processes must arrange
their own cleanup.
