"""S-parameter CSV reader supporting openEMS, Keysight PNA/ENA, and R&S ZVA/ZNB layouts.

Supported layouts:

- openEMS / rfauto: ``freq_hz,re_S11,im_S11,...`` (including compact multi-port
  names ``re_S1010``, phased-array single-column ``re_S11..re_S1501``, and
  underscore names ``re_S10_1``);
- Keysight PNA / ENA VNA CSV: optional leading ``!`` metadata comments, optional
  ``BEGIN CH1_DATA`` / ``BEGIN`` marker and trailing ``END``, comma-delimited
  headers such as ``Freq(Hz),S11(DB),S11(DEG)``, ``S11(REAL),S11(IMAG)``, or
  ``Freq(GHz),S11(MAG),S11(DEG)``;
- Rohde & Schwarz ZVA / ZNB VNA CSV: semicolon-delimited headers such as
  ``freq[Hz];re:Trc1_S11;im:Trc1_S11``, ``freq[Hz];dB:Trc1_S11;ang:Trc1_S11``,
  or ``freq[GHz];S11[dB];S11[deg]``.

The number of ports is read from the column names, not from the folder or file
name. Frequency bounds use min/max across all finite rows normalized to Hz so
unsorted or reversed sweeps still report correct bounds.
"""

from __future__ import annotations

import csv
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

_HEADER_COMMA = re.compile(r",(?![^(]*\))")
_PORT_COLUMN_SEP = re.compile(r"^([a-z]+)_s(\d+)_(\d+)$", re.IGNORECASE)
_PORT_COLUMN_COMPACT = re.compile(r"^([a-z]+)_s(\d+)$", re.IGNORECASE)
_FREQ_UNIT_SCALE = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}
_FREQ_UNIT_COL = re.compile(
    r"^(?:freq(?:uency)?|f)(?:_(hz|khz|mhz|ghz)|\s*\(\s*(hz|khz|mhz|ghz)\s*\)|\s*\[\s*(hz|khz|mhz|ghz)\s*\])$",
    re.IGNORECASE,
)
_SP_BODY = r"(?:s\(\s*(\d+)\s*,\s*(\d+)\s*\)|s(\d+)_(\d+)|s(\d+))"
_FMT_TOKEN = r"(re|im|real|imag|db|mag|lin|linmag|ang|ang_deg|angdeg|ang_rad|angrad|deg|rad|phase|ph|phasedeg|phaserad)"
_EXT_FMT_TOKEN = (
    r"(log[\s_]?mag|lin[\s_]?mag|dbmag|re|im|real|imag|db|mag|lin"
    r"|ang|ang_deg|angdeg|ang_rad|angrad|deg|rad|phase|ph|phasedeg|phaserad)"
)
_RS_TRACE_COL = re.compile(
    rf"^{_FMT_TOKEN}\s*:\s*(?:[a-z0-9]+_)*{_SP_BODY}(?:\s*[\(\[]\s*[a-z°%]*\s*[\)\]])?$",
    re.IGNORECASE,
)
_PAREN_FMT_COL = re.compile(
    rf"^{_SP_BODY}\s*\(\s*{_FMT_TOKEN}\s*\)$",
    re.IGNORECASE,
)
_BRACKET_FMT_COL = re.compile(
    rf"^{_SP_BODY}\s*\[\s*{_FMT_TOKEN}\s*\]$",
    re.IGNORECASE,
)
# Anritsu / FieldFox / NanoVNA spaced forms: "S11 Log Mag(dB)", "S11 Phase(deg)", "S11 Real", "S11 Imag"
_SPACED_FMT_COL = re.compile(
    rf"^(?:[a-z0-9]+_)*{_SP_BODY}\s+{_EXT_FMT_TOKEN}(?:\s*[\(\[]\s*(db|deg|rad|linear|lin|°)?\s*[\)\]])?$",
    re.IGNORECASE,
)
# Channel-prefixed suffix forms: "CH1_S11_DB", "TRC1_S21_DEG" (requires channel prefix so plain "s11_db" stays excluded)
_CH_SUFFIX_FMT_COL = re.compile(
    rf"^(?:[a-z0-9]+_)+{_SP_BODY}_{_EXT_FMT_TOKEN}$",
    re.IGNORECASE,
)
_BEGIN_MARKER = re.compile(r"^BEGIN(?:\s|$)", re.IGNORECASE)
_MAX_ROWS = 1_000_000
_MAX_PREAMBLE_LINES = 200
_MAX_COMMENTS = 50


