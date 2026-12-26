import os
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import paramiko

from config import ServerProfile
from dependencies import CREATE_NO_WINDOW, auto_install_local_adb, find_local_adb

REMOTE_PATH_EXPORT = 'export PATH="$HOME/.adbridge/platform-tools:$HOME/android-sdk/platform-tools:$PATH"; '


@dataclass
class AdbDevice:
    serial: str
    state: str
    brand: str = ""
    model: str = ""
    marketname: str = ""
    device_codename: str = ""
    product: str = ""
    transport_id: str = ""
    android_version: str = ""
    sdk_version: str = ""
    cpu_abi: str = ""
    battery_level: str = ""

    @property
    def is_wireless(self) -> bool:
        return self.connection_type == "Wi-Fi"

    @property
    def connection_type(self) -> str:
        if ":" in self.serial or "._adb-tls-" in self.serial or "._tcp" in self.serial:
            return "Wi-Fi"
        if self.serial.startswith("emulator-"):
            return "Emulator"
        return "USB"

    @property
    def friendly_model(self) -> str:
        name = self.marketname or self.model or self.device_codename or "Android Device"
        if self.brand and not name.lower().startswith(self.brand.lower()):
            return f"{self.brand.capitalize()} {name}"
        return name

    @property
    def display_name(self) -> str:
        parts = [f"{self.serial} [{self.connection_type}]"]
        if self.state == "device":
            parts.append(f"- {self.friendly_model}")
            if self.device_codename and self.device_codename not in self.friendly_model:
                parts.append(f"({self.device_codename})")
            if self.android_version:
                parts.append(f"Android {self.android_version}")
            if self.battery_level:
                parts.append(f"Bat: {self.battery_level}%")
        elif self.state == "unauthorized":
            parts.append("- [UNAUTHORIZED - Tap 'Allow USB Debugging' on phone]")
        elif self.state == "offline":
            parts.append("- [OFFLINE - Click Reconnect or Replug]")
        else:
            parts.append(f"- [{self.state.upper()}]")
            if self.model:
                parts.append(f"({self.model})")
        return " ".join(parts)


