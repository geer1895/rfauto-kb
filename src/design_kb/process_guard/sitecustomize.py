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

import errno
import os
import re
import socket
import sys

_PROTECTED = []
_ALLOWED = []
_LOG = os.environ.get("DKB_GUARD_LOG") or None
_STOPPED = []
_HOOK_INSTALLED = False
_IN_LOG = False
_UNC_ADMIN_SHARE_RE = re.compile(
    r"^[\\/]{2}([^\\/]+)[\\/]+([A-Za-z])\$(?:[\\/]+(.*))?$",
    re.IGNORECASE,
)
_GLOBALROOT_RE = re.compile(r"^[\\/]{2}[?.][\\/]+globalroot(?:[\\/]|$)", re.IGNORECASE)


_LOCAL_HOSTS = None


def _local_hostnames():
    global _LOCAL_HOSTS
    if _LOCAL_HOSTS is not None:
        return _LOCAL_HOSTS
    names = {"localhost", "127.0.0.1", "::1", "[::1]"}
    comp = os.environ.get("COMPUTERNAME", "").strip().lower()
    if comp:
        names.add(comp)
    try:
        host = socket.gethostname().strip().lower()
        if host:
            names.add(host)
            names.add(host.split(".", 1)[0])
    except OSError:
        pass
    _LOCAL_HOSTS = names
    return names


def _strip_win_prefix(text):
    if not text.startswith(("\\\\", "//")):
        return text
    cur = text
    hosts = None
    for _ in range(4):
        if not cur.startswith(("\\\\", "//")):
            break
        if _GLOBALROOT_RE.match(cur):
            return cur
        low = cur.lower()
        if low.startswith(("\\\\?\\unc\\", "//?/unc/", "\\\\.\\unc\\", "//./unc/")):
            cur = "\\\\" + cur[8:].replace("/", "\\")
            continue
        if cur.startswith(("\\\\?\\", "//?/", "\\\\.\\", "//./")):
            cur = cur[4:]
            continue
        m = _UNC_ADMIN_SHARE_RE.match(cur)
        if m:
            if hosts is None:
                hosts = _local_hostnames()
            if m.group(1).strip().lower() in hosts:
                drive = m.group(2).upper() + ":"
                tail = (m.group(3) or "").replace("/", "\\")
                cur = f"{drive}\\{tail}" if tail else f"{drive}\\"
                continue
        break
    return cur


def _split(name):
    return [item for item in os.environ.get(name, "").split(os.pathsep) if item]


def _norm(path):
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not isinstance(path, str) or not path:
        return None
    if _GLOBALROOT_RE.match(path):
        return "__GLOBALROOT_BLOCKED__"
    stripped = _strip_win_prefix(path)
    resolved = os.path.realpath(stripped)
    if _GLOBALROOT_RE.match(resolved):
        return "__GLOBALROOT_BLOCKED__"
    resolved = _strip_win_prefix(resolved)
    return os.path.normcase(os.path.normpath(resolved))


def _is_under(norm, root):
    if norm == "__GLOBALROOT_BLOCKED__":
        return True
    if norm == root:
        return True
    try:
        return os.path.commonpath([norm, root]) == root
    except ValueError:
        return False


def _protects(path):
    norm = _norm(path)
    if norm is None:
        return False
    if any(_is_under(norm, ok) for ok in _ALLOWED):
        return False
    return any(_is_under(norm, root) for root in _PROTECTED)


def _arg(args, index):
    if index is None or index >= len(args):
        return None
    return args[index]


def _resolve_fd(path, dir_fd):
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
    return path


def _refuse(what, path):
    global _IN_LOG
    shown = path if isinstance(path, str) else repr(path)
    _STOPPED.append(f"{what} {shown}")
    if _LOG and not _IN_LOG and not _protects(_LOG):
        _IN_LOG = True
        try:
            with open(_LOG, "a", encoding="utf-8") as handle:
                handle.write(f"{os.getpid()} {what} {shown}\n")
        except (OSError, PermissionError):
            pass
        finally:
            _IN_LOG = False
    raise PermissionError(
        errno.EPERM,
        f"write guard: refusing {what} on {shown}: that folder is only being read",
        shown,
    )


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_WRITE_MODES = frozenset("wax+")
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
_DEST_EVENTS = {
    "os.rename": ((0, 2), (1, 3)),
    "os.link": ((0, 2), (1, 3)),
    "shutil.move": ((0, None), (1, None)),
    "shutil.copyfile": ((0, None), (1, None)),
    "shutil.copytree": ((0, None), (1, None)),
}
_SYMLINK_EVENT = "os.symlink"


def _hook(event, args):
    if event == "open":
        path, mode, flags = args
        writing = (
            isinstance(mode, str) and any(letter in _WRITE_MODES for letter in mode)
        ) or (isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
        if writing and _protects(path):
            _refuse("write open", path)
    elif event in _PATH_EVENTS:
        for index, fd_index in _PATH_EVENTS[event]:
            target = _resolve_fd(_arg(args, index), _arg(args, fd_index))
            if _protects(target):
                _refuse(event, target)
    elif event in _DEST_EVENTS:
        for index, fd_index in _DEST_EVENTS[event]:
            target = _resolve_fd(_arg(args, index), _arg(args, fd_index))
            if _protects(target):
                _refuse(event, target)
    elif event == _SYMLINK_EVENT:
        target = _resolve_fd(_arg(args, 1), _arg(args, 2))
        if _protects(target):
            _refuse(event, target)


def install():
    global _PROTECTED, _ALLOWED, _HOOK_INSTALLED
    _PROTECTED = [norm for item in _split("DKB_GUARD_PATHS") if (norm := _norm(item)) is not None]
    _ALLOWED = [norm for item in _split("DKB_GUARD_ALLOW") if (norm := _norm(item)) is not None]
    if _PROTECTED:
        if not _HOOK_INSTALLED:
            sys.addaudithook(_hook)
            _HOOK_INSTALLED = True
        sys.dont_write_bytecode = True  # the commonest accidental write


install()
