# Rust job profiles on macOS

A runner operator can supply Cargo defaults for selected trusted branch jobs.
No profile is enabled on a fresh runner. A missing profile leaves the normal
job environment unchanged. A malformed or insecure profile fails job setup
for eligible events.

Place `profile.json` in the runner home, normally `~/.runski`. The profile is
read on each job. Use a regular file owned by root or the runner user, mode
0600 or 0400, up to 64 KiB. Never obtain the file or its hook from a workflow
checkout. Keep the runner home private.

```json
{
  "version": 1,
  "rules": [
    {
      "repository": "acme/app",
      "ref": "refs/heads/main",
      "workflow": ".github/workflows/ci.yml",
      "job": "build",
      "cargoJobs": 8,
      "testThreads": 4,
      "incremental": false,
      "devDebug": 0,
      "testDebug": 0,
      "cache": true
    }
  ]
}
```

The four selectors are required and exact. Use the workflow file path and
job ID, not their display names. Only `push` and `workflow_dispatch` events
on the specified branch qualify. Pull request events (including
`pull_request_target`), tags and missing workflow identity get no defaults.
The job's GitHub workflow ref must match the repository, path and branch.
If that field is absent the server's workflow file path and matching
workflow ref are required. Only select jobs whose checkout and inputs
you trust. An approved event can still run untrusted code.

All remaining fields are optional. These defaults apply to top-level shell
steps. Existing host, job, step and file-command environment values take
precedence. The workflow's commands and GitHub expression contexts are
unchanged.

| Setting | Effect |
| --- | --- |
| `cargoJobs` | `CARGO_BUILD_JOBS`, 1–1024 |
| `testThreads` | `RUST_TEST_THREADS`, 1–1024 |
| `incremental` | `CARGO_PROFILE_DEV_INCREMENTAL` and `CARGO_PROFILE_TEST_INCREMENTAL` |
| `devDebug`, `testDebug` | Corresponding `CARGO_PROFILE_*_DEBUG`, 0–2 |
| `cache` | Set `CARGO_TARGET_DIR` to a private persistent target directory |

The target cache lives under the runner home's `cargo-targets/`. Each
digest covers the GitHub server, repository, ref, workflow path, job ID,
event, runner architecture and hook path. Matrix variants of one job can
share a target directory. Cargo manages its own build locks and
fingerprints. Jobs expecting files under a relative `target/` should leave
`cache` off or explicitly set their target directory. Monitor disk usage
and retire old caches when no job is using them. This setting does not
download or upload GitHub cache archives.

## Optional compiler hook

`compilerHook` accepts an absolute path to an operator-installed executable
outside the work directory, owned by root or the runner user, without
group or other write permission. Do not use a symlink. The hook must
implement Cargo's `RUSTC_WORKSPACE_WRAPPER` contract and pass through
unsupported toolchains, profiles and targets safely. No custom compiler
or unstable Rust flags ship with the profile.

Only a literal top-level `cargo build`, `cargo check` or `cargo test`
command in a standard shell with a small allowlist of flags can receive
the hook. For example, `cargo test --locked --workspace` qualifies.
Release, explicit profiles, shell expansions, compound scripts, custom
shells, unknown options and existing wrapper environment variables skip
the hook. No release optimization or assertion flags are overridden.
Use separate jobs for production builds and signing.

These are performance controls. They provide no sandbox between processes
running as the same user. Keep untrusted jobs on isolated disposable
runners. Jobs requesting containers or services must target Linux. The
macOS worker rejects them before it runs user steps.
