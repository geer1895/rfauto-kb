"""Hardware description languages, and the files that describe a digital design around them.

Verilog and SystemVerilog are read module by module and VHDL entity by entity,
for the names a designer searches by: the ports, the parameters, what is put
down inside. Both are read loosely. A module is found by its header, and an
instance is any statement that starts like one and has the shape of a name,
an instance name and a connection list, so a named gate or a macro call counts
too. Conditional branches are all read as if taken. Nothing is elaborated.

The constraint and exchange files (SDC, SDF, SPEF, LEF, DEF, UPF, SAIF, VCD)
are each read for what they state: a period as written, units as written, a
count as written. What is counted here rather than written there (clocks,
cells, nets, instances) sits under ``derived`` next to the sentence saying how
it was counted. A SPEF header states no net count, so its nets are counted.

A VCD is read only up to ``$enddefinitions``: all that follows is value
changes, which are not kept. GDS II and OASIS are binary; they are registered,
with the one number a GDS II header states.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields

MAX_MB = 32
MAX_ITEMS = 2000  # module assets per file; the rest is counted and reported, not indexed
MAX_LIST = 500
VCD_HEAD_BYTES = 4 << 20  # a VCD's declarations; all that follows is value changes

# ------------------------------------------------------------------- text helpers

_C_COMMENT, _STRING, _HASH, _DASH = r"//[^\n]*|/\*.*?\*/", r'"(?:\\.|[^"\\])*"', r"#[^\n]*", r"--[^\n]*"


def _blanked(match: re.Match) -> str:
    """A comment or literal replaced by a blank that keeps its line breaks."""
    return " " + "\n" * match.group().count("\n")


def _blank(text: str, *litter: str) -> str:
    """Comments and string literals become blanks. Line breaks stay, so a line keeps its number."""
    return re.sub("|".join(litter), _blanked, text, flags=re.S)


def _strip_comments(text: str, comment: str, strings: str = "") -> str:
    """Comments out of a source; string literals stay, so a ``#`` or ``//`` inside quotes is no comment."""

    def keep(match: re.Match) -> str:
        return match.group() if match.group()[0] == '"' else _blanked(match)

    return re.sub(f"{strings}|{comment}" if strings else comment, keep, text, flags=re.S)


def _source(ctx: ExtractContext, label: str) -> str:
    """The file as text. One that holds NUL bytes (without a UTF-16/UTF-32 BOM) is not a source file."""
    head = ctx.read_bytes(8192)
    if b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        raise ValueError(f"{label} file could not be read: not a text file")
    return ctx.read_text()


def _too_large(rec: FileRecord, max_mb: int) -> AssetDraft:
    """A file over the limit: the catalog entry, saying why it was not parsed."""
    draft = catalog_draft(rec)
    draft.fields["note"] = f"larger than {max_mb} MB: registered, not parsed"
    return draft


def _marks(text: str, mark: str) -> list[int]:
    """Where ``mark`` sits outside every bracket; the ``=`` of ``==``, ``!=``, ``<=``, ``>=`` is not one."""
    found, depth = [], 0
    for index, char in enumerate(text):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == mark and depth == 0:
            if mark == "=" and (text[index + 1 : index + 2] == "=" or (index and text[index - 1] in "=!<>")):
                continue
            found.append(index)
    return found


def _split_top(text: str, mark: str = ",") -> list[str]:
    """Pieces of a list, cut at the marks that sit outside every bracket."""
    pieces, start = [], 0
    for cut in _marks(text, mark):
        pieces.append(text[start:cut])
        start = cut + 1
    pieces.append(text[start:])
    return [piece.strip() for piece in pieces if piece.strip()]


def _cut(text: str, mark: str) -> tuple[str, str]:
    """Text split at the first ``mark`` outside every bracket."""
    found = _marks(text, mark)
    return (text, "") if not found else (text[: found[0]], text[found[0] + 1 :])


