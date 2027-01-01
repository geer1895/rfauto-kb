"""Fabrication data: Gerber, Excellon, IPC-D-356 and ODB++.

These are the files a board leaves behind on its way to the factory: one
Gerber per layer, the drill files, the netlist the bare board is tested
against, and the ODB++ job that packs all of it. Each is read for what it
states: the format and units it declares, what it is a picture of, the
apertures and tools it uses, the components and nets it names. Nothing is
drawn from it.

What is counted up here (draws, flashes, holes, records) and the extent of the
coordinates sits under ``derived`` next to a sentence saying how it was found.
An ODB++ job is a compressed archive: it is listed in memory and never
unpacked to disk.

Gerber comments are copied from the plotter's machine and often carry a file
path from there. Paths and network addresses are left out of them, as this
library does for every file, and the asset says when that happened.
"""

from __future__ import annotations

import math
import re
import tarfile
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .archive import _decode_zip_member_name
from .catalog import catalog_fields
from .pcb import MAX_FILE_MB, MAX_NAMES, _compact, _registered, _text
from .rfauto_common import redact

MAX_COMMENTS = 100
MAX_MEMBERS = 5000  # files in an ODB++ archive; no board job has more
MAX_INFO_BYTES = 65_536
MAX_TOOLS = 5000  # tools kept apart in one drill file; a larger list is counted, not kept

_OPS = {"D01": "n_d01", "D02": "n_d02", "D03": "n_d03"}
# The two-letter code of every extended command, current and deprecated. No data block starts with one,
# which is what tells a command from the marker that closes the one before it.
_COMMANDS = frozenset(("FS", "MO", "AD", "AM", "LP", "LM", "LR", "LS", "SR", "TF", "TA", "TO", "TD", "IP", "IR",
                       "MI", "OF", "SF", "AS", "IN", "LN", "IJ", "AB"))
_FORMAT = re.compile(r"FS([LT])([AI])")
_DIGITS = re.compile(r"([XY])(\d)(\d)")
_UNITS = {"MM": "mm", "IN": "inch"}
_APERTURE = re.compile(r"ADD(\d+)([A-Za-z_.$][\w.$]*)(?:,(.*))?", re.DOTALL)
_WORD = re.compile(r"(X|Y|I|J)([+-]?[\d.]+)")
_G_CODE = re.compile(r"G(0?[123]|36|37|74|75)(?!\d)")
_FIELDS = re.compile(r'"[^"]*"|[^,]+')
_GAP = re.compile(r"\s")


def _angle_on_arc(angle: float, start: float, end: float, *, cw: bool) -> bool:
    """Return True if ``angle`` lies on the circular arc from ``start`` to ``end``.

    A zero-length sweep returns ``False``; full circles in ``G75`` mode are
    handled explicitly by the caller via ``full_circle``.
    """
    two_pi = 2.0 * math.pi
    if cw:
        sweep = (start - end) % two_pi
        delta = (start - angle) % two_pi
    else:
        sweep = (end - start) % two_pi
        delta = (angle - start) % two_pi
    if sweep <= 1e-12:
        return False
    return delta <= sweep + 1e-9


def _select_g74_center(
    prev_x: float,
    prev_y: float,
    next_x: float,
    next_y: float,
    i_abs: float,
    j_abs: float,
    *,
    cw: bool,
) -> tuple[float, float, float]:
    """Select the valid RS-274X ``G74`` single-quadrant arc center from 4 sign candidates."""
    two_pi = 2.0 * math.pi
    best: tuple[int, float, float, float, float] | None = None
    for sx, sy in ((1.0, 1.0), (1.0, -1.0), (-1.0, 1.0), (-1.0, -1.0)):
        cx = prev_x + sx * i_abs
        cy = prev_y + sy * j_abs
        r0 = math.hypot(prev_x - cx, prev_y - cy)
        r1 = math.hypot(next_x - cx, next_y - cy)
        if r0 <= 0.0 or not math.isfinite(r0) or not math.isfinite(r1):
            continue
        a0 = math.atan2(prev_y - cy, prev_x - cx)
        a1 = math.atan2(next_y - cy, next_x - cx)
        sweep = ((a0 - a1) if cw else (a1 - a0)) % two_pi
        quad_penalty = 0 if (0.0 < sweep <= 0.5 * math.pi + 1e-6) else 1
        rad_err = abs(r1 - r0)
        cand = (quad_penalty, rad_err, cx, cy, r0)
        if best is None or (cand[0], cand[1]) < (best[0], best[1]):
            best = cand
    if best is None:
        cx, cy = prev_x + i_abs, prev_y + j_abs
        return cx, cy, math.hypot(prev_x - cx, prev_y - cy)
    return best[2], best[3], best[4]


