#!/usr/bin/env bash
# Check or preserve the exact images used by running Compose services before a build.
set -euo pipefail

cd "$(dirname "$0")/.."

check_only=false
if [ "${1:-}" = "--check" ]; then
  check_only=true
  shift
fi
if [ "$#" -eq 0 ]; then
  echo "Usage: $0 [--check] service [service ...]" >&2
  exit 2
fi

failed=0
image_ids=()
rollback_refs=()
for service in "$@"; do
  if ! containers=$(docker compose ps --status running -q "$service"); then
    echo "Rollback preflight failed: cannot list running containers for $service" >&2
    failed=1
    continue
  fi
  [ -n "$containers" ] || continue

  while IFS= read -r container; do
    if ! image_id=$(docker container inspect --format '{{.Image}}' "$container") ||
        [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "Rollback preflight failed: cannot identify the running image for $service" >&2
      failed=1
      continue
    fi
    if ! available_id=$(docker image inspect --format '{{.Id}}' "$image_id" 2>/dev/null) ||
        [ "$available_id" != "$image_id" ]; then
      echo "Rollback preflight failed: $service image $image_id is unavailable locally" >&2
      failed=1
      continue
    fi
    image_ids+=("$image_id")
    rollback_refs+=("vivoguard/rollback:$service-${image_id#sha256:}")
  done <<< "$containers"
done

# Inventory every service before writing any tags.
if [ "$failed" -ne 0 ]; then
  exit 1
fi
if [ "$check_only" = true ]; then
  echo "Rollback image availability check passed"
  exit 0
fi

for index in "${!image_ids[@]}"; do
  image_id=${image_ids[$index]}
  rollback_ref=${rollback_refs[$index]}
  if ! docker image tag "$image_id" "$rollback_ref" ||
      [ "$(docker image inspect --format '{{.Id}}' "$rollback_ref")" != "$image_id" ]; then
    echo "Rollback preflight failed: could not preserve $rollback_ref ($image_id)" >&2
    exit 1
  fi
  echo "Preserved rollback image $rollback_ref"
done
