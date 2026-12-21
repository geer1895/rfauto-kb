"""Scripts: Python, Jupyter notebooks, MATLAB and Octave, and the lighter script languages.

A script is read, never run. Python is parsed with ``ast``, so what is reported
is what the language says is there: the functions and classes with their line
numbers, what they take and what decorates them, what the module imports. A
notebook is read cell by cell the same way. The other languages get a tolerant
pass with regular expressions: a definition is reported when a line looks like
one, and nothing is claimed where none is seen.

What a script opens or includes is counted, not followed, and its paths are not
kept: they belong to the machine it was written on. The one exception is MATLAB,
where the targets of ``addpath``, ``run``, ``load`` and ``save`` are kept as
written, because they say what a design script depends on.
"""

from __future__ import annotations

import ast
import codecs
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft, catalog_fields

MAX_SOURCE_MB = 4  # above this a script is registered, not parsed
MAX_NOTEBOOK_MB = 64  # a notebook carries its own output, so it gets more room
MAX_DEFINITIONS = 2000
MAX_NAMES = 300
MAX_DOC_CHARS = 300
MAX_HELP_LINES = 40

_FOUND = tuple[str, dict[str, Any], str]  # (locator, fields, searchable text) of one definition
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCAN = re.compile(r"^\s*(?:async\s+)?(?P<kind>def|class)\s+(?P<name>[A-Za-z_]\w*)")


class ScriptConnector:
    id = "script"
    version = "2"
    extensions = ("py", "ipynb", "m", "vbs", "ael", "il", "skl", "tcl", "js", "ps1", "sh", "bat")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        limit = MAX_NOTEBOOK_MB if rec.ext == "ipynb" else MAX_SOURCE_MB
        if rec.size > limit << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"larger than {limit} MB: registered, not parsed"
            yield draft
            return
        if not rec.size:
            return  # nothing in it: the pipeline records the file as empty
        if rec.ext == "ipynb":
            yield from _notebook(ctx)
        elif rec.ext == "py":
            yield from _python(ctx)
        elif rec.ext == "m":
            yield from _matlab(ctx)
        else:
            yield from _tolerant(ctx)


def _emit(ctx: ExtractContext, info: dict[str, Any], found: list[_FOUND], *, kind: str = "script",
          extra: Iterable[str] = (), tags: Iterable[str] = ()) -> Iterator[AssetDraft]:
    """The asset for the whole script, then one for each definition found in it.

    ``extra`` holds more that is worth searching for at the level of the file:
    a docstring line, the headings of a notebook, the methods of its classes.
    """
    rec = ctx.file
    names = [fields["name"] for _locator, fields, _text in found]
    yield AssetDraft(
        kind=kind, title=rec.name, locator="root",
        text="\n".join(dict.fromkeys(part for part in (rec.name, *extra, *names) if part)),
        fields={**catalog_fields(rec), **info}, tags=[kind, rec.ext, *tags], level=Level.PARSED,
        evidence={"lines": info.get("n_lines"), "definitions": len(found)},
    )
    seen: Counter[str] = Counter()
    for locator, fields, text in found[:MAX_DEFINITIONS]:
        seen[locator] += 1
        if seen[locator] > 1:  # the same name on the same line: told apart in order of appearance
            locator = f"{locator}#{seen[locator]}"
        yield AssetDraft(
            kind="definition", title=fields["name"], locator=locator, text=text, fields=fields,
            tags=["definition", fields["definition"], rec.ext], parent="root",
        )


def _decode(data: bytes) -> str:
    """Decode script bytes with explicit UTF-16 endianness and UTF-8 BOM stripping."""
    if data.startswith(codecs.BOM_UTF16_LE):
        return data[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le", "replace")
    if data.startswith(codecs.BOM_UTF16_BE):
        return data[len(codecs.BOM_UTF16_BE) :].decode("utf-16-be", "replace")
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8) :].decode("utf-8", "replace")
    return data.decode("utf-8", "replace")


def _first_line(text: str | None) -> str:
    """The first line of a docstring or a help block, clipped."""
    return (text.strip().splitlines() or [""])[0][:MAX_DOC_CHARS] if text else ""


def _scan(text: str) -> list[_FOUND]:
    """Every line that looks like a def or a class: the names a file has when it will not parse."""
    found: list[_FOUND] = []
    for number, line in enumerate(text.splitlines(), start=1):
        match = _SCAN.match(line)
        if match:
            kind = "function" if match["kind"] == "def" else "class"
            fields: dict[str, Any] = {"name": match["name"], "definition": kind, "line": number,
                                      "found_by": "line scan"}
            found.append((f"def:{match['name']}@{number}", fields, match["name"]))
    return found