def _parse_aperture_dims_mm(template: str, modifiers: str, units: str | None) -> tuple[float | None, float | None]:
    """Parse numeric ``(width_mm, height_mm)`` for standard ``C``/``R``/``O`` Gerber apertures."""
    t_up = template.upper()
    if t_up not in ("C", "R", "O") or not modifiers:
        return None, None
    scale = 25.4 if units == "inch" else 1.0
    parts = [p.strip() for p in modifiers.split("X") if p.strip()]
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        return None, None
    if not vals or not all(math.isfinite(v) and v >= 0 for v in vals):
        return None, None
    if t_up == "C":
        d_mm = round(vals[0] * scale, 6)
        return d_mm, d_mm
    if len(vals) >= 2:
        return round(vals[0] * scale, 6), round(vals[1] * scale, 6)
    w_mm = round(vals[0] * scale, 6)
    return w_mm, None


# ------------------------------------------------------------------------- Gerber
def _blocks(text: str) -> Iterator[str]:
    """Every data block and extended command of a Gerber text, without the ``*`` that ends it.

    A line break may fall between any two characters, so the text is cut
    where a command ends and not at line ends. Inside a quoted string a ``*``
    is an ordinary character; a comment ends at its first ``*``, as the format
    says. What is left after the last ``*`` is not a command and is dropped.
    """
    buffer, quoted = "", False
    for piece in text.split("*"):
        buffer = buffer + "*" + piece if quoted else piece
        quoted = not buffer.lstrip().startswith("G04") and buffer.count('"') % 2 == 1
        if not quoted:
            yield buffer.strip()


def _closed_up(block: str) -> str:
    """A command or a data block with the line ends taken out that a plotter put inside it.

    A quoted field keeps its spaces. A comment is never passed here: its text is its text.
    """
    if not _GAP.search(block):
        return block
    parts = block.split('"')
    return '"'.join(part if index % 2 else "".join(part.split()) for index, part in enumerate(parts))


def _scaled(word: str, digits: list[int], leading: bool) -> float:
    """A coordinate word as a number of file units, with the zeros the format left out put back."""
    sign = -1 if word[0] == "-" else 1
    if "." in word:  # written with a decimal point: nothing was left out
        return sign * float(word.lstrip("+-"))
    figure = word.lstrip("+-")
    room = max(0, sum(digits) - len(figure))
    figure = "0" * room + figure if leading else figure + "0" * room
    return sign * int(figure) / 10 ** digits[1]


def _unquoted(value: str) -> str:
    value = value.strip()
    return value[1:-1] if value[:1] == '"' and value[-1:] == '"' else value


def _plain(value: str) -> str:
    """A comment or an attribute field without its quotes, its paths and its network addresses."""
    return redact(_unquoted(value))


