"""SPICE-family netlists, and the other text formats that travel with them.

A netlist is read line by line for what it names: its subcircuits, its models,
the files it includes, its nodes. Classic SPICE, CDL and Spectre are read by
one pass, because a Spectre netlist may switch to SPICE half way through: an
element is either ``R1 n1 n2 50`` or ``R1 (n1 n2) resistor r=50``. A Spectre
element is counted by what it is an instance of, since its own name need not
start with a letter that means anything.

Nothing is solved and nothing is judged. What is counted rather than written
down (elements, nodes, instances) sits under ``derived`` with the sentence
saying how it was counted. Node names are the first tokens of an element line,
as many as that element takes; where dialects disagree the rest is left alone.

A Verilog-A file is read module by module like its digital cousins. A Liberty
file (which also ends in ``.lib``) is read for its cells and their pins. An
LTspice drawing is read for its symbols, flags and directives.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields
from .hdl import (
    _C_COMMENT,
    _STRING,
    _search_module,
    _searchable,
    _source,
    _strip_comments,
    _too_large,
    verilog_declarations,
)

MAX_MB = 32
MAX_ITEMS = 2000  # subcircuit, model, cell and module assets per file
MAX_NODES = 500
MAX_CALL_LINES = 40  # subcircuit calls kept as the text of a subcircuit

# How many node names stand behind an element of each kind. Where dialects
# disagree, the count they share is taken and the rest of the line is left alone.
_NODES = {"R": 2, "C": 2, "L": 2, "V": 2, "I": 2, "B": 2, "D": 2, "S": 4, "T": 4, "O": 4, "Q": 3, "J": 3,
          "Z": 3, "M": 4, "W": 2, "F": 2, "H": 2, "E": 4, "G": 4, "U": 3, "K": 0}
_SPECTRE = frozenset("simulator global parameters include ahdl_include options save model subckt inline ends end "
                     "alias set property".split())
_ANALYSES = frozenset("dc ac sp tran pss stb noise xfershot tdr qpac shooting hb dcac dcop sensitivity "
                      "montecarlo dccap envlp matched distortion".split())
_PLAIN = re.compile(r"[\w.+#@\[\]:/\\-]*$")
_PAIR = re.compile(r"([A-Za-z_][\w.]*)\s*=\s*(\{[^}]*\}|'[^']*'|\"[^\"]*\"|[^\s,]+)")
_REFERENCE = re.compile(r"\s*(\"[^\"]*\"|'[^']*'|\S+)\s*(.*)")
_INLINE = re.compile(r"\s[$;]")
_LTSPICE = re.compile(r"(?m)^\s*(?:SHEET|SYMATTR)\b")
_LIBERTY = re.compile(r"^\s*library\s*\(", re.IGNORECASE)


def _strip_leading_block_comments(text: str) -> str:
    """Strip leading whitespace and ``/* ... */`` / ``// ...`` comments before Liberty detection."""
    pos = 0
    n = len(text)
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if text.startswith("/*", pos):
            end = text.find("*/", pos + 2)
            if end < 0:
                return ""
            pos = end + 2
        elif text.startswith("//", pos):
            end = text.find("\n", pos + 2)
            if end < 0:
                return ""
            pos = end + 1
        else:
            break
    return text[pos:]
_LIBERTY_TOKEN = re.compile(r'\s*("(?:\\.|[^"\\])*"|[{}()%;:]|[^\s{}()";:]+)')


def _pairs(text: str) -> dict[str, str]:
    """``name = value`` pairs as written, out of a parameter statement."""
    return dict(_PAIR.findall(text))


def _reference(rest: str) -> dict[str, str] | None:
    """A file as the netlist refers to it, with the section asked for where there is one."""
    match = _REFERENCE.match(rest)
    if match is None:
        return None
    file, tail = match.groups()
    section = re.sub(r"\bsection\s*=\s*", "", tail.strip().strip("\"'"), flags=re.IGNORECASE)
    return {"file": file.strip("\"'"), **({"section": section} if section else {})}


