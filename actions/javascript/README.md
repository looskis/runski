# Runski JavaScript for GitHub Actions

[Install Runski CI](https://github.com/apps/runski-ci/installations/new) for a GitHub organization and select your repository. A job calling [javascript.yml](../../.github/workflows/javascript.yml) splits independent targets, starts one disposable Linux ARM64 guest per slot and publishes a single **JS verified** check.

Save this example under `.github/workflows/javascript.yml` on the calling repository. It needs read-only checkout access. No secrets are forwarded.

```yaml
name: JavaScript
on: [workflow_dispatch]
permissions:
  contents: read
jobs:
  build:
    uses: looskis/runski/.github/workflows/javascript.yml@c45370036fb963856a49167731d13d9189cfaa31
    with:
      command: pnpm turbo build
      workers: auto
```

The release tag is `javascript-v1`. Pin the full commit for repeatable deployments. Call once per workflow run to keep result names unique. Re-run all jobs after a failure.

## Capacity and inputs

- `command` defaults to `auto`. A checked-in plan takes priority, then the root build or test script. Recognized commands include `turbo run build`, `nx run-many --target=build`, `tsc -b`, `vitest run`, `jest` and `playwright test`. A package script with extra arguments or hooks runs intact on one machine. Use a package script for custom builds. Inline shell expressions are rejected.
- `workers` is a string. Use `auto` or `'1'` through `'4'`. Automatic sizing selects one slot on ordinary standard installations and up to four for the operator organization, the approved large profile or hosted validation. A connected build component stays on one runner. Native test shards need identical test discovery and enough test files on every runner.
- `profile` defaults to `standard` with 4 vCPUs. `large` requests 10 vCPUs per slot and requires a repository grant. An unapproved large job stays queued. The `github` profile runs the same workflow on GitHub-hosted x64 Linux for validation and may incur GitHub charges. The plan and verification jobs always use GitHub-hosted Ubuntu.
- `benchmark: true` adds a one-slot reference job before the parallel jobs. The verifier rejects missing, duplicate or changed results. Benchmark builds need independent, reproducible output directories. Test comparisons require unique passing identities without skips or retries.
- Standard installations have one concurrent job and eight starts per UTC day. Requesting more slots does not increase the limit. Approved parallel installations support four concurrent large jobs and 24 starts per UTC day, subject to the shared pool limit. Check [preview limits](../../docs/GITHUB-APP.md) before running a matrix. A four-way benchmark uses five starts.

## Project setup

Use a committed npm lockfile, or pin pnpm or Bun with an exact `packageManager` version and its lockfile. Workers install dependencies in each disposable guest. Turbo and Nx also need an install for graph discovery. Scripts run with repository code privileges. Use only trusted dependencies and projects within the [network and storage limits](../../docs/GITHUB-APP.md). Supply any required browser, service or Bazel executable through your project. The image has Node 22 and npm.

A plain TypeScript solution with independent leaf references is recognized automatically. For other workspaces commit a complete `.github/runski/javascript.json` graph. Use package names for npm or pnpm workspaces, project paths for TypeScript or concrete Bazel labels. The build scripts control bundler flags. For example, these three packages can use two workers because the UI package and its consumer stay together.

```json
{
  "tool": "vite",
  "targets": [
    {"id": "ui", "needs": [], "outputs": ["packages/ui/dist"]},
    {"id": "admin", "needs": ["ui"], "outputs": ["apps/admin/dist"]},
    {"id": "docs", "needs": [], "outputs": ["apps/docs/dist"]}
  ]
}
```

Valid workspace tools include `pnpm`, `vite`, `rolldown`, `esbuild`, `webpack`, `rspack`, `next`, `turbopack`, `metro` and `expo`. Turbo and Nx discover their own task graphs. For unscoped packages in `apps` use a plan such as `{"tool":"turbo","outputs":["apps/{target}/dist"]}`. Optional `estimates` map task IDs to measured milliseconds. Unknown prerequisites and dependency cycles fail planning. One coupled bundle stays on a single machine.

Outputs must be non-hidden relative directories containing regular files. Publish only intended build products. Avoid credentials, symlinks and shared outputs. Each job uploads a one-day artifact named `runski-js-<run>-<attempt>-<slot>` with a receipt and any declared files under `files/`. The result job validates the revision, task coverage, file hashes and collisions. Deploy only after **JS verified** succeeds. The workflow never deploys a site.

## Optional measured recommendations

[Runski Optimize](https://github.com/apps/runski-optimize) is a separate installation. It requires Actions read and repository-wide Contents, Workflows and Pull requests write access for selected repositories. Grant it only for repositories you intend to optimize.

To opt in on a selected repository with a `main` default branch, copy [benchmark.yml](benchmark.yml) exactly to `.github/workflows/runski-js-benchmark.yml`. For an approved large installation change only `profile: standard` to `profile: large`. You may use two or three workers by changing the quoted worker count. Keep the pinned workflow and the other fields unchanged.

Set the repository variable `RUNSKI_JS_OPTIMIZE=true` for the first three scheduled runs or dispatch the benchmark manually on main. Each run spends one start plus the chosen number of workers. Three four-way comparisons need fifteen starts, so spread them across days where necessary. Keep the revision stable for the comparisons. A scheduled run after the first three workflow runs skips the benchmark. The service reads GitHub workflow records and timings. It never clones or executes your repository on the coordinator.

After three matching successful comparisons that meet the performance threshold, Optimize can open a draft companion workflow. Review its timings, permissions, target coverage and costs. Existing checks continue unchanged. Disable scheduling by clearing the variable. Remove the benchmark workflow to end the opt-in. No optimizer proposal is automatically merged.

### Optional monthly comparisons

Use this option if your repository can run four slots concurrently and has four or more independent targets or test shards. A single-slot installation cannot demonstrate a parallel win. Existing capped trials keep their original schedule.

1. Copy [periodic.yml](periodic.yml) to `.github/workflows/runski-js-benchmark.yml` on `main`, replacing the capped template if present. The only supported edit is changing `profile: standard` to `profile: large` with an approved grant.
2. Set the repository variable `RUNSKI_JS_OPTIMIZE` to `periodic`. GitHub [schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) two workers at 06:23 UTC and four workers at 14:23 UTC on days 1–3 of each month. Each comparison runs a one-worker reference first. For manual trials, dispatch three times at each size on the same main commit.
3. Budget up to **8 Runski starts per scheduled day, 24 per full month of scheduled comparisons**. Extra manual dispatches consume more starts. A GitHub-hosted job with Contents and Pull requests read access skips benchmarks if the companion already exists or this recipe has a previous PR, even a closed one. GitHub-hosted checks, planning, verification and storage may incur charges. The schedule keeps running independently of the app, so clear the variable to stop scheduled comparisons and remove the workflow when withdrawing.

### When a draft is worth reviewing

Optimize checks the most recent three capped or six recurring comparisons. All must be successful first attempts on the current main commit within 14 days. They must show separate guests, real overlap between workers and verified matching results. Missing or failed comparisons block a draft until a fresh complete set qualifies.

Each qualifying worker count must beat the reference by **at least 10% and five seconds in all three runs**. Parallel time includes planning, queueing for workers, uploads and verification. The reference excludes queue time. Within 2% of the fastest qualifying median, Optimize prefers the lower median total worker time. Worker time sums the parallel jobs and does not predict the bill.

The draft links the measurements and proposes one manual `.github/workflows/runski-js.yml` workflow. It leaves existing CI alone. A previous proposal prevents a second draft for the same recipe. If no option qualifies, the next monthly batch can try again while scheduling remains enabled.
