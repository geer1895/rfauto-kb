"""Standalone S-parameter files: Touchstone, CITIfile and MDIF.

The header, the port count and the sweep of a Touchstone file come from the
shared reader (``readers/touchstone.py``); its field names are kept, so a filter
that works on a run folder works here too. This connector adds what that reader
does not keep: the comment lines as the file's own description, the frequency
range in the unit the file uses, and where each parameter's magnitude is at its
lowest and its highest. Those extremes are found by walking the recorded rows a
second time, with no interpolation, and they sit under ``derived`` next to the
sentence saying so.

Touchstone 2.0, CITIfile and MDIF are read for their structure only: the
blocks, the variables, the ports stated. A file that turns out to be none of
them is left as a catalog entry with a note rather than guessed at.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..readers.touchstone import _OPTION, TouchstoneInfo, _to_float, read_touchstone
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields
from .hdl import _searchable

MAX_MB = 64
MAX_COMMENTS = 30
MAX_ENTRIES = 64  # matrix entries whose extremes are kept, which is eight ports
MAX_BLOCKS = 50

_DERIVED = "extrema of the recorded magnitudes, no interpolation"
_DB_FROM = {
    "DB": "the dB column as written",
    "MA": "20*log10 of the recorded MA magnitude",
    "RI": "20*log10(|re+j*im|) of the recorded RI pair",
}
_TOUCHSTONE = ("s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp")
_OTHER = {"ts": "Touchstone 2.0", "cit": "CITIfile", "cta": "CITIfile", "cft": "CITIfile", "mdf": "MDIF"}
_UNITS = {"HZ", "KHZ", "MHZ", "GHZ"}
_ARRAY = re.compile(r"[SZY]\[(\d+)\s*,\s*(\d+)\]", re.IGNORECASE)
_COLUMN = re.compile(r"n(\d+)_?(\d+)[xy]|s\[(\d+)\s*,\s*(\d+)\]", re.IGNORECASE)
_BLOCK = re.compile(r"\[\s*([^\]]+?)\s*\]\s*(.*)")


def _numbers(line: str) -> list[float] | None:
    """The numbers of a data row, in the notations these files allow (``1D-3``, a comma as separator)."""
    try:
        return [_to_float(token) for token in line.replace(",", " ").split()]
    except ValueError:
        return None


def _order(ports: int) -> list[tuple[int, int, bool]]:
    """Where each recorded pair sits in the matrix, in the order the file lists them.

    A two-port file lists S11, S21, S12, S22; every other size goes along the
    matrix rows. That is how the 1.x format is laid out, not a choice made here.
    """
    places = [(0, 0), (1, 0), (0, 1), (1, 1)] if ports == 2 else [
        (row, column) for row in range(ports) for column in range(ports)
    ]
    return [(row, column, row == column) for row, column in places]


def _finite(value: float) -> Any:
    """A dB value fit for JSON. Infinity is written out, because JSON has no number for it."""
    return value if math.isfinite(value) else ("inf" if value > 0 else "-inf")


def _db(first: float, second: float, data_format: str) -> float:
    """The magnitude in dB of one recorded pair. A converted value is kept to four decimals."""
    if data_format == "DB":
        return first
    square = first * first if data_format == "MA" else first * first + second * second
    if square == 0:
        return -math.inf
    return round(10 * math.log10(square), 4) if square > 0 else math.nan


def _second_pass(text: str, info: TouchstoneInfo) -> dict:
    """What a second walk over a Touchstone 1.x file finds: comments, the frequency axis, where magnitudes peak.

    The shared reader keeps a summary and drops the rows. They are walked again
    here and not held: for every matrix entry only its extreme value is
    remembered, with the frequency it was recorded at.
    """
    ports = info.n_ports
    per_point = ports if ports >= 3 and info.columns == 2 * ports + 1 else 1  # wrapped matrices
    why = ""
    if info.data_format not in _DB_FROM:
        why = "no data format is recorded"
    elif ports * ports > MAX_ENTRIES:
        why = f"there are more than {math.isqrt(MAX_ENTRIES)} ports"
    order = [(f"{(info.parameter or 'P').lower()}{row + 1}{column + 1}", diagonal)
             for row, column, diagonal in _order(ports)]
    peak: dict[str, dict[str, float | None]] = {}
    comments: list[str] = []
    rows: list[list[float]] = []
    low = high = None
    noise_rows = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] == "!":
            if len(comments) < MAX_COMMENTS:
                comments.append(line[1:].strip()[:300])
            continue
        if line[0] == "[":
            break  # Touchstone 2.0 from here on
        numbers = _numbers(line)
        if numbers is None:
            continue  # the option line, or a stray line
        if len(numbers) == info.columns:
            rows.append(numbers)
            if len(rows) != per_point:
                continue
            frequency = rows[0][0]
            low = frequency if low is None else min(low, frequency)
            high = frequency if high is None else max(high, frequency)
            if not why:
                pairs = [value for row in rows for value in row[1:]]
                for index, (name, diagonal) in enumerate(order):
                    magnitude = _db(pairs[2 * index], pairs[2 * index + 1], info.data_format)
                    if magnitude != magnitude:
                        continue  # not a number: nothing to compare
                    at = frequency * info.freq_multiplier
                    # The first place an extreme is recorded wins. A value of minus infinity is
                    # never greater than a start of minus infinity, so the start is "nothing yet".
                    if diagonal:
                        entry = peak.setdefault(name, {"min_db": None, "f_at_min_hz": None})
                        if entry["min_db"] is None or magnitude < entry["min_db"]:
                            entry["min_db"], entry["f_at_min_hz"] = magnitude, at
                    else:
                        entry = peak.setdefault(name, {"max_db": None, "f_at_max_hz": None})
                        if entry["max_db"] is None or magnitude > entry["max_db"]:
                            entry["max_db"], entry["f_at_max_hz"] = magnitude, at
            rows = []
        elif len(numbers) in (5, 6) and low is not None:
            noise_rows += 1  # rows of another width after the sweep: where 1.x puts its noise parameters
    for entry in peak.values():
        for key in ("min_db", "max_db"):
            if key in entry:
                entry[key] = _finite(entry[key])
    return {
        "freq_range_recorded": None if low is None else {"min": low, "max": high, "unit": info.freq_unit},
        "comments": comments,
        "derived": {"has_noise_data": noise_rows > 0, "noise_rows": noise_rows, **peak},
        "derived_method": _DERIVED,
        **({"derived_omitted": f"{why}: the magnitudes were not walked"} if why else {}),
        **({} if why else {"derived_db_from": _DB_FROM[info.data_format]}),
    }


def _touchstone_two(text: str) -> dict | None:
    """The blocks of a Touchstone 2.0 file. What it states about its ports and its points is kept as stated."""
    stated: dict[str, str] = {}
    blocks, comments = [], []
    data_rows = 0
    inside = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] == "[":
            block = _BLOCK.match(line)
            if block:
                inside = block.group(1).lower()
                blocks.append(block.group(1))
                stated.setdefault(inside, block.group(2).strip())
            continue
        if line[0] == "!":
            comments.append(line[1:].strip()[:300])
        elif line[0] == "#":
            option = _OPTION.match(line)
            if option:
                unit, parameter, data_format = (word.upper() for word in option.groups()[:3])
                stated.update(freq_unit=unit, parameter=parameter, format=data_format,
                              reference_impedance_comment=option.group(4) or None)
        elif inside == "network data" and _numbers(line) is not None:
            data_rows += 1
    if "version" not in stated:
        return None
    return {
        "file_format": "touchstone_2", "version_2": True, "format_version": stated["version"],
        "n_ports": _whole(stated.get("number of ports")), "n_points": _whole(stated.get("number of frequencies")),
        **{key: stated[key] for key in ("freq_unit", "parameter", "format", "reference_impedance_comment") if key in stated},
        "blocks": blocks[:MAX_BLOCKS], "comments": comments[:MAX_COMMENTS],
        "derived": {"has_noise_data": "noise data" in (block.lower() for block in blocks), "n_data_rows": data_rows},
        "derived_method": "n_ports and n_points are what the [Number of Ports] and [Number of Frequencies] blocks "
                          "state; data rows were counted in [Network Data]; a [Noise Data] block is noise data",
    }


def _whole(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdigit() else None


def _citifile(text: str) -> dict | None:
    """The header of a CITIfile package: its name, its variables, the arrays it promises."""
    stated: dict[str, str] = {}
    variables, arrays, constants = [], [], []
    segments = data_rows = 0
    inside = listing = False
    for raw in text.splitlines():
        words = raw.split()
        if not words:
            continue
        keyword, rest = words[0].upper(), words[1:]
        if keyword == "CITIFILE":
            stated["format_version"] = " ".join(rest)
        elif keyword == "NAME":
            stated["name"] = " ".join(rest)
        elif keyword == "VAR":
            variables.append({"name": rest[0] if rest else "", "format": rest[1] if len(rest) > 1 else "",
                              "n_points": _whole(rest[2]) if len(rest) > 2 else None})
        elif keyword == "DATA":
            arrays.append({"name": rest[0] if rest else "", "format": rest[1] if len(rest) > 1 else ""})
        elif keyword == "CONSTANT":
            constants.append(" ".join(rest))
        elif keyword == "BEGIN":
            inside, segments = True, segments + 1
        elif keyword == "END":
            inside = False
        elif keyword == "VAR_LIST_BEGIN":
            listing = True
        elif keyword == "VAR_LIST_END":
            listing = False
        elif inside and not listing and _numbers(raw):
            data_rows += 1
    if "format_version" not in stated:
        return None
    indexed = [match for match in (_ARRAY.fullmatch(array["name"]) for array in arrays) if match]
    highest = max((int(number) for match in indexed for number in match.groups()), default=0)
    square = highest * highest == len(indexed)  # every S[i,j] of a full matrix is promised
    return {
        "file_format": "citifile", **stated, "variables": variables[:20], "data_arrays": arrays[:100],
        "constants": constants[:20],
        "derived": {"n_segments": segments, "n_data_rows": data_rows,
                    "n_ports": highest if highest and square else None},
        "derived_method": "segments and data rows counted in the file; ports from the highest index of the S[i,j] arrays",
    }


def _mdif(text: str) -> dict | None:
    """The blocks of an MDIF file: the variables each is set at, and the columns it holds."""
    sweeps: list[dict] = []
    variables: dict[str, str] = {}
    counted: list[int] = []
    option: dict[str, Any] = {}
    current: dict | None = None
    for raw in text.splitlines():
        words = raw.split()
        if not words:
            continue
        keyword, rest = words[0].upper().rstrip("<>"), words[1:]
        if keyword == "BEGIN":
            current = {"kind": rest[0] if rest else "", "variables": dict(variables), "columns": []}
            sweeps.append(current)
            counted.append(0)
        elif keyword == "END":
            current = None
        elif keyword == "VAR" and current is None:
            name, _, value = " ".join(rest).partition("=")
            variables[name.split("(")[0].strip()] = value.strip().strip("\"'")
        elif current is None:
            continue
        elif words[0].startswith("%"):
            current["columns"] = rest[:32]  # the format line names the columns of the rows that follow
        elif words[0].startswith("#"):
            if not option and len(rest) >= 3 and rest[0].upper() in _UNITS:
                option = {"freq_unit": rest[0].upper(), "parameter": rest[1].upper(), "format": rest[2].upper(),
                          "reference_impedance_comment": rest[4] if len(rest) > 4 and rest[3].upper() == "R" else None}
        elif words[0][0] != "!" and _numbers(raw):
            counted[-1] += 1
    if not sweeps:
        return None
    ports = None
    for sweep in sweeps:
        found = [_COLUMN.fullmatch(column) for column in sweep["columns"]]
        # n11x and n11y are one parameter written twice; s[1,1] comes alone.
        count = sum(1 for match in found if match and match.group(1)) // 2 + sum(
            1 for match in found if match and match.group(3))
        if count and math.isqrt(count) ** 2 == count:
            ports = math.isqrt(count)
            break
    return {
        "file_format": "mdif", "variables": list(variables)[:20], "sweeps": sweeps[:MAX_BLOCKS], **option,
        "derived": {"n_sweeps": len(sweeps), "rows_per_sweep": counted[:MAX_BLOCKS], "n_ports": ports},
        "derived_method": "blocks counted in the file and rows in each; ports from the square root of the "
                          "S-parameter column names",
    }


class SParamFileConnector:
    id = "sparam_file"
    version = "1"
    extensions = (*_TOUCHSTONE, *_OTHER)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_MB << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"larger than {MAX_MB} MB: registered, not parsed"
            yield draft
            return
        text = ctx.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            return
        if rec.ext in _TOUCHSTONE:
            yield _touchstone(ctx, text)
            return
        parsed = {"ts": _touchstone_two, "mdf": _mdif}.get(rec.ext, _citifile)(text)
        if parsed is None:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"not recognised as {_OTHER[rec.ext]}: registered, not parsed"
            yield draft
            return
        yield _asset(ctx, parsed)


def _touchstone(ctx: ExtractContext, text: str) -> AssetDraft:
    info = read_touchstone(ctx.file.path)
    if info.n_ports is None:  # nothing to describe: say why, unless it is laid out as 2.0 after all
        two = _touchstone_two(text) if info.version_2 else None
        if two is None:
            raise ValueError(f"Touchstone file could not be read: {'; '.join(info.issues) or 'no data'}")
        return _asset(ctx, two)
    return _asset(ctx, {**info.to_fields(), "file_format": "touchstone", **_second_pass(text, info)})


def _asset(ctx: ExtractContext, parsed: dict) -> AssetDraft:
    rec = ctx.file
    text = _searchable(rec.name, parsed)
    return AssetDraft(
        kind="s_param", title=rec.name, locator="root", text=text,
        fields={**catalog_fields(rec), **parsed},
        tags=["s_param", parsed["file_format"], rec.ext], level=Level.PARSED, method="deterministic",
        evidence={"text_sha256": text_hash(text), "derived": parsed["derived_method"]},
    )