def _definition(rest: str) -> tuple[list[str], dict[str, str]]:
    """Ports and parameters of a subcircuit definition, in either syntax.

    SPICE lists the ports as words and the parameters after ``params:``; Spectre
    puts the ports in brackets and the parameters after them.
    """
    listed = re.search(r"\(([^)]*)\)", rest)
    if listed:
        return listed.group(1).split(), _pairs(rest[listed.end() :])
    parts = re.split(r"\bparams?\s*:", rest, maxsplit=1, flags=re.IGNORECASE)
    return parts[0].split(), _pairs(parts[1]) if len(parts) > 1 else {}


def _tail(line: str, words: int) -> str:
    """What follows the first ``words`` words of a statement."""
    pieces = line.split(None, words)
    return pieces[words] if len(pieces) > words else ""


def _title(first: str) -> str:
    """The first line of a netlist where it is a title: a leading comment, or a line that is no statement.

    SPICE always takes the first line as the title. Spectre has none, so a first
    line that is a statement (``simulator lang=spectre``, ``global 0``) is left as one.
    """
    for mark in ("*", "//"):
        if first.startswith(mark):
            return first[len(mark) :].lstrip("|").strip()  # ``*|`` opens the header of a DSPF file
    words = first.split()
    if not words or words[0].startswith(".") or words[0].lower() in _SPECTRE | _ANALYSES:
        return ""
    return "" if len(words) > 1 and words[1].startswith("(") else first


_DSPF_HEADER = re.compile(r"(?m)^\*\|(DESIGN|DATE|VENDOR|PROGRAM|VERSION)\s+(\"[^\"]*\"|\S+)", re.IGNORECASE)
_LIB_END = re.compile(r"(?m)^\s*\.endl\s+(\S+)", re.IGNORECASE)


def _first_line(text: str) -> str:
    return next((raw.strip() for raw in text.splitlines() if raw.strip()), "")


def _statements(text: str) -> Iterator[tuple[int, str]]:
    """Logical statements with the number of their first line.

    A line starting with ``+`` continues the statement before it. A line that is
    only a comment (``*``, ``$`` or ``;`` first) is dropped, and a ``$`` or ``;``
    that ends a statement is cut off.
    """
    held: list[str] = []
    start = 0
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line[0] in "*$;":
            continue
        if line[0] == "+":
            if held:
                held.append(_INLINE.split(line[1:], maxsplit=1)[0])
            continue
        if held:
            yield start, " ".join(held)
        start = number
        held = [_INLINE.split(line, maxsplit=1)[0]]
    if held:
        yield start, " ".join(held)


def _model(words: list[str], number: int) -> dict:
    return {"name": words[1], "type": words[2].partition("(")[0], "line": number}


