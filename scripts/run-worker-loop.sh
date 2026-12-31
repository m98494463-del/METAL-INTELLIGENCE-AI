#!/bin/sh
set -eu
interval="${METAL_AI_WORKER_LOOP_INTERVAL_SECONDS:-60}"
max_jobs="${METAL_AI_WORKER_MAX_JOBS:-20}"

is_integer() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}
if ! is_integer "$interval" || [ "$interval" -lt 5 ] || [ "$interval" -gt 86400 ]; then
    echo "METAL_AI_WORKER_LOOP_INTERVAL_SECONDS must be an integer from 5 to 86400." >&2
    exit 64
fi
if ! is_integer "$max_jobs" || [ "$max_jobs" -lt 1 ] || [ "$max_jobs" -gt 10000 ]; then
    echo "METAL_AI_WORKER_MAX_JOBS must be an integer from 1 to 10000." >&2
    exit 64
fi

child_pid=""
shutdown() {
    if [ -n "$child_pid" ]; then
        kill -TERM "$child_pid" 2>/dev/null || true
        wait "$child_pid" 2>/dev/null || true
    fi
    exit 0
}
trap shutdown INT TERM

while :; do
    echo "Starting worker cycle (max_jobs=${max_jobs})."
    python -m metal_intelligence worker --max-jobs "$max_jobs" &
    child_pid=$!
    set +e
    wait "$child_pid"
    status=$?
    set -e
    child_pid=""
    if [ "$status" -ne 0 ]; then
        echo "Worker cycle failed (exit_code=${status}); the next cycle will retry." >&2
    fi
    sleep "$interval" &
    child_pid=$!
    wait "$child_pid" || true
    child_pid=""
done
