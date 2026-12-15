"""
Files page: a dual-pane file manager across this PC, any adb device (USB / Wi-Fi) and the SSH server.

Each pane can show any location. Items move between panes with the arrow button, drag and drop,
or the clipboard (Ctrl+C / Ctrl+X / Ctrl+V); files dropped from the OS file manager are uploaded,
and items copied from a "This PC" pane can be pasted straight into Explorer / Finder.

All file work happens in ``file_ops`` on worker threads; one job runs at a time and shows progress
in the bar at the bottom.
"""

import os
from datetime import datetime
from typing import Callable, List, Optional

from PySide6.QtCore import QFile, QItemSelectionModel, QMimeData, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStyle,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from file_ops import (
    AdbFS,
    Cancelled,
    FileEntry,
    FsError,
    LocalFS,
    Progress,
    SshFS,
    clear_open_cache,
    fetch_for_open,
    needs_staging,
    open_with_system,
    transfer,
    unique_name,
)
from gui import FAINT, RED, _write_ui_assets, button, format_bytes, label

MIME_ITEMS = "application/x-adbridge-items"
MIME_CLIP = "application/x-adbridge-clip"
FILE_STATES = ("device", "recovery")  # adb states that allow shell / push / pull


def _fmt_time(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d  %H:%M") if ts else ""
    except (OverflowError, OSError, ValueError):
        return ""


def _plural(n: int, word: str = "item") -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class FileItem(QTreeWidgetItem):
    def __init__(self, entry: FileEntry, icon):
        super().__init__([entry.name, "" if entry.is_dir else format_bytes(entry.size), _fmt_time(entry.mtime)])
        self.entry = entry
        self.setIcon(0, icon)
        self.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
        if entry.is_link:
            self.setToolTip(0, f"{entry.name}  (link)")

    def __lt__(self, other) -> bool:
        if not isinstance(other, FileItem):
            return super().__lt__(other)
        tree = self.treeWidget()
        col = tree.sortColumn() if tree else 0
        desc = bool(tree) and tree.header().sortIndicatorOrder() == Qt.DescendingOrder
        a, b = self.entry, other.entry
        if a.is_dir != b.is_dir:
            return a.is_dir != desc  # folders stay on top in both sort orders
        if col == 1 and a.size != b.size:
            return a.size < b.size
        if col == 2 and a.mtime != b.mtime:
            return a.mtime < b.mtime
        return a.name.lower() < b.name.lower()


class FileTree(QTreeWidget):
    def __init__(self, pane: "FilePane"):
        super().__init__()
        self.pane = pane
        self.setColumnCount(3)
        self.setHeaderLabels(["Name", "Size", "Modified"])
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSortingEnabled(True)
        self.sortByColumn(0, Qt.AscendingOrder)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.CopyAction)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)

    # -- drag & drop
    def mimeTypes(self) -> List[str]:
        return [MIME_ITEMS, "text/uri-list"]

    def mimeData(self, items) -> QMimeData:
        md = QMimeData()
        md.setData(MIME_ITEMS, self.pane.pane_id.encode())
        if self.pane.fs is not None and self.pane.fs.kind == "local":
            md.setUrls([QUrl.fromLocalFile(self.pane.path_of(i)) for i in items if isinstance(i, FileItem)])
        return md

    def supportedDropActions(self):
        return Qt.CopyAction | Qt.MoveAction

    def _accepts(self, e) -> bool:
        return isinstance(e.source(), FileTree) or e.mimeData().hasUrls()

    def dragEnterEvent(self, e) -> None:
        if self._accepts(e):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e) -> None:
        if self._accepts(e):
            e.setDropAction(Qt.MoveAction if e.modifiers() & Qt.ShiftModifier else Qt.CopyAction)
            e.accept()
        else:
            e.ignore()

    def dropEvent(self, e) -> None:
        md = e.mimeData()
        item = self.itemAt(e.position().toPoint())
        target_dir = self.pane.path_of(item) if isinstance(item, FileItem) and item.entry.is_dir else None
        move = bool(e.modifiers() & Qt.ShiftModifier)
        src = e.source()
        if isinstance(src, FileTree):  # dragged from one of our panes
            self.pane.page.drop_from_pane(src.pane.pane_id, self.pane, target_dir, move)
        elif md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
            self.pane.page.drop_local_paths(paths, self.pane, target_dir)
        e.setDropAction(Qt.CopyAction)  # never let Qt remove the dragged rows itself
        e.accept()

    # -- keyboard
    def keyPressEvent(self, e) -> None:
        k, m = e.key(), e.modifiers()
        ctrl = bool(m & Qt.ControlModifier)
        p = self.pane
        if k in (Qt.Key_Return, Qt.Key_Enter):
            p.activate(self.currentItem())
        elif k == Qt.Key_Backspace or (k == Qt.Key_Up and m & Qt.AltModifier):
            p.go_up()
        elif k == Qt.Key_Left and m & Qt.AltModifier:
            p.go_back()
        elif k == Qt.Key_Delete:
            p.page.delete_selected(p)
        elif k == Qt.Key_F2:
            p.page.rename_selected(p)
        elif k == Qt.Key_F5:
            p.refresh()
        elif ctrl and m & Qt.ShiftModifier and k == Qt.Key_N:
            p.page.new_folder(p)
        elif ctrl and k == Qt.Key_C:
            p.page.set_clipboard(p, move=False)
        elif ctrl and k == Qt.Key_X:
            p.page.set_clipboard(p, move=True)
        elif ctrl and k == Qt.Key_V:
            p.page.paste(p)
        else:
            super().keyPressEvent(e)