def netlist_of(text: str, first: str = "") -> dict:
    """What a SPICE-family netlist states, read line by line in either syntax.

    ``first`` is the first line of the file as it is, for the title: ``text`` may
    have had its comments taken out already.
    """
    first = first or _first_line(text)
    found: dict[str, Any] = {"title": _title(first), "subcircuits": [], "models": [], "includes": [], "params": {}}
    header = dict(_DSPF_HEADER.findall(text))  # what a DSPF file states about itself, in ``*|`` lines
    if header:
        found["dspf"] = {key.lower(): value.strip("\"'") for key, value in header.items()}
    open_subcircuits: list[dict] = []
    nodes: dict[str, None] = {}
    elements: Counter[str] = Counter()
    in_control = False  # ngspice runs commands between .control and .endc: they are not elements
    sections = {name.lower() for name in _LIB_END.findall(text)}  # ``.lib NAME`` that an ``.endl NAME`` closes
    for number, line in _statements(text):
        words = line.split()
        head = words[0]
        low = head.lower()
        if head[0] == ".":
            word = low[1:]
            in_control = word == "control" or (in_control and word != "endc")
            if word in ("subckt", "macro") and len(words) > 1:
                open_subcircuits.append(_subcircuit(words[1], _tail(line, 2), number))
            elif word in ("ends", "eom") and open_subcircuits:
                found["subcircuits"].append(open_subcircuits.pop())
            elif word == "model" and len(words) > 2:
                found["models"].append(_model(words, number))
            elif word in ("include", "inc", "lib", "ahdl_include") and len(words) > 1:
                if not (word == "lib" and words[1].lower() in sections):  # a section of a library file, not a file
                    ref = _reference(_tail(line, 1))
                    if ref is not None:
                        found["includes"].append(ref)
            elif word in ("param", "params", "parameters") and len(words) > 1:
                found["params"].update(_pairs(_tail(line, 1)))
            continue
        inline = low == "inline" and len(words) > 2 and words[1].lower() == "subckt"
        if (low == "subckt" and len(words) > 1) or inline:
            offset = 3 if inline else 2
            sub_name = words[offset - 1]
            sub_rest = _tail(line, offset)
            # Support single-line Spectre subckt: `subckt foo (a b) ... ends [foo]`
            closed_inline = False
            rest_words = sub_rest.split()
            if len(rest_words) >= 1 and rest_words[-1].lower() == "ends":
                closed_inline = True
                sub_rest = " ".join(rest_words[:-1])
            elif len(rest_words) >= 2 and rest_words[-2].lower() == "ends" and rest_words[-1] == sub_name:
                closed_inline = True
                sub_rest = " ".join(rest_words[:-2])
            sub = _subcircuit(sub_name, sub_rest, number)
            if closed_inline:
                found["subcircuits"].append(sub)
            else:
                open_subcircuits.append(sub)
            continue
        if low in ("ends", "end") and open_subcircuits:
            found["subcircuits"].append(open_subcircuits.pop())
            continue
        if low == "model" and len(words) > 2:
            found["models"].append(_model(words, number))
            continue
        if low in ("include", "ahdl_include") and len(words) > 1:
            ref = _reference(_tail(line, 1))
            if ref is not None:
                found["includes"].append(ref)
            continue
        if low == "parameters" and len(words) > 1:
            found["params"].update(_pairs(_tail(line, 1)))
            continue
        if low in _SPECTRE or in_control or len(words) < 2 or not head[0].isalpha():
            continue
        # An analysis is usually named after itself (``dc dc``, ``tran tran stop=1n``) and puts nothing down.
        if low in _ANALYSES and words[1].lower() in _ANALYSES:
            continue
        if words[1].startswith("("):  # Spectre: name (nodes) what it is an instance of ...
            listed = re.search(r"\(([^)]*)\)", line)
            after = line[listed.end() :].split() if listed else []
            kind = after[0].lower() if after else head[0].upper()
            named = listed.group(1).split() if listed else []
        else:  # SPICE: name nodes ... value or model
            kind = head[0].upper()
            plain = [word for word in words[1:]
                     if "=" not in word and not word.endswith(":") and _PLAIN.fullmatch(word)]
            # The last plain token of a subcircuit call is the subcircuit, not a node.
            # A call names its ports; one with more than the reader keeps is not counted node by node.
            named = plain[:-1][:MAX_NODES] if kind == "X" else plain[: _NODES.get(kind, 0)]
        elements[kind] += 1
        nodes.update(dict.fromkeys(named))
        if open_subcircuits:
            open_subcircuits[-1]["n_instances"] += 1
            if kind == "X" and len(open_subcircuits[-1]["calls"]) < MAX_CALL_LINES:
                open_subcircuits[-1]["calls"].append(line[:300])
    while open_subcircuits:  # a definition that was never closed is still a definition
        found["subcircuits"].append(open_subcircuits.pop())
    return found | {"nodes": list(nodes)[:MAX_NODES], "n_nodes": len(nodes), "elements": dict(elements.most_common())}


def _subcircuit(name: str, rest: str, number: int) -> dict:
    ports, params = _definition(rest)
    return {"name": name, "line": number, "ports": ports[:MAX_NODES], "params": dict(list(params.items())[:200]),
            "n_instances": 0, "calls": []}