class LocalAdbManager:
    def __init__(self):
        self.adb_path = find_local_adb() or "adb"

    def refresh_adb_path(self) -> Optional[str]:
        found = find_local_adb()
        if found:
            self.adb_path = found
        return found

    def is_adb_installed(self) -> bool:
        return bool(find_local_adb())

    def run_local_adb(self, args: List[str], timeout: int = 15) -> Tuple[int, str, str]:
        self.refresh_adb_path()
        cmd = [self.adb_path] + args
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            return (
                -1,
                "",
                "Local 'adb' binary is not installed. Click 'System & Dependencies -> Auto-Install Local ADB'.",
            )
        except subprocess.TimeoutExpired:
            return -1, "", f"ADB command timed out after {timeout}s"
        except Exception as e:
            return -1, "", str(e)

    def ensure_server_running(self, port: int = 5037) -> Tuple[bool, str]:
        if not self.is_adb_installed():
            return (
                False,
                "Local ADB is missing! Use 'Auto-Install Local ADB' to download official Google Platform-Tools.",
            )
        code, out, err = self.run_local_adb(["-P", str(port), "start-server"], timeout=10)
        if code == 0:
            return True, (out + err).strip() or f"Local ADB server running on 127.0.0.1:{port}"
        return False, (err or out or "Failed to start local ADB server").strip()

    def restart_server(self, port: int = 5037) -> Tuple[bool, str]:
        self.run_local_adb(["-P", str(port), "kill-server"], timeout=8)
        time.sleep(0.3)
        return self.ensure_server_running(port)

    def reconnect_offline(self, port: int = 5037) -> Tuple[bool, str]:
        code, out, err = self.run_local_adb(["-P", str(port), "reconnect", "offline"], timeout=8)
        return code == 0, (out + err).strip() or "Reconnected offline devices"

    def pair_wireless(self, ip_port: str, pairing_code: str, port: int = 5037) -> Tuple[bool, str]:
        code, out, err = self.run_local_adb(
            ["-P", str(port), "pair", ip_port.strip(), pairing_code.strip()], timeout=15
        )
        msg = (out + err).strip()
        ok = code == 0 and ("Successfully paired" in msg or "paired" in msg.lower())
        return ok, msg or "Pairing finished"

    def connect_wireless(self, ip_port: str, port: int = 5037) -> Tuple[bool, str]:
        code, out, err = self.run_local_adb(["-P", str(port), "connect", ip_port.strip()], timeout=12)
        msg = (out + err).strip()
        low = msg.lower()
        ok = code == 0 and "connected to" in low and "failed" not in low and "cannot" not in low
        return ok, msg or "Connect finished"

    def disconnect_wireless(self, ip_port: str, port: int = 5037) -> Tuple[bool, str]:
        code, out, err = self.run_local_adb(["-P", str(port), "disconnect", ip_port.strip()], timeout=8)
        msg = (out + err).strip()
        return code == 0 and "error" not in msg.lower(), msg or f"Disconnected {ip_port}"

    # ---- Wireless debugging discovery (mDNS via adb's built-in discovery) ----

    def mdns_available(self, port: int = 5037) -> Tuple[bool, str]:
        code, out, err = self.run_local_adb(["-P", str(port), "mdns", "check"], timeout=6)
        msg = (out + err).strip()
        ok = code == 0 and "unavailable" not in msg.lower() and "error" not in msg.lower()
        return ok, msg

    def mdns_services(self, port: int = 5037) -> List["MdnsService"]:
        """
        Lists Android 11+ Wireless Debugging services advertised on the LAN, as seen by
        the local adb server (`adb mdns services`).
        """
        code, out, _ = self.run_local_adb(["-P", str(port), "mdns", "services"], timeout=6)
        if code != 0:
            return []
        services: List[MdnsService] = []
        seen = set()
        for line in out.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("list of"):
                continue
            parts = [p for p in re.split(r"\t+", line) if p.strip()]
            if len(parts) < 3:
                parts = line.split()
            if len(parts) < 3:
                continue
            instance, stype, addr = parts[0].strip(), parts[-2].strip().rstrip("."), parts[-1].strip()
            if not stype.startswith("_adb"):
                continue
            key = (instance, stype, addr)
            if key in seen:
                continue
            seen.add(key)
            services.append(MdnsService(instance=instance, service_type=stype, address=addr))
        return services

    def get_device_wifi_ip(self, serial: str, port: int = 5037) -> str:
        cmd = (
            "ip -f inet addr show wlan0 2>/dev/null | grep inet; "
            "ip route 2>/dev/null | grep wlan0"
        )
        _, out, _ = self.run_local_adb(["-P", str(port), "-s", serial, "shell", cmd], timeout=6)
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out) or re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else ""

    def switch_usb_to_wifi(self, serial: str, tcp_port: int = 5555, adb_port: int = 5037) -> Tuple[bool, str]:
        """Enables TCP/IP mode on a USB device, then connects to it over Wi-Fi."""
        ip = self.get_device_wifi_ip(serial, adb_port)
        if not ip:
            return False, "Could not find the device's Wi-Fi IP. Is the phone connected to Wi-Fi?"
        ok, msg = self.enable_tcpip_mode(serial, tcp_port, adb_port)
        if not ok:
            return False, msg
        time.sleep(1.5)
        target = f"{ip}:{tcp_port}"
        last = ""
        for _ in range(4):
            ok, last = self.connect_wireless(target, adb_port)
            if ok:
                return True, f"{last} — you can unplug the USB cable now."
            time.sleep(1.0)
        return False, last or f"Could not connect to {target}"


    def enable_tcpip_mode(self, serial: str, tcp_port: int = 5555, adb_port: int = 5037) -> Tuple[bool, str]:
        args = ["-P", str(adb_port)]
        if serial:
            args.extend(["-s", serial])
        args.extend(["tcpip", str(tcp_port)])
        code, out, err = self.run_local_adb(args, timeout=10)
        msg = (out + err).strip()
        return code == 0, msg or f"Enabled TCP/IP port {tcp_port}"

    def list_devices(self, enrich: bool = True, port: int = 5037) -> List[AdbDevice]:
        if not self.is_adb_installed():
            return []
        code, out, _ = self.run_local_adb(["-P", str(port), "devices", "-l"], timeout=8)
        if code != 0:
            return []

        devices: List[AdbDevice] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial = parts[0]
            state = parts[1]
            kv = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    kv[k] = v
            dev = AdbDevice(
                serial=serial,
                state=state,
                model=kv.get("model", "").replace("_", " "),
                device_codename=kv.get("device", ""),
                product=kv.get("product", ""),
                transport_id=kv.get("transport_id", ""),
            )
            if enrich and state == "device":
                # Single fast batched shell command to enrich universal device metadata
                probe_cmd = (
                    "echo BRAND=$(getprop ro.product.brand); "
                    "echo MODEL=$(getprop ro.product.model); "
                    "echo MARKET=$(getprop ro.product.marketname); "
                    "echo REL=$(getprop ro.build.version.release); "
                    "echo SDK=$(getprop ro.build.version.sdk); "
                    "echo ABI=$(getprop ro.product.cpu.abi); "
                    "dumpsys battery 2>/dev/null | grep level"
                )
                _, p_out, _ = self.run_local_adb(
                    ["-P", str(port), "-s", serial, "shell", probe_cmd],
                    timeout=4,
                )
                for pline in p_out.splitlines():
                    pline = pline.strip()
                    if pline.startswith("BRAND="):
                        dev.brand = pline.split("=", 1)[1].strip()
                    elif pline.startswith("MODEL=") and pline.split("=", 1)[1].strip():
                        dev.model = pline.split("=", 1)[1].strip()
                    elif pline.startswith("MARKET="):
                        dev.marketname = pline.split("=", 1)[1].strip()
                    elif pline.startswith("REL="):
                        dev.android_version = pline.split("=", 1)[1].strip()
                    elif pline.startswith("SDK="):
                        dev.sdk_version = pline.split("=", 1)[1].strip()
                    elif pline.startswith("ABI="):
                        dev.cpu_abi = pline.split("=", 1)[1].strip()
                    elif "level:" in pline:
                        m = re.search(r"level:\s*(\d+)", pline)
                        if m:
                            dev.battery_level = m.group(1)
            devices.append(dev)
        return devices


