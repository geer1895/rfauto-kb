"""Standalone S-parameter files: Touchstone 1.0/2.0, CITIfile and MDIF.

The header, the port count and the sweep of a Touchstone file come from the
shared streaming reader (``readers/touchstone.py``); its field names are kept,
so a filter that works on a run folder works here too. Both ``extract()`` and
``read_curve()`` share the exact same underlying point assemblers so there is
no duplicate parser and no disagreement between extraction and plotting.

Touchstone ``DB`` is dB-magnitude plus phase angle in degrees:
``10 ** (db / 20) * exp(j * radians(angle))``. Consequently ``DB``, ``MA`` and
``RI`` all support complex reciprocity deviation, SVD passivity checks (when
numpy is installed and a full square matrix is present), and complex
``read_curve`` output.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..readers.touchstone import (
    _FREQ_MULTIPLIER,
    TouchstoneInfo,
    _to_float,
    info_from_parsed,
    iter_points_1x,
    iter_points_2x,
    param_name,
    parse_option_line,
    parse_touchstone_stream,
    ports_from_name,
)
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields
from .hdl import _searchable

MAX_MB = 64
MAX_COMMENTS = 30
MAX_ENTRIES = 64  # matrix entries whose extremes are kept, which is eight ports
MAX_BLOCKS = 50
MAX_SVD_POINTS = 50_000  # singular values are computed for at most this many points
_CURVE_MAX_ROWS = 100_000  # rows read per MDIF block, enough to draw from

_VNA_HEADER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"rohde\s*(?:&|and)\s*schwarz", re.IGNORECASE),
    re.compile(r"\br\s*&\s*s\b", re.IGNORECASE),
    re.compile(r"\b(?:zva|znb|zna|zvb|zvl|znd)\d*\b", re.IGNORECASE),
    re.compile(r"\bkeysight\b.*?\b(?:pna|ena|e5071|e5072|e5080|n52\d\d|fieldfox)\b", re.IGNORECASE),
    re.compile(r"\bagilent\b.*?\b(?:pna|ena|e5071|e5072|e5080|n52\d\d)\b", re.IGNORECASE),
    re.compile(r"\be5071[a-c]?\b|\bpna-?x?\b", re.IGNORECASE),
    re.compile(r"\banritsu\b.*?\bshockline\b|\bshockline\b", re.IGNORECASE),
    re.compile(r"\bcopper\s+mountain\b", re.IGNORECASE),
)
_EM_HEADER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rfauto-helm", re.compile(r"\brfauto[-_]helm\b", re.IGNORECASE)),
    ("hfss", re.compile(r"\bhfss\b", re.IGNORECASE)),
    ("cst", re.compile(r"\bcst\b", re.IGNORECASE)),
    ("sonnet", re.compile(r"\bsonnet\b", re.IGNORECASE)),
    ("ansys", re.compile(r"\bansys\b", re.IGNORECASE)),
)


def infer_sparam_provenance(comments: Iterable[str]) -> dict[str, Any]:
    """Infer deterministic solver / fidelity_tier from the first 30 comment lines.

    Ambiguous headers (mixing VNA and EM solver cues, or multiple distinct EM
    solvers) return ``{}`` so callers leave ``solver``/``fidelity_tier`` blank.
    Never sets ``contract_verified`` or ``real_solver`` (seven-state separation).
    """
    sample = list(comments)[:MAX_COMMENTS]
    if not sample:
        return {}
    has_vna = False
    em_solvers: set[str] = set()
    for raw in sample:
        line = str(raw or "")
        if not line.strip():
            continue
        if any(pat.search(line) for pat in _VNA_HEADER_PATTERNS):
            has_vna = True
        for solver_name, pat in _EM_HEADER_PATTERNS:
            if pat.search(line):
                em_solvers.add(solver_name)
    # "ANSYS HFSS" unambiguously identifies HFSS rather than generic ANSYS.
    if "hfss" in em_solvers and "ansys" in em_solvers:
        em_solvers.discard("ansys")
    if has_vna and em_solvers:
        return {}
    if len(em_solvers) > 1:
        return {}
    if has_vna:
        return {
            "fidelity_tier": "vna_measurement",
            "fidelity_derived": True,
            "fidelity_provenance": {
                "solver": "",
                "fidelity_tier": "vna_measurement",
                "fidelity_derived": True,
                "derived": True,
                "source": "header_comment",
            },
        }
    if len(em_solvers) == 1:
        solver = next(iter(em_solvers))
        return {
            "solver": solver,
            "fidelity_tier": "em_simulation",
            "fidelity_derived": True,
            "fidelity_provenance": {
                "solver": solver,
                "fidelity_tier": "em_simulation",
                "fidelity_derived": True,
                "derived": True,
                "source": "header_comment",
            },
        }
    return {}

_DERIVED = "extrema of the recorded magnitudes, no interpolation"
_DB_FROM = {
    "DB": "the dB column as written",
    "MA": "20*log10 of the recorded MA magnitude",
    "RI": "20*log10(|re+j*im|) of the recorded RI pair",
}
_TOUCHSTONE = ("s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp")
_TOUCHSTONE_PATTERN = re.compile(r"^s\d+p$", re.IGNORECASE)
_OTHER = {"ts": "Touchstone 2.0", "cti": "CITIfile", "cit": "CITIfile", "cta": "CITIfile", "cft": "CITIfile", "mdf": "MDIF"}
_NONLINEAR = {"xnp": "Keysight X-Parameters", "p2d": "P2D nonlinear RF"}
_BINARY_CONTAINER_MAGICS = (
    b"\x89HDF\r\n\x1a\n",
    b"PK\x03\x04",
    b"SQLite format 3\x00",
)
_XPARAM_COL = re.compile(
    r"X(?:[0-9_]+)?(?:_[A-Za-z]+)?\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)",
    re.IGNORECASE,
)
_VAR_DECL = re.compile(r"^VAR\s+([A-Za-z_][\w.]*)\s*(?:\([^)]*\))?\s*=\s*(.+)$", re.IGNORECASE)
_KV_DECL = re.compile(
    r"^(numports|num_ports|nports|n_ports|ports|nharmonics|n_harmonics|nharm|n_harm|numharmonics|num_harmonics|harmonics|maxharm|max_harm|fundamental|f_fund|fund|freq_fund|fundamental_hz|fundamental_ghz|z0|refz)\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_BIAS_NAME = re.compile(
    r"^(?:[vi](?:dc|dd|ds|gs|ss|cc|ce|be|bias|[bcdgs])?\d*|bias(?:_\w+)?|temp(?:erature)?)$",
    re.IGNORECASE,
)
_NUM_WITH_UNIT = re.compile(r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?)\s*(GHZ|MHZ|KHZ|HZ)?\s*$", re.IGNORECASE)
_UNITS = {"HZ", "KHZ", "MHZ", "GHZ"}
_TS_CODE_MARKER = re.compile(
    r"(?m)^\s*(?:export\s+|import\s+|interface\s+|type\s+[A-Za-z_]\w*\s*=|"
    r"(?:async\s+)?function\s+[A-Za-z_]\w*|class\s+[A-Za-z_]\w*|"
    r"(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=\n]+)?=)"
)
_TS_DEF_PATTERN = re.compile(
    r"\b(?:(?:async\s+)?function\s*\*?\s*(?P<function>[A-Za-z_$][\w$]*)"
    r"|class\s+(?P<class>[A-Za-z_$][\w$]*)"
    r"|interface\s+(?P<interface>[A-Za-z_$][\w$]*)"
    r"|type\s+(?P<type>[A-Za-z_$][\w$]*)\s*="
    r"|(?:const|let|var)\s+(?P<arrow_function>[A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*"
    r"(?:async\s*)?(?:function\b|\([^()]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>))"
)


def _looks_like_typescript(text: str) -> bool:
    """Return True when a non-Touchstone ``.ts`` file looks like TypeScript/JS source."""
    stripped = text.lstrip()
    if stripped.startswith(("//", "/*")):
        return bool(_TS_CODE_MARKER.search(text) or any(tok in text for tok in ("=>", "{", ";")))
    return bool(_TS_CODE_MARKER.search(text))


def _typescript_draft(ctx: ExtractContext, text: str) -> AssetDraft:
    """Emit a searchable Level.PARSED ``script`` draft for TypeScript ``.ts`` source files."""
    rec = ctx.file
    lines = text.splitlines()
    defs: list[str] = []
    comments: list[str] = []
    for line in lines:
        s = line.strip()
        if s.startswith("//"):
            body = s[2:].strip()
            if body and len(comments) < MAX_COMMENTS:
                comments.append(body[:240])
            continue
        for m in _TS_DEF_PATTERN.finditer(line):
            for val in m.groupdict().values():
                if val and val not in defs:
                    defs.append(val)
    searchable = "\n".join(dict.fromkeys([rec.name, *comments[:12], *defs[:120]]))
    return AssetDraft(
        kind="script",
        title=rec.name,
        locator="root",
        text=searchable or rec.name,
        fields={
            **catalog_fields(rec),
            "language": "typescript",
            "n_lines": len(lines),
            "n_definitions": len(defs),
            "definitions": defs[:120],
            "note": "disambiguated from Touchstone 2.0 (.ts): indexed as TypeScript source",
        },
        tags=["script", "typescript", "ts"],
        level=Level.PARSED,
        method="deterministic",
        evidence={"text_sha256": text_hash(searchable or rec.name), "lines": len(lines)},
    )


def _is_touchstone_ext(ext: str) -> bool:
    """Whether ``ext`` matches a Touchstone 1.x/2.0 ``.sNp`` extension (including ``.s12p``, ``.s100p``)."""
    low = ext.lstrip(".").lower()
    return low in _TOUCHSTONE or _TOUCHSTONE_PATTERN.match(low) is not None
_ARRAY = re.compile(r"([SZY])\[(\d+)\s*,\s*(\d+)\]", re.IGNORECASE)
_COLUMN = re.compile(r"n(\d+)_?(\d+)[xy]|s\[(\d+)\s*,\s*(\d+)\]", re.IGNORECASE)
_N_COLUMN = re.compile(r"n(\d+)_?(\d+)([xy])", re.IGNORECASE)
_NUMBER_PREFIX = re.compile(r"[-+0-9.EeDd]+")  # a CITIfile VAR_LIST value carries its unit behind it
_NAME_IJ_SEP = re.compile(r"^s(\d+)_(\d+)$", re.IGNORECASE)
_NAME_IJ_COMPACT = re.compile(r"^s(\d+)$", re.IGNORECASE)
_CITI_PAIRS = {"RI": "RI", "MA": "MA", "MAGANGLE": "MA", "MAI": "MA", "DB": "DB", "DBANGLE": "DB", "MAG": None}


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
    """What the ``#`` option line states, parsed with free token order and spec defaults."""
    return parse_option_line(line)