def _ltspice(text: str) -> dict:
    """What an LTspice drawing states: its symbols with their names and values, its flags, its directives."""
    symbols: list[dict[str, str]] = []
    nets, directives = [], []
    wires = 0
    for raw in text.splitlines():
        words = raw.split()
        if not words:
            continue
        if words[0] == "SYMBOL" and len(words) > 1:
            symbols.append({"name": "", "symbol": words[1], "value": ""})
        elif words[0] == "SYMATTR" and symbols and len(words) > 2:
            if words[1] == "InstName":
                symbols[-1]["name"] = " ".join(words[2:])
            elif words[1] == "Value":
                symbols[-1]["value"] = _tail(raw, 2)
        elif words[0] == "FLAG" and len(words) > 3:
            nets.append(words[-1])
        elif words[0] == "WIRE":
            wires += 1
        elif words[0] == "TEXT":
            note = raw.split(None, 5)
            if len(note) == 6 and note[5].startswith("!"):
                directives.append(note[5][1:])
    return {"components": symbols[:MAX_NODES], "nets": list(dict.fromkeys(nets))[:MAX_NODES],
            "directives": directives[:MAX_NODES],
            "derived": {"n_wires": wires, "n_components": len(symbols)},
            "derived_method": "wires and symbols counted in this drawing"}


def _written(tokens: list[str]) -> Any:
    """A statement's value as written: quotes come off; several quoted pieces stay a list."""
    if tokens and all(token[0] == '"' for token in tokens):
        return [token.strip('"') for token in tokens] if len(tokens) > 1 else tokens[0].strip('"')
    return " ".join(tokens)


def _stated(groups: list[str], library: dict, cells: list[dict], key: str, value: Any) -> None:
    """A statement goes to the group it sits in: the library, a cell, or a pin of a cell."""
    if groups == ["library"]:
        if len(library["attributes"]) < 40:
            library["attributes"][key] = value
    elif groups == ["library", "cell"] and cells:
        if len(cells[-1]["attributes"]) < 20:
            cells[-1]["attributes"][key] = value
    elif groups[-1:] == ["pin"] and cells and cells[-1]["pins"]:
        if len(cells[-1]["pins"][-1]) < 12:
            cells[-1]["pins"][-1][key] = value


def _liberty(text: str) -> dict:
    """The library, its cells and their pins, the way a Liberty file groups them."""
    library: dict[str, Any] = {"name": "", "attributes": {}}
    cells: list[dict] = []
    groups: list[str] = []  # the groups open at the moment, outermost first
    args: list[str] = []
    value: list[str] = []
    mode = ""  # "args" inside a group's brackets, "value" inside a statement
    previous, line = "", 0
    line_num, last_pos = 1, 0
    for token in _LIBERTY_TOKEN.finditer(text):
        pos = token.start()
        if pos > last_pos:
            line_num += text.count("\n", last_pos, pos)
            last_pos = pos
        word = token.group(1)
        if mode == "args":
            if word == ")":
                mode = ""
                groups.append(previous)
                named = " ".join(args)
                if previous == "library" and len(groups) == 1:
                    library["name"] = named
                elif previous == "cell":
                    cells.append({"name": named, "line": line, "attributes": {}, "pins": []})
                elif previous == "pin" and cells:
                    cells[-1]["pins"].append({"name": named})
            elif word != ",":
                args.append(word.strip('"'))
            continue
        if mode == "value":
            if word == ";":
                mode = ""
                _stated(groups, library, cells, previous, _written(value))
                value = []
            else:
                value.append(word)
            continue
        if word == "(":
            mode, line, args = "args", line_num, []
        elif word == ":":
            mode, value = "value", []
        elif word == "}":
            if groups:
                groups.pop()
        elif word not in "{,":
            previous = word
    return {"library": library, "cells": cells}


def _file_asset(ctx: ExtractContext, kind: str, language: str, parsed: dict) -> AssetDraft:
    """The asset for a whole file. What it says about itself is kept as written."""
    rec = ctx.file
    text = _searchable(rec.name, parsed)
    return AssetDraft(
        kind=kind, title=rec.name, locator="root", text=text,
        fields={**catalog_fields(rec), "language": language, **parsed},
        tags=[kind, language, rec.ext], level=Level.PARSED, method="deterministic",
        evidence={"text_sha256": text_hash(text), "derived": parsed.get("derived_method", "")},
    )


