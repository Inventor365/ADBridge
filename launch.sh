#!/usr/bin/env bash
# Launches ADBridge on Linux / macOS (run ./setup.sh once first).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    exec "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/main.py" "$@"
fi
echo "ADBridge is not set up yet - running ./setup.sh first."
exec bash "$SCRIPT_DIR/setup.sh" "$@"
