from __future__ import annotations

import json
from pathlib import Path

import pytest

from design_kb.connectors import scripts
from design_kb.contracts import ExtractContext, FileRecord, Level

MODULE = '''"""Matching helpers for the divider.

A longer story follows.
"""
__version__ = "1.2.3"
import os
import numpy as np
from .math import db

try:
    import h5py
except ImportError:
    h5py = None


def db(value):
    return value


async def sweep(points, /, start=1.0, *args, **kwargs):
    """Sweep the band."""
    yield points


@app.route("/x")
@functools.lru_cache(maxsize=None)
def cached(x):
    return x


class Network(Base):
    """A lumped network."""

    def z(self, f):
        return f

    @property
    def order(self):
        return 1


if __name__ == "__main__":
    db(1)
'''

BROKEN = "def broken(:\n    pass\n\n\nclass Ok:\n    def method(self):\n        return 1\n"

MATLAB = """function [loss, grad] = matching_cost(theta, X, y)
%MATCHING_COST Cost of a matching network over the band.
%   [LOSS, GRAD] = MATCHING_COST(THETA, X, Y) returns both.

addpath('lib/util');
y = data' % load old.mat
% function old_version(x)
load('data/measured.mat');
run('scripts/setup.m');
load results.mat
save -v7.3 out.mat theta loss

function value = penalty(theta)
    value = 0;
end

classdef Matcher < handle & matlab.mixin.Copyable
end
"""

# extension: the script, the definitions it should yield as (name, what it defines, line), the file lines
SCRIPTS = {
    "vbs": ('''\' Export the layout
Function ComputeValue(a, b)
    ' Function NotReal(x)
End Function
Private Sub DoIt()
    Open "data/board.csv" For Input As #1
End Sub
Class Helper
End Class
''', [("ComputeValue", "function", 2), ("DoIt", "sub", 5), ("Helper", "class", 8)], 1),
    "ael": ('''// AEL utilities
defun(helloWorld() {
    printf("Hello");
});
defstruct Point(x, y);
// defun(oldOne())
load("common.ael")
''', [("helloWorld", "defun", 2), ("Point", "defstruct", 5)], 1),
    "il": ('''; SKILL helpers
procedure( myFunc( x y ) ...)
defun( otherFunc( a ) ...)
''', [("myFunc", "procedure", 2), ("otherFunc", "defun", 3)], 0),
    "tcl": ('''proc build {args} {
    source lib/common.tcl
}
oo::class create Widget {
}
''', [("build", "function", 1), ("Widget", "class", 4)], 1),
    "js": ('''// helpers
export function design(a, b) { return a + b; }
const add = (a, b) => a + b;
class Widget extends Base {}
// function commented(x)
import fs from "fs"
''', [("design", "function", 2), ("add", "arrow_function", 3), ("Widget", "class", 4)], 1),
    "ps1": ('''# build
function Get-Thing {
    Get-Content $Path
}
class Runner {}
''', [("Get-Thing", "function", 2), ("Runner", "class", 5)], 1),
    "sh": ('''build() {
    make all
}
function deploy {
    . lib.sh
}
''', [("build", "function", 1), ("deploy", "function", 4)], 1),
    "bat": ('''@echo off
rem build
call build.bat
:main
:: note
call :helper
:helper
exit /b
''', [("main", "label", 4), ("helper", "label", 7)], 2),
}


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> list:
    return list(connector.extract(context(path, home, **settings)))


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def line_of(text: str, needle: str) -> int:
    """The line a piece of a fixture sits on, so that a fixture can be edited without recounting."""
    return text.count("\n", 0, text.index(needle)) + 1


