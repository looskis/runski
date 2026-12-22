# Transfer a CI bundle between Linux jobs on different Macs

This experimental tool copies one opaque file from a Linux build guest to
one fresh Linux test guest on each Mac. It requires a reviewed manual workflow
and [remote Linux fleets](FLEET.md) on a single trusted coordinator. The build
Mac also runs one of the tests. The coordinator handles job assignments and
transfer credentials. The bytes travel directly between the Macs.

## Prepare the hosts

Use two to nine dedicated Apple Silicon Macs. Each needs a working Thunderbolt
Bridge on `bridge0` with one unique IPv4 link-local address, routes to the
other Macs on that interface, Python 3.9+ at `/usr/bin/python3` and system
OpenSSL. Use a chain or another loop-free topology. Allow incoming TCP
connections for the receiver on this private network. The tool makes no
network configuration changes. Keep your SSH control path available
independently of the bridge.

Set up separate producer and consumer pools for the same repository.
For example, use a one-slot producer pool `build` on `mac-a` and a consumer
pool `tests` with one slot per Mac, including `mac-a`. Include each pool's
own name in its labels. Use a separate SSH config with verified host keys.
Keep these files, the coordinator checkout and the GitHub CLI credentials
outside job workspaces. The coordinator needs Actions read access in addition
to its usual fleet permissions.

Run a probe from the coordinator before dispatching a workflow.

```bash
relay=(/usr/bin/python3 -IB tools/relay.py ~/fleet/tests.json
       --source mac-a --ssh-config ~/fleet/ssh.conf)
"${relay[@]}" --probe 64
```

This copies 64 MiB of synthetic data to each of the other Macs, verifies
each digest and removes the temporary files. It needs no runners or GitHub
access. Use a value from 1 to 1024 MiB.

## Connect a workflow

Use trusted code at a reviewed commit on the first attempt of a
`workflow_dispatch` run. Use dedicated labels `self-hosted`, `Linux`, `ARM64`
and the pool name for each job. The producer must run exactly once. The test
matrix must start one independent job per Mac and depend on producer success.
Use a workflow guard so a missing operator cannot accidentally queue this
experiment on unrelated builds.

1. The build guest creates a single regular file, between one byte and 2 GiB,
   in `/tmp`. Have it publish the SHA-256 digest as a GitHub job output.
   Atomically rename the complete file to `/tmp/runski-$GITHUB_RUN_ID-1.out`.
   Wait for the relay's acknowledgement and check its digest before exiting.
   For example, with the finished file in `$BUNDLE`, use this Bash step.

   ```bash
   set -euo pipefail
   umask 077
   base="/tmp/runski-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
   cp "$BUNDLE" "$base.partial"
   digest=$(sha256sum "$base.partial" | cut -d' ' -f1)
   echo "digest=$digest" >> "$GITHUB_OUTPUT"
   mv "$base.partial" "$base.out"
   timeout 150 bash -ec 'until test -f "$1.ack"; do sleep 1; done' _ "$base"
   [[ "$(cat "$base.ack")" == "$digest" ]]
   ```

2. In each consumer guest set `EXPECTED` from the producer's job output.
   Authenticate the complete file before unpacking or using it.

   ```bash
   set -euo pipefail
   [[ "$EXPECTED" =~ ^[0-9a-f]{64}$ ]]
   file="/tmp/runski-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT.in"
   timeout 150 bash -ec 'until test -f "$1"; do sleep 1; done' _ "$file"
   echo "$EXPECTED  $file" | sha256sum -c -
   ```

3. Start the producer fleet, dispatch the reviewed workflow and immediately
   start the relay in parallel with your fleet coordinator. For example,
   given the run ID from the dispatch and the approved commit SHA, run

   ```bash
   "${relay[@]}" --run-id "$RUN_ID" --branch ci-trial --sha "$APPROVED_SHA" \
     --workflow .github/workflows/ci.yml --producer-pool build
   ```

4. Keep the relay running. After the build guest exits, start the consumer
   fleet when the matrix is queued. Wait for the relay and the workflow.
   Check both exit statuses. A transfer error fails this experiment.
   Start a new dispatch for a retry.

## What crosses each boundary

The coordinator checks GitHub's repository, event, branch, workflow, commit,
attempt and active runner assignments against private `.active` fleet leases.
Each Mac checks its private supervisor directory before using Lima to read or
write the fixed file as the unprivileged job user. There are no shared mounts
or host credentials in the guests. The relay never opens an archive on macOS.

Each receiving Mac listens once on its bridge address. SSH carries a fresh
server certificate and a random single-use client token to the source Mac.
The source binds its own bridge address and uses TLS with that receiver's
certificate as the trust anchor. Each receiver verifies the source address,
token, size and digest before acknowledging. The producer's job output lets
each consumer check the file independently of the relay.

The relay needs all Macs and the coordinator to remain reachable. Each host
uses a private temporary directory for one bundle and removes it when its
helper exits normally. A hard crash can leave a `runski-relay-*` directory
in the operator account's temporary directory. Inspect it after confirming
the helper has stopped. The relay has a one-hour host limit and waits up to
45 minutes for the producer file and 10 minutes for each set of assignments.
It handles at most 100 jobs in a run. It does not support reruns, cache reuse,
or retrieving a bundle after the helpers exit.
