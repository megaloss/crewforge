#!/usr/bin/env bash
# Local SearXNG instance for the crewforge web_search tool.
# Usage: scripts/searxng.sh start|stop|restart|status|logs
set -euo pipefail

NAME="${SEARXNG_CONTAINER:-crewforge-searxng}"
IMAGE="${SEARXNG_IMAGE:-docker.io/searxng/searxng:latest}"
PORT="${SEARXNG_PORT:-8888}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SETTINGS="$ROOT/searxng/settings.yml"

start() {
  if podman container exists "$NAME"; then
    podman start "$NAME" >/dev/null
  else
    # Bound to 127.0.0.1 only: the instance is for this machine, not the network.
    podman run -d --name "$NAME" \
      -p "127.0.0.1:${PORT}:8080" \
      -v "${SETTINGS}:/etc/searxng/settings.yml:ro,Z" \
      -e "SEARXNG_SECRET=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
      --cap-drop=ALL --security-opt=no-new-privileges \
      "$IMAGE" >/dev/null
  fi
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${PORT}/search?q=test&format=json" -o /dev/null 2>/dev/null; then
      echo "SearXNG ready at http://127.0.0.1:${PORT}"
      return 0
    fi
    sleep 1
  done
  echo "SearXNG did not become ready; see: $0 logs" >&2
  return 1
}

case "${1:-}" in
  start) start ;;
  stop) podman stop "$NAME" >/dev/null && echo "stopped" ;;
  restart) podman rm -f "$NAME" >/dev/null 2>&1 || true; start ;;
  status) podman ps -a --filter "name=^${NAME}$" --format '{{.Names}}  {{.Status}}  {{.Ports}}' ;;
  logs) podman logs --tail 50 "$NAME" ;;
  *) echo "usage: $0 start|stop|restart|status|logs" >&2; exit 2 ;;
esac
