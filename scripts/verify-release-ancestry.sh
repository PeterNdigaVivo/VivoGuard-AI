#!/usr/bin/env bash
# Keep source builds from dropping revisions of running application services.
set -euo pipefail

release=$(git rev-parse --verify "$1^{commit}")
shallow=$(git rev-parse --is-shallow-repository)
shift
failed=0

for service in "$@"; do
  if ! containers=$(docker compose ps --status running -q "$service"); then
    echo "Release preflight failed: cannot list running containers for $service" >&2
    failed=1
    continue
  fi
  [ -n "$containers" ] || continue

  while IFS= read -r container; do
    if ! running=$(docker container inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$container"); then
      echo "Release preflight failed: cannot inspect the running revision for $service" >&2
      failed=1
      continue
    fi
    if [ -z "$running" ]; then
      echo "Release preflight failed: missing running revision label for $service" >&2
      failed=1
      continue
    fi
    if [[ ! "$running" =~ ^[0-9a-f]{40}$ ]]; then
      echo "Release preflight failed: invalid running revision label for $service" >&2
      failed=1
      continue
    fi
    if ! git cat-file -e "$running^{commit}" 2>/dev/null; then
      echo "Release preflight failed: $service revision $running is missing from the local Git repository." >&2
      failed=1
      continue
    fi
    if git merge-base --is-ancestor "$running" "$release" 2>/dev/null; then
      continue
    else
      status=$?
    fi
    if [ "$status" -eq 1 ] && [ "$shallow" = true ]; then
      echo "Release preflight failed: ancestry for $service revision $running is unproven in this shallow repository." >&2
    elif [ "$status" -eq 1 ]; then
      echo "Release preflight failed: $service revision $running is absent from $release. Integrate the running release before rebuilding." >&2
    else
      echo "Release preflight failed: cannot verify ancestry for $service revision $running." >&2
    fi
    failed=1
  done <<< "$containers"
done

exit "$failed"