@dataclass
class MdnsService:
    instance: str
    service_type: str
    address: str

    @property
    def is_pairing(self) -> bool:
        return "pairing" in self.service_type

    @property
    def is_connect(self) -> bool:
        return "tls-connect" in self.service_type or self.service_type.startswith("_adb._tcp")

    @property
    def ip(self) -> str:
        return self.address.rsplit(":", 1)[0].strip("[]")


def local_ipv4_addresses() -> List[str]:
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254."))


def scan_subnet_for_adb(
    port: int = 5555,
    timeout: float = 0.35,
    should_stop: Optional[Callable[[], bool]] = None,
) -> List[str]:
    """
    Scans the local /24 subnet(s) for hosts with the given TCP port open
    (legacy `adb tcpip 5555` devices that don't advertise via mDNS).
    """
    from concurrent.futures import ThreadPoolExecutor

    targets = []
    for ip in local_ipv4_addresses():
        base = ip.rsplit(".", 1)[0]
        targets.extend(f"{base}.{i}" for i in range(1, 255) if f"{base}.{i}" != ip)

    def probe(host: str) -> Optional[str]:
        if should_stop and should_stop():
            return None
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return f"{host}:{port}"
        except Exception:
            return None

    found: List[str] = []
    with ThreadPoolExecutor(max_workers=96) as pool:
        for res in pool.map(probe, targets):
            if res:
                found.append(res)
    return found


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("adb server closed the connection")
        buf += chunk
    return buf


def _adb_reply(ok: bool, body: str) -> bytes:
    raw = body.encode("utf-8")
    return (b"OKAY" if ok else b"FAIL") + f"{len(raw):04x}".encode("ascii") + raw


def _filter_device_listing(body: bytes, hidden: set) -> bytes:
    keep = [ln for ln in body.split(b"\n") if ln.strip() and ln.split()[0].decode("utf-8", "replace") not in hidden]
    return b"".join(ln + b"\n" for ln in keep)


class _TrackDevicesFilter:
    """Filters the OKAY + [4-hex length][device list]... stream of host:track-devices."""

    def __init__(self, hidden_fn: Callable[[], set]):
        self.hidden_fn = hidden_fn
        self.buf = b""
        self.state = "status"

    def feed(self, data: bytes) -> bytes:
        if self.state == "raw":
            return data
        self.buf += data
        out = b""
        if self.state == "status":
            if len(self.buf) < 4:
                return b""
            status, self.buf = self.buf[:4], self.buf[4:]
            out += status
            if status != b"OKAY":
                self.state = "raw"
                out, self.buf = out + self.buf, b""
                return out
            self.state = "frames"
        while len(self.buf) >= 4:
            try:
                n = int(self.buf[:4], 16)
            except ValueError:
                self.state = "raw"
                out, self.buf = out + self.buf, b""
                return out
            if len(self.buf) < 4 + n:
                break
            body, self.buf = self.buf[4: 4 + n], self.buf[4 + n:]
            body = _filter_device_listing(body, self.hidden_fn())
            out += f"{len(body):04x}".encode("ascii") + body
        return out


# Device-scoped `host:` queries that, without a serial, mean "the only device" (see lock_selected_device).
DEVICE_QUERIES = {"features", "get-state", "get-serialno", "get-devpath"}


