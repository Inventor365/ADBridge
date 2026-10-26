import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from typing import List, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeyEvent, QPainter, QPixmap, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import AppConfig, ServerProfile, load_config, parse_ssh_command, save_config
from dependencies import (
    auto_install_local_adb,
    check_all_dependencies,
    install_python_packages,
)
from tunnel_engine import AdbDevice, AdbSshTunnel, LocalAdbManager


def format_bytes(num: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if abs(num) < 1024.0 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} GB"


def format_duration(seconds: int) -> str:
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def create_app_icon(connected: bool = False) -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)

    bg_color = QColor("#10b981") if connected else QColor("#0284c7")
    p.setBrush(bg_color)
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)

    p.setPen(QColor("#ffffff"))
    font = QFont("Segoe UI", 16, QFont.Bold)
    p.setFont(font)
    p.drawText(pix.rect(), Qt.AlignCenter, "ADB")
    p.end()
    return QIcon(pix)


class HistoryLineEdit(QLineEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.history: List[str] = []
        self.history_index: int = -1

    def add_history(self, cmd: str) -> None:
        cmd = cmd.strip()
        if not cmd:
            return
        if not self.history or self.history[-1] != cmd:
            self.history.append(cmd)
        self.history_index = len(self.history)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key_Up and self.history:
            self.history_index = max(0, self.history_index - 1)
            self.setText(self.history[self.history_index])
            return
        if event.key() == Qt.Key_Down and self.history:
            self.history_index = min(len(self.history), self.history_index + 1)
            if self.history_index == len(self.history):
                self.clear()
            else:
                self.setText(self.history[self.history_index])
            return
        super().keyPressEvent(event)


class WirelessAdbDialog(QDialog):
    """
    Universal Wireless ADB Manager supporting:
    - Android 11+ Wireless Debugging Pairing (IP:Port + 6-digit Pairing Code)
    - Standard Wireless ADB Connect (IP:Port)
    - Switching USB-connected devices to TCP/IP mode (port 5555)
    """

    def __init__(self, adb_manager: LocalAdbManager, selected_serial: str, local_port: int, parent=None):
        super().__init__(parent)
        self.adb_manager = adb_manager
        self.selected_serial = selected_serial
        self.local_port = local_port

        self.setWindowTitle("Wireless ADB & TCP/IP Manager")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # 1. Connect to IP:Port
        conn_group = QGroupBox("1. Connect to Wireless ADB Device (IP:Port)")
        conn_form = QFormLayout(conn_group)
        self.conn_addr_edit = QLineEdit()
        self.conn_addr_edit.setPlaceholderText("e.g. 192.168.1.50:5555 or 192.168.1.50:39123")
        conn_btn = QPushButton("Connect Now")
        conn_btn.setObjectName("accentBtn")
        conn_btn.clicked.connect(self._do_connect)
        conn_form.addRow("Device IP:Port:", self.conn_addr_edit)
        conn_form.addRow("", conn_btn)
        layout.addWidget(conn_group)

        # 2. Android 11+ Pair with Code
        pair_group = QGroupBox("2. Android 11+ Wireless Debugging Pairing (Developer Options)")
        pair_form = QFormLayout(pair_group)
        self.pair_addr_edit = QLineEdit()
        self.pair_addr_edit.setPlaceholderText("Pairing IP:Port shown on phone (e.g. 192.168.1.50:41235)")
        self.pair_code_edit = QLineEdit()
        self.pair_code_edit.setPlaceholderText("6-digit Wi-Fi pairing code (e.g. 123456)")
        pair_btn = QPushButton("Pair Device")
        pair_btn.clicked.connect(self._do_pair)
        pair_form.addRow("Pairing IP:Port:", self.pair_addr_edit)
        pair_form.addRow("Pairing Code:", self.pair_code_edit)
        pair_form.addRow("", pair_btn)
        layout.addWidget(pair_group)

        # 3. Enable TCP/IP 5555 on USB device
        tcp_group = QGroupBox("3. Enable ADB-over-WiFi (TCP/IP Port 5555) on Current USB Device")
        tcp_vbox = QVBoxLayout(tcp_group)
        tcp_lbl = QLabel(
            f"Target USB Device: {selected_serial or 'Any connected USB device'}\n"
            "Enables TCP/IP port 5555 so you can connect via Wi-Fi even on Android 10 and older."
        )
        tcp_lbl.setWordWrap(True)
        tcp_btn = QPushButton("Enable TCP/IP Mode (Port 5555)")
        tcp_btn.clicked.connect(self._do_tcpip)
        tcp_vbox.addWidget(tcp_lbl)
        tcp_vbox.addWidget(tcp_btn)
        layout.addWidget(tcp_group)

        self.status_lbl = QLabel("Ready.")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("color: #38bdf8; padding: 4px;")
        layout.addWidget(self.status_lbl)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn)

    def _do_connect(self) -> None:
        addr = self.conn_addr_edit.text().strip()
        if not addr:
            self.status_lbl.setText("Please enter Device IP:Port.")
            return
        self.status_lbl.setText(f"Connecting to {addr} ...")
        QApplication.processEvents()
        ok, msg = self.adb_manager.connect_wireless(addr, port=self.local_port)
        self.status_lbl.setText(msg)

    def _do_pair(self) -> None:
        addr = self.pair_addr_edit.text().strip()
        code = self.pair_code_edit.text().strip()
        if not addr or not code:
            self.status_lbl.setText("Please enter both Pairing IP:Port and 6-digit Pairing Code.")
            return
        self.status_lbl.setText(f"Pairing with {addr} ...")
        QApplication.processEvents()
        ok, msg = self.adb_manager.pair_wireless(addr, code, port=self.local_port)
        self.status_lbl.setText(msg)

    def _do_tcpip(self) -> None:
        self.status_lbl.setText("Enabling TCP/IP port 5555 ...")
        QApplication.processEvents()
        ok, msg = self.adb_manager.enable_tcpip_mode(
            self.selected_serial, tcp_port=5555, adb_port=self.local_port
        )
        self.status_lbl.setText(msg)