def _finite(value: float) -> float | None:
    """A dB value fit for JSON; non-finite values become ``None`` (JSON null)."""
    return value if math.isfinite(value) else None


def _db(first: float, second: float, data_format: str) -> float:
    """The magnitude in dB of one recorded pair. A converted value is kept to four decimals."""
    if data_format == "DB":
        return first
    square = first * first if data_format == "MA" else first * first + second * second
    if square == 0:
        return -math.inf
    return round(10 * math.log10(square), 4) if square > 0 else math.nan


def _complex(first: float, second: float, data_format: str) -> complex | None:
    """The recorded pair as a complex number for RI, MA, or DB (dB magnitude + degrees)."""
    if data_format == "RI":
        return complex(first, second)
    if data_format == "MA":
        rad = math.radians(second)
        return first * complex(math.cos(rad), math.sin(rad))
    if data_format == "DB":
        if math.isnan(first) or math.isnan(second):
            return complex(math.nan, math.nan)
        if math.isinf(first) and first < 0:
            return 0j
        if not math.isfinite(first) or not math.isfinite(second):
            return complex(math.nan, math.nan)
        try:
            mag = 10.0 ** (first / 20.0)
        except OverflowError:
            return None
        rad = math.radians(second)
        return mag * complex(math.cos(rad), math.sin(rad))
    return None


def _parse_s_name(name: str, n_ports_hint: int | None = None) -> tuple[int, int] | None:
    """Parse ``sij`` / ``si_j`` into 1-based ``(i, j)`` indices for arbitrary port counts."""
    m = _NAME_IJ_SEP.match(name)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _NAME_IJ_COMPACT.match(name)
    if not m:
        return None
    digits = m.group(1)
    if len(digits) == 2:
        return int(digits[0]), int(digits[1])
    if len(digits) == 4:
        return int(digits[:2]), int(digits[2:])
    if len(digits) == 3:
        c1 = (int(digits[:2]), int(digits[2]))
        c2 = (int(digits[0]), int(digits[1:]))
        if n_ports_hint is not None:
            fit1 = 1 <= c1[0] <= n_ports_hint and 1 <= c1[1] <= n_ports_hint
            fit2 = 1 <= c2[0] <= n_ports_hint and 1 <= c2[1] <= n_ports_hint
            if fit1 and not fit2:
                return c1
            if fit2 and not fit1:
                return c2
        if digits[1] == "0":
            return c1
        return c2
    if len(digits) > 4 and len(digits) % 2 == 0:
        half = len(digits) // 2
        return int(digits[:half]), int(digits[half:])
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
        self.recip_mag = False  # magnitudes only: the format carries no phase
        self.sigma: tuple[float, float] | None = None  # (largest singular value, frequency)
        self.sigma_points = 0
        self.square = True  # stays true only while every point is a full square matrix

    def add(self, frequency: float, names: list[str], pairs: list[tuple[float, float]]) -> None:
        if self.omitted:
            return
        values = dict(zip(names, pairs, strict=True))
        size = math.isqrt(len(values))
        hint = size if size * size == len(values) else None

        by_ij: dict[tuple[int, int], tuple[float, float]] = {}
        name_by_ij: dict[tuple[int, int], str] = {}
        for name, pair in values.items():
            ij = _parse_s_name(name, n_ports_hint=hint)
            if ij is not None:
                by_ij[ij] = pair
                name_by_ij[ij] = name

        # Reflection -10 dB bandwidth span
        for (i, j), (first, second) in by_ij.items():
            if i == j:
                magnitude = _db(first, second, self.fmt)
                if magnitude != magnitude or magnitude > -10:
                    continue
                key = name_by_ij[(i, j)]
                span = self.band.get(key)
                if span is None:
                    self.band[key] = [frequency, frequency]
                else:
                    span[0], span[1] = min(span[0], frequency), max(span[1], frequency)

        # Reciprocity deviation (complex for RI, MA, DB)
        for (i, j), one in by_ij.items():
            if i >= j:
                continue
            two = by_ij.get((j, i))
            if two is None:
                continue
            if self.fmt in ("MA", "RI", "DB"):
                c1, c2 = _complex(*one, self.fmt), _complex(*two, self.fmt)
                if c1 is None or c2 is None:
                    continue
                if not (math.isfinite(c1.real) and math.isfinite(c1.imag)
                        and math.isfinite(c2.real) and math.isfinite(c2.imag)):
                    continue
                difference = abs(c1 - c2)
                deviation = round(20 * math.log10(difference), 4) if difference else -math.inf
            else:
                deviation = round(abs(_db(*one, self.fmt) - _db(*two, self.fmt)), 4)
                self.recip_mag = True
            if self.recip is None or deviation > self.recip[0]:
                self.recip = (deviation, frequency)

        # SVD passivity check (requires full square matrix of all (1..size, 1..size))
        if self.fmt not in ("MA", "RI", "DB") or size == 0 or size * size != len(by_ij):
            self.square = False
            return
        expected_keys = {(r + 1, c + 1) for r in range(size) for c in range(size)}
        if not expected_keys.issubset(by_ij):
            self.square = False
            return
        if self.np is None or self.sigma_points >= MAX_SVD_POINTS:
            return

        matrix = []
        finite = True
        for row in range(size):
            line = []
            for column in range(size):
                value = _complex(*by_ij[(row + 1, column + 1)], self.fmt)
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
            quality[f"{name}_bw_10db"] = {
                "low_hz": low,
                "high_hz": high,
                "span_hz": round(high - low, 6),
            }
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
        parts = [
            "the -10 dB bandwidth of a reflection is the span from the first to the last "
            "recorded frequency at or below -10 dB, with no contiguity check"
        ]
        if self.recip is not None:
            if self.recip_mag:
                parts.append(
                    "reciprocity deviation is the largest |dB(Sij) - dB(Sji)| over the "
                    "recorded points, magnitudes only because the file states no phase"
                )
            else:
                parts.append(
                    "reciprocity deviation is the largest 20*log10(|Sij - Sji|) over the "
                    "recorded points"
                )
        if self.sigma is not None:
            parts.append(
                "the largest singular value of the recorded square matrix at each point "
                "was computed with numpy; above 1 the matrix is not passive"
                + (
                    f", computed for the first {MAX_SVD_POINTS:,} points only"
                    if self.sigma_points >= MAX_SVD_POINTS
                    else ""
                )
            )
        elif self.np is None:
            parts.append("no singular values: numpy is not installed")
        elif not self.square:
            parts.append("no singular values: the matrix is not a full square at every recorded point")
        return "; ".join(parts) + "; nothing is interpolated"


