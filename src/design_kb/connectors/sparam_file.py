"""Standalone S-parameter files: Touchstone, CITIfile and MDIF.

The header, the port count and the sweep of a Touchstone 1.x file come from the
shared reader (``readers/touchstone.py``); its field names are kept, so a filter
that works on a run folder works here too. This connector adds what that reader
does not keep: the comment lines as the file's own description, the frequency
range in the unit the file uses, and where each parameter's magnitude is at its
lowest and its highest. Those extremes are found by walking the recorded rows a
second time, with no interpolation, and they sit under ``derived`` next to the
sentence saying so.

Touchstone 2.0, CITIfile and MDIF are read the same way: what their headers
state is kept as stated, and the data rows they hold are assembled into
frequency points — the same walk for every format — and read for the quality
numbers under ``derived``: the span each reflection spends at or below -10 dB,
how far the file sits from reciprocity, and, when a phase is recorded and a
full square matrix stands at every point and numpy is installed, the largest
singular value the matrix reaches. Every one of these is computed from the
recorded pairs alone, and each says how. A file that turns out to be none of
these formats is left as a catalog entry with a note rather than guessed at.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..readers.sparams_csv import read_sparams_csv
from ..readers.touchstone import (
    _FREQ_MULTIPLIER,
    _OPTION,
    TouchstoneInfo,
    _to_float,
    read_touchstone,
)
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields
from .hdl import _searchable

MAX_MB = 64
MAX_COMMENTS = 30
MAX_ENTRIES = 64  # matrix entries whose extremes are kept, which is eight ports
MAX_BLOCKS = 50
MAX_SVD_POINTS = 50_000  # singular values are computed for at most this many points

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
_N_COLUMN = re.compile(r"n(\d+)_?(\d+)([xy])", re.IGNORECASE)
_BLOCK = re.compile(r"\[\s*([^\]]+?)\s*\]\s*(.*)")
_NUMBER_PREFIX = re.compile(r"[-+0-9.EeDd]+")  # a CITIfile VAR_LIST value carries its unit behind it


def _numpy():
    """numpy, when it is installed; the singular values are the only numbers that need it."""
    try:
        return import_module("numpy")
    except ImportError:
        return None


def _numbers(line: str) -> list[float] | None:
    """The numbers of a data row, in the notations these files allow (``1D-3``, a comma as separator)."""
    try:
        return [_to_float(token) for token in line.replace(",", " ").split()]
    except ValueError:
        return None


def _option_of(line: str) -> dict[str, Any] | None:
    """What the ``#`` option line states, as the shared reader reads it."""
    option = _OPTION.match(line.strip())
    if not option:
        return None
    unit, parameter, data_format = (word.upper() for word in option.groups()[:3])
    return {"freq_unit": unit, "parameter": parameter, "format": data_format,
            "reference_impedance_comment": option.group(4) or None}


def _order(ports: int) -> list[tuple[int, int, bool]]:
    """Where each recorded pair sits in the matrix, in the order the file lists them.

    A two-port file lists S11, S21, S12, S22; every other size goes along the
    matrix rows. That is how the 1.x format is laid out, not a choice made here.
    """
    places = [(0, 0), (1, 0), (0, 1), (1, 1)] if ports == 2 else [
        (row, column) for row in range(ports) for column in range(ports)
    ]
    return [(row, column, row == column) for row, column in places]


def _names_of(ports: int) -> list[str]:
    return [f"s{row + 1}{column + 1}" for row, column, _diagonal in _order(ports)]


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


def _complex(first: float, second: float, data_format: str) -> complex | None:
    """The recorded pair as a complex number; None when the format records no phase."""
    if data_format == "RI":
        return complex(first, second)
    if data_format == "MA":
        return first * complex(math.cos(math.radians(second)), math.sin(math.radians(second)))
    return None


