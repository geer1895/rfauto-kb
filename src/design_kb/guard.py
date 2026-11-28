"""A write guard: makes this process unable to modify the trees it only reads.

Source folders are only ever read. On its own that is a property of the code,
verified by comparing snapshots before and after. The guard turns it into a
property of the process: once installed, any attempt to open a protected file
for writing, or to create, rename, remove or retouch anything under a protected
folder, raises ``PermissionError`` before the operating system is asked.

It rides on Python's audit hooks, so it also covers libraries the pipeline
calls into. It cannot be removed once installed; that is the point.

Why not just compare timestamps afterwards: a source tree may be in use by its
own tools while it is being read. A test run or a UI server in the source tree
changes files all the time, and a timestamp comparison cannot tell those writes
from an accident.
"""

from __future__ import annotations

import errno
import os
import sys
from typing import Any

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


class WriteGuard:
    """The live guard. Keeps a short record of what it stopped, for the log."""

    def __init__(self, protected: list[str], allowed: list[str]) -> None:
        self.protected = [_norm(path) for path in protected]
        self.allowed = [_norm(path) for path in allowed]
        self.blocked: list[str] = []
        sys.addaudithook(self._hook)

    def protects(self, path: Any) -> bool:
        norm = _norm(path)
        if norm is None:
            return False
        if any(norm == ok or norm.startswith(ok + os.sep) for ok in self.allowed):
            return False
        return any(
            norm == root or norm.startswith(root + os.sep) for root in self.protected
        )

    def _refuse(self, what: str, path: Any) -> None:
        target = path if isinstance(path, str) else repr(path)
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
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not isinstance(path, str) or not path:
        return None  # a file descriptor or something exotic
    return os.path.normcase(os.path.abspath(path))


def install(protected: list[str], allowed: list[str] = ()) -> WriteGuard:
    """Protect every folder in ``protected``; ``allowed`` are exceptions inside them."""
    return WriteGuard(list(protected), list(allowed))