def _python(ctx: ExtractContext) -> Iterator[AssetDraft]:
    """A Python module through ``ast``: parsed, never imported, compiled or run."""
    data = ctx.read_bytes()
    try:
        tree = ast.parse(data, filename=ctx.file.name)
    except (SyntaxError, ValueError, MemoryError, RecursionError) as exc:
        # It is still a script: its names are read line by line, and it says that it does not parse.
        found = _scan(_decode(data))
        yield from _emit(ctx, {
            "note": f"does not parse: {type(exc).__name__}: {exc}"[:MAX_DOC_CHARS], "parsed": False,
            "n_lines": len(data.splitlines()), "n_definitions": len(found), "definitions": _names(found),
        }, found, tags=["does-not-parse"])
        return
    functions: list[_FOUND] = []
    classes: list[_FOUND] = []
    imports: list[str] = []
    version: Any = None
    for node in _top(tree.body):
        if isinstance(node, _DEFS):
            functions.append((f"def:{node.name}@{node.lineno}", *_function(node)))
        elif isinstance(node, ast.ClassDef):
            classes.append((f"def:{node.name}@{node.lineno}", *_class(node)))
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append("." * node.level + (node.module or ""))
        elif version is None and isinstance(node, ast.Assign | ast.AnnAssign):
            version = _literal(node, "__version__")
    decorated = [item for item in ast.walk(tree) if isinstance(item, (*_DEFS, ast.ClassDef))]
    found = functions + classes
    info: dict[str, Any] = {
        "n_lines": len(data.splitlines()),
        "n_functions": len(functions),
        "n_async": sum("async" in fields for _, fields, _text in functions),
        "n_classes": len(classes),
        "functions": _names(functions),
        "classes": _names(classes),
        "imports": sorted(dict.fromkeys(imports))[:MAX_NAMES],
        "decorators": sorted({_dotted(item) for node in decorated for item in node.decorator_list} - {""}),
        "main_guard": any(isinstance(node, ast.If) and _is_main(node.test) for node in tree.body),
    }
    doc = _first_line(ast.get_docstring(tree))
    if doc:
        info["doc"] = doc
    if version is not None:
        info["version"] = version
    methods = [name for _locator, fields, _text in classes for name in fields.get("methods", [])]
    yield from _emit(ctx, info, found, extra=[doc, *methods])


def _names(found: list[_FOUND]) -> list[str]:
    return [fields["name"] for _locator, fields, _text in found][:MAX_NAMES]


def _top(statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Statements at the top of a module, stepping into the blocks of a top-level ``try`` or ``if``."""
    for node in statements:
        yield node
        if isinstance(node, ast.Try):
            blocks = (node.body, node.orelse, node.finalbody, *(handler.body for handler in node.handlers))
            yield from [item for block in blocks for item in block]
        elif isinstance(node, ast.If):
            yield from [*node.body, *node.orelse]


def _function(node) -> tuple[dict[str, Any], str]:
    """(fields, searchable text) of one function, with its signature written out."""
    args = node.args
    signature = [arg.arg for arg in args.posonlyargs]
    if args.posonlyargs:
        signature.append("/")
    signature += [arg.arg for arg in args.args]
    if args.vararg:
        signature.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        signature.append("*")
    signature += [arg.arg for arg in args.kwonlyargs]
    if args.kwarg:
        signature.append("**" + args.kwarg.arg)
    fields: dict[str, Any] = {"name": node.name, "definition": "function", "line": node.lineno,
                              "end_line": node.end_lineno, "args": signature[:50]}
    if isinstance(node, ast.AsyncFunctionDef):
        fields["async"] = True
    if node.decorator_list:
        fields["decorators"] = [_dotted(item) for item in node.decorator_list]
    doc = _first_line(ast.get_docstring(node))
    if doc:
        fields["doc"] = doc
    text = f"{'async ' if 'async' in fields else ''}{node.name}({', '.join(signature[:50])})"
    return fields, f"{text}\n{doc}" if doc else text


def _class(node: ast.ClassDef) -> tuple[dict[str, Any], str]:
    """(fields, searchable text) of one class, its methods listed by name."""
    fields: dict[str, Any] = {"name": node.name, "definition": "class", "line": node.lineno,
                              "end_line": node.end_lineno}
    bases = [base for base in map(_dotted, node.bases) if base]
    if bases:
        fields["bases"] = bases
    if node.decorator_list:
        fields["decorators"] = [_dotted(item) for item in node.decorator_list]
    methods = [item.name for item in node.body if isinstance(item, _DEFS)]
    if methods:
        fields["methods"] = methods[:MAX_NAMES]
    doc = _first_line(ast.get_docstring(node))
    if doc:
        fields["doc"] = doc
    head = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
    text = "\n".join(part for part in [head, doc, *methods] if part)
    return fields, text


def _dotted(node: ast.expr) -> str:
    """``a.b.c`` for a name or an attribute chain; the callee for a call, as in a decorator."""
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Attribute):
        parent = _dotted(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _is_main(test: ast.expr) -> bool:
    """Whether a condition says ``__name__ == "__main__"``, written either way round."""
    if not isinstance(test, ast.Compare) or not all(isinstance(op, ast.Eq) for op in test.ops):
        return False
    sides = [test.left, *test.comparators]
    return (any(isinstance(side, ast.Name) and side.id == "__name__" for side in sides)
            and any(isinstance(side, ast.Constant) and side.value == "__main__" for side in sides))


def _literal(node: ast.stmt, name: str) -> Any:
    """The string that ``name = "..."`` assigns, when it is written out in full and not computed."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and any(
            isinstance(target, ast.Name) and target.id == name for target in targets):
        return node.value.value
    return None


