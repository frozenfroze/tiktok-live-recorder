#!/bin/bash
set -e

# Update cookies.json with environment variables
if [ -n "$TIKTOK_COOKIE" ] && [ -z "$CONFIG_DIR" ]; then
    echo "Updating sessionid_ss in cookies.json"
    sed -i "s/\"sessionid_ss\": \"[^\"]*\"/\"sessionid_ss\": \"$TIKTOK_COOKIE\"/" /app/cookies.json
fi

if [ -n "$TIKTOK_DC" ] && [ -z "$CONFIG_DIR" ]; then
    echo "Updating tt-target-idc in cookies.json"
    sed -i "s/\"tt-target-idc\": \"[^\"]*\"/\"tt-target-idc\": \"$TIKTOK_DC\"/" /app/cookies.json
fi

if [ -z "$CONFIG_DIR" ]; then
    echo "Cookies configuration updated"
fi

# Build extra args conditionally so unset/empty values fall back to main.py's own defaults
EXTRA_ARGS=()
if [ -n "$INTERVAL" ]; then
    EXTRA_ARGS+=(-automatic_interval "$INTERVAL")
fi

# Execute main.py with the prebuilt virtual environment.
exec /app/.venv/bin/python main.py -no-update-check "$@" -mode "$MODE" -user "$TIKTOK_USER" -output /recordings "${EXTRA_ARGS[@]}"