class _Gerber:
    """What one Gerber file states, gathered command by command."""

    def __init__(self) -> None:
        self.drawn: Counter[str] = Counter()
        self.apertures: list[dict[str, Any]] = []
        self.macros: list[str] = []
        self.comments: dict[str, None] = {}
        self.functions: list[str] = []
        self.components: dict[str, None] = {}
        self.nets: dict[str, None] = {}
        self.attributes: dict[str, list[str]] = {}
        self.object_attributes: set[str] = set()
        self.format = self.mo = self.units = self.zero_omission = self.notation = None
        self.digits: dict[str, list[int]] = {}
        self.polarity = self.mirror = 0
        self.redacted = False
        self.last_op: str | None = None
        self.interp_mode = "G01"  # G01 linear, G02 CW arc, G03 CCW arc
        self.quad_mode = "G75"    # G74 single quadrant, G75 multi quadrant (RS-274X default)
        self.cur_x: float | None = None
        self.cur_y: float | None = None
        self.regions = 0
        self.bounds = [math.inf, math.inf, -math.inf, -math.inf]

    def read(self, text: str) -> None:
        in_macro = False
        for block in _blocks(text):
            if block[:1] == "%":
                if block[1:3] not in _COMMANDS:
                    # The marker that closes a command, followed by what comes next. KiCad repeats every
                    # attribute in a comment ("G04 #@! TF.FileFunction,...*%"), so it also comes with none open.
                    block = block[1:].lstrip()
                in_macro = False
            elif in_macro:
                continue  # a line of the body of an aperture macro
            if not block:
                continue
            if block[:1] == "%":
                in_macro = block.startswith("%AM")
                self.command(_closed_up(block[1:]))
            else:
                self.data(block if block.startswith("G04") else _closed_up(block))

    def command(self, body: str) -> None:
        """An extended command, without the ``%`` that wraps it."""
        code, rest = body[:2], body[2:]
        if code == "AD":
            match = _APERTURE.fullmatch(body)
            if match and len(self.apertures) < MAX_NAMES:
                self.apertures.append({"code": int(match[1]), "template": match[2],
                                       "modifiers": (match[3] or "")[:120]})
        elif code == "AM":
            self.macros.append(rest[:60])
        elif code == "FS":
            self.format = body[:80]
            if match := _FORMAT.match(body):
                self.zero_omission = "leading zeros omitted" if match[1] == "L" else "trailing zeros omitted"
                self.notation = "absolute" if match[2] == "A" else "incremental"
            self.digits = {axis: [int(width), int(fraction)] for axis, width, fraction in _DIGITS.findall(body)}
        elif code == "MO":
            self.mo, self.units = rest.strip()[:20], _UNITS.get(rest.strip())
        elif code == "LP":
            self.polarity += 1
        elif code == "LM":
            self.mirror += 1
        elif code in ("TF", "TA", "TO", "TD"):
            self.attribute(code, rest)

    def attribute(self, code: str, body: str) -> None:
        """A file (TF), aperture (TA), object (TO) or deleted (TD) attribute: ``.Name,field,field``."""
        name = body.partition(",")[0].lstrip(".")[:60]  # ".C" and ".AperFunction"; a user's own may be ".Company.Name"
        fields = [self._clean(field) for field in _FIELDS.findall(body.partition(",")[2])]
        if code == "TF":
            if len(self.attributes) < 60:
                self.attributes.setdefault(name[:60], fields[:12])
        elif code == "TA":
            self.object_attributes.add(name)
            function = ",".join(fields)[:80]
            if name == "AperFunction" and function and len(self.functions) < 60:
                if function not in self.functions:
                    self.functions.append(function)
        elif code == "TO":
            self.object_attributes.add(name)
            if fields and len(fields[0]) <= 120:  # .C or .Component, .P or .Pin, .N or .Net
                if name in ("Component", "C", "Pin", "P"):
                    self._remember(self.components, fields[0])
                elif name in ("Net", "N"):
                    self._remember(self.nets, fields[0])

    def data(self, block: str) -> None:
        """A data block: a coordinate word, a comment, an aperture selection, a mode."""
        if block.startswith("G04"):
            comment = self._clean(" ".join(block[3:].split()))
            if comment and len(self.comments) < MAX_COMMENTS:
                self.comments.setdefault(comment, None)
            return
        for gm in _G_CODE.finditer(block):
            gcode = gm.group(1).lstrip("0") or "0"
            if gcode in ("1", "2", "3"):
                self.interp_mode = f"G0{gcode}"
            elif gcode == "36":
                self.regions += 1
            elif gcode in ("74", "75"):
                self.quad_mode = f"G{gcode}"
        op = _OPS.get(block[-3:])
        if op:
            self.last_op = op
        elif block[:1] in ("X", "Y", "I", "J") and self.last_op is not None:
            op = self.last_op  # Gerber RS-274X: D01/D02/D03 are modal
        if not op:
            return
        self.drawn[op] += 1
        coords: dict[str, float] = {}
        for axis, word in _WORD.findall(block):
            digits = self.digits.get("X" if axis in ("X", "I") else "Y") or self.digits.get("X")
            if not digits:
                continue
            try:
                val = _scaled(word, digits, self.zero_omission == "leading zeros omitted")
            except (ValueError, OverflowError):
                continue
            if math.isfinite(val):
                coords[axis] = val
        prev_x = self.cur_x if self.cur_x is not None else 0.0
        prev_y = self.cur_y if self.cur_y is not None else 0.0
        if self.notation == "incremental":
            next_x = prev_x + coords.get("X", 0.0)
            next_y = prev_y + coords.get("Y", 0.0)
        else:
            next_x = coords["X"] if "X" in coords else prev_x
            next_y = coords["Y"] if "Y" in coords else prev_y
        if coords:
            if "X" in coords or self.cur_x is not None:
                self.widen(0, next_x)
            if "Y" in coords or self.cur_y is not None:
                self.widen(1, next_y)
        if op == "n_d01" and self.interp_mode in ("G02", "G03") and ("I" in coords or "J" in coords):
            i_off = coords.get("I", 0.0)
            j_off = coords.get("J", 0.0)
            cw = self.interp_mode == "G02"
            same_pt = abs(next_x - prev_x) <= 1e-12 and abs(next_y - prev_y) <= 1e-12
            if self.quad_mode == "G74" and same_pt:
                # Per RS-274X, a G74 arc with start == end is a 0-degree degenerate arc.
                self.widen(0, prev_x)
                self.widen(1, prev_y)
                radius = 0.0
                cx = prev_x
                cy = prev_y
            elif self.quad_mode == "G74":
                cx, cy, radius = _select_g74_center(
                    prev_x, prev_y, next_x, next_y, abs(i_off), abs(j_off), cw=cw
                )
            else:
                cx = prev_x + i_off
                cy = prev_y + j_off
                radius = math.hypot(prev_x - cx, prev_y - cy)
            if radius > 0.0 and math.isfinite(radius):
                self.widen(0, prev_x)
                self.widen(1, prev_y)
                a0 = math.atan2(prev_y - cy, prev_x - cx)
                a1 = math.atan2(next_y - cy, next_x - cx)
                full_circle = self.quad_mode == "G75" and same_pt
                for ang, axis, sign in (
                    (0.0, 0, 1.0),
                    (0.5 * math.pi, 1, 1.0),
                    (math.pi, 0, -1.0),
                    (-0.5 * math.pi, 1, -1.0),
                ):
                    if full_circle or _angle_on_arc(ang, a0, a1, cw=cw):
                        self.widen(axis, (cx if axis == 0 else cy) + sign * radius)
        if "X" in coords or self.notation == "incremental":
            self.cur_x = next_x
        if "Y" in coords or self.notation == "incremental":
            self.cur_y = next_y

    def widen(self, axis: int, value: float) -> None:
        if not math.isfinite(value):
            return
        low, high = axis, axis + 2
        self.bounds[low] = min(self.bounds[low], value)
        self.bounds[high] = max(self.bounds[high], value)

    def extents(self) -> dict[str, Any] | None:
        """The smallest and the largest coordinate drawn, in the units the file declares."""
        x0, y0, x1, y1 = self.bounds
        if not all(math.isfinite(v) for v in self.bounds) or x0 > x1 or y0 > y1:
            return None
        low, high = [round(x0, 4), round(y0, 4)], [round(x1, 4), round(y1, 4)]
        return {"unit": self.units, "min": low, "max": high, "size": [round(x1 - x0, 4), round(y1 - y0, 4)]}

    def _clean(self, value: str) -> str:
        """A comment or an attribute field as plain text, and a note that a path was taken out."""
        plain = _plain(value)
        self.redacted |= plain != _unquoted(value)
        return plain[:200]

    @staticmethod
    def _remember(where: dict[str, None], name: str) -> None:
        if len(where) < MAX_NAMES:
            where.setdefault(name, None)