class FilePane(QFrame):
    def __init__(self, page: "FilesPage", pane_id: str):
        super().__init__()
        self.page = page
        self.pane_id = pane_id
        self.fs = None
        self.source_key = ""
        self.path = ""
        self.entries: List[FileEntry] = []
        self.loaded = False
        self._token = 0
        self._history: List[str] = []
        self._last_paths = {}  # source key -> last folder
        self._select_after: List[str] = []
        self._icons = QFileIconProvider()
        self._dir_icon = self._icons.icon(QFileIconProvider.Folder)
        self._file_icon = self._icons.icon(QFileIconProvider.File)
        if self._dir_icon.isNull():  # Linux desktops without an icon theme
            self._dir_icon = self.style().standardIcon(QStyle.SP_DirIcon)
        if self._file_icon.isNull():
            self._file_icon = self.style().standardIcon(QStyle.SP_FileIcon)

        self.setObjectName("card")
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 12, 12, 10)
        v.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.source = QComboBox()
        self.source.setMinimumWidth(120)
        self.source.activated.connect(self._on_source_chosen)
        self.places_btn = QToolButton()
        self.places_btn.setText("Places")
        self.places_btn.setPopupMode(QToolButton.InstantPopup)
        self.places_btn.setCursor(Qt.PointingHandCursor)
        self.places_menu = QMenu(self.places_btn)
        self.places_menu.aboutToShow.connect(self._fill_places)
        self.places_btn.setMenu(self.places_menu)
        top.addWidget(self.source, 1)
        top.addWidget(self.places_btn)
        v.addLayout(top)

        nav = QHBoxLayout()
        nav.setSpacing(4)
        icons = _write_ui_assets()
        self.back_btn = button("", self.go_back, "ghost", "icon", "Back (Alt+Left)")
        self.up_btn = button("", self.go_up, "ghost", "icon", "Up one folder (Backspace)")
        self.path_edit = QLineEdit()
        self.path_edit.setObjectName("mono")
        self.path_edit.setPlaceholderText("Path")
        self.path_edit.returnPressed.connect(lambda: self.load(self.path_edit.text()))
        self.refresh_btn = button("", self.refresh, "ghost", "icon", "Refresh (F5)")
        for b, key in ((self.back_btn, "nav_back"), (self.up_btn, "nav_up"), (self.refresh_btn, "nav_refresh")):
            b.setIcon(QIcon(icons[key]))
            b.setIconSize(QSize(16, 16))
        nav.addWidget(self.back_btn)
        nav.addWidget(self.up_btn)
        nav.addWidget(self.path_edit, 1)
        nav.addWidget(self.refresh_btn)
        v.addLayout(nav)

        self.tree = FileTree(self)
        self.tree.itemDoubleClicked.connect(lambda item, _col: self.activate(item))
        self.tree.customContextMenuRequested.connect(self._show_menu)
        self.tree.itemSelectionChanged.connect(self._update_status)
        v.addWidget(self.tree, 1)

        foot = QHBoxLayout()
        foot.setSpacing(6)
        self.status = QLabel("")
        self.status.setObjectName("faint")
        foot.addWidget(self.status, 1)
        foot.addWidget(button("New folder", lambda: self.page.new_folder(self), size="sm",
                              tip="Create a folder here (Ctrl+Shift+N)"))
        arrow = "Copy to right  →" if pane_id == "left" else "←  Copy to left"
        self.send_btn = button(arrow, lambda: self.page.send_to_other(self), "primary", "sm",
                               "Copy the selected items into the folder open in the other pane")
        foot.addWidget(self.send_btn)
        v.addLayout(foot)
        self._update_status()

    # ------------------------------------------------------------------ sources

    def set_sources(self, sources: List[tuple]) -> None:
        self.source.blockSignals(True)
        self.source.clear()
        keys = []
        for key, text in sources:
            self.source.addItem(text, key)
            keys.append(key)
        if self.source_key and self.source_key not in keys:
            # Device went away: keep showing where we are so nothing jumps around.
            self.source.addItem(f"{self.fs.label if self.fs else self.source_key}  (disconnected)", self.source_key)
            keys.append(self.source_key)
        if self.source_key:
            self.source.setCurrentIndex(keys.index(self.source_key))
        self.source.blockSignals(False)

    def _on_source_chosen(self, idx: int) -> None:
        key = self.source.itemData(idx)
        if key and key != self.source_key:
            self.set_source(key)

    def set_source(self, key: str, path: Optional[str] = None) -> None:
        fs = self.page.backend(key)
        if fs is None:
            self._select_combo(self.source_key)
            return
        if self.fs is not None and self.path is not None:
            self._last_paths[self.source_key] = self.path
        self.source_key = key
        self.fs = fs
        self._history.clear()
        self._select_combo(key)
        self.tree.clear()
        self.entries = []
        self.loaded = False
        start = path or self._last_paths.get(key) or ("~" if fs.kind == "ssh" else fs.home())
        self.load(start, push_history=False)

    def _select_combo(self, key: str) -> None:
        i = self.source.findData(key)
        if i >= 0:
            self.source.blockSignals(True)
            self.source.setCurrentIndex(i)
            self.source.blockSignals(False)

    def _fill_places(self) -> None:
        self.places_menu.clear()
        if self.fs is None:
            return
        for text, path in self.fs.places():
            act = self.places_menu.addAction(text)
            act.triggered.connect(lambda checked=False, p=path: self.load(p))
        if self.fs.kind == "local" and self.path:
            self.places_menu.addSeparator()
            self.places_menu.addAction("Open this folder in the system file manager",
                                       lambda: open_with_system(self.path))

    # --------------------------------------------------------------- navigation

    def load(self, raw_path: str, push_history: bool = True, keep_selection: bool = False) -> None:
        if self.fs is None:
            return
        fs = self.fs
        self._token += 1
        token = self._token
        self.status.setText("Loading…")
        self.status.setStyleSheet(f"color: {FAINT};")
        if keep_selection and not self._select_after:
            self._select_after = self.selected_names()

        def work():
            try:
                p = fs.normalize(raw_path)
                return p, fs.list(p)
            except FsError as e:
                return e

        def done(res):
            if token != self._token or fs is not self.fs:
                return  # a newer navigation won
            if isinstance(res, Exception):
                self._select_after = []
                self.status.setText(str(res))
                self.status.setStyleSheet(f"color: {RED};")
                self.path_edit.setText(self.path)
                if not self.loaded:
                    self.tree.clear()
                return
            path, entries = res
            if push_history and self.loaded and path != self.path:
                self._history.append(self.path)
                del self._history[:-50]
            self.path = path
            self._last_paths[self.source_key] = path
            self.loaded = True
            self.path_edit.setText(path)
            self.path_edit.setPlaceholderText("This PC — drives" if path == "" else "Path")
            self._populate(entries)

        self.page.win._bg(work, done)

    def _populate(self, entries: List[FileEntry]) -> None:
        self.entries = entries
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        wanted = set(self._select_after)
        self._select_after = []
        first = None
        for e in entries:
            it = FileItem(e, self._dir_icon if e.is_dir else self._file_icon)
            self.tree.addTopLevelItem(it)
            if e.name in wanted:
                it.setSelected(True)
                first = first or it
        self.tree.setSortingEnabled(True)
        if first:
            self.tree.setCurrentItem(first, 0, QItemSelectionModel.NoUpdate)
            self.tree.scrollToItem(first)
        self._update_status()

    def refresh(self) -> None:
        if self.fs is not None and self.loaded:
            self.load(self.path, push_history=False, keep_selection=True)
        elif self.fs is not None:
            self.load(self.path_edit.text() or self.fs.home(), push_history=False)

    def go_up(self) -> None:
        if self.fs is None or not self.loaded:
            return
        par = self.fs.parent(self.path)
        if par != self.path:
            self._select_after = [self.fs.basename(self.path)]
            self.load(par)

    def go_back(self) -> None:
        if self._history:
            self.load(self._history.pop(), push_history=False)

    def activate(self, item) -> None:
        if not isinstance(item, FileItem):
            return
        if item.entry.is_dir:
            self.load(self.path_of(item))
        else:
            self.page.open_file(self, item)

    # ------------------------------------------------------------------ helpers

    def path_of(self, item: FileItem) -> str:
        return self.fs.join(self.path, item.entry.name)

    def selected_items(self) -> List[FileItem]:
        return [i for i in self.tree.selectedItems() if isinstance(i, FileItem)]

    def selected_paths(self) -> List[str]:
        return [self.path_of(i) for i in self.selected_items()]

    def selected_names(self) -> List[str]:
        return [i.entry.name for i in self.selected_items()]

    def names(self) -> set:
        return {e.name for e in self.entries}

    def can_write_here(self) -> bool:
        return self.fs is not None and self.loaded and not (self.fs.kind == "local" and self.path == "")

    def _update_status(self) -> None:
        if not hasattr(self, "status") or not self.loaded:
            return
        sel = self.selected_items()
        n_dirs = sum(1 for e in self.entries if e.is_dir)
        text = f"{_plural(n_dirs, 'folder')}, {_plural(len(self.entries) - n_dirs, 'file')}"
        if sel:
            size = sum(i.entry.size for i in sel if not i.entry.is_dir)
            text += f"   ·   {len(sel)} selected"
            if size:
                text += f" ({format_bytes(size)})"
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {FAINT};")

    # --------------------------------------------------------------- context menu

    def _show_menu(self, pos) -> None:
        if self.fs is None:
            return
        item = self.tree.itemAt(pos)
        if item is not None and not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)
        sel = self.selected_items()
        other = self.page.other(self)
        menu = QMenu(self)
        if len(sel) == 1:
            menu.addAction("Open" if sel[0].entry.is_dir else "Open with default app", lambda: self.activate(sel[0]))
            menu.addSeparator()
        if sel:
            where = other.fs.label if other.fs else "other pane"
            menu.addAction(f"Copy to {where}", lambda: self.page.send_to_other(self))
            menu.addAction(f"Move to {where}", lambda: self.page.send_to_other(self, move=True))
            menu.addSeparator()
            menu.addAction("Copy\tCtrl+C", lambda: self.page.set_clipboard(self, False))
            menu.addAction("Cut\tCtrl+X", lambda: self.page.set_clipboard(self, True))
        paste = menu.addAction("Paste\tCtrl+V", lambda: self.page.paste(self))
        paste.setEnabled(self.page.clipboard_ready())
        menu.addSeparator()
        if len(sel) == 1:
            menu.addAction("Rename\tF2", lambda: self.page.rename_selected(self))
        if sel:
            menu.addAction("Delete\tDel", lambda: self.page.delete_selected(self))
            menu.addAction("Copy path", lambda: self.page.copy_paths(self))
            menu.addSeparator()
        menu.addAction("New folder\tCtrl+Shift+N", lambda: self.page.new_folder(self))
        menu.addAction("Refresh\tF5", self.refresh)
        menu.exec(self.tree.viewport().mapToGlobal(pos))