def _update_peak(
    peak: dict[str, dict[str, Any]],
    at_hz: float,
    names: list[str],
    pairs: list[tuple[float, float]],
    data_format: str,
    ports: int | None,
) -> None:
    """Update per-parameter extrema (diagonal min_db, off-diagonal max_db)."""
    for name, (first, second) in zip(names, pairs, strict=False):
        ij = _parse_s_name(name, n_ports_hint=ports)
        diagonal = ij is not None and ij[0] == ij[1]
        magnitude = _db(first, second, data_format)
        if magnitude != magnitude:
            continue
        if diagonal:
            entry = peak.setdefault(name, {"min_db": None, "f_at_min_hz": None})
            if entry["min_db"] is None or magnitude < entry["min_db"]:
                entry["min_db"], entry["f_at_min_hz"] = magnitude, at_hz
        else:
            entry = peak.setdefault(name, {"max_db": None, "f_at_max_hz": None})
            if entry["max_db"] is None or magnitude > entry["max_db"]:
                entry["max_db"], entry["f_at_max_hz"] = magnitude, at_hz


def _finalize_peak(peak: dict[str, dict[str, Any]]) -> None:
    for entry in peak.values():
        for key in ("min_db", "max_db"):
            if key in entry and entry[key] is not None:
                entry[key] = _finite(entry[key])


def _second_pass_stream(parsed: dict[str, Any], info: TouchstoneInfo, np: Any) -> dict[str, Any]:
    """Compute extrema, frequency axis, comments and quality over a parsed Touchstone 1.x stream."""
    ports = info.n_ports
    assert ports is not None
    why = ""
    if info.data_format not in _DB_FROM:
        why = "no data format is recorded"
    elif ports * ports > MAX_ENTRIES:
        why = f"there are more than {math.isqrt(MAX_ENTRIES)} ports"

    quality = _Quality(info.data_format, info.parameter, np)
    peak: dict[str, dict[str, Any]] = {}
    low = high = None

    point_iter, noise_rows = iter_points_1x(parsed, info)
    for at_hz, names, pairs in point_iter:
        if not math.isfinite(at_hz) or at_hz < 0.0:
            continue
        freq_recorded = at_hz / info.freq_multiplier if info.freq_multiplier else at_hz
        low = freq_recorded if low is None else min(low, freq_recorded)
        high = freq_recorded if high is None else max(high, freq_recorded)
        if not why:
            quality.add(at_hz, names, pairs)
            _update_peak(peak, at_hz, names, pairs, info.data_format, ports)  # type: ignore[arg-type]

    _finalize_peak(peak)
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
        "comments": parsed["comments"][:MAX_COMMENTS],
        "derived": derived,
        "derived_method": _DERIVED,
        **({"derived_omitted": f"{why}: the magnitudes were not walked"} if why else {}),
        **({} if why else {"derived_db_from": _DB_FROM[info.data_format]}),  # type: ignore[index]
    }


def _touchstone_two(text: str, np: Any) -> dict[str, Any] | None:
    """Parse Touchstone 2.0 using the shared streaming parser."""
    parsed = parse_touchstone_stream(text)
    stated = parsed["stated"]
    if "version" not in stated:
        return None
    blocks = parsed["blocks"]
    option = parsed["option"] or {}
    network = parsed["network_rows"]
    noise_rows = parsed["noise_rows"]
    point_iter, meta = iter_points_2x(parsed)
    ports = meta["n_ports"]
    sparse = meta["sparse"]

    derived: dict[str, Any] = {
        "has_noise_data": "noise data" in (block.lower() for block in blocks) or noise_rows > 0,
        "n_data_rows": len(network),
        "n_noise_rows": noise_rows,
    }
    fields: dict[str, Any] = {
        "file_format": "touchstone_2",
        "version_2": True,
        "format_version": stated["version"],
        "n_ports": ports,
        "n_points": _whole(stated.get("number of frequencies")),
        "blocks": blocks[:MAX_BLOCKS],
        "comments": parsed["comments"][:MAX_COMMENTS],
    }
    fields.update({key: value for key, value in option.items() if value is not None})
    how = (
        "n_ports and n_points are what the [Number of Ports] and [Number of Frequencies] blocks "
        "state; data rows were counted in [Network Data]; a [Noise Data] block is noise data"
    )
    reference = _numbers(stated.get("reference", ""))
    if reference:
        fields["reference_impedances"] = [round(value, 6) for value in reference[:64]]
    if stated.get("matrix format"):
        fields["matrix_format"] = stated["matrix format"][:40]
    if stated.get("port order"):
        fields["port_order"] = stated["port order"][:200]
    if parsed.get("two_port_data_order"):
        fields["two_port_data_order"] = parsed["two_port_data_order"]
    if parsed.get("mixed_mode_order"):
        fields["mixed_mode_order"] = parsed["mixed_mode_order"][:300]
    if parsed.get("port_reference_ohms"):
        fields["port_reference_ohms"] = [round(value, 6) for value in parsed["port_reference_ohms"][:64]]
    if parsed.get("port_names"):
        fields["port_names"] = dict(parsed["port_names"])
    if parsed.get("is_renormalized") is not None:
        fields["is_renormalized"] = parsed["is_renormalized"]

    if meta["assembled"] and not sparse:
        multiplier = meta["multiplier"]
        data_format = str(option.get("format") or "").upper()
        quality = _Quality(option.get("format"), option.get("parameter"), np)
        peak: dict[str, dict[str, Any]] = {}
        collect_peak = data_format in _DB_FROM and bool(ports) and (ports * ports <= MAX_ENTRIES)
        low = high = None
        points = 0
        for frequency, names, pairs in point_iter:
            if not math.isfinite(frequency) or frequency < 0.0:
                continue
            points += 1
            low = frequency if low is None else min(low, frequency)
            high = frequency if high is None else max(high, frequency)
            quality.add(frequency, names, pairs)
            if collect_peak:
                _update_peak(peak, frequency, names, pairs, data_format, ports)
        if points:
            if collect_peak and peak:
                _finalize_peak(peak)
                derived.update(peak)
            fields["n_points_recorded"] = points
            fields["f_min_hz"] = low
            fields["f_max_hz"] = high
            fields["freq_range_recorded"] = {
                "min": low / multiplier,
                "max": high / multiplier,
                "unit": fields.get("freq_unit"),
            }
            numbers, method, omitted = quality.result()
            if numbers:
                derived["quality"] = numbers
                derived["quality_method"] = method
            elif omitted:
                derived["quality_omitted"] = omitted
            how += "; the rows of [Network Data] were assembled into points and walked like 1.x data"
    elif sparse:
        derived["quality_omitted"] = (
            "the [Matrix Format] block states a sparse matrix: entries are counted, not assembled"
        )
    fields["derived"] = derived
    fields["derived_method"] = how
    return fields