def test_a_python_module_is_parsed_for_what_it_defines_and_what_it_imports(tmp_path: Path) -> None:
    source = write(tmp_path / "matching.py", MODULE)
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)

    assert script.kind == "script" and script.title == "matching.py" and script.tags == ["script", "py"]
    assert script.level == Level.PARSED and script.method == "deterministic"
    assert script.fields["doc"] == "Matching helpers for the divider." and script.fields["version"] == "1.2.3"
    assert (script.fields["n_functions"], script.fields["n_async"], script.fields["n_classes"]) == (3, 1, 1)
    assert script.fields["functions"] == ["db", "sweep", "cached"] and script.fields["classes"] == ["Network"]
    assert script.fields["imports"] == [".math", "h5py", "numpy", "os"]  # the one under try is imported too
    assert script.fields["decorators"] == ["app.route", "functools.lru_cache", "property"]
    assert script.fields["main_guard"] is True and "parsed" not in script.fields
    assert "Matching helpers for the divider." in script.text and "order" in script.text  # a method is searchable

    assert [item.locator for item in definitions] == [
        f"def:{name}@{line_of(MODULE, needle)}"
        for name, needle in (("db", "def db("), ("sweep", "async def sweep("), ("cached", "def cached("),
                             ("Network", "class Network("))
    ]
    by_name = {item.fields["name"]: item for item in definitions}
    assert by_name["sweep"].parent == "root" and by_name["sweep"].tags == ["definition", "function", "py"]
    assert by_name["sweep"].fields == {
        "name": "sweep", "definition": "function", "line": line_of(MODULE, "async def sweep("),
        "end_line": line_of(MODULE, "yield points"), "args": ["points", "/", "start", "*args", "**kwargs"],
        "async": True, "doc": "Sweep the band.",
    }
    assert "Sweep the band." in by_name["sweep"].text and "sweep(points, /" in by_name["sweep"].text
    assert by_name["cached"].fields["decorators"] == ["app.route", "functools.lru_cache"]
    assert by_name["Network"].fields == {
        "name": "Network", "definition": "class", "line": line_of(MODULE, "class Network("),
        "end_line": line_of(MODULE, "return 1"), "bases": ["Base"], "methods": ["z", "order"],
        "doc": "A lumped network.",
    }
    assert [p.name for p in tmp_path.iterdir()] == ["matching.py"]  # nothing was written next to the source


def test_a_python_file_that_does_not_parse_still_lists_its_names(tmp_path: Path) -> None:
    source = write(tmp_path / "broken.py", BROKEN)
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)

    assert "does not parse: SyntaxError" in script.fields["note"] and script.fields["parsed"] is False
    assert "does-not-parse" in script.tags and script.kind == "script"
    # Nothing is known here but the lines: methods are listed like the rest, and each says how it was found.
    assert [(item.fields["name"], item.fields["definition"], item.fields["line"]) for item in definitions] == [
        ("broken", "function", 1), ("Ok", "class", 5), ("method", "function", 6),
    ]
    assert all(item.fields["found_by"] == "line scan" for item in definitions)
    assert script.fields["definitions"] == ["broken", "Ok", "method"] and "method" in script.text

    empty = tmp_path / "empty.py"
    empty.write_text("", encoding="utf-8")
    assert read(scripts.ScriptConnector(), empty, tmp_path) == []  # nothing to index


def test_a_notebook_is_read_cell_by_cell(tmp_path: Path) -> None:
    source = tmp_path / "divider.ipynb"
    source.write_text(json.dumps({
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": ["# Wilkinson divider\n", "## Arm length\n"]},
            {"cell_type": "code", "execution_count": 1, "metadata": {},
             "outputs": [{"output_type": "stream", "name": "stdout", "text": ["ran\n"]}],
             "source": ["import numpy as np\n", "%timeit db(1)\n", "files = !ls\n"]},
            {"cell_type": "code", "execution_count": 2, "metadata": {},
             "outputs": [{"output_type": "error", "ename": "ZeroDivisionError", "traceback": ["TRACEBACK-TEXT"]}],
             "source": ["def arm_length(f0, k=1.0):\n", "    '''Arm length in mm.'''\n", "    return 1 / 0\n",
                        "arm_length(1)\n"]},
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
             "source": "class Divider:\n    def s21(self):\n        return 1\n"},  # kept as one string, not as lines
        ],
        "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"},
                     "language_info": {"name": "python"}},
        "nbformat": 4, "nbformat_minor": 5,
    }), encoding="utf-8")
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)

    assert script.kind == "notebook" and script.tags == ["notebook", "ipynb"] and script.level == Level.PARSED
    assert (script.fields["nbformat"], script.fields["kernel"], script.fields["language"]) == ("4.5", "python3", "python")
    assert script.fields["cells"] == {"markdown": 1, "code": 3} and script.fields["n_cells"] == 4
    assert script.fields["outline"] == ["Wilkinson divider", "Arm length"] and "Arm length" in script.text
    assert (script.fields["magics"], script.fields["shell_commands"], script.fields["error_outputs"]) == (1, 1, 1)
    assert "TRACEBACK-TEXT" not in json.dumps(script.fields, ensure_ascii=False)  # an error is counted, not kept
    assert [item.locator for item in definitions] == ["cell:3:arm_length@1", "cell:4:Divider@1"]
    assert definitions[0].fields["cell"] == 3 and definitions[0].fields["doc"] == "Arm length in mm."
    assert definitions[1].fields["methods"] == ["s21"] and definitions[1].tags == ["definition", "class", "ipynb"]

    broken = tmp_path / "broken.ipynb"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Notebook file could not be read"):
        read(scripts.ScriptConnector(), broken, tmp_path)


