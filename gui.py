"""
ADBridge desktop GUI.

Layout: a sidebar with pages (Overview, Devices, Wireless, Files, Server, Terminal, Activity)
on the left and the active page on the right. All slow work (adb calls, SSH, network scans)
runs on worker threads; results are marshalled back to the Qt thread through `_Invoker`.
"""

import html
import os
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from typing import Callable, List, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QIntValidator,
    QKeyEvent,
    QPainter,
    QPixmap,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from config import USER_DATA_DIR, AppConfig, ServerProfile, load_config, parse_ssh_command, save_config
from dependencies import auto_install_local_adb, check_all_dependencies, install_python_packages
from tunnel_engine import AdbDevice, AdbSshTunnel, LocalAdbManager, MdnsService, scan_subnet_for_adb

# --------------------------------------------------------------------------------------
# Theme
# --------------------------------------------------------------------------------------

BG = "#0e1014"
SIDEBAR = "#12151b"
SURFACE = "#171b22"
SURFACE_2 = "#1e232c"
BORDER = "#272d38"
TEXT = "#e7eaf0"
MUTED = "#8a93a6"
FAINT = "#5c6477"
ACCENT = "#5b8cff"
GREEN = "#3ecf8e"
AMBER = "#f5b14c"
RED = "#f26d6d"

LEVEL_COLORS = {
    "INFO": MUTED,
    "SUCCESS": GREEN,
    "WARN": AMBER,
    "ERROR": RED,
    "ADB": "#8fb3ff",
}

# Segoe Fluent Icons / MDL2 glyphs (Windows). Falls back to no glyph elsewhere.
GLYPHS = {
    "overview": "",
    "devices": "",
    "wireless": "",
    "server": "",
    "terminal": "",
    "activity": "",
    "files": "",
    "system": "",
    "arrow": "",
    "phone": "",
    "pc": "",
    "usb": "",
    "emulator": "",
}

_ICON_FONT: Optional[str] = None


def icon_font() -> Optional[str]:
    global _ICON_FONT
    if _ICON_FONT is None:
        fams = set(QFontDatabase.families())
        _ICON_FONT = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in fams), "")
    return _ICON_FONT or None


_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
    '<path d="{d}" stroke="{c}" stroke-width="1.6" fill="none" stroke-linecap="round" '
    'stroke-linejoin="round"/></svg>'
)


