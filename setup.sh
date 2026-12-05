#!/usr/bin/env bash
# ADBridge 1-click setup for Linux & macOS.
# Creates a private virtual environment (.venv) so it works on distros whose system
# Python is "externally managed" (Debian/Ubuntu 23.04+, Fedora, Arch, Homebrew, ...).
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
VENV="$SCRIPT_DIR/.venv"

echo "======================================================"
echo "   ADBridge - 1-Click Linux / macOS Setup"
echo "======================================================"

PYTHON=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && \
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
        PYTHON="$candidate"
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "[ERROR] Python 3.9+ is required."
    echo "        Debian/Ubuntu: sudo apt install python3 python3-venv"
    echo "        Fedora:        sudo dnf install python3"
    echo "        Arch:          sudo pacman -S python"
    echo "        macOS:         brew install python   (or https://www.python.org/downloads/)"
    exit 1
fi

echo "[1/3] Preparing virtual environment in .venv ..."
if [ ! -x "$VENV/bin/python" ]; then
    if ! "$PYTHON" -m venv "$VENV"; then
        echo "[ERROR] Could not create a virtual environment."
        echo "        Debian/Ubuntu: sudo apt install python3-venv   then re-run ./setup.sh"
        exit 1
    fi
fi
"$VENV/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 || true

echo "[2/3] Installing Python packages & verifying Android Platform-Tools (adb) ..."
"$VENV/bin/python" -m pip install -r "$SCRIPT_DIR/requirements.txt"
"$VENV/bin/python" "$SCRIPT_DIR/main.py" --install-deps || true

if [ "$(uname -s)" = "Linux" ]; then
    # Qt 6.5+ needs libxcb-cursor0 for the X11/XWayland platform plugin.
    if command -v ldconfig >/dev/null 2>&1 && ! ldconfig -p 2>/dev/null | grep -q "libxcb-cursor.so.0"; then
        echo ""
        echo "[!] The Qt GUI needs the system library libxcb-cursor0, which was not found:"
        echo "      Debian/Ubuntu: sudo apt install libxcb-cursor0"
        echo "      Fedora:        sudo dnf install xcb-util-cursor"
        echo "      Arch:          sudo pacman -S xcb-util-cursor"
        echo ""
    fi
    # USB devices need udev permissions on Linux.
    if [ ! -e /etc/udev/rules.d/51-android.rules ] && [ ! -e /usr/lib/udev/rules.d/51-android.rules ] && \
       [ ! -e /lib/udev/rules.d/51-android.rules ]; then
        echo "[i] If USB phones show as 'no permissions', install Android udev rules:"
        echo "      Debian/Ubuntu: sudo apt install android-sdk-platform-tools-common"
        echo "      Fedora/Arch:   sudo dnf install android-tools / sudo pacman -S android-udev"
        echo ""
    fi
fi

chmod +x "$SCRIPT_DIR/launch.sh" 2>/dev/null || true
echo "[3/3] Launching ADBridge ...  (next time just run ./launch.sh)"
exec "$VENV/bin/python" "$SCRIPT_DIR/main.py" "$@"