class _Quality:
    """The quality numbers of one sweep, updated point by point as the rows are walked.

    Nothing is held across the points but the running answers: the first and
    last frequency where each reflection sits at or below -10 dB, the largest
    distance to reciprocity, the largest singular value. All three are derived
    from the recorded pairs alone; no value is interpolated or filled in.
    """

    def __init__(self, data_format: str | None, parameter: str | None, np: Any) -> None:
        self.fmt = (data_format or "").upper()
        self.parameter = (parameter or "").upper()
        self.np = np
        self.omitted = ""
        if not self.fmt:
            self.omitted = "the option line states no data format"
        elif self.parameter != "S":
            self.omitted = "quality is computed for S parameters only"
        self.band: dict[str, list[float]] = {}  # name -> [first Hz, last Hz] at or below -10 dB
        self.recip: tuple[float, float] | None = None  # (deviation in dB, frequency)
        self.recip_mag = False  # magnitudes only: the file states no phase
        self.sigma: tuple[float, float] | None = None  # (largest singular value, frequency)
        self.sigma_points = 0
        self.square = True  # stays true only while every point is a full square matrix

    def add(self, frequency: float, names: list[str], pairs: list[tuple[float, float]]) -> None:
        if self.omitted:
            return
        values = dict(zip(names, pairs, strict=True))
        for name, (first, second) in values.items():
            if len(name) == 3 and name[1] == name[2]:  # sKK, a reflection
                magnitude = _db(first, second, self.fmt)
                if magnitude != magnitude or magnitude > -10:
                    continue
                span = self.band.get(name)
                if span is None:
                    self.band[name] = [frequency, frequency]
                else:
                    span[0], span[1] = min(span[0], frequency), max(span[1], frequency)
        for first_name in values:
            other = first_name[0] + first_name[2] + first_name[1]  # sij beside sji
            if first_name[1] >= first_name[2] or other not in values:
                continue
            one, two = values[first_name], values[other]
            if self.fmt in ("MA", "RI"):
                complex_one, complex_two = _complex(*one, self.fmt), _complex(*two, self.fmt)
                if complex_one is None or complex_two is None:
                    continue
                difference = abs(complex_one - complex_two)
                deviation = round(20 * math.log10(difference), 4) if difference else -math.inf
            else:
                deviation = round(abs(_db(*one, self.fmt) - _db(*two, self.fmt)), 4)
                self.recip_mag = True
            if self.recip is None or deviation > self.recip[0]:
                self.recip = (deviation, frequency)
        size = math.isqrt(len(values))
        if self.fmt not in ("MA", "RI") or size * size != len(values):
            self.square = False
            return
        if self.np is None or self.sigma_points >= MAX_SVD_POINTS:
            return
        matrix = []
        finite = True
        for row in range(size):
            line = []
            for column in range(size):
                value = _complex(*values[f"s{row + 1}{column + 1}"], self.fmt)
                if value is None or not (math.isfinite(value.real) and math.isfinite(value.imag)):
                    finite = False
                line.append(value if value is not None else 0j)
            matrix.append(line)
        if not finite:
            return
        try:
            largest = float(self.np.linalg.svd(self.np.array(matrix, dtype=complex), compute_uv=False)[0])
        except Exception:
            return
        self.sigma_points += 1
        if math.isfinite(largest) and (self.sigma is None or largest > self.sigma[0]):
            self.sigma = (largest, frequency)

    def result(self) -> tuple[dict[str, Any], str, str]:
        """(the quality numbers, the sentence saying how they were found, why there are none)."""
        if self.omitted:
            return {}, "", self.omitted
        quality: dict[str, Any] = {}
        for name, (low, high) in self.band.items():
            quality[f"{name}_bw_10db"] = {"low_hz": low, "high_hz": high,
                                          "span_hz": round(high - low, 6)}
        if self.recip is not None:
            deviation, at = self.recip
            key = "reciprocity_dev_mag_db" if self.recip_mag else "reciprocity_dev_db"
            quality[key] = _finite(deviation)
            quality["reciprocity_at_hz"] = at
        if self.sigma is not None:
            quality["max_singular_value"] = round(self.sigma[0], 6)
            quality["max_sv_at_hz"] = self.sigma[1]
        return quality, self._method(), ""

    def _method(self) -> str:
        parts = ["the -10 dB bandwidth of a reflection is the span from the first to the last "
                 "recorded frequency at or below -10 dB, with no contiguity check"]
        if self.recip is not None:
            if self.recip_mag:
                parts.append("reciprocity deviation is the largest |dB(Sij) - dB(Sji)| over the "
                             "recorded points, magnitudes only because the file states no phase")
            else:
                parts.append("reciprocity deviation is the largest 20*log10(|Sij - Sji|) over the "
                             "recorded points")
        if self.sigma is not None:
            parts.append("the largest singular value of the recorded square matrix at each point "
                         "was computed with numpy; above 1 the matrix is not passive"
                         + (f", computed for the first {MAX_SVD_POINTS:,} points only"
                            if self.sigma_points >= MAX_SVD_POINTS else ""))
        elif self.fmt == "DB":
            parts.append("no singular values: the file states no phase")
        elif self.np is None:
            parts.append("no singular values: numpy is not installed")
        elif not self.square:
            parts.append("no singular values: the matrix is not a full square at every recorded point")
        return "; ".join(parts) + "; nothing is interpolated"


def _second_pass(text: str, info: TouchstoneInfo, np: Any) -> dict:
    """What a second walk over a Touchstone 1.x file finds: comments, the frequency axis, quality.

    The shared reader keeps a summary and drops the rows. They are walked again
    here and not held: for every matrix entry only its extreme value is
    remembered, and the quality answers update in place.
    """
    ports = info.n_ports
    per_point = ports if ports >= 3 and info.columns == 2 * ports + 1 else 1  # wrapped matrices
    why = ""
    if info.data_format not in _DB_FROM:
        why = "no data format is recorded"
    elif ports * ports > MAX_ENTRIES:
        why = f"there are more than {math.isqrt(MAX_ENTRIES)} ports"
    names = _names_of(ports)
    order = list(zip(names, (row == column for row, column, _diagonal in _order(ports)), strict=True))
    quality = _Quality(info.data_format, info.parameter, np)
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
                at = frequency * info.freq_multiplier
                quality.add(at, names, list(zip(pairs[::2], pairs[1::2], strict=True)))
                for index, (name, diagonal) in enumerate(order):
                    magnitude = _db(pairs[2 * index], pairs[2 * index + 1], info.data_format)
                    if magnitude != magnitude:
                        continue  # not a number: nothing to compare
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
    derived: dict[str, Any] = {"has_noise_data": noise_rows > 0, "noise_rows": noise_rows, **peak}
    if not why:
        numbers, method, omitted = quality.result()
        if numbers:
            derived["quality"] = numbers
            derived["quality_method"] = method
        elif omitted:
            derived["quality_omitted"] = omitted
    return {
        "freq_range_recorded": None if low is None else {"min": low, "max": high, "unit": info.freq_unit},
        "comments": comments,
        "derived": derived,
        "derived_method": _DERIVED,
        **({"derived_omitted": f"{why}: the magnitudes were not walked"} if why else {}),
        **({} if why else {"derived_db_from": _DB_FROM[info.data_format]}),
    }


