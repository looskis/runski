#!/usr/bin/env bash
set -euo pipefail
# This opt-in step changes binfmt inside a disposable guest. Use only the
# built-in, digest-pinned installer with its fixed target and no bind mounts.
if [[ "$(uname -sm)" != 'Linux aarch64' || "$RUNSKI_RUNNER_ENVIRONMENT" != self-hosted ]]; then
  echo 'Image setup requires a self-hosted Linux ARM64 guest.' >&2
  exit 2
fi
if [[ -n "${DOCKER_HOST:-}" || "$(docker context show)" != default ||
      "$(docker context inspect default --format '{{.Endpoints.docker.Host}}')" != unix:///var/run/docker.sock ]]; then
  echo 'Image setup requires the local default Docker daemon.' >&2
  exit 2
fi

binfmt=tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0
image=moby/buildkit:buildx-stable-1@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c
docker run --rm --privileged "$binfmt" --install amd64 &
installer=$!

# The builder cannot use its own registry mirror until it has started.
# Keep the exact digest on the Docker Hub fallback.
status=0
if docker pull "mirror.gcr.io/$image"; then
  image="mirror.gcr.io/$image"
else
  docker pull "$image" || status=$?
fi
wait "$installer" || status=$?
if (( status )); then exit "$status"; fi
echo "image=$image" >> "$GITHUB_OUTPUT"
