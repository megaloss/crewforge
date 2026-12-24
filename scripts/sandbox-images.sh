#!/usr/bin/env bash
# Build the local sandbox images used by sandbox/profiles.yaml (images named localhost/crewforge-<name>).
# Usage: scripts/sandbox-images.sh list
#        scripts/sandbox-images.sh build <name>|all [podman build options, e.g. --build-arg ANDROID_PLATFORM=35]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="$ROOT/sandbox"

names() {
  for file in "$DIR"/*.Containerfile; do
    [ -e "$file" ] && basename "$file" .Containerfile
  done
}

build() {
  local name="$1"; shift
  local file="$DIR/$name.Containerfile"
  if [ ! -f "$file" ]; then
    echo "No $file; available: $(names | tr '\n' ' ')" >&2
    return 1
  fi
  echo "Building localhost/crewforge-$name:latest from $file"
  podman build -t "localhost/crewforge-$name:latest" -f "$file" "$@" "$DIR"
}

case "${1:-}" in
  list)
    for name in $(names); do
      if podman image exists "localhost/crewforge-$name:latest"; then state="built"; else state="not built"; fi
      echo "$name  localhost/crewforge-$name:latest  ($state)"
    done
    ;;
  build)
    target="${2:-}"
    [ -n "$target" ] || { echo "usage: $0 build <name>|all [podman build options]" >&2; exit 2; }
    shift 2
    if [ "$target" = all ]; then
      for name in $(names); do build "$name" "$@"; done
    else
      build "$target" "$@"
    fi
    ;;
  *) echo "usage: $0 list | build <name>|all [podman build options]" >&2; exit 2 ;;
esac
