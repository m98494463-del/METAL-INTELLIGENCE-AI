#!/bin/sh
set -eu
interval="${METAL_AI_AI_LOOP_INTERVAL_SECONDS:-900}"
max_articles="${METAL_AI_AI_MAX_ARTICLES_PER_CYCLE:-10}"
is_integer() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}
if ! is_integer "$interval" || [ "$interval" -lt 60 ] || [ "$interval" -gt 86400 ]; then
    echo "METAL_AI_AI_LOOP_INTERVAL_SECONDS must be an integer from 60 to 86400." >&2
    exit 64
fi
if ! is_integer "$max_articles" || [ "$max_articles" -lt 1 ] || [ "$max_articles" -gt 1000 ]; then
    echo "METAL_AI_AI_MAX_ARTICLES_PER_CYCLE must be an integer from 1 to 1000." >&2
    exit 64
fi
if [ "${METAL_AI_AI_PROVIDER:-mock}" != "openai-compatible" ]; then
    echo "AI analysis service is disabled: set METAL_AI_AI_PROVIDER=openai-compatible explicitly." >&2
    exit 78
fi
if [ -z "${METAL_AI_AI_MODEL:-}" ] ||
   [ -z "${METAL_AI_AI_API_KEY:-}" ] ||
   [ -z "${METAL_AI_AI_INPUT_PRICE_PER_MILLION_USD:-}" ] ||
   [ -z "${METAL_AI_AI_OUTPUT_PRICE_PER_MILLION_USD:-}" ] ||
   [ -z "${METAL_AI_AI_PER_RUN_SPEND_LIMIT_USD:-}" ] ||
   [ -z "${METAL_AI_AI_ROLLING_SPEND_LIMIT_USD:-}" ]; then
    echo "AI analysis service is not configured: model, API key, token prices and spend limits are required." >&2
    exit 78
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
    echo "Starting approved-article AI analysis cycle (limit=${max_articles})."
    python -m metal_intelligence ai-analyze --limit "$max_articles" &
    child_pid=$!
    set +e
    wait "$child_pid"
    status=$?
    set -e
    child_pid=""
    if [ "$status" -ne 0 ]; then
        echo "AI analysis cycle failed (exit_code=${status}); the next cycle will retry." >&2
    fi
    sleep "$interval" &
    child_pid=$!
    wait "$child_pid" || true
    child_pid=""
done
