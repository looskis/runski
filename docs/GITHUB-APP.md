<img src="brand/runski-github.png" alt="Runski running hare" width="96" height="96">

# Runski CI on GitHub

[Runski CI](https://github.com/apps/runski-ci) is the GitHub App for the
managed runner preview. **Installing it alone does not start builds.**
Keep your existing workflows unchanged until your organization has a
configured runner pool.

Running your own Macs? Skip the app and follow the [single Mac setup](../README.md#install)
or the [fleet guide](FLEET.md).

## Connect a repository

1. Ask an organization owner to open [Install Runski CI](https://github.com/apps/runski-ci/installations/new)
   and choose the organization that owns the repository.
2. Choose **Only select repositories** and select the repositories in the preview.
3. Review the permissions below and confirm the installation. Leave your
   existing `runs-on` values in place while the pool is being configured.

| Scope | Access | Purpose |
| --- | --- | --- |
| Repository metadata | Read | Identify repositories covered by the installation. |
| Repository Actions | Read | Find queued jobs and read their runner labels. |
| Organization self-hosted runners | Read and write | Inspect runner groups and register single-use runners. |

Repository selection limits repository access. The permission to manage
self-hosted runners applies to the organization. The app requests neither
repository contents access nor permission to edit workflows.

## Try one job

Once the pool is ready, change `runs-on` for one trusted job. Choose the
label that matches your pool.

| Environment | Job setting |
| --- | --- |
| Linux on ARM64 | `runs-on: runski-linux-arm64` |
| macOS on Apple Silicon | `runs-on: runski-macos-arm64` |

The preview accepts one of these labels, optionally with `self-hosted`.
Extra labels such as `runski-rust` are outside the preview. Check the job
in GitHub Actions to confirm which runner picked it up. If it stays queued,
cancel the run, restore its previous label and start a new run.

See [Switch providers](../README.md#switch-providers) for self-hosted options.
