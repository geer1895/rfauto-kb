from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from design_kb.process_guard import guarded_command

# Runs in a child process. TARGET is the protected folder, SAFE is where it may write.
ATTEMPTS = """
import os, shutil, sys
target, safe = sys.argv[1], sys.argv[2]
out = []
def attempt(label, action):
    try:
        handle = action()
        if hasattr(handle, "close"):
            handle.close()
        out.append(label + "=done")
    except PermissionError:
        out.append(label + "=refused")
    except OSError:
        out.append(label + "=error")
attempt("create", lambda: open(target + "/new.txt", "w"))
attempt("overwrite", lambda: open(target + "/marker.txt", "w"))
attempt("append", lambda: open(target + "/marker.txt", "a"))
attempt("remove", lambda: os.remove(target + "/marker.txt"))
attempt("mkdir", lambda: os.mkdir(target + "/sub"))
attempt("rename-in", lambda: os.replace(safe + "/incoming.txt", target + "/moved.txt"))
attempt("rename-out", lambda: os.replace(target + "/marker.txt", safe + "/gone.txt"))
attempt("rename-folder", lambda: os.rename(target, safe + "/gone"))
attempt("copy-in", lambda: shutil.copyfile(safe + "/incoming.txt", target + "/copied.txt"))
attempt("tree-in", lambda: shutil.copytree(safe, target + "/tree"))
attempt("bytecode", lambda: __import__("py_compile").compile(
    safe + "/module.py", cfile=target + "/module.pyc", doraise=True))
attempt("outside", lambda: open(safe + "/fine.txt", "w"))
print(" ".join(out), "no_bytecode=" + str(sys.dont_write_bytecode))
"""
NAMES = ["create", "overwrite", "append", "remove", "mkdir", "rename-in", "rename-out", "rename-folder", "copy-in",
         "tree-in", "bytecode", "outside"]


def run_child(protected: list[str], tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    target = tmp_path / "protected"
    target.mkdir()
    (target / "marker.txt").write_text("keep")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "incoming.txt").write_text("in")
    (scratch / "module.py").write_text("x = 1\n")
    log = tmp_path / "guard.log"
    command, extra = guarded_command([sys.executable, "-c", ATTEMPTS, str(target), str(scratch)], protected, log=str(log))
    assert command[1] == "-B" and extra["PYTHONDONTWRITEBYTECODE"] == "1"
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.update(extra)
    return subprocess.run(command, cwd=scratch, env=env, capture_output=True, text=True), target, scratch


def test_a_guarded_process_cannot_change_a_protected_folder(tmp_path: Path) -> None:
    proc, target, scratch = run_child([str(tmp_path / "protected")], tmp_path)
    assert proc.returncode == 0, proc.stderr
    words = proc.stdout.split()
    # Every way of changing the folder is stopped; writing elsewhere is not.
    assert words == [f"{name}=refused" for name in NAMES[:-1]] + ["outside=done", "no_bytecode=True"]
    assert [path.name for path in target.iterdir()] == ["marker.txt"]
    assert (target / "marker.txt").read_text(encoding="utf-8") == "keep"
    assert sorted(path.name for path in scratch.iterdir()) == ["fine.txt", "incoming.txt", "module.py"]
    lines = (tmp_path / "guard.log").read_text(encoding="utf-8").splitlines()
    # The launcher of a virtual environment and the interpreter behind it both load the guard.
    assert len(lines) >= len(NAMES) - 1
    assert all(line.split(maxsplit=1)[0].isdigit() for line in lines)


def test_without_a_protected_folder_nothing_is_stopped(tmp_path: Path) -> None:
    proc, target, scratch = run_child([], tmp_path)
    assert proc.returncode == 0, proc.stderr
    words = proc.stdout.split()
    # Nothing is stopped and nothing is logged. Only the plain file operations are checked one by
    # one: moving a folder that was just written to can be refused by the system itself for a moment.
    assert words[:5] == [f"{name}=done" for name in NAMES[:5]]
    assert "outside=done" in words and words[-1] == "no_bytecode=True"
    assert not (tmp_path / "guard.log").exists()


def test_a_folder_inside_can_be_excepted(tmp_path: Path) -> None:
    protected = tmp_path / "protected"
    (protected / "cache").mkdir(parents=True)
    log = tmp_path / "guard.log"
    code = (
        "import sys\n"
        "ok = []\n"
        "for path in sys.argv[1:]:\n"
        "    try:\n"
        "        open(path, 'w').close(); ok.append('wrote')\n"
        "    except PermissionError:\n"
        "        ok.append('refused')\n"
        "print(' '.join(ok))\n"
    )
    command, extra = guarded_command(
        [sys.executable, "-c", code, str(protected / "cache" / "hit.bin"), str(protected / "elsewhere.bin")],
        [str(protected)], allowed=[str(protected / "cache")], log=str(log),
    )
    proc = subprocess.run(command, env={**os.environ, **extra}, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["wrote", "refused"]
    assert (protected / "cache" / "hit.bin").is_file() and not (protected / "elsewhere.bin").exists()


def test_guarded_command_preserves_existing_pythonpath(tmp_path: Path, monkeypatch) -> None:
    existing = os.pathsep.join([str(tmp_path / "mod1"), str(tmp_path / "mod2")])
    monkeypatch.setenv("PYTHONPATH", existing)
    _cmd, extra = guarded_command(["python", "-c", "pass"], [str(tmp_path)])
    parts = extra["PYTHONPATH"].split(os.pathsep)
    assert parts[0].endswith("process_guard")
    assert str(tmp_path / "mod1") in parts and str(tmp_path / "mod2") in parts


def test_child_guard_raises_eperm_and_blocks_symlinks(tmp_path: Path) -> None:
    import errno

    protected = tmp_path / "protected_eperm"
    protected.mkdir()
    (protected / "keep.txt").write_text("keep", encoding="utf-8")
    alias = tmp_path / "alias_eperm"
    has_symlink = True
    try:
        os.symlink(protected, alias, target_is_directory=True)
    except OSError:
        has_symlink = False

    code = (
        "import errno, sys\n"
        "target, has_link = sys.argv[1], sys.argv[2] == '1'\n"
        "out = []\n"
        "try:\n"
        "    open(target + '/new.txt', 'w')\n"
        "except PermissionError as exc:\n"
        "    out.append(f'errno={exc.errno == errno.EPERM}')\n"
        "if has_link:\n"
        "    try:\n"
        "        open(sys.argv[3] + '/via_link.txt', 'w')\n"
        "    except PermissionError as exc:\n"
        "        out.append(f'symlink={exc.errno == errno.EPERM}')\n"
        "print(' '.join(out))\n"
    )
    command, extra = guarded_command(
        [sys.executable, "-c", code, str(protected), "1" if has_symlink else "0", str(alias)],
        [str(protected)],
    )
    proc = subprocess.run(command, env={**os.environ, **extra}, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "errno=True" in proc.stdout
    if has_symlink:
        assert "symlink=True" in proc.stdout
    assert errno.EPERM > 0
