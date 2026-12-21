"""Side effects of a call: files it leaves behind, and things it does elsewhere.

Runs inside a worker process (see runner.py). Each worker has its own folder
and runs every call there, starting from an empty folder:

- the files a call leaves in its folder are recorded (`snapshot_folder`) and
  compared between the versions, like a return value;
- things the call does outside that folder are only watched, through
  Python's audit hooks, and reported as "not checked": connecting to the
  network, opening a database, running another program, and writing,
  deleting or moving files elsewhere. Nothing is faked or blocked, so these
  really happen, once per call, for both versions.
"""

import hashlib
import os
import shutil
import sys
from contextlib import contextmanager

# Larger files are compared by hash only.
PREVIEW_BYTES = 200
# At most this many different "not checked" notes are kept per call.
MAX_NOTES = 20

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC


def reset_folder(folder):
    """Make `folder` an empty directory and the current directory."""
    os.makedirs(folder, exist_ok=True)
    os.chdir(folder)
    for entry in os.scandir(folder):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, onerror=_force_remove)
        else:
            try:
                os.unlink(entry.path)
            except OSError:
                _force_remove(os.unlink, entry.path, None)


def _force_remove(func, path, _exc_info):
    try:
        os.chmod(os.path.dirname(path) or ".", 0o700)
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def snapshot_folder(folder):
    """{relative path: description} for everything in `folder`.

    A file's description is {"size", "digest", "text"}, where text is the
    start of its contents if they are text. Empty directories are listed as
    "name/" with None, so creating one counts as a change too.
    """
    found = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        rel_dir = os.path.relpath(dirpath, folder)
        prefix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/") + "/"
        if not dirnames and not filenames and prefix:
            found[prefix] = None
        for name in filenames:
            found[prefix + name] = _describe_file(os.path.join(dirpath, name))
    return found


def _describe_file(path):
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(65536), b""):
                if size < PREVIEW_BYTES:
                    head += block[: PREVIEW_BYTES - size]
                digest.update(block)
                size += len(block)
    except OSError as exc:
        return {"size": None, "digest": f"unreadable: {exc}", "text": None}
    try:
        text = head.decode("utf-8")
        if size > PREVIEW_BYTES:
            text += "..."
    except UnicodeDecodeError:
        text = None
    return {"size": size, "digest": digest.hexdigest(), "text": text}


class Watcher:
    """Notes what a call does outside its folder. Install once per process."""

    def __init__(self, folder):
        self.folder = os.path.realpath(folder)
        self._notes = None
        self._busy = False

    def install(self):
        sys.addaudithook(self._hook)
        if sys.version_info < (3, 10):     # sqlite3.connect has an audit event from 3.10
            self._watch_sqlite()

    @contextmanager
    def recording(self):
        """Collect notes while the block runs; yields the list of notes."""
        self._notes = notes = []
        try:
            yield notes
        finally:
            self._notes = None

    def _note(self, text):
        notes = self._notes
        if notes is not None and text not in notes and len(notes) < MAX_NOTES:
            notes.append(text)

    def _outside(self, path):
        if isinstance(path, int):           # a file descriptor: can't tell
            return False
        path = os.path.abspath(os.fsdecode(path))
        return not (path == self.folder or path.startswith(self.folder + os.sep))

    def _hook(self, event, args):
        if self._notes is None or self._busy:
            return
        self._busy = True
        try:
            self._handle(event, args)
        except Exception:
            pass                            # never let watching break the user's code
        finally:
            self._busy = False

    def _handle(self, event, args):
        if event == "open":
            path, mode, flags = args
            if isinstance(mode, str):
                writing = any(c in mode for c in "wax+")
            else:
                writing = bool((flags or 0) & _WRITE_FLAGS)
            if path is not None and writing and self._outside(path):
                self._note(f"wrote to {os.fsdecode(path)}")
        elif event in ("os.remove", "os.rmdir", "shutil.rmtree"):
            if self._outside(args[0]):
                self._note(f"deleted {os.fsdecode(args[0])}")
        elif event == "os.rename":
            src, dst = args[0], args[1]
            if self._outside(src) or self._outside(dst):
                self._note(f"moved {os.fsdecode(src)} to {os.fsdecode(dst)}")
        elif event == "os.mkdir":
            if self._outside(args[0]):
                self._note(f"created folder {os.fsdecode(args[0])}")
        elif event in ("socket.connect", "socket.sendto"):
            address = args[1]
            if isinstance(address, tuple) and len(address) >= 2:
                address = f"{address[0]}:{address[1]}"
            verb = "connected to" if event == "socket.connect" else "sent data to"
            self._note(f"{verb} {address}")
        elif event == "socket.getaddrinfo":
            self._note(f"looked up {args[0]}")
        elif event == "subprocess.Popen":
            self._note(f"ran a program: {args[1]!r}")
        elif event == "os.system":
            self._note(f"ran a shell command: {args[0]!r}")
        elif event == "sqlite3.connect":
            self._database(args[0])

    def _database(self, database):
        if database != ":memory:":
            self._note(f"opened SQLite database {os.fsdecode(database)}")

    def _watch_sqlite(self):
        try:
            import sqlite3
        except ImportError:
            return
        original, watcher = sqlite3.connect, self

        def connect(database, *args, **kwargs):
            if watcher._notes is not None:
                watcher._database(database)
            return original(database, *args, **kwargs)

        sqlite3.connect = sqlite3.dbapi2.connect = connect