def _open_vna_text(path: str | Path) -> TextIO:
    """Open a VNA CSV file with BOM detection (UTF-32, UTF-8-SIG, UTF-16-LE/BE) and Latin-1 fallback."""
    p = Path(path)
    with open(p, "rb") as probe:
        head = probe.read(4)
    if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return open(p, encoding="utf-32", errors="replace", newline="")
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return open(p, encoding="utf-16", errors="replace", newline="")
    try:
        with open(p, encoding="utf-8-sig", newline="") as check:
            check.read(65536)
        return open(p, encoding="utf-8-sig", errors="replace", newline="")
    except UnicodeDecodeError:
        pass
    try:
        with open(p, encoding="gb18030", newline="") as check:
            check.read(65536)
        return open(p, encoding="gb18030", errors="replace", newline="")
    except UnicodeDecodeError:
        return open(p, encoding="latin-1", newline="")


def _parse_vna_float(token: str, delimiter: str) -> float:
    """Parse a VNA CSV float, accepting European decimal commas only when ``delimiter == ';'``."""
    s = token.strip()
    if delimiter == ";" and "," in s and "." not in s:
        s = s.replace(",", ".")
    return float(s)


def _normalize_col_kind(raw: str, unit_hint: str | None = None) -> str | None:
    """Map VNA / openEMS format token to canonical ``re|im|db|mag|ang_deg|ang_rad``."""
    tok = re.sub(r"[\s_]+", "", raw.strip().lower())
    unit = (unit_hint or "").strip().lower()
    if tok in ("logmag", "dbmag", "db") or unit == "db":
        return "db"
    if tok in ("re", "real"):
        return "re"
    if tok in ("im", "imag"):
        return "im"
    if tok in ("mag", "lin", "linmag") or unit in ("lin", "linear"):
        return "mag"
    if tok in ("ang", "deg", "angdeg", "phasedeg") or unit in ("deg", "°"):
        return "ang_deg"
    if tok in ("phase", "ph", "rad", "angrad", "phaserad") or unit == "rad":
        return "ang_rad"
    return None


