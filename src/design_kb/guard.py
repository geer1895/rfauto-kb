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

import os
import sys
from typing import Any

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_WRITE_MODES = frozenset("wax+")
# Events whose first argument is the thing being changed.
_PATH_EVENTS = (
    "os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.utime",
    "os.truncate", "shutil.rmtree", "shutil.unpack_archive", "tempfile.mkstemp",
)
# Events that name a destination in a later argument.
_DEST_EVENTS = {"os.rename": (0, 1), "os.link": (0, 1), "shutil.move": (0, 1),
                "shutil.copyfile": (0, 1), "shutil.copytree": (0, 1)}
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
        raise PermissionError(
            f"write guard: refusing {what} on {target}: it is inside a folder that is "
            "only being read"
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
            if self.protects(args[0]):
                self._refuse(event, args[0])
        elif event in _DEST_EVENTS:
            for index in _DEST_EVENTS[event]:
                if self.protects(args[index]):
                    self._refuse(event, args[index])
        elif event == _SYMLINK_EVENT:
            if self.protects(args[1]):
                self._refuse(event, args[1])


def _norm(path: Any) -> str | None:
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not isinstance(path, str) or not path:
        return None  # a file descriptor or something exotic
    return os.path.normcase(os.path.abspath(path))


def install(protected: list[str], allowed: list[str] = ()) -> WriteGuard:
    """Protect every folder in ``protected``; ``allowed`` are exceptions inside them."""
    return WriteGuard(list(protected), list(allowed))