class _Job:
    def __init__(self, title: str, fn: Callable[[Progress], object], affects: set,
                 on_done: Optional[Callable] = None, log: bool = True):
        self.title = title
        self.fn = fn
        self.affects = affects
        self.on_done = on_done
        self.log = log
        self.prog = Progress()


class FilesPage(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.local = LocalFS()
        self._adb = {}
        self._ssh: Optional[SshFS] = None
        self.clip: Optional[dict] = None
        self._queue: List[_Job] = []
        self._job: Optional[_Job] = None
        self._shown = False
        clear_open_cache()  # temp copies of remote files opened in a previous session

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(12)
        self.left = FilePane(self, "left")
        self.right = FilePane(self, "right")
        split.addWidget(self.left)
        split.addWidget(self.right)
        lay.addWidget(split, 1)

        self.job_bar = QFrame()
        self.job_bar.setObjectName("card")
        jl = QHBoxLayout(self.job_bar)
        jl.setContentsMargins(14, 10, 14, 10)
        jl.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.job_title = label("", "cardTitle")
        self.job_detail = label("", "faint")
        col.addWidget(self.job_title)
        col.addWidget(self.job_detail)
        jl.addLayout(col, 2)
        self.job_progress = QProgressBar()
        self.job_progress.setTextVisible(False)
        self.job_progress.setFixedHeight(8)
        jl.addWidget(self.job_progress, 3)
        self.job_cancel = button("Cancel", self.cancel_job, "ghost", "sm")
        jl.addWidget(self.job_cancel)
        self.job_bar.hide()
        lay.addWidget(self.job_bar)

        hint = label("Tip: drag items between panes (hold Shift to move), drop files from your desktop to upload, "
                     "or use Ctrl+C / Ctrl+X / Ctrl+V. Double-click a remote file to open a temporary copy.", "faint",
                     wrap=True)
        lay.addWidget(hint)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        # Sources are filled on first show: the Server page (profile fields) is built after this one.

    # ------------------------------------------------------------------ sources

    def sources(self) -> List[tuple]:
        out = [("local", "This PC")]
        for d in self.win.devices:
            if d.state in FILE_STATES:
                mode = "  (recovery)" if d.state == "recovery" else ""
                out.append((f"adb:{d.serial}", f"{d.friendly_model}  ·  {d.connection_type}{mode}"))
        prof = self.win._collect_profile_from_ui()
        if prof.host.strip() and prof.username.strip():
            out.append(("ssh", f"Server  ·  {prof.username}@{prof.host}"))
        else:
            out.append(("ssh", "Server  (not configured)"))
        return out

    def refresh_sources(self) -> None:
        src = self.sources()
        for pane in (self.left, self.right):
            pane.set_sources(src)

    def backend(self, key: str):
        if key == "local":
            return self.local
        if key.startswith("adb:"):
            serial = key[4:]
            dev = next((d for d in self.win.devices if d.serial == serial), None)
            fs = self._adb.get(serial)
            if fs is None:
                fs = self._adb[serial] = AdbFS(self.win.adb_manager, serial)
            fs.adb_port = self.win.local_port
            if dev is not None:
                fs.label = dev.friendly_model
            return fs
        if key == "ssh":
            prof = self.win._collect_profile_from_ui()
            if not prof.host.strip() or not prof.username.strip():
                self.win.notify("Set up the SSH server on the Server page first.", "warn")
                self.win.go("server")
                return None
            sig = (prof.host, prof.port, prof.username, prof.password, prof.key_path)
            if self._ssh is None or self._ssh.signature() != sig:
                old = self._ssh
                if old is not None:
                    self.win._bg(old.close)
                self._ssh = SshFS(prof)
            return self._ssh
        return None

    def on_show(self) -> None:
        self.refresh_sources()
        if self._shown:
            return
        self._shown = True
        self.left.set_source("local")
        dev = self.win.selected_device()
        if dev is None or dev.state not in FILE_STATES:
            dev = next((d for d in self.win.devices if d.state in FILE_STATES), None)
        self.right.set_source(f"adb:{dev.serial}" if dev else "local")

    def show_device(self, serial: str) -> None:
        self._shown = True
        self.refresh_sources()
        if self.left.fs is None:
            self.left.set_source("local")
        self.right.set_source(f"adb:{serial}")

    def other(self, pane: FilePane) -> FilePane:
        return self.right if pane is self.left else self.left

    def shutdown(self) -> None:
        if self._job:
            self._job.prog.cancel()
        if self._ssh:
            self._ssh.close()

    # --------------------------------------------------------------------- jobs

    def submit(self, title: str, fn: Callable[[Progress], object], affects: set,
               on_done: Optional[Callable] = None, log: bool = True) -> None:
        self._queue.append(_Job(title, fn, affects, on_done, log))
        self._start_next()

    def _start_next(self) -> None:
        if self._job is not None:
            self._tick()
            return
        if not self._queue:
            self.job_bar.hide()
            self.timer.stop()
            return
        job = self._job = self._queue.pop(0)
        self.job_title.setText(job.title)
        self.job_detail.setText("")
        self.job_progress.setRange(0, 0)
        self.job_cancel.setEnabled(True)
        self.job_bar.show()
        self.timer.start(200)

        def work():
            try:
                return job.fn(job.prog)
            except (FsError, Cancelled) as e:
                return e

        self.win._bg(work, lambda res: self._finished(job, res))

    def _finished(self, job: _Job, res) -> None:
        self._job = None
        if isinstance(res, Cancelled):
            self.win.notify("Cancelled", "warn")
            self.win._append_log(f"Files: cancelled — {job.title}", "WARNING")
        elif isinstance(res, Exception):
            msg = str(res) or res.__class__.__name__
            self.win.notify(msg, "err")
            self.win._append_log(f"Files: {job.title} failed — {msg}", "ERROR")
        else:
            if isinstance(res, str) and res:
                self.win.notify(res, "ok")
                if job.log:
                    self.win._append_log(f"Files: {res}", "SUCCESS")
            if job.on_done:
                job.on_done(res)
        for pane in (self.left, self.right):
            if pane.fs is not None and pane.fs.key in job.affects:
                pane.refresh()
        self._start_next()

    def _tick(self) -> None:
        job = self._job
        if job is None:
            return
        p = job.prog
        queued = f"   ·   {len(self._queue)} more queued" if self._queue else ""
        if p.total > 0:
            self.job_progress.setRange(0, 1000)
            self.job_progress.setValue(min(999, int(p.done * 1000 / p.total)))
            self.job_detail.setText(f"{p.text}   ·   {format_bytes(min(p.done, p.total))} of "
                                    f"{format_bytes(p.total)}{queued}")
        else:
            self.job_progress.setRange(0, 0)
            self.job_detail.setText(f"{p.text}{queued}")

    def cancel_job(self) -> None:
        if self._job:
            self._job.prog.cancel()
            self.job_cancel.setEnabled(False)
            self.job_detail.setText("Cancelling…")
        self._queue.clear()

    # --------------------------------------------------------------- operations

    def copy_items(self, src_fs, paths: List[str], dst_fs, dst_dir: str, move: bool = False,
                   dst_names: Optional[set] = None) -> None:
        """Copy / move ``paths`` into ``dst_dir``. ``dst_names`` = names already there (None = check later)."""
        if not paths:
            return
        if dst_fs is None:
            self.win.notify("Pick a location in the other pane first.", "warn")
            return
        if dst_fs.kind == "local" and dst_dir == "":
            self.win.notify("Open a folder (not the drive list) as the destination.", "warn")
            return
        same_fs = src_fs.key == dst_fs.key
        if same_fs:
            for p in paths:
                root = p.rstrip("/\\")
                if dst_dir == root or dst_dir.startswith(root + src_fs.sep):
                    self.win.notify("Can't copy a folder into itself.", "warn")
                    return

        def same_dir(p: str) -> bool:
            return same_fs and src_fs.parent(p) == dst_dir

        if move:
            paths = [p for p in paths if not same_dir(p)]
            if not paths:
                return

        taken = set(dst_names or ())
        clashes = [p for p in paths if not same_dir(p) and src_fs.basename(p) in taken]
        policy = "keep"
        if clashes:
            policy = self._ask_conflict(clashes, src_fs, dst_fs, dst_dir)
            if policy is None:
                return

        plan = []  # (src path, destination name, replace existing?)
        for p in paths:
            name = src_fs.basename(p)
            replace = False
            if same_dir(p):
                name = unique_name(name, taken)
            elif name in taken:
                if policy == "skip":
                    continue
                if policy == "replace":
                    replace = True
                else:
                    name = unique_name(name, taken)
            taken.add(name)
            plan.append((p, name, replace))
        if not plan:
            return

        verb, done_verb = ("Moving", "Moved") if move else ("Copying", "Copied")
        what = f"“{plan[0][1]}”" if len(plan) == 1 else _plural(len(plan))
        title = f"{verb} {what} to {dst_fs.label}"
        check_later = dst_names is None

        def fn(prog: Progress):
            prog.text = "Preparing…"
            if not same_fs or src_fs.kind == "local":
                factor = 2 if needs_staging(src_fs, dst_fs) else 1
                prog.total = sum(src_fs.size(p) for p, _n, _r in plan) * factor
            existing = {e.name for e in dst_fs.list(dst_dir)} if check_later else None
            for src, name, replace in plan:
                prog.check()
                if existing is not None:
                    if name in existing:
                        name = unique_name(name, existing)
                    existing.add(name)
                dst = dst_fs.join(dst_dir, name)
                if replace:
                    prog.text = f"Replacing {name}"
                    dst_fs.delete(dst)
                transfer(src_fs, src, dst_fs, dst, prog, move=move)
            return f"{done_verb} {what} to {dst_fs.label}"

        def select_new(_res):
            for pane in (self.left, self.right):
                if pane.fs is dst_fs and pane.path == dst_dir:
                    pane._select_after = [n for _p, n, _r in plan]

        self.submit(title, fn, {src_fs.key, dst_fs.key}, on_done=select_new)

    def _ask_conflict(self, clashes: List[str], src_fs, dst_fs, dst_dir: str) -> Optional[str]:
        names = ", ".join(f"“{src_fs.basename(p)}”" for p in clashes[:3])
        if len(clashes) > 3:
            names += f" and {len(clashes) - 3} more"
        box = QMessageBox(self)
        box.setWindowTitle("Items already exist")
        box.setIcon(QMessageBox.Question)
        box.setText(f"{names} already {'exists' if len(clashes) == 1 else 'exist'} in "
                    f"{dst_fs.label}: {dst_dir or '/'}")
        box.setInformativeText("Replace deletes the existing item first.")
        replace = box.addButton("Replace", QMessageBox.DestructiveRole)
        keep = box.addButton("Keep both", QMessageBox.AcceptRole)
        skip = box.addButton("Skip", QMessageBox.RejectRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(keep)
        box.exec()
        clicked = box.clickedButton()
        if clicked is replace:
            return "replace"
        if clicked is keep:
            return "keep"
        if clicked is skip:
            return "skip"
        return None

    def send_to_other(self, pane: FilePane, move: bool = False) -> None:
        paths = pane.selected_paths()
        if not paths:
            self.win.notify("Select files or folders first.", "warn")
            return
        other = self.other(pane)
        if not other.can_write_here():
            self.win.notify("Open a destination folder in the other pane first.", "warn")
            return
        self.copy_items(pane.fs, paths, other.fs, other.path, move, other.names())

    def drop_from_pane(self, src_id: str, dst: FilePane, target_dir: Optional[str], move: bool) -> None:
        src = self.left if src_id == "left" else self.right
        paths = src.selected_paths()
        if not paths or src.fs is None or not dst.can_write_here():
            return
        if src is dst and (target_dir is None or target_dir in paths):
            return
        names = dst.names() if target_dir is None else None
        self.copy_items(src.fs, paths, dst.fs, target_dir or dst.path, move, names)

    def drop_local_paths(self, paths: List[str], dst: FilePane, target_dir: Optional[str]) -> None:
        paths = [os.path.normpath(p) for p in paths if p and os.path.exists(p)]
        if not paths or not dst.can_write_here():
            return
        names = dst.names() if target_dir is None else None
        self.copy_items(self.local, paths, dst.fs, target_dir or dst.path, False, names)

    # -- clipboard
    def set_clipboard(self, pane: FilePane, move: bool) -> None:
        paths = pane.selected_paths()
        if not paths:
            return
        self.clip = {"fs": pane.fs, "paths": paths, "move": move, "text": "\n".join(paths)}
        md = QMimeData()
        md.setData(MIME_CLIP, b"1")
        md.setText(self.clip["text"])
        if pane.fs.kind == "local":
            md.setUrls([QUrl.fromLocalFile(p) for p in paths])  # paste into Explorer / Finder works too
        cb = QApplication.clipboard()
        cb.setMimeData(md)
        # If the OS clipboard is unavailable (locked by another app, headless session), keep an in-app copy.
        self.clip["system"] = cb.ownsClipboard() or cb.text() == self.clip["text"]
        self.win.notify(f"{_plural(len(paths))} {'cut' if move else 'copied'} — paste into any pane", "info")

    def _clip_is_ours(self) -> bool:
        """True while the system clipboard still holds what we last copied (nobody copied anything since)."""
        if self.clip is None:
            return False
        cb = QApplication.clipboard()
        if not self.clip.get("system"):
            return True
        return cb.ownsClipboard() or cb.text() == self.clip["text"]

    def clipboard_ready(self) -> bool:
        md = QApplication.clipboard().mimeData()
        return self._clip_is_ours() or (md is not None and md.hasUrls())

    def paste(self, pane: FilePane) -> None:
        if not pane.can_write_here():
            self.win.notify("Open a folder to paste into first.", "warn")
            return
        md = QApplication.clipboard().mimeData()
        if self._clip_is_ours():
            c = self.clip
            self.copy_items(c["fs"], c["paths"], pane.fs, pane.path, c["move"], pane.names())
            if c["move"]:
                self.clip = None
                QApplication.clipboard().clear()
        elif md is not None and md.hasUrls():
            self.drop_local_paths([u.toLocalFile() for u in md.urls() if u.isLocalFile()], pane, None)
        else:
            self.win.notify("Nothing to paste — copy some files first.", "warn")

    def copy_paths(self, pane: FilePane) -> None:
        self.win._copy("\n".join(pane.selected_paths()))

    # -- single-pane actions
    def new_folder(self, pane: FilePane) -> None:
        if not pane.can_write_here():
            self.win.notify("Open a folder first.", "warn")
            return
        default = unique_name("New folder", pane.names())
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:", text=default)
        name = name.strip()
        if not ok or not name:
            return
        if not self._valid_name(name, pane.fs):
            return
        if name in pane.names():
            self.win.notify(f"“{name}” already exists.", "warn")
            return
        fs, path = pane.fs, pane.fs.join(pane.path, name)
        pane._select_after = [name]
        self.submit(f"Creating folder “{name}”", lambda prog: fs.mkdir(path) or f"Created “{name}”", {fs.key},
                    log=False)

    def rename_selected(self, pane: FilePane) -> None:
        items = pane.selected_items()
        if len(items) != 1:
            return
        old = items[0].entry.name
        dlg = QInputDialog(self)
        dlg.setWindowTitle("Rename")
        dlg.setLabelText("New name:")
        dlg.setTextValue(old)
        # Pre-select the name without the extension, like Explorer / Finder.
        QTimer.singleShot(0, lambda: self._select_stem(dlg, old, items[0].entry.is_dir))
        if not dlg.exec():
            return
        new = dlg.textValue().strip()
        if not new or new == old or not self._valid_name(new, pane.fs):
            return
        if new in pane.names() and new.lower() != old.lower():
            self.win.notify(f"“{new}” already exists.", "warn")
            return
        fs = pane.fs
        src, dst = fs.join(pane.path, old), fs.join(pane.path, new)
        pane._select_after = [new]
        self.submit(f"Renaming “{old}”", lambda prog: fs.rename(src, dst) or f"Renamed to “{new}”", {fs.key},
                    log=False)

    @staticmethod
    def _select_stem(dlg: QInputDialog, name: str, is_dir: bool) -> None:
        edit = dlg.findChild(QLineEdit)
        if edit is None:
            return
        stem = len(name) if is_dir else len(os.path.splitext(name)[0]) or len(name)
        edit.setSelection(0, stem)

    def _valid_name(self, name: str, fs) -> bool:
        bad = '\\/:*?"<>|' if fs.kind == "local" and os.name == "nt" else "/"
        if name in (".", "..") or any(c in bad for c in name):
            self.win.notify(f"A name can't contain {' '.join(bad)}", "warn")
            return False
        return True

    def delete_selected(self, pane: FilePane) -> None:
        paths = pane.selected_paths()
        if not paths:
            return
        fs = pane.fs
        what = f"“{fs.basename(paths[0])}”" if len(paths) == 1 else _plural(len(paths))
        if fs.kind == "local":
            bin_name = "Recycle Bin" if os.name == "nt" else "Trash"
            question = f"Move {what} to the {bin_name}?"
        else:
            question = f"Permanently delete {what} from {fs.label}?\n\nThis can't be undone."
        ans = QMessageBox.warning(self, "Delete", question, QMessageBox.Yes | QMessageBox.Cancel,
                                  QMessageBox.Cancel)
        if ans != QMessageBox.Yes:
            return
        if self.clip and self.clip["fs"] is fs:
            self.clip["paths"] = [p for p in self.clip["paths"] if p not in paths]

        def fn(prog: Progress):
            for p in paths:
                prog.check()
                prog.text = fs.basename(p)
                if fs.kind == "local" and QFile.moveToTrash(p):
                    continue
                fs.delete(p)  # remote, or no trash available (e.g. network drive)
            return f"Deleted {what}"

        self.submit(f"Deleting {what}", fn, {fs.key})

    def open_file(self, pane: FilePane, item: FileItem) -> None:
        fs, path = pane.fs, pane.path_of(item)
        if fs.kind == "local":
            try:
                open_with_system(path)
            except OSError as e:
                self.win.notify(f"Could not open: {e}", "err")
            return
        size = item.entry.size

        def fn(prog: Progress):
            prog.total = size
            return ("opened", fetch_for_open(fs, path, prog))

        def done(res):
            try:
                open_with_system(res[1])
            except OSError as e:
                self.win.notify(f"Could not open: {e}", "err")

        self.submit(f"Opening “{item.entry.name}”", fn, set(), on_done=done, log=False)