class GerberConnector:
    id = "gerber"
    version = "2"
    extensions = (
        "gbr", "gtl", "gbl", "gts", "gbs", "gto", "gbo", "gtp", "gbp",
        "gko", "gm1", "gm2", "gm3", "g1", "g2", "g3", "g4", "g5", "g6",
        "x2", "pho", "art",
    )

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        body = ctx.read_text()
        if "\x00" in body[:8192]:
            raise ValueError("Gerber file could not be read: it holds binary data")
        scan = _Gerber()
        scan.read(body)
        if not (scan.drawn or scan.apertures or scan.format or scan.mo or scan.attributes):
            raise ValueError("Gerber file could not be read: no format, unit, aperture or coordinate command was found")
        function = scan.attributes.get("FileFunction", [])
        ap_widths_set: set[float] = set()
        ap_dims_mm: dict[str, dict[str, float]] = {}
        for ap in scan.apertures:
            w_mm, h_mm = _parse_aperture_dims_mm(ap["template"], ap["modifiers"], scan.units)
            if w_mm is not None:
                ap_widths_set.add(w_mm)
                entry_dim: dict[str, float] = {"width_mm": w_mm}
                if h_mm is not None:
                    entry_dim["height_mm"] = h_mm
                ap_dims_mm[f"D{ap['code']}"] = entry_dim
        ap_widths_mm = sorted(ap_widths_set)
        derived: dict[str, Any] = {
            "method": "draws, moves and flashes are counted from the D01, D02 and D03 words of the parsed file; polarity "
                      "and mirror changes are counted from the LP and LM commands; extents are the smallest and the "
                      "largest coordinate of those words (absolute or incremental) including G02/G03 (I, J) arc extrema, "
                      "scaled with FS and MO; aperture widths are normalized to mm from %ADD C/R/O modifiers",
            **scan.drawn, "n_polarity_changes": scan.polarity, "n_mirror_changes": scan.mirror,
            "n_apertures": len(scan.apertures), "n_macros": len(scan.macros),
            "n_regions": scan.regions,
        }
        if ap_widths_mm:
            derived["aperture_widths_mm"] = ap_widths_mm
            derived["min_aperture_width_mm"] = ap_widths_mm[0]
            derived["max_aperture_width_mm"] = ap_widths_mm[-1]
            derived["aperture_dims_mm"] = ap_dims_mm
        if scan.functions:
            derived["aperture_functions"] = list(scan.functions)
        if (extents := scan.extents()) is not None:
            derived["extents"] = extents
        fields = _compact({
            **catalog_fields(rec),
            "format": "Gerber X2" if scan.attributes else ("Gerber RS-274X" if scan.format else "Gerber RS-274D"),
            "fs": scan.format, "mo": scan.mo, "units": scan.units,
            "zero_omission": scan.zero_omission, "notation": scan.notation,
            "x_digits": scan.digits.get("X"), "y_digits": scan.digits.get("Y"),
            "file_function": function, "attributes": scan.attributes,
            "apertures": scan.apertures, "aperture_functions": scan.functions,
            "object_attributes": sorted(scan.object_attributes),
            "components": list(scan.components), "nets": list(scan.nets), "comments": list(scan.comments),
            "comments_redacted": scan.redacted or None,
            "derived": derived,
        })
        x2_meta = [
            value
            for key in ("Part", "CreationDate", "GenerationSoftware", "ProjectId")
            for value in scan.attributes.get(key, [])
            if value
        ]
        text = _text(rec.name, *function, *x2_meta, *scan.components, *scan.nets, *scan.comments)
        yield AssetDraft(
            kind="gerber", title=f"{rec.name} · {','.join(function)}"[:300] if function else rec.name,
            locator="root", text=text, fields=fields, tags=["gerber", rec.ext, *(["x2"] if scan.attributes else [])],
            level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": derived["method"]},
        )


