# ADBridge — Universal Android ADB over SSH Tunnel Studio

<p align="center">
  <b>Bridge any locally connected Android device (USB, Wi-Fi, Recovery, Sideload, or Emulator) to any remote SSH server with zero configuration on the remote host.</b>
</p>

---

## Overview

**ADBridge** is a cross-platform desktop and CLI application (with native Windows support) that creates a smart, persistent **SSH reverse tunnel** between your local computer's Android Debug Bridge (`adb`) server and any remote SSH server (cloud VPS, remote build server, CI runner, or container).

Once connected, any terminal, build script, or IDE on the remote SSH server can execute `adb devices`, `adb shell`, `adb logcat`, `adb push`, `adb pull`, `adb install`, and more—as if your phone were physically plugged into the remote server via USB.

```
┌─────────────────────────┐       USB / Wi-Fi       ┌──────────────────────────────┐
│   Android Phone / Dev   │ ◄─────────────────────► │   Local PC (ADBridge Host)   │
│ (USB, Wi-Fi, Recovery)  │                         │   Local ADB Server (:5037)   │
└─────────────────────────┘                         └──────────────┬───────────────┘
                                                                   │
                                                       Encrypted SSH Reverse Tunnel
                                                      (Smart ADB Socket Proxy + TCP_NODELAY)
                                                                   │
                                                                   ▼
                                                    ┌──────────────────────────────┐
                                                    │      Remote SSH Server       │
                                                    │  127.0.0.1:5037 & [::1]:5037 │
                                                    │  $ adb devices / adb shell   │
                                                    └──────────────────────────────┘
```

---

## Key Features

- **1-Click Setup & Auto-Dependency Installer**:
  - Automatically detects missing Python packages (`PySide6`, `paramiko`) and installs them via `pip`.
  - Automatically detects if local `adb` (Android SDK Platform-Tools) is missing on your PC and downloads/extracts the **official Google Android SDK Platform-Tools** into `~/.adbridge/platform-tools/` in one click.
  - Automatically detects if the **remote SSH server** is missing `adb` and installs official Linux Platform-Tools into `~/.adbridge/platform-tools/adb` on the remote host (**no root/`sudo` required**).
- **Universal Android Device Compatibility**:
  - **All Connection Modes**: USB 2.0/3.0, Wireless ADB (`IP:Port`), **Android 11+ Wireless Debugging Pairing** (6-digit pairing code), TCP/IP `5555` mode, Android Studio Emulators, WSA, and Waydroid.
  - **All Device States**: Standard booted Android (`device`), Custom Recoveries like TWRP/OrangeFox/Lineage Recovery (`recovery`), `sideload`, and automatic alerts for `unauthorized` (RSA prompt) or `offline` states.
  - **Cross-Version ADB Protocol Bridging**: Automatically translates `host:version` handshakes so remote and local `adb` binaries never clash with `adb server version (X) doesn't match this client (Y); killing...`.
  - **Multi-Device Serial Locking**: Lock the tunnel to a single chosen device when multiple phones or emulators are plugged into your PC.
- **Smart SSH Tunnel Engine**:
  - Binds both IPv4 (`127.0.0.1:5037`) and IPv6 (`[::1]:5037`) on the remote server with `TCP_NODELAY` for low-latency command execution.
  - Intercepts and blocks accidental remote `adb kill-server` commands so remote scripts cannot kill your local PC's ADB daemon.
  - Automatic port fallback (`15037`) on shared multi-user servers if port `5037` is occupied by another user.
  - Built-in SSH keepalive and automatic reconnection if your network drops.
- **Built-in Remote ADB Terminal & File Transfer**:
  - Execute `adb` or Linux shell commands directly on the remote SSH server from the GUI.
  - One-click diagnostic actions (`adb devices -l`, Device Props, Kernel `uname -a`, Battery & Thermal, Storage `df -h`, Top CPU, Logcat).
  - Direct **Remote Server <-> Phone** file push/pull (`adb push` / `adb pull`) over the tunnel.
- **Configurable Server Profiles & Quick SSH String Parser**:
  - Paste any SSH command string (e.g., `ssh user@your-server.com -p 2222`) to automatically populate Host, Port, and Username.
  - Save, switch, and manage multiple server profiles. All credentials are stored locally in `~/.adbridge/config.json` (never inside the git repository).

---

## 1-Click Setup Commands

### Windows (PowerShell 1-Click Clone, Setup & Launch)

Open **PowerShell** and run this single command to clone **ADBridge**, automatically install all dependencies (including `adb` if missing), build the native `ADBridge.exe` launcher, create a Desktop shortcut, and launch the app:

```powershell
git clone https://github.com/Inventor365/ADBridge.git "$HOME\ADBridge"; Set-Location "$HOME\ADBridge"; powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

Or if you have already cloned the repository:
- Double-click **`setup.bat`** (first-time setup + Desktop shortcut creator)
- Or double-click **`Launch-ADBTunnel.bat`** / **`ADBridge.exe`**

---

### Linux & macOS (1-Click Clone, Setup & Launch)

```bash
git clone https://github.com/Inventor365/ADBridge.git ~/ADBridge && cd ~/ADBridge && chmod +x setup.sh && ./setup.sh
```

---

## Dependency Check & Auto-Installer

ADBridge checks your environment on startup and clearly informs you if any package or binary is missing.

- **In the GUI**: Click **Dependencies & Setup** in the top bar at any time to view the full system health report or click **1-Click Auto-Install / Update Local ADB**.
- **From the Command Line**:
  ```bash
  # Check installed dependencies & report missing items
  python main.py --check-deps

  # Automatically install all missing Python packages & download official Google ADB Platform-Tools
  python main.py --install-deps
  ```

| Component | Purpose | Auto-Installed by ADBridge? |
| :--- | :--- | :--- |
| **Python 3.9+** | Core runtime | Auto-installed via `winget` in `setup.ps1` if missing on Windows |
| **`paramiko`** | SSH2 client & reverse port forwarding engine | Yes (`pip` auto-bootstrap) |
| **`PySide6`** | Native Qt6 dark-mode desktop GUI | Yes (`pip` auto-bootstrap) |
| **Local `adb`** | Communicates with local USB/Wi-Fi Android devices | Yes (downloads official Google Platform-Tools to `~/.adbridge/platform-tools`) |
| **Remote `adb`** | Executes ADB commands on the remote SSH server | Yes (auto-installs Linux Platform-Tools to `~/.adbridge/platform-tools` on remote server without `sudo`) |

---

## Usage Guide

### 1. Desktop GUI Mode (Default)

```bash
python main.py
```

1. **Configure SSH Server**:
   - Paste your SSH command into the top box (e.g., `ssh ubuntu@203.0.113.10 -p 22`) **or** fill in **Server Host / IP**, **SSH Port**, **Username**, and **Password** (or **SSH Key**).
   - Click **Save** to store the profile in `~/.adbridge/config.json` (or click **+ New** to create additional server profiles).
2. **Select Your Android Device**:
   - Connect your phone via USB (with **USB Debugging** enabled in Developer Options) or click **Wireless ADB / Pair...** to pair/connect over Wi-Fi.
   - Your device will appear in the **Local Connected Android Devices** panel with live model, Android version, architecture, and battery telemetry.
3. **Start the Tunnel**:
   - Click **START ADB TUNNEL**.
   - ADBridge will connect to your SSH server, bind remote port `5037` to your local ADB server, and automatically run a remote `adb devices -l` check to verify your phone is online on the remote server.
4. **Run ADB Commands**:
   - Open any SSH session on your remote server and run `adb devices -l`, `adb shell`, `adb logcat`, `adb push`, etc.
   - Or use the built-in **Remote ADB Terminal & Executor** tab right inside ADBridge.

---

### 2. Headless CLI Mode

You can also run ADBridge on headless machines or in scripts:

```bash
# Start tunnel using your saved default server profile
python main.py --cli

# Start tunnel with explicit SSH string and password
python main.py --cli --ssh "ssh user@your-server.com -p 22" --password "your_password"

# Launch GUI and immediately connect on startup
python main.py --auto-connect
```

---

## Project Structure

```text
ADBridge/
├── main.py                  # Application entry point (GUI, CLI, & dependency bootstrapper)
├── gui.py                   # PySide6 dark-mode desktop GUI, Wireless ADB & Dependency dialogs
├── tunnel_engine.py         # LocalAdbManager & AdbSshTunnel (SSH reverse tunnel + smart ADB proxy)
├── dependencies.py          # Dependency checker & auto-installer for pip packages + Google Platform-Tools
├── config.py                # Server profile manager (~/.adbridge/config.json) & SSH command parser
├── launcher.cs              # Native Windows GUI executable wrapper source (compiles to ADBridge.exe)
├── setup.ps1                # 1-Click Windows PowerShell installer & Desktop shortcut creator
├── setup.bat                # 1-Click Windows batch installer
├── setup.sh                 # 1-Click Linux / macOS installer & launcher
├── Launch-ADBTunnel.bat     # Quick Windows launcher
├── requirements.txt         # Python package dependencies
└── LICENSE                  # MIT License
```

---

## Security & Privacy

- **Zero Hardcoded Credentials**: All server profiles, hostnames, usernames, and passwords are saved locally on your machine in `~/.adbridge/config.json` (outside the repository directory) with `0600` permissions on POSIX systems.
- **Loopback-Only Remote Binding**: The SSH reverse tunnel binds exclusively to loopback (`127.0.0.1` and `[::1]`) on the remote SSH server—your ADB port is never exposed to the public internet.
- **Local ADB Kill Protection**: Remote `adb kill-server` requests (`0009host:kill`) are intercepted by the proxy so remote users or scripts cannot terminate your local PC's ADB daemon.

---

## License

Released under the [MIT License](LICENSE).