class DependencyDialog(QDialog):
    """
    Displays the status of all required & optional dependencies and allows 1-click auto-installation.
    """

    def __init__(self, adb_manager: LocalAdbManager, on_updated_callback=None, parent=None):
        super().__init__(parent)
        self.adb_manager = adb_manager
        self.on_updated_callback = on_updated_callback
        self.setWindowTitle("System & Dependency Health Check")
        self.setMinimumSize(640, 460)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header = QLabel(
            "ADBridge checks your system for required libraries and Android SDK Platform-Tools (adb).\n"
            "If anything is missing, use the 1-Click Auto-Install buttons below."
        )
        header.setWordWrap(True)
        header.setStyleSheet("color: #cbd5e1; font-size: 13px;")
        layout.addWidget(header)

        self.report_box = QPlainTextEdit()
        self.report_box.setReadOnly(True)
        layout.addWidget(self.report_box, 1)

        btn_row = QHBoxLayout()
        self.install_adb_btn = QPushButton("1-Click Auto-Install / Update Local ADB")
        self.install_adb_btn.setObjectName("accentBtn")
        self.install_adb_btn.clicked.connect(self._auto_install_adb)
        btn_row.addWidget(self.install_adb_btn)

        self.install_pip_btn = QPushButton("Re-Verify / Update Python Packages")
        self.install_pip_btn.clicked.connect(self._auto_install_pip)
        btn_row.addWidget(self.install_pip_btn)

        refresh_btn = QPushButton("Refresh Check")
        refresh_btn.clicked.connect(self.refresh_report)
        btn_row.addWidget(refresh_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self.refresh_report()

    def _append(self, text: str) -> None:
        self.report_box.moveCursor(QTextCursor.End)
        self.report_box.insertPlainText(text + "\n")
        self.report_box.moveCursor(QTextCursor.End)
        QApplication.processEvents()

    def refresh_report(self) -> None:
        self.report_box.clear()
        statuses = check_all_dependencies()
        self._append("=== ADBridge Dependency & Environment Report ===\n")
        missing_count = 0
        for st in statuses:
            badge = "[OK]     " if st.installed else "[MISSING]"
            if not st.installed and st.can_auto_install:
                missing_count += 1
            self._append(f"{badge} {st.name}")
            self._append(f"          Status : {st.version_or_path}")
            self._append(f"          Info   : {st.details}\n")

        if missing_count == 0:
            self._append("All required dependencies are installed and ready!")
        else:
            self._append(
                f"WARNING: {missing_count} required component(s) missing. Click the Auto-Install button below."
            )

    def _auto_install_adb(self) -> None:
        self.install_adb_btn.setEnabled(False)
        self._append("\nStarting automatic download of official Google Android SDK Platform-Tools...")

        def worker():
            ok, msg = auto_install_local_adb(on_log=lambda m: None)
            self.adb_manager.refresh_adb_path()
            QTimer.singleShot(0, lambda: self._on_adb_install_done(ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_adb_install_done(self, ok: bool, msg: str) -> None:
        self.install_adb_btn.setEnabled(True)
        self.refresh_report()
        self._append(f"\nResult: {'SUCCESS' if ok else 'ERROR'} -> {msg}")
        if self.on_updated_callback:
            self.on_updated_callback()

    def _auto_install_pip(self) -> None:
        self.install_pip_btn.setEnabled(False)
        self._append("\nVerifying/installing paramiko and PySide6 via pip...")

        def worker():
            ok, out = install_python_packages(["paramiko>=3.0.0", "PySide6>=6.5.0"])
            QTimer.singleShot(0, lambda: self._on_pip_done(ok, out))

        threading.Thread(target=worker, daemon=True).start()

    def _on_pip_done(self, ok: bool, out: str) -> None:
        self.install_pip_btn.setEnabled(True)
        self.refresh_report()
        self._append(f"\nPip Result: {'SUCCESS' if ok else 'ERROR'}\n{out}")


class BridgeSignals(QObject):
    log_signal = Signal(str, str)
    state_signal = Signal(str)
    devices_updated = Signal(list)
    cmd_finished = Signal(str, int, str, str, int)


DARK_STYLESHEET = """
QMainWindow, QDialog, QWidget {
    background-color: #0b1120;
    color: #e2e8f0;
    font-family: 'Segoe UI', sans-serif;
    font-size: 13px;
}
QGroupBox {
    background-color: #111827;
    border: 1px solid #1e293b;
    border-radius: 8px;
    margin-top: 12px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #94a3b8;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #38bdf8;
    font-size: 12px;
    font-weight: 700;
}
QLineEdit, QSpinBox, QComboBox {
    background-color: #0f172a;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
    color: #f8fafc;
    selection-background-color: #0284c7;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border: 1px solid #38bdf8;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QPushButton {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 7px 12px;
    color: #f1f5f9;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #334155;
    border-color: #475569;
}
QPushButton:pressed {
    background-color: #0f172a;
}
QPushButton:disabled {
    background-color: #0f172a;
    color: #475569;
    border-color: #1e293b;
}
QPushButton#primaryStartBtn {
    background-color: #0284c7;
    border: 1px solid #38bdf8;
    color: #ffffff;
    font-size: 14px;
    font-weight: 700;
    padding: 10px 16px;
}
QPushButton#primaryStartBtn:hover {
    background-color: #0369a1;
}
QPushButton#primaryStopBtn {
    background-color: #dc2626;
    border: 1px solid #f87171;
    color: #ffffff;
    font-size: 14px;
    font-weight: 700;
    padding: 10px 16px;
}
QPushButton#primaryStopBtn:hover {
    background-color: #b91c1c;
}
QPushButton#accentBtn {
    background-color: #0f766e;
    border: 1px solid #14b8a6;
    color: #ffffff;
}
QPushButton#accentBtn:hover {
    background-color: #115e59;
}
QPlainTextEdit {
    background-color: #090d16;
    border: 1px solid #1e293b;
    border-radius: 6px;
    color: #e2e8f0;
    font-family: 'Cascadia Mono', 'Consolas', monospace;
    font-size: 12px;
    padding: 8px;
}
QTabWidget::pane {
    border: 1px solid #1e293b;
    border-radius: 6px;
    background-color: #111827;
}
QTabBar::tab {
    background-color: #0f172a;
    border: 1px solid #1e293b;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 8px 16px;
    margin-right: 4px;
    color: #94a3b8;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #1e293b;
    color: #38bdf8;
    border-color: #334155;
}
QCheckBox {
    spacing: 8px;
    color: #cbd5e1;
}
"""


class AdbTunnelMainWindow(QMainWindow):
    def __init__(self, force_auto_connect: bool = False):
        super().__init__()
        self.cfg: AppConfig = load_config()
        self.adb_manager = LocalAdbManager()
        self.signals = BridgeSignals()

        self.tunnel = AdbSshTunnel(
            self.adb_manager,
            on_log=lambda msg, lvl="INFO": self.signals.log_signal.emit(msg, lvl),
            on_state_change=lambda st: self.signals.state_signal.emit(st),
        )

        self.devices: List[AdbDevice] = []
        self._refreshing_devices = False
        self._cmd_running = False

        self.setWindowTitle("ADBridge - Universal ADB over SSH Tunnel Studio")
        self.setMinimumSize(1180, 760)
        self.resize(1280, 830)
        self.setWindowIcon(create_app_icon(False))
        self.setStyleSheet(DARK_STYLESHEET)

        self._build_ui()
        self._setup_tray()
        self._connect_signals()

        self._load_active_profile_into_ui()
        self._check_startup_dependencies()
        self.refresh_devices_async()

        # Periodic UI telemetry timer
        self.telemetry_timer = QTimer(self)
        self.telemetry_timer.timeout.connect(self._update_telemetry_ui)
        self.telemetry_timer.start(1000)

        # Periodic device refresh timer (every 6s)
        self.device_timer = QTimer(self)
        self.device_timer.timeout.connect(self.refresh_devices_async)
        self.device_timer.start(6000)

        if force_auto_connect or self.cfg.auto_connect_on_startup:
            QTimer.singleShot(600, self.start_tunnel)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(14, 12, 14, 12)
        root_layout.setSpacing(10)

        # 1. Top Header Bar
        header_frame = QFrame()
        header_frame.setStyleSheet(
            "QFrame { background-color: #111827; border: 1px solid #1e293b; border-radius: 8px; }"
        )
        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(14, 10, 14, 10)

        title_col = QVBoxLayout()
        title_lbl = QLabel("ADBridge — Universal ADB over SSH Tunnel")
        title_lbl.setStyleSheet("font-size: 18px; font-weight: 800; color: #f8fafc; border: none;")
        subtitle_lbl = QLabel(
            "Bridge local USB, Wireless, Recovery & Emulator Android devices to any remote SSH server"
        )
        subtitle_lbl.setStyleSheet("font-size: 12px; color: #94a3b8; border: none;")
        title_col.addWidget(title_lbl)
        title_col.addWidget(subtitle_lbl)
        header_layout.addLayout(title_col)
        header_layout.addStretch()

        dep_btn = QPushButton("Dependencies & Setup")
        dep_btn.setToolTip("Check installed dependencies or auto-install Android Platform-Tools (adb)")
        dep_btn.clicked.connect(self.open_dependency_dialog)
        header_layout.addWidget(dep_btn)

        # Telemetry metrics
        self.stats_lbl = QLabel("Uptime: 00:00:00  |  Requests: 0  |  Active: 0  |  TX: 0 B  |  RX: 0 B")
        self.stats_lbl.setStyleSheet(
            "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 12px; "
            "color: #cbd5e1; background-color: #0f172a; padding: 6px 12px; border-radius: 6px; border: 1px solid #1e293b;"
        )
        header_layout.addWidget(self.stats_lbl)

        self.status_badge = QLabel("[*] DISCONNECTED")
        self.status_badge.setStyleSheet(
            "font-size: 12px; font-weight: 800; color: #f87171; background-color: #1f1215; "
            "padding: 6px 14px; border-radius: 6px; border: 1px solid #7f1d1d;"
        )
        header_layout.addWidget(self.status_badge)
        root_layout.addWidget(header_frame)

        # 2. Main Splitter (Left Config/Devices, Right Console/Logs)
        splitter = QSplitter(Qt.Horizontal)
        root_layout.addWidget(splitter, 1)

        # === LEFT PANEL ===
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(10)

        # Server Profile & SSH Config Group
        ssh_group = QGroupBox("REMOTE SSH SERVER CONFIGURATION")
        ssh_vbox = QVBoxLayout(ssh_group)
        ssh_vbox.setSpacing(8)

        # Profile selector row
        prof_row = QHBoxLayout()
        prof_row.addWidget(QLabel("Server Profile:"))
        self.profile_combo = QComboBox()
        self.profile_combo.currentIndexChanged.connect(self._on_profile_selected)
        prof_row.addWidget(self.profile_combo, 1)

        self.new_prof_btn = QPushButton("+ New")
        self.new_prof_btn.setToolTip("Save as a new server profile")
        self.new_prof_btn.clicked.connect(self._create_new_profile)
        prof_row.addWidget(self.new_prof_btn)

        self.save_prof_btn = QPushButton("Save")
        self.save_prof_btn.setObjectName("accentBtn")
        self.save_prof_btn.setToolTip("Save current server settings")
        self.save_prof_btn.clicked.connect(self._save_current_profile)
        prof_row.addWidget(self.save_prof_btn)

        self.del_prof_btn = QPushButton("Delete")
        self.del_prof_btn.clicked.connect(self._delete_current_profile)
        prof_row.addWidget(self.del_prof_btn)
        ssh_vbox.addLayout(prof_row)

        # Quick SSH Command Parser row
        quick_ssh_row = QHBoxLayout()
        self.ssh_cmd_edit = QLineEdit()
        self.ssh_cmd_edit.setPlaceholderText("Paste SSH command e.g. ssh user@your-server.com -p 22")
        self.ssh_cmd_edit.textChanged.connect(self._on_ssh_cmd_text_changed)
        quick_ssh_row.addWidget(self.ssh_cmd_edit, 1)
        parse_btn = QPushButton("Parse SSH String")
        parse_btn.clicked.connect(self._apply_ssh_cmd_string)
        quick_ssh_row.addWidget(parse_btn)
        ssh_vbox.addLayout(quick_ssh_row)

        # Form fields
        form = QFormLayout()
        form.setSpacing(8)

        host_port_row = QHBoxLayout()
        self.host_edit = QLineEdit()
        self.host_edit.setPlaceholderText("e.g. your-server.example.com or 203.0.113.10")
        host_port_row.addWidget(self.host_edit, 3)
        host_port_row.addWidget(QLabel("SSH Port:"))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(22)
        host_port_row.addWidget(self.port_spin, 1)
        form.addRow("Server Host / IP:", host_port_row)

        self.user_edit = QLineEdit()
        self.user_edit.setPlaceholderText("SSH Username (e.g. ubuntu, root)")
        form.addRow("Username:", self.user_edit)

        pw_row = QHBoxLayout()
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.Password)
        self.pass_edit.setPlaceholderText("SSH Password (leave empty if using SSH key)")
        pw_row.addWidget(self.pass_edit, 1)
        self.show_pw_btn = QPushButton("Show")
        self.show_pw_btn.setCheckable(True)
        self.show_pw_btn.setFixedWidth(64)
        self.show_pw_btn.toggled.connect(self._toggle_password_visibility)
        pw_row.addWidget(self.show_pw_btn)
        form.addRow("Password:", pw_row)

        key_row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText("Optional: ~/.ssh/id_ed25519 or id_rsa")
        key_row.addWidget(self.key_edit, 1)
        browse_key_btn = QPushButton("Browse...")
        browse_key_btn.clicked.connect(self._browse_ssh_key)
        key_row.addWidget(browse_key_btn)
        form.addRow("SSH Key (Opt):", key_row)

        adb_ports_row = QHBoxLayout()
        self.remote_adb_spin = QSpinBox()
        self.remote_adb_spin.setRange(1024, 65535)
        self.remote_adb_spin.setValue(5037)
        adb_ports_row.addWidget(QLabel("Remote:"))
        adb_ports_row.addWidget(self.remote_adb_spin)
        adb_ports_row.addSpacing(12)
        self.local_adb_spin = QSpinBox()
        self.local_adb_spin.setRange(1024, 65535)
        self.local_adb_spin.setValue(5037)
        adb_ports_row.addWidget(QLabel("Local:"))
        adb_ports_row.addWidget(self.local_adb_spin)
        adb_ports_row.addStretch()
        form.addRow("ADB Ports:", adb_ports_row)

        ssh_vbox.addLayout(form)

        # Options checkboxes
        self.auto_reconnect_cb = QCheckBox("Auto-reconnect tunnel if SSH connection drops")
        self.auto_reconnect_cb.setChecked(True)
        ssh_vbox.addWidget(self.auto_reconnect_cb)

        self.block_kill_cb = QCheckBox("Protect local ADB server from remote 'adb kill-server'")
        self.block_kill_cb.setChecked(True)
        ssh_vbox.addWidget(self.block_kill_cb)

        self.lock_device_cb = QCheckBox("Lock remote ADB commands to the selected device below")
        self.lock_device_cb.setChecked(True)
        ssh_vbox.addWidget(self.lock_device_cb)

        self.auto_start_cb = QCheckBox("Automatically start tunnel when app launches")
        self.auto_start_cb.setChecked(self.cfg.auto_connect_on_startup)
        ssh_vbox.addWidget(self.auto_start_cb)

        # Start / Stop & Test buttons
        tunnel_btn_row = QHBoxLayout()
        self.toggle_tunnel_btn = QPushButton("START ADB TUNNEL")
        self.toggle_tunnel_btn.setObjectName("primaryStartBtn")
        self.toggle_tunnel_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_tunnel_btn.clicked.connect(self.toggle_tunnel)
        tunnel_btn_row.addWidget(self.toggle_tunnel_btn, 2)

        self.test_ssh_btn = QPushButton("Test SSH & Verify")
        self.test_ssh_btn.clicked.connect(self.test_ssh_connection)
        tunnel_btn_row.addWidget(self.test_ssh_btn, 1)
        ssh_vbox.addLayout(tunnel_btn_row)

        left_layout.addWidget(ssh_group)

        # Local ADB Device Group
        dev_group = QGroupBox("LOCAL CONNECTED ANDROID DEVICES (USB / WI-FI / RECOVERY / EMULATOR)")
        dev_vbox = QVBoxLayout(dev_group)
        dev_vbox.setSpacing(8)

        dev_select_row = QHBoxLayout()
        self.device_combo = QComboBox()
        self.device_combo.currentIndexChanged.connect(self._on_device_selection_changed)
        dev_select_row.addWidget(self.device_combo, 1)

        refresh_dev_btn = QPushButton("Refresh")
        refresh_dev_btn.clicked.connect(self.refresh_devices_async)
        dev_select_row.addWidget(refresh_dev_btn)
        dev_vbox.addLayout(dev_select_row)

        self.device_details_lbl = QLabel("Scanning local ADB devices...")
        self.device_details_lbl.setWordWrap(True)
        self.device_details_lbl.setStyleSheet(
            "background-color: #0f172a; border: 1px solid #1e293b; border-radius: 6px; "
            "padding: 10px; color: #38bdf8; font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 12px;"
        )
        dev_vbox.addWidget(self.device_details_lbl)

        dev_actions_row1 = QHBoxLayout()
        wifi_adb_btn = QPushButton("Wireless ADB / Pair...")
        wifi_adb_btn.setObjectName("accentBtn")
        wifi_adb_btn.clicked.connect(self._open_wireless_adb_dialog)
        dev_actions_row1.addWidget(wifi_adb_btn)

        reconnect_btn = QPushButton("Reconnect Offline")
        reconnect_btn.clicked.connect(self._reconnect_offline_devices)
        dev_actions_row1.addWidget(reconnect_btn)

        restart_adb_btn = QPushButton("Restart Local ADB")
        restart_adb_btn.clicked.connect(self._restart_local_adb)
        dev_actions_row1.addWidget(restart_adb_btn)

        open_shell_btn = QPushButton("Open SSH Terminal")
        open_shell_btn.clicked.connect(self._open_interactive_ssh_window)
        dev_actions_row1.addWidget(open_shell_btn)
        dev_vbox.addLayout(dev_actions_row1)

        left_layout.addWidget(dev_group)
        left_layout.addStretch()
        splitter.addWidget(left_widget)

        # === RIGHT PANEL ===
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(6, 0, 0, 0)
        right_layout.setSpacing(10)

        self.tabs = QTabWidget()
        right_layout.addWidget(self.tabs, 1)

        # Tab 1: Remote ADB Command Executor & Quick Tools
        console_tab = QWidget()
        console_layout = QVBoxLayout(console_tab)
        console_layout.setContentsMargins(10, 10, 10, 10)
        console_layout.setSpacing(8)

        # Quick Actions Grid
        quick_group = QGroupBox("QUICK REMOTE ADB COMMANDS (EXECUTED ON REMOTE SSH SERVER)")
        quick_grid = QGridLayout(quick_group)
        quick_grid.setSpacing(6)

        quick_commands = [
            ("Verify Remote (adb devices -l)", "adb", "devices -l"),
            (
                "Device Model & Props",
                "adb",
                "shell getprop | grep -E 'ro.product.(model|brand|name|device)|ro.build.version.(release|sdk)'",
            ),
            ("Kernel (uname -a)", "adb", "shell uname -a"),
            ("Battery & Thermal", "adb", "shell dumpsys battery"),
            ("Storage (df -h)", "adb", "shell df -h /data /sdcard"),
            ("Top CPU Processes", "adb", "shell top -n 1 -m 12"),
            ("Logcat (Last 60 lines)", "adb", "logcat -d -t 60"),
            ("Remote Server Info", "ssh", "uname -a && adb version"),
        ]
        for idx, (label, mode, cmd_str) in enumerate(quick_commands):
            btn = QPushButton(label)
            btn.clicked.connect(lambda checked=False, m=mode, c=cmd_str: self.run_custom_command(m, c))
            quick_grid.addWidget(btn, idx // 4, idx % 4)

        console_layout.addWidget(quick_group)

        # Remote Server <-> Phone File Push/Pull helper
        transfer_group = QGroupBox("REMOTE SERVER <-> PHONE FILE TRANSFER (VIA TUNNEL)")
        transfer_layout = QHBoxLayout(transfer_group)
        transfer_layout.setSpacing(6)

        self.remote_file_edit = QLineEdit("~/")
        self.remote_file_edit.setPlaceholderText("Path on SSH Server (e.g. ~/build/boot.img)")
        transfer_layout.addWidget(QLabel("Remote Path:"))
        transfer_layout.addWidget(self.remote_file_edit, 1)

        self.phone_file_edit = QLineEdit("/sdcard/Download/")
        self.phone_file_edit.setPlaceholderText("Path on Phone (e.g. /sdcard/Download/)")
        transfer_layout.addWidget(QLabel("Phone Path:"))
        transfer_layout.addWidget(self.phone_file_edit, 1)

        push_btn = QPushButton("Remote Push -> Phone")
        push_btn.clicked.connect(self._remote_push_to_phone)
        transfer_layout.addWidget(push_btn)

        pull_btn = QPushButton("Phone -> Remote Pull")
        pull_btn.clicked.connect(self._remote_pull_from_phone)
        transfer_layout.addWidget(pull_btn)

        console_layout.addWidget(transfer_group)

        # Console Output Area
        self.console_output = QPlainTextEdit()
        self.console_output.setReadOnly(True)
        self.console_output.setPlaceholderText(
            "Remote ADB command output will appear here...\n"
            "Click 'START ADB TUNNEL' to bridge your local Android device to the remote SSH server."
        )
        console_layout.addWidget(self.console_output, 1)

        # Command Input Bar
        cmd_bar = QHBoxLayout()
        self.exec_mode_combo = QComboBox()
        self.exec_mode_combo.addItems([
            "Remote ADB (on SSH Server)",
            "Remote Bash Shell (on SSH Server)",
            "Local PC ADB",
        ])
        cmd_bar.addWidget(self.exec_mode_combo)

        self.cmd_input = HistoryLineEdit()
        self.cmd_input.setPlaceholderText(
            "Enter ADB command (e.g. devices -l, shell getprop ro.product.model, shell dmesg | tail -n 20)..."
        )
        self.cmd_input.returnPressed.connect(self._on_run_input_command)
        cmd_bar.addWidget(self.cmd_input, 1)

        self.run_cmd_btn = QPushButton("Execute")
        self.run_cmd_btn.setObjectName("accentBtn")
        self.run_cmd_btn.clicked.connect(self._on_run_input_command)
        cmd_bar.addWidget(self.run_cmd_btn)

        clear_con_btn = QPushButton("Clear")
        clear_con_btn.clicked.connect(self.console_output.clear)
        cmd_bar.addWidget(clear_con_btn)

        console_layout.addLayout(cmd_bar)
        self.tabs.addTab(console_tab, "Remote ADB Terminal & Executor")

        # Tab 2: Live Tunnel Activity Log
        log_tab = QWidget()
        log_layout = QVBoxLayout(log_tab)
        log_layout.setContentsMargins(10, 10, 10, 10)
        log_layout.setSpacing(8)

        self.activity_log = QPlainTextEdit()
        self.activity_log.setReadOnly(True)
        log_layout.addWidget(self.activity_log, 1)

        log_btn_row = QHBoxLayout()
        log_btn_row.addStretch()
        copy_log_btn = QPushButton("Copy All Logs")
        copy_log_btn.clicked.connect(self._copy_activity_logs)
        log_btn_row.addWidget(copy_log_btn)
        clear_log_btn = QPushButton("Clear Activity Log")
        clear_log_btn.clicked.connect(self.activity_log.clear)
        log_btn_row.addWidget(clear_log_btn)
        log_layout.addLayout(log_btn_row)

        self.tabs.addTab(log_tab, "Live Tunnel & ADB Packet Log")

        splitter.addWidget(right_widget)
        splitter.setSizes([480, 770])

    def _check_startup_dependencies(self) -> None:
        if not self.adb_manager.is_adb_installed():
            self._append_log(
                "MISSING DEPENDENCY: Local 'adb' (Android SDK Platform-Tools) was not found on this machine.",
                "WARN",
            )
            self._append_console(
                "[!] Local 'adb' binary is not installed on this computer.\n"
                "    Click 'Dependencies & Setup' in the top bar (or 'START ADB TUNNEL') to automatically "
                "download and install official Google Platform-Tools.\n"
            )

    def open_dependency_dialog(self) -> None:
        dlg = DependencyDialog(
            self.adb_manager,
            on_updated_callback=self.refresh_devices_async,
            parent=self,
        )
        dlg.exec()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon = None
            return
        self.tray_icon = QSystemTrayIcon(create_app_icon(False), self)
        self.tray_icon.setToolTip("ADBridge - Disconnected")
        menu = QMenu()
        show_act = QAction("Show Window", self)
        show_act.triggered.connect(self.showNormal)
        menu.addAction(show_act)

        self.tray_toggle_act = QAction("Start Tunnel", self)
        self.tray_toggle_act.triggered.connect(self.toggle_tunnel)
        menu.addAction(self.tray_toggle_act)

        menu.addSeparator()
        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(self._quit_app)
        menu.addAction(quit_act)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            if self.isVisible():
                self.activateWindow()
            else:
                self.showNormal()

    def _connect_signals(self) -> None:
        self.signals.log_signal.connect(self._append_log)
        self.signals.state_signal.connect(self._on_tunnel_state_changed)
        self.signals.devices_updated.connect(self._on_devices_updated)
        self.signals.cmd_finished.connect(self._on_cmd_finished)

    # === Profile Management ===

    def _refresh_profile_combo(self) -> None:
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        active_idx = 0
        for i, p in enumerate(self.cfg.profiles):
            target_str = f"{p.username}@{p.host}:{p.port}" if p.host else "unconfigured"
            self.profile_combo.addItem(f"{p.name} ({target_str})", p.name)
            if p.name == self.cfg.active_profile:
                active_idx = i
        self.profile_combo.setCurrentIndex(active_idx)
        self.profile_combo.blockSignals(False)

    def _load_active_profile_into_ui(self) -> None:
        self._refresh_profile_combo()
        p = self.cfg.get_active_profile()
        self.host_edit.setText(p.host)
        self.port_spin.setValue(p.port)
        self.user_edit.setText(p.username)
        self.pass_edit.setText(p.password)
        self.key_edit.setText(p.key_path)
        self.remote_adb_spin.setValue(p.remote_adb_port)
        self.local_adb_spin.setValue(p.local_adb_port)
        self.auto_reconnect_cb.setChecked(p.auto_reconnect)
        self.block_kill_cb.setChecked(p.block_remote_kill)
        self.lock_device_cb.setChecked(p.lock_selected_device)
        self.ssh_cmd_edit.blockSignals(True)
        if p.host and p.username:
            self.ssh_cmd_edit.setText(f"ssh {p.username}@{p.host} -p{p.port}")
        else:
            self.ssh_cmd_edit.clear()
        self.ssh_cmd_edit.blockSignals(False)

    def _collect_profile_from_ui(self, profile_name: Optional[str] = None) -> ServerProfile:
        current = self.cfg.get_active_profile()
        name = profile_name or current.name
        return ServerProfile(
            name=name,
            host=self.host_edit.text().strip(),
            port=int(self.port_spin.value()),
            username=self.user_edit.text().strip(),
            password=self.pass_edit.text(),
            key_path=self.key_edit.text().strip(),
            remote_adb_port=int(self.remote_adb_spin.value()),
            local_adb_port=int(self.local_adb_spin.value()),
            auto_reconnect=self.auto_reconnect_cb.isChecked(),
            block_remote_kill=self.block_kill_cb.isChecked(),
            lock_selected_device=self.lock_device_cb.isChecked(),
        )

    def _on_profile_selected(self, idx: int) -> None:
        if idx < 0:
            return
        prof_name = self.profile_combo.itemData(idx)
        if prof_name:
            self.cfg.active_profile = prof_name
            save_config(self.cfg)
            self._load_active_profile_into_ui()

    def _save_current_profile(self) -> None:
        prof = self._collect_profile_from_ui()
        self.cfg.upsert_profile(prof)
        self.cfg.auto_connect_on_startup = self.auto_start_cb.isChecked()
        save_config(self.cfg)
        self.tunnel.profile = prof
        self._refresh_profile_combo()
        self._append_log(
            f"Saved server profile '{prof.name}' ({prof.username}@{prof.host}:{prof.port}).",
            "SUCCESS",
        )

    def _create_new_profile(self) -> None:
        name, ok = QInputDialog.getText(
            self, "New Server Profile", "Enter a name for this SSH server profile:"
        )
        if not ok or not name.strip():
            return
        prof = self._collect_profile_from_ui(profile_name=name.strip())
        self.cfg.upsert_profile(prof)
        save_config(self.cfg)
        self._load_active_profile_into_ui()
        self._append_log(f"Created new profile '{prof.name}'.", "SUCCESS")

    def _delete_current_profile(self) -> None:
        current_name = self.cfg.active_profile
        if not self.cfg.delete_profile(current_name):
            QMessageBox.information(self, "Cannot Delete", "At least one server profile must remain.")
            return
        save_config(self.cfg)
        self._load_active_profile_into_ui()
        self._append_log(f"Deleted profile '{current_name}'.", "WARN")

    def _on_ssh_cmd_text_changed(self, text: str) -> None:
        parsed = parse_ssh_command(text)
        if parsed.get("host"):
            self.host_edit.setText(parsed["host"])
        if parsed.get("username"):
            self.user_edit.setText(parsed["username"])
        if parsed.get("port"):
            self.port_spin.setValue(parsed["port"])
        if parsed.get("key_path"):
            self.key_edit.setText(parsed["key_path"])

    def _apply_ssh_cmd_string(self) -> None:
        parsed = parse_ssh_command(self.ssh_cmd_edit.text())
        if not parsed:
            QMessageBox.warning(self, "Invalid SSH String", "Could not parse host/user from SSH command.")
            return
        if parsed.get("host"):
            self.host_edit.setText(parsed["host"])
        if parsed.get("username"):
            self.user_edit.setText(parsed["username"])
        if parsed.get("port"):
            self.port_spin.setValue(parsed["port"])
        if parsed.get("key_path"):
            self.key_edit.setText(parsed["key_path"])
        self._append_log(
            f"Parsed SSH target -> {self.user_edit.text()}@{self.host_edit.text()}:{self.port_spin.value()}",
            "INFO",
        )

    def _toggle_password_visibility(self, checked: bool) -> None:
        self.pass_edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.show_pw_btn.setText("Hide" if checked else "Show")

    def _browse_ssh_key(self) -> None:
        ssh_dir = os.path.expanduser("~/.ssh")
        path, _ = QFileDialog.getOpenFileName(
            self, "Select SSH Private Key", ssh_dir if os.path.isdir(ssh_dir) else ""
        )
        if path:
            self.key_edit.setText(path)

    # === Local ADB Devices ===

    def refresh_devices_async(self) -> None:
        if self._refreshing_devices:
            return
        self._refreshing_devices = True
        local_port = int(self.local_adb_spin.value())

        def worker():
            try:
                devs = self.adb_manager.list_devices(enrich=True, port=local_port)
                self.signals.devices_updated.emit(devs)
            finally:
                self._refreshing_devices = False

        threading.Thread(target=worker, daemon=True).start()

    def _on_devices_updated(self, devs: List[AdbDevice]) -> None:
        self.devices = devs
        prev_serial = self.device_combo.currentData() or self.cfg.selected_device_serial

        self.device_combo.blockSignals(True)
        self.device_combo.clear()

        if not self.adb_manager.is_adb_installed():
            self.device_combo.addItem("Local ADB not installed (Click 'Dependencies & Setup')", "")
            self.device_details_lbl.setText(
                "MISSING LOCAL ADB: Android SDK Platform-Tools (adb) is not installed.\n"
                "Click 'Dependencies & Setup' at the top or click 'START ADB TUNNEL' to auto-install it."
            )
            self.device_combo.blockSignals(False)
            return

        if not devs:
            self.device_combo.addItem("No local ADB devices detected", "")
            self.device_details_lbl.setText(
                "No Android device currently detected on this computer.\n"
                "• Connect via USB with 'USB Debugging' enabled in Developer Options, or\n"
                "• Click 'Wireless ADB / Pair...' to connect over Wi-Fi."
            )
            self.device_combo.blockSignals(False)
            return

        selected_idx = 0
        for i, d in enumerate(devs):
            self.device_combo.addItem(d.display_name, d.serial)
            if d.serial == prev_serial:
                selected_idx = i

        self.device_combo.setCurrentIndex(selected_idx)
        self.device_combo.blockSignals(False)
        self._on_device_selection_changed(selected_idx)

    def _on_device_selection_changed(self, idx: int) -> None:
        if idx < 0 or idx >= len(self.devices):
            return
        dev = self.devices[idx]
        self.cfg.selected_device_serial = dev.serial
        self.tunnel.selected_device_serial = dev.serial

        state_note = dev.state.upper()
        if dev.state == "unauthorized":
            state_note = "UNAUTHORIZED (Unlock phone & accept 'Allow USB Debugging' prompt!)"
        elif dev.state == "offline":
            state_note = "OFFLINE (Click 'Reconnect Offline' or replug cable)"

        details = (
            f"Serial:       {dev.serial}  [{dev.connection_type}]\n"
            f"Device:       {dev.friendly_model} (Codename: {dev.device_codename or 'N/A'} / Product: {dev.product or 'N/A'})\n"
            f"State:        {state_note}   |   Transport ID: {dev.transport_id or 'N/A'}\n"
            f"System:       Android {dev.android_version or 'N/A'} (SDK {dev.sdk_version or 'N/A'})   |   "
            f"ARCH: {dev.cpu_abi or 'N/A'}   |   Battery: {dev.battery_level + '%' if dev.battery_level else 'N/A'}"
        )
        self.device_details_lbl.setText(details)

    def _restart_local_adb(self) -> None:
        port = int(self.local_adb_spin.value())
        self._append_log("Restarting local ADB server...", "INFO")

        def worker():
            ok, msg = self.adb_manager.restart_server(port)
            self.signals.log_signal.emit(msg, "SUCCESS" if ok else "ERROR")
            self.refresh_devices_async()

        threading.Thread(target=worker, daemon=True).start()

    def _reconnect_offline_devices(self) -> None:
        port = int(self.local_adb_spin.value())
        self._append_log("Reconnecting offline/unauthorized ADB devices...", "INFO")

        def worker():
            ok, msg = self.adb_manager.reconnect_offline(port)
            self.signals.log_signal.emit(msg, "SUCCESS" if ok else "WARN")
            self.refresh_devices_async()

        threading.Thread(target=worker, daemon=True).start()

    def _open_wireless_adb_dialog(self) -> None:
        serial = self.device_combo.currentData() or ""
        local_port = int(self.local_adb_spin.value())
        dlg = WirelessAdbDialog(self.adb_manager, serial, local_port, parent=self)
        dlg.exec()
        self.refresh_devices_async()

    def _open_interactive_ssh_window(self) -> None:
        p = self._collect_profile_from_ui()
        if not p.host or not p.username:
            QMessageBox.warning(self, "Missing Server Info", "Please enter Server Host/IP and Username first.")
            return
        if not shutil.which("ssh"):
            QMessageBox.warning(
                self,
                "Missing OpenSSH Client",
                "System 'ssh' client was not found in PATH. Install OpenSSH Client or use the built-in Remote Terminal.",
            )
            return
        ssh_cmd = f"ssh {p.username}@{p.host} -p {p.port}"
        try:
            if os.name == "nt":
                subprocess.Popen(
                    [
                        "powershell",
                        "-NoExit",
                        "-Command",
                        f"Write-Host 'Connecting: {ssh_cmd}' -ForegroundColor Cyan; {ssh_cmd}",
                    ],
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
            else:
                for term in ["x-terminal-emulator", "gnome-terminal", "konsole", "xterm"]:
                    if shutil.which(term):
                        subprocess.Popen([term, "-e", ssh_cmd])
                        break
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not launch interactive SSH window: {e}")

    # === Tunnel Control ===

    def toggle_tunnel(self) -> None:
        if self.tunnel.state in ("CONNECTED", "CONNECTING", "RECONNECTING"):
            self.stop_tunnel()
        else:
            self.start_tunnel()

    def start_tunnel(self) -> None:
        prof = self._collect_profile_from_ui()
        if not prof.host or not prof.username:
            QMessageBox.warning(
                self,
                "Server Not Configured",
                "Please enter the SSH Server Host/IP and Username (or paste your SSH string) before starting the tunnel.",
            )
            return
        self.cfg.upsert_profile(prof)
        self.cfg.auto_connect_on_startup = self.auto_start_cb.isChecked()
        save_config(self.cfg)

        serial = self.device_combo.currentData() or ""
        self.tunnel.start(prof, selected_device_serial=serial)

    def stop_tunnel(self) -> None:
        self.tunnel.stop()

    def test_ssh_connection(self) -> None:
        prof = self._collect_profile_from_ui()
        if not prof.host or not prof.username:
            QMessageBox.warning(self, "Server Not Configured", "Please enter Server Host/IP and Username first.")
            return
        self.cfg.upsert_profile(prof)
        save_config(self.cfg)
        self.tunnel.profile = prof
        self._append_log(f"Testing SSH connection to {prof.username}@{prof.host}:{prof.port}...", "INFO")
        self.run_custom_command("ssh", "echo 'SSH Connection OK:' $(uname -n -r) && adb version")

    def _on_tunnel_state_changed(self, state: str) -> None:
        if state == "CONNECTED":
            p = self.tunnel.profile
            host_label = f"{p.username}@{p.host}:{self.tunnel.bound_remote_port}" if p else "ACTIVE"
            self.status_badge.setText(f"[*] TUNNEL ACTIVE ({host_label})")
            self.status_badge.setStyleSheet(
                "font-size: 12px; font-weight: 800; color: #34d399; background-color: #062e22; "
                "padding: 6px 14px; border-radius: 6px; border: 1px solid #059669;"
            )
            self.toggle_tunnel_btn.setText("STOP ADB TUNNEL")
            self.toggle_tunnel_btn.setObjectName("primaryStopBtn")
            self.toggle_tunnel_btn.style().unpolish(self.toggle_tunnel_btn)
            self.toggle_tunnel_btn.style().polish(self.toggle_tunnel_btn)
            self.setWindowIcon(create_app_icon(True))
            if self.tray_icon:
                self.tray_icon.setIcon(create_app_icon(True))
                self.tray_icon.setToolTip(f"ADBridge - Connected ({host_label})")
                self.tray_toggle_act.setText("Stop Tunnel")
        elif state in ("CONNECTING", "RECONNECTING"):
            self.status_badge.setText(f"[*] {state}...")
            self.status_badge.setStyleSheet(
                "font-size: 12px; font-weight: 800; color: #fbbf24; background-color: #291d05; "
                "padding: 6px 14px; border-radius: 6px; border: 1px solid #d97706;"
            )
            self.toggle_tunnel_btn.setText("STOP / CANCEL")
            self.toggle_tunnel_btn.setObjectName("primaryStopBtn")
            self.toggle_tunnel_btn.style().unpolish(self.toggle_tunnel_btn)
            self.toggle_tunnel_btn.style().polish(self.toggle_tunnel_btn)
        else:
            self.status_badge.setText("[*] DISCONNECTED")
            self.status_badge.setStyleSheet(
                "font-size: 12px; font-weight: 800; color: #f87171; background-color: #1f1215; "
                "padding: 6px 14px; border-radius: 6px; border: 1px solid #7f1d1d;"
            )
            self.toggle_tunnel_btn.setText("START ADB TUNNEL")
            self.toggle_tunnel_btn.setObjectName("primaryStartBtn")
            self.toggle_tunnel_btn.style().unpolish(self.toggle_tunnel_btn)
            self.toggle_tunnel_btn.style().polish(self.toggle_tunnel_btn)
            self.setWindowIcon(create_app_icon(False))
            if self.tray_icon:
                self.tray_icon.setIcon(create_app_icon(False))
                self.tray_icon.setToolTip("ADBridge - Disconnected")
                self.tray_toggle_act.setText("Start Tunnel")

    def _update_telemetry_ui(self) -> None:
        up = format_duration(self.tunnel.uptime_seconds)
        req = self.tunnel.total_requests
        act = self.tunnel.active_channels
        tx = format_bytes(self.tunnel.bytes_tx)
        rx = format_bytes(self.tunnel.bytes_rx)
        self.stats_lbl.setText(
            f"Uptime: {up}  |  ADB Requests: {req}  |  Active: {act}  |  TX: {tx}  |  RX: {rx}"
        )

    # === Command Execution ===

    def _on_run_input_command(self) -> None:
        raw = self.cmd_input.text().strip()
        if not raw:
            return
        self.cmd_input.add_history(raw)
        self.cmd_input.clear()

        idx = self.exec_mode_combo.currentIndex()
        if idx == 0:
            self.run_custom_command("adb", raw)
        elif idx == 1:
            self.run_custom_command("ssh", raw)
        else:
            self.run_custom_command("local_adb", raw)

    def run_custom_command(self, mode: str, cmd_str: str) -> None:
        if self._cmd_running:
            self._append_console("[Busy] Another command is currently running, please wait...\n")
            return

        prof = self._collect_profile_from_ui()
        if mode in ("adb", "ssh") and (not prof.host or not prof.username):
            QMessageBox.warning(self, "Server Not Configured", "Please configure SSH Server Host/IP and Username first.")
            return

        self.tunnel.profile = prof
        serial = self.device_combo.currentData() or ""

        self._cmd_running = True
        self.run_cmd_btn.setEnabled(False)
        self.tabs.setCurrentIndex(0)

        if mode == "adb":
            clean = cmd_str[4:].strip() if cmd_str.lower().startswith("adb ") else cmd_str
            header = f"{prof.username}@{prof.host} $ adb {clean}"
        elif mode == "ssh":
            header = f"{prof.username}@{prof.host} $ {cmd_str}"
        else:
            clean = cmd_str[4:].strip() if cmd_str.lower().startswith("adb ") else cmd_str
            header = f"local-pc $ adb {clean}"

        self._append_console(f"\n> {header}\n")

        def worker():
            try:
                if mode == "adb":
                    code, out, err, ms = self.tunnel.execute_remote_adb(
                        cmd_str, device_serial=serial, timeout=90
                    )
                elif mode == "ssh":
                    code, out, err, ms = self.tunnel.execute_remote_command(cmd_str, timeout=90)
                else:
                    t0 = time.perf_counter()
                    args = cmd_str.split()
                    if args and args[0].lower() == "adb":
                        args = args[1:]
                    code, out, err = self.adb_manager.run_local_adb(args, timeout=60)
                    ms = int((time.perf_counter() - t0) * 1000)
                self.signals.cmd_finished.emit(header, code, out, err, ms)
            except Exception as e:
                self.signals.cmd_finished.emit(header, -1, "", str(e), 0)

        threading.Thread(target=worker, daemon=True).start()

    def _on_cmd_finished(self, header: str, code: int, out: str, err: str, ms: int) -> None:
        self._cmd_running = False
        self.run_cmd_btn.setEnabled(True)
        body = ""
        if out.strip():
            body += out.rstrip() + "\n"
        if err.strip():
            body += f"[stderr] {err.rstrip()}\n"
        if not body:
            body = "(no output)\n"
        status_tag = "OK" if code == 0 else f"EXIT {code}"
        body += f"--- [{status_tag} in {ms} ms] ---\n"
        self._append_console(body)

    def _remote_push_to_phone(self) -> None:
        rem = self.remote_file_edit.text().strip()
        ph = self.phone_file_edit.text().strip()
        if not rem or not ph:
            QMessageBox.warning(self, "Missing Paths", "Specify both Remote Path and Phone Path.")
            return
        self.run_custom_command("adb", f"push {rem} {ph}")

    def _remote_pull_from_phone(self) -> None:
        rem = self.remote_file_edit.text().strip()
        ph = self.phone_file_edit.text().strip()
        if not rem or not ph:
            QMessageBox.warning(self, "Missing Paths", "Specify both Phone Path and Remote Path.")
            return
        self.run_custom_command("adb", f"pull {ph} {rem}")

    # === Logging Helpers ===

    def _append_console(self, text: str) -> None:
        self.console_output.moveCursor(QTextCursor.End)
        self.console_output.insertPlainText(text)
        self.console_output.moveCursor(QTextCursor.End)

    def _append_log(self, msg: str, level: str = "INFO") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] [{level:<7}] {msg}\n"
        self.activity_log.moveCursor(QTextCursor.End)
        self.activity_log.insertPlainText(line)
        self.activity_log.moveCursor(QTextCursor.End)

        if level in ("SUCCESS", "ERROR"):
            self._append_console(f"[{ts}] {msg}\n")

    def _copy_activity_logs(self) -> None:
        QApplication.clipboard().setText(self.activity_log.toPlainText())

    def _shutdown_cleanly(self) -> None:
        try:
            self.telemetry_timer.stop()
            self.device_timer.stop()
        except Exception:
            pass
        if self.tray_icon:
            self.tray_icon.hide()
        self.tunnel._running = False
        threading.Thread(target=self.tunnel.stop, daemon=True).start()

    def _quit_app(self) -> None:
        self._shutdown_cleanly()
        QApplication.quit()

    def closeEvent(self, event) -> None:
        self._shutdown_cleanly()
        event.accept()
        QApplication.quit()