def _touchstone_two(text: str, np: Any) -> dict | None:
    """A Touchstone 2.0 file: the blocks it states, and its network data walked like 1.x data.

    What the keyword blocks state is kept as written. The rows of
    ``[Network Data]`` are assembled into frequency points the way the 1.x
    layout wraps them, so the same quality numbers come out. A sparse matrix is
    counted, not assembled: with entries missing, no sum over the matrix would
    be a recorded fact.
    """
    stated: dict[str, str] = {}
    blocks, comments = [], []
    network: list[list[float]] = []
    noise_rows = 0
    inside = ""
    option: dict[str, Any] = {}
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
            option = _option_of(line) or option
        elif inside == "network data":
            numbers = _numbers(line)
            if numbers is not None:
                network.append(numbers)
        elif inside == "noise data" and _numbers(line) is not None:
            noise_rows += 1
    if "version" not in stated:
        return None
    ports = _whole(stated.get("number of ports"))
    sparse = stated.get("matrix format", "").lower().startswith("sparse")
    derived: dict[str, Any] = {
        "has_noise_data": "noise data" in (block.lower() for block in blocks) or noise_rows > 0,
        "n_data_rows": len(network),
        "n_noise_rows": noise_rows,
    }
    fields: dict[str, Any] = {
        "file_format": "touchstone_2", "version_2": True, "format_version": stated["version"],
        "n_ports": ports, "n_points": _whole(stated.get("number of frequencies")),
        "blocks": blocks[:MAX_BLOCKS], "comments": comments[:MAX_COMMENTS],
    }
    fields.update({key: value for key, value in option.items() if value is not None})
    how = ("n_ports and n_points are what the [Number of Ports] and [Number of Frequencies] blocks "
           "state; data rows were counted in [Network Data]; a [Noise Data] block is noise data")
    reference = _numbers(stated.get("reference", ""))
    if reference:
        fields["reference_impedances"] = [round(value, 6) for value in reference[:64]]
    if stated.get("matrix format"):
        fields["matrix_format"] = stated["matrix format"][:40]
    if stated.get("port order"):
        fields["port_order"] = stated["port order"][:200]
    if ports and network and not sparse:
        per_row = len(network[0])
        lines_per_point = 1 if per_row == 2 * ports * ports + 1 else (
            ports if ports >= 3 and per_row == 2 * ports + 1 else 0)
        if lines_per_point:
            multiplier = _FREQ_MULTIPLIER.get(fields.get("freq_unit") or "", 1.0)
            quality = _Quality(option.get("format"), option.get("parameter"), np)
            names = _names_of(ports)
            low = high = None
            points = 0
            for start in range(0, len(network) - lines_per_point + 1, lines_per_point):
                group = network[start:start + lines_per_point]
                if any(len(row) != per_row for row in group):
                    continue
                points += 1
                frequency = group[0][0] * multiplier
                low = frequency if low is None else min(low, frequency)
                high = frequency if high is None else max(high, frequency)
                pairs = [value for row in group for value in row[1:]]
                quality.add(frequency, names, list(zip(pairs[::2], pairs[1::2], strict=True)))
            if points:
                fields["n_points_recorded"] = points
                fields["f_min_hz"] = low
                fields["f_max_hz"] = high
                fields["freq_range_recorded"] = {"min": low / multiplier, "max": high / multiplier,
                                                 "unit": fields.get("freq_unit")}
                numbers, method, omitted = quality.result()
                if numbers:
                    derived["quality"] = numbers
                    derived["quality_method"] = method
                elif omitted:
                    derived["quality_omitted"] = omitted
                how += ("; the rows of [Network Data] were assembled into points and walked like "
                        "1.x data")
    elif sparse:
        derived["quality_omitted"] = ("the [Matrix Format] block states a sparse matrix: entries "
                                      "are counted, not assembled")
    fields["derived"] = derived
    fields["derived_method"] = how
    return fields


