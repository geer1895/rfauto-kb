"""A write guard: makes this process unable to modify the trees it only reads.

Source folders are only ever read. On its own that is a property of the code,
verified by comparing snapshots before and after. The guard turns it into a
property of the process: once installed, any attempt to open a protected file
for writing, or to create, rename, remove or retouch anything under a protected
folder, raises ``PermissionError`` before the operating system is asked.

It rides on a single process-wide Python audit hook, so repeated calls to
:func:`install` merge their protected and allowed folders instead of piling up
duplicate hooks. It cannot be removed once installed; that is the point.

Why not just compare timestamps afterwards: a source tree may be in use by its
own tools while it is being read. A test run or a UI server in the source tree
changes files all the time, and a timestamp comparison cannot tell those writes
from an accident.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
from typing import Any

from .nda import _GLOBALROOT_RE, _strip_win_extended_prefix

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_WRITE_MODES = frozenset("wax+")
# Events naming the thing being changed: (path argument, dir_fd argument).
# POSIX os functions take a dir_fd, and shutil.rmtree walks with one: the path
# is then relative to that descriptor, not to the working directory, so it must
# be resolved against the descriptor before it is matched (P-097).
_PATH_EVENTS = {
    "os.remove": ((0, 1),),
    "os.rmdir": ((0, 1),),
    "os.mkdir": ((0, 2),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.utime": ((0, 3),),
    "os.truncate": ((0, None),),
    "shutil.rmtree": ((0, 1),),
    "shutil.unpack_archive": ((0, None), (1, None)),
    "tempfile.mkstemp": ((0, None),),
}
# Events that name a destination in a later argument.
_DEST_EVENTS = {
    "os.rename": ((0, 2), (1, 3)),
    "os.link": ((0, 2), (1, 3)),
    "shutil.move": ((0, None), (1, None)),
    "shutil.copyfile": ((0, None), (1, None)),
    "shutil.copytree": ((0, None), (1, None)),
}
_SYMLINK_EVENT = "os.symlink"  # (target, link, dir_fd): the link is what gets created

_LOCK = threading.Lock()
_ACTIVE_GUARD: WriteGuard | None = None


class WriteGuard:
    """The live guard. Keeps a short record of what it stopped, for the log."""

    def __init__(self, protected: list[str], allowed: list[str]) -> None:
        self._lock = threading.Lock()
        self._protected_set: set[str] = set()
        self._allowed_set: set[str] = set()
        self.protected: list[str] = []
        self.allowed: list[str] = []
        self.blocked: list[str] = []
        self.update(protected, allowed)
        sys.addaudithook(self._hook)

    def update(self, protected: list[str], allowed: list[str]) -> None:
        """Merge additional protected and allowed paths into this guard."""
        with self._lock:
            for path in protected:
                norm = _norm(path)
                if norm is not None and norm not in self._protected_set:
                    self._protected_set.add(norm)
                    self.protected.append(norm)
            for path in allowed:
                norm = _norm(path)
                if norm is not None and norm not in self._allowed_set:
                    self._allowed_set.add(norm)
                    self.allowed.append(norm)

    def protects(self, path: Any) -> bool:
        norm = _norm(path)
        if norm is None:
            return False
        with self._lock:
            allowed = tuple(self.allowed)
            protected = tuple(self.protected)
        if any(_is_under(norm, ok) for ok in allowed):
            return False
        return any(_is_under(norm, root) for root in protected)

    def _refuse(self, what: str, path: Any) -> None:
        target = path if isinstance(path, str) else repr(path)
        with self._lock:
            self.blocked.append(f"{what} {target}")
        # errno-style arguments keep the message readable even where a caller
        # (shutil.rmtree on Linux) overwrites ``filename`` before re-raising.
        raise PermissionError(
            errno.EPERM,
            f"write guard: refusing {what} on {target}: it is inside a folder that is "
            "only being read",
            target,
        )

    def _hook(self, event: str, args: tuple) -> None:
        if event == "open":
            path, mode, flags = args
            writing = (
                (isinstance(mode, str) and any(letter in _WRITE_MODES for letter in mode))
                or (isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
            )
            if writing and self.protects(path):
                self._refuse("write open", path)
        elif event in _PATH_EVENTS:
            for index, fd_index in _PATH_EVENTS[event]:
                target = _resolve_fd(_arg(args, index), _arg(args, fd_index))
                if self.protects(target):
                    self._refuse(event, target)
        elif event in _DEST_EVENTS:
            for index, fd_index in _DEST_EVENTS[event]:
                target = _resolve_fd(_arg(args, index), _arg(args, fd_index))
                if self.protects(target):
                    self._refuse(event, target)
        elif event == _SYMLINK_EVENT:
            target = _resolve_fd(_arg(args, 1), _arg(args, 2))
            if self.protects(target):
                self._refuse(event, target)


def _arg(args: tuple, index: int | None) -> Any:
    if index is None or index >= len(args):
        return None
    return args[index]


def _resolve_fd(path: Any, dir_fd: Any) -> Any:
    """Resolve a path that POSIX names relative to a directory descriptor."""
    if dir_fd is None or not isinstance(path, (str, bytes)):
        return path
    name = os.fsdecode(path)
    if os.path.isabs(name):
        return name
    try:
        fd = int(dir_fd)
    except (TypeError, ValueError):
        return path
    for link in (f"/proc/self/fd/{fd}", f"/dev/fd/{fd}"):
        try:
            base = os.readlink(link)
        except OSError:
            continue
        if base.endswith(" (deleted)"):
            base = base[: -len(" (deleted)")]
        return os.path.join(base, name)
    return path  # no descriptor filesystem here: the relative name is all we have


def _norm(path: Any) -> str | None:
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not isinstance(path, str) or not path:
        return None  # a file descriptor or something exotic
    if _GLOBALROOT_RE.match(path):
        return "__GLOBALROOT_BLOCKED__"
    stripped = _strip_win_extended_prefix(path)
    resolved = os.path.realpath(stripped)
    if _GLOBALROOT_RE.match(resolved):
        return "__GLOBALROOT_BLOCKED__"
    resolved = _strip_win_extended_prefix(resolved)
    return os.path.normcase(os.path.normpath(resolved))


def _is_under(norm: str, root: str) -> bool:
    """True when ``norm`` is ``root`` itself or inside ``root`` (handles drive/POSIX roots)."""
    if norm == "__GLOBALROOT_BLOCKED__":
        return True
    if norm == root:
        return True
    try:
        return os.path.commonpath([norm, root]) == root
    except ValueError:
        return False  # different drives on Windows


def install(protected: list[str], allowed: list[str] = ()) -> WriteGuard:
    """Protect every folder in ``protected``; ``allowed`` are exceptions inside them.

    Installs a single process-wide audit hook on first call; subsequent calls
    merge their paths into the active guard and start a fresh ``blocked`` list.
    """
    global _ACTIVE_GUARD
    with _LOCK:
        if _ACTIVE_GUARD is None:
            _ACTIVE_GUARD = WriteGuard(list(protected), list(allowed))
        else:
            _ACTIVE_GUARD.update(list(protected), list(allowed))
            with _ACTIVE_GUARD._lock:
                _ACTIVE_GUARD.blocked = []
        return _ACTIVE_GUARD
