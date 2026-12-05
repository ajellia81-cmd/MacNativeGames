#!/usr/bin/env bash
set -euo pipefail
exec "${TOTK_PYTHON:-python3}" "$(dirname "$0")/totk-ios-private-route.py" "$@"