def _netlist_file(ctx: ExtractContext, text: str) -> Iterable[AssetDraft]:
    rec = ctx.file
    if not text.strip():
        return
    language = "spectre" if rec.ext == "scs" else "spice"
    found = netlist_of(_strip_comments(text, _C_COMMENT, _STRING) if language == "spectre" else text,
                       _first_line(text))
    subcircuits, models = found.pop("subcircuits"), found.pop("models")
    elements, n_nodes = found.pop("elements"), found.pop("n_nodes")
    kept = subcircuits[:MAX_ITEMS]  # subcircuits first, then as many models as the budget allows
    kept_models = models[: MAX_ITEMS - len(kept)]
    found |= {
        "subcircuits": [sub["name"] for sub in subcircuits][:MAX_ITEMS],
        "models": [model["name"] for model in models][:MAX_ITEMS],
        "params": dict(list(found["params"].items())[:200]),
        "derived": {"n_subcircuits": len(subcircuits), "n_models": len(models), "n_nodes": n_nodes,
                    "n_elements": sum(elements.values()), "elements": dict(list(elements.items())[:100]),
                    "items_dropped": len(subcircuits) + len(models) - len(kept) - len(kept_models)},
        "derived_method": "statements, distinct node names and elements counted in this file",
    }
    yield _file_asset(ctx, "netlist", language, found)
    how = "element lines counted between this definition and its end"
    seen_sub: Counter[str] = Counter()
    for sub in kept:
        base_loc = f"subckt:{sub['name']}"
        seen_sub[base_loc] += 1
        loc = base_loc if seen_sub[base_loc] == 1 else f"{base_loc}#{seen_sub[base_loc]}"
        yield AssetDraft(
            kind="subcircuit", title=f"subckt {sub['name']}", locator=loc,
            text=_searchable(sub["name"], {"ports": sub["ports"], "params": sub["params"], "calls": sub["calls"]}),
            fields={**catalog_fields(rec), "language": language,
                    **{key: value for key, value in sub.items() if key not in ("n_instances", "calls")},
                    "derived": {"n_instances": sub["n_instances"]}, "derived_method": how},
            tags=["subcircuit", language, rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"line": sub["line"], "derived": how}, parent="root",
        )
    seen_mod: Counter[str] = Counter()
    for model in kept_models:
        base_loc = f"model:{model['name']}"
        seen_mod[base_loc] += 1
        loc = base_loc if seen_mod[base_loc] == 1 else f"{base_loc}#{seen_mod[base_loc]}"
        yield AssetDraft(
            kind="model", title=f"model {model['name']}", locator=loc,
            text=f"{model['name']} {model['type']}",
            fields={**catalog_fields(rec), "language": language, "name": model["name"], "type": model["type"]},
            tags=["model", language, rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"line": model["line"]}, parent="root",
        )


def _verilog_a(ctx: ExtractContext, text: str) -> Iterable[AssetDraft]:
    rec = ctx.file
    found, clean = verilog_declarations(text)
    if not clean.strip():
        return
    modules = found.pop("modules")
    if not modules and not found["includes"]:
        raise ValueError("Verilog-A file could not be read: no module or include found")
    how = "instance statements counted in each module body"
    found |= {"modules": [module["name"] for module in modules][:MAX_ITEMS],
              "analog": bool(re.search(r"\banalog\b", clean)),  # the keyword is there or it is not
              "derived": {"n_modules": len(modules)}, "derived_method": "modules counted in this file"}
    yield _file_asset(ctx, "netlist", "verilog-a", found)
    seen_mod: Counter[str] = Counter()
    for module in modules[:MAX_ITEMS]:
        base_loc = f"module:{module['name']}"
        seen_mod[base_loc] += 1
        loc = base_loc if seen_mod[base_loc] == 1 else f"{base_loc}#{seen_mod[base_loc]}"
        yield AssetDraft(
            kind="module", title=f"{module['name']} (verilog-a)", locator=loc,
            text=_search_module(module),
            fields={**catalog_fields(rec), "language": "verilog-a",
                    **{key: value for key, value in module.items() if key != "n_instances"},
                    "derived": {"n_instances": module["n_instances"]}, "derived_method": how},
            tags=["module", "verilog-a", rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"line": module["line"], "derived": how}, parent="root",
        )


