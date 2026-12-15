"""
File-system backends for the ADBridge file manager.

Three places can be browsed and modified with the same small API:

* ``LocalFS``  - this PC
* ``AdbFS``    - any adb device (USB, Wi-Fi / Wireless Debugging, emulator) via ``adb shell`` / ``push`` / ``pull``
* ``SshFS``    - the SSH server via SFTP (plus a few shell commands for fast server-side copy / delete)

``transfer()`` copies or moves one item between any two backends. Anything that is neither
"to this PC" nor "from this PC" (e.g. device -> server) is staged through a temporary folder on this PC.

Every method here is blocking and meant to be called from a worker thread. Long operations report to a
``Progress`` object that the UI polls, and stop with ``Cancelled`` when ``Progress.cancel()`` is called.
"""

import os
import posixpath
import re
import shlex
import shutil
import stat as statmod
import string
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

import paramiko

from config import USER_DATA_DIR, ServerProfile
from dependencies import CREATE_NO_WINDOW

OPEN_CACHE_DIR = os.path.join(USER_DATA_DIR, "open")


class FsError(Exception):
    """A file operation failed; the message is shown to the user."""


class Cancelled(Exception):
    """The user cancelled the running operation."""


@dataclass
class FileEntry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0
    is_link: bool = False


class Progress:
    """Shared between a worker thread (writes) and the UI (polls). Byte counts are best effort."""

    def __init__(self) -> None:
        self.total = 0  # bytes expected for the whole job (0 = unknown)
        self.base = 0  # bytes finished by earlier files / phases
        self.current = 0  # bytes of the file in flight
        self.text = ""
        self._cancel = threading.Event()

    @property
    def done(self) -> int:
        return self.base + self.current

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def commit(self, nbytes: Optional[int] = None) -> None:
        """Mark the in-flight item finished (``nbytes`` = its real size when known)."""
        self.base += self.current if nbytes is None else nbytes
        self.current = 0


def open_with_system(path: str) -> None:
    """Open a local file or folder with the OS default application."""
    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def unique_name(name: str, taken: set) -> str:
    """'photo.jpg' -> 'photo (2).jpg' (first free number)."""
    if name not in taken:
        return name
    stem, ext = os.path.splitext(name)  # ".bashrc" -> (".bashrc", "")
    n = 2
    while f"{stem} ({n}){ext}" in taken:
        n += 1
    return f"{stem} ({n}){ext}"