def _write_ui_assets() -> dict:
    """Writes the tiny SVGs the stylesheet needs (combo arrow, checkbox tick)."""
    ui_dir = os.path.join(USER_DATA_DIR, "ui")
    os.makedirs(ui_dir, exist_ok=True)
    assets = {
        "arrow": (
            "arrow-down.svg",
            f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            f'<path d="M1.5 3.5 L5 7 L8.5 3.5" stroke="{MUTED}" stroke-width="1.6" fill="none" '
            f'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        ),
        "arrow_up": (
            "arrow-up.svg",
            f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            f'<path d="M1.5 6.5 L5 3 L8.5 6.5" stroke="{MUTED}" stroke-width="1.6" fill="none" '
            f'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        ),
        "nav_back": ("nav-back.svg", _ICON_SVG.format(d="M13 8 H3.5 M7.5 4 L3.5 8 L7.5 12", c=MUTED)),
        "nav_up": ("nav-up.svg", _ICON_SVG.format(d="M8 13 V3.5 M4 7.5 L8 3.5 L12 7.5", c=MUTED)),
        "nav_refresh": ("nav-refresh.svg", _ICON_SVG.format(
            d="M13 8 A5 5 0 1 1 11.5 4.4 M12.2 1.8 V4.9 H9.1", c=MUTED)),
        "check": (
            "check.svg",
            '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
            '<path d="M2.5 6.2 L5 8.6 L9.6 3.6" stroke="#ffffff" stroke-width="1.8" fill="none" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        ),
    }
    paths = {}
    for key, (fname, svg) in assets.items():
        path = os.path.join(ui_dir, fname)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(svg)
        except Exception:
            pass
        paths[key] = path.replace("\\", "/")
    return paths


def _first_font(candidates: List[str], fallback) -> str:
    fams = set(QFontDatabase.families())
    for c in candidates:
        if c in fams:
            return c
    return QFontDatabase.systemFont(fallback).family()


def ui_fonts() -> tuple:
    """Picks installed UI / monospace fonts per platform (Windows, macOS, Linux)."""
    ui = _first_font(
        ["Segoe UI Variable Text", "Segoe UI", "SF Pro Text", ".AppleSystemUIFont", "Helvetica Neue",
         "Inter", "Cantarell", "Ubuntu", "Noto Sans", "DejaVu Sans"],
        QFontDatabase.GeneralFont,
    )
    mono = _first_font(
        ["Cascadia Mono", "Consolas", "SF Mono", "Menlo", "JetBrains Mono", "Ubuntu Mono",
         "DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono"],
        QFontDatabase.FixedFont,
    )
    return ui, mono


def build_stylesheet() -> str:
    a = _write_ui_assets()
    ui_font, mono_font = ui_fonts()
    return f"""
* {{
    font-family: '{ui_font}';
    font-size: 10pt;
    color: {TEXT};
}}
QMainWindow, QDialog {{ background: {BG}; }}
QWidget#page, QWidget#pageBody, QScrollArea, QScrollArea > QWidget > QWidget {{ background: {BG}; }}
QToolTip {{ background: {SURFACE_2}; color: {TEXT}; border: 1px solid {BORDER}; padding: 6px; }}

/* Sidebar */
QFrame#sidebar {{ background: {SIDEBAR}; border-right: 1px solid {BORDER}; }}
QLabel#brand {{ font-size: 15pt; font-weight: 700; }}
QLabel#brandSub {{ color: {FAINT}; font-size: 8.5pt; }}
QPushButton#nav {{
    background: transparent; border: none; border-radius: 8px;
    padding: 0; text-align: left; min-height: 38px;
}}
QPushButton#nav:hover {{ background: {SURFACE}; }}
QPushButton#nav:checked {{ background: {SURFACE_2}; }}
QFrame#tunnelBox {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px; }}

/* Typography */
QLabel#pageTitle {{ font-size: 18pt; font-weight: 700; }}
QLabel#pageSub {{ color: {MUTED}; }}
QLabel#cardTitle {{ font-size: 11pt; font-weight: 600; }}
QLabel#cardSub, QLabel#muted {{ color: {MUTED}; }}
QLabel#faint {{ color: {FAINT}; font-size: 9pt; }}
QLabel#caption {{ color: {FAINT}; font-size: 8pt; font-weight: 700; letter-spacing: 1px; }}
QLabel#bigValue {{ font-size: 13pt; font-weight: 600; }}
QLabel#statValue {{ font-size: 15pt; font-weight: 600; font-family: '{mono_font}'; }}
QLabel#mono, QLineEdit#mono {{ font-family: '{mono_font}'; }}
QLabel#fieldLabel {{ color: {MUTED}; font-size: 9pt; font-weight: 600; }}

/* Cards */
QFrame#card {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#cardInner {{ background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#deviceRow {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#deviceRow:hover {{ border-color: #36405a; }}
QFrame#deviceRow[selected="true"] {{ border: 1px solid {ACCENT}; background: #182033; }}
QFrame#hint {{ background: #151c2b; border: 1px solid #22304d; border-radius: 10px; }}
QFrame#warnBox {{ background: #2a2113; border: 1px solid #5a4319; border-radius: 10px; }}

/* Pills / badges */
QLabel#pill {{ border-radius: 10px; padding: 3px 10px; font-size: 8.5pt; font-weight: 700; }}
QLabel#pill[kind="ok"] {{ background: #12332a; color: {GREEN}; }}
QLabel#pill[kind="warn"] {{ background: #352a14; color: {AMBER}; }}
QLabel#pill[kind="err"] {{ background: #3a1c1f; color: {RED}; }}
QLabel#pill[kind="info"] {{ background: #1a2645; color: #8fb3ff; }}
QLabel#pill[kind="off"] {{ background: {SURFACE_2}; color: {MUTED}; }}

/* Inputs */
QLineEdit, QComboBox, QPlainTextEdit {{
    background: {BG}; border: 1px solid {BORDER}; border-radius: 8px;
    padding: 7px 10px; selection-background-color: {ACCENT};
}}
QLineEdit:hover, QComboBox:hover {{ border-color: #36405a; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QLineEdit:disabled {{ color: {FAINT}; }}
QComboBox {{ padding-right: 28px; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url({a['arrow']}); width: 10px; height: 10px; }}
QComboBox QAbstractItemView {{
    background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 8px;
    selection-background-color: #26324d; outline: none; padding: 4px;
}}
QPlainTextEdit#console {{
    background: #0a0c10; font-family: '{mono_font}'; font-size: 9.5pt;
    padding: 10px; border-radius: 10px;
}}

/* Buttons */
QPushButton, QToolButton {{
    background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 8px;
    padding: 7px 14px; font-weight: 600;
}}
QPushButton:hover, QToolButton:hover {{ background: #262c38; border-color: #36405a; }}
QPushButton:pressed {{ background: {SURFACE}; }}
QPushButton:disabled {{ color: {FAINT}; background: {SURFACE}; border-color: {SURFACE_2}; }}
QToolButton::menu-indicator {{ image: url({a['arrow']}); subcontrol-position: right center; right: 8px; }}
QToolButton {{ padding-right: 26px; }}
QPushButton[variant="primary"] {{ background: {ACCENT}; border-color: {ACCENT}; color: white; }}
QPushButton[variant="primary"]:hover {{ background: #4a7af0; }}
QPushButton[variant="success"] {{ background: #1f9d68; border-color: #1f9d68; color: white; }}
QPushButton[variant="success"]:hover {{ background: #1a8a5b; }}
QPushButton[variant="danger"] {{ background: #c94a4a; border-color: #c94a4a; color: white; }}
QPushButton[variant="danger"]:hover {{ background: #b33f3f; }}
QPushButton[variant="ghost"] {{ background: transparent; border-color: transparent; color: {MUTED}; }}
QPushButton[variant="ghost"]:hover {{ background: {SURFACE_2}; color: {TEXT}; }}
QPushButton[size="lg"] {{ padding: 12px 22px; font-size: 11pt; border-radius: 10px; }}
QPushButton[size="sm"] {{ padding: 4px 10px; font-size: 9pt; }}
QPushButton[size="icon"] {{ padding: 0; min-width: 30px; max-width: 30px; min-height: 30px; max-height: 30px; }}

QMenu {{ background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 8px; padding: 4px; }}
QMenu::item {{ padding: 7px 16px; border-radius: 6px; }}
QMenu::item:selected {{ background: #26324d; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}

/* Checkboxes */
QCheckBox {{ spacing: 10px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px; border-radius: 5px; border: 1px solid #3a4253; background: {BG};
}}
QCheckBox::indicator:hover {{ border-color: {ACCENT}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: url({a['check']}); }}

/* Segmented tabs */
QTabWidget::pane {{ border: none; background: transparent; top: 6px; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
    background: {SURFACE_2}; color: {MUTED}; padding: 7px 16px; margin-right: 4px;
    border: 1px solid {BORDER}; border-radius: 8px; font-weight: 600;
}}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTabBar::tab:selected {{ background: #26324d; color: {TEXT}; border-color: #34446b; }}

/* Scrollbars */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #2b3240; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: #3a4356; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #2b3240; border-radius: 4px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* File manager */
QTreeWidget {{
    background: {BG}; border: 1px solid {BORDER}; border-radius: 8px; outline: none;
    selection-background-color: #26324d;
}}
QTreeWidget::item {{ padding: 5px 2px; border: none; }}
QTreeWidget::item:hover {{ background: #161b25; }}
QTreeWidget::item:selected {{ background: #26324d; color: {TEXT}; }}
QHeaderView {{ background: transparent; border: none; }}
QHeaderView::section {{
    background: {BG}; color: {FAINT}; border: none; border-bottom: 1px solid {BORDER};
    padding: 6px 8px; font-size: 8.5pt; font-weight: 700;
}}
QHeaderView::section:hover {{ color: {TEXT}; }}
QHeaderView::down-arrow {{ image: url({a['arrow']}); width: 9px; height: 9px; subcontrol-position: center right; right: 6px; }}
QHeaderView::up-arrow {{ image: url({a['arrow_up']}); width: 9px; height: 9px; subcontrol-position: center right; right: 6px; }}
QProgressBar {{ background: {BG}; border: 1px solid {BORDER}; border-radius: 4px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QSplitter::handle {{ background: transparent; }}

QLabel#toast {{
    background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 10px;
    padding: 10px 16px; font-weight: 600;
}}
QLabel#toast[kind="ok"] {{ border-color: #1f6e4d; }}
QLabel#toast[kind="err"] {{ border-color: #7a2f33; }}
QLabel#toast[kind="warn"] {{ border-color: #6b5220; }}
"""


# --------------------------------------------------------------------------------------
# Small helpers & widgets
# --------------------------------------------------------------------------------------


def format_bytes(num: float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if abs(num) < 1024.0 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} GB"


def format_duration(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def create_app_icon(connected: bool = False) -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(GREEN if connected else ACCENT))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QColor("#ffffff"))
    p.setFont(QFont("Segoe UI", 16, QFont.Bold))
    p.drawText(pix.rect(), Qt.AlignCenter, "ADB")
    p.end()
    return QIcon(pix)


def remote_quote(path: str) -> str:
    """shlex.quote for a server path, but keeps a leading ~ so the remote shell still expands it."""
    if path == "~":
        return path
    if path.startswith("~/"):
        rest = path[2:]
        return "~/" + (shlex.quote(rest) if rest else "")
    return shlex.quote(path)


def repolish(w: QWidget) -> None:
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


def label(text: str = "", name: Optional[str] = None, wrap: bool = False) -> QLabel:
    lbl = QLabel(text)
    if name:
        lbl.setObjectName(name)
    if wrap:
        lbl.setWordWrap(True)
    return lbl


def glyph_label(key: str, size: int = 14, color: str = MUTED) -> QLabel:
    lbl = QLabel()
    fam = icon_font()
    lbl.setProperty("glyphSize", size)
    if fam:
        lbl.setText(GLYPHS.get(key, ""))
    set_glyph_color(lbl, color)
    lbl.setFixedWidth(size + 8 if fam else 0)
    lbl.setAlignment(Qt.AlignCenter)
    return lbl


def set_glyph_color(lbl: QLabel, color: str) -> None:
    # The font must live in the widget's own stylesheet, otherwise the global `*` rule overrides it.
    fam = icon_font()
    size = lbl.property("glyphSize") or 14
    font_css = f"font-family: '{fam}'; font-size: {size}px;" if fam else ""
    lbl.setStyleSheet(f"color: {color}; background: transparent; {font_css}")


def button(
    text: str,
    slot: Optional[Callable] = None,
    variant: Optional[str] = None,
    size: Optional[str] = None,
    tip: Optional[str] = None,
) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    if variant:
        b.setProperty("variant", variant)
    if size:
        b.setProperty("size", size)
    if tip:
        b.setToolTip(tip)
    if slot:
        b.clicked.connect(lambda checked=False: slot())
    return b


def set_variant(b: QPushButton, variant: str) -> None:
    b.setProperty("variant", variant)
    repolish(b)


def card(margins: int = 18, spacing: int = 12, name: str = "card") -> tuple:
    frame = QFrame()
    frame.setObjectName(name)
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(margins, margins, margins, margins)
    lay.setSpacing(spacing)
    return frame, lay


def card_header(title: str, subtitle: str = "", right: Optional[QWidget] = None) -> QWidget:
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    col = QVBoxLayout()
    col.setSpacing(2)
    col.addWidget(label(title, "cardTitle"))
    if subtitle:
        col.addWidget(label(subtitle, "cardSub", wrap=True))
    h.addLayout(col, 1)
    if right is not None:
        h.addWidget(right, 0, Qt.AlignTop)
    return w


def field(caption: str, widget: QWidget) -> QWidget:
    w = QWidget()
    v = QVBoxLayout(w)
    v.setContentsMargins(0, 0, 0, 0)
    v.setSpacing(5)
    v.addWidget(label(caption, "fieldLabel"))
    v.addWidget(widget)
    return w


def hrow(*widgets, spacing: int = 8, stretch_index: Optional[int] = None) -> QHBoxLayout:
    h = QHBoxLayout()
    h.setSpacing(spacing)
    for i, w in enumerate(widgets):
        if w is None:
            h.addStretch(1)
        elif isinstance(w, int):
            h.addSpacing(w)
        else:
            h.addWidget(w, 1 if i == stretch_index else 0)
    return h


class PortEdit(QLineEdit):
    """Numeric port field with the same value()/setValue() API as QSpinBox."""

    def __init__(self, default: int, minimum: int = 1, maximum: int = 65535):
        super().__init__(str(default))
        self._default = default
        self.setValidator(QIntValidator(minimum, maximum, self))
        self.setMaximumWidth(160)

    def value(self) -> int:
        try:
            return int(self.text())
        except ValueError:
            return self._default

    def setValue(self, v: int) -> None:
        self.setText(str(v))


class Pill(QLabel):
    def __init__(self, text: str = "", kind: str = "off"):
        super().__init__(text)
        self.setObjectName("pill")
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.set(text, kind)

    def set(self, text: str, kind: str) -> None:
        self.setText(text)
        self.setProperty("kind", kind)
        repolish(self)


class StatTile(QFrame):
    def __init__(self, caption: str, value: str = "—"):
        super().__init__()
        self.setObjectName("card")
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(4)
        v.addWidget(label(caption.upper(), "caption"))
        self.value = label(value, "statValue")
        v.addWidget(self.value)


class HistoryLineEdit(QLineEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.history: List[str] = []
        self.history_index = -1

    def add_history(self, cmd: str) -> None:
        cmd = cmd.strip()
        if cmd and (not self.history or self.history[-1] != cmd):
            self.history.append(cmd)
        self.history_index = len(self.history)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key_Up and self.history:
            self.history_index = max(0, self.history_index - 1)
            self.setText(self.history[self.history_index])
            return
        if event.key() == Qt.Key_Down and self.history:
            self.history_index = min(len(self.history), self.history_index + 1)
            self.setText("" if self.history_index == len(self.history) else self.history[self.history_index])
            return
        super().keyPressEvent(event)


class NavButton(QPushButton):
    def __init__(self, key: str, text: str):
        super().__init__()
        self.setObjectName("nav")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 0, 12, 0)
        h.setSpacing(10)
        self.icon_lbl = glyph_label(key, 15, MUTED)
        self.text_lbl = QLabel(text)
        self.badge = QLabel("")
        for w in (self.icon_lbl, self.text_lbl, self.badge):
            w.setAttribute(Qt.WA_TransparentForMouseEvents)
        h.addWidget(self.icon_lbl)
        h.addWidget(self.text_lbl, 1)
        self.badge.setFixedHeight(18)
        self.badge.setAlignment(Qt.AlignCenter)
        h.addWidget(self.badge, 0, Qt.AlignVCenter)
        self.toggled.connect(self._restyle)
        self._restyle(False)
        self.set_badge("")

    def set_badge(self, text: str) -> None:
        self.badge.setText(text)
        self.badge.setVisible(bool(text))

    def _restyle(self, checked: bool) -> None:
        col = TEXT if checked else MUTED
        self.text_lbl.setStyleSheet(
            f"color: {col}; background: transparent; font-weight: {600 if checked else 500};"
        )
        set_glyph_color(self.icon_lbl, ACCENT if checked else MUTED)
        self.badge.setStyleSheet(
            f"color: {TEXT}; background: #26324d; border-radius: 8px; padding: 1px 7px; font-size: 8pt;"
        )


class Toast(QLabel):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setWordWrap(True)
        self.setMaximumWidth(520)
        self.hide()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def show_message(self, text: str, kind: str = "info", ms: int = 3800) -> None:
        self.setText(text)
        self.setProperty("kind", kind)
        repolish(self)
        self.adjustSize()
        self.reposition()
        self.raise_()
        self.show()
        self._timer.start(ms)

    def reposition(self) -> None:
        p = self.parentWidget()
        if p:
            self.adjustSize()
            self.move(p.width() - self.width() - 24, p.height() - self.height() - 24)


def qr_pixmap(text: str, target: int = 232) -> Optional[QPixmap]:
    try:
        import segno
    except ImportError:
        return None
    qr = segno.make(text, error="m")
    rows = [list(r) for r in qr.matrix_iter(scale=1, border=3)]
    n = len(rows)
    scale = max(2, target // n)
    pix = QPixmap(n * scale, n * scale)
    pix.fill(QColor("#ffffff"))
    p = QPainter(pix)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#000000"))
    for y, row in enumerate(rows):
        for x, on in enumerate(row):
            if on:
                p.drawRect(x * scale, y * scale, scale, scale)
    p.end()
    return pix


class _Invoker(QObject):
    """Runs callables on the Qt main thread when emitted from worker threads."""

    call = Signal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.QueuedConnection)

    @staticmethod
    def _run(fn) -> None:
        try:
            fn()
        except Exception:
            traceback.print_exc()


class BridgeSignals(QObject):
    log_signal = Signal(str, str)
    state_signal = Signal(str)


# --------------------------------------------------------------------------------------
# Dependency dialog
# --------------------------------------------------------------------------------------


class DependencyDialog(QDialog):
    def __init__(self, adb_manager: LocalAdbManager, on_updated_callback=None, parent=None):
        super().__init__(parent)
        self.adb_manager = adb_manager
        self.on_updated_callback = on_updated_callback
        self.invoker = _Invoker()
        self.setWindowTitle("System check")
        self.setMinimumSize(620, 460)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(14)
        lay.addWidget(label("System check", "pageTitle"))
        lay.addWidget(
            label("Everything ADBridge needs on this PC. Missing pieces can be installed with one click.", "pageSub", True)
        )

        self.rows_box = QVBoxLayout()
        self.rows_box.setSpacing(8)
        lay.addLayout(self.rows_box)
        lay.addStretch(1)

        self.status = label("", "muted", wrap=True)
        lay.addWidget(self.status)

        self.install_adb_btn = button("Install / update ADB", self._auto_install_adb, "primary")
        self.install_pip_btn = button("Update Python packages", self._auto_install_pip)
        lay.addLayout(
            hrow(self.install_adb_btn, self.install_pip_btn, None, button("Re-check", self.refresh_report),
                 button("Close", self.accept, "ghost"))
        )
        self.refresh_report()

    def refresh_report(self) -> None:
        while self.rows_box.count():
            item = self.rows_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for st in check_all_dependencies():
            row, rl = card(12, 2, "cardInner")
            top = QHBoxLayout()
            top.addWidget(label(st.name, "cardTitle"), 1)
            optional = "Optional" in st.version_or_path or "Optional" in st.details
            if st.installed:
                top.addWidget(Pill("Ready", "ok"))
            else:
                top.addWidget(Pill("Optional" if optional else "Missing", "off" if optional else "err"))
            rl.addLayout(top)
            rl.addWidget(label(st.version_or_path if st.installed else st.details, "faint", wrap=True))
            self.rows_box.addWidget(row)

    def _auto_install_adb(self) -> None:
        self.install_adb_btn.setEnabled(False)
        self.status.setText("Downloading Google Android Platform-Tools…")

        def worker():
            ok, msg = auto_install_local_adb(on_log=lambda m: self.invoker.call.emit(lambda: self.status.setText(m)))
            self.adb_manager.refresh_adb_path()
            self.invoker.call.emit(lambda: self._done(self.install_adb_btn, ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_install_pip(self) -> None:
        self.install_pip_btn.setEnabled(False)
        self.status.setText("Installing paramiko, PySide6 and segno via pip…")

        def worker():
            ok, out = install_python_packages(["paramiko>=3.0.0", "PySide6>=6.5.0", "segno>=1.5.0"])
            tail = out.strip().splitlines()[-1] if out.strip() else ""
            self.invoker.call.emit(lambda: self._done(self.install_pip_btn, ok, tail))

        threading.Thread(target=worker, daemon=True).start()

    def _done(self, btn: QPushButton, ok: bool, msg: str) -> None:
        btn.setEnabled(True)
        self.status.setText(("Done. " if ok else "Failed: ") + msg)
        self.refresh_report()
        if self.on_updated_callback:
            self.on_updated_callback()


# --------------------------------------------------------------------------------------
# Device row
# --------------------------------------------------------------------------------------


class DeviceRow(QFrame):
    def __init__(self, dev: AdbDevice, selected: bool, win: "AdbTunnelMainWindow"):
        super().__init__()
        self.dev = dev
        self.win = win
        self.setObjectName("deviceRow")
        self.setProperty("selected", "true" if selected else "false")
        self.setCursor(Qt.PointingHandCursor)

        h = QHBoxLayout(self)
        h.setContentsMargins(16, 14, 16, 14)
        h.setSpacing(14)

        kind = {"Wi-Fi": "wireless", "Emulator": "emulator"}.get(dev.connection_type, "usb")
        h.addWidget(glyph_label(kind, 22, ACCENT if selected else MUTED))

        info = QVBoxLayout()
        info.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = dev.friendly_model if dev.state == "device" else (dev.model or dev.serial)
        title_row.addWidget(label(title, "cardTitle"))
        title_row.addWidget(Pill(dev.connection_type, "info"))
        state_kind = {"device": "ok", "unauthorized": "warn", "offline": "err"}.get(dev.state, "warn")
        state_txt = {"device": "Online", "unauthorized": "Unauthorized", "offline": "Offline"}.get(
            dev.state, dev.state.capitalize()
        )
        title_row.addWidget(Pill(state_txt, state_kind))
        shared = dev.serial not in win.cfg.unshared_serials
        if not shared:
            title_row.addWidget(Pill("Hidden from server", "off"))
        elif selected:
            title_row.addWidget(Pill("Default device", "ok"))
        title_row.addStretch(1)
        info.addLayout(title_row)

        bits = [dev.serial]
        if dev.android_version:
            bits.append(f"Android {dev.android_version} (SDK {dev.sdk_version})")
        if dev.cpu_abi:
            bits.append(dev.cpu_abi)
        if dev.battery_level:
            bits.append(f"Battery {dev.battery_level}%")
        info.addWidget(label("  ·  ".join(bits), "faint"))
        if dev.state == "unauthorized":
            info.addWidget(label("Unlock the phone and accept the “Allow debugging” prompt.", "muted"))
        elif dev.state == "offline":
            info.addWidget(label("Device is offline — try “Reconnect offline” or replug / reconnect Wi-Fi.", "muted"))
        h.addLayout(info, 1)

        if dev.connection_type == "USB" and dev.state == "device":
            h.addWidget(button("Switch to Wi-Fi", lambda: win.switch_device_to_wifi(dev.serial), size="sm",
                               tip="Enable ADB over TCP/IP (port 5555) and connect wirelessly"))
        if dev.state in ("device", "recovery"):
            h.addWidget(button("Files", lambda: win.browse_device_files(dev.serial), size="sm",
                               tip="Browse, upload and download files on this device"))
        if dev.is_wireless:
            h.addWidget(button("Disconnect", lambda: win.disconnect_wireless(dev.serial), size="sm"))
        share = QCheckBox("Tunnel")
        share.setChecked(shared)
        share.setCursor(Qt.PointingHandCursor)
        share.setToolTip("Share this device with the SSH server. Unshared devices are invisible to the server.")
        share.toggled.connect(lambda on: win.set_device_shared(dev.serial, on))
        h.addWidget(share)
        if shared and not selected:
            h.addWidget(button("Make default", lambda: win.select_device(dev.serial), "primary", "sm",
                               "Server commands without -s go to this device (with the device lock on)"))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.dev.serial not in self.win.cfg.unshared_serials:
            self.win.select_device(self.dev.serial)
        super().mousePressEvent(event)


# --------------------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------------------

QUICK_COMMANDS = [
    ("List devices", "adb", "devices -l"),
    ("Device properties", "adb",
     "shell getprop | grep -E 'ro.product.(model|brand|name|device)|ro.build.version.(release|sdk)'"),
    ("Battery", "adb", "shell dumpsys battery"),
    ("Storage", "adb", "shell df -h /data /sdcard"),
    ("Top processes", "adb", "shell top -n 1 -m 12"),
    ("Kernel", "adb", "shell uname -a"),
    ("Logcat (last 60 lines)", "adb", "logcat -d -t 60"),
    None,
    ("Server info", "ssh", "uname -a && adb version"),
]

if os.name == "nt":
    DISCOVERY_HINT = ("Not detected? Allow adb.exe through Windows Firewall on private networks, "
                      "or use the pairing code tab.")
elif sys.platform == "darwin":
    DISCOVERY_HINT = ("Not detected? Allow incoming connections for adb in System Settings › Network › Firewall, "
                      "or use the pairing code tab.")
else:
    DISCOVERY_HINT = ("Not detected? Make sure your firewall allows mDNS (UDP 5353) on the local network, "
                      "or use the pairing code tab.")

PAGES = [
    ("overview", "Overview"),
    ("devices", "Devices"),
    ("wireless", "Wireless"),
    ("files", "Files"),
    ("server", "Server"),
    ("terminal", "Terminal"),
    ("activity", "Activity"),
]


class AdbTunnelMainWindow(QMainWindow):
    def __init__(self, force_auto_connect: bool = False):
        super().__init__()
        self.cfg: AppConfig = load_config()
        self.adb_manager = LocalAdbManager()
        self.signals = BridgeSignals()
        self.invoker = _Invoker()

        self.tunnel = AdbSshTunnel(
            self.adb_manager,
            on_log=lambda msg, lvl="INFO": self.signals.log_signal.emit(msg, lvl),
            on_state_change=lambda st: self.signals.state_signal.emit(st),
        )

        self.tunnel.hidden_serials = set(self.cfg.unshared_serials)
        self.devices: List[AdbDevice] = []
        self._device_sig = None
        self._refreshing_devices = False
        self._cmd_running = False
        self._log_entries: List[tuple] = []
        self._quitting = False

        # Wireless state
        self._mdns_services: List[MdnsService] = []
        self._mdns_busy = False
        self._mdns_checked = False
        self._qr_name = ""
        self._qr_pass = ""
        self._qr_pairing = False
        self._auto_connect_ip = ""
        self._auto_connect_deadline = 0.0
        self._scan_running = False

        self.setWindowTitle("ADBridge")
        self.setMinimumSize(1000, 680)
        self.resize(1200, 800)
        self.setWindowIcon(create_app_icon(False))
        self.setStyleSheet(build_stylesheet())

        self._build_ui()
        self._setup_tray()
        self.signals.log_signal.connect(self._append_log)
        self.signals.state_signal.connect(self._apply_tunnel_state)

        self._load_active_profile_into_ui()
        self._apply_tunnel_state("DISCONNECTED")
        self._check_startup_dependencies()
        self.refresh_devices_async()

        self.telemetry_timer = QTimer(self)
        self.telemetry_timer.timeout.connect(self._update_telemetry_ui)
        self.telemetry_timer.start(1000)

        self.device_timer = QTimer(self)
        self.device_timer.timeout.connect(self.refresh_devices_async)
        self.device_timer.start(5000)

        self.mdns_timer = QTimer(self)
        self.mdns_timer.timeout.connect(self._mdns_tick)
        self.mdns_timer.start(2500)

        if force_auto_connect or self.cfg.auto_connect_on_startup:
            QTimer.singleShot(600, self.start_tunnel)

    # ------------------------------------------------------------------ layout

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_sidebar())

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        builders = {
            "overview": self._build_overview_page,
            "devices": self._build_devices_page,
            "wireless": self._build_wireless_page,
            "files": self._build_files_page,
            "server": self._build_server_page,
            "terminal": self._build_terminal_page,
            "activity": self._build_activity_page,
        }
        self.page_index = {}
        for key, _ in PAGES:
            self.page_index[key] = self.stack.addWidget(builders[key]())

        self.toast = Toast(central)
        self.go("overview")

    def _build_sidebar(self) -> QWidget:
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(224)
        v = QVBoxLayout(side)
        v.setContentsMargins(14, 20, 14, 16)
        v.setSpacing(4)

        brand_row = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(create_app_icon(False).pixmap(34, 34))
        self.sidebar_logo = logo
        brand_row.addWidget(logo)
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(label("ADBridge", "brand"))
        col.addWidget(label("Android ↔ SSH bridge", "brandSub"))
        brand_row.addLayout(col, 1)
        v.addLayout(brand_row)
        v.addSpacing(22)

        self.nav_buttons = {}
        for key, text in PAGES:
            b = NavButton(key, text)
            b.clicked.connect(lambda checked=False, k=key: self.go(k))
            self.nav_buttons[key] = b
            v.addWidget(b)
        self.nav_buttons["devices"].set_badge("")
        self.nav_buttons["wireless"].set_badge("")

        v.addStretch(1)

        box = QFrame()
        box.setObjectName("tunnelBox")
        bl = QVBoxLayout(box)
        bl.setContentsMargins(12, 12, 12, 12)
        bl.setSpacing(8)
        bl.addWidget(label("TUNNEL", "caption"))
        self.side_pill = Pill("Off", "off")
        bl.addWidget(self.side_pill, 0, Qt.AlignLeft)
        self.side_target = label("", "faint", wrap=True)
        bl.addWidget(self.side_target)
        self.side_toggle = button("Start tunnel", self.toggle_tunnel, "primary")
        bl.addWidget(self.side_toggle)
        v.addWidget(box)
        v.addSpacing(6)

        sys_btn = NavButton("system", "System check")
        sys_btn.setCheckable(False)
        sys_btn.clicked.connect(self.open_dependency_dialog)
        v.addWidget(sys_btn)
        return side

    def _page(self, title: str, subtitle: str, actions: Optional[List[QWidget]] = None, scroll: bool = True):
        page = QWidget()
        page.setObjectName("page")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        body = QWidget()
        body.setObjectName("pageBody")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(32, 26, 32, 26)
        lay.setSpacing(16)

        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(3)
        col.addWidget(label(title, "pageTitle"))
        col.addWidget(label(subtitle, "pageSub", wrap=True))
        head.addLayout(col, 1)
        for a in actions or []:
            head.addWidget(a, 0, Qt.AlignBottom)
        lay.addLayout(head)

        if scroll:
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.NoFrame)
            sa.setWidget(body)
            outer.addWidget(sa)
        else:
            outer.addWidget(body)
        return page, lay

    def go(self, key: str) -> None:
        self.stack.setCurrentIndex(self.page_index[key])
        for k, b in self.nav_buttons.items():
            b.setChecked(k == key)
        if key == "wireless":
            self._ensure_qr_session()
            self._mdns_tick()
        if key == "terminal":
            self.cmd_input.setFocus()
        if key == "files":
            self.files.on_show()

    def _current_page(self) -> str:
        idx = self.stack.currentIndex()
        return next((k for k, i in self.page_index.items() if i == idx), "")

    # ---------------------------------------------------------------- overview

    def _build_overview_page(self) -> QWidget:
        page, lay = self._page("Overview", "Bridge an Android device on this PC to a remote SSH server.")

        flow = QHBoxLayout()
        flow.setSpacing(10)

        def node(caption: str, glyph: str):
            fr, fl = card(16, 6)
            top = QHBoxLayout()
            top.addWidget(glyph_label(glyph, 16, MUTED))
            top.addWidget(label(caption, "caption"), 1)
            pill = Pill("", "off")
            top.addWidget(pill)
            fl.addLayout(top)
            title = label("—", "bigValue")
            sub = label("", "faint", wrap=True)
            fl.addWidget(title)
            fl.addWidget(sub)
            fl.addStretch(1)
            return fr, fl, pill, title, sub

        def arrow():
            a = glyph_label("arrow", 16, FAINT) if icon_font() else label("→", "muted")
            return a

        dev_fr, dev_l, self.ov_dev_pill, self.ov_dev_title, self.ov_dev_sub = node("ANDROID DEVICE", "phone")
        self.ov_dev_btn = button("Connect a device", lambda: self.go("wireless"), size="sm")
        dev_l.addWidget(self.ov_dev_btn, 0, Qt.AlignLeft)
        pc_fr, pc_l, self.ov_pc_pill, self.ov_pc_title, self.ov_pc_sub = node("THIS PC", "pc")
        srv_fr, srv_l, self.ov_srv_pill, self.ov_srv_title, self.ov_srv_sub = node("REMOTE SERVER", "server")
        self.ov_srv_btn = button("Configure server", lambda: self.go("server"), size="sm")
        srv_l.addWidget(self.ov_srv_btn, 0, Qt.AlignLeft)

        flow.addWidget(dev_fr, 1)
        flow.addWidget(arrow())
        flow.addWidget(pc_fr, 1)
        flow.addWidget(arrow())
        flow.addWidget(srv_fr, 1)
        lay.addLayout(flow)

        # Control card
        ctl, cl = card(18, 12)
        row = QHBoxLayout()
        row.setSpacing(10)
        txt = QVBoxLayout()
        txt.setSpacing(3)
        self.ov_state_title = label("Tunnel is off", "cardTitle")
        self.ov_state_sub = label("Start the tunnel to make this PC's devices visible to adb on the server.",
                                  "cardSub", wrap=True)
        txt.addWidget(self.ov_state_title)
        txt.addWidget(self.ov_state_sub)
        row.addLayout(txt, 1)
        row.addWidget(button("Test SSH", self.test_ssh_connection))
        self.ov_toggle = button("Start tunnel", self.toggle_tunnel, "primary", "lg")
        self.ov_toggle.setMinimumWidth(170)
        row.addWidget(self.ov_toggle)
        cl.addLayout(row)

        use_box, ul = card(12, 6, "cardInner")
        ul.addWidget(label("ON THE SERVER, RUN", "caption"))
        urow = QHBoxLayout()
        self.ov_usage = QLineEdit("adb devices -l")
        self.ov_usage.setObjectName("mono")
        self.ov_usage.setReadOnly(True)
        urow.addWidget(self.ov_usage, 1)
        urow.addWidget(button("Copy", lambda: self._copy(self.ov_usage.text()), size="sm"))
        ul.addLayout(urow)
        cl.addWidget(use_box)
        lay.addWidget(ctl)

        stats = QHBoxLayout()
        stats.setSpacing(10)
        self.st_uptime = StatTile("Uptime", "00:00:00")
        self.st_req = StatTile("ADB requests", "0")
        self.st_active = StatTile("Open streams", "0")
        self.st_tx = StatTile("Sent to server", "0 B")
        self.st_rx = StatTile("From server", "0 B")
        for t in (self.st_uptime, self.st_req, self.st_active, self.st_tx, self.st_rx):
            stats.addWidget(t, 1)
        lay.addLayout(stats)

        act, al = card(18, 8)
        al.addWidget(card_header("Recent activity", right=button("View all", lambda: self.go("activity"), "ghost", "sm")))
        self.ov_recent = QLabel("No activity yet.")
        self.ov_recent.setObjectName("mono")
        self.ov_recent.setTextFormat(Qt.RichText)
        self.ov_recent.setWordWrap(True)
        self.ov_recent.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        al.addWidget(self.ov_recent)
        lay.addWidget(act)
        lay.addStretch(1)
        return page

    # ----------------------------------------------------------------- devices

    def _build_devices_page(self) -> QWidget:
        page, lay = self._page(
            "Devices",
            "Android devices on this PC. Tick Tunnel for each device the server may use; the default device answers commands without -s.",
            [
                button("Reconnect offline", self._reconnect_offline_devices),
                button("Restart ADB", self._restart_local_adb),
                button("Refresh", self.refresh_devices_async, "primary"),
            ],
        )
        self.devices_box = QVBoxLayout()
        self.devices_box.setSpacing(10)
        lay.addLayout(self.devices_box)

        hint, hl = card(16, 6, "hint")
        hl.addWidget(label("Adding a device", "cardTitle"))
        hl.addWidget(label(
            "USB: enable Developer options › USB debugging and plug the phone in.\n"
            "Wi-Fi (Android 11+): open the Wireless page and scan the QR code or use a pairing code.\n"
            "Already on USB? Press “Switch to Wi-Fi” to keep using it without the cable.",
            "muted", wrap=True))
        hl.addWidget(button("Connect wirelessly", lambda: self.go("wireless"), size="sm"), 0, Qt.AlignLeft)
        lay.addWidget(hint)
        lay.addStretch(1)
        return page

    # ---------------------------------------------------------------- wireless

    def _build_wireless_page(self) -> QWidget:
        page, lay = self._page(
            "Wireless debugging",
            "Find, pair and connect phones over Wi-Fi. The PC and phone must be on the same network.",
            [button("Scan now", self._mdns_tick, "primary")],
        )

        # Nearby devices
        near, nl = card(18, 10)
        self.mdns_status = Pill("Scanning…", "info")
        nl.addWidget(card_header(
            "Nearby devices",
            "Phones with Wireless debugging turned on are listed here automatically (via mDNS).",
            self.mdns_status,
        ))
        self.mdns_warn = label("", "muted", wrap=True)
        self.mdns_warn.hide()
        nl.addWidget(self.mdns_warn)
        self.mdns_box = QVBoxLayout()
        self.mdns_box.setSpacing(8)
        nl.addLayout(self.mdns_box)
        lay.addWidget(near)

        # Pair / connect
        pair, pl = card(18, 10)
        pl.addWidget(card_header("Add a device", "Pair once per PC; afterwards the phone reconnects with one click."))
        self.pair_tabs = QTabWidget()
        self.pair_tabs.setDocumentMode(True)
        self.pair_tabs.addTab(self._build_qr_tab(), "QR code")
        self.pair_tabs.addTab(self._build_code_tab(), "Pairing code")
        self.pair_tabs.addTab(self._build_manual_tab(), "IP address")
        self.pair_tabs.currentChanged.connect(lambda _: self._ensure_qr_session())
        pl.addWidget(self.pair_tabs)
        lay.addWidget(pair)

        self.wireless_result = label("", "muted", wrap=True)
        lay.addWidget(self.wireless_result)
        lay.addStretch(1)
        return page

    def _build_qr_tab(self) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 10, 0, 0)
        h.setSpacing(24)

        qr_frame = QFrame()
        qr_frame.setStyleSheet("background: white; border-radius: 12px;")
        qf = QVBoxLayout(qr_frame)
        qf.setContentsMargins(10, 10, 10, 10)
        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignCenter)
        self.qr_label.setFixedSize(232, 232)
        self.qr_label.setStyleSheet("background: white; color: #333;")
        qf.addWidget(self.qr_label)
        h.addWidget(qr_frame, 0, Qt.AlignTop)

        steps = QVBoxLayout()
        steps.setSpacing(10)
        for i, s in enumerate([
            "On the phone open Settings › Developer options › Wireless debugging and turn it on.",
            "Tap “Pair device with QR code”.",
            "Scan this code. ADBridge pairs and connects automatically.",
        ], 1):
            r = QHBoxLayout()
            num = label(str(i))
            num.setFixedSize(24, 24)
            num.setAlignment(Qt.AlignCenter)
            num.setStyleSheet(f"background: #26324d; color: {TEXT}; border-radius: 12px; font-weight: 700;")
            r.addWidget(num, 0, Qt.AlignTop)
            r.addWidget(label(s, wrap=True), 1)
            steps.addLayout(r)
        self.qr_status = Pill("Waiting for phone…", "info")
        steps.addSpacing(6)
        steps.addWidget(self.qr_status, 0, Qt.AlignLeft)
        steps.addWidget(label(
            DISCOVERY_HINT,
            "faint", wrap=True))
        steps.addWidget(button("New QR code", lambda: self._ensure_qr_session(force=True), size="sm"), 0, Qt.AlignLeft)
        steps.addStretch(1)
        h.addLayout(steps, 1)
        return w

    def _build_code_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 10, 0, 0)
        v.setSpacing(12)
        v.addWidget(label(
            "On the phone tap “Pair device with pairing code”. Enter the IP address & port and the 6-digit "
            "code it shows. Devices in pairing mode also appear under Nearby devices with a Pair button.",
            "muted", wrap=True))
        self.pair_addr_edit = QLineEdit()
        self.pair_addr_edit.setPlaceholderText("192.168.1.50:41235")
        self.pair_code_edit = QLineEdit()
        self.pair_code_edit.setPlaceholderText("123456")
        self.pair_code_edit.setMaxLength(10)
        self.pair_code_edit.returnPressed.connect(self._do_pair_with_code)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.addWidget(field("Pairing IP address & port", self.pair_addr_edit), 0, 0)
        grid.addWidget(field("Wi-Fi pairing code", self.pair_code_edit), 0, 1)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        v.addLayout(grid)
        self.pair_btn = button("Pair device", self._do_pair_with_code, "primary")
        v.addWidget(self.pair_btn, 0, Qt.AlignLeft)
        v.addStretch(1)
        return w

    def _build_manual_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 10, 0, 0)
        v.setSpacing(12)
        v.addWidget(label(
            "Connect to an already paired phone (IP & port from the Wireless debugging screen) or to a device "
            "in legacy TCP/IP mode (usually port 5555).", "muted", wrap=True))
        self.conn_addr_combo = QComboBox()
        self.conn_addr_combo.setEditable(True)
        self.conn_addr_combo.lineEdit().setPlaceholderText("192.168.1.50:5555")
        self.conn_addr_combo.lineEdit().returnPressed.connect(self._do_manual_connect)
        self.conn_btn = button("Connect", self._do_manual_connect, "primary")
        crow = QHBoxLayout()
        crow.setSpacing(8)
        crow.addWidget(field("Device IP address & port", self.conn_addr_combo), 1)
        crow.addWidget(self.conn_btn, 0, Qt.AlignBottom)
        v.addLayout(crow)

        v.addSpacing(4)
        self.scan_btn = button("Scan network for port 5555", self._scan_legacy, size="sm",
                               tip="Probe every address on your local /24 subnet for an open adb TCP port")
        v.addWidget(self.scan_btn, 0, Qt.AlignLeft)
        self.scan_box = QVBoxLayout()
        self.scan_box.setSpacing(6)
        v.addLayout(self.scan_box)
        v.addStretch(1)
        return w

    # ------------------------------------------------------------------ server

    def _build_files_page(self) -> QWidget:
        from files_page import FilesPage  # imported late: it reuses this module's widgets

        page, lay = self._page(
            "Files",
            "Browse, copy, move, rename and delete files on this PC, any connected device "
            "(USB or Wi-Fi) and the SSH server.",
            scroll=False,
        )
        self.files = FilesPage(self)
        lay.addWidget(self.files, 1)
        return page

    def browse_device_files(self, serial: str) -> None:
        self.go("files")
        self.files.show_device(serial)

    def _build_server_page(self) -> QWidget:
        self.save_prof_btn = button("Save", self._save_current_profile, "primary")
        page, lay = self._page(
            "Server",
            "The SSH server the tunnel connects to. Profiles are stored in ~/.adbridge/config.json.",
            [button("Open SSH terminal", self._open_interactive_ssh_window),
             button("Test connection", self.test_ssh_connection), self.save_prof_btn],
        )

        # Profiles
        prof, pl = card(18, 10)
        pl.addWidget(card_header("Profile"))
        self.profile_combo = QComboBox()
        self.profile_combo.currentIndexChanged.connect(self._on_profile_selected)
        pl.addLayout(hrow(self.profile_combo,
                          button("New", self._create_new_profile, size="sm"),
                          button("Rename", self._rename_profile, size="sm"),
                          button("Delete", self._delete_current_profile, "ghost", "sm"),
                          stretch_index=0))
        lay.addWidget(prof)

        # Connection
        conn, cl = card(18, 12)
        cl.addWidget(card_header("Connection", "Paste an ssh command to fill the fields, or type them in."))
        self.ssh_cmd_edit = QLineEdit()
        self.ssh_cmd_edit.setObjectName("mono")
        self.ssh_cmd_edit.setPlaceholderText("ssh user@server.example.com -p 22 -i ~/.ssh/id_ed25519")
        self.ssh_cmd_edit.textEdited.connect(self._on_ssh_cmd_text_changed)
        cl.addWidget(field("Quick fill from ssh command", self.ssh_cmd_edit))

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        self.host_edit = QLineEdit()
        self.host_edit.setPlaceholderText("server.example.com or 203.0.113.10")
        self.port_spin = PortEdit(22)
        self.port_spin.setMaximumWidth(16777215)
        self.user_edit = QLineEdit()
        self.user_edit.setPlaceholderText("ubuntu")
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.Password)
        self.pass_edit.setPlaceholderText("Leave empty to use an SSH key")
        self.show_pw_btn = QToolButton()
        self.show_pw_btn.setText("Show")
        self.show_pw_btn.setCheckable(True)
        self.show_pw_btn.setStyleSheet("padding: 7px 12px;")
        self.show_pw_btn.toggled.connect(self._toggle_password_visibility)
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText("Optional — e.g. ~/.ssh/id_ed25519")

        pw_wrap = QWidget()
        pwl = QHBoxLayout(pw_wrap)
        pwl.setContentsMargins(0, 0, 0, 0)
        pwl.setSpacing(6)
        pwl.addWidget(self.pass_edit, 1)
        pwl.addWidget(self.show_pw_btn)
        key_wrap = QWidget()
        kl = QHBoxLayout(key_wrap)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(6)
        kl.addWidget(self.key_edit, 1)
        kl.addWidget(button("Browse…", self._browse_ssh_key))

        grid.addWidget(field("Host", self.host_edit), 0, 0)
        grid.addWidget(field("SSH port", self.port_spin), 0, 1)
        grid.addWidget(field("Username", self.user_edit), 1, 0)
        grid.addWidget(field("Password", pw_wrap), 1, 1)
        grid.addWidget(field("Private key", key_wrap), 2, 0, 1, 2)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        cl.addLayout(grid)
        lay.addWidget(conn)

        # Tunnel options
        opt, ol = card(18, 12)
        ol.addWidget(card_header("Tunnel options"))
        self.remote_adb_spin = PortEdit(5037, 1024)
        self.local_adb_spin = PortEdit(5037, 1024)
        ports = QGridLayout()
        ports.setHorizontalSpacing(12)
        ports.addWidget(field("Port on server", self.remote_adb_spin), 0, 0)
        ports.addWidget(field("Local adb server port", self.local_adb_spin), 0, 1)
        ports.setColumnStretch(2, 1)
        ol.addLayout(ports)

        self.auto_reconnect_cb = QCheckBox("Reconnect automatically if the SSH connection drops")
        self.block_kill_cb = QCheckBox("Ignore “adb kill-server” sent from the server (protects this PC's adb)")
        self.lock_device_cb = QCheckBox("Send server commands without -s to the default device")
        self.auto_start_cb = QCheckBox("Start the tunnel when ADBridge opens")
        self.tray_cb = QCheckBox("Keep running in the system tray when the window is closed")
        self.auto_start_cb.toggled.connect(self._save_app_prefs)
        self.tray_cb.toggled.connect(self._save_app_prefs)
        for cb in (self.auto_reconnect_cb, self.block_kill_cb, self.lock_device_cb, self.auto_start_cb, self.tray_cb):
            ol.addWidget(cb)
        lay.addWidget(opt)
        lay.addStretch(1)
        return page

    # ---------------------------------------------------------------- terminal

    def _build_terminal_page(self) -> QWidget:
        quick = QToolButton()
        quick.setText("Quick commands")
        quick.setPopupMode(QToolButton.InstantPopup)
        quick.setCursor(Qt.PointingHandCursor)
        menu = QMenu(quick)
        for entry in QUICK_COMMANDS:
            if entry is None:
                menu.addSeparator()
                continue
            text, mode, cmd = entry
            act = menu.addAction(text)
            act.setToolTip(cmd)
            act.triggered.connect(lambda checked=False, m=mode, c=cmd: self.run_custom_command(m, c))
        quick.setMenu(menu)

        page, lay = self._page(
            "Terminal",
            "Run adb on the server through the tunnel, run shell commands on the server, or run adb locally.",
            [quick, button("Clear", lambda: self.console_output.clear(), "ghost")],
            scroll=False,
        )

        self.console_output = QPlainTextEdit()
        self.console_output.setObjectName("console")
        self.console_output.setReadOnly(True)
        self.console_output.setMaximumBlockCount(20000)
        self.console_output.setPlaceholderText("Command output appears here.")
        lay.addWidget(self.console_output, 1)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.exec_mode_combo = QComboBox()
        self.exec_mode_combo.addItems(["adb on server", "shell on server", "adb on this PC"])
        self.exec_mode_combo.setMinimumWidth(150)
        self.exec_mode_combo.currentIndexChanged.connect(self._update_cmd_placeholder)
        self.cmd_input = HistoryLineEdit()
        self.cmd_input.setObjectName("mono")
        self.cmd_input.returnPressed.connect(self._on_run_input_command)
        self.run_cmd_btn = button("Run", self._on_run_input_command, "primary")
        bar.addWidget(self.exec_mode_combo)
        bar.addWidget(self.cmd_input, 1)
        bar.addWidget(self.run_cmd_btn)
        lay.addLayout(bar)
        self._update_cmd_placeholder()

        return page

    def _update_cmd_placeholder(self) -> None:
        idx = self.exec_mode_combo.currentIndex()
        self.cmd_input.setPlaceholderText([
            "devices -l   ·   shell getprop ro.product.model   ·   logcat -d -t 50",
            "ls -la ~   ·   df -h   ·   adb version",
            "devices -l   ·   shell pm list packages",
        ][idx])

    # ---------------------------------------------------------------- activity

    def _build_activity_page(self) -> QWidget:
        self.log_filter = QComboBox()
        self.log_filter.addItems(["Everything", "Hide adb traffic", "Warnings & errors"])
        self.log_filter.currentIndexChanged.connect(self._rerender_log)
        page, lay = self._page(
            "Activity",
            "Tunnel events and every adb request forwarded from the server.",
            [self.log_filter, button("Copy", self._copy_activity_logs),
             button("Clear", self._clear_log, "ghost")],
            scroll=False,
        )
        self.activity_log = QPlainTextEdit()
        self.activity_log.setObjectName("console")
        self.activity_log.setReadOnly(True)
        self.activity_log.setMaximumBlockCount(5000)
        lay.addWidget(self.activity_log, 1)
        return page

    # ------------------------------------------------------------------ system

    def _check_startup_dependencies(self) -> None:
        if not self.adb_manager.is_adb_installed():
            self._append_log("adb (Android Platform-Tools) was not found on this PC. Open System check to install it.",
                             "WARN")

    def open_dependency_dialog(self) -> None:
        DependencyDialog(self.adb_manager, on_updated_callback=self.refresh_devices_async, parent=self).exec()

    def _setup_tray(self) -> None:
        self.tray_icon = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray_icon = QSystemTrayIcon(create_app_icon(False), self)
        self.tray_icon.setToolTip("ADBridge — tunnel off")
        menu = QMenu()
        show_act = QAction("Open ADBridge", self)
        show_act.triggered.connect(self._show_from_tray)
        menu.addAction(show_act)
        self.tray_toggle_act = QAction("Start tunnel", self)
        self.tray_toggle_act.triggered.connect(self.toggle_tunnel)
        menu.addAction(self.tray_toggle_act)
        menu.addSeparator()
        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(self._quit_app)
        menu.addAction(quit_act)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(
            lambda reason: self._show_from_tray() if reason == QSystemTrayIcon.Trigger else None
        )
        self.tray_icon.show()

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def notify(self, text: str, kind: str = "info") -> None:
        self.toast.show_message(text, kind)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "toast") and isinstance(self.toast, Toast) and self.toast.isVisible():
            self.toast.reposition()

    def _bg(self, work: Callable, done: Optional[Callable] = None) -> None:
        """Run `work()` on a thread; call `done(result)` on the UI thread."""

        def runner():
            try:
                res = work()
            except Exception as e:
                traceback.print_exc()
                res = e
            if done:
                try:
                    self.invoker.call.emit(lambda: done(res))
                except RuntimeError:
                    pass  # window already destroyed (app closing)

        threading.Thread(target=runner, daemon=True).start()

    def _copy(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self.notify("Copied to clipboard", "ok")

    @property
    def local_port(self) -> int:
        return int(self.local_adb_spin.value())

    # -------------------------------------------------------------- profiles

    def _refresh_profile_combo(self) -> None:
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        active_idx = 0
        for i, p in enumerate(self.cfg.profiles):
            target = f"{p.username}@{p.host}" if p.host else "not configured"
            self.profile_combo.addItem(f"{p.name}   —   {target}", p.name)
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
        for cb, val in ((self.auto_start_cb, self.cfg.auto_connect_on_startup), (self.tray_cb, self.cfg.minimize_to_tray)):
            cb.blockSignals(True)
            cb.setChecked(val)
            cb.blockSignals(False)
        self.ssh_cmd_edit.setText(self._ssh_string(p) if p.host and p.username else "")
        self.conn_addr_combo.clear()
        self.conn_addr_combo.addItems(self.cfg.recent_wireless)
        self.conn_addr_combo.setEditText("")
        self._update_overview()

    @staticmethod
    def _ssh_string(p: ServerProfile) -> str:
        s = f"ssh {p.username}@{p.host}"
        if p.port != 22:
            s += f" -p {p.port}"
        if p.key_path:
            s += f" -i {p.key_path}"
        return s

    def _collect_profile_from_ui(self, profile_name: Optional[str] = None) -> ServerProfile:
        return ServerProfile(
            name=profile_name or self.cfg.get_active_profile().name,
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
        name = self.profile_combo.itemData(idx)
        if name:
            self.cfg.active_profile = name
            save_config(self.cfg)
            self._load_active_profile_into_ui()

    def _save_current_profile(self, quiet: bool = False) -> ServerProfile:
        prof = self._collect_profile_from_ui()
        self.cfg.upsert_profile(prof)
        save_config(self.cfg)
        self.tunnel.profile = prof
        self._refresh_profile_combo()
        self._update_overview()
        self.files.refresh_sources()
        if not quiet:
            self.notify(f"Saved profile “{prof.name}”", "ok")
        return prof

    def _save_app_prefs(self) -> None:
        self.cfg.auto_connect_on_startup = self.auto_start_cb.isChecked()
        self.cfg.minimize_to_tray = self.tray_cb.isChecked()
        save_config(self.cfg)

    def _create_new_profile(self) -> None:
        name, ok = QInputDialog.getText(self, "New profile", "Profile name:")
        name = name.strip()
        if not ok or not name:
            return
        if any(p.name == name for p in self.cfg.profiles):
            QMessageBox.warning(self, "Name in use", f"A profile called “{name}” already exists.")
            return
        self.cfg.upsert_profile(ServerProfile(name=name))
        save_config(self.cfg)
        self._load_active_profile_into_ui()
        self.notify(f"Created profile “{name}”", "ok")

    def _rename_profile(self) -> None:
        current = self.cfg.get_active_profile()
        name, ok = QInputDialog.getText(self, "Rename profile", "New name:", text=current.name)
        name = name.strip()
        if not ok or not name or name == current.name:
            return
        if any(p.name == name for p in self.cfg.profiles):
            QMessageBox.warning(self, "Name in use", f"A profile called “{name}” already exists.")
            return
        current.name = name
        self.cfg.active_profile = name
        save_config(self.cfg)
        self._refresh_profile_combo()

    def _delete_current_profile(self) -> None:
        name = self.cfg.active_profile
        if len(self.cfg.profiles) <= 1:
            QMessageBox.information(self, "Can't delete", "At least one profile must remain.")
            return
        if QMessageBox.question(self, "Delete profile", f"Delete profile “{name}”?") != QMessageBox.Yes:
            return
        self.cfg.delete_profile(name)
        save_config(self.cfg)
        self._load_active_profile_into_ui()
        self.notify(f"Deleted profile “{name}”", "warn")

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

    def _toggle_password_visibility(self, checked: bool) -> None:
        self.pass_edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.show_pw_btn.setText("Hide" if checked else "Show")

    def _browse_ssh_key(self) -> None:
        ssh_dir = os.path.expanduser("~/.ssh")
        path, _ = QFileDialog.getOpenFileName(self, "Select SSH private key", ssh_dir if os.path.isdir(ssh_dir) else "")
        if path:
            self.key_edit.setText(path)

    def _open_interactive_ssh_window(self) -> None:
        p = self._collect_profile_from_ui()
        if not p.host or not p.username:
            QMessageBox.warning(self, "Server not configured", "Enter the host and username first.")
            return
        if not shutil.which("ssh"):
            QMessageBox.warning(self, "OpenSSH missing", "The system 'ssh' client was not found in PATH.")
            return
        args = ["ssh", f"{p.username}@{p.host}", "-p", str(p.port)]
        if p.key_path:
            args += ["-i", os.path.expanduser(p.key_path)]
        try:
            if os.name == "nt":
                subprocess.Popen(args, creationflags=subprocess.CREATE_NEW_CONSOLE)
            elif sys.platform == "darwin":
                cmd = " ".join(shlex.quote(a) for a in args).replace("\\", "\\\\").replace('"', '\\"')
                subprocess.Popen(["osascript", "-e", f'tell application "Terminal" to do script "{cmd}"',
                                  "-e", 'tell application "Terminal" to activate'])
            else:
                launchers = [
                    ("x-terminal-emulator", ["-e"] + args),
                    ("gnome-terminal", ["--"] + args),
                    ("konsole", ["-e"] + args),
                    ("xfce4-terminal", ["-x"] + args),
                    ("alacritty", ["-e"] + args),
                    ("kitty", args),
                    ("xterm", ["-e"] + args),
                ]
                for term, targs in launchers:
                    if shutil.which(term):
                        subprocess.Popen([term] + targs)
                        break
                else:
                    QMessageBox.information(self, "No terminal found",
                                            "Run this in a terminal:\n\n" + " ".join(shlex.quote(a) for a in args))
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not open an SSH terminal: {e}")

    # --------------------------------------------------------------- devices

    def refresh_devices_async(self) -> None:
        if self._refreshing_devices:
            return
        self._refreshing_devices = True
        port = self.local_port

        def done(res):
            self._refreshing_devices = False
            self._on_devices_updated(res if isinstance(res, list) else [])

        self._bg(lambda: self.adb_manager.list_devices(enrich=True, port=port), done)

    def _on_devices_updated(self, devs: List[AdbDevice]) -> None:
        installed = self.adb_manager.is_adb_installed()
        sig = (installed, self.cfg.selected_device_serial,
               tuple((d.serial, d.state, d.battery_level, d.model) for d in devs))
        self.devices = devs

        # Auto-select the first online device if nothing valid is selected
        hidden = set(self.cfg.unshared_serials)
        serials = [d.serial for d in devs if d.serial not in hidden]
        if serials and self.cfg.selected_device_serial not in serials:
            pool = [d for d in devs if d.serial not in hidden]
            first = next((d for d in pool if d.state == "device"), pool[0])
            self.cfg.selected_device_serial = first.serial
            self.tunnel.selected_device_serial = first.serial
            sig = (installed, first.serial, sig[2])
        else:
            self.tunnel.selected_device_serial = self.cfg.selected_device_serial

        online = sum(1 for d in devs if d.state == "device")
        self.nav_buttons["devices"].set_badge(str(online) if online else "")

        if sig != self._device_sig:
            self._device_sig = sig
            self._render_devices(installed)
            self.files.refresh_sources()
            if self._current_page() == "wireless":
                self._render_mdns()
        self._update_overview()

    def _render_devices(self, adb_installed: bool) -> None:
        while self.devices_box.count():
            item = self.devices_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not adb_installed:
            fr, fl = card(18, 8, "warnBox")
            fl.addWidget(label("adb is not installed", "cardTitle"))
            fl.addWidget(label("ADBridge can download Google's official Android Platform-Tools for you.", "muted", True))
            fl.addWidget(button("Open system check", self.open_dependency_dialog, "primary", "sm"), 0, Qt.AlignLeft)
            self.devices_box.addWidget(fr)
            return
        if not self.devices:
            fr, fl = card(28, 6)
            t = label("No devices connected", "cardTitle")
            t.setAlignment(Qt.AlignCenter)
            s = label("Plug in a phone with USB debugging on, or connect one over Wi-Fi.", "muted")
            s.setAlignment(Qt.AlignCenter)
            fl.addWidget(t)
            fl.addWidget(s)
            self.devices_box.addWidget(fr)
            return
        for d in self.devices:
            self.devices_box.addWidget(DeviceRow(d, d.serial == self.cfg.selected_device_serial, self))

    def select_device(self, serial: str) -> None:
        if serial == self.cfg.selected_device_serial:
            return
        self.cfg.selected_device_serial = serial
        self.tunnel.selected_device_serial = serial
        save_config(self.cfg)
        self._device_sig = None
        self._on_devices_updated(self.devices)

    def set_device_shared(self, serial: str, shared: bool) -> None:
        hidden = [s for s in self.cfg.unshared_serials if s != serial]
        if not shared:
            hidden.append(serial)
        self.cfg.unshared_serials = hidden
        self.tunnel.hidden_serials = set(hidden)
        if not shared and serial == self.cfg.selected_device_serial:
            self.cfg.selected_device_serial = ""  # picks another shared device below
        save_config(self.cfg)
        dev = next((d for d in self.devices if d.serial == serial), None)
        name = dev.friendly_model if dev else serial
        self.notify(f"{name} is {'shared with' if shared else 'hidden from'} the server", "ok" if shared else "info")
        self._append_log(f"{name} ({serial}) {'shared with' if shared else 'hidden from'} the server", "INFO")
        self._device_sig = None
        QTimer.singleShot(0, lambda: self._on_devices_updated(self.devices))

    def selected_device(self) -> Optional[AdbDevice]:
        return next((d for d in self.devices if d.serial == self.cfg.selected_device_serial), None)

    def _restart_local_adb(self) -> None:
        port = self.local_port
        self.notify("Restarting local adb server…")
        self._bg(lambda: self.adb_manager.restart_server(port), lambda r: self._after_adb_action(r, "adb restarted"))

    def _reconnect_offline_devices(self) -> None:
        port = self.local_port
        self._bg(lambda: self.adb_manager.reconnect_offline(port), lambda r: self._after_adb_action(r, "Reconnect sent"))

    def _after_adb_action(self, res, ok_text: str) -> None:
        if isinstance(res, tuple):
            ok, msg = res
            self._append_log(msg, "SUCCESS" if ok else "WARN")
            self.notify(ok_text if ok else msg, "ok" if ok else "warn")
        self._device_sig = None
        self.refresh_devices_async()

    def switch_device_to_wifi(self, serial: str) -> None:
        port = self.local_port
        self.notify("Switching to Wi-Fi… keep the cable plugged in for a moment.")

        def done(res):
            ok, msg = res if isinstance(res, tuple) else (False, str(res))
            self._append_log(msg, "SUCCESS" if ok else "ERROR")
            self.notify(msg, "ok" if ok else "err")
            if ok:
                addr = msg.split("connected to", 1)[-1].split()[0] if "connected to" in msg else ""
                if addr:
                    self._remember_wireless(addr)
            self.refresh_devices_async()

        self._bg(lambda: self.adb_manager.switch_usb_to_wifi(serial, 5555, port), done)

    def disconnect_wireless(self, serial: str) -> None:
        port = self.local_port
        self._bg(lambda: self.adb_manager.disconnect_wireless(serial, port),
                 lambda r: self._after_adb_action(r, f"Disconnected {serial}"))

    # -------------------------------------------------------------- wireless

    def _remember_wireless(self, addr: str) -> None:
        self.cfg.remember_wireless(addr)
        save_config(self.cfg)
        current = self.conn_addr_combo.currentText()
        self.conn_addr_combo.clear()
        self.conn_addr_combo.addItems(self.cfg.recent_wireless)
        self.conn_addr_combo.setEditText(current)

    def _wireless_result(self, text: str, kind: str) -> None:
        color = {"ok": GREEN, "err": RED, "warn": AMBER}.get(kind, MUTED)
        self.wireless_result.setStyleSheet(f"color: {color};")
        self.wireless_result.setText(text)

    def _ensure_qr_session(self, force: bool = False) -> None:
        if self._qr_name and not force:
            return
        alphabet = string.ascii_letters + string.digits
        self._qr_name = "adbridge-" + "".join(secrets.choice(alphabet) for _ in range(8))
        self._qr_pass = "".join(secrets.choice(alphabet) for _ in range(10))
        self._qr_pairing = False
        pix = qr_pixmap(f"WIFI:T:ADB;S:{self._qr_name};P:{self._qr_pass};;", 224)
        if pix is None:
            self.qr_label.setText("QR pairing needs the\n'segno' package.\n\nOpen System check ›\nUpdate Python packages.")
            self.qr_status.set("Unavailable", "err")
        else:
            self.qr_label.setPixmap(pix)
            self.qr_status.set("Waiting for phone…", "info")

    def _qr_visible(self) -> bool:
        return self._current_page() == "wireless" and self.pair_tabs.currentIndex() == 0 and self.isVisible()

    def _mdns_tick(self) -> None:
        on_wireless = self._current_page() == "wireless" and self.isVisible()
        pending_auto = self._auto_connect_ip and time.time() < self._auto_connect_deadline
        if not (on_wireless or pending_auto) or self._mdns_busy:
            return
        if not self.adb_manager.is_adb_installed():
            self.mdns_status.set("adb missing", "err")
            return
        self._mdns_busy = True
        port = self.local_port
        check = not self._mdns_checked

        def work():
            avail = self.adb_manager.mdns_available(port) if check else (True, "")
            return avail, self.adb_manager.mdns_services(port)

        self._bg(work, self._on_mdns_result)

    def _on_mdns_result(self, res) -> None:
        self._mdns_busy = False
        if not isinstance(res, tuple):
            return
        (avail, avail_msg), services = res
        if not self._mdns_checked:
            self._mdns_checked = True
            if not avail:
                self.mdns_warn.setText(
                    f"adb reports mDNS discovery is unavailable ({avail_msg}). Update Platform-Tools from "
                    "System check, or use the pairing code / IP address tabs.")
                self.mdns_warn.show()
        self._mdns_services = services
        self.mdns_status.set(f"{len(services)} found" if services else "Listening…", "ok" if services else "info")
        connectable = {s.instance for s in services if s.is_connect}
        self.nav_buttons["wireless"].set_badge(str(len(connectable)) if connectable else "")

        # QR pairing: the phone advertises our generated service name once it scanned the code
        if self._qr_visible() and not self._qr_pairing and self._qr_name:
            match = next((s for s in services if s.is_pairing and s.instance == self._qr_name), None)
            if match:
                self._start_qr_pair(match)

        # After pairing, connect to the phone's connect service as soon as it shows up
        if self._auto_connect_ip and time.time() < self._auto_connect_deadline:
            target = next((s for s in services if s.is_connect and s.ip == self._auto_connect_ip), None)
            if target and not self._is_service_connected(target):
                self._auto_connect_ip = ""
                self.connect_address(target.address)
            elif target:
                self._auto_connect_ip = ""

        if self._current_page() == "wireless":
            self._render_mdns()

    def _mdns_signature(self) -> tuple:
        return tuple((s.instance, s.service_type, s.address, self._is_service_connected(s))
                     for s in self._mdns_services) + (self._qr_name,)

    def _is_service_connected(self, svc: MdnsService) -> bool:
        for d in self.devices:
            if d.serial == svc.address or d.serial.startswith(svc.instance + "."):
                return True
        return False

    def _render_mdns(self, force: bool = False) -> None:
        sig = self._mdns_signature()
        if not force and sig == getattr(self, "_mdns_sig", None):
            return
        self._mdns_sig = sig
        while self.mdns_box.count():
            item = self.mdns_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        services = [s for s in self._mdns_services if not (s.is_pairing and s.instance == self._qr_name)]
        if not services:
            empty = label("Nothing yet. Turn on Wireless debugging on the phone (Developer options) "
                          "and keep that screen open.", "faint", wrap=True)
            self.mdns_box.addWidget(empty)
            return
        for s in services:
            row, rl = card(12, 0, "cardInner")
            h = QHBoxLayout()
            h.setSpacing(12)
            h.addWidget(glyph_label("wireless", 18, ACCENT if s.is_connect else AMBER))
            col = QVBoxLayout()
            col.setSpacing(2)
            col.addWidget(label(s.instance, "cardTitle"))
            col.addWidget(label(s.address, "faint"))
            h.addLayout(col, 1)
            if s.is_pairing:
                h.addWidget(Pill("Pairing mode", "warn"))
                h.addWidget(button("Pair…", lambda svc=s: self._pair_service_prompt(svc), "primary", "sm"))
            elif self._is_service_connected(s):
                h.addWidget(Pill("Connected", "ok"))
            else:
                h.addWidget(Pill("Ready", "info"))
                h.addWidget(button("Connect", lambda svc=s: self.connect_address(svc.address), "primary", "sm"))
            rl.addLayout(h)
            self.mdns_box.addWidget(row)

    def _start_qr_pair(self, svc: MdnsService) -> None:
        self._qr_pairing = True
        self.qr_status.set("Pairing…", "warn")
        port, password = self.local_port, self._qr_pass

        def done(res):
            ok, msg = res if isinstance(res, tuple) else (False, str(res))
            self._append_log(f"QR pairing with {svc.address}: {msg}", "SUCCESS" if ok else "ERROR")
            if ok:
                self.qr_status.set("Paired — connecting…", "ok")
                self._wireless_result("Paired. Connecting to the phone…", "ok")
                self._auto_connect_ip = svc.ip
                self._auto_connect_deadline = time.time() + 25
                QTimer.singleShot(4000, lambda: self._ensure_qr_session(force=True))
            else:
                self.qr_status.set("Pairing failed — try again", "err")
                self._wireless_result(msg, "err")
                QTimer.singleShot(2500, lambda: self._ensure_qr_session(force=True))

        self._bg(lambda: self.adb_manager.pair_wireless(svc.address, password, port), done)

    def _pair_service_prompt(self, svc: MdnsService) -> None:
        code, ok = QInputDialog.getText(self, "Pair device", f"Pairing code shown on {svc.instance}:")
        if ok and code.strip():
            self.pair_device(svc.address, code.strip())

    def _do_pair_with_code(self) -> None:
        addr = self.pair_addr_edit.text().strip()
        code = self.pair_code_edit.text().strip()
        if not addr or not code:
            self._wireless_result("Enter both the pairing address and the code.", "warn")
            return
        self.pair_device(addr, code)

    def pair_device(self, addr: str, code: str) -> None:
        port = self.local_port
        self.pair_btn.setEnabled(False)
        self._wireless_result(f"Pairing with {addr}…", "info")

        def done(res):
            self.pair_btn.setEnabled(True)
            ok, msg = res if isinstance(res, tuple) else (False, str(res))
            self._append_log(f"Pair {addr}: {msg}", "SUCCESS" if ok else "ERROR")
            if ok:
                self.pair_code_edit.clear()
                self._wireless_result("Paired. Connecting…", "ok")
                self._auto_connect_ip = addr.rsplit(":", 1)[0]
                self._auto_connect_deadline = time.time() + 25
                self._mdns_tick()
            else:
                self._wireless_result(msg, "err")

        self._bg(lambda: self.adb_manager.pair_wireless(addr, code, port), done)

    def _do_manual_connect(self) -> None:
        addr = self.conn_addr_combo.currentText().strip()
        if not addr:
            self._wireless_result("Enter the device address, e.g. 192.168.1.50:5555", "warn")
            return
        if ":" not in addr:
            addr += ":5555"
        self.connect_address(addr)

    def connect_address(self, addr: str) -> None:
        port = self.local_port
        self.conn_btn.setEnabled(False)
        self._wireless_result(f"Connecting to {addr}…", "info")

        def done(res):
            self.conn_btn.setEnabled(True)
            ok, msg = res if isinstance(res, tuple) else (False, str(res))
            self._append_log(f"Connect {addr}: {msg}", "SUCCESS" if ok else "ERROR")
            self._wireless_result(msg, "ok" if ok else "err")
            self.notify(msg, "ok" if ok else "err")
            if ok:
                self._remember_wireless(addr)
            self._device_sig = None
            self.refresh_devices_async()

        self._bg(lambda: self.adb_manager.connect_wireless(addr, port), done)

    def _scan_legacy(self) -> None:
        if self._scan_running:
            return
        self._scan_running = True
        self.scan_btn.setEnabled(False)
        self.scan_btn.setText("Scanning…")
        while self.scan_box.count():
            item = self.scan_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        def done(res):
            self._scan_running = False
            self.scan_btn.setEnabled(True)
            self.scan_btn.setText("Scan network for port 5555")
            found = res if isinstance(res, list) else []
            if not found:
                self.scan_box.addWidget(label("No devices with port 5555 open were found.", "faint"))
                return
            for addr in found:
                row = QHBoxLayout()
                lbl = label(addr, "mono")
                row.addWidget(lbl, 1)
                row.addWidget(button("Connect", lambda a=addr: self.connect_address(a), size="sm"))
                w = QWidget()
                w.setLayout(row)
                self.scan_box.addWidget(w)

        self._bg(lambda: scan_subnet_for_adb(5555), done)

    # ---------------------------------------------------------------- tunnel

    def toggle_tunnel(self) -> None:
        if self.tunnel.state in ("CONNECTED", "CONNECTING", "RECONNECTING"):
            self.tunnel.stop()
        else:
            self.start_tunnel()

    def start_tunnel(self) -> None:
        prof = self._collect_profile_from_ui()
        if not prof.host or not prof.username:
            self.go("server")
            self.notify("Enter the server host and username first.", "warn")
            return
        self._save_current_profile(quiet=True)
        self.tunnel.start(prof, selected_device_serial=self.cfg.selected_device_serial or "")

    def stop_tunnel(self) -> None:
        self.tunnel.stop()

    def test_ssh_connection(self) -> None:
        prof = self._collect_profile_from_ui()
        if not prof.host or not prof.username:
            self.go("server")
            self.notify("Enter the server host and username first.", "warn")
            return
        self._save_current_profile(quiet=True)
        self.go("terminal")
        self.run_custom_command("ssh", "echo \"Connected to $(uname -n) ($(uname -sr))\"; adb version 2>&1 | head -1")

    def _apply_tunnel_state(self, state: str) -> None:
        p = self.tunnel.profile or self.cfg.get_active_profile()
        target = f"{p.username}@{p.host}" if p and p.host else ""
        if state == "CONNECTED":
            self.side_pill.set("Connected", "ok")
            self.side_toggle.setText("Stop tunnel")
            set_variant(self.side_toggle, "danger")
            self.ov_toggle.setText("Stop tunnel")
            set_variant(self.ov_toggle, "danger")
            self.ov_state_title.setText("Tunnel is running")
            self.ov_state_sub.setText(
                f"adb on {p.host} now reaches this PC's devices through 127.0.0.1:{self.tunnel.bound_remote_port}.")
        elif state in ("CONNECTING", "RECONNECTING"):
            self.side_pill.set("Reconnecting…" if state == "RECONNECTING" else "Connecting…", "warn")
            self.side_toggle.setText("Cancel")
            set_variant(self.side_toggle, "danger")
            self.ov_toggle.setText("Cancel")
            set_variant(self.ov_toggle, "danger")
            self.ov_state_title.setText("Connecting…" if state == "CONNECTING" else "Connection lost — retrying…")
            self.ov_state_sub.setText(f"Opening SSH session to {target}.")
        else:
            self.side_pill.set("Off", "off")
            self.side_toggle.setText("Start tunnel")
            set_variant(self.side_toggle, "primary")
            self.ov_toggle.setText("Start tunnel")
            set_variant(self.ov_toggle, "primary")
            self.ov_state_title.setText("Tunnel is off")
            self.ov_state_sub.setText("Start the tunnel to make this PC's devices visible to adb on the server.")
        self.side_target.setText(target)
        self.side_target.setVisible(bool(target))

        connected = state == "CONNECTED"
        icon = create_app_icon(connected)
        self.setWindowIcon(icon)
        self.sidebar_logo.setPixmap(icon.pixmap(34, 34))
        if self.tray_icon:
            self.tray_icon.setIcon(icon)
            self.tray_icon.setToolTip(f"ADBridge — {'connected to ' + target if connected else state.lower()}")
            self.tray_toggle_act.setText("Stop tunnel" if state != "DISCONNECTED" else "Start tunnel")
        self._update_overview()

    def _update_overview(self) -> None:
        if not hasattr(self, "ov_dev_title"):
            return
        # Device node
        dev = self.selected_device()
        if not self.adb_manager.is_adb_installed():
            self.ov_dev_pill.set("adb missing", "err")
            self.ov_dev_title.setText("adb not installed")
            self.ov_dev_sub.setText("Open System check to install Platform-Tools.")
        elif dev:
            kind = {"device": "ok", "unauthorized": "warn"}.get(dev.state, "err")
            self.ov_dev_pill.set({"device": "Online"}.get(dev.state, dev.state.capitalize()), kind)
            self.ov_dev_title.setText(dev.friendly_model if dev.state == "device" else dev.serial)
            extra = f" · {len(self.devices) - 1} more" if len(self.devices) > 1 else ""
            self.ov_dev_sub.setText(f"{dev.connection_type} · {dev.serial}{extra}")
        else:
            self.ov_dev_pill.set("None", "off")
            self.ov_dev_title.setText("No device")
            self.ov_dev_sub.setText("Plug in via USB or connect over Wi-Fi.")
        self.ov_dev_btn.setVisible(dev is None)

        # PC node
        if self.adb_manager.is_adb_installed():
            self.ov_pc_pill.set("Ready", "ok")
            self.ov_pc_title.setText("Local adb server")
            self.ov_pc_sub.setText(f"127.0.0.1:{self.local_port}")
        else:
            self.ov_pc_pill.set("Missing", "err")
            self.ov_pc_title.setText("adb missing")
            self.ov_pc_sub.setText("")

        # Server node
        p = self.tunnel.profile if self.tunnel.state != "DISCONNECTED" and self.tunnel.profile else \
            self.cfg.get_active_profile()
        st = self.tunnel.state
        if not p.host:
            self.ov_srv_pill.set("Not set", "off")
            self.ov_srv_title.setText("No server")
            self.ov_srv_sub.setText("Add your SSH server details.")
        else:
            kind, txt = {"CONNECTED": ("ok", "Connected"), "CONNECTING": ("warn", "Connecting"),
                         "RECONNECTING": ("warn", "Retrying")}.get(st, ("off", "Idle"))
            self.ov_srv_pill.set(txt, kind)
            self.ov_srv_title.setText(p.host)
            port = self.tunnel.bound_remote_port if st == "CONNECTED" else p.remote_adb_port
            self.ov_srv_sub.setText(f"{p.username} · ssh port {p.port} · adb port {port}")
        self.ov_srv_btn.setVisible(not p.host)

        port = self.tunnel.bound_remote_port if st == "CONNECTED" else p.remote_adb_port
        if port == 5037:
            self.ov_usage.setText("adb devices -l")
        else:
            self.ov_usage.setText(f"export ADB_SERVER_SOCKET=tcp:localhost:{port} && adb devices -l")

    def _update_telemetry_ui(self) -> None:
        t = self.tunnel
        self.st_uptime.value.setText(format_duration(t.uptime_seconds))
        self.st_req.value.setText(str(t.total_requests))
        self.st_active.value.setText(str(t.active_channels))
        self.st_tx.value.setText(format_bytes(t.bytes_tx))
        self.st_rx.value.setText(format_bytes(t.bytes_rx))

    # -------------------------------------------------------------- commands

    def _on_run_input_command(self) -> None:
        raw = self.cmd_input.text().strip()
        if not raw:
            return
        self.cmd_input.add_history(raw)
        self.cmd_input.clear()
        mode = ["adb", "ssh", "local_adb"][self.exec_mode_combo.currentIndex()]
        self.run_custom_command(mode, raw)

    def run_custom_command(self, mode: str, cmd_str: str) -> None:
        if self._cmd_running:
            self.notify("A command is still running…", "warn")
            return
        prof = self._collect_profile_from_ui()
        if mode in ("adb", "ssh") and (not prof.host or not prof.username):
            self.go("server")
            self.notify("Configure the SSH server first.", "warn")
            return
        if self.tunnel.state == "DISCONNECTED":
            self.tunnel.profile = prof
        serial = self.cfg.selected_device_serial or ""

        self._cmd_running = True
        self.run_cmd_btn.setEnabled(False)
        if self._current_page() != "terminal":
            self.go("terminal")

        clean = cmd_str[4:].strip() if cmd_str.lower().startswith("adb ") else cmd_str
        if mode == "adb":
            header = f"{prof.username}@{prof.host} $ adb {clean}"
            if self.tunnel.state != "CONNECTED":
                self._console("note: tunnel is off — the server won't see this PC's devices.\n", FAINT)
        elif mode == "ssh":
            header = f"{prof.username}@{prof.host} $ {cmd_str}"
        else:
            header = f"this-pc $ adb {clean}"
        self._console(f"\n{header}\n", ACCENT)

        def work():
            if mode == "adb":
                return self.tunnel.execute_remote_adb(cmd_str, device_serial=serial, timeout=90)
            if mode == "ssh":
                return self.tunnel.execute_remote_command(cmd_str, timeout=90)
            t0 = time.perf_counter()
            try:
                args = shlex.split(clean, posix=os.name != "nt")
            except ValueError:
                args = clean.split()
            code, out, err = self.adb_manager.run_local_adb(["-P", str(self.local_port)] + args, timeout=60)
            return code, out, err, int((time.perf_counter() - t0) * 1000)

        self._bg(work, self._on_cmd_finished)

    def _on_cmd_finished(self, res) -> None:
        self._cmd_running = False
        self.run_cmd_btn.setEnabled(True)
        if not isinstance(res, tuple):
            self._console(f"{res}\n", RED)
            return
        code, out, err, ms = res
        if out.strip():
            self._console(out.rstrip() + "\n", TEXT)
        if err.strip():
            self._console(err.rstrip() + "\n", AMBER if code == 0 else RED)
        if not out.strip() and not err.strip():
            self._console("(no output)\n", FAINT)
        status = "ok" if code == 0 else f"exit {code}"
        self._console(f"[{status} · {ms} ms]\n", GREEN if code == 0 else RED)

    def _console(self, text: str, color: str) -> None:
        cur = self.console_output.textCursor()
        cur.movePosition(QTextCursor.End)
        fmt = cur.charFormat()
        fmt.setForeground(QColor(color))
        cur.setCharFormat(fmt)
        cur.insertText(text)
        self.console_output.setTextCursor(cur)
        self.console_output.ensureCursorVisible()

    # ------------------------------------------------------------------ logs

    def _log_visible(self, level: str) -> bool:
        f = self.log_filter.currentIndex()
        if f == 1:
            return level != "ADB"
        if f == 2:
            return level in ("WARN", "ERROR")
        return True

    @staticmethod
    def _log_html(ts: str, level: str, msg: str) -> str:
        col = LEVEL_COLORS.get(level, MUTED)
        return (f'<span style="color:{FAINT}">{ts}</span>&nbsp;&nbsp;'
                f'<span style="color:{col}; font-weight:600">{level:<7}</span>&nbsp;&nbsp;'
                f'<span style="color:{TEXT if level != "INFO" else "#c5cad6"}">{html.escape(msg)}</span>'
                ).replace(" " * 2, "&nbsp;&nbsp;")

    def _append_log(self, msg: str, level: str = "INFO") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_entries.append((ts, level, msg))
        if len(self._log_entries) > 5000:
            del self._log_entries[:1000]
        if self._log_visible(level):
            self.activity_log.appendHtml(self._log_html(ts, level, msg))
        if level != "ADB":
            self._update_recent()

    def _update_recent(self) -> None:
        recent = [e for e in self._log_entries if e[1] != "ADB"][-6:]
        if not recent:
            self.ov_recent.setText("No activity yet.")
            return
        rows = []
        for ts, level, msg in recent:
            col = LEVEL_COLORS.get(level, MUTED)
            short = msg if len(msg) < 140 else msg[:137] + "…"
            rows.append(f'<span style="color:{FAINT}">{ts}</span>&nbsp;&nbsp;'
                        f'<span style="color:{col}">●</span>&nbsp;{html.escape(short)}')
        self.ov_recent.setText("<br>".join(rows))

    def _rerender_log(self) -> None:
        self.activity_log.clear()
        for ts, level, msg in self._log_entries:
            if self._log_visible(level):
                self.activity_log.appendHtml(self._log_html(ts, level, msg))

    def _clear_log(self) -> None:
        self._log_entries.clear()
        self.activity_log.clear()
        self._update_recent()

    def _copy_activity_logs(self) -> None:
        self._copy("\n".join(f"[{ts}] [{lvl}] {msg}" for ts, lvl, msg in self._log_entries))

    # ------------------------------------------------------------- lifecycle

    def _quit_app(self) -> None:
        self._quitting = True
        self.close()

    def closeEvent(self, event) -> None:
        if self.cfg.minimize_to_tray and self.tray_icon and not self._quitting:
            event.ignore()
            self.hide()
            self.tray_icon.showMessage("ADBridge", "Still running in the tray.", QSystemTrayIcon.Information, 2500)
            return
        self._shutdown_cleanly()
        event.accept()
        QApplication.quit()

    def _shutdown_cleanly(self) -> None:
        for timer in ("telemetry_timer", "device_timer", "mdns_timer"):
            try:
                getattr(self, timer).stop()
            except Exception:
                pass
        if self.tray_icon:
            self.tray_icon.hide()
        try:
            self.files.shutdown()
        except Exception:
            pass
        # Closing the SSH session can block on a dead network; don't freeze the window on exit.
        self.tunnel._running = False
        threading.Thread(target=self.tunnel.stop, daemon=True).start()