def _whole(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdigit() else None


_CITI_PAIRS = {"RI": "RI", "MAI": "MA"}  # the array formats that hold a complex pair


def _var_values(raw: str) -> list[tuple[float, str]]:
    """The numbers of a VAR_LIST line, each with the unit suffix it carries (``0GHZ``)."""
    out: list[tuple[float, str]] = []
    for token in raw.replace(",", " ").split():
        match = _NUMBER_PREFIX.match(token)
        if not match:
            continue
        try:
            out.append((_to_float(match.group(0)), token[match.end():].strip().upper()))
        except ValueError:
            continue
    return out


def _citifile(text: str, np: Any) -> dict | None:
    """A CITIfile package: its header as stated, and its data segments read pair by pair.

    Each line of a ``BEGIN``/``END`` segment holds the values of all declared
    arrays at one setting of the independent variable, complex arrays taking a
    real and an imaginary part. When the rows line up with the arrays and the
    variable's values are listed, the segments are walked for the same quality
    numbers as a Touchstone sweep.
    """
    stated: dict[str, str] = {}
    variables, arrays, constants = [], [], []
    var_list: list[tuple[float, str]] = []
    segments: list[list[list[float]]] = []
    inside = listing = False
    data_rows = 0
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
            inside = True
            segments.append([])
        elif keyword == "END":
            inside = False
        elif keyword == "VAR_LIST_BEGIN":
            listing = True
        elif keyword == "VAR_LIST_END":
            listing = False
        elif listing:
            var_list.extend(_var_values(raw))
        elif inside:
            numbers = _numbers(raw)
            if numbers is not None:
                segments[-1].append(numbers)
                data_rows += 1
    if "format_version" not in stated:
        return None
    indexed = [match for match in (_ARRAY.fullmatch(array["name"]) for array in arrays) if match]
    highest = max((int(number) for match in indexed for number in match.groups()), default=0)
    square = highest * highest == len(indexed)  # every S[i,j] of a full matrix is promised
    derived: dict[str, Any] = {
        "n_segments": len(segments), "n_data_rows": data_rows,
        "n_ports": highest if highest and square else None,
    }
    fields: dict[str, Any] = {
        "file_format": "citifile", **stated, "variables": variables[:20], "data_arrays": arrays[:100],
        "constants": constants[:20],
        "derived_method": "segments and data rows counted in the file; ports from the highest index "
                          "of the S[i,j] arrays",
    }
    _read_citi_points(fields, derived, arrays, segments, var_list, np)
    fields["derived"] = derived
    return fields


def _read_citi_points(fields: dict[str, Any], derived: dict[str, Any], arrays: list[dict[str, Any]],
                      segments: list[list[list[float]]], var_list: list[tuple[float, str]],
                      np: Any) -> None:
    """Walk the segments of a CITIfile whose rows line up with its declared arrays."""
    if not arrays or not segments:
        return
    formats = [_CITI_PAIRS.get(str(array["format"]).upper()) for array in arrays]
    width = sum(2 if format else 1 for format in formats)
    rows = [row for segment in segments for row in segment]
    if width < 2 or not rows or any(len(row) != width for row in rows):
        return
    names = []
    for array in arrays:
        match = _ARRAY.fullmatch(str(array["name"]))
        names.append(f"s{match.group(1)}{match.group(2)}" if match else "")
    unit = next((suffix for _value, suffix in var_list if suffix in _UNITS), "")
    if var_list:
        fields["freq_range_recorded"] = {
            "min": min(value for value, _suffix in var_list),
            "max": max(value for value, _suffix in var_list),
            "unit": unit or None,
        }
    if len(var_list) != len(rows) or not unit:
        derived["quality_omitted"] = ("the independent variable's values do not line up with the "
                                      "rows, or carry no frequency unit")
        return
    multiplier = _FREQ_MULTIPLIER[unit]
    quality = _Quality(formats[0], "S", np)
    for at, row in zip(var_list, rows, strict=True):
        cursor, values = 0, {}
        for name, format in zip(names, formats, strict=True):
            if not name or not format:  # an array of another shape takes its place in the row
                cursor += 2 if format else 1
                continue
            values[name] = (row[cursor], row[cursor + 1])
            cursor += 2
        quality.add(at[0] * multiplier, list(values), list(values.values()))
    numbers, method, omitted = quality.result()
    derived["points_read"] = len(rows)
    if numbers:
        derived["quality"] = numbers
        derived["quality_method"] = method
    elif omitted:
        derived["quality_omitted"] = omitted


def _mdif(text: str, np: Any) -> dict | None:
    """The blocks of an MDIF file: the variables each is set at, the columns it holds, its rows.

    The first ``BEGIN ACDATA`` block whose columns name a frequency and a full
    set of S-parameters is walked for the same quality numbers as a Touchstone
    sweep, in the format the option line nearest it states.
    """
    sweeps: list[dict] = []
    variables: dict[str, str] = {}
    counted: list[int] = []
    rows_per_sweep: list[list[list[float]]] = []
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
            rows_per_sweep.append([])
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
                option = {"freq_unit": rest[0].upper(), "parameter": rest[1].upper(),
                          "format": rest[2].upper(),
                          "reference_impedance_comment": rest[4] if len(rest) > 4 and rest[3].upper() == "R"
                          else None}
        elif words[0][0] != "!" and _numbers(raw):
            counted[-1] += 1
            if len(rows_per_sweep[-1]) < 5000:
                rows_per_sweep[-1].append(_numbers(raw))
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
    derived: dict[str, Any] = {
        "n_sweeps": len(sweeps), "rows_per_sweep": counted[:MAX_BLOCKS], "n_ports": ports,
    }
    fields: dict[str, Any] = {
        "file_format": "mdif", "variables": list(variables)[:20], "sweeps": sweeps[:MAX_BLOCKS],
    }
    if option:
        fields.update({key: value for key, value in option.items() if value is not None})
    walked = _read_mdif_points(fields, derived, sweeps, rows_per_sweep, option, np)
    fields["derived"] = derived
    fields["derived_method"] = ("blocks counted in the file and rows in each; ports from the square "
                                "root of the S-parameter column names"
                                + ("; the first ACDATA sweep was walked like a Touchstone sweep"
                                   if "quality" in derived or derived.get("quality_omitted") else "")
                                + (f"; {walked}" if walked else ""))
    return fields


def _read_mdif_points(fields: dict[str, Any], derived: dict[str, Any], sweeps: list[dict],
                      rows_per_sweep: list[list[list[float]]], option: dict[str, Any],
                      np: Any) -> str | None:
    """Walk the first ACDATA block whose columns name a frequency and a full set of S-parameters.

    Returns a note about the format line when the walk had to read around how it
    was written, or None.
    """
    if not option or option.get("freq_unit") not in _FREQ_MULTIPLIER:
        derived["quality_omitted"] = "no option line states a frequency unit and a data format"
        return None
    for sweep, rows in zip(sweeps, rows_per_sweep, strict=True):
        if sweep["kind"].upper() != "ACDATA" or not rows:
            continue
        columns = sweep["columns"]
        note = None
        shift = 0
        freq_index = next((position for position, name in enumerate(columns)
                           if name.lower() in ("f", "freq", "frequency")), None)
        if freq_index is None and len(rows[0]) == len(columns) + 1:
            # The format line glued the frequency column to its % marker ("%F"): it was not
            # recorded as a column, and every row holds it as one value more than there are
            # columns, first.
            freq_index, shift = 0, 1
            note = "the format line names the frequency column inside its % marker"
        spec: list[tuple[str, int]] = []
        position = 0
        while position < len(columns):
            name = columns[position]
            paired = _N_COLUMN.fullmatch(name)
            following = _N_COLUMN.fullmatch(columns[position + 1]) if position + 1 < len(columns) else None
            if paired and following and paired.group(3).lower() == "x" \
                    and following.group(3).lower() == "y" \
                    and paired.group(1) == following.group(1) and paired.group(2) == following.group(2):
                spec.append((f"s{paired.group(1)}{paired.group(2)}", position + shift))
                position += 2
                continue
            indexed = _ARRAY.fullmatch(name)
            if indexed:  # one column name, a pair of values behind it
                spec.append((f"s{indexed.group(1)}{indexed.group(2)}", position + shift))
                position += 2
                continue
            position += 1
        if freq_index is None or not spec:
            if note:
                return None  # the glued marker was found but the columns hold no S-parameters
            continue
        multiplier = _FREQ_MULTIPLIER[option["freq_unit"]]
        quality = _Quality(option.get("format"), option.get("parameter"), np)
        low = high = None
        for row in rows:
            if len(row) <= max([freq_index, *(index for _name, index in spec)], default=0):
                continue
            frequency = row[freq_index] * multiplier
            low = frequency if low is None else min(low, frequency)
            high = frequency if high is None else max(high, frequency)
            values = {name: (row[index], row[index + 1]) for name, index in spec
                      if index + 1 < len(row)}
            quality.add(frequency, list(values), list(values.values()))
        if low is None:
            continue
        fields["freq_range_recorded"] = {"min": low / multiplier, "max": high / multiplier,
                                         "unit": option["freq_unit"]}
        numbers, method, omitted = quality.result()
        if numbers:
            derived["quality"] = numbers
            derived["quality_method"] = "of the first ACDATA sweep: " + method
        elif omitted:
            derived["quality_omitted"] = f"of the first ACDATA sweep: {omitted}"
        return note


_CURVE_MAX_ROWS = 100_000  # rows read per MDIF block, enough to draw from


class SParamFileConnector:
    id = "sparam_file"
    version = "2"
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
        np = _numpy()
        if rec.ext in _TOUCHSTONE:
            yield _touchstone(ctx, text, np)
            return
        parsed = {"ts": _touchstone_two, "mdf": _mdif}.get(rec.ext, _citifile)(text, np)
        if parsed is None:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"not recognised as {_OTHER[rec.ext]}: registered, not parsed"
            yield draft
            return
        yield _asset(ctx, parsed)


def _touchstone(ctx: ExtractContext, text: str, np: Any) -> AssetDraft:
    info = read_touchstone(ctx.file.path)
    if info.n_ports is None:  # nothing to describe: say why, unless it is laid out as 2.0 after all
        two = _touchstone_two(text, np) if info.version_2 else None
        if two is None:
            raise ValueError(f"Touchstone file could not be read: {'; '.join(info.issues) or 'no data'}")
        return _asset(ctx, two)
    return _asset(ctx, {**info.to_fields(), "file_format": "touchstone", **_second_pass(text, info, np)})


def _asset(ctx: ExtractContext, parsed: dict) -> AssetDraft:
    rec = ctx.file
    text = _searchable(rec.name, parsed)
    return AssetDraft(
        kind="s_param", title=rec.name, locator="root", text=text,
        fields={**catalog_fields(rec), **parsed},
        tags=["s_param", parsed["file_format"], rec.ext], level=Level.PARSED, method="deterministic",
        evidence={"text_sha256": text_hash(text), "derived": parsed["derived_method"]},
    )


# --------------------------------------------------------------------- read_curve
# The functions below hand back the recorded points of an already-located file,
# for drawing, without changing anything the extraction above does. They sit on
# the same primitives the walkers above use (_numbers, _option_of, _order,
# _complex and the block/Array regexes) and on the shared Touchstone reader, so
# there is no second parser and no second reading of what a format means.


class _CurveSink:
    """Collects sweep points, halving what it holds when it grows past the ask.

    A long sweep stays small in memory: once more than four times the asked
    number of points are held, every second one is dropped and the count of
    points actually read is kept separately. The first and the last point of
    what was read survive every halving, so the final sample still starts and
    ends where the sweep does.
    """

    def __init__(self, max_points: int) -> None:
        self.max_points = max(2, int(max_points))
        self.limit = max(4 * self.max_points, 8)
        self.points: list[tuple[float, dict[str, tuple[float, float]]]] = []
        self.read = 0

    def add(self, point: tuple[float, dict[str, tuple[float, float]]]) -> None:
        self.points.append(point)
        self.read += 1
        if len(self.points) >= self.limit:
            kept = self.points[::2]
            if kept and kept[-1] is not self.points[-1]:
                kept.append(self.points[-1])
            self.points = kept

    def result(self) -> tuple[list[tuple[float, dict[str, tuple[float, float]]]], int]:
        return _even_sample(self.points, self.max_points), self.read


def _even_sample(points: list, max_points: int) -> list:
    """At most ``max_points`` points, evenly spaced along what was read, ends kept."""
    if max_points < 2 or len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    return [points[round(index * step)] for index in range(max_points)]


def _curve_points(
    rows: Iterable[list[float]], per_point: int, names: list[str], multiplier: float,
) -> Iterator[tuple[float, dict[str, tuple[float, float]]]]:
    """Assembles data rows into frequency points, the way the 1.x layout wraps them."""
    group: list[list[float]] = []
    for numbers in rows:
        group.append(numbers)
        if len(group) < per_point:
            continue
        frequency = group[0][0] * multiplier
        pairs = [value for row in group for value in row[1:]]
        group = []
        if len(pairs) != 2 * len(names):
            continue  # a short record at the end of a cut-off file: skipped, not padded
        yield frequency, dict(zip(names, zip(pairs[::2], pairs[1::2], strict=True), strict=True))


def _numeric_rows(text: str, columns: int) -> Iterator[list[float]]:
    """The data rows of a Touchstone 1.x sweep, stopping where 2.0 begins."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in ("!", "#"):
            continue
        if line[0] == "[":
            break
        numbers = _numbers(line)
        if numbers is not None and len(numbers) == columns:
            yield numbers


def _curve_result(
    points: list[tuple[float, dict[str, tuple[float, float]]]], data_format: str, read: int,
) -> dict[str, Any]:
    """The read_curve answer: the axis, the file's own format, and per parameter its pairs.

    A pair is ``[first, second]`` as the format records it: real and imaginary
    parts for RI, the same two for MA converted with the file's own magnitudes
    and angles, and the dB magnitude with ``None`` in the second slot for DB,
    which records no phase. The parameters are keyed ``"11"``, ``"21"`` and so
    on, without the leading ``s`` of the file's own names.
    """
    s: dict[str, Any] = {}
    names = sorted(points[0][1]) if points else []
    for name in names:
        series: list[list[float | None]] = []
        for _frequency, values in points:
            first, second = values[name]
            if data_format == "DB":
                series.append([first, None])
                continue
            value = _complex(first, second, data_format)
            series.append([value.real, value.imag])
        s[name[1:] if name.startswith("s") else name] = series
    return {
        "freq_hz": [frequency for frequency, _values in points],
        "format": data_format,
        "n_points_file": read,
        "s": s,
    }


def read_curve(path: Path, *, max_points: int = 500) -> dict[str, Any]:
    """The recorded points of a located S-parameter file, for drawing, not judging.

    Reads the file (read-only) the way :class:`SParamFileConnector` reads it
    during extraction — Touchstone 1.x through the shared reader, Touchstone
    2.0, CITIfile and MDIF through the same blocks, and the ``sparams.csv``
    layout of the run folders through its own reader — and hands back::

        {"freq_hz": [...], "format": "RI"|"MA"|"DB", "n_points_file": int,
         "s": {"11": [[re, im], ...], "21": [...], ...}}

    The pairs carry a phase where the file records one (RI as written; MA
    converted with its own magnitudes and angles) and magnitudes in dB only
    where it does not (DB, with ``None`` in the second slot). At most
    ``max_points`` evenly spaced points are returned, first and last kept;
    ``n_points_file`` says how many the file held before that. Nothing is
    interpolated, rescaled or filled in. A file that is none of these formats,
    or whose rows cannot be lined up with any known layout, raises
    ``ValueError`` rather than guessing.
    """
    path = Path(path)
    suffix = path.suffix.lower().lstrip(".")
    if suffix in _TOUCHSTONE:
        return _curve_touchstone(path, max_points)
    if suffix == "ts":
        text = path.read_text(encoding="utf-8", errors="replace")
        return _curve_touchstone_two(text, max_points)
    if suffix in ("cit", "cta", "cft"):
        return _curve_citi(path, max_points)
    if suffix == "mdf":
        return _curve_mdif(path, max_points)
    if suffix == "csv":
        return _curve_csv(path, max_points)
    raise ValueError(f"unsupported curve format: {path.name}")


def _curve_touchstone(path: Path, max_points: int) -> dict[str, Any]:
    """A 1.x sweep, laid out as the shared reader measured it; a 2.0 body is handed on."""
    info = read_touchstone(path)
    if info.n_ports is None:
        if info.version_2:
            text = path.read_text(encoding="utf-8", errors="replace")
            return _curve_touchstone_two(text, max_points)
        raise ValueError(f"the sweep could not be laid out: {'; '.join(info.issues) or 'no data rows'}")
    if info.data_format not in _DB_FROM:
        raise ValueError("the option line records no data format (DB, MA or RI)")
    per_point = info.n_ports if info.n_ports >= 3 and info.columns == 2 * info.n_ports + 1 else 1
    sink = _CurveSink(max_points)
    rows = _numeric_rows(path.read_text(encoding="utf-8", errors="replace"), info.columns)
    for point in _curve_points(rows, per_point, _names_of(info.n_ports), info.freq_multiplier):
        sink.add(point)
    points, read = sink.result()
    return _curve_result(points, info.data_format, read)


def _curve_touchstone_two(text: str, max_points: int) -> dict[str, Any]:
    """A 2.0 file: the rows of [Network Data], assembled like 1.x data."""
    stated: dict[str, str] = {}
    option: dict[str, Any] = {}
    network: list[list[float]] = []
    inside = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] == "[":
            block = _BLOCK.match(line)
            if block:
                inside = block.group(1).lower()
                stated.setdefault(inside, block.group(2).strip())
            continue
        if line[0] == "!":
            continue
        if line[0] == "#":
            option = _option_of(line) or option
        elif inside == "network data":
            numbers = _numbers(line)
            if numbers is not None:
                network.append(numbers)
    if "version" not in stated:
        raise ValueError("no [Version] block: not a Touchstone 2.0 file")
    ports = _whole(stated.get("number of ports"))
    data_format = str(option.get("format") or "").upper()
    multiplier = _FREQ_MULTIPLIER.get(str(option.get("freq_unit") or ""), 0.0)
    if not ports or not network:
        raise ValueError("the file states no port count or holds no network data rows")
    per_row = len(network[0])
    per_point = 1 if per_row == 2 * ports * ports + 1 else (
        ports if ports >= 3 and per_row == 2 * ports + 1 else 0)
    if not per_point:
        raise ValueError(f"the network data rows are {per_row} numbers wide: no known layout fits {ports} ports")
    if data_format not in _DB_FROM:
        raise ValueError("the option line records no data format (DB, MA or RI)")
    if not multiplier:
        raise ValueError("the option line records no frequency unit")
    sink = _CurveSink(max_points)
    for point in _curve_points(network, per_point, _names_of(ports), multiplier):
        sink.add(point)
    points, read = sink.result()
    return _curve_result(points, data_format, read)


def _curve_citi(path: Path, max_points: int) -> dict[str, Any]:
    """A CITIfile: its segments read pair by pair against its declared arrays."""
    text = path.read_text(encoding="utf-8", errors="replace")
    arrays: list[tuple[str, str]] = []
    var_list: list[tuple[float, str]] = []
    segments: list[list[list[float]]] = []
    inside = listing = versioned = False
    for raw in text.splitlines():
        words = raw.split()
        if not words:
            continue
        keyword = words[0].upper()
        if keyword == "CITIFILE":
            versioned = True
        elif keyword == "DATA":
            arrays.append((words[1] if len(words) > 1 else "", words[2] if len(words) > 2 else ""))
        elif keyword == "BEGIN":
            inside = True
            segments.append([])
        elif keyword == "END":
            inside = False
        elif keyword == "VAR_LIST_BEGIN":
            listing = True
        elif keyword == "VAR_LIST_END":
            listing = False
        elif listing:
            var_list.extend(_var_values(raw))
        elif inside:
            numbers = _numbers(raw)
            if numbers is not None:
                segments[-1].append(numbers)
    if not versioned:
        raise ValueError("no CITIFILE header line: not a CITIfile")
    if not arrays or not segments:
        raise ValueError("the file declares no data arrays or holds no data segments")
    formats = [_CITI_PAIRS.get(fmt.upper()) for _name, fmt in arrays]
    names = []
    for name, _fmt in arrays:
        match = _ARRAY.fullmatch(name)
        names.append(f"s{match.group(1)}{match.group(2)}" if match else "")
    width = sum(2 if fmt else 1 for fmt in formats)
    rows = [row for segment in segments for row in segment]
    if width < 2 or not rows or any(len(row) != width for row in rows):
        raise ValueError("the data rows do not line up with the declared arrays")
    unit = next((suffix for _value, suffix in var_list if suffix in _UNITS), "")
    if len(var_list) != len(rows) or not unit:
        raise ValueError("the independent variable's values do not line up with the rows, or carry no frequency unit")
    data_format = formats[0]
    if data_format is None:
        raise ValueError(f"the first data array records no phase (format {arrays[0][1]!r})")
    sink = _CurveSink(max_points)
    for at, row in zip(var_list, rows, strict=True):
        cursor, values = 0, {}
        for name, fmt in zip(names, formats, strict=True):
            if not name or not fmt:  # an array of another shape takes its place in the row
                cursor += 2 if fmt else 1
                continue
            values[name] = (row[cursor], row[cursor + 1])
            cursor += 2
        sink.add((at[0] * _FREQ_MULTIPLIER[unit], values))
    points, read = sink.result()
    return _curve_result(points, data_format, read)


def _curve_mdif(path: Path, max_points: int) -> dict[str, Any]:
    """An MDIF file: the first ACDATA block whose columns name a frequency and S-parameters."""
    text = path.read_text(encoding="utf-8", errors="replace")
    sweeps: list[dict] = []
    rows_per_sweep: list[list[list[float]]] = []
    option: dict[str, Any] = {}
    current: dict | None = None
    for raw in text.splitlines():
        words = raw.split()
        if not words:
            continue
        keyword = words[0].upper().rstrip("<>")
        if keyword == "BEGIN":
            current = {"kind": words[1] if len(words) > 1 else "", "columns": []}
            sweeps.append(current)
            rows_per_sweep.append([])
        elif keyword == "END":
            current = None
        elif current is None:
            continue
        elif words[0].startswith("%"):
            current["columns"] = words[1:33]
        elif words[0].startswith("#"):
            rest = words[1:]
            if not option and len(rest) >= 3 and rest[0].upper() in _UNITS:
                option = {"freq_unit": rest[0].upper(), "parameter": rest[1].upper(),
                          "format": rest[2].upper()}
        elif words[0][0] != "!" and len(rows_per_sweep[-1]) < _CURVE_MAX_ROWS:
            numbers = _numbers(raw)
            if numbers is not None:
                rows_per_sweep[-1].append(numbers)
    if not sweeps:
        raise ValueError("no BEGIN/END blocks: not an MDIF file")
    data_format = str(option.get("format") or "").upper()
    unit = option.get("freq_unit")
    if data_format not in _DB_FROM or unit not in _FREQ_MULTIPLIER:
        raise ValueError("no option line states a frequency unit and a data format")
    for sweep, rows in zip(sweeps, rows_per_sweep, strict=True):
        if sweep["kind"].upper() != "ACDATA" or not rows:
            continue
        columns = sweep["columns"]
        shift = 0
        freq_index = next((position for position, name in enumerate(columns)
                           if name.lower() in ("f", "freq", "frequency")), None)
        if freq_index is None and len(rows[0]) == len(columns) + 1:
            # The format line glued the frequency column to its % marker ("%F"), as in extraction.
            freq_index, shift = 0, 1
        spec: list[tuple[str, int]] = []
        position = 0
        while position < len(columns):
            name = columns[position]
            paired = _N_COLUMN.fullmatch(name)
            following = _N_COLUMN.fullmatch(columns[position + 1]) if position + 1 < len(columns) else None
            if paired and following and paired.group(3).lower() == "x" \
                    and following.group(3).lower() == "y" \
                    and paired.group(1) == following.group(1) and paired.group(2) == following.group(2):
                spec.append((f"s{paired.group(1)}{paired.group(2)}", position + shift))
                position += 2
                continue
            indexed = _ARRAY.fullmatch(name)
            if indexed:  # one column name, a pair of values behind it
                spec.append((f"s{indexed.group(1)}{indexed.group(2)}", position + shift))
                position += 2
                continue
            position += 1
        if freq_index is None or not spec:
            if shift:
                break  # the glued marker was found but the columns hold no S-parameters
            continue
        sink = _CurveSink(max_points)
        for row in rows:
            if len(row) <= max([freq_index, *(index for _name, index in spec)], default=0):
                continue
            values = {name: (row[index], row[index + 1]) for name, index in spec if index + 1 < len(row)}
            sink.add((row[freq_index] * _FREQ_MULTIPLIER[unit], values))
        points, read = sink.result()
        if points:
            return _curve_result(points, data_format, read)
    raise ValueError("no ACDATA block holds a frequency column and a full set of S-parameters")


def _curve_csv(path: Path, max_points: int) -> dict[str, Any]:
    """The run-folder CSV layout (``freq_hz,re_S11,im_S11,...``) through its own reader."""
    info = read_sparams_csv(path)
    if info is None:
        raise ValueError("the header does not read as an S-parameter CSV (freq_hz,re_S11,im_S11,...)")
    re_cols: dict[str, int] = {}
    im_cols: dict[str, int] = {}
    for index, name in enumerate(info.columns):
        match = re.fullmatch(r"(?i)re_s(\d+)(\d+)", name.strip())
        if match:
            re_cols[f"s{match.group(1)}{match.group(2)}"] = index
            continue
        match = re.fullmatch(r"(?i)im_s(\d+)(\d+)", name.strip())
        if match:
            im_cols[f"s{match.group(1)}{match.group(2)}"] = index
    names = sorted(set(re_cols) & set(im_cols))
    if not names:
        raise ValueError("the columns hold no re_Sij/im_Sij pair: only dB or magnitude columns are recorded")
    span = max(max(re_cols[name] for name in names), max(im_cols[name] for name in names))
    sink = _CurveSink(max_points)
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        handle.readline()  # the header, already read by the reader above
        for raw in handle:
            cells = raw.split(",")
            if len(cells) <= span:
                continue
            try:
                frequency = float(cells[0])
                values = {name: (float(cells[re_cols[name]]), float(cells[im_cols[name]])) for name in names}
            except ValueError:
                continue  # a stray non-numeric row
            sink.add((frequency, values))
    points, read = sink.result()
    return _curve_result(points, "RI", read)
