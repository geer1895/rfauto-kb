"""Write guard for a process that must not modify a tree: auto-loaded via PYTHONPATH.

Put this file's folder on PYTHONPATH of a Python process and set
``DKB_GUARD_PATHS`` to a list of folders separated by ``os.pathsep``. From the
first statement on, that process cannot create, write, rename, remove or
retouch anything inside those folders, however it got there. Set
``DKB_GUARD_ALLOW`` the same way for exceptions inside them (a cache folder,
say), and ``DKB_GUARD_LOG`` to a file to record what was stopped.

It is used to run another project's command-line tool from its own environment
without any risk of leaving files behind in its tree: bytecode caches, run
folders, lock files. Those all go where the working directory is, or nowhere.

This file is deliberately standalone: it must not import anything that is not
already being loaded, because it runs before the application starts.
"""

import os
import sys

_PROTECTED = []
_ALLOWED = []
_LOG = os.environ.get("DKB_GUARD_LOG") or None
_STOPPED = []


def _split(name):
    return [item for item in os.environ.get(name, "").split(os.pathsep) if item]


def _norm(path):
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not isinstance(path, str) or not path:
        return None
    return os.path.normcase(os.path.abspath(path))


def _protects(path):
    norm = _norm(path)
    if norm is None:
        return False
    if any(norm == ok or norm.startswith(ok + os.sep) for ok in _ALLOWED):
        return False
    return any(norm == root or norm.startswith(root + os.sep) for root in _PROTECTED)


def _refuse(what, path):
    shown = path if isinstance(path, str) else repr(path)
    _STOPPED.append(f"{what} {shown}")
    if _LOG:
        try:
            with open(_LOG, "a", encoding="utf-8") as handle:
                handle.write(f"{os.getpid()} {what} {shown}\n")
        except OSError:
            pass
    raise PermissionError(
        f"write guard: refusing {what} on {shown}: that folder is only being read"
    )


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = (
    "os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.utime",
    "os.truncate", "shutil.rmtree", "shutil.unpack_archive", "tempfile.mkstemp",
)
_DEST_EVENTS = {
    "os.rename": (0, 1), "os.link": (0, 1), "shutil.move": (0, 1),
    "shutil.copyfile": (0, 1), "shutil.copytree": (0, 1),
}


def _hook(event, args):
    if event == "open":
        path, mode, flags = args
        writing = (
            isinstance(mode, str) and any(letter in "wax+" for letter in mode)
        ) or (isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
        if writing and _protects(path):
            _refuse("write open", path)
    elif event in _PATH_EVENTS:
        if _protects(args[0]):
            _refuse(event, args[0])
    elif event in _DEST_EVENTS:
        for index in _DEST_EVENTS[event]:
            if _protects(args[index]):
                _refuse(event, args[index])
    elif event == "os.symlink":
        if _protects(args[1]):
            _refuse(event, args[1])


def install():
    global _PROTECTED, _ALLOWED
    _PROTECTED = [_norm(item) for item in _split("DKB_GUARD_PATHS") if item]
    _ALLOWED = [_norm(item) for item in _split("DKB_GUARD_ALLOW") if item]
    if _PROTECTED:
        sys.addaudithook(_hook)
        sys.dont_write_bytecode = True  # the commonest accidental write


install()
