# Parallel Rust lint

Use this action on a trusted checkout with Bash, Python 3.9+, Cargo, Clippy
and rustdoc. Replace the three placeholders with reviewed commit and file
hashes. Keep the pins in workflow configuration and review the shell setup
and dispatch as well as the function before updating them. Computing the
pins in the job would defeat the change check.

```yaml
- uses: looskis/runski/accelerators/lint@REVIEWED_COMMIT_SHA
  with:
    script: ci/gates.sh
    script-sha256: REVIEWED_SHELL_SHA256
    function: checks
    policy: ci/probe.py
    policy-sha256: REVIEWED_PYTHON_SHA256
    crate: example
    jobs: '6'
```

The action accepts this function shape with the configured name and policy
path. The default function is `rust_lint`. Run any other required checks in
their own steps. The action verifies the function and runs the commands
directly. It does not evaluate other shell code.

```bash
checks() {
  cargo clippy --locked --workspace --all-targets -- -D warnings
  cargo clippy --locked --workspace --all-targets --release -- -D warnings
  python3 ci/probe.py
  RUSTDOCFLAGS='-D warnings' cargo doc --locked --workspace --no-deps
}
```

Development and release Clippy start together. Rustdoc follows development
Clippy and can overlap release. The Python probe runs last with assertions
enabled, so an offline negative test can reuse both profiles. The probe must
exit nonzero for missing or unexpected diagnostics. All commands must pass
and `target/doc/<crate>/index.html` must exist.

`working-directory` defaults to the checkout. Both file paths are relative
to that workspace. The action sets `CLIPPY_CONF_DIR` to the workspace root,
uses its `target` directory, and runs with niceness increased by 3. Include
architecture and toolchain in any target cache key.

By default both Clippy profiles use `jobs` Cargo workers each. If rustdoc
keeps running long after release Clippy finishes, try moving some of that
capacity to the development profile. Set `jobs: '8'` and `release-jobs: '4'`
to allow eight workers for development Clippy and the subsequent rustdoc
command, and four for release Clippy. The peak stays at twelve, the same
as the six-per-profile default. The policy probe runs last with `jobs`.
Measure the impact on all concurrent builds before keeping the override.

Run tests with `python3 -B -m unittest discover -s accelerators/lint`.