# ------------------------------------------------------------------------------------ notebooks


_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_MAGIC = re.compile(r"^\s*(?:[\w.\[\]]+\s*=\s*)?(!|%%?)")


def _notebook(ctx: ExtractContext) -> Iterator[AssetDraft]:
    """A Jupyter notebook as JSON: its cells are read, their code is never executed."""
    try:
        notebook = json.loads(_decode(ctx.read_bytes()))
        cells = notebook["cells"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Notebook file could not be read: {exc}"[:MAX_DOC_CHARS]) from exc
    if not isinstance(cells, list):
        raise ValueError("Notebook file could not be read: cells is not a list")
    metadata = _mapping(notebook.get("metadata"))
    kernel = _mapping(metadata.get("kernelspec"))
    language = _mapping(metadata.get("language_info")).get("name") or kernel.get("language")
    counts: Counter[str] = Counter()
    outline: list[str] = []
    found: list[_FOUND] = []
    errors = shell = magics = 0
    for number, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            continue
        kind = str(cell.get("cell_type"))
        counts[kind] += 1
        lines = _lines(cell.get("source"))
        if kind == "markdown":
            outline += [match[1] for line in lines if (match := _HEADING.match(line))]
        elif kind == "code":
            outputs = [item for item in (cell.get("outputs") or []) if isinstance(item, dict)]
            errors += sum(item.get("output_type") == "error" for item in outputs)
            marks = [match[1] for line in lines if (match := _MAGIC.match(line))]
            shell += marks.count("!")
            magics += len(marks) - marks.count("!")
            found += _cell_definitions(lines, number, language)
    info: dict[str, Any] = {
        "kernel": kernel.get("name"), "language": language,
        "n_cells": len(cells), "cells": dict(counts),
        "n_definitions": len(found), "definitions": _names(found),
        "error_outputs": errors, "shell_commands": shell, "magics": magics,
    }
    if "nbformat" in notebook:
        info["nbformat"] = f"{notebook['nbformat']}.{notebook.get('nbformat_minor', 0)}"
    if outline:
        info["outline"] = outline[:MAX_NAMES]
    yield from _emit(ctx, info, found, kind="notebook", extra=outline[:MAX_NAMES])


def _mapping(value: Any) -> dict:
    """A JSON object, or an empty one where a notebook has something else in its place."""
    return value if isinstance(value, dict) else {}


def _lines(source: Any) -> list[str]:
    """A cell's source as lines, whether it is stored as one string or as a list of lines."""
    parts = [source] if isinstance(source, str) else [part for part in (source or []) if isinstance(part, str)]
    return [line for part in parts for line in part.splitlines()]


def _cell_definitions(lines: list[str], number: int, language: str | None) -> list[_FOUND]:
    """Functions and classes a code cell defines, read with ``ast`` as if the cell were a module."""
    if language not in (None, "python"):
        return []  # another kernel's language: its cells are not Python and are not parsed as such
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return []  # a cell that was never finished, or one that starts with a magic
    found: list[_FOUND] = []
    for node in tree.body:
        if isinstance(node, _DEFS):
            fields, text = _function(node)
        elif isinstance(node, ast.ClassDef):
            fields, text = _class(node)
        else:
            continue
        fields["cell"] = number
        found.append((f"cell:{number}:{fields['name']}@{fields['line']}", fields, text))
    return found


# ------------------------------------------------------------- MATLAB and Octave, and the rest


_MATLAB_FUNCTION = re.compile(
    r"^\s*function\s+(?:(?P<out>\[.*?\]|[\w~]+)\s*=\s*)?(?P<name>[A-Za-z]\w*)\s*(?:\((?P<args>[^()]*)\))?",
    re.IGNORECASE)
_MATLAB_CLASS = re.compile(r"^\s*classdef\s+(?P<name>[A-Za-z]\w*)(?:\s*<\s*(?P<bases>.*))?", re.IGNORECASE)
_MATLAB_CALL = re.compile(r"\b(?P<verb>addpath|run|load|save)\s*\(\s*(['\"])(?P<target>.*?)\2", re.IGNORECASE)
_MATLAB_COMMAND = re.compile(r"\b(?P<verb>addpath|run|load|save)\s+(?P<rest>\S.*)", re.IGNORECASE)


def _matlab(ctx: ExtractContext) -> Iterator[AssetDraft]:
    """A MATLAB or Octave program: its functions, its first help block and the files it names."""
    lines = _decode(ctx.read_bytes()).splitlines()
    found: list[_FOUND] = []
    references: dict[str, list[str]] = {}
    primary = None
    for number, line in enumerate(lines, start=1):
        code = _code(line)
        function, klass = _MATLAB_FUNCTION.match(code), _MATLAB_CLASS.match(code)
        if function:
            fields: dict[str, Any] = {
                "name": function["name"], "definition": "function", "line": number,
                "args": [part.strip() for part in (function["args"] or "").split(",") if part.strip()],
            }
            if function["out"]:
                fields["outputs"] = [part for part in re.split(r"[,\s]+", function["out"].strip("[] ")) if part]
            primary = primary or function["name"]
            found.append((f"def:{function['name']}@{number}", fields, code.strip()))
        elif klass:
            fields = {"name": klass["name"], "definition": "class", "line": number}
            bases = [base.strip() for base in (klass["bases"] or "").split("&") if base.strip()]
            if bases:
                fields["bases"] = bases
            found.append((f"def:{klass['name']}@{number}", fields, code.strip()))
        for match in (*_MATLAB_CALL.finditer(code), *_MATLAB_COMMAND.finditer(code)):
            target = _target(match)
            if target:
                references.setdefault(match["verb"].lower(), []).append(target[:MAX_DOC_CHARS])
    help_block = _help_block(lines)
    info: dict[str, Any] = {
        "n_lines": len(lines),
        "n_functions": sum(fields["definition"] == "function" for _, fields, _text in found),
        "n_classes": sum(fields["definition"] == "class" for _, fields, _text in found),
        "functions": [fields["name"] for _, fields, _text in found if fields["definition"] == "function"][:MAX_NAMES],
        "primary_function": primary,
        "references": {verb: list(dict.fromkeys(targets))[:MAX_NAMES] for verb, targets in references.items()},
    }
    if help_block:
        info["help"] = help_block
    yield from _emit(ctx, info, found, extra=help_block.splitlines())


def _code(line: str) -> str:
    """The code part of a MATLAB line: what comes before a ``%`` or ``#`` that is not inside a string."""
    quote = previous = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"" and (char == '"' or not (previous and (previous.isalnum() or previous in "_)]}.'"))):
            quote = char  # a quote after a name, a bracket or a dot is a transpose, not the start of a string
        elif char in "%#":
            return line[:index]
        if not char.isspace():
            previous = char
    return line


def _target(match: re.Match[str]) -> str | None:
    """What an ``addpath``, ``run``, ``load`` or ``save`` names, as written."""
    groups = match.groupdict()
    if groups.get("target"):
        return groups["target"]
    words = [word for word in groups["rest"].split() if not word.startswith("-")]  # options come first
    return words[0] if words and not words[0].startswith(("(", "=")) else None


def _help_block(lines: list[str]) -> str:
    """The first run of comment lines, which is where MATLAB and Octave look for a script's help."""
    block: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped in ("%{", "%}"):
            continue
        if stripped[:1] in ("%", "#"):
            block.append(stripped.lstrip("%# \t").rstrip()[:MAX_DOC_CHARS])
        elif block:
            break
    return "\n".join(line for line in block[:MAX_HELP_LINES] if line)


_JS = r"[A-Za-z_$][\w$]*"
_LISP = (r"\b(?P<kind>procedure|proc|defun|defmethod|defgeneric|defmacro|defstruct|defclass)"
         r"\s*\(?\s*(?P<name>[\w!?*]+)")
_LISP_PATTERN = re.compile(_LISP, re.IGNORECASE)
_PATTERNS: dict[str, tuple[re.Pattern[str], tuple[str, ...]]] = {
    # extension: what a definition looks like, and how a comment line starts
    "vbs": (re.compile(r"^\s*(?:(?:public|private|protected)\s+)?(?:static\s+)?"
                       r"(?P<kind>function|sub|class|property(?:\s+(?:get|let|set))?)\s+(?P<name>\w+)",
                       re.IGNORECASE), ("'", "rem ")),
    "ael": (_LISP_PATTERN, ("//", "/*", "*")),
    "il": (_LISP_PATTERN, (";",)),
    "skl": (_LISP_PATTERN, (";",)),
    "tcl": (re.compile(r"^\s*proc\s+(?P<function>[\w:]+)|\b(?:oo::class\s+(?:create|define)|itcl::class"
                       r"|snit::type|snit::widget)\s+(?P<class>[\w:]+)|^\s*method\s+(?P<method>\w+)",
                       re.IGNORECASE), ("#",)),
    "js": (re.compile(rf"\b(?:(?:async\s+)?function\s*\*?\s*(?P<function>{_JS})|class\s+(?P<class>{_JS})"
                      rf"|(?:const|let|var)\s+(?P<arrow_function>{_JS})\s*=\s*(?:async\s*)?"
                      rf"(?:function\b|\([^()]*\)\s*=>|{_JS}\s*=>))"), ("//", "/*", "*")),
    "ps1": (re.compile(r"^\s*(?P<kind>function|class)\s+(?P<name>[\w-]+)", re.IGNORECASE), ("#",)),
    # ``name() {`` or, with the keyword, ``function name {``.
    "sh": (re.compile(r"^\s*(?:(?P<kind>function)\s+)?(?P<name>\w+)(?(kind)|\s*\(\s*\))"), ("#",)),
    "bat": (re.compile(r"^:(?!:)(?P<label>\w+)"), ("rem ", "::")),
}

# Lines that open, include or call out to another file. They are counted by keyword alone: the paths
# belong to the machine the script was written on, so they are neither kept nor followed.
_FILE_LINE = re.compile(
    r"(?<![\w.])(?:include|include_once|require|require_once|import|source|load|open|call)(?=\s*\(|\s+\S)"
    r"|\b(?:fopen|file\s+open|Get-Content|Set-Content|Add-Content|Out-File|Import-Module|Add-Type"
    r"|OpenTextFile|ReadAllText|ReadAllLines)(?=\s*\(|\s+\S)|^\s*\.\s+\S",
    re.IGNORECASE,
)


def _tolerant(ctx: ExtractContext) -> Iterator[AssetDraft]:
    """The lighter languages: a definition is what a line says it is, found with a regular expression."""
    pattern, comments = _PATTERNS[ctx.file.ext]
    found: list[_FOUND] = []
    file_lines = 0
    lines = _decode(ctx.read_bytes()).splitlines()
    if not any(line.strip() for line in lines):
        return  # nothing in it: the pipeline records the file as empty
    for number, line in enumerate(lines, start=1):
        if line.strip().lower().startswith(comments):
            continue
        file_lines += bool(_FILE_LINE.search(line))
        for match in pattern.finditer(line):
            name, kind = _found(match)
            found.append((f"def:{name}@{number}", {"name": name, "definition": kind, "line": number}, name))
    yield from _emit(ctx, {"n_lines": len(lines), "n_definitions": len(found), "definitions": _names(found),
                           "n_file_lines": file_lines}, found)


def _found(match: re.Match[str]) -> tuple[str, str]:
    """(name, what it defines): the keyword where the pattern has one, else the group that holds the name.

    A pattern with no keyword group names its group after what it defines, ``class``, ``label`` and
    so on; one that only has a ``name`` group defines a function.
    """
    groups = match.groupdict()
    if groups.get("kind"):
        return groups["name"], re.sub(r"\s+", "_", groups["kind"].lower())  # "property get" reads as one word
    name, group = next((value, key) for key, value in groups.items() if value)
    return name, "function" if group == "name" else group