class AdbSshTunnel:
    """
    Manages the SSH connection to the remote server and forwards remote 127.0.0.1:<remote_adb_port>
    (and [::1]:<remote_adb_port>) to local 127.0.0.1:<local_adb_port> with smart ADB socket bridging.
    """

    def __init__(
        self,
        adb_manager: LocalAdbManager,
        on_log: Optional[Callable[[str, str], None]] = None,
        on_state_change: Optional[Callable[[str], None]] = None,
    ):
        self.adb_manager = adb_manager
        self.on_log = on_log or (lambda msg, level="INFO": None)
        self.on_state_change = on_state_change or (lambda state: None)

        self.client: Optional[paramiko.SSHClient] = None
        self.transport: Optional[paramiko.Transport] = None
        self.profile: Optional[ServerProfile] = None
        self.selected_device_serial: str = ""
        self.hidden_serials: set = set()  # local devices not shared with the server

        self._running = False
        self._state = "DISCONNECTED"
        self._lock = threading.Lock()
        self._bound_remote_port: int = 5037
        self._remote_adb_proto_hex: str = "0029"  # Default ADB 1.0.41 -> 0x0029 (41)
        self._connected_since: Optional[float] = None

        # Live telemetry
        self.bytes_tx: int = 0
        self.bytes_rx: int = 0
        self.active_channels: int = 0
        self.total_requests: int = 0
        self.last_ping_ms: int = 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_connected(self) -> bool:
        return (
            self._running
            and self._state == "CONNECTED"
            and self.transport is not None
            and self.transport.is_active()
        )

    @property
    def bound_remote_port(self) -> int:
        return self._bound_remote_port

    @property
    def uptime_seconds(self) -> int:
        if not self.is_connected or not self._connected_since:
            return 0
        return int(time.time() - self._connected_since)

    def _set_state(self, new_state: str) -> None:
        self._state = new_state
        try:
            self.on_state_change(new_state)
        except Exception:
            pass

    def _log(self, msg: str, level: str = "INFO") -> None:
        try:
            self.on_log(msg, level)
        except Exception:
            pass

    def start(self, profile: ServerProfile, selected_device_serial: str = "") -> None:
        if self._running:
            self.stop()
        self.profile = profile
        self.selected_device_serial = selected_device_serial.strip()
        self._running = True
        self.bytes_tx = 0
        self.bytes_rx = 0
        self.active_channels = 0
        self.total_requests = 0
        threading.Thread(target=self._run_loop, daemon=True).start()

    def stop(self) -> None:
        self._running = False
        self._cleanup_connection()
        self._set_state("DISCONNECTED")
        self._log("Tunnel stopped.", "WARN")

    def _cleanup_connection(self) -> None:
        with self._lock:
            if self.transport:
                try:
                    self.transport.cancel_port_forward("", self._bound_remote_port)
                except Exception:
                    pass
            if self.client:
                try:
                    self.client.close()
                except Exception:
                    pass
            self.transport = None
            self.client = None
            self._connected_since = None
            self.active_channels = 0

    def _ensure_remote_adb_installed(self, client: paramiko.SSHClient) -> None:
        """
        Checks if `adb` is installed on the remote SSH server.
        If missing, informs the user and automatically installs official Google Linux Platform-Tools
        into ~/.adbridge/platform-tools (no root/sudo required).
        """
        check_cmd = REMOTE_PATH_EXPORT + "adb version 2>/dev/null || true"
        _, stdout, _ = client.exec_command(check_cmd, timeout=10)
        ver_out = stdout.read().decode("utf-8", errors="replace").strip()

        if "Android Debug Bridge version" not in ver_out:
            self._log(
                "Remote server is missing 'adb'. Auto-installing official Linux Android Platform-Tools to ~/.adbridge/platform-tools ...",
                "WARN",
            )
            install_script = (
                "mkdir -p ~/.adbridge && cd ~/.adbridge && "
                "python3 -c \""
                "import urllib.request, zipfile, os, stat; "
                "url='https://dl.google.com/android/repository/platform-tools-latest-linux.zip'; "
                "urllib.request.urlretrieve(url, 'pt.zip'); "
                "zipfile.ZipFile('pt.zip').extractall('.'); "
                "os.remove('pt.zip'); "
                "os.chmod('platform-tools/adb', 0o755)"
                "\" && "
                "grep -q '.adbridge/platform-tools' ~/.bashrc 2>/dev/null || "
                "echo 'export PATH=\"$HOME/.adbridge/platform-tools:$PATH\"' >> ~/.bashrc"
            )
            _, out2, err2 = client.exec_command(install_script, timeout=90)
            exit_status = out2.channel.recv_exit_status()
            if exit_status == 0:
                self._log(
                    "Successfully auto-installed 'adb' on remote server (~/.adbridge/platform-tools/adb)!",
                    "SUCCESS",
                )
                _, stdout, _ = client.exec_command(check_cmd, timeout=10)
                ver_out = stdout.read().decode("utf-8", errors="replace").strip()
            else:
                err_txt = err2.read().decode("utf-8", errors="replace").strip()
                self._log(
                    f"Could not auto-install remote adb ({err_txt}). Install android-tools-adb on the remote server.",
                    "ERROR",
                )

        # Parse remote ADB protocol version so we can bridge version mismatches seamlessly
        m = re.search(r"version\s+1\.0\.(\d+)", ver_out)
        if m:
            proto_num = int(m.group(1))
            self._remote_adb_proto_hex = f"{proto_num:04x}"

    def _run_loop(self) -> None:
        while self._running:
            profile = self.profile
            if not profile:
                break

            if not profile.host.strip() or not profile.username.strip():
                self._log("Please configure Server Host/IP and Username before starting tunnel.", "ERROR")
                self._running = False
                self._set_state("DISCONNECTED")
                break

            self._set_state("CONNECTING")

            # Auto-check & auto-install local ADB if missing
            if not self.adb_manager.is_adb_installed():
                self._log(
                    "Local 'adb' not found on this PC. Auto-downloading official Google Platform-Tools...",
                    "WARN",
                )
                ok_dl, dl_msg = auto_install_local_adb(on_log=lambda m: self._log(m, "INFO"))
                if not ok_dl:
                    self._log(dl_msg, "ERROR")
                else:
                    self.adb_manager.refresh_adb_path()

            ok, adb_msg = self.adb_manager.ensure_server_running(profile.local_adb_port)
            if ok:
                self._log(f"Local ADB server ready on 127.0.0.1:{profile.local_adb_port}", "INFO")
            else:
                self._log(f"Local ADB warning: {adb_msg}", "WARN")

            try:
                self._log(
                    f"Connecting to SSH server {profile.username}@{profile.host}:{profile.port} ...",
                    "INFO",
                )
                t0 = time.perf_counter()
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

                connect_kwargs = {
                    "hostname": profile.host.strip(),
                    "port": int(profile.port),
                    "username": profile.username.strip(),
                    "timeout": 15,
                    "banner_timeout": 15,
                    "auth_timeout": 15,
                    "allow_agent": True,
                    # Try ~/.ssh default keys when no password was given (or a key was set)
                    "look_for_keys": (not profile.password) or bool(profile.key_path.strip()),
                }
                if profile.password:
                    connect_kwargs["password"] = profile.password
                if profile.key_path and os.path.isfile(os.path.expanduser(profile.key_path.strip())):
                    connect_kwargs["key_filename"] = os.path.expanduser(profile.key_path.strip())

                client.connect(**connect_kwargs)
                self.last_ping_ms = int((time.perf_counter() - t0) * 1000)

                transport = client.get_transport()
                if not transport or not transport.is_active():
                    raise RuntimeError("SSH transport failed to initialize")
                transport.set_keepalive(15)
                if getattr(transport, "sock", None):
                    try:
                        transport.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass

                with self._lock:
                    self.client = client
                    self.transport = transport

                # Verify / auto-install remote `adb` binary & detect protocol version
                self._ensure_remote_adb_installed(client)

                # Free target ADB port on remote server before forwarding
                target_port = int(profile.remote_adb_port)
                cleanup_cmd = (
                    REMOTE_PATH_EXPORT
                    + f"adb -P {target_port} kill-server >/dev/null 2>&1 || true; "
                    + f"fuser -k {target_port}/tcp >/dev/null 2>&1 || true"
                )
                _, stdout, _ = client.exec_command(cleanup_cmd, timeout=8)
                stdout.read()

                # Request reverse port forward on remote server (binds both 127.0.0.1 and [::1])
                bound_port = target_port
                try:
                    transport.request_port_forward("", bound_port)
                except Exception as e:
                    self._log(
                        f"Remote port {bound_port} busy ({e}); trying fallback port 15037...",
                        "WARN",
                    )
                    bound_port = 15037
                    _, out2, _ = client.exec_command(
                        f"fuser -k {bound_port}/tcp >/dev/null 2>&1 || true", timeout=5
                    )
                    out2.read()
                    transport.request_port_forward("", bound_port)

                self._bound_remote_port = bound_port
                self._connected_since = time.time()
                self._set_state("CONNECTED")
                self._log(
                    f"SSH Tunnel ACTIVE: Remote 127.0.0.1:{bound_port} -> Local 127.0.0.1:{profile.local_adb_port} "
                    f"(Handshake: {self.last_ping_ms} ms)",
                    "SUCCESS",
                )

                # Spawn accept thread for reverse-forwarded ADB connections
                accept_thread = threading.Thread(
                    target=self._accept_channels_loop,
                    args=(transport, profile.local_adb_port),
                    daemon=True,
                )
                accept_thread.start()

                # Verify remote ADB immediately so the user sees instant confirmation
                threading.Thread(target=self._verify_remote_adb, daemon=True).start()

                # Monitor transport health while active
                while self._running and transport.is_active():
                    time.sleep(1.0)

                if self._running:
                    self._log("SSH connection lost.", "WARN")

            except Exception as e:
                self._log(f"Tunnel error: {e}", "ERROR")

            self._cleanup_connection()
            if not self._running:
                break

            if profile.auto_reconnect:
                self._set_state("RECONNECTING")
                self._log("Auto-reconnecting in 3 seconds...", "WARN")
                for _ in range(30):
                    if not self._running:
                        break
                    time.sleep(0.1)
            else:
                self._set_state("DISCONNECTED")
                break

        if not self._running:
            self._set_state("DISCONNECTED")

    def _verify_remote_adb(self) -> None:
        time.sleep(0.3)
        if not self.is_connected:
            return
        code, out, err, ms = self.execute_remote_adb("devices -l", timeout=12)
        if code == 0:
            lines = [
                ln.strip()
                for ln in out.splitlines()
                if ln.strip() and not ln.strip().startswith("List of devices")
            ]
            if lines:
                self._log(
                    f"Remote Server Verified ({ms} ms): {len(lines)} device(s) visible on {self.profile.host}: "
                    + " | ".join(lines),
                    "SUCCESS",
                )
            else:
                self._log(
                    "Remote Server connected to tunnel, but no local ADB device is currently attached.",
                    "WARN",
                )
        else:
            self._log(f"Remote verification warning: {err or out}", "WARN")

    def _accept_channels_loop(self, transport: paramiko.Transport, local_adb_port: int) -> None:
        while self._running and transport.is_active():
            try:
                chan = transport.accept(timeout=1.0)
                if chan is None:
                    continue
                self.total_requests += 1
                threading.Thread(
                    target=self._handle_forwarded_channel,
                    args=(chan, local_adb_port),
                    daemon=True,
                ).start()
            except Exception:
                if not self._running or not transport.is_active():
                    break

    def _local_query(self, payload: str, local_port: int) -> Tuple[bool, str]:
        """One adb host request to the local adb server; returns (ok, body)."""
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=5.0) as s:
                s.sendall(f"{len(payload):04x}{payload}".encode("utf-8"))
                status = _recv_exact(s, 4)
                body = _recv_exact(s, int(_recv_exact(s, 4), 16))
                return status == b"OKAY", body.decode("utf-8", "replace")
        except Exception as e:
            return False, str(e)

    def _local_devices(self, local_port: int) -> List[Tuple[str, str, str]]:
        """[(serial, state, transport_id)] from the local adb server."""
        ok, body = self._local_query("host:devices-l", local_port)
        out = []
        for line in body.splitlines() if ok else []:
            parts = line.split()
            if len(parts) >= 2:
                tid = next((p.split(":", 1)[1] for p in parts if p.startswith("transport_id:")), "")
                out.append((parts[0], parts[1], tid))
        return out

    def _explicit_target(self, payload: str, hidden: set, local_port: int) -> str:
        """The hidden serial this request explicitly addresses, or ''."""
        for serial in hidden:
            if payload in (f"host:transport:{serial}", f"host:tport:serial:{serial}") or \
                    payload.startswith(f"host-serial:{serial}:"):
                return serial
        tid = ""
        for prefix in ("host:transport-id:", "host:tport:id:"):
            if payload.startswith(prefix):
                tid = payload[len(prefix):]
        if payload.startswith("host-transport-id:"):
            tid = payload[len("host-transport-id:"):].split(":", 1)[0]
        if tid:
            for serial, _state, t in self._local_devices(local_port):
                if t == tid and serial in hidden:
                    return serial
        return ""

    def _transform_initial_adb_packet(
        self, data: bytes, local_port: int = 5037
    ) -> Tuple[Optional[bytes], Optional[bytes], Optional[str]]:
        """
        Inspects the first packet sent by the remote `adb` client.
        Returns (transformed_bytes_for_local_server, direct_reply_bytes_if_intercepted, log_summary).
        """
        if len(data) < 4:
            return data, None, None

        try:
            header = data[:4].decode("ascii")
            pkt_len = int(header, 16)
            payload_bytes = data[4 : 4 + pkt_len]
            rest = data[4 + pkt_len :]
            payload = payload_bytes.decode("utf-8", errors="replace")
        except Exception:
            return data, None, None

        # 1. Intercept `host:version` to ensure 100% compatibility even if local & remote ADB versions differ
        if payload == "host:version" and not rest:
            reply = f"OKAY0004{self._remote_adb_proto_hex}".encode("ascii")
            return None, reply, None

        # 2. Intercept remote `adb kill-server` if configured
        if payload == "host:kill" and self.profile and self.profile.block_remote_kill:
            return None, b"OKAY", "Blocked remote 'adb kill-server' from stopping local ADB server"

        # 3. Devices the user chose not to share are invisible and unreachable from the server.
        hidden = set(self.hidden_serials)
        if hidden:
            if payload in ("host:devices", "host:devices-l") and not rest:
                ok, body = self._local_query(payload, local_port)
                if ok:
                    body = _filter_device_listing(body.encode("utf-8"), hidden).decode("utf-8", "replace")
                return None, _adb_reply(ok, body), None
            target = self._explicit_target(payload, hidden, local_port)
            if target:
                return None, _adb_reply(False, f"device '{target}' not found"), \
                    f"Blocked server access to unshared device {target}"

        # 4. Serial-less requests ("the only device"): pin them to the tunnel device when the lock is on,
        #    or to the single shared device when others are hidden.
        query = payload.split(":", 1)[1] if payload.startswith(("host:", "host-any:", "host-usb:")) else ""
        anyish = payload in ("host:tport:any", "host:tport:usb", "host:transport-any", "host:transport-usb") \
            or query in DEVICE_QUERIES
        if anyish:
            default = ""
            locked_serial = self.selected_device_serial.strip()
            if locked_serial and locked_serial not in hidden and self.profile and self.profile.lock_selected_device:
                default = locked_serial
            elif hidden:
                shared = [d for d in self._local_devices(local_port) if d[0] not in hidden]
                if len(shared) == 1:
                    default = shared[0][0]
                elif not shared:
                    return None, _adb_reply(False, "no devices/emulators found"), None
            if default:
                if payload.startswith("host:tport:"):
                    payload = f"host:tport:serial:{default}"
                elif payload.startswith("host:transport"):
                    payload = f"host:transport:{default}"
                else:
                    # newer adb clients send `host:features` before every command
                    payload = f"host-serial:{default}:{query}"
                new_payload = payload.encode("utf-8")
                data = f"{len(new_payload):04x}".encode("ascii") + new_payload + rest

        noisy = {"host:version", "host:features"}
        log_summary = None if payload in noisy or payload.endswith(":features") else payload
        return data, None, log_summary

    def _handle_forwarded_channel(self, chan: paramiko.Channel, local_adb_port: int) -> None:
        self.active_channels += 1
        local_sock: Optional[socket.socket] = None
        try:
            chan.settimeout(10.0)
            first_chunk = chan.recv(32768)
            if not first_chunk:
                return

            transformed, direct_reply, summary = self._transform_initial_adb_packet(first_chunk, local_adb_port)
            if direct_reply is not None:
                chan.sendall(direct_reply)
                self.bytes_rx += len(first_chunk)
                self.bytes_tx += len(direct_reply)
                if summary:
                    self._log(summary, "WARN")
                return

            if summary:
                self._log(f"[Remote ADB] {summary}", "ADB")

            local_sock = socket.create_connection(("127.0.0.1", local_adb_port), timeout=5.0)
            local_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            local_sock.sendall(transformed)
            self.bytes_rx += len(transformed)

            chan.settimeout(None)
            local_sock.settimeout(None)
            # Live device lists (`adb track-devices`, IDEs, wait-for-device) must hide unshared devices too.
            track = None
            try:
                first_payload = transformed[4: 4 + int(transformed[:4], 16)]
            except ValueError:
                first_payload = b""
            if first_payload in (b"host:track-devices", b"host:track-devices-l"):
                track = _TrackDevicesFilter(lambda: set(self.hidden_serials))

            done_event = threading.Event()

            def forward_client_to_local():
                try:
                    while self._running:
                        buf = chan.recv(65536)
                        if not buf:
                            break
                        if len(buf) >= 4:
                            try:
                                plen = int(buf[:4].decode("ascii"), 16)
                                cmd_str = buf[4 : 4 + plen].decode("utf-8", errors="replace")
                                if any(
                                    cmd_str.startswith(p)
                                    for p in (
                                        "shell",
                                        "exec:",
                                        "sync:",
                                        "reboot:",
                                        "remount",
                                        "tcpip:",
                                        "forward:",
                                        "reverse:",
                                        "abb",
                                    )
                                ):
                                    clean_cmd = cmd_str.replace("\x00", " ").strip()
                                    self._log(f"[Remote -> Phone] {clean_cmd[:140]}", "ADB")
                            except Exception:
                                pass
                        local_sock.sendall(buf)
                        self.bytes_rx += len(buf)
                except Exception:
                    pass
                finally:
                    try:
                        local_sock.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass
                    done_event.set()

            def forward_local_to_client():
                try:
                    while self._running:
                        buf = local_sock.recv(65536)
                        if not buf:
                            break
                        if track is not None:
                            buf = track.feed(buf)
                            if not buf:
                                continue
                        chan.sendall(buf)
                        self.bytes_tx += len(buf)
                except Exception:
                    pass
                finally:
                    try:
                        chan.close()
                    except Exception:
                        pass
                    try:
                        local_sock.close()
                    except Exception:
                        pass
                    done_event.set()

            t1 = threading.Thread(target=forward_client_to_local, daemon=True)
            t2 = threading.Thread(target=forward_local_to_client, daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        except Exception as e:
            self._log(f"Channel forwarding error: {e}", "ERROR")
        finally:
            if local_sock:
                try:
                    local_sock.close()
                except Exception:
                    pass
            try:
                chan.close()
            except Exception:
                pass
            self.active_channels = max(0, self.active_channels - 1)

    def execute_remote_command(
        self, command: str, timeout: int = 60
    ) -> Tuple[int, str, str, int]:
        """
        Executes a shell command on the remote SSH server.
        If the tunnel is connected, reuses the active SSH client; otherwise opens a temporary connection.
        """
        t0 = time.perf_counter()
        env_prefix = REMOTE_PATH_EXPORT
        if self._bound_remote_port and self._bound_remote_port != 5037:
            env_prefix += f"export ADB_SERVER_SOCKET=tcp:localhost:{self._bound_remote_port}; "

        full_cmd = env_prefix + command

        if self.is_connected and self.client:
            try:
                stdin, stdout, stderr = self.client.exec_command(full_cmd, timeout=timeout)
                stdin.close()
                out_str = stdout.read().decode("utf-8", errors="replace")
                err_str = stderr.read().decode("utf-8", errors="replace")
                exit_code = stdout.channel.recv_exit_status()
                ms = int((time.perf_counter() - t0) * 1000)
                return exit_code, out_str, err_str, ms
            except Exception as e:
                ms = int((time.perf_counter() - t0) * 1000)
                return -1, "", f"Remote execution error: {e}", ms

        if not self.profile or not self.profile.host.strip():
            return -1, "", "No active server profile configured.", 0

        temp_client = paramiko.SSHClient()
        temp_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            p = self.profile
            kwargs = {
                "hostname": p.host.strip(),
                "port": int(p.port),
                "username": p.username.strip(),
                "timeout": 12,
                "allow_agent": True,
                "look_for_keys": (not p.password) or bool(p.key_path.strip()),
            }
            if p.password:
                kwargs["password"] = p.password
            if p.key_path and os.path.isfile(os.path.expanduser(p.key_path.strip())):
                kwargs["key_filename"] = os.path.expanduser(p.key_path.strip())

            temp_client.connect(**kwargs)
            stdin, stdout, stderr = temp_client.exec_command(full_cmd, timeout=timeout)
            stdin.close()
            out_str = stdout.read().decode("utf-8", errors="replace")
            err_str = stderr.read().decode("utf-8", errors="replace")
            exit_code = stdout.channel.recv_exit_status()
            ms = int((time.perf_counter() - t0) * 1000)
            return exit_code, out_str, err_str, ms
        except Exception as e:
            ms = int((time.perf_counter() - t0) * 1000)
            return -1, "", f"SSH error: {e}", ms
        finally:
            try:
                temp_client.close()
            except Exception:
                pass

    def execute_remote_adb(
        self, adb_args: str, device_serial: Optional[str] = None, timeout: int = 60
    ) -> Tuple[int, str, str, int]:
        """
        Executes an `adb` command on the remote SSH server (routing through the tunnel to the local phone).
        """
        args = adb_args.strip()
        if args.lower().startswith("adb "):
            args = args[4:].strip()
        elif args.lower() == "adb":
            args = "devices -l"

        serial = (device_serial or self.selected_device_serial or "").strip()
        global_cmds = (
            "devices",
            "version",
            "start-server",
            "kill-server",
            "connect",
            "disconnect",
            "pair",
            "reconnect",
        )
        first_word = args.split()[0] if args.split() else ""
        if serial and not args.startswith("-s ") and first_word not in global_cmds:
            remote_cmd = f"adb -s {serial} {args}"
        else:
            remote_cmd = f"adb {args}"

        return self.execute_remote_command(remote_cmd, timeout=timeout)