def _whole(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdigit() else None


def _var_values(raw: str) -> list[tuple[float, str]]:
    """The numbers of a VAR_LIST line, each with the unit suffix it carries (``0GHZ``)."""
    out: list[tuple[float, str]] = []
    for token in raw.replace(",", " ").split():
        match = _NUMBER_PREFIX.match(token)
        if not match:
            continue
        try:
            out.append((_to_float(match.group(0)), token[match.end() :].strip().upper()))
        except ValueError:
            continue
    return out


# --------------------------------------------------------------------- CITIfile (shared)


def _parse_citifile(text: str) -> dict[str, Any] | None:
    stated: dict[str, str] = {}
    variables, arrays, constants = [], [], []
    var_list: list[tuple[float, str]] = []
    segments: list[list[list[float]]] = []
    inside = listing = seg_listing = False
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
            variables.append({
                "name": rest[0] if rest else "",
                "format": rest[1] if len(rest) > 1 else "",
                "n_points": _whole(rest[2]) if len(rest) > 2 else None,
            })
        elif keyword == "DATA":
            arrays.append({
                "name": rest[0] if rest else "",
                "format": rest[1] if len(rest) > 1 else "",
            })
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
        elif keyword == "SEG_LIST_BEGIN":
            seg_listing = True
        elif keyword == "SEG_LIST_END":
            seg_listing = False
        elif seg_listing and keyword == "SEG" and len(rest) >= 3:
            parsed_seg = _var_values(" ".join(rest[:2]))
            n_seg = _whole(rest[2])
            if len(parsed_seg) == 2 and n_seg is not None and n_seg >= 1:
                f0, u0 = parsed_seg[0]
                f1, u1 = parsed_seg[1]
                unit_seg = u0 or u1 or "HZ"
                if n_seg == 1:
                    var_list.append((f0, unit_seg))
                else:
                    step = (f1 - f0) / (n_seg - 1)
                    for k in range(n_seg):
                        var_list.append((f0 + step * k, unit_seg))
        elif listing:
            var_list.extend(_var_values(raw))
        elif inside:
            numbers = _numbers(raw)
            if numbers is not None:
                segments[-1].append(numbers)
                data_rows += 1
    if "format_version" not in stated:
        return None
    return {
        "stated": stated,
        "variables": variables,
        "arrays": arrays,
        "constants": constants,
        "var_list": var_list,
        "segments": segments,
        "data_rows": data_rows,
    }


def _iter_citi_points(
    parsed: dict[str, Any],
) -> tuple[Iterator[tuple[float, list[str], list[tuple[float, float]]]], dict[str, Any]]:
    """Shared CITIfile point iterator supporting both multi-segment and single-segment layouts.

    - Standard multi-segment CITIfile: one ``BEGIN/END`` segment per declared
      ``DATA`` array, aligned via ``zip(arrays, segments)``.
    - Legacy single-segment layout: one ``BEGIN/END`` segment whose rows hold
      all declared arrays concatenated on each line.
    """
    arrays = parsed["arrays"]
    segments = parsed["segments"]
    var_list = parsed["var_list"]
    unit = next((suffix for _v, suffix in var_list if suffix in _UNITS), "HZ" if var_list else "")
    meta: dict[str, Any] = {
        "unit": unit or None,
        "format": None,
        "freq_range_recorded": (
            {
                "min": min(v for v, _s in var_list),
                "max": max(v for v, _s in var_list),
                "unit": unit or None,
            }
            if var_list
            else None
        ),
        "aligned": False,
        "error": "",
    }
    if not arrays or not segments:
        meta["error"] = "the file declares no data arrays or holds no data segments"
        return iter(()), meta

    formats = [_CITI_PAIRS.get(str(a["format"]).upper()) for a in arrays]
    names: list[str] = []
    for a in arrays:
        match = _ARRAY.fullmatch(str(a["name"]))
        if match:
            i, j = int(match.group(2)), int(match.group(3))
            names.append(f"s{i}_{j}" if max(i, j) >= 10 else f"s{i}{j}")
        else:
            names.append("")
    first_fmt = next((f for f in formats if f is not None), None)
    meta["format"] = first_fmt

    # Layout 1: multi-segment (one BEGIN/END segment per DATA array)
    if len(segments) == len(arrays) and len(arrays) > 1:
        per_seg_widths = [2 if fmt else 1 for fmt in formats]
        widths_ok = all(
            seg and all(len(row) == w for row in seg)
            for seg, w in zip(segments, per_seg_widths, strict=False)
        )
        lengths = {len(seg) for seg in segments}
        if widths_ok and len(lengths) == 1:
            n_pts = next(iter(lengths))
            if not unit or len(var_list) != n_pts:
                meta["error"] = (
                    "the independent variable's values do not line up with the rows, or carry no frequency unit"
                )
                return iter(()), meta
            if first_fmt is None:
                meta["error"] = f"the data arrays record no phase (format {arrays[0]['format']!r})"
                return iter(()), meta
            mult = _FREQ_MULTIPLIER[unit]
            meta["aligned"] = True
            meta["n_points"] = n_pts

            def _gen_multi() -> Iterator[tuple[float, list[str], list[tuple[float, float]]]]:
                for pt_idx, at in enumerate(var_list):
                    out_names: list[str] = []
                    out_pairs: list[tuple[float, float]] = []
                    for (name, fmt), seg in zip(zip(names, formats, strict=False), segments, strict=False):
                        if not name or not fmt or pt_idx >= len(seg) or len(seg[pt_idx]) < 2:
                            continue
                        row = seg[pt_idx]
                        out_names.append(name)
                        out_pairs.append((row[0], row[1]))
                    yield at[0] * mult, out_names, out_pairs

            return _gen_multi(), meta

    # Layout 2: single-segment (or concatenated segments) where each row holds all arrays
    width = sum(2 if fmt else 1 for fmt in formats)
    rows = [row for segment in segments for row in segment]
    if width < 2 or not rows or any(len(row) != width for row in rows):
        meta["error"] = "the data rows do not line up with the declared arrays"
        return iter(()), meta
    if len(var_list) != len(rows) or not unit:
        meta["error"] = (
            "the independent variable's values do not line up with the rows, or carry no frequency unit"
        )
        return iter(()), meta
    if first_fmt is None:
        meta["error"] = f"the first data array records no phase (format {arrays[0]['format']!r})"
        return iter(()), meta
    mult = _FREQ_MULTIPLIER[unit]
    meta["aligned"] = True
    meta["n_points"] = len(rows)

    def _gen_flat() -> Iterator[tuple[float, list[str], list[tuple[float, float]]]]:
        for at, row in zip(var_list, rows, strict=True):
            cursor = 0
            out_names: list[str] = []
            out_pairs: list[tuple[float, float]] = []
            for name, fmt in zip(names, formats, strict=True):
                if not name or not fmt:
                    cursor += 2 if fmt else 1
                    continue
                out_names.append(name)
                out_pairs.append((row[cursor], row[cursor + 1]))
                cursor += 2
            yield at[0] * mult, out_names, out_pairs

    return _gen_flat(), meta


def _citifile(text: str, np: Any) -> dict[str, Any] | None:
    parsed = _parse_citifile(text)
    if parsed is None:
        return None
    arrays = parsed["arrays"]
    segments = parsed["segments"]
    indexed = [match for match in (_ARRAY.fullmatch(a["name"]) for a in arrays) if match]
    highest = max((max(int(m.group(2)), int(m.group(3))) for m in indexed), default=0)
    square = highest * highest == len(indexed)
    derived: dict[str, Any] = {
        "n_segments": len(segments),
        "n_data_rows": parsed["data_rows"],
        "n_ports": highest if highest and square else None,
    }
    fields: dict[str, Any] = {
        "file_format": "citifile",
        **parsed["stated"],
        "variables": parsed["variables"][:20],
        "data_arrays": arrays[:100],
        "constants": parsed["constants"][:20],
        "derived_method": (
            "segments and data rows counted in the file; ports from the highest index of the S[i,j] arrays"
        ),
    }
    point_iter, meta = _iter_citi_points(parsed)
    if meta["freq_range_recorded"]:
        fields["freq_range_recorded"] = meta["freq_range_recorded"]
    if meta["aligned"]:
        quality = _Quality(meta["format"], "S", np)
        points_read = 0
        for freq_hz, names, pairs in point_iter:
            points_read += 1
            quality.add(freq_hz, names, pairs)
        derived["points_read"] = points_read
        numbers, method, omitted = quality.result()
        if numbers:
            derived["quality"] = numbers
            derived["quality_method"] = method
        elif omitted:
            derived["quality_omitted"] = omitted
    elif meta["error"] and meta["error"] != "the data rows do not line up with the declared arrays":
        derived["quality_omitted"] = meta["error"]
    fields["derived"] = derived
    return fields


# --------------------------------------------------------------------- MDIF (shared)


def _parse_mdif(text: str, *, max_rows: int = 5000) -> dict[str, Any] | None:
    sweeps: list[dict[str, Any]] = []
    variables: dict[str, str] = {}
    counted: list[int] = []
    rows_per_sweep: list[list[list[float]]] = []
    option: dict[str, Any] = {}
    current: dict[str, Any] | None = None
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
            key = name.split("(")[0].strip()
            if key:
                variables[key] = value.strip().strip("\"'")
        elif current is None:
            continue
        elif words[0].startswith("%"):
            current["columns"] = rest[:64]
        elif words[0].startswith("#"):
            if not option:
                opt = parse_option_line(raw)
                if opt is not None:
                    option = opt
        elif words[0][0] != "!":
            nums = _numbers(raw)
            if nums and counted:
                counted[-1] += 1
                if len(rows_per_sweep[-1]) < max_rows:
                    rows_per_sweep[-1].append(nums)
    if not sweeps:
        return None
    return {
        "sweeps": sweeps,
        "variables": variables,
        "counted": counted,
        "rows_per_sweep": rows_per_sweep,
        "option": option,
    }


def _mdif_column_spec(
    columns: list[str], first_row_len: int
) -> tuple[int | None, list[tuple[str, int]], str | None]:
    """Map MDIF ``%`` column headers to ``(freq_val_idx, [(name, val_idx), ...], note)``.

    Explicitly separates ``col_idx`` (index in ``columns``) from ``val_idx``
    (index in numeric data row), so a complex ``S[i,j]`` column advances
    ``col_idx`` by 1 and ``val_idx`` by 2 instead of skipping the next header.
    """
    note = None
    col_freq = next(
        (idx for idx, name in enumerate(columns) if name.lower() in ("f", "freq", "frequency")),
        None,
    )
    val_idx = 0
    freq_val_idx: int | None = None
    if col_freq is None:
        # Compute expected values if frequency is glued to "%F"
        expected_no_freq = 0
        ci = 0
        while ci < len(columns):
            name = columns[ci]
            paired = _N_COLUMN.fullmatch(name)
            following = _N_COLUMN.fullmatch(columns[ci + 1]) if ci + 1 < len(columns) else None
            if (
                paired
                and following
                and paired.group(3).lower() == "x"
                and following.group(3).lower() == "y"
                and paired.group(1) == following.group(1)
                and paired.group(2) == following.group(2)
            ):
                expected_no_freq += 2
                ci += 2
                continue
            if _ARRAY.fullmatch(name):
                expected_no_freq += 2
                ci += 1
                continue
            expected_no_freq += 1
            ci += 1
        if first_row_len == expected_no_freq + 1:
            freq_val_idx = 0
            val_idx = 1
            note = "the format line names the frequency column inside its % marker"

    spec: list[tuple[str, int]] = []
    col_idx = 0
    while col_idx < len(columns):
        name = columns[col_idx]
        if col_freq is not None and col_idx == col_freq:
            freq_val_idx = val_idx
            col_idx += 1
            val_idx += 1
            continue
        paired = _N_COLUMN.fullmatch(name)
        following = _N_COLUMN.fullmatch(columns[col_idx + 1]) if col_idx + 1 < len(columns) else None
        if (
            paired
            and following
            and paired.group(3).lower() == "x"
            and following.group(3).lower() == "y"
            and paired.group(1) == following.group(1)
            and paired.group(2) == following.group(2)
        ):
            i, j = int(paired.group(1)), int(paired.group(2))
            spec.append((f"s{i}_{j}" if max(i, j) >= 10 else f"s{i}{j}", val_idx))
            col_idx += 2
            val_idx += 2
            continue
        indexed = _ARRAY.fullmatch(name)
        if indexed:
            i, j = int(indexed.group(2)), int(indexed.group(3))
            spec.append((f"s{i}_{j}" if max(i, j) >= 10 else f"s{i}{j}", val_idx))
            col_idx += 1
            val_idx += 2
            continue
        col_idx += 1
        val_idx += 1
    return freq_val_idx, spec, note


def _iter_mdif_points(
    parsed: dict[str, Any],
) -> tuple[Iterator[tuple[float, list[str], list[tuple[float, float]]]], dict[str, Any]]:
    option = parsed["option"]
    unit = option.get("freq_unit")
    data_format = str(option.get("format") or "").upper()
    meta: dict[str, Any] = {
        "unit": unit,
        "format": data_format or None,
        "note": None,
        "error": "",
        "found": False,
    }
    if not option or unit not in _FREQ_MULTIPLIER or data_format not in _DB_FROM:
        meta["error"] = "no option line states a frequency unit and a data format"
        return iter(()), meta
    multiplier = _FREQ_MULTIPLIER[unit]
    _mdif_kinds = {"ACDATA", "S_PARAMS", "SPARAM", "DSCRDATA", "GMDIF"}
    for sweep, rows in zip(parsed["sweeps"], parsed["rows_per_sweep"], strict=True):
        if sweep["kind"].upper() not in _mdif_kinds or not rows:
            continue
        freq_idx, spec, note = _mdif_column_spec(sweep["columns"], len(rows[0]))
        if freq_idx is None or not spec:
            if note:
                meta["note"] = note
                return iter(()), meta
            continue
        meta["found"] = True
        meta["note"] = note
        max_needed = max([freq_idx, *(idx + 1 for _name, idx in spec)], default=0)

        def _gen(rows=rows, freq_idx=freq_idx, spec=spec, max_needed=max_needed) -> Iterator[
            tuple[float, list[str], list[tuple[float, float]]]
        ]:
            for row in rows:
                if len(row) <= max_needed:
                    continue
                names = [name for name, _idx in spec]
                pairs = [(row[idx], row[idx + 1]) for _name, idx in spec]
                yield row[freq_idx] * multiplier, names, pairs

        return _gen(), meta
    meta["error"] = "no ACDATA block holds a frequency column and a full set of S-parameters"
    return iter(()), meta


def _mdif(text: str, np: Any) -> dict[str, Any] | None:
    parsed = _parse_mdif(text, max_rows=5000)
    if parsed is None:
        return None
    sweeps = parsed["sweeps"]
    option = parsed["option"]
    ports = None
    for sweep in sweeps:
        found = [_COLUMN.fullmatch(column) for column in sweep["columns"]]
        count = sum(1 for match in found if match and match.group(1)) // 2 + sum(
            1 for match in found if match and match.group(3)
        )
        if count and math.isqrt(count) ** 2 == count:
            ports = math.isqrt(count)
            break
    derived: dict[str, Any] = {
        "n_sweeps": len(sweeps),
        "rows_per_sweep": parsed["counted"][:MAX_BLOCKS],
        "n_ports": ports,
    }
    fields: dict[str, Any] = {
        "file_format": "mdif",
        "variables": list(parsed["variables"])[:20],
        "sweeps": sweeps[:MAX_BLOCKS],
    }
    if option:
        fields.update({key: value for key, value in option.items() if value is not None})
    point_iter, meta = _iter_mdif_points(parsed)
    walked = meta["note"]
    if meta["found"]:
        multiplier = _FREQ_MULTIPLIER[option["freq_unit"]]
        quality = _Quality(option.get("format"), option.get("parameter"), np)
        low = high = None
        for freq_hz, names, pairs in point_iter:
            low = freq_hz if low is None else min(low, freq_hz)
            high = freq_hz if high is None else max(high, freq_hz)
            quality.add(freq_hz, names, pairs)
        if low is not None and high is not None:
            fields["freq_range_recorded"] = {
                "min": low / multiplier,
                "max": high / multiplier,
                "unit": option["freq_unit"],
            }
            numbers, method, omitted = quality.result()
            if numbers:
                derived["quality"] = numbers
                derived["quality_method"] = "of the first ACDATA sweep: " + method
            elif omitted:
                derived["quality_omitted"] = f"of the first ACDATA sweep: {omitted}"
    elif meta["error"] == "no option line states a frequency unit and a data format":
        derived["quality_omitted"] = meta["error"]
    fields["derived"] = derived
    fields["derived_method"] = (
        "blocks counted in the file and rows in each; ports from the square "
        "root of the S-parameter column names"
        + ("; the first ACDATA sweep was walked like a Touchstone sweep"
           if "quality" in derived or derived.get("quality_omitted") else "")
        + (f"; {walked}" if walked else "")
    )
    return fields