def _local_tree_size(path: str) -> int:
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _remove_local(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        try:
            os.remove(path)
        except OSError:
            pass


# --------------------------------------------------------------------------------------
# This PC
# --------------------------------------------------------------------------------------


class LocalFS:
    kind = "local"
    key = "local"
    label = "This PC"
    sep = os.sep

    # -- paths
    def home(self) -> str:
        return os.path.expanduser("~")

    def normalize(self, path: str) -> str:
        path = os.path.expanduser(path.strip().strip('"'))
        if not path:
            return "" if os.name == "nt" else "/"
        if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", path):
            path += "\\"
        return os.path.abspath(path)

    def join(self, directory: str, name: str) -> str:
        return os.path.join(directory, name) if directory else name

    def parent(self, path: str) -> str:
        if not path:
            return ""
        par = os.path.dirname(path.rstrip("\\/") or path)
        if os.name == "nt":
            if re.fullmatch(r"[A-Za-z]:\\?", path):
                return ""  # drive root -> "This PC" (drive list)
            if re.fullmatch(r"[A-Za-z]:", par):
                par += "\\"
            return par
        return par or "/"

    def basename(self, path: str) -> str:
        return os.path.basename(path.rstrip("\\/")) or path

    def places(self) -> List[tuple]:
        home = self.home()
        out = [("Home", home)]
        for name in ("Desktop", "Documents", "Downloads", "Pictures"):
            p = os.path.join(home, name)
            if os.path.isdir(p):
                out.append((name, p))
        if os.name == "nt":
            out.append(("Drives", ""))
        else:
            out.append(("Root  /", "/"))
        return out

    # -- reading
    def list(self, path: str) -> List[FileEntry]:
        if os.name == "nt" and path == "":
            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            return [FileEntry(d, True) for d in drives]
        try:
            entries = []
            with os.scandir(path) as it:
                for e in it:
                    try:
                        is_dir = e.is_dir()
                        st = e.stat(follow_symlinks=True)
                        entries.append(FileEntry(e.name, is_dir, 0 if is_dir else st.st_size, st.st_mtime,
                                                 e.is_symlink()))
                    except OSError:
                        entries.append(FileEntry(e.name, False, 0, 0, True))
            return entries
        except FileNotFoundError:
            raise FsError(f"Folder not found: {path}")
        except PermissionError:
            raise FsError(f"Permission denied: {path}")
        except NotADirectoryError:
            raise FsError(f"Not a folder: {path}")
        except OSError as e:
            raise FsError(str(e))

    def exists(self, path: str) -> bool:
        return os.path.lexists(path)

    def is_dir(self, path: str) -> bool:
        return os.path.isdir(path)

    def size(self, path: str) -> int:
        return _local_tree_size(path)

    # -- writing
    def mkdir(self, path: str) -> None:
        try:
            os.mkdir(path)
        except OSError as e:
            raise FsError(f"Could not create folder: {e.strerror or e}")

    def rename(self, src: str, dst: str) -> None:
        if os.path.lexists(dst) and os.path.normcase(src) != os.path.normcase(dst):
            raise FsError(f"'{self.basename(dst)}' already exists")
        try:
            os.rename(src, dst)
        except OSError as e:
            raise FsError(f"Rename failed: {e.strerror or e}")

    def delete(self, path: str) -> None:
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                def onerror(func, p, _exc):
                    # read-only files on Windows
                    os.chmod(p, statmod.S_IWRITE)
                    func(p)
                shutil.rmtree(path, onerror=onerror)
            else:
                os.remove(path)
        except OSError as e:
            raise FsError(f"Delete failed: {e.strerror or e}")

    def copy(self, src: str, dst: str, prog: Progress) -> None:
        try:
            if os.path.isdir(src):
                os.makedirs(dst, exist_ok=True)
                for name in os.listdir(src):
                    self.copy(os.path.join(src, name), os.path.join(dst, name), prog)
                return
            prog.text = os.path.basename(src)
            with open(src, "rb") as fi, open(dst, "wb") as fo:
                while True:
                    prog.check()
                    chunk = fi.read(1024 * 1024)
                    if not chunk:
                        break
                    fo.write(chunk)
                    prog.current += len(chunk)
            shutil.copystat(src, dst, follow_symlinks=True)
            prog.commit()
        except Cancelled:
            _remove_local(dst)
            raise
        except OSError as e:
            raise FsError(f"Copy failed for {os.path.basename(src)}: {e.strerror or e}")

    def move(self, src: str, dst: str, prog: Progress) -> None:
        prog.text = os.path.basename(src)
        try:
            shutil.move(src, dst)
        except OSError as e:
            raise FsError(f"Move failed: {e.strerror or e}")

    # A "transfer" to/from this PC is just a local copy.
    def download(self, src: str, local_dst: str, prog: Progress) -> None:
        self.copy(src, local_dst, prog)

    def upload(self, local_src: str, dst: str, prog: Progress) -> None:
        self.copy(local_src, dst, prog)

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------------------
# adb device (USB / Wi-Fi / emulator)
# --------------------------------------------------------------------------------------


def _q(path: str) -> str:
    return shlex.quote(path)


class AdbFS:
    kind = "adb"
    sep = "/"

    def __init__(self, adb_manager, serial: str, adb_port: int = 5037, label: str = ""):
        self.mgr = adb_manager
        self.serial = serial
        self.adb_port = adb_port
        self.label = label or serial
        self.key = f"adb:{serial}"

    # -- paths
    def home(self) -> str:
        return "/sdcard"

    def normalize(self, path: str) -> str:
        path = path.strip().replace("\\", "/")
        if not path:
            return "/"
        if path.startswith("~"):
            path = "/sdcard" + path[1:]
        if not path.startswith("/"):
            path = "/sdcard/" + path
        return posixpath.normpath(path).replace("//", "/")

    def join(self, directory: str, name: str) -> str:
        return posixpath.join(directory or "/", name)

    def parent(self, path: str) -> str:
        return posixpath.dirname(path.rstrip("/")) or "/"

    def basename(self, path: str) -> str:
        return posixpath.basename(path.rstrip("/")) or "/"

    def places(self) -> List[tuple]:
        return [
            ("Internal storage", "/sdcard"),
            ("Download", "/sdcard/Download"),
            ("Camera (DCIM)", "/sdcard/DCIM"),
            ("Pictures", "/sdcard/Pictures"),
            ("Documents", "/sdcard/Documents"),
            ("Temp  /data/local/tmp", "/data/local/tmp"),
            ("Root  /", "/"),
        ]

    # -- plumbing
    def _base_args(self) -> List[str]:
        return ["-P", str(self.adb_port), "-s", self.serial]

    def _sh(self, script: str, timeout: int = 60) -> tuple:
        """Run a shell script on the device; returns (exit_code, combined_output). Works on old adb too."""
        code, out, err = self.mgr.run_local_adb(
            self._base_args() + ["shell", f"( {script} ); echo __RC__$?"], timeout=timeout
        )
        text = (out or "") + (err or "")
        m = re.search(r"__RC__(\d+)\s*$", text)
        if not m:
            msg = (err or out or "").strip() or "no response from device"
            raise FsError(f"adb: {msg.splitlines()[-1]}")
        return int(m.group(1)), text[: m.start()].replace("\r\n", "\n").strip()

    def _must(self, script: str, what: str, timeout: int = 120) -> str:
        rc, out = self._sh(script, timeout)
        if rc != 0:
            raise FsError(f"{what}: {out.splitlines()[-1] if out else f'exit {rc}'}")
        return out

    # -- reading
    def list(self, path: str) -> List[FileEntry]:
        script = (
            f"cd {_q(path)} 2>/dev/null || {{ echo __NOENT__; exit 0; }}; "
            "[ -r . ] || { echo __DENIED__; exit 0; }; "
            "if command -v stat >/dev/null 2>&1; then "
            "stat -L -c '%f|%s|%Y|%n' ./* ./.* 2>/dev/null; "
            "else echo __LS__; ls -la; fi"
        )
        rc, out = self._sh(script, timeout=45)
        if "__NOENT__" in out:
            raise FsError(f"Folder not found or not accessible: {path}")
        if "__DENIED__" in out:
            raise FsError(f"Permission denied: {path}  (Android blocks this folder without root)")
        if "__LS__" in out:
            return self._parse_ls(out.split("__LS__", 1)[1])
        entries = []
        for line in out.splitlines():
            parts = line.split("|", 3)
            if len(parts) != 4 or not parts[3].startswith("./"):
                continue
            name = parts[3][2:]
            if name in (".", "..", ""):
                continue
            try:
                mode = int(parts[0], 16)
                is_dir = statmod.S_ISDIR(mode)
                entries.append(FileEntry(name, is_dir, 0 if is_dir else int(parts[1]), float(parts[2])))
            except ValueError:
                continue
        if not entries:
            # stat with -L hides broken links / fails on some old toybox builds -> fall back to ls
            rc2, out2 = self._sh(f"cd {_q(path)} && ls -la", timeout=45)
            if rc2 == 0:
                return self._parse_ls(out2)
        return entries

    @staticmethod
    def _parse_ls(text: str) -> List[FileEntry]:
        entries = []
        rx = re.compile(r"^([\-dlcbsp][\-rwxsStTl]{9}\S*)\s+(.*?)(\d{4}-\d\d-\d\d \d\d:\d\d)\s(.+)$")
        for line in text.splitlines():
            m = rx.match(line.strip("\r"))
            if not m:
                continue
            perms, mid, when, name = m.groups()
            is_link = perms.startswith("l")
            if is_link and " -> " in name:
                name, target = name.split(" -> ", 1)
            if name in (".", ".."):
                continue
            nums = re.findall(r"\b(\d+)\b", mid)
            size = int(nums[-1]) if nums else 0
            try:
                mtime = time.mktime(time.strptime(when, "%Y-%m-%d %H:%M"))
            except ValueError:
                mtime = 0
            is_dir = perms.startswith("d") or (is_link and "." not in posixpath.basename(name))
            entries.append(FileEntry(name, is_dir, 0 if is_dir else size, mtime, is_link))
        return entries

    def exists(self, path: str) -> bool:
        rc, _ = self._sh(f"[ -e {_q(path)} ] || [ -L {_q(path)} ]", timeout=20)
        return rc == 0

    def is_dir(self, path: str) -> bool:
        rc, _ = self._sh(f"[ -d {_q(path)} ]", timeout=20)
        return rc == 0

    def size(self, path: str) -> int:
        rc, out = self._sh(
            f"if [ -d {_q(path)} ]; then du -sk {_q(path)}; else echo F $(stat -L -c %s {_q(path)}); fi",
            timeout=120,
        )
        try:
            first = out.split()
            if first and first[0] == "F":
                return int(first[1])
            return int(first[0]) * 1024
        except (IndexError, ValueError):
            return 0

    # -- writing
    def mkdir(self, path: str) -> None:
        self._must(f"mkdir {_q(path)}", "Could not create folder")

    def rename(self, src: str, dst: str) -> None:
        self._must(f"if [ -e {_q(dst)} ]; then echo 'already exists'; exit 1; fi; mv {_q(src)} {_q(dst)}",
                   "Rename failed")

    def delete(self, path: str) -> None:
        self._must(f"rm -rf {_q(path)}", "Delete failed", timeout=600)

    def copy(self, src: str, dst: str, prog: Progress) -> None:
        prog.text = self.basename(src)
        self._must(f"cp -r {_q(src)} {_q(dst)}", "Copy failed", timeout=3600)
        prog.commit(0)

    def move(self, src: str, dst: str, prog: Progress) -> None:
        prog.text = self.basename(src)
        self._must(f"mv {_q(src)} {_q(dst)}", "Move failed", timeout=3600)

    # -- transfers
    def _run_transfer(self, args: List[str], prog: Progress, measure: Callable[[], int],
                      cleanup: Callable[[], None]) -> None:
        self.mgr.refresh_adb_path()
        cmd = [self.mgr.adb_path] + self._base_args() + args
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            raise FsError(f"Could not start adb: {e}")
        chunks: List[bytes] = []
        reader = threading.Thread(target=lambda: chunks.append(proc.stdout.read() or b""), daemon=True)
        reader.start()
        last = 0.0
        while proc.poll() is None:
            if prog.cancelled:
                proc.kill()
                proc.wait()
                cleanup()
                raise Cancelled()
            if time.time() - last > 0.8:
                last = time.time()
                try:
                    prog.current = measure()
                except Exception:
                    pass
            time.sleep(0.12)
        reader.join(timeout=5)
        out = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or re.search(r"\berror:|failed to|No such file|Permission denied", out):
            last_line = out.splitlines()[-1] if out else f"adb exited with {proc.returncode}"
            raise FsError(last_line.replace("adb: error: ", ""))

    def download(self, src: str, local_dst: str, prog: Progress) -> None:
        prog.text = self.basename(src)
        self._run_transfer(["pull", "-a", src, local_dst], prog,
                           measure=lambda: _local_tree_size(local_dst),
                           cleanup=lambda: _remove_local(local_dst))
        if os.path.isdir(local_dst):
            # older adb versions skip empty folders on pull - recreate them.
            rc, out = self._sh(f"cd {_q(src)} && find . -type d", timeout=120)
            if rc == 0:
                for rel in out.splitlines():
                    rel = rel.strip()
                    if rel.startswith("./"):
                        os.makedirs(os.path.join(local_dst, *rel[2:].split("/")), exist_ok=True)
        prog.commit(_local_tree_size(local_dst))

    def upload(self, local_src: str, dst: str, prog: Progress) -> None:
        prog.text = os.path.basename(local_src)
        is_dir = os.path.isdir(local_src)

        def measure() -> int:
            if is_dir:
                rc, out = self._sh(f"du -sk {_q(dst)} 2>/dev/null", timeout=10)
                return int(out.split()[0]) * 1024 if out else 0
            rc, out = self._sh(f"stat -c %s {_q(dst)} 2>/dev/null", timeout=10)
            return int(out.split()[0]) if out else 0

        self._run_transfer(["push", local_src, dst], prog, measure,
                           cleanup=lambda: self._sh(f"rm -rf {_q(dst)}", timeout=60))
        if is_dir:
            # adb push silently skips empty folders - recreate the full folder tree.
            rels = [os.path.relpath(r, local_src).replace(os.sep, "/") for r, _d, _f in os.walk(local_src)]
            targets = [dst if r == "." else posixpath.join(dst, r) for r in rels]
            for i in range(0, len(targets), 40):
                self._sh("mkdir -p " + " ".join(_q(t) for t in targets[i:i + 40]), timeout=60)
        prog.commit(_local_tree_size(local_src))

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------------------
# SSH server (SFTP)
# --------------------------------------------------------------------------------------


class SshFS:
    kind = "ssh"
    sep = "/"

    def __init__(self, profile: ServerProfile):
        self.profile = profile
        self.key = f"ssh:{profile.username}@{profile.host}:{profile.port}"
        self.label = f"{profile.username}@{profile.host}"
        self._client: Optional[paramiko.SSHClient] = None
        self._browse: Optional[paramiko.SFTPClient] = None
        self._conn_lock = threading.Lock()
        self._browse_lock = threading.Lock()
        self._home = ""

    def signature(self) -> tuple:
        p = self.profile
        return (p.host, p.port, p.username, p.password, p.key_path)

    # -- connection
    def _connect(self) -> paramiko.SSHClient:
        with self._conn_lock:
            t = self._client.get_transport() if self._client else None
            if t and t.is_active():
                return self._client
            p = self.profile
            if not p.host.strip() or not p.username.strip():
                raise FsError("No SSH server configured - fill in the Server page first.")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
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
            key = os.path.expanduser(p.key_path.strip()) if p.key_path else ""
            if key and os.path.isfile(key):
                kwargs["key_filename"] = key
            try:
                client.connect(**kwargs)
            except Exception as e:
                raise FsError(f"SSH connection failed: {e}")
            client.get_transport().set_keepalive(30)
            self._client = client
            self._browse = None
            return client

    def _new_sftp(self) -> paramiko.SFTPClient:
        try:
            return self._connect().open_sftp()
        except FsError:
            raise
        except Exception as e:
            raise FsError(f"SFTP is not available on the server: {e}")

    def _with_browse(self, fn):
        """Run fn(sftp) on the shared browsing channel, reconnecting once if it died."""
        with self._browse_lock:
            for attempt in (1, 2):
                try:
                    if self._browse is None or self._browse.sock.closed:
                        self._browse = self._new_sftp()
                    return fn(self._browse)
                except (EOFError, paramiko.SSHException, OSError) as e:
                    alive = self._browse is not None and not self._browse.sock.closed
                    if alive and not isinstance(e, (EOFError, paramiko.SSHException)):
                        raise  # a normal SFTP error (not found, denied, exists...) on a healthy channel
                    self._browse = None
                    if attempt == 2:
                        raise FsError(f"SFTP error: {e}")

    def _exec(self, command: str, timeout: int = 3600) -> tuple:
        client = self._connect()
        try:
            _in, out, err = client.exec_command(command, timeout=timeout)
            _in.close()
            o = out.read().decode("utf-8", errors="replace")
            e = err.read().decode("utf-8", errors="replace")
            return out.channel.recv_exit_status(), o, e
        except Exception as e:
            raise FsError(f"Remote command failed: {e}")

    @staticmethod
    def _err(e: Exception, path: str) -> FsError:
        if isinstance(e, FsError):
            return e
        if isinstance(e, FileNotFoundError) or getattr(e, "errno", None) == 2:
            return FsError(f"Not found: {path}")
        if isinstance(e, PermissionError) or getattr(e, "errno", None) == 13:
            return FsError(f"Permission denied: {path}")
        return FsError(f"{e}")

    # -- paths
    def home(self) -> str:
        if not self._home:
            self._home = self._with_browse(lambda s: s.normalize("."))
        return self._home

    def normalize(self, path: str) -> str:
        path = path.strip()
        if not path:
            return "/"
        if path == "~" or path.startswith("~/"):
            path = self.home() + path[1:]
        elif not path.startswith("/"):
            path = posixpath.join(self.home(), path)
        return posixpath.normpath(path).replace("//", "/")

    def join(self, directory: str, name: str) -> str:
        return posixpath.join(directory or "/", name)

    def parent(self, path: str) -> str:
        return posixpath.dirname(path.rstrip("/")) or "/"

    def basename(self, path: str) -> str:
        return posixpath.basename(path.rstrip("/")) or "/"

    def places(self) -> List[tuple]:
        return [("Home", "~"), ("Temp  /tmp", "/tmp"), ("Root  /", "/")]

    # -- reading
    def list(self, path: str) -> List[FileEntry]:
        def work(sftp):
            out = []
            for a in sftp.listdir_attr(path):
                mode = a.st_mode or 0
                is_link = statmod.S_ISLNK(mode)
                is_dir = statmod.S_ISDIR(mode)
                size = a.st_size or 0
                if is_link:
                    try:
                        t = sftp.stat(posixpath.join(path, a.filename))
                        is_dir = statmod.S_ISDIR(t.st_mode or 0)
                        size = t.st_size or 0
                    except Exception:
                        pass
                out.append(FileEntry(a.filename, is_dir, 0 if is_dir else size, a.st_mtime or 0, is_link))
            return out

        try:
            return self._with_browse(work)
        except Exception as e:
            raise self._err(e, path)

    def _stat(self, path: str):
        return self._with_browse(lambda s: s.stat(path))

    def exists(self, path: str) -> bool:
        try:
            self._with_browse(lambda s: s.lstat(path))
            return True
        except Exception:
            return False

    def is_dir(self, path: str) -> bool:
        try:
            return statmod.S_ISDIR(self._stat(path).st_mode or 0)
        except Exception:
            return False

    def size(self, path: str) -> int:
        try:
            st = self._stat(path)
        except Exception:
            return 0
        if not statmod.S_ISDIR(st.st_mode or 0):
            return st.st_size or 0
        try:
            rc, out, _ = self._exec(f"du -sk {_q(path)} 2>/dev/null", timeout=120)
            return int(out.split()[0]) * 1024 if rc == 0 and out.strip() else 0
        except Exception:
            return 0

    # -- writing
    def mkdir(self, path: str) -> None:
        try:
            self._with_browse(lambda s: s.mkdir(path))
        except Exception as e:
            raise FsError(f"Could not create folder: {self._err(e, path)}")

    def rename(self, src: str, dst: str) -> None:
        if self.exists(dst):
            raise FsError(f"'{self.basename(dst)}' already exists")
        try:
            self._with_browse(lambda s: s.rename(src, dst))
        except Exception as e:
            raise FsError(f"Rename failed: {self._err(e, src)}")

    def delete(self, path: str) -> None:
        rc, out, err = self._exec(f"rm -rf -- {_q(path)}", timeout=3600)
        if rc != 0:
            if "not recognized" in err or "not found" in err:  # non-POSIX server: recurse over SFTP
                sftp = self._new_sftp()
                try:
                    self._sftp_rmtree(sftp, path)
                finally:
                    sftp.close()
                return
            raise FsError(f"Delete failed: {(err or out).strip().splitlines()[-1] if (err or out).strip() else rc}")

    def _sftp_rmtree(self, sftp, path: str) -> None:
        try:
            st = sftp.lstat(path)
        except Exception as e:
            raise self._err(e, path)
        if statmod.S_ISDIR(st.st_mode or 0):
            for a in sftp.listdir_attr(path):
                self._sftp_rmtree(sftp, posixpath.join(path, a.filename))
            sftp.rmdir(path)
        else:
            sftp.remove(path)

    def copy(self, src: str, dst: str, prog: Progress) -> None:
        prog.text = self.basename(src)
        rc, out, err = self._exec(f"cp -R -p -- {_q(src)} {_q(dst)}")
        if rc != 0:
            msg = (err or out).strip()
            raise FsError(f"Copy failed: {msg.splitlines()[-1] if msg else rc}")
        prog.commit(0)

    def move(self, src: str, dst: str, prog: Progress) -> None:
        prog.text = self.basename(src)
        try:
            self._with_browse(lambda s: s.posix_rename(src, dst))
            return
        except Exception:
            pass
        rc, out, err = self._exec(f"mv -- {_q(src)} {_q(dst)}")
        if rc != 0:
            msg = (err or out).strip()
            raise FsError(f"Move failed: {msg.splitlines()[-1] if msg else rc}")

    # -- transfers
    def download(self, src: str, local_dst: str, prog: Progress) -> None:
        sftp = self._new_sftp()
        try:
            self._get(sftp, src, local_dst, prog)
        except Cancelled:
            _remove_local(local_dst)
            raise
        except (FsError, Cancelled):
            raise
        except Exception as e:
            raise self._err(e, src)
        finally:
            sftp.close()

    def _get(self, sftp, src: str, dst: str, prog: Progress) -> None:
        prog.check()
        st = sftp.stat(src)
        if statmod.S_ISDIR(st.st_mode or 0):
            os.makedirs(dst, exist_ok=True)
            for a in sftp.listdir_attr(src):
                child = posixpath.join(src, a.filename)
                if statmod.S_ISLNK(a.st_mode or 0):
                    try:
                        if statmod.S_ISDIR(sftp.stat(child).st_mode or 0):
                            continue  # don't follow directory links (avoids loops)
                    except Exception:
                        continue  # broken link
                self._get(sftp, child, os.path.join(dst, a.filename), prog)
            return
        prog.text = posixpath.basename(src)

        def cb(done, _total):
            prog.current = done
            prog.check()

        sftp.get(src, dst, callback=cb)
        if st.st_mtime:
            try:
                os.utime(dst, (st.st_atime or st.st_mtime, st.st_mtime))
            except OSError:
                pass
        prog.commit(st.st_size or 0)

    def upload(self, local_src: str, dst: str, prog: Progress) -> None:
        sftp = self._new_sftp()
        try:
            self._put(sftp, local_src, dst, prog)
        except Cancelled:
            try:
                self._sftp_rmtree(sftp, dst)
            except Exception:
                pass
            raise
        except (FsError, Cancelled):
            raise
        except Exception as e:
            raise self._err(e, dst)
        finally:
            sftp.close()

    def _put(self, sftp, src: str, dst: str, prog: Progress) -> None:
        prog.check()
        if os.path.isdir(src):
            try:
                sftp.mkdir(dst)
            except OSError:
                pass  # already exists
            for name in os.listdir(src):
                self._put(sftp, os.path.join(src, name), posixpath.join(dst, name), prog)
            return
        prog.text = os.path.basename(src)

        def cb(done, _total):
            prog.current = done
            prog.check()

        sftp.put(src, dst, callback=cb)
        try:
            st = os.stat(src)
            sftp.utime(dst, (st.st_atime, st.st_mtime))
        except Exception:
            pass
        prog.commit(os.path.getsize(src))

    def close(self) -> None:
        with self._conn_lock:
            for obj in (self._browse, self._client):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass
            self._browse = None
            self._client = None


# --------------------------------------------------------------------------------------
# Cross-backend operations
# --------------------------------------------------------------------------------------


def needs_staging(src_fs, dst_fs) -> bool:
    return src_fs.key != dst_fs.key and src_fs.kind != "local" and dst_fs.kind != "local"


def transfer(src_fs, src: str, dst_fs, dst: str, prog: Progress, move: bool = False) -> None:
    """Copy (or move) ``src`` on ``src_fs`` to the full path ``dst`` on ``dst_fs``. ``dst`` must not exist."""
    prog.check()
    if src_fs.key == dst_fs.key:
        (src_fs.move if move else src_fs.copy)(src, dst, prog)
        return
    if dst_fs.kind == "local":
        src_fs.download(src, dst, prog)
    elif src_fs.kind == "local":
        dst_fs.upload(src, dst, prog)
    else:
        # device <-> server, device <-> device: stage through a temp folder on this PC
        tmp = tempfile.mkdtemp(prefix="adbridge-")
        try:
            staged = os.path.join(tmp, src_fs.basename(src))
            src_fs.download(src, staged, prog)
            dst_fs.upload(staged, dst, prog)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if move:
        src_fs.delete(src)


def fetch_for_open(fs, path: str, prog: Progress) -> str:
    """Make a remote file available locally (in ~/.adbridge/open) and return the local path."""
    if fs.kind == "local":
        return path
    folder = tempfile.mkdtemp(prefix="", dir=_ensure_dir(OPEN_CACHE_DIR))
    local = os.path.join(folder, fs.basename(path))
    fs.download(path, local, prog)
    return local


def _ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def clear_open_cache() -> None:
    shutil.rmtree(OPEN_CACHE_DIR, ignore_errors=True)