# ----------------------------------------------------------------------- Excellon
_TOOL = re.compile(r"T(\d+)(.*)")
_DIAMETER = re.compile(r"C(\d*\.?\d+)")
_UNITS_LINE = re.compile(r"(METRIC|INCH|M71|M72)(?:,(LZ|TZ|0+\.0+))?(?:,(LZ|TZ|0+\.0+))?")
_FORMAT_LINE = re.compile(r"FILE_?FORMAT\s*[=:]\s*(\d+)\s*[:.]\s*(\d+)", re.IGNORECASE)
_TYPE_LINE = re.compile(r"^TYPE\s*=\s*([A-Z_]+)", re.IGNORECASE)
_ATTRIBUTE_LINE = re.compile(r"^TF\.(\w+)[,\s]*(.*)")
_SETTING_LINE = re.compile(r"^([A-Z][A-Z_0-9]*)\s*=\s*(.*)")
_PLATING = {"PLATED": "PLATED", "PTH": "PLATED", "NONPLATED": "NON_PLATED", "NPTH": "NON_PLATED"}


def _drill_comment(comment: str, out: dict[str, Any]) -> str | None:
    """What a ``;`` line states: the format, the plating, the attributes. Returns a plating statement, if any."""
    if match := _ATTRIBUTE_LINE.match(comment):
        name, fields = match[1], [_plain(field) for field in _FIELDS.findall(match[2])]
        if len(out["attributes"]) < 60:
            out["attributes"].setdefault(name[:60], fields[:12])
        if name == "FileFunction":
            out["file_function"] = fields
        return _PLATING.get(fields[0].upper().replace("_", "")) if fields else None
    stated = None
    if match := _TYPE_LINE.match(comment):
        stated = _PLATING.get(match[1].upper().replace("_", ""), match[1].upper())
    if match := _FORMAT_LINE.search(comment):
        out["number_format"] = f"{match[1]}:{match[2]}"
    if match := _SETTING_LINE.match(comment):
        out["header"].setdefault(match[1], match[2][:80])
    return stated


def _parse_drill_span(file_function: list[str] | None) -> dict[str, Any] | None:
    """Parse IPC/X2 ``TF.FileFunction`` blind, buried, backdrill, or through spans."""
    if not file_function:
        return None
    joined = ",".join(file_function)
    low = joined.lower()
    drill_kind = None
    for kw in ("backdrill", "blind", "buried", "pth", "npth", "mixedplating"):
        if kw in low:
            drill_kind = kw
            break
    span: dict[str, Any] = {"plating": file_function[0]}
    nums: list[int] = []
    for tok in file_function[1:]:
        if tok.strip().isdigit():
            nums.append(int(tok.strip()))
    if len(nums) >= 2:
        span["from_layer"] = nums[0]
        span["to_layer"] = nums[1]
    if drill_kind:
        span["drill_type"] = drill_kind
    if len(span) <= 1 and drill_kind is None:
        return None
    return span


