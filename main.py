import argparse
import os
import sys
import time

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dependencies import (
    auto_install_local_adb,
    bootstrap_python_dependencies,
    check_all_dependencies,
    find_local_adb,
)


def run_dependency_check(auto_install: bool = False) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    print("=== ADBridge Dependency & System Check ===")
    if auto_install:
        bootstrap_python_dependencies(include_gui=True, auto_yes=True)
        if not find_local_adb():
            ok, msg = auto_install_local_adb()
            print(f"[Local ADB] {'OK' if ok else 'ERROR'}: {msg}")

    statuses = check_all_dependencies()
    all_ok = True
    for st in statuses:
        tag = "[OK]     " if st.installed else "[MISSING]"
        if not st.installed and st.can_auto_install:
            all_ok = False
        print(f"{tag} {st.name:<28} | {st.version_or_path}")
        if not st.installed:
            print(f"          -> {st.details}")

    if not all_ok and not auto_install:
        print("\nTip: Run `python main.py --install-deps` to automatically install all missing components.")
    return 0 if all_ok else 1


def run_cli(args) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if not bootstrap_python_dependencies(include_gui=False, auto_yes=True):
        return 1

    if not find_local_adb():
        print("[ADBridge] Local 'adb' not found. Auto-downloading official Google Platform-Tools...")
        ok, msg = auto_install_local_adb()
        if not ok:
            print(f"[ADBridge] Warning: {msg}")

    from config import load_config, parse_ssh_command, save_config
    from tunnel_engine import AdbSshTunnel, LocalAdbManager

    cfg = load_config()
    profile = cfg.get_active_profile()

    if args.ssh:
        parsed = parse_ssh_command(args.ssh)
        if parsed.get("host"):
            profile.host = parsed["host"]
        if parsed.get("username"):
            profile.username = parsed["username"]
        if parsed.get("port"):
            profile.port = parsed["port"]
        if parsed.get("key_path"):
            profile.key_path = parsed["key_path"]
    if args.host:
        profile.host = args.host
    if args.port:
        profile.port = args.port
    if args.user:
        profile.username = args.user
    if args.password:
        profile.password = args.password

    cfg.upsert_profile(profile)
    save_config(cfg)

    adb_mgr = LocalAdbManager()
    devs = adb_mgr.list_devices()
    print("=== Local Connected ADB Devices ===")
    if devs:
        for d in devs:
            print(" •", d.display_name)
    else:
        print(" (No local ADB devices currently attached)")

    hidden = set(cfg.unshared_serials)
    shared = [d for d in devs if d.serial not in hidden]
    serial = args.serial or (shared[0].serial if shared else "")
    tunnel = AdbSshTunnel(
        adb_mgr,
        on_log=lambda m, l="INFO": print(f"[{l}] {m}", flush=True),
    )
    tunnel.hidden_serials = hidden
    if hidden:
        print(" Not shared with the server:", ", ".join(sorted(hidden)))
    tunnel.start(profile, selected_device_serial=serial)

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nStopping tunnel...")
        tunnel.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ADBridge - Universal Android ADB over SSH Reverse Tunnel Studio"
    )
    parser.add_argument("--cli", action="store_true", help="Run in headless CLI mode instead of GUI")
    parser.add_argument(
        "--check-deps", action="store_true", help="Check system dependencies and exit"
    )
    parser.add_argument(
        "--install-deps",
        action="store_true",
        help="Automatically install missing Python packages and local Android Platform-Tools (adb)",
    )
    parser.add_argument(
        "--auto-connect", action="store_true", help="Automatically start tunnel on launch"
    )
    parser.add_argument(
        "--ssh", type=str, help="SSH connection string e.g. 'ssh user@your-server.com -p 22'"
    )
    parser.add_argument("--host", type=str, help="Override SSH server host/IP")
    parser.add_argument("--port", type=int, help="Override SSH port")
    parser.add_argument("--user", type=str, help="Override SSH username")
    parser.add_argument("--password", type=str, help="Override SSH password")
    parser.add_argument("--serial", type=str, help="Target local ADB device serial")
    args = parser.parse_args()

    if args.check_deps or args.install_deps:
        return run_dependency_check(auto_install=args.install_deps)

    if args.cli:
        return run_cli(args)

    # Ensure GUI dependencies (PySide6, paramiko) are present or auto-installed
    if not bootstrap_python_dependencies(include_gui=True, auto_yes=False):
        return 1

    from PySide6.QtWidgets import QApplication
    from gui import AdbTunnelMainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("ADBridge")
    win = AdbTunnelMainWindow(force_auto_connect=args.auto_connect)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