# --------------------------------------------------------------------- X-Parameters / P2D


def _parse_numeric_with_freq_unit(raw: str) -> tuple[float | None, str | None]:
    """Parse a scalar value with an optional frequency unit suffix (e.g. ``2.4GHz``)."""
    cleaned = raw.strip().strip("\"'")
    match = _NUM_WITH_UNIT.match(cleaned)
    if not match:
        return None, None
    try:
        value = _to_float(match.group(1))
    except ValueError:
        return None, None
    if not math.isfinite(value):
        return None, None
    unit = match.group(2).upper() if match.group(2) else None
    return value, unit


def _check_nonlinear_binary(raw: bytes, ext: str, name: str) -> str | None:
    """Inspect raw bytes of ``.xnp``/``.p2d``.

    Returns a catalog note for known valid binary containers, ``None`` for valid
    ASCII text, or raises ``ValueError`` for binary/corrupt content.
    """
    label = _NONLINEAR[ext]
    if any(raw.startswith(magic) for magic in _BINARY_CONTAINER_MAGICS):
        return f"binary container ({label}): registered, not parsed"
    sample = raw[:4096]
    if not sample:
        return None
    if b"\x00" in sample:
        raise ValueError(f"binary or corrupt {label} file: {name}")
    ctrl = sum(1 for byte in sample if byte < 32 and byte not in (9, 10, 13))
    if ctrl / len(sample) > 0.05:
        raise ValueError(f"binary or corrupt {label} file: {name}")
    return None