def test_a_matlab_file_lists_its_functions_its_help_and_the_files_it_names(tmp_path: Path) -> None:
    source = write(tmp_path / "matching.m", MATLAB)
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)

    assert script.kind == "script" and script.tags == ["script", "m"]
    assert (script.fields["n_functions"], script.fields["primary_function"]) == (2, "matching_cost")
    assert script.fields["help"] == (
        "MATCHING_COST Cost of a matching network over the band.\n"
        "[LOSS, GRAD] = MATCHING_COST(THETA, X, Y) returns both."
    )
    assert "Cost of a matching network" in script.text
    # Targets are kept as they are written; what was only a comment is not a function or a target.
    assert script.fields["references"] == {
        "addpath": ["lib/util"], "load": ["data/measured.mat", "results.mat"],
        "run": ["scripts/setup.m"], "save": ["out.mat"],
    }
    assert "old.mat" not in json.dumps(script.fields) and "old_version" not in script.fields["functions"]
    assert [(item.fields["name"], item.fields["line"]) for item in definitions] == [
        ("matching_cost", 1), ("penalty", 13), ("Matcher", 17),
    ]
    assert definitions[0].fields["args"] == ["theta", "X", "y"]
    assert definitions[0].fields["outputs"] == ["loss", "grad"] and definitions[0].text.startswith("function [loss")
    assert definitions[2].fields["definition"] == "class"
    assert definitions[2].fields["bases"] == ["handle", "matlab.mixin.Copyable"]


@pytest.mark.parametrize("ext", list(SCRIPTS))
def test_the_lighter_languages_are_read_by_what_a_line_says(tmp_path: Path, ext: str) -> None:
    text, expected, file_lines = SCRIPTS[ext]
    source = write(tmp_path / f"script.{ext}", text)
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)

    assert script.kind == "script" and script.tags == ["script", ext] and script.level == Level.PARSED
    assert script.fields["n_lines"] == text.count("\n") and script.fields["n_definitions"] == len(expected)
    assert [(item.fields["name"], item.fields["definition"], item.fields["line"]) for item in definitions] == expected
    assert [item.locator for item in definitions] == [f"def:{name}@{line}" for name, _kind, line in expected]
    # Only the names are indexed: a file the script opens is counted, never kept or followed.
    assert script.text == "\n".join([f"script.{ext}", *(name for name, _kind, _line in expected)])
    assert script.fields["n_file_lines"] == file_lines
    assert source.read_text(encoding="utf-8") == text and [p.name for p in tmp_path.iterdir()] == [f"script.{ext}"]


def test_definitions_that_share_a_line_stay_apart_and_a_huge_script_is_only_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = write(tmp_path / "bundle.js", "function t(){return 1}function t(){return 2}function n(){return 3}"
                                       "const e=()=>1;")
    script, *definitions = read(scripts.ScriptConnector(), source, tmp_path)
    assert [item.locator for item in definitions] == ["def:t@1", "def:t@1#2", "def:n@1", "def:e@1"]
    assert script.fields["definitions"] == ["t", "t", "n", "e"]

    monkeypatch.setattr(scripts, "MAX_SOURCE_MB", 0)
    (draft,) = read(scripts.ScriptConnector(), source, tmp_path)
    assert draft.kind == "file" and draft.level == Level.CATALOG
    assert "larger than 0 MB: registered, not parsed" in draft.fields["note"]
