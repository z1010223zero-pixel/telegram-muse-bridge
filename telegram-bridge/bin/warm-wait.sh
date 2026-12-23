#!/usr/bin/env bash
# warm-wait.sh — block until a new queued batch lands, or time runs out.
# Uses flock on .queue.lock (shared with telegram-bridge.sh & ack-batch.sh)
# so claiming queued batches never races with landing or acking.
set -euo pipefail

WORKER_ID=""
IDLE_SECS=180
TOTAL_SECS=600
QUEUE_DIR="${HOME}/workspace/telegram-bridge/queue"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --worker-id) WORKER_ID="$2"; shift 2 ;;
    --idle-secs) IDLE_SECS="$2"; shift 2 ;;
    --total-secs) TOTAL_SECS="$2"; shift 2 ;;
    --queue-dir) QUEUE_DIR="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done
[[ -n "$WORKER_ID" ]] || { echo "--worker-id is required" >&2; exit 1; }
[[ "$IDLE_SECS" =~ ^[0-9]+$ ]] && [[ "$TOTAL_SECS" =~ ^[0-9]+$ ]] || { echo "secs must be integers" >&2; exit 1; }

mkdir -p "$QUEUE_DIR"
chmod 700 "$QUEUE_DIR" 2>/dev/null || true
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Exit codes: 0 = batches printed, 2 = idle timeout, 3 = total budget spent, 4 = ownership lost.
exec python3 "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" wait-pending \
  --worker-id "$WORKER_ID" --idle-secs "$IDLE_SECS" --total-secs "$TOTAL_SECS"