def _excellon(body: str) -> dict[str, Any]:
    tools: dict[int, dict[str, Any]] = {}
    holes: Counter[int | None] = Counter()
    out: dict[str, Any] = {"header": {}, "attributes": {}}
    plating: str | None = None
    current: int | None = None
    n_slots = 0
    dropped: set[int] = set()  # tools past the cap: their holes are counted, the tools themselves are not kept
    for raw in body.splitlines():
        line = raw.strip()
        if line == "M30":
            break  # end of program: what follows belongs to no hole
        if not line:
            continue
        if line[0] == ";":
            comment = line.lstrip(";").strip().removeprefix("#@!").strip()
            if stated := _drill_comment(comment[:-2] if comment.endswith("*%") else comment, out):
                plating = stated
            continue
        if match := _TOOL.match(line):
            if number := int(match[1]):  # T0 only ends the list of tools
                if number in tools or len(tools) < MAX_TOOLS:
                    tool = tools.setdefault(number, {"tool": "T" + match[1], "diameter": None, "type": None})
                    if diameter := _DIAMETER.search(match[2]):
                        tool["diameter"] = diameter[1]
                    if plating:
                        tool["type"] = plating
                    current = number
                else:
                    dropped.add(number)
                    current = None
            continue
        if "G85" in line and line[0] in "XYG":
            n_slots += 1
            holes[current] += 1
            continue
        if line[0] in "XY":
            holes[current] += 1
            continue
        if match := _UNITS_LINE.match(line):
            out["units"] = match[1]
            for token in (match[2], match[3]):
                if not token:
                    continue
                if token in ("LZ", "TZ"):
                    out["zeros"] = token
                else:
                    out["number_format"] = token
    if not tools and not holes:
        raise ValueError("Excellon file could not be read: no tool and no hole was found")
    unit_raw = str(out.get("units") or "").upper()
    scale_mm = 25.4 if unit_raw in ("INCH", "M72") else (1.0 if unit_raw in ("METRIC", "M71") else None)
    diam_mm_set: set[float] = set()
    tool_diam_mm: dict[str, float] = {}
    for tool in tools.values():
        d_raw = tool.get("diameter")
        if d_raw is not None and scale_mm is not None:
            try:
                d_val = float(d_raw) * scale_mm
            except ValueError:
                d_val = math.nan
            if math.isfinite(d_val) and d_val > 0:
                d_mm = round(d_val, 6)
                tool_diam_mm[tool["tool"]] = d_mm
                diam_mm_set.add(d_mm)
    drill_span = _parse_drill_span(out.get("file_function"))
    if drill_span is not None:
        out["drill_span"] = drill_span
    numbered = sorted(number for number in holes if number is not None)
    hits = {tools[number]["tool"]: holes[number] for number in numbered if number in tools}
    if holes[None]:
        hits["(before any tool is selected)"] = holes[None]
    out["tools"] = [tools[number] for number in sorted(tools)][:MAX_NAMES]
    out["type"] = plating
    out["derived"] = {
        "method": "hits count the coordinate lines written after each tool selection, up to M30; G85 slots are "
                  "counted in n_slots and once in hits; diameter_mm respects METRIC/M71 vs INCH/M72",
        "n_hits": sum(holes.values()), "n_slots": n_slots, "hits": hits,
        **({"drill_diameters_mm": sorted(diam_mm_set), "tool_diameters_mm": tool_diam_mm} if diam_mm_set else {}),
        **({"drill_span": drill_span} if drill_span is not None else {}),
        **({"tools_omitted": len(dropped)} if dropped else {}),
    }
    return out