def _bracketed(text: str, opening: int) -> tuple[str, int]:
    """What sits inside the bracket at ``opening`` and its partner, and where that partner ends."""
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")" and (depth := depth - 1) == 0:
            return text[opening + 1 : index], index + 1
    return text[opening + 1 :], len(text)


def _named(words: list[str]) -> str:
    """The last word that is a name, which is how a declaration ends: a range may follow the name."""
    return next((word for word in reversed(words) if re.match(r"[A-Za-z_]", word)), "")


def _listed(source: str, pos: int, stop: int, sign: str) -> tuple[str, int]:
    """The parameter list (after ``#``) or the port list that opens at ``pos``, if one is there."""
    if re.match(rf"\s*{sign}\(", source[pos:stop]):
        return _bracketed(source, source.index("(", pos))
    return "", pos


def _names(value: Any) -> list[str]:
    """Every string read as written, in order. Keys are labels, not names, and numbers are not indexed."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [name for item in value.values() for name in _names(item)]
    if isinstance(value, list):
        return [name for item in value for name in _names(item)]
    return []


def _searchable(name: str, parsed: dict) -> str:
    """Searchable text: the file name and every value read as written. What was counted is left out."""
    kept = {key: value for key, value in parsed.items() if not key.startswith("derived")}
    return "\n".join(dict.fromkeys([name, *_names(kept)]))[:20000]


def _search_module(module: dict) -> str:
    """Searchable text of a module: its name, its ports, its parameter values, what it puts down."""
    return _searchable(module["name"], {key: module[key] for key in ("ports", "params", "instances")})


# ------------------------------------------------------------------ Verilog family

_MODULE = re.compile(r"\bmodule\s+([A-Za-z_][\w$]*)")
_END_MODULE = re.compile(r"\bendmodule\b")
_INCLUDE = re.compile(r"`include\s*(?:\"([^\"]+)\"|<([^>]+)>|(\S+))")
_DEFINE = re.compile(r"`define\s+([A-Za-z_][\w$]*)")
_PARAMETER = re.compile(r"^[ \t]*(?:parameter|localparam)\b([^;]*);", re.M)
_DIRECTION = re.compile(r"^[ \t]*(input|output|inout)\b([^;]*);", re.M)
# A statement that puts something down: the module or gate, an optional parameter
# override, the instance name and its connections.
_INSTANCE = re.compile(
    r"(?<![\w$.])([A-Za-z_][\w$]*(?:::[A-Za-z_][\w$]*)*)\s+"  # what is put down; a macro call looks the same
    r"(?:#\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)\s*)?"  # its parameter overrides
    r"([A-Za-z_][\w$]*)\s*(?:\[[^\]]*\]\s*)?\(",  # the instance name and its connections
)
_GATES = frozenset(
    "and nand or nor xor xnor buf not bufif0 bufif1 notif0 notif1 pullup pulldown nmos pmos cmos rnmos rpmos "
    "rcmos tran tranif0 tranif1 rtran rtranif0 rtranif1".split()
)
_RESERVED = frozenset(
    "always always_comb always_ff always_latch and assert assign automatic begin bind bit break buf bufif0 "
    "bufif1 byte case casex casez cell cmos config const constraint context continue cover deassign default "
    "defparam disable dist do edge else end endcase endclass endclocking endconfig endfunction endgenerate "
    "endgroup endinterface endmodule endpackage endprimitive endprogram endproperty endsequence endspecify "
    "endtable endtask enum event expect export extends extern final for force foreach forever fork function "
    "generate genvar if iff ifnone ignore_bins import inc inside instance int integer interface join join_any "
    "join_none let liblist library localparam logic longint macromodule modport module nand negedge new nmos "
    "nor not notif0 notif1 null or output package packed parameter pmos posedge primitive priority program "
    "property protected pull0 pull1 pulldown pullup pure rand randc randcase randsequence rcmos real realtime "
    "ref reg reject_on release repeat restrict return rnmos rpmos rtran rtranif0 rtranif1 scalared sequence "
    "shortint shortreal signed solve specify specparam static string struct super supply0 supply1 table "
    "tagged task this time timeprecision timeunit tran tranif0 tranif1 tri tri0 tri1 triand trior trireg "
    "typedef union unique unsigned use var vectored virtual void wait wait_order wand weak0 weak1 while "
    "wildcard wire with wor xnor xor".split()
)


def _assignments(items: list[str]) -> dict[str, str]:
    """``name = value`` pairs as written. A type or a range in front of the name is left out."""
    pairs = {}
    for item in items:
        left, right = _cut(item, "=")
        name = re.search(r"([A-Za-z_][\w$]*)\s*$", left)
        if right.strip() and name:
            pairs[name.group(1)] = " ".join(right.split())
    return pairs


def _port_list(header: str) -> tuple[list[str], dict[str, str]]:
    """Port names of a module header, with the direction where the header states one."""
    ports, directions = [], {}
    for item in _split_top(header):
        words = _cut(item, "=")[0].split()
        if named := _named(words):
            ports.append(named)
            if words[0] in ("input", "output", "inout", "ref"):
                directions[named] = words[0]
    return ports, directions


def _body_directions(body: str) -> dict[str, str]:
    """Directions stated in the body, the way a Verilog-1995 module states them."""
    found = {}
    for direction, names in _DIRECTION.findall(body):
        for item in _split_top(names):
            if named := _named(item.split()):
                found[named] = direction
    return found


def _puts_down(body: str, match: re.Match) -> bool:
    """Whether a match is really a statement.

    A statement stands after ``;``, a bracket, a label, ``begin``, ``end...`` or
    ``generate``. Inside an expression the same shape appears (``if (a or f(x))``)
    and is not an instance. A reserved word is not a module, except where a gate
    is given an instance name.
    """
    if not re.search(r"(?:[;)}:]|\b(?:begin|end\w*|generate)(?:\s*:\s*\w+)?)\s*$|^\s*$", body[: match.start()]):
        return False
    word = match.group(1).lower()
    return word not in _RESERVED or word in _GATES


def _instances(body: str) -> list[str]:
    """What a module body puts down, each as ``module instance``, up to the list limit."""
    return [f"{match.group(1)} {match.group(2)}" for match in _INSTANCE.finditer(body) if _puts_down(body, match)]


def verilog_declarations(text: str) -> tuple[dict, str]:
    """What a Verilog-family source declares, and the source with its comments gone."""
    kept = _strip_comments(text, _C_COMMENT, _STRING)  # string literals stay: an include file is named in one
    clean = _blank(text, _STRING, _C_COMMENT)
    found: dict[str, Any] = {
        "includes": list(dict.fromkeys(a or b or c for a, b, c in _INCLUDE.findall(kept)))[:MAX_LIST],
        "defines": list(dict.fromkeys(_DEFINE.findall(kept)))[:MAX_LIST],
        "modules": [],
    }
    for match in _MODULE.finditer(clean):
        stop = _END_MODULE.search(clean, match.end())
        stop = stop.start() if stop else len(clean)
        pos = match.end()
        while imported := re.match(r"\s*import\b[^;]*;", clean[pos:stop]):  # package imports in the header
            pos += imported.end()
        params, pos = _listed(clean, pos, stop, "#")
        ports, pos = _listed(clean, pos, stop, "")
        body = clean[pos:stop]
        values = _assignments(_split_top(params))
        for declaration in _PARAMETER.findall(body):
            values.update(_assignments(_split_top(declaration)))
        names, directions = _port_list(ports)
        for name, direction in _body_directions(body).items():
            directions.setdefault(name, direction)
        instances = _instances(body)
        found["modules"].append({
            "name": match.group(1),
            "line": clean.count("\n", 0, match.start()) + 1,
            "ports": names[:MAX_LIST],
            "port_directions": directions,
            "params": dict(list(values.items())[:200]),
            "instances": instances[:200],
            "n_instances": len(instances),
        })
    return found, clean


# ------------------------------------------------------------------------- VHDL

_ENTITY = re.compile(r"\bentity\s+([A-Za-z]\w*)\s+is\b", re.IGNORECASE)
_ARCHITECTURE = re.compile(r"\barchitecture\s+(\w+)\s+of\s+(\w+)\s+is\b", re.IGNORECASE)
_ARCHITECTURE_END = re.compile(r"\bend\s*(?:architecture\b)?\s*(\w+)?\s*;", re.IGNORECASE)
_END = re.compile(r"\bend\b", re.IGNORECASE)
_PORT_MAP = re.compile(r"\bport\s+map\b", re.IGNORECASE)
_PACKAGE = re.compile(r"\bpackage\s+(?:body\s+)?(\w+)\s+is\b", re.IGNORECASE)
_USE = re.compile(r"(?m)^\s*use\s+([\w.\s:]+?);", re.IGNORECASE)
_VHDL_STRING = r'"[^"\n]*"'
_MODES = ("in", "out", "inout", "buffer", "linkage")


def _interface(interface: str) -> list[tuple[list[str], str, str]]:
    """Interface items of a port or generic list: their names, the mode, and the default where one is written."""
    items = []
    for element in _split_top(interface, ";"):
        colon = next((mark for mark in _marks(element, ":") if element[mark + 1 : mark + 2] != "="), None)
        if colon is None:
            continue
        names = [name.strip() for name in element[:colon].split(",") if name.strip()]
        rest = element[colon + 1 :]
        default = next((mark for mark in _marks(rest, "=") if mark and rest[mark - 1] == ":"), None)
        words = rest.split()
        items.append((names, words[0].lower() if words and words[0].lower() in _MODES else "",
                      " ".join(rest[default + 1 :].split()) if default is not None else ""))
    return items


def vhdl_declarations(text: str) -> tuple[dict, str]:
    """What a VHDL source declares. VHDL does not care about case; names keep theirs."""
    clean = _blank(text, _VHDL_STRING, _DASH)
    put_down: Counter[str] = Counter()
    for arch in _ARCHITECTURE.finditer(clean):
        end = _ARCHITECTURE_END.search(clean, arch.end())
        while end and end.group(1) and end.group(1).lower() != arch.group(1).lower():
            end = _ARCHITECTURE_END.search(clean, end.end())  # the end of something nested, not of the body
        put_down[arch.group(2).lower()] += len(_PORT_MAP.findall(clean[arch.end() : end.start() if end else None]))
    found: dict[str, Any] = {
        "uses": list(dict.fromkeys("".join(use.split()) for use in _USE.findall(clean)))[:MAX_LIST],
        "packages": list(dict.fromkeys(_PACKAGE.findall(clean)))[:MAX_LIST],
        "modules": [],
    }
    for entity in _ENTITY.finditer(clean):
        close = _END.search(clean, entity.end())
        declared = clean[entity.end() : close.start() if close else None]
        ports, params, directions = [], {}, {}
        for keyword in ("port", "generic"):
            opening = re.search(rf"\b{keyword}\s*\(", declared, re.IGNORECASE)
            if not opening:
                continue
            for named, mode, default in _interface(_bracketed(declared, opening.end() - 1)[0]):
                if keyword == "port":
                    ports.extend(named)
                else:
                    params.update(dict.fromkeys(named, default))  # a generic without a default reads as empty
                directions.update(dict.fromkeys(named, mode))
        found["modules"].append({
            "name": entity.group(1),
            "line": clean.count("\n", 0, entity.start()) + 1,
            "ports": ports[:MAX_LIST],
            "port_directions": {name: mode for name, mode in directions.items() if mode},
            "params": dict(list(params.items())[:200]),
            "instances": [],
            "n_instances": put_down[entity.group(1).lower()],
        })
    return found, clean


# ------------------------------------------------------------- constraints and exchange

def _keyed(text: str, keys: str, before: str = "", after: str = r"[^\n]*") -> dict[str, str]:
    """For each keyword, what is written after it the first time it appears, keyed by the keyword."""
    found = {}
    for key in keys.split():
        match = re.search(rf"{before}{key}\b[ \t]*({after})", text, re.IGNORECASE)
        if match:
            found[key.lower()] = " ".join(match.group(1).split())
    return found


def _unquote(value: Any) -> Any:
    """A written value with its quotes left out; several quoted pieces stay a list."""
    if not isinstance(value, str):
        return value
    pieces = re.findall(r'"([^"]*)"', value)
    if len(pieces) > 1:
        return pieces
    return pieces[0] if pieces and value.strip() == f'"{pieces[0]}"' else value.strip()


def _count(text: str, pattern: str) -> int:
    return len(re.findall(pattern, text, re.IGNORECASE))


def _option(args: str, flag: str) -> str:
    """The value written after a flag, as written."""
    found = re.search(rf"(?<![\w-]){flag}\s+(\S+)", args)
    return found.group(1) if found else ""


def _object(args: str) -> str:
    """The first object a Tcl command names: a port, a pin, a clock, or a bare word."""
    found = re.search(r"(?:get_ports|get_pins|get_clocks)\s+([^\s\]}]+)", args)
    if found:
        return found.group(1).strip("{}[]")
    return next((word for word in args.split() if not word.startswith("-")), "")


_COMMAND = re.compile(r"(?m)^\s*([A-Za-z_]\w*)\s+([^\n]*)")


def _sdc(clean: str) -> dict | None:
    commands, clocks, generated = Counter(), [], []
    for command, args in _COMMAND.findall(clean):
        commands[command] += 1
        if command in ("create_clock", "create_generated_clock"):
            clock = {"name": _option(args, "-name") or _object(args)}
            for flag, key in (("-period", "period"), ("-divide_by", "divide_by"), ("-multiply_by", "multiply_by")):
                if value := _option(args, flag):
                    clock[key] = value
            (generated if command.endswith("generated_clock") else clocks).append(clock)
    if not commands:
        return None
    return {
        "clocks": clocks[:MAX_LIST], "generated_clocks": generated[:MAX_LIST],
        "derived": {
            "n_input_delays": commands["set_input_delay"], "n_output_delays": commands["set_output_delay"],
            "n_false_paths": commands["set_false_path"], "commands": dict(commands.most_common(50)),
        },
    }


def _sdf(clean: str) -> dict | None:
    fields = _keyed(clean, "SDFVERSION DESIGN DATE VENDOR PROGRAM VERSION DIVIDER TIMESCALE",
                    before=r"\(", after=r"[^\n)]*")
    if "sdfversion" not in fields:
        return None
    fields["design_name"], fields["cell_types"] = fields.pop("design", ""), list(dict.fromkeys(
        re.findall(r'\(\s*CELLTYPE\s+"([^"\n]*)"', clean)))[:MAX_LIST]
    return {
        **{key: _unquote(value) for key, value in fields.items()},
        "derived": {"n_cells": _count(clean, r"\(\s*CELL\s*\("),
                    "n_interconnects": _count(clean, r"\(\s*INTERCONNECT\b"),
                    "n_iopaths": _count(clean, r"\(\s*IOPATH\b")},
    }


def _spef(clean: str) -> dict | None:
    fields = _keyed(clean, "SPEF DESIGN DATE VENDOR PROGRAM VERSION DESIGN_FLOW DIVIDER DELIMITER "
                           "BUS_DELIMITER T_UNIT C_UNIT R_UNIT L_UNIT", before=r"(?m)^\s*\*", after=r"[^\n;]*")
    if "spef" not in fields:
        return None
    fields["design_name"] = fields.pop("design", "")
    return {**{key: _unquote(value) for key, value in fields.items()},
            "derived": {"n_nets": _count(clean, r"(?m)^\s*\*(?:D_NET|R_NET|D_PNET|R_PNET)\b")}}


def _lef(clean: str) -> dict | None:
    if not re.search(r"\b(?:MACRO|LAYER|SITE|VIA|UNITS)\b", clean):
        return None
    # A macro ends with ``END <its name>`` and no semicolon; the ``END`` lines inside close its pins.
    macros = [{"name": match.group(1), **_keyed(match.group(2), "CLASS SIZE ORIGIN SITE", before=r"\b", after=r"[^;]*")}
              for match in re.finditer(r"\bMACRO\s+(\w+)(.*?)\bEND\s+\1\b", clean, re.S)]
    return {
        "macros": macros[:MAX_LIST],
        "sites": list(dict.fromkeys(re.findall(r"(?m)^\s*SITE\s+(\w+)\b", clean)))[:MAX_LIST],
        "layers": list(dict.fromkeys(re.findall(r"(?m)^\s*LAYER\s+(\w+)\b", clean)))[:MAX_LIST],
        "derived": {"n_macros": len(macros), "n_pins": _count(clean, r"(?m)^\s*PIN\b")},
    }


def _def(clean: str) -> dict | None:
    fields = _keyed(clean, "DESIGN VERSION UNITS DIEAREA BUSBITCHARS DIVIDERCHAR", before=r"(?m)^\s*", after=r"[^;\n]*")
    if "design" not in fields:
        return None
    fields["design_name"] = fields.pop("design", "")
    stated = {key.lower(): int(value) for key, value in re.findall(
        r"(?m)^\s*(COMPONENTS|PINS|NETS|SPECIALNETS|VIAS|BLOCKAGES)\s+(\d+)\b", clean)}
    return {**{key: _unquote(value) for key, value in fields.items()}, "counts_as_written": stated}


_UPF_NAMED = {
    "create_power_domain": "domains", "create_supply_net": "supply_nets", "create_supply_port": "supply_ports",
    "create_power_or_ground": "power_and_ground_nets", "create_power_switch": "power_switches",
    "create_or_update_isolation": "isolation_strategies", "set_isolation": "isolation_strategies",
    "create_or_update_level_shifter": "level_shifters", "set_retention": "retention_strategies",
    "add_power_state": "power_states", "add_pst_state": "pst_states", "create_pst": "pst",
    "create_logic_port": "logic_ports", "create_logic_net": "logic_nets",
}


def _upf(clean: str) -> dict | None:
    named: dict[str, list[str]] = {}
    commands = Counter()
    for command, args in _COMMAND.findall(clean):
        commands[command] += 1
        if (target := _UPF_NAMED.get(command)) and (name := _object(args)):
            named.setdefault(target, []).append(name)
    if not commands:
        return None
    return {key: names[:MAX_LIST] for key, names in named.items()} | {
        "derived": {"n_commands": sum(commands.values()), "commands": dict(commands.most_common(50))}}


def _saif(clean: str) -> dict | None:
    fields = _keyed(clean, "SAIFVERSION DESIGN DATE VENDOR PROGRAM VERSION TIMESCALE DURATION DIVIDER",
                    before=r"\(\s*", after=r"[^\n)]*")
    if "saifversion" not in fields:
        return None
    fields["design_name"] = fields.pop("design", "")
    return {**{key: _unquote(value) for key, value in fields.items()},
            "derived": {"n_instances": _count(clean, r"\(\s*INSTANCE\b"), "n_nets": _count(clean, r"\(\s*NET\b"),
                        "n_ports": _count(clean, r"\(\s*PORT\b")}}


def _value_change_dump(head: str) -> dict | None:
    """The declarations of a VCD. Each ``$keyword ... $end`` is one declaration."""
    stated: dict[str, Any] = {}
    scopes, variables, types = [], [], Counter()
    closed = False
    for chunk in re.split(r"\$end(?=\s|$)", head):  # a whole ``$end``: the one in ``$enddefinitions`` is a word
        words = chunk.split()
        if not words or not words[0].startswith("$"):
            continue
        keyword, args = words[0][1:], words[1:]
        if keyword in ("date", "version", "timescale") and args:
            stated[keyword] = " ".join(args)
        elif keyword == "scope" and len(args) > 1:
            scopes.append(args[1])
        elif keyword == "var" and len(args) > 3:
            variables.append(args[3] + (args[4] if len(args) > 4 else ""))
            types[args[0]] += 1
        elif keyword == "enddefinitions":
            closed = True
            break
    if not stated and not scopes and not variables:
        return None
    return {**stated, "scopes": scopes[:MAX_LIST], "variables": variables[:MAX_LIST], "definitions_complete": closed,
            "derived": {"n_scopes": len(scopes), "n_vars": len(variables), "var_types": dict(types.most_common(20))}}


def _layout(ctx: ExtractContext) -> AssetDraft:
    """A binary layout file is registered, not parsed. A GDS II file states its stream version in its header record."""
    rec = ctx.file
    draft = catalog_draft(rec)
    draft.fields["note"] = f"binary layout file ({'OASIS' if rec.ext == 'oas' else 'GDS II'}): registered, not parsed"
    if rec.ext != "oas":
        head = ctx.read_bytes(28 + 6)  # the header record, or a library record (28 bytes) in front of it
        for offset in {0, int.from_bytes(head[0:2], "big")}:
            if head[offset + 2 : offset + 4] == b"\x00\x02":  # record type HEADER: a two-byte integer follows
                draft.fields["header_version"] = int.from_bytes(head[offset + 4 : offset + 6], "big")
    return draft


_PARSERS = {"sdc": _sdc, "sdf": _sdf, "spef": _spef, "lef": _lef, "def": _def, "upf": _upf, "saif": _saif}
# Comment and string patterns per format. A quoted string is a value in the exchange
# formats, and a place where a comment marker must not be read as one in the others.
_TCL = (_HASH, _STRING)
_LITTER = {"sdc": _TCL, "upf": _TCL, "lef": (_HASH,), "def": (_HASH,), "sdf": (_C_COMMENT,),
           "spef": (_C_COMMENT,), "saif": (_C_COMMENT,)}
_MARKERS = {"sdc": "constraint command", "sdf": "SDFVERSION", "spef": "*SPEF header", "lef": "MACRO, LAYER or SITE",
            "def": "DESIGN statement", "upf": "power intent command", "saif": "SAIFVERSION"}


class HdlConnector:
    id = "hdl"
    version = "2"
    extensions = ("v", "sv", "vhd", "vhdl")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_MB << 20:
            yield _too_large(rec, MAX_MB)
            return
        vhdl = rec.ext in ("vhd", "vhdl")
        language = "vhdl" if vhdl else ("systemverilog" if rec.ext == "sv" else "verilog")
        found, clean = (vhdl_declarations if vhdl else verilog_declarations)(_source(ctx, language))
        if not clean.strip():
            return  # nothing but comments: nothing to index
        if not any(found.values()):
            raise ValueError(f"{language} file could not be read: no module found")
        modules = found.pop("modules")
        how = ("port map clauses counted in the architectures of each entity" if vhdl else
               "instance statements (a name, an instance name, a connection list) counted in each module body")
        names = [module["name"] for module in modules]
        text = _searchable(rec.name, {"modules": names, **found})
        yield AssetDraft(
            kind="hdl", title=rec.name, locator="root", text=text,
            fields={**catalog_fields(rec), "language": language, "modules": names[:MAX_ITEMS], **found,
                    "derived": {"n_modules": len(modules),
                                "n_instances": sum(module["n_instances"] for module in modules)},
                    "derived_method": f"modules and instances counted in this file: {how}"},
            tags=["hdl", language, rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": how},
        )
        seen_mods: Counter[str] = Counter()
        for module in modules[:MAX_ITEMS]:
            base_loc = f"module:{module['name']}"
            seen_mods[base_loc] += 1
            loc = base_loc if seen_mods[base_loc] == 1 else f"{base_loc}#{seen_mods[base_loc]}"
            yield AssetDraft(
                kind="module", title=f"{module['name']} ({language})", locator=loc,
                text=_search_module(module),
                fields={**catalog_fields(rec), "language": language,
                        **{key: value for key, value in module.items() if key != "n_instances"},
                        "derived": {"n_instances": module["n_instances"]}, "derived_method": how},
                tags=["module", language, rec.ext], level=Level.PARSED, method="deterministic",
                evidence={"line": module["line"], "derived": how}, parent="root",
            )


class ConstraintConnector:
    id = "constraints"
    version = "2"
    extensions = ("sdc", "sdf", "spef", "lef", "def", "upf", "saif", "vcd", "gds", "gds2", "oas")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        if ctx.file.ext in ("gds", "gds2", "oas"):
            yield _layout(ctx)
        elif ctx.file.ext == "vcd":
            yield from _value_change_dump_file(ctx)
        else:
            yield from _constraint_file(ctx)


def _constraint_file(ctx: ExtractContext) -> Iterable[AssetDraft]:
    rec = ctx.file
    if rec.size > MAX_MB << 20:
        yield _too_large(rec, MAX_MB)
        return
    text = _source(ctx, rec.ext.upper())
    if rec.ext in ("sdc", "upf"):
        text = text.replace("\\" + "\r\n", " ").replace("\\" + "\n", " ")  # a command carried over to the next line is one command
    clean = _strip_comments(text, *_LITTER[rec.ext])
    parsed = _PARSERS[rec.ext](clean) if clean.strip() else None
    if parsed is None:
        if not clean.strip():
            return
        raise ValueError(f"{rec.ext.upper()} file could not be read: no {_MARKERS[rec.ext]} found")
    text = _searchable(rec.name, parsed)
    yield AssetDraft(
        kind="constraint", title=rec.name, locator="root", text=text,
        fields={**catalog_fields(rec), "format": rec.ext, **parsed,
                "derived_method": "counts of statements in this file; everything else is copied as written"},
        tags=["constraint", rec.ext], level=Level.PARSED, method="deterministic",
        evidence={"text_sha256": text_hash(text)},
    )


def _value_change_dump_file(ctx: ExtractContext) -> Iterable[AssetDraft]:
    rec = ctx.file
    raw = ctx.read_bytes(VCD_HEAD_BYTES + 1)
    if b"\x00" in raw[:8192]:
        raise ValueError("VCD file could not be read: not a text file")
    head = raw[:VCD_HEAD_BYTES].decode("utf-8-sig", errors="replace")
    if len(raw) > VCD_HEAD_BYTES and "\n" in head:
        head = head.rsplit("\n", 1)[0]  # the last line was cut: leave it out
    parsed = _value_change_dump(head)
    if parsed is None:
        if not head.strip():
            return
        raise ValueError("VCD file could not be read: no $ declaration found")
    if not parsed["definitions_complete"]:
        parsed["note"] = f"definitions run past the {VCD_HEAD_BYTES >> 20} MB that were read: counts are lower bounds"
    text = _searchable(rec.name, parsed)
    yield AssetDraft(
        kind="constraint", title=rec.name, locator="root", text=text,
        fields={**catalog_fields(rec), "format": "vcd", **parsed,
                "derived_method": "scope and var declarations counted up to $enddefinitions; "
                                  "value changes are not read"},
        tags=["constraint", "vcd"], level=Level.PARSED, method="deterministic",
        evidence={"text_sha256": text_hash(text)},
    )