def _col_freq_unit(col: str) -> str | None:
    low = col.strip().lower()
    for token in ("ghz", "mhz", "khz", "hz"):
        if re.search(rf"(?:_|\[|\()\s*{token}\s*(?:\]|\))?$", low):
            return token.upper()
    return None


def _parse_nonlinear_rf(text: str, ext: str) -> dict[str, Any]:
    """Deterministic pure-stdlib parser for Keysight X-Parameters (``.xnp``) and P2D (``.p2d``) ASCII files."""
    file_format = "xparams" if ext == "xnp" else "p2d"
    label = _NONLINEAR[ext]
    comments: list[str] = []
    variables: dict[str, str] = {}
    kv_meta: dict[str, str] = {}
    blocks: list[dict[str, Any]] = []
    option: dict[str, Any] = {}
    current: dict[str, Any] | None = None
    unclosed_blocks = 0
    saw_end = False
    saw_format_line = False
    saw_marker = False
    garbage_lines = 0
    max_port_seen = 0
    max_harm_seen = 0
    freq_unit: str | None = None
    freq_col_idx: int | None = None
    f_min: float | None = None
    f_max: float | None = None
    total_rows = 0

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if stripped.startswith("!") or stripped.startswith(";"):
            body = stripped[1:].strip()
            if body:
                if len(comments) < MAX_COMMENTS:
                    comments.append(body[:300])
                if "X-PARAM" in body.upper() or "XPARAM" in body.upper() or "P2D" in body.upper():
                    saw_marker = True
            continue
        if upper.startswith("REM ") or upper == "REM":
            body = stripped[3:].strip()
            if body and len(comments) < MAX_COMMENTS:
                comments.append(body[:300])
            continue
        if stripped.startswith("#"):
            opt = parse_option_line(stripped)
            if opt is not None:
                option = opt
                if opt.get("freq_unit"):
                    freq_unit = str(opt["freq_unit"]).upper()
            continue
        if upper.startswith("VAR "):
            m_var = _VAR_DECL.match(stripped)
            if m_var:
                key, val = m_var.group(1), m_var.group(2).strip().strip("\"'")
                variables[key] = val
                if current is not None:
                    current["variables"][key] = val
                continue
        if upper.startswith("BEGIN"):
            words = stripped.split()
            kind = words[1].upper().rstrip("<>") if len(words) > 1 else ("XPARAMS" if ext == "xnp" else "P2D")
            if kind in ("XPARAMS", "XPARAM", "X_PARAMS", "XNPDATA", "P2D", "P2DDATA", "P2D_DATA", "P2D_BLOCK"):
                saw_marker = True
            current = {"kind": kind, "variables": {}, "columns": [], "row_count": 0}
            blocks.append(current)
            freq_col_idx = None
            unclosed_blocks += 1
            continue
        if upper == "END" or upper.startswith("END ") or upper.startswith("END\t"):
            if current is not None:
                unclosed_blocks = max(0, unclosed_blocks - 1)
                current = None
                saw_end = True
            continue
        if stripped.startswith("%"):
            saw_format_line = True
            cols = stripped[1:].split()
            if current is not None:
                current["columns"] = cols[:128]
            freq_col_idx = None
            for idx, col in enumerate(cols):
                col_base = col.split("(")[0].split("[")[0].strip().lower()
                if freq_col_idx is None and col_base in ("f", "freq", "frequency", "freq_hz", "freq_ghz", "freq_mhz", "freq_khz"):
                    freq_col_idx = idx
                    u = _col_freq_unit(col)
                    if u and freq_unit is None:
                        freq_unit = u
                for m_x in _XPARAM_COL.finditer(col):
                    p1, h1, p2, h2 = (int(g) for g in m_x.groups())
                    max_port_seen = max(max_port_seen, p1, p2)
                    max_harm_seen = max(max_harm_seen, h1, h2)
                    saw_marker = True
                m_arr = _ARRAY.search(col)
                if m_arr:
                    max_port_seen = max(max_port_seen, int(m_arr.group(2)), int(m_arr.group(3)))
                else:
                    m_sc = re.match(r"^s(\d)(\d)(?:$|\(|\[)", col, re.IGNORECASE)
                    if m_sc:
                        max_port_seen = max(max_port_seen, int(m_sc.group(1)), int(m_sc.group(2)))
            continue
        m_kv = _KV_DECL.match(stripped)
        if m_kv:
            kv_meta[m_kv.group(1).lower()] = m_kv.group(2).strip().strip("\"'")
            continue
        if current is not None or saw_format_line:
            nums = _numbers(stripped)
            if nums:
                total_rows += 1
                if current is not None:
                    current["row_count"] += 1
                f_idx = freq_col_idx if freq_col_idx is not None else 0
                if f_idx < len(nums) and math.isfinite(nums[f_idx]):
                    f_val = nums[f_idx]
                    f_min = f_val if f_min is None else min(f_min, f_val)
                    f_max = f_val if f_max is None else max(f_max, f_val)
            else:
                garbage_lines += 1
        else:
            garbage_lines += 1

    has_structure = bool(blocks) or (bool(variables) and saw_format_line) or (saw_marker and (variables or total_rows))
    if not has_structure:
        raise ValueError(f"not a recognised {label} ASCII file")
    if unclosed_blocks > 0 and total_rows == 0 and not variables and not saw_format_line:
        raise ValueError(f"corrupt {label} file: unclosed BEGIN block with no valid data")

    # Resolve port count, fundamental frequency, harmonics count, and bias conditions.
    combined_vars: dict[str, str] = {**kv_meta, **variables}
    n_ports: int | None = None
    n_harmonics: int | None = None
    fundamental_hz: float | None = None
    bias: dict[str, float | str] = {}

    for key, val in combined_vars.items():
        kl = key.lower()
        num, unit = _parse_numeric_with_freq_unit(val)
        if kl in ("nports", "n_ports", "numports", "num_ports", "ports"):
            if num is not None and num >= 1 and float(int(num)) == num:
                n_ports = int(num)
            continue
        if kl in (
            "nharm", "n_harm", "nharmonics", "n_harmonics",
            "numharmonics", "num_harmonics", "harmonics", "maxharm", "max_harm", "harmonic_order",
        ):
            if num is not None and num >= 1 and float(int(num)) == num:
                n_harmonics = int(num)
            continue
        if kl in ("f_fund", "fund", "fundamental", "freq_fund", "f0", "f1", "fund_freq", "fundamental_hz", "fundamental_ghz", "fundamental_mhz"):
            if num is not None and num > 0:
                if unit in _FREQ_MULTIPLIER:
                    fundamental_hz = num * _FREQ_MULTIPLIER[unit]
                elif kl.endswith("_ghz"):
                    fundamental_hz = num * 1e9
                elif kl.endswith("_mhz"):
                    fundamental_hz = num * 1e6
                elif kl.endswith("_khz"):
                    fundamental_hz = num * 1e3
                elif kl.endswith("_hz") or num >= 1e6:
                    fundamental_hz = num
                elif freq_unit in _FREQ_MULTIPLIER:
                    fundamental_hz = num * _FREQ_MULTIPLIER[freq_unit]
                else:
                    fundamental_hz = num
            continue
        if _BIAS_NAME.match(key):
            bias[key] = num if num is not None else val

    if n_ports is None and max_port_seen > 0:
        n_ports = max_port_seen
    if n_harmonics is None and max_harm_seen > 0:
        n_harmonics = max_harm_seen

    freq_range_recorded: dict[str, Any] | None = None
    f_min_hz: float | None = None
    f_max_hz: float | None = None
    if f_min is not None and f_max is not None:
        freq_range_recorded = {"min": f_min, "max": f_max, "unit": freq_unit}
        if freq_unit in _FREQ_MULTIPLIER:
            mult = _FREQ_MULTIPLIER[freq_unit]
            f_min_hz = f_min * mult
            f_max_hz = f_max * mult
        elif abs(f_max) >= 1e6:
            f_min_hz = f_min
            f_max_hz = f_max

    issues: list[str] = []
    if unclosed_blocks > 0:
        issues.append("unclosed BEGIN block without matching END")
    if garbage_lines > 0 and not saw_end and total_rows == 0:
        issues.append(f"{garbage_lines} unparseable line(s) encountered")

    derived_method = (
        f"parsed {label} ASCII metadata, VAR declarations, BEGIN/END blocks, "
        "bias hints, harmonics hints, and frequency sweep bounds"
    )
    if freq_unit is None and f_min_hz is not None:
        derived_method += "; frequency assumed Hz because max value >= 1e6"

    fields: dict[str, Any] = {
        "file_format": file_format,
        "comments": comments[:MAX_COMMENTS],
        "variables": variables,
        "blocks": blocks[:MAX_BLOCKS],
        "n_ports": n_ports,
        "fundamental_hz": fundamental_hz,
        "n_harmonics": n_harmonics,
        "bias": bias,
        "freq_unit": freq_unit,
        "f_min_hz": f_min_hz,
        "f_max_hz": f_max_hz,
        "freq_range_recorded": freq_range_recorded,
        "n_points": total_rows,
        "derived_method": derived_method,
    }
    if option:
        if option.get("reference_impedance_comment") is not None:
            fields["reference_impedance_comment"] = option["reference_impedance_comment"]
        if option.get("format") is not None:
            fields["format"] = option["format"]
    if issues:
        fields["issues"] = issues
    return fields


