import ctypes
import importlib.util
import os
import platform
import shutil
import stat
import subprocess
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
USER_DATA_DIR = os.path.join(os.path.expanduser("~"), ".adbridge")
MANAGED_PLATFORM_TOOLS_DIR = os.path.join(USER_DATA_DIR, "platform-tools")

PLATFORM_TOOLS_URLS = {
    "Windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "Linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
    "Darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
}

REQUIRED_PACKAGES = [
    ("paramiko", "paramiko>=3.0.0", "SSH2 protocol & reverse tunnel engine"),
    ("PySide6", "PySide6>=6.5.0", "Qt6 desktop graphical interface"),
    ("segno", "segno>=1.5.0", "QR codes for Wireless Debugging pairing"),
]


@dataclass
class DependencyStatus:
    name: str
    installed: bool
    version_or_path: str
    details: str
    can_auto_install: bool = False


def is_module_available(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def get_missing_python_packages(include_gui: bool = True) -> List[Tuple[str, str, str]]:
    missing = []
    for mod_name, pip_spec, desc in REQUIRED_PACKAGES:
        if not include_gui and mod_name in ("PySide6", "segno"):
            continue
        if not is_module_available(mod_name):
            missing.append((mod_name, pip_spec, desc))
    return missing


def _safe_print(msg: str) -> None:
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:
        pass


def _is_windowless() -> bool:
    try:
        return sys.stdin is None or sys.stdout is None or not sys.stdin.isatty()
    except Exception:
        return True


def install_python_packages(
    packages: List[str], on_log: Optional[Callable[[str], None]] = None
) -> Tuple[bool, str]:
    log = on_log or _safe_print
    # If running under pythonw.exe, use python.exe for pip so subprocess streams work cleanly
    py_exe = sys.executable
    if os.name == "nt" and py_exe.lower().endswith("pythonw.exe"):
        candidate = py_exe[:-5] + ".exe"
        if os.path.isfile(candidate):
            py_exe = candidate

    cmd = [py_exe, "-m", "pip", "install", "--upgrade"] + packages
    log(f"Installing Python packages: {' '.join(packages)} ...")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            creationflags=CREATE_NO_WINDOW,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        if proc.returncode == 0:
            log("Python dependencies installed successfully.")
            return True, output
        return False, output
    except Exception as e:
        return False, str(e)


def bootstrap_python_dependencies(include_gui: bool = True, auto_yes: bool = False) -> bool:
    """
    Checks for required Python packages before importing GUI/SSH modules.
    Informs the user about any missing dependencies and offers/performs automatic installation.
    """
    missing = get_missing_python_packages(include_gui=include_gui)
    if not missing:
        return True

    missing_summary = "\n".join(f"  - {mod} ({desc})" for mod, _, desc in missing)
    pip_specs = [spec for _, spec, _ in missing]

    _safe_print(f"[ADBridge] Missing required Python dependencies:\n{missing_summary}")

    should_install = auto_yes
    windowless = _is_windowless()
    if not should_install:
        if os.name == "nt" and include_gui and windowless:
            MB_YESNO = 0x04
            MB_ICONINFORMATION = 0x40
            IDYES = 6
            msg = (
                "ADBridge detected missing Python packages required to run:\n\n"
                f"{missing_summary}\n\n"
                "Would you like ADBridge to automatically install them now via pip?"
            )
            res = ctypes.windll.user32.MessageBoxW(
                0, msg, "ADBridge - Missing Dependencies", MB_YESNO | MB_ICONINFORMATION
            )
            should_install = res == IDYES
        else:
            _safe_print("[ADBridge] Auto-installing missing Python packages via pip...")
            should_install = True

    if not should_install:
        return False

    ok, output = install_python_packages(pip_specs)
    if not ok:
        err_msg = f"Failed to auto-install packages:\n{output}\n\nRun manually: pip install {' '.join(pip_specs)}"
        _safe_print(f"[ADBridge] ERROR: {err_msg}")
        if os.name == "nt" and include_gui and windowless:
            ctypes.windll.user32.MessageBoxW(0, err_msg, "ADBridge - Dependency Error", 0x10)
        return False
    return True


def find_local_adb() -> Optional[str]:
    exe_name = "adb.exe" if os.name == "nt" else "adb"

    # 1. Check ADBridge managed platform-tools first if PATH doesn't have it
    found_in_path = shutil.which("adb")
    if found_in_path:
        return found_in_path

    candidates = [
        os.path.join(MANAGED_PLATFORM_TOOLS_DIR, exe_name),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform-tools", exe_name),
    ]

    if os.name == "nt":
        candidates.extend([
            r"C:\Program Files\platform-tools\adb.exe",
            r"C:\platform-tools\adb.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
            os.path.expandvars(r"%USERPROFILE%\AppData\Local\Android\Sdk\platform-tools\adb.exe"),
        ])
    else:
        candidates.extend([
            os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
            os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
            "/usr/bin/adb",
            "/usr/local/bin/adb",
            "/opt/homebrew/bin/adb",
        ])

    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def get_adb_version_info(adb_path: Optional[str] = None) -> Tuple[bool, str, int]:
    """
    Returns (is_available, version_summary, protocol_version_int).
    Default ADB protocol version is 41 (1.0.41).
    """
    target = adb_path or find_local_adb()
    if not target:
        return False, "Missing (Android SDK Platform-Tools not found)", 41
    try:
        proc = subprocess.run(
            [target, "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0:
            return False, out or "Failed to run adb version", 41
        first_line = out.splitlines()[0] if out else "Installed"
        proto_ver = 41
        if "1.0." in first_line:
            try:
                proto_ver = int(first_line.split("1.0.")[1].split()[0])
            except Exception:
                pass
        return True, f"{first_line} ({target})", proto_ver
    except Exception as e:
        return False, f"Error: {e}", 41


def auto_install_local_adb(
    on_log: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    Automatically downloads and extracts official Google Android SDK Platform-Tools
    for the current OS (Windows, Linux, or macOS) into ~/.adbridge/platform-tools/.
    """
    log = on_log or _safe_print
    sys_name = platform.system()
    url = PLATFORM_TOOLS_URLS.get(sys_name)
    if not url:
        return False, f"Unsupported OS for automatic Platform-Tools download: {sys_name}"

    os.makedirs(USER_DATA_DIR, exist_ok=True)
    zip_path = os.path.join(USER_DATA_DIR, f"platform-tools-{sys_name.lower()}.zip")

    try:
        log(f"Downloading official Android SDK Platform-Tools for {sys_name} from Google...")
        urllib.request.urlretrieve(url, zip_path)
        log("Extracting Platform-Tools to ~/.adbridge/platform-tools ...")

        if os.path.isdir(MANAGED_PLATFORM_TOOLS_DIR):
            shutil.rmtree(MANAGED_PLATFORM_TOOLS_DIR, ignore_errors=True)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(USER_DATA_DIR)

        try:
            os.remove(zip_path)
        except Exception:
            pass

        exe_name = "adb.exe" if os.name == "nt" else "adb"
        adb_bin = os.path.join(MANAGED_PLATFORM_TOOLS_DIR, exe_name)
        if not os.path.isfile(adb_bin):
            return False, f"Extraction succeeded but {adb_bin} was not found."

        if os.name != "nt":
            st = os.stat(adb_bin)
            os.chmod(adb_bin, st.st_mode | stat.S_IEXEC)

        # Prepend to current process PATH so everything finds it immediately
        os.environ["PATH"] = MANAGED_PLATFORM_TOOLS_DIR + os.pathsep + os.environ.get("PATH", "")
        ok, ver_str, _ = get_adb_version_info(adb_bin)
        if ok:
            log(f"Local ADB successfully installed: {ver_str}")
            return True, adb_bin
        return False, f"Installed binary could not execute: {ver_str}"
    except Exception as e:
        return False, f"Failed to auto-install local ADB: {e}"


def check_all_dependencies() -> List[DependencyStatus]:
    results: List[DependencyStatus] = []

    # 1. Python runtime
    py_ver = sys.version.split()[0]
    results.append(
        DependencyStatus(
            name="Python Runtime",
            installed=sys.version_info >= (3, 9),
            version_or_path=f"Python {py_ver} ({sys.executable})",
            details="OK" if sys.version_info >= (3, 9) else "Python 3.9+ recommended",
            can_auto_install=False,
        )
    )

    # 2. Paramiko
    if is_module_available("paramiko"):
        import paramiko

        results.append(
            DependencyStatus(
                name="Paramiko (SSH Engine)",
                installed=True,
                version_or_path=f"v{getattr(paramiko, '__version__', 'installed')}",
                details="Ready for SSH reverse port forwarding",
                can_auto_install=False,
            )
        )
    else:
        results.append(
            DependencyStatus(
                name="Paramiko (SSH Engine)",
                installed=False,
                version_or_path="Missing",
                details="Required for SSH tunneling (Click Auto-Install Dependencies)",
                can_auto_install=True,
            )
        )

    # 3. PySide6
    if is_module_available("PySide6"):
        import PySide6

        results.append(
            DependencyStatus(
                name="PySide6 (Qt6 GUI)",
                installed=True,
                version_or_path=f"v{getattr(PySide6, '__version__', 'installed')}",
                details="Desktop GUI framework ready",
                can_auto_install=False,
            )
        )
    else:
        results.append(
            DependencyStatus(
                name="PySide6 (Qt6 GUI)",
                installed=False,
                version_or_path="Missing",
                details="Required for desktop GUI (Click Auto-Install Dependencies)",
                can_auto_install=True,
            )
        )

    # 4. segno (QR pairing)
    results.append(
        DependencyStatus(
            name="segno (QR Pairing)",
            installed=is_module_available("segno"),
            version_or_path="installed" if is_module_available("segno") else "Missing",
            details="Generates the Wireless Debugging pairing QR code"
            if is_module_available("segno")
            else "Needed for QR-code pairing (Click Update Python Packages)",
            can_auto_install=not is_module_available("segno"),
        )
    )

    # 5. Local ADB
    adb_ok, adb_info, _ = get_adb_version_info()
    results.append(
        DependencyStatus(
            name="Local ADB (Platform-Tools)",
            installed=adb_ok,
            version_or_path=adb_info if adb_ok else "Missing",
            details="Ready to communicate with USB/Wireless Android devices"
            if adb_ok
            else "Missing! Click 'Auto-Install Local ADB' to download official Google Platform-Tools",
            can_auto_install=not adb_ok,
        )
    )

    # 6. System SSH client (for interactive terminal launch)
    ssh_path = shutil.which("ssh")
    results.append(
        DependencyStatus(
            name="System OpenSSH Client",
            installed=bool(ssh_path),
            version_or_path=ssh_path or "Missing (Optional)",
            details="Used when opening an interactive SSH terminal window"
            if ssh_path
            else "Optional: Install OpenSSH Client for external terminal windows",
            can_auto_install=False,
        )
    )

    return results