class ExcellonConnector:
    id = "excellon"
    version = "2"
    extensions = ("drl", "xln", "exc", "ncd")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        body = ctx.read_text()
        if "\x00" in body[:8192]:
            raise ValueError("Excellon file could not be read: it holds binary data")
        stated = _excellon(body)
        fields = _compact({**catalog_fields(rec), "format": "Excellon", **stated})
        text = _text(rec.name, *(f"{tool['tool']} {tool['diameter'] or ''}".strip() for tool in stated["tools"]),
                     *stated.get("file_function", []), *stated["attributes"].get("GenerationSoftware", []),
                     *stated["header"].values())
        yield AssetDraft(
            kind="drill", title=f"{rec.name} · {stated['type']}" if stated["type"] else rec.name, locator="root",
            text=text, fields=fields, tags=["drill", rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": stated["derived"]["method"]},
        )


# ---------------------------------------------------------------------- IPC-D-356
_KNOWN = frozenset("039CPQNDV")  # the characters an IPC-D-356 record starts with
_TESTED = frozenset("NDV")  # test records that are not "3" records (P lines are parameters)
_PINS = ("317", "327", "367")  # a through-hole pin, an SMD pad, a non-plated hole
_ALIAS = re.compile(r"NNAME\d+")
_PARAMETER = re.compile(r"[A-Z][A-Z_]*")
MAX_DISTINCT = 100_000  # nets and references kept apart; beyond this the counts say "at least"


def _ipc356(body: str) -> dict[str, Any]:
    records: Counter[str] = Counter()
    parameters: dict[str, str] = {}
    aliases: dict[str, str] = {}
    nets: dict[str, None] = {}
    references: dict[str, None] = {}
    pins = 0
    frozen = False  # a name was left out because the cap was reached: the counts are lower bounds
    for raw in body.splitlines():
        line = raw.rstrip()
        if not line or line[0] not in _KNOWN:
            continue
        kind = line[0]
        if kind == "0":
            continue  # the rest of a record too long for one line
        records[line[:3] if kind == "3" else kind] += 1
        if kind in ("C", "P"):  # comment or parameter ("P  JOB demo"): never a test point or net
            name, _, value = line[2:].strip().partition(" ")
            if _ALIAS.fullmatch(name) and len(aliases) < MAX_NAMES:
                aliases[name] = value.strip()[:120]
                continue
            if kind == "P" and _PARAMETER.fullmatch(name):
                if len(parameters) < 40:
                    parameters[name] = value.strip()[:200]
                continue
            if kind == "C":
                continue
            # Non-parameter "P" line (alternate pin-test dialect): count as test point without guessing nets.
            pins += 1
            continue
        # A test record. The net name is written in columns 4-17; more than one word there means the
        # record is laid out some other way, and the name is left out rather than guessed.
        if kind == "3" or kind in _TESTED:
            net = line[3:17].strip()
            if net and net != "N/C" and len(net.split()) == 1:
                if len(nets) < MAX_DISTINCT:
                    nets.setdefault(aliases.get(net, net), None)
                else:
                    frozen = True
            if kind == "3" and line[:3] in _PINS:
                reference = line[20:26].strip()  # columns 21-26; "VIA" stands where a part would
                if reference and reference != "VIA":
                    if len(references) < MAX_DISTINCT:
                        references.setdefault(reference, None)
                    else:
                        frozen = True
    if not records:
        raise ValueError("IPC-D-356 file could not be read: no record was found")
    return {
        "format": "IPC-D-356", "job": parameters.get("JOB"), "parameters": parameters,
        "nets": list(nets)[:MAX_NAMES], "references": list(references)[:MAX_NAMES],
        "derived": {
            "method": "records are counted by the characters they start with; nets and references are read from "
                      "columns 4-17 and 21-26 of the test records; n_test_points counts the 317, 327 and 367 records "
                      "plus non-parameter P test-point records (P parameter lines excluded)"
                      + ("; n_nets and n_references are lower bounds: the file names more than the reader keeps apart"
                         if frozen else ""),
            "n_test_points": pins + sum(records[key] for key in _PINS),
            "n_nets": len(nets), "n_references": len(references), "records": dict(records.most_common(40)),
        },
    }


class Ipc356Connector:
    id = "ipc356"
    version = "2"
    extensions = ("ipc356",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        body = ctx.read_text()
        if "\x00" in body[:8192]:
            raise ValueError("IPC-D-356 file could not be read: it holds binary data")
        fields = _compact({**catalog_fields(rec), **_ipc356(body)})
        text = _text(rec.name, *fields.get("parameters", {}).values(), *fields.get("references", []),
                     *fields.get("nets", []))
        yield AssetDraft(
            kind="pcb", title=rec.name, locator="root", text=text, fields=fields, tags=["pcb", "netlist", rec.ext],
            level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": fields["derived"]["method"]},
        )


# -------------------------------------------------------------------------- ODB++
class _TooMany(Exception):
    """An archive with more files than any board job has."""


class _NotAnArchive(Exception):
    """Neither a tar archive nor a zip archive."""


def _parts(name: str) -> list[str]:
    return [part for part in name.replace("\\", "/").split("/") if part and part != "."]


def _parse_odb_matrix(raw: bytes | None) -> list[dict[str, Any]]:
    """Parse ODB++ ``matrix/matrix`` LAYER blocks (streamed in memory, <= 64 KB)."""
    if not raw:
        return []
    layers: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    from ..textutil import decode_touchstone_bytes

    for line in decode_touchstone_bytes(raw).splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.upper().startswith("LAYER") and "{" in s:
            current = {}
            continue
        if s == "}" and current is not None:
            if current.get("name"):
                layers.append(current)
            current = None
            if len(layers) >= MAX_NAMES:
                break
            continue
        if current is not None and "=" in s:
            k, _, v = s.partition("=")
            key = k.strip().upper()
            val = v.strip().strip('"')
            if key == "NAME":
                current["name"] = val[:120]
            elif key == "CONTEXT":
                current["context"] = val.upper()[:40]
            elif key == "TYPE":
                current["type"] = val.upper()[:40]
            elif key == "POLARITY":
                current["polarity"] = val.upper()[:20]
            elif key in ("THICKNESS", "DIELECTRIC_THICKNESS", "DIELECTRIC_CONSTANT"):
                try:
                    num = float(val)
                    if math.isfinite(num):
                        current[key.lower()] = num
                except ValueError:
                    pass
    return layers


def _is_odb_matrix_path(parts: list[str]) -> bool:
    return (
        parts[-2:] == ["matrix", "matrix"]
        or (len(parts) >= 4 and parts[-4] == "steps" and parts[-2:] == ["matrix", "matrix"])
    )


def _zip(path: Path) -> tuple[list[str], bytes | None, bytes | None]:
    with zipfile.ZipFile(path) as archive:
        names: list[str] = []
        info = None
        matrix = None
        for item in archive.infolist():
            if item.is_dir():
                continue
            if len(names) >= MAX_MEMBERS:
                raise _TooMany  # counted while listing: a hostile archive is cut off, not walked to the end
            member_name = _decode_zip_member_name(item)
            names.append(member_name)
            parts = _parts(member_name)
            if info is None and parts[-2:] == ["misc", "info"]:
                info = item
            elif matrix is None and _is_odb_matrix_path(parts):
                matrix = item
        info_bytes = None
        if info is not None:
            with archive.open(info) as stream:
                info_bytes = stream.read(MAX_INFO_BYTES)
        matrix_bytes = None
        if matrix is not None:
            with archive.open(matrix) as stream:
                matrix_bytes = stream.read(MAX_INFO_BYTES)
        return names, info_bytes, matrix_bytes


def _odb(path: Path) -> tuple[list[str], bytes | None, bytes | None]:
    """The file members of an ODB++ archive and the bytes of its ``misc/info`` & ``matrix/matrix``.

    The archive is read straight from the file and only in memory: nothing is
    unpacked. It is a tar, compressed or not, or else a zip.
    """
    try:
        archive = tarfile.open(path, mode="r:*")
    except tarfile.TarError:
        try:
            return _zip(path)
        except zipfile.BadZipFile as exc:
            raise _NotAnArchive from exc
    names: list[str] = []
    info = None
    matrix = None
    with archive:
        for member in archive:
            if not member.isfile():
                continue
            if len(names) >= MAX_MEMBERS:
                raise _TooMany
            names.append(member.name)
            parts = _parts(member.name)
            if info is None and parts[-2:] == ["misc", "info"]:
                extracted = archive.extractfile(member)
                if extracted is not None:
                    with extracted:
                        info = extracted.read(MAX_INFO_BYTES)
            elif matrix is None and _is_odb_matrix_path(parts):
                extracted = archive.extractfile(member)
                if extracted is not None:
                    with extracted:
                        matrix = extracted.read(MAX_INFO_BYTES)
    return names, info, matrix


def _job(names: list[str], info: bytes | None, matrix: bytes | None = None) -> dict[str, Any]:
    steps: dict[str, dict[str, Any]] = {}
    folders = data_files = 0
    for name in names:
        parts = _parts(name)
        if "steps" not in parts:
            continue  # the job's symbols, fonts and input live beside the steps
        index = parts.index("steps")
        rest = parts[index + 2:]
        if index + 1 >= len(parts):
            continue
        step = steps.setdefault(parts[index + 1], {"name": parts[index + 1], "layers": []})
        if rest[:1] == ["layers"] and len(rest) > 1:
            folders += 1 if rest[1] not in step["layers"] else 0
            if rest[1] not in step["layers"] and len(step["layers"]) < MAX_NAMES:
                step["layers"].append(rest[1])
        elif rest == ["eda", "data"]:
            step["eda_data"] = True
            data_files += 1
        elif rest == ["profile"]:
            step["profile"] = True
    stated: dict[str, str] = {}
    from ..textutil import decode_touchstone_bytes

    for line in decode_touchstone_bytes(info).splitlines() if info is not None else ():
        words = line.split(None, 1)
        if not words:
            continue
        if not stated and words[0] == "ODB++":  # the first line says what the file is: "ODB++ Job 1.1"
            stated["header"] = " ".join(words)[:80]
        elif len(stated) < 40:
            stated.setdefault(words[0], words[1].strip()[:80] if len(words) > 1 else "")
    matrix_layers = _parse_odb_matrix(matrix)
    board_layers = [ly for ly in matrix_layers if ly.get("context") == "BOARD"]
    dielectric_thicknesses = [
        {"name": ly["name"], "thickness": ly.get("dielectric_thickness", ly.get("thickness"))}
        for ly in board_layers
        if ly.get("type") == "DIELECTRIC"
        and (ly.get("dielectric_thickness") is not None or ly.get("thickness") is not None)
    ]
    layer_types = dict(Counter(ly.get("type", "") for ly in board_layers if ly.get("type")))
    derived: dict[str, Any] = {
        "method": "steps, layer folders and eda/data files are counted from the paths of the files inside the "
                  "archive; matrix/matrix LAYER blocks (<= 64 KB) are streamed in memory without unpacking",
        "n_members": len(names), "n_steps": len(steps), "n_layer_folders": folders, "n_eda_data": data_files,
    }
    if matrix_layers:
        derived["n_matrix_layers"] = len(matrix_layers)
        derived["n_board_layers"] = len(board_layers)
        if layer_types:
            derived["board_layer_types"] = layer_types
        if dielectric_thicknesses:
            derived["dielectric_thicknesses"] = dielectric_thicknesses
    out: dict[str, Any] = {
        "format": "ODB++", "job": stated.get("JOB"), "units": stated.get("UNITS"), "info": stated,
        "steps": list(steps.values())[:100],
        "derived": derived,
    }
    if matrix_layers:
        out["matrix_layers"] = matrix_layers
    return out


class OdbConnector:
    id = "odb"
    version = "3"
    extensions = ("odb",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        try:
            names, info, matrix = _odb(rec.path)
        except _TooMany:
            yield _registered(rec, f"more than {MAX_MEMBERS} files: registered, not parsed")
            return
        except _NotAnArchive:
            raise ValueError("ODB++ file could not be read: neither a tar archive nor a zip archive") from None
        except Exception as exc:
            raise ValueError(f"ODB++ file could not be read: {type(exc).__name__}: {str(exc)[:120]}") from exc
        if not names:
            raise ValueError("ODB++ file could not be read: the archive holds no file")
        fields = _compact({**catalog_fields(rec), **_job(names, info, matrix)})
        text = _text(rec.name, fields.get("job"), *([fields["units"]] if fields.get("units") else []),
                     *(step["name"] for step in fields.get("steps", ())),
                     *(layer for step in fields.get("steps", ()) for layer in step["layers"]),
                     *(str(ly.get("name") or "") for ly in fields.get("matrix_layers") or ()))
        yield AssetDraft(
            kind="pcb", title=rec.name, locator="root", text=text, fields=fields, tags=["pcb", "odb++", rec.ext],
            level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": fields["derived"]["method"]},
        )
