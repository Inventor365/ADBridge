#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "======================================================"
echo "   ADBridge - 1-Click Linux / macOS Setup"
echo "======================================================"

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 is not installed. Please install Python 3.9+ first."
    exit 1
fi

echo "[1/2] Installing Python dependencies & verifying Android Platform-Tools (adb)..."
python3 "$SCRIPT_DIR/main.py" --install-deps

echo "[2/2] Launching ADBridge..."
python3 "$SCRIPT_DIR/main.py" "$@"