def _liberty_library(ctx: ExtractContext, text: str) -> Iterable[AssetDraft]:
    rec = ctx.file
    parsed = _liberty(_strip_comments(text, _C_COMMENT, _STRING))
    cells = parsed["cells"]
    how = "cell and pin groups counted in this library"
    yield _file_asset(ctx, "library", "liberty", {
        "library": parsed["library"]["name"], "attributes": parsed["library"]["attributes"],
        "cells": [cell["name"] for cell in cells][:MAX_ITEMS],
        "derived": {"n_cells": len(cells), "n_pins": sum(len(cell["pins"]) for cell in cells),
                    "items_dropped": max(0, len(cells) - MAX_ITEMS)},
        "derived_method": how,
    })
    seen_cell: Counter[str] = Counter()
    for cell in cells[:MAX_ITEMS]:
        base_loc = f"cell:{cell['name']}"
        seen_cell[base_loc] += 1
        loc = base_loc if seen_cell[base_loc] == 1 else f"{base_loc}#{seen_cell[base_loc]}"
        yield AssetDraft(
            kind="cell", title=cell["name"], locator=loc,
            text=_searchable(cell["name"], {"attributes": cell["attributes"], "pins": cell["pins"]}),
            fields={**catalog_fields(rec), "library": parsed["library"]["name"], "language": "liberty",
                    **{key: value for key, value in cell.items() if key != "line"},
                    "derived": {"n_pins": len(cell["pins"])}, "derived_method": how},
            tags=["cell", "liberty", rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"line": cell["line"], "derived": how}, parent="root",
        )


_CST_HINTS = re.compile(
    r"(?im)(?:^'#language|\bwith\s+(?:material|brick|cylinder|port|discreteport|solver|mesh)\b"
    r"|\bsub\s+main\b|\bcst\s+(?:studio|microwave|model)\b)"
)
_SPICE_HINTS = re.compile(
    r"(?im)(?:^\s*\.(?:model|subckt|ends|param|include|lib|end)\b"
    r"|^\s*(?:simulator|subckt|model|parameters|inline)\b)"
)


class NetlistConnector:
    id = "netlist"
    version = "4"
    extensions = ("sp", "spi", "cir", "ckt", "net", "spice", "mod", "lib", "scs", "cdl", "dspf",
                  "va", "vams", "asc", "sub", "spf")

    def accepts(self, path: Path) -> bool:
        """Let CST binary/VBA ``.mod`` files fall through to CstConnector."""
        if Path(path).suffix.lstrip(".").lower() != "mod":
            return True
        try:
            with open(path, "rb") as handle:
                head = handle.read(4096)
        except OSError:
            return True
        from ..textutil import decode_text_bytes

        if b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
            return False
        text = decode_text_bytes(head, errors="ignore")
        if _CST_HINTS.search(text):
            return False
        if _SPICE_HINTS.search(text) or text.lstrip().startswith(("*", "//")):
            return True
        return False

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_MB << 20:
            yield _too_large(rec, MAX_MB)
            return
        head = ctx.read_bytes(limit=4096)
        if b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
            # A compiled library: Windows gives static libraries the same .lib name. Not a failure to
            # read a netlist, so it is not recorded as one.
            draft = catalog_draft(rec)
            draft.fields["note"] = "a binary file, not a text netlist: registered, not parsed"
            yield draft
            return
        text = _source(ctx, "Netlist")
        if rec.ext in ("va", "vams"):
            yield from _verilog_a(ctx, text)
        elif _LIBERTY.match(_strip_leading_block_comments(text)):
            yield from _liberty_library(ctx, text)
        elif rec.ext == "asc" and _LTSPICE.search(text[:4096]):
            if text.strip():
                yield _file_asset(ctx, "netlist", "ltspice", _ltspice(text))
        else:
            yield from _netlist_file(ctx, text)
