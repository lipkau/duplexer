#!/usr/bin/env bash
# Starts the image and checks that it answers and stops cleanly: tests/smoke.sh <image>
set -euo pipefail

image=${1:?usage: tests/smoke.sh <image>}
container=$(docker run --detach --health-interval 1s "$image")
trap 'docker rm --force --volumes "$container" >/dev/null' EXIT

fail() {
  echo "FAILED: $1" >&2
  docker logs "$container" >&2
  exit 1
}

for _ in {1..30}; do
  health=$(docker inspect --format '{{.State.Health.Status}}' "$container")
  [[ $health == healthy ]] && break
  sleep 1
done
[[ $health == healthy ]] || fail "the image's health check does not pass"

# Docker kills a container that ignores the stop signal for 10 seconds; it then exits with 137.
docker stop "$container" >/dev/null
code=$(docker inspect --format '{{.State.ExitCode}}' "$container")
[[ $code == 0 ]] || fail "it exits with $code when Docker stops it"
echo "smoke test passed"