class SParamFileConnector:
    id = "sparam_file"
    version = "4"
    extensions = (*_TOUCHSTONE, *_OTHER, *_NONLINEAR)
    ext_patterns = (_TOUCHSTONE_PATTERN,)
    settings = ("contract_check",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_MB << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"larger than {MAX_MB} MB: registered, not parsed"
            yield draft
            return
        ext = rec.ext.lstrip(".").lower()
        if ext in _NONLINEAR:
            if rec.path is not None and rec.path.is_file():
                raw_bytes = rec.path.read_bytes()
                note = _check_nonlinear_binary(raw_bytes, ext, rec.name)
                if note is not None:
                    draft = catalog_draft(rec)
                    draft.fields["note"] = note
                    yield draft
                    return
                from ..textutil import decode_touchstone_bytes

                text = decode_touchstone_bytes(raw_bytes)
            else:
                from ..textutil import decode_touchstone_bytes

                text = decode_touchstone_bytes(ctx.read_bytes())
                note = _check_nonlinear_binary(text.encode("latin-1", errors="replace"), ext, rec.name)
                if note is not None:
                    draft = catalog_draft(rec)
                    draft.fields["note"] = note
                    yield draft
                    return
            if text.startswith("\ufeff"):
                text = text[1:]
            if not text.strip():
                return
            parsed_nl = _parse_nonlinear_rf(text, ext)
            search_text = _searchable(rec.name, parsed_nl)
            yield AssetDraft(
                kind="nonlinear_rf",
                title=rec.name,
                locator="root",
                text=search_text,
                fields={**catalog_fields(rec), **parsed_nl},
                tags=["nonlinear_rf", parsed_nl["file_format"], ext],
                level=Level.PARSED,
                method="deterministic",
                evidence={"text_sha256": text_hash(search_text), "derived": parsed_nl["derived_method"]},
            )
            return
        if _is_touchstone_ext(ext) or ext in ("ts", "mdf", "cti", "citi"):
            from ..textutil import decode_touchstone_bytes

            text = decode_touchstone_bytes(ctx.read_bytes())
        else:
            text = ctx.read_text(encoding="utf-8", errors="replace")
        if text.startswith("\ufeff"):
            text = text[1:]
        if not text.strip():
            return
        np = _numpy()
        if _is_touchstone_ext(ext):
            draft = _touchstone(ctx, text, np)
            if ctx.settings.get("contract_check") and rec.path is not None:
                _attach_contract_quality_tags(draft, rec.path)
            yield draft
            return
        parsed = {"ts": _touchstone_two, "mdf": _mdif}.get(ext, _citifile)(text, np)
        if parsed is None:
            if ext == "ts" and _looks_like_typescript(text):
                yield _typescript_draft(ctx, text)
                return
            draft = catalog_draft(rec)
            draft.fields["note"] = f"not recognised as {_OTHER[ext]}: registered, not parsed"
            yield draft
            return
        draft = _asset(ctx, parsed)
        if ctx.settings.get("contract_check") and ext == "ts" and rec.path is not None:
            _attach_contract_quality_tags(draft, rec.path)
        yield draft


def _attach_contract_quality_tags(draft: AssetDraft, path: Path) -> None:
    """Record optional ``rfauto-contract`` quality tags without failing ingestion."""
    from ..contract_bridge import audit_touchstone

    audit = audit_touchstone(path)
    draft.fields["contract_audit"] = audit
    if not audit.get("available"):
        return
    for key in ("passivity_ok", "reciprocity_ok", "detected_active"):
        val = audit.get(key)
        if isinstance(val, bool):
            draft.fields[key] = val
    span = audit.get("freq_span_ghz")
    if isinstance(span, list) and len(span) == 2:
        draft.fields["freq_span_ghz"] = span
    else:
        f_lo = draft.fields.get("f_min_hz")
        f_hi = draft.fields.get("f_max_hz")
        if (
            isinstance(f_lo, (int, float))
            and not isinstance(f_lo, bool)
            and isinstance(f_hi, (int, float))
            and not isinstance(f_hi, bool)
        ):
            draft.fields["freq_span_ghz"] = [round(float(f_lo) / 1e9, 6), round(float(f_hi) / 1e9, 6)]


def _touchstone(ctx: ExtractContext, text: str, np: Any) -> AssetDraft:
    hint = ports_from_name(ctx.file.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    info = info_from_parsed(parsed, name=ctx.file.name)
    if info.version_2:
        two = _touchstone_two(text, np)
        if two is None:
            raise ValueError(f"Touchstone 2.0 file could not be read: {'; '.join(info.issues) or 'no data'}")
        return _asset(ctx, two)
    if info.n_ports is None:
        raise ValueError(f"Touchstone file could not be read: {'; '.join(info.issues) or 'no data'}")
    return _asset(ctx, {**info.to_fields(), "file_format": "touchstone", **_second_pass_stream(parsed, info, np)})


def _asset(ctx: ExtractContext, parsed: dict[str, Any]) -> AssetDraft:
    rec = ctx.file
    text = _searchable(rec.name, parsed)
    prov = infer_sparam_provenance(parsed.get("comments") or ())
    fields = {**catalog_fields(rec), **parsed, **prov}
    return AssetDraft(
        kind="s_param",
        title=rec.name,
        locator="root",
        text=text,
        fields=fields,
        tags=["s_param", parsed["file_format"], rec.ext],
        level=Level.PARSED,
        method="deterministic",
        evidence={"text_sha256": text_hash(text), "derived": parsed["derived_method"]},
    )


# --------------------------------------------------------------------- read_curve


class _CurveSink:
    """Collects sweep points, halving what it holds when it grows past the ask."""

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
    if max_points < 2 or len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    return [points[round(index * step)] for index in range(max_points)]


def _curve_result(
    points: list[tuple[float, dict[str, tuple[float, float]]]],
    data_format: str,
    read: int,
) -> dict[str, Any]:
    """Build the ``read_curve`` payload with complex ``[re, im]`` pairs for RI, MA, and DB."""
    s: dict[str, Any] = {}
    names = sorted(points[0][1]) if points else []
    for name in names:
        series: list[list[float | None]] = []
        for _frequency, values in points:
            first, second = values[name]
            value = _complex(first, second, data_format)
            if value is None or not (math.isfinite(value.real) and math.isfinite(value.imag)):
                series.append([None, None])
            else:
                series.append([value.real, value.imag])
        s[name[1:] if name.startswith("s") else name] = series
    return {
        "freq_hz": [frequency for frequency, _values in points],
        "format": data_format,
        "n_points_file": read,
        "s": s,
    }


def _collect_curve(
    point_iter: Iterator[tuple[float, list[str], list[tuple[float, float]]]],
    data_format: str,
    max_points: int,
) -> dict[str, Any]:
    sink = _CurveSink(max_points)
    for freq_hz, names, pairs in point_iter:
        sink.add((freq_hz, dict(zip(names, pairs, strict=True))))
    points, read = sink.result()
    return _curve_result(points, data_format, read)


def read_curve(path: Path, *, max_points: int = 500) -> dict[str, Any]:
    """The recorded points of a located S-parameter file, for drawing."""
    path = Path(path)
    suffix = path.suffix.lower().lstrip(".")
    if _is_touchstone_ext(suffix):
        return _curve_touchstone(path, max_points)
    if suffix == "ts":
        from ..textutil import decode_touchstone_bytes

        text = decode_touchstone_bytes(path.read_bytes())
        return _curve_touchstone_two(text, max_points)
    if suffix in ("cti", "cit", "cta", "cft"):
        return _curve_citi(path, max_points)
    if suffix == "mdf":
        return _curve_mdif(path, max_points)
    if suffix == "csv":
        return _curve_csv(path, max_points)
    raise ValueError(f"unsupported curve format: {path.name}")


def _curve_touchstone(path: Path, max_points: int) -> dict[str, Any]:
    from ..textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(path.read_bytes())
    hint = ports_from_name(path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    info = info_from_parsed(parsed, name=path.name)
    if info.version_2:
        return _curve_touchstone_two(text, max_points)
    if info.n_ports is None:
        raise ValueError(f"the sweep could not be laid out: {'; '.join(info.issues) or 'no data rows'}")
    if info.data_format not in _DB_FROM:
        raise ValueError("the option line records no data format (DB, MA or RI)")
    point_iter, _ = iter_points_1x(parsed, info)
    return _collect_curve(point_iter, info.data_format, max_points)


def _curve_touchstone_two(text: str, max_points: int) -> dict[str, Any]:
    parsed = parse_touchstone_stream(text)
    if "version" not in parsed["stated"]:
        raise ValueError("no [Version] block: not a Touchstone 2.0 file")
    option = parsed["option"] or {}
    data_format = str(option.get("format") or "").upper()
    unit = str(option.get("freq_unit") or "").upper()
    point_iter, meta = iter_points_2x(parsed)
    if not meta["n_ports"] or not parsed["network_rows"]:
        raise ValueError("the file states no port count or holds no network data rows")
    if not meta["assembled"]:
        raise ValueError(f"no known layout fits {meta['n_ports']} ports")
    if data_format not in _DB_FROM:
        raise ValueError("the option line records no data format (DB, MA or RI)")
    if unit not in _FREQ_MULTIPLIER:
        raise ValueError("the option line records no frequency unit")
    return _collect_curve(point_iter, data_format, max_points)


def _curve_citi(path: Path, max_points: int) -> dict[str, Any]:
    from ..textutil import read_text_auto

    text = read_text_auto(path)
    parsed = _parse_citifile(text)
    if parsed is None:
        raise ValueError("no CITIFILE header line: not a CITIfile")
    point_iter, meta = _iter_citi_points(parsed)
    if not meta["aligned"]:
        raise ValueError(meta["error"] or "the data rows do not line up with the declared arrays")
    return _collect_curve(point_iter, meta["format"], max_points)


def _curve_mdif(path: Path, max_points: int) -> dict[str, Any]:
    from ..textutil import read_text_auto

    text = read_text_auto(path)
    parsed = _parse_mdif(text, max_rows=_CURVE_MAX_ROWS)
    if parsed is None:
        raise ValueError("no BEGIN/END blocks: not an MDIF file")
    point_iter, meta = _iter_mdif_points(parsed)
    if not meta["found"]:
        raise ValueError(meta["error"] or "no ACDATA block holds a frequency column and a full set of S-parameters")
    result = _collect_curve(point_iter, meta["format"], max_points)
    if not result["freq_hz"]:
        raise ValueError("no ACDATA block holds a frequency column and a full set of S-parameters")
    return result


def _curve_csv(path: Path, max_points: int) -> dict[str, Any]:
    """Read openEMS/rfauto and Keysight/R&S VNA CSV curves via ``readers/sparams_csv.py``."""
    from ..readers.sparams_csv import (
        _infer_port_hint,
        _infer_single_col,
        _open_vna_text,
        _parse_vna_float,
        detect_vna_csv_dialect_from_stream,
        is_sparams_header,
        is_vna_end_marker,
        parse_freq_column,
        parse_vna_column,
        split_vna_row,
    )

    with _open_vna_text(path) as handle:
        dialect = detect_vna_csv_dialect_from_stream(handle)
        if dialect is None or not is_sparams_header(dialect.headers):
            raise ValueError("the header does not read as an S-parameter CSV (freq_hz,re_S11,im_S11,...)")
        names = dialect.headers
        freq_idx = -1
        freq_scale = 1.0
        for idx, name in enumerate(names):
            parsed_f = parse_freq_column(name)
            if parsed_f is not None:
                freq_idx = idx
                _, freq_scale = parsed_f
                break
        if freq_idx < 0:
            raise ValueError("the header has no recognized frequency column")
        non_freq = [name for idx, name in enumerate(names) if idx != freq_idx]
        single_col = _infer_single_col(non_freq)
        hint = _infer_port_hint(non_freq)
        cols: dict[str, dict[tuple[int, int], int]] = {
            "re": {},
            "im": {},
            "db": {},
            "mag": {},
            "ang_deg": {},
            "ang_rad": {},
        }
        for idx, name in enumerate(names):
            if idx == freq_idx:
                continue
            parsed = parse_vna_column(name, n_ports_hint=hint, single_col=single_col)
            if parsed is None:
                continue
            kind, i, j = parsed
            if kind in cols:
                cols[kind][(i, j)] = idx

        all_ij = sorted(
            set(cols["re"])
            | set(cols["im"])
            | set(cols["db"])
            | set(cols["mag"])
            | set(cols["ang_deg"])
            | set(cols["ang_rad"])
        )
        n_ports = max((max(i, j) for i, j in all_ij), default=0)
        if not n_ports:
            raise ValueError("the columns hold no recognized S-parameter series")

        # Choose the richest complete representation per parameter pair.
        specs: dict[str, tuple[str, int, int | None]] = {}
        fmt_seen: set[str] = set()
        for ij in all_ij:
            key = param_name(ij[0] - 1, ij[1] - 1, n_ports)
            if ij in cols["re"] and ij in cols["im"]:
                specs[key] = ("RI", cols["re"][ij], cols["im"][ij])
                fmt_seen.add("RI")
            elif ij in cols["db"] and ij in cols["ang_deg"]:
                specs[key] = ("DB", cols["db"][ij], cols["ang_deg"][ij])
                fmt_seen.add("DB")
            elif ij in cols["db"] and ij in cols["ang_rad"]:
                specs[key] = ("DB_RAD", cols["db"][ij], cols["ang_rad"][ij])
                fmt_seen.add("DB")
            elif ij in cols["mag"] and ij in cols["ang_deg"]:
                specs[key] = ("MA", cols["mag"][ij], cols["ang_deg"][ij])
                fmt_seen.add("MA")
            elif ij in cols["mag"] and ij in cols["ang_rad"]:
                specs[key] = ("MA_RAD", cols["mag"][ij], cols["ang_rad"][ij])
                fmt_seen.add("MA")
        if not specs:
            raise ValueError("the columns hold no re/im, dB/angle, or mag/angle S-parameter pair")

        span = max(
            [freq_idx, *(c for _fmt, c1, c2 in specs.values() for c in (c1, c2) if c is not None)]
        )
        delim = dialect.delimiter
        sink = _CurveSink(max_points)
        rows_read = 0
        for raw in handle:
            if rows_read >= _CURVE_MAX_ROWS:
                break
            if is_vna_end_marker(raw):
                break
            stripped = raw.strip()
            if not stripped or stripped.startswith("!"):
                continue
            cells = split_vna_row(raw, delim)
            if len(cells) <= span:
                continue
            try:
                frequency = _parse_vna_float(cells[freq_idx], delim) * freq_scale
                if not math.isfinite(frequency):
                    continue
                values: dict[str, tuple[float, float]] = {}
                for key, (mode, c1, c2) in specs.items():
                    v1 = _parse_vna_float(cells[c1], delim)
                    v2 = _parse_vna_float(cells[c2], delim) if c2 is not None else 0.0
                    if mode == "RI":
                        values[key] = (v1, v2)
                    elif mode == "DB":
                        z = _complex(v1, v2, "DB")
                        values[key] = (z.real, z.imag) if z is not None else (math.nan, math.nan)
                    elif mode == "DB_RAD":
                        z = _complex(v1, math.degrees(v2), "DB")
                        values[key] = (z.real, z.imag) if z is not None else (math.nan, math.nan)
                    elif mode == "MA":
                        z = _complex(v1, v2, "MA")
                        values[key] = (z.real, z.imag) if z is not None else (math.nan, math.nan)
                    elif mode == "MA_RAD":
                        z = _complex(v1, math.degrees(v2), "MA")
                        values[key] = (z.real, z.imag) if z is not None else (math.nan, math.nan)
            except ValueError:
                continue
            rows_read += 1
            sink.add((frequency, values))
    points, read = sink.result()
    out_fmt = next(iter(fmt_seen)) if len(fmt_seen) == 1 else "RI"
    # Pair values are already converted to complex (re, im).
    res = _curve_result(points, "RI", read)
    res["format"] = out_fmt
    return res