def _split_compact_s_digits(
    digits: str,
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[int, int] | None:
    """Split compact S-parameter digits (e.g. ``11``, ``1010``, ``101``, ``1501``) into 1-based ``(i, j)``."""
    length = len(digits)
    if length == 2:
        i, j = int(digits[0]), int(digits[1])
        return (i, j) if i >= 1 and j >= 1 else None
    if length == 4:
        if single_col is not None and single_col < 10 and digits[-1] == str(single_col):
            # Phased-array single-column excitation like S1011 / S1501 -> (101, 1) / (150, 1).
            i = int(digits[:-1])
            if i >= 1:
                return i, single_col
        i, j = int(digits[:2]), int(digits[2:])
        return (i, j) if i >= 1 and j >= 1 else None
    if length == 3:
        c1 = (int(digits[:2]), int(digits[2]))
        c2 = (int(digits[0]), int(digits[1:]))
        valid1 = c1[0] >= 1 and c1[1] >= 1
        valid2 = c2[0] >= 1 and c2[1] >= 1
        if single_col is not None:
            if valid1 and c1[1] == single_col and not (valid2 and c2[1] == single_col):
                return c1
            if valid2 and c2[1] == single_col and not (valid1 and c1[1] == single_col):
                return c2
        if n_ports_hint is not None:
            fit1 = valid1 and c1[0] <= n_ports_hint and c1[1] <= n_ports_hint
            fit2 = valid2 and c2[0] <= n_ports_hint and c2[1] <= n_ports_hint
            if fit1 and not fit2:
                return c1
            if fit2 and not fit1:
                return c2
        if valid1 and not valid2:
            return c1
        if valid2 and not valid1:
            return c2
        if digits[1] == "0":
            return c1
        return c2
    if length > 4:
        if single_col is not None:
            col_str = str(single_col)
            if digits.endswith(col_str) and len(digits) > len(col_str):
                i = int(digits[: -len(col_str)])
                if i >= 1:
                    return i, single_col
        if length % 2 == 0:
            half = length // 2
            i, j = int(digits[:half]), int(digits[half:])
            return (i, j) if i >= 1 and j >= 1 else None
    return None


def _extract_sp_indices(
    groups: tuple[str | None, ...],
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[int, int] | None:
    """Resolve port pair from the 5 capture groups of ``_SP_BODY``."""
    g_p1, g_p2, g_u1, g_u2, g_cmp = groups
    if g_p1 is not None and g_p2 is not None:
        i, j = int(g_p1), int(g_p2)
        return (i, j) if i >= 1 and j >= 1 else None
    if g_u1 is not None and g_u2 is not None:
        i, j = int(g_u1), int(g_u2)
        return (i, j) if i >= 1 and j >= 1 else None
    if g_cmp is not None:
        return _split_compact_s_digits(g_cmp, n_ports_hint=n_ports_hint, single_col=single_col)
    return None


def normalize_vna_header_col(name: str) -> str:
    """Strip BOM, whitespace, and balanced surrounding double quotes from a CSV column header."""
    cleaned = name.strip().lstrip("\ufeff").strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1].strip()
    return cleaned


def parse_freq_column(name: str) -> tuple[str, float] | None:
    """Parse a frequency column header with an explicit unit.

    Returns ``(unit_upper, scale_to_hz)`` for headers such as ``freq_hz``,
    ``Freq(Hz)``, ``Freq(GHz)``, ``freq[Hz]``, ``freq[GHz]``, ``Freq [MHz]``,
    or ``None`` when no explicit unit is present.
    """
    cleaned = normalize_vna_header_col(name)
    match = _FREQ_UNIT_COL.match(cleaned)
    if not match:
        return None
    unit = (match.group(1) or match.group(2) or match.group(3) or "").lower()
    scale = _FREQ_UNIT_SCALE.get(unit)
    if scale is None:
        return None
    return unit.upper(), scale


def is_vna_end_marker(line: str) -> bool:
    """Whether ``line`` marks the end of a Keysight VNA CSV data block (``END`` / ``END CH1_DATA``)."""
    stripped = line.strip()
    if not stripped:
        return False
    upper = stripped.upper()
    return (
        upper == "END"
        or upper.startswith("END ")
        or upper.startswith("END\t")
        or upper.startswith("END;")
        or upper.startswith("END,")
    )


def _split_csv_header_line(raw_header: str, delimiter: str) -> list[str]:
    """Split a CSV header line without breaking commas inside parentheses."""
    if '"' in raw_header:
        cells = [normalize_vna_header_col(cell) for cell in next(csv.reader([raw_header], delimiter=delimiter))]
    elif delimiter == ",":
        cells = [normalize_vna_header_col(cell) for cell in _HEADER_COMMA.split(raw_header)]
    else:
        cells = [normalize_vna_header_col(cell) for cell in raw_header.split(delimiter)]
    if delimiter == ";":
        while cells and not cells[-1]:
            cells.pop()
    return cells


def split_vna_row(raw_line: str, delimiter: str) -> list[str]:
    """Fast split of a data row using ``delimiter``, falling back to ``csv.reader`` for quotes."""
    stripped = raw_line.rstrip("\r\n")
    if '"' in stripped:
        return next(csv.reader([stripped], delimiter=delimiter))
    return stripped.split(delimiter)


@dataclass
class VnaCsvDialect:
    delimiter: str
    header_line_idx: int
    header_line: str
    headers: list[str]
    dialect: str
    comments: list[str] = field(default_factory=list)
    has_begin_end: bool = False
    data_start_line: int = 1


def _detect_delimiter(header_line: str) -> str:
    """Auto-detect ``;`` (R&S ZVA/ZNB) vs ``,`` (openEMS / Keysight PNA/ENA)."""
    if ";" in header_line:
        if "," not in header_line:
            return ";"
        # Handle R&S semicolon headers containing commas inside S(i,j), e.g. "freq[Hz];dB:Trc1_S(2,1)".
        if len(_HEADER_COMMA.split(header_line)) <= 1:
            return ";"
    return ","


def _classify_dialect(
    headers: list[str],
    delimiter: str,
    comments: list[str],
    has_begin_end: bool,
) -> str:
    if delimiter == ";" or any(_RS_TRACE_COL.match(col) for col in headers):
        return "rs_vna"
    if has_begin_end or comments or any(_PAREN_FMT_COL.match(col) for col in headers):
        return "keysight_vna"
    if headers and headers[0].lower() == "freq_hz":
        return "openems"
    return "generic"


def detect_vna_csv_dialect_from_stream(
    handle: TextIO,
    *,
    max_preamble_lines: int = _MAX_PREAMBLE_LINES,
) -> VnaCsvDialect | None:
    """Consume leading ``!`` comments / ``BEGIN`` markers and read the header line from ``handle``.

    Leaves ``handle`` positioned at the first data row immediately after the header.
    """
    comments: list[str] = []
    has_begin_end = False
    for idx in range(max_preamble_lines):
        raw_line = handle.readline()
        if not raw_line:
            return None
        if idx == 0 and raw_line.startswith("\ufeff"):
            raw_line = raw_line[1:]
        header_line = raw_line.rstrip("\r\n")
        stripped = header_line.strip()
        if not stripped:
            continue
        if stripped.startswith("!"):
            if len(comments) < _MAX_COMMENTS:
                comment_body = stripped[1:].strip()
                if comment_body:
                    comments.append(comment_body[:300])
            continue
        if _BEGIN_MARKER.match(stripped):
            has_begin_end = True
            continue
        delimiter = _detect_delimiter(header_line)
        headers = _split_csv_header_line(header_line, delimiter)
        dialect = _classify_dialect(headers, delimiter, comments, has_begin_end)
        return VnaCsvDialect(
            delimiter=delimiter,
            header_line_idx=idx,
            header_line=header_line,
            headers=headers,
            dialect=dialect,
            comments=comments,
            has_begin_end=has_begin_end,
            data_start_line=idx + 1,
        )
    return None


def detect_vna_csv_dialect(
    source: str | Path | Iterable[str],
    *,
    max_preamble_lines: int = _MAX_PREAMBLE_LINES,
) -> VnaCsvDialect | None:
    """Detect delimiter, preamble comments, ``BEGIN`` marker, and header row for a VNA CSV."""
    if isinstance(source, str | Path):
        with _open_vna_text(source) as handle:
            return detect_vna_csv_dialect_from_stream(handle, max_preamble_lines=max_preamble_lines)
    comments: list[str] = []
    has_begin_end = False
    for idx, raw_line in enumerate(source):
        if idx >= max_preamble_lines:
            break
        if idx == 0 and raw_line.startswith("\ufeff"):
            raw_line = raw_line[1:]
        header_line = raw_line.rstrip("\r\n")
        stripped = header_line.strip()
        if not stripped:
            continue
        if stripped.startswith("!"):
            if len(comments) < _MAX_COMMENTS:
                comment_body = stripped[1:].strip()
                if comment_body:
                    comments.append(comment_body[:300])
            continue
        if _BEGIN_MARKER.match(stripped):
            has_begin_end = True
            continue
        delimiter = _detect_delimiter(header_line)
        headers = _split_csv_header_line(header_line, delimiter)
        dialect = _classify_dialect(headers, delimiter, comments, has_begin_end)
        return VnaCsvDialect(
            delimiter=delimiter,
            header_line_idx=idx,
            header_line=header_line,
            headers=headers,
            dialect=dialect,
            comments=comments,
            has_begin_end=has_begin_end,
            data_start_line=idx + 1,
        )
    return None


def parse_port_column(
    name: str,
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[str, int, int] | None:
    """Parse a column name like ``re_S11``, ``im_S10_1``, ``re_S1010``, ``re_S1501``.

    Returns ``(prefix_lower, i, j)`` (1-based) or ``None``.
    For ambiguous 3-digit compact strings like ``S101`` or ``S111``, uses
    ``single_col`` (detected when a phased-array CSV records only a single
    excitation column such as ``S11..S1501``) or ``n_ports_hint`` if provided.
    """
    cleaned = normalize_vna_header_col(name)
    match = _PORT_COLUMN_SEP.match(cleaned)
    if match:
        return match.group(1).lower(), int(match.group(2)), int(match.group(3))
    match = _PORT_COLUMN_COMPACT.match(cleaned)
    if not match:
        return None
    prefix, digits = match.group(1).lower(), match.group(2)
    pair = _split_compact_s_digits(digits, n_ports_hint=n_ports_hint, single_col=single_col)
    return (prefix, pair[0], pair[1]) if pair is not None else None


def parse_vna_column(
    name: str,
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[str, int, int] | None:
    """Parse openEMS, Keysight PNA/ENA, or Rohde & Schwarz ZVA/ZNB S-parameter column headers.

    Returns ``(kind, i, j)`` where ``kind`` is one of ``re``, ``im``, ``db``,
    ``mag``, ``ang_deg``, ``ang_rad`` and ``i, j`` are 1-based port indices.
    """
    cleaned = normalize_vna_header_col(name)
    if not cleaned:
        return None

    # 1. openEMS prefix forms: re_S11, im_S10_1, re_S1501, db_S21, ...
    parsed = parse_port_column(cleaned, n_ports_hint=n_ports_hint, single_col=single_col)
    if parsed is not None:
        prefix, i, j = parsed
        kind = _normalize_col_kind(prefix)
        if kind is not None:
            return kind, i, j

    # 2. R&S ZVA / ZNB trace-prefixed forms: re:Trc1_S11, dB:Trc1_S11, ang:Trc1_S11, ...
    m_rs = _RS_TRACE_COL.match(cleaned)
    if m_rs:
        kind = _normalize_col_kind(m_rs.group(1))
        pair = _extract_sp_indices(m_rs.groups()[1:], n_ports_hint=n_ports_hint, single_col=single_col)
        if kind is not None and pair is not None:
            return kind, pair[0], pair[1]

    # 3. Keysight PNA / ENA parenthesis forms: S11(DB), S11(DEG), S11(REAL), S11(IMAG), S11(MAG)
    m_p = _PAREN_FMT_COL.match(cleaned)
    if m_p:
        pair = _extract_sp_indices(m_p.groups()[:5], n_ports_hint=n_ports_hint, single_col=single_col)
        kind = _normalize_col_kind(m_p.group(6))
        if kind is not None and pair is not None:
            return kind, pair[0], pair[1]

    # 4. R&S / generic bracket forms: S11[dB], S11[deg], S(2,1) [dB], ...
    m_b = _BRACKET_FMT_COL.match(cleaned)
    if m_b:
        pair = _extract_sp_indices(m_b.groups()[:5], n_ports_hint=n_ports_hint, single_col=single_col)
        kind = _normalize_col_kind(m_b.group(6))
        if kind is not None and pair is not None:
            return kind, pair[0], pair[1]

    # 5. Anritsu / FieldFox / NanoVNA spaced forms: S11 Log Mag(dB), S11 Phase(deg), S11 Real, S11 Imag
    m_sp = _SPACED_FMT_COL.match(cleaned)
    if m_sp:
        pair = _extract_sp_indices(m_sp.groups()[:5], n_ports_hint=n_ports_hint, single_col=single_col)
        kind = _normalize_col_kind(m_sp.group(6), unit_hint=m_sp.group(7))
        if kind is not None and pair is not None:
            return kind, pair[0], pair[1]

    # 6. Channel-prefixed suffix forms: CH1_S11_DB, TRC1_S21_DEG
    m_ch = _CH_SUFFIX_FMT_COL.match(cleaned)
    if m_ch:
        pair = _extract_sp_indices(m_ch.groups()[:5], n_ports_hint=n_ports_hint, single_col=single_col)
        kind = _normalize_col_kind(m_ch.group(6))
        if kind is not None and pair is not None:
            return kind, pair[0], pair[1]

    return None


@dataclass
class SParamsCsvInfo:
    n_ports: int
    n_points: int
    columns: list[str]
    f_min_hz: float
    f_max_hz: float
    truncated: bool = False
    non_numeric_rows: int = 0
    issues: list[str] = field(default_factory=list)
    freq_unit: str = "HZ"
    data_format: str = "RI"
    dialect: str = "openems"
    delimiter: str = ","
    comments: list[str] = field(default_factory=list)

    def to_fields(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "n_ports": self.n_ports,
            "n_points": self.n_points,
            "columns": len(self.columns),
            "column_names": self.columns,
            "f_min_hz": self.f_min_hz,
            "f_max_hz": self.f_max_hz,
            "freq_unit": self.freq_unit,
            "format": self.data_format,
            "truncated": self.truncated,
        }
        if self.dialect != "openems":
            data["vna_dialect"] = self.dialect
        if self.delimiter != ",":
            data["delimiter"] = self.delimiter
        if self.comments:
            data["comments"] = self.comments[:30]
        if self.non_numeric_rows:
            data["non_numeric_rows"] = self.non_numeric_rows
        if self.issues:
            data["issues"] = self.issues
        return data


def _infer_single_col(names: list[str]) -> int | None:
    """Detect phased-array single-column excitation headers like ``re_S11..re_S1501``.

    Returns the shared single-digit excitation column ``j`` (e.g. ``1``) when
    every compact column shares the same trailing digit and any underscore
    column agrees on ``j``, with at least two distinct ``i`` indices. If all
    4-digit columns are zero-padded ``..01`` (e.g. ``S0101..S1501``), returns
    ``None`` so 4-digit strings keep their ``(2, 2)`` split.
    """
    sep_j: set[int] = set()
    sep_i: set[int] = set()
    compact_digits: list[str] = []
    for name in names:
        cleaned = name.strip()
        m_sep = _PORT_COLUMN_SEP.match(cleaned)
        if m_sep:
            sep_i.add(int(m_sep.group(2)))
            sep_j.add(int(m_sep.group(3)))
            continue
        m_cmp = _PORT_COLUMN_COMPACT.match(cleaned)
        if m_cmp and len(m_cmp.group(2)) >= 2:
            compact_digits.append(m_cmp.group(2))
    if not compact_digits:
        return None
    # Distinguish zero-padded 4-digit S0101..S1501 (all ending in "01" with length 4)
    # from unpadded phased-array S11..S101..S1501 (has length 2/3 or non-"01" endings).
    four_digit = [d for d in compact_digits if len(d) == 4]
    has_len2_or_3 = any(len(d) in (2, 3) for d in compact_digits)
    if four_digit and not has_len2_or_3 and all(d[2:] == "01" for d in four_digit):
        return None
    trailing = {d[-1] for d in compact_digits}
    if len(trailing) != 1:
        return None
    col_digit = next(iter(trailing))
    if col_digit == "0":
        return None
    col_j = int(col_digit)
    if sep_j and sep_j != {col_j}:
        return None
    if four_digit and all(d[2] == "0" for d in four_digit) and not any(len(d) == 3 for d in compact_digits):
        return None
    distinct_i = {int(d[:-1]) for d in compact_digits if d[:-1]} | sep_i
    if len(distinct_i) >= 2 and all(i >= 1 for i in distinct_i):
        return col_j
    return None


def _infer_port_hint(names: list[str]) -> int | None:
    """Infer max port count from unambiguous columns (underscore or 2/4-digit)."""
    ports: set[int] = set()
    for name in names:
        cleaned = name.strip()
        m_sep = _PORT_COLUMN_SEP.match(cleaned)
        if m_sep:
            ports.update((int(m_sep.group(2)), int(m_sep.group(3))))
            continue
        m_cmp = _PORT_COLUMN_COMPACT.match(cleaned)
        if m_cmp and len(m_cmp.group(2)) in (2, 4):
            d = m_cmp.group(2)
            if len(d) == 2:
                ports.update((int(d[0]), int(d[1])))
            else:
                ports.update((int(d[:2]), int(d[2:])))
    return max(ports) if ports else None


def is_sparams_header(names: list[str]) -> bool:
    """Whether ``names`` is a recognised openEMS, Keysight PNA/ENA, or R&S ZVA/ZNB S-parameter header."""
    cleaned = [normalize_vna_header_col(name) for name in names]
    if not cleaned:
        return False
    # Classic openEMS format
    if cleaned[0].lower() == "freq_hz" and any(parse_port_column(name) is not None for name in cleaned[1:]):
        return True
    # VNA formats (Keysight PNA/ENA or R&S ZVA/ZNB): require an explicit-unit frequency column
    # and at least one VNA/openEMS S-parameter column (excludes plain suffix tables like f_ghz,s11_db).
    freq_idx = next((idx for idx, name in enumerate(cleaned) if parse_freq_column(name) is not None), -1)
    if freq_idx < 0:
        return False
    return any(
        idx != freq_idx and parse_vna_column(name) is not None
        for idx, name in enumerate(cleaned)
    )


def _infer_csv_format(kinds_seen: set[str]) -> str:
    if "re" in kinds_seen and "im" in kinds_seen:
        return "RI"
    if "db" in kinds_seen:
        return "DB"
    if "mag" in kinds_seen:
        return "MA"
    return "RI"


def read_sparams_csv(path: str | Path) -> SParamsCsvInfo | None:
    """Read header, dialect metadata, and frequency axis. None when this is not an S-parameter CSV."""
    ports: set[int] = set()
    kinds_seen: set[str] = set()
    with _open_vna_text(path) as handle:
        dialect = detect_vna_csv_dialect_from_stream(handle)
        if dialect is None:
            return None
        names = dialect.headers
        if not is_sparams_header(names):
            return None
        freq_idx = -1
        freq_unit = "HZ"
        freq_scale = 1.0
        for idx, name in enumerate(names):
            parsed_f = parse_freq_column(name)
            if parsed_f is not None:
                freq_idx = idx
                freq_unit, freq_scale = parsed_f
                break
        if freq_idx < 0:
            return None
        non_freq = [name for idx, name in enumerate(names) if idx != freq_idx]
        single_col = _infer_single_col(non_freq)
        hint = _infer_port_hint(non_freq)
        for name in non_freq:
            parsed = parse_vna_column(name, n_ports_hint=hint, single_col=single_col)
            if parsed is not None:
                kinds_seen.add(parsed[0])
                ports.update((parsed[1], parsed[2]))
        count = 0
        bad = 0
        f_min: float | None = None
        f_max: float | None = None
        prev_freq: float | None = None
        non_monotonic = False
        truncated = False
        delim = dialect.delimiter
        for line in handle:
            if is_vna_end_marker(line):
                break
            stripped = line.strip()
            if not stripped or stripped.startswith("!"):
                continue
            if freq_idx == 0 and '"' not in line:
                piece = line.split(delim, 1)[0].strip()
            else:
                cells = split_vna_row(line, delim)
                if len(cells) <= freq_idx:
                    continue
                piece = cells[freq_idx].strip()
            if not piece:
                continue
            try:
                frequency = _parse_vna_float(piece, delim) * freq_scale
            except ValueError:
                bad += 1
                continue
            if not math.isfinite(frequency):
                bad += 1
                continue
            count += 1
            if f_min is None or frequency < f_min:
                f_min = frequency
            if f_max is None or frequency > f_max:
                f_max = frequency
            if prev_freq is not None and frequency < prev_freq:
                non_monotonic = True
            prev_freq = frequency
            if count >= _MAX_ROWS:
                truncated = True
                break
    if not ports or f_min is None or f_max is None:
        return None
    info = SParamsCsvInfo(
        n_ports=max(ports),
        n_points=count,
        columns=names,
        f_min_hz=f_min,
        f_max_hz=f_max,
        truncated=truncated,
        non_numeric_rows=bad,
        freq_unit=freq_unit,
        data_format=_infer_csv_format(kinds_seen),
        dialect=dialect.dialect,
        delimiter=dialect.delimiter,
        comments=dialect.comments,
    )
    if count < 2 or non_monotonic:
        info.issues.append("the frequency column does not run upwards")
    return info


def _json_db(mag_sq: float) -> float | str:
    if mag_sq <= 0.0:
        return "-inf"
    return round(10.0 * math.log10(mag_sq), 4)


def summarize_sparams_csv(path: str | Path) -> dict[str, Any] | None:
    """Compute a lightweight derived quality summary for an S-parameter CSV.

    Returns ``s11``/``s21`` (and any other complete ``re_Sij/im_Sij`` pairs present
    in partial-port CSVs, as well as Keysight / R&S VNA CSVs) with min/max dB and
    ``bw_10db`` span on diagonal terms.
    """
    with _open_vna_text(path) as handle:
        dialect = detect_vna_csv_dialect_from_stream(handle)
        if dialect is None:
            return None
        names = dialect.headers
        if not is_sparams_header(names):
            return None
        freq_idx = -1
        freq_scale = 1.0
        for idx, name in enumerate(names):
            parsed_f = parse_freq_column(name)
            if parsed_f is not None:
                freq_idx = idx
                _, freq_scale = parsed_f
                break
        if freq_idx < 0:
            return None
        non_freq = [name for idx, name in enumerate(names) if idx != freq_idx]
        single_col = _infer_single_col(non_freq)
        hint = _infer_port_hint(non_freq)
        re_cols: dict[tuple[int, int], int] = {}
        im_cols: dict[tuple[int, int], int] = {}
        db_cols: dict[tuple[int, int], int] = {}
        mag_cols: dict[tuple[int, int], int] = {}
        for idx, name in enumerate(names):
            if idx == freq_idx:
                continue
            parsed = parse_vna_column(name, n_ports_hint=hint, single_col=single_col)
            if parsed is None:
                continue
            kind, i, j = parsed
            if kind == "re":
                re_cols[(i, j)] = idx
            elif kind == "im":
                im_cols[(i, j)] = idx
            elif kind == "db":
                db_cols[(i, j)] = idx
            elif kind == "mag":
                mag_cols[(i, j)] = idx

        pairs: dict[tuple[int, int], tuple[str, tuple[int, ...]]] = {}
        for ij in sorted(set(re_cols) & set(im_cols)):
            pairs[ij] = ("ri", (re_cols[ij], im_cols[ij]))
        for ij, col in sorted(db_cols.items()):
            pairs.setdefault(ij, ("db", (col,)))
        for ij, col in sorted(mag_cols.items()):
            pairs.setdefault(ij, ("mag", (col,)))
        if not pairs:
            return None

        max_idx = max([freq_idx, *(idx for _kind, idxs in pairs.values() for idx in idxs)])
        mins: dict[tuple[int, int], tuple[float, float]] = {}
        maxs: dict[tuple[int, int], tuple[float, float]] = {}
        bws: dict[tuple[int, int], list[float]] = {}
        delim = dialect.delimiter

        rows_seen = 0
        for raw in handle:
            if rows_seen >= _MAX_ROWS:
                break
            if is_vna_end_marker(raw):
                break
            stripped = raw.strip()
            if not stripped or stripped.startswith("!"):
                continue
            cells = split_vna_row(raw, delim)
            if len(cells) <= max_idx:
                continue
            try:
                freq = _parse_vna_float(cells[freq_idx], delim) * freq_scale
            except ValueError:
                continue
            if not math.isfinite(freq):
                continue
            rows_seen += 1
            for ij, (kind, idxs) in pairs.items():
                try:
                    if kind == "ri":
                        re_v = _parse_vna_float(cells[idxs[0]], delim)
                        im_v = _parse_vna_float(cells[idxs[1]], delim)
                        if not (math.isfinite(re_v) and math.isfinite(im_v)):
                            continue
                        sq = re_v * re_v + im_v * im_v
                    elif kind == "db":
                        db_v = _parse_vna_float(cells[idxs[0]], delim)
                        if not math.isfinite(db_v):
                            continue
                        sq = 10.0 ** (db_v / 10.0)
                    else:
                        mag_v = _parse_vna_float(cells[idxs[0]], delim)
                        if not math.isfinite(mag_v) or mag_v < 0.0:
                            continue
                        sq = mag_v * mag_v
                except ValueError:
                    continue
                if not math.isfinite(sq):
                    continue
                cur_min = mins.get(ij)
                if cur_min is None or sq < cur_min[0]:
                    mins[ij] = (sq, freq)
                cur_max = maxs.get(ij)
                if cur_max is None or sq > cur_max[0]:
                    maxs[ij] = (sq, freq)
                if ij[0] == ij[1] and sq <= 0.1:  # <= -10 dB
                    cur_bw = bws.get(ij)
                    if cur_bw is None:
                        bws[ij] = [freq, freq]
                    else:
                        cur_bw[0] = min(cur_bw[0], freq)
                        cur_bw[1] = max(cur_bw[1], freq)

    n_ports = max(max(i, j) for i, j in pairs)
    out: dict[str, Any] = {}
    for ij in sorted(mins):
        i, j = ij
        key = f"s{i}_{j}" if n_ports >= 10 else f"s{i}{j}"
        info: dict[str, Any] = {
            "min_db": _json_db(mins[ij][0]),
            "f_at_min_hz": mins[ij][1],
            "max_db": _json_db(maxs[ij][0]),
            "f_at_max_hz": maxs[ij][1],
        }
        bw = bws.get(ij)
        if bw is not None:
            info["bw_10db"] = {
                "low_hz": bw[0],
                "high_hz": bw[1],
                "span_hz": round(bw[1] - bw[0], 6),
            }
        out[key] = info
    return out or None


def looks_like_sparams(path: str | Path) -> bool:
    """A cheap test used before committing to a folder: name, or the detected VNA/openEMS header."""
    if Path(path).name.lower() in ("sparams.csv", "sparameters.csv", "s_params.csv"):
        return True
    try:
        with _open_vna_text(path) as handle:
            dialect = detect_vna_csv_dialect_from_stream(handle)
    except OSError:
        return False
    return dialect is not None and is_sparams_header(dialect.headers)
