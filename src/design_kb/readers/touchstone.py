"""Touchstone 1.0 and 2.0 reader with token streaming and no numerical library.

Two things here deserve a comment because both have caused false conclusions
elsewhere:

- The port count is taken from the layout of the data. The ``.sNp`` in the file
  name is only a hint and is reported next to the measured count, so a mismatch
  is visible instead of silent.
- Single-excitation solvers write a full matrix in which everything they did not
  excite is exactly zero. That looks like a measurement and is not. The reader
  flags a matrix whose off-diagonal terms are all zero; it does not decide what
  that means.

The reference impedance token is kept as the comment it is. Some exporters
always write the same value there regardless of what was used.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_MAX_BYTES = 256 << 20
_FREQ_MULTIPLIER = {"HZ": 1.0, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9}
_PARAMS = {"S", "Y", "Z", "G", "H"}
_FORMATS = {"DB", "MA", "RI"}
_DEFAULTS = {
    "freq_unit": "GHZ",
    "parameter": "S",
    "format": "MA",
    "reference_impedance_comment": "50",
}
_BLOCK = re.compile(r"^\[\s*([^\]]+?)\s*\]\s*(.*)$")
# Backward-compatible regex retained for callers that import _OPTION directly.
_OPTION = re.compile(
    r"^(?:#\s*)?(GHZ|MHZ|KHZ|HZ)\s+(S|Y|Z|G|H)\s+(DB|MA|RI)\s+R\s*=?\s*([0-9.+eE-]*)",
    re.IGNORECASE,
)


@dataclass
class TouchstoneInfo:
    n_ports: int | None = None  # from the layout of the data rows
    n_ports_from_name: int | None = None  # from the ".sNp" extension; can be wrong
    freq_unit: str | None = None
    freq_multiplier: float = 1.0  # to hertz
    parameter: str | None = None  # S, Y, Z, G, H
    data_format: str | None = None  # DB, MA, RI
    reference_text: str | None = None  # the "R n" token, as written
    n_points: int = 0
    f_min_hz: float | None = None
    f_max_hz: float | None = None
    columns: int = 0
    comment_lines: int = 0
    offdiagonal_all_zero: bool | None = None  # only set for full matrices read to the end
    truncated: bool = False
    version_2: bool = False
    two_port_data_order: str | None = None
    mixed_mode_order: str | None = None
    port_reference_ohms: list[float] | None = None
    port_names: dict[int, str] = field(default_factory=dict)
    is_renormalized: bool | None = None
    issues: list[str] = field(default_factory=list)

    def to_fields(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "n_ports": self.n_ports,
            "n_ports_from_name": self.n_ports_from_name,
            "freq_unit": self.freq_unit,
            "parameter": self.parameter,
            "format": self.data_format,
            "reference_impedance_comment": self.reference_text,
            "n_points": self.n_points,
            "f_min_hz": self.f_min_hz,
            "f_max_hz": self.f_max_hz,
            "columns": self.columns,
            "offdiagonal_all_zero": self.offdiagonal_all_zero,
            "truncated": self.truncated,
            "version_2": self.version_2,
        }
        if self.two_port_data_order:
            data["two_port_data_order"] = self.two_port_data_order
        if self.mixed_mode_order:
            data["mixed_mode_order"] = self.mixed_mode_order
        if self.port_reference_ohms:
            data["port_reference_ohms"] = self.port_reference_ohms
        if self.port_names:
            data["port_names"] = dict(self.port_names)
        if self.is_renormalized is not None:
            data["is_renormalized"] = self.is_renormalized
        if self.issues:
            data["issues"] = self.issues
        return data


def ports_from_name(name: str) -> int | None:
    match = re.search(r"\.s(\d+)p$", name.lower())
    return int(match.group(1)) if match else None


def _to_float(token: str) -> float:
    return float(token.replace("D", "E").replace("d", "e"))


def strip_comment(raw: str) -> tuple[str, str | None]:
    """Strip an inline ``!`` comment. Returns ``(code_part, comment_or_None)``."""
    idx = raw.find("!")
    if idx < 0:
        return raw.strip(), None
    return raw[:idx].strip(), raw[idx + 1 :].strip()


def parse_option_line(line: str) -> dict[str, Any] | None:
    """Parse a Touchstone ``#`` option line with tokens in any order.

    Unspecified tokens default to Touchstone spec values: ``GHZ S MA R 50``.
    Returns ``None`` if the line does not start with ``#``.
    """
    stripped = line.strip()
    if not stripped.startswith("#"):
        return None
    body = stripped[1:].strip()
    result: dict[str, Any] = dict(_DEFAULTS)
    tokens = body.replace("=", " = ").split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        up = tok.upper()
        if up in _FREQ_MULTIPLIER:
            result["freq_unit"] = up
        elif up in _PARAMS:
            result["parameter"] = up
        elif up in _FORMATS:
            result["format"] = up
        elif up == "R":
            if i + 1 < len(tokens) and tokens[i + 1] == "=":
                i += 1
            if i + 1 < len(tokens):
                val = tokens[i + 1]
                try:
                    _to_float(val)
                    result["reference_impedance_comment"] = val
                    i += 1
                except ValueError:
                    pass
        elif up.startswith("R") and len(up) > 1:
            candidate = tok[1:].lstrip("=")
            try:
                _to_float(candidate)
                result["reference_impedance_comment"] = candidate
            except ValueError:
                pass
        i += 1
    return result


def matrix_order(
    ports: int,
    matrix_format: str = "Full",
    two_port_order: str = "21_12",
) -> list[tuple[int, int]]:
    """Matrix ``(row, col)`` positions (0-based) in the order Touchstone stores them."""
    fmt = (matrix_format or "Full").strip().lower()
    if fmt.startswith("lower"):
        return [(r, c) for r in range(ports) for c in range(r + 1)]
    if fmt.startswith("upper"):
        return [(r, c) for r in range(ports) for c in range(r, ports)]
    if ports == 2:
        order_key = (two_port_order or "21_12").strip().upper()
        if order_key == "12_21":
            return [(0, 0), (0, 1), (1, 0), (1, 1)]
        return [(0, 0), (1, 0), (0, 1), (1, 1)]
    return [(r, c) for r in range(ports) for c in range(ports)]


def pair_count_for_format(ports: int, matrix_format: str = "Full") -> int:
    fmt = (matrix_format or "Full").strip().lower()
    if fmt.startswith(("lower", "upper")):
        return ports * (ports + 1) // 2
    return ports * ports


def param_name(row: int, col: int, ports: int) -> str:
    """Canonical parameter name for 0-based ``(row, col)``."""
    if ports >= 10:
        return f"s{row + 1}_{col + 1}"
    return f"s{row + 1}{col + 1}"


def expand_triangular(
    order: list[tuple[int, int]],
    pairs: list[tuple[float, float]],
    ports: int,
) -> tuple[list[str], list[tuple[float, float]]]:
    """Expand a Lower/Upper triangular entry list into a full symmetric matrix."""
    grid: dict[tuple[int, int], tuple[float, float]] = {}
    for (r, c), pair in zip(order, pairs, strict=True):
        grid[(r, c)] = pair
        if r != c:
            grid[(c, r)] = pair
    full_order = matrix_order(ports, "Full")
    names = [param_name(r, c, ports) for r, c in full_order]
    full_pairs = [grid[(r, c)] for r, c in full_order]
    return names, full_pairs


_MULTILINE_STATED_BLOCKS = frozenset({
    "two-port data order",
    "mixed-mode order",
    "reference",
    "number of ports",
    "number of frequencies",
    "matrix format",
    "port order",
})
_APPEND_STATED_BLOCKS = frozenset({"reference", "mixed-mode order", "port order"})
_PORT_NAME_COMMENT = re.compile(r"^\s*port\s*\[\s*(\d+)\s*\]\s*=\s*(.+?)\s*$", re.IGNORECASE)
_NOT_RENORMALIZED_COMMENT = re.compile(r"\bdata\s+is\s+not\s+renormalized\b", re.IGNORECASE)
_RENORMALIZED_COMMENT = re.compile(r"\bdata\s+is\s+renormalized\b", re.IGNORECASE)


def parse_touchstone_stream(
    text: str,
    *,
    n_ports_hint: int | None = None,
    max_points: int = 2_000_000,
) -> dict[str, Any]:
    """Single-pass streaming parser shared by Touchstone 1.0 and 2.0 readers.

    Handles inline ``!`` comments, free-order ``#`` option lines with spec
    defaults, ``[Noise Data]`` skipping, arbitrary line wrapping (with or
    without filler frequency tokens on continuation rows), and Touchstone 2.0
    ``[Matrix Format]`` (Full / Lower / Upper / Sparse), ``[Two-Port Data Order]``,
    ``[Mixed-Mode Order]``, and ``[Reference]``.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    comments: list[str] = []
    comment_count = 0
    port_names: dict[int, str] = {}
    is_renormalized: bool | None = None
    stated: dict[str, str] = {}
    blocks: list[str] = []
    option: dict[str, Any] | None = None
    version_2 = False
    inside = ""
    network_rows: list[list[float]] = []
    noise_rows = 0
    truncated = False
    max_rows = max_points * 16

    for raw in text.splitlines():
        code, comment = strip_comment(raw)
        if comment is not None:
            comment_count += 1
            if comment:
                comments.append(comment[:300])
                m_port = _PORT_NAME_COMMENT.match(comment)
                if m_port:
                    port_idx = int(m_port.group(1))
                    port_label = m_port.group(2).strip()[:120]
                    if port_idx >= 1 and port_label:
                        port_names[port_idx] = port_label
                elif _NOT_RENORMALIZED_COMMENT.search(comment):
                    is_renormalized = False
                elif is_renormalized is None and _RENORMALIZED_COMMENT.search(comment):
                    is_renormalized = True
        if not code:
            continue
        if code[0] == "[":
            match = _BLOCK.match(code)
            if match:
                version_2 = True
                block_name = match.group(1).strip()
                inside = block_name.lower()
                blocks.append(block_name)
                rest = match.group(2).strip()
                if inside not in stated or (not stated[inside] and rest):
                    stated[inside] = rest
            continue
        if code[0] == "#":
            parsed_opt = parse_option_line(code)
            if parsed_opt is not None:
                option = parsed_opt
            continue
        if version_2 and inside in _MULTILINE_STATED_BLOCKS:
            if not stated.get(inside):
                stated[inside] = code
                continue
            if inside in _APPEND_STATED_BLOCKS:
                stated[inside] = f"{stated[inside]} {code}"
                continue
        # Parse numeric tokens (allow commas as separator for older exporters)
        try:
            numbers = [_to_float(tok) for tok in code.replace(",", " ").split()]
        except ValueError:
            continue
        if not numbers:
            continue
        if version_2:
            if inside == "network data":
                if len(network_rows) < max_rows:
                    network_rows.append(numbers)
                else:
                    truncated = True
                    break
            elif inside == "noise data":
                noise_rows += 1
            elif inside == "":
                # e.g. malformed v2 snippet without [Network Data]
                continue
        else:
            if len(network_rows) < max_rows:
                network_rows.append(numbers)
            else:
                truncated = True
                break

    raw_two_port = stated.get("two-port data order", "").strip()
    two_port_data_order: str | None = None
    if raw_two_port:
        tok = raw_two_port.split()[0].upper()
        two_port_data_order = tok if tok in ("12_21", "21_12") else raw_two_port

    raw_mm = " ".join(stated.get("mixed-mode order", "").split())
    mixed_mode_order: str | None = raw_mm or None

    port_reference_ohms: list[float] | None = None
    raw_ref = stated.get("reference", "").strip()
    if raw_ref:
        ref_vals: list[float] = []
        for tok in raw_ref.replace(",", " ").split():
            try:
                ref_vals.append(_to_float(tok))
            except ValueError:
                continue
        if ref_vals:
            port_reference_ohms = ref_vals

    return {
        "version_2": version_2,
        "blocks": blocks,
        "stated": stated,
        "option": option,
        "comments": comments,
        "comment_lines": comment_count,
        "port_names": port_names,
        "is_renormalized": is_renormalized,
        "network_rows": network_rows,
        "noise_rows": noise_rows,
        "truncated": truncated,
        "n_ports_hint": n_ports_hint,
        "two_port_data_order": two_port_data_order,
        "mixed_mode_order": mixed_mode_order,
        "port_reference_ohms": port_reference_ohms,
    }


def _rows_to_points(
    rows: list[list[float]],
    n_ports: int,
    matrix_format: str = "Full",
    *,
    filler_rows: bool = False,
) -> tuple[Iterator[tuple[float, list[tuple[float, float]]]], int]:
    """Assemble numeric rows into ``(frequency, pairs)`` records.

    Returns ``(iterator, lines_per_point)``.
    """
    n_pairs = pair_count_for_format(n_ports, matrix_format)
    expected_reals = 1 + 2 * n_pairs

    if filler_rows and n_ports >= 3 and matrix_format.strip().lower().startswith("full"):
        per_point = n_ports

        def _gen_filler() -> Iterator[tuple[float, list[tuple[float, float]]]]:
            expected_width = 2 * n_ports + 1
            group: list[list[float]] = []
            for row in rows:
                if len(row) != expected_width:
                    continue
                group.append(row)
                if len(group) < per_point:
                    continue
                freq = group[0][0]
                flat = [val for line in group for val in line[1:]]
                group = []
                if len(flat) == 2 * n_pairs:
                    yield freq, list(zip(flat[::2], flat[1::2], strict=True))

        return _gen_filler(), per_point

    def _gen_stream() -> Iterator[tuple[float, list[tuple[float, float]]]]:
        buf: list[float] = []
        for row in rows:
            buf.extend(row)
            while len(buf) >= expected_reals:
                chunk = buf[:expected_reals]
                buf = buf[expected_reals:]
                freq = chunk[0]
                flat = chunk[1:]
                yield freq, list(zip(flat[::2], flat[1::2], strict=True))

    return _gen_stream(), 1


def _detect_1x_layout(
    rows: list[list[float]],
    hint: int | None,
) -> tuple[int | None, int, bool, bool, int]:
    """Detect port count and layout for Touchstone 1.x rows.

    Returns ``(n_ports, lines_per_point, guessed, filler_rows, noise_rows)``.
    """
    if not rows:
        return None, 1, False, False, 0

    first_width = len(rows[0])
    # First check uniform-width rows (the common case, including legacy filler-wrapped rows).
    same_width = [row for row in rows if len(row) == first_width]
    noise_rows = sum(1 for row in rows if len(row) != first_width and len(row) in (5, 6))

    # Case A: hint matches wrapped filler rows (width == 2*hint + 1, hint >= 3)
    # Only assume filler frequency tokens when continuation rows ALSO have width 2*hint + 1
    # (standard Touchstone 1.0/2.0 continuation lines omit the frequency token, e.g. widths 7, 6, 6).
    if hint is not None and hint >= 3 and first_width == 2 * hint + 1:
        needed = 1 + 2 * hint * hint
        if len(rows) >= hint and all(len(r) == first_width for r in rows[:hint]):
            if sum(len(r) for r in rows) % needed == 0 and len(rows) % hint != 0:
                return hint, 1, False, False, 0
            return hint, hint, False, True, noise_rows
        if len(rows) > 1 and len(rows[1]) < first_width:
            # Looks like standard continuation lines without filler frequency
            return hint, 1, False, False, 0

    # Case B: uniform rows with single-line or filler-wrapped layout
    if first_width >= 3 and (first_width - 1) % 2 == 0 and len(same_width) == len(rows) - noise_rows:
        n_ports, lines_per_point, guessed = _infer_ports(first_width, hint, same_width)
        if n_ports is not None:
            filler = lines_per_point > 1
            return n_ports, lines_per_point, guessed, filler, noise_rows

    # Case C: Touchstone 1.0/2.0 continuation lines WITHOUT filler frequency
    # e.g. 3-port wrapped as 1+6, 6, 6 (lengths 7, 6, 6) or 4-port as 1+8, 8, 8, 8 (lengths 9, 8, 8, 8)
    # or arbitrary wrapping of 1 + 2 * n^2 tokens.
    if hint is not None and hint >= 1:
        needed = 1 + 2 * hint * hint
        total_tokens = sum(len(row) for row in rows)
        if total_tokens >= needed and total_tokens % needed == 0:
            return hint, 1, False, False, 0
        # Even with trailing noise rows: check if leading rows form exact points
        running = 0
        for idx, row in enumerate(rows):
            running += len(row)
            if running > 0 and running % needed == 0:
                if idx + 1 == len(rows):
                    return hint, 1, False, False, 0
        # Trailing noise rows (5 or 6 tokens) after complete points
        trimmed = list(rows)
        dropped = 0
        while trimmed and len(trimmed[-1]) in (5, 6):
            total_without = sum(len(r) for r in trimmed[:-1])
            if total_without >= needed and total_without % needed == 0:
                trimmed.pop()
                dropped += 1
                break
            trimmed.pop()
            dropped += 1
        if trimmed and sum(len(r) for r in trimmed) % needed == 0:
            return hint, 1, False, False, dropped

    # Fallback: try uniform width inference even with stray rows
    if first_width >= 3:
        n_ports, lines_per_point, guessed = _infer_ports(first_width, hint, same_width)
        if n_ports is not None:
            return n_ports, lines_per_point, guessed, lines_per_point > 1, noise_rows

    return None, 1, False, False, noise_rows


def _separate_noise_rows(rows: list[list[float]], n_ports: int, filler_rows: bool, columns: int) -> tuple[list[list[float]], int]:
    """Split trailing noise-parameter rows from Touchstone 1.x network rows.

    Detects the standard Touchstone 1.0 noise block boundary via frequency
    rollback (``f <= f_prev``) on complete rows before falling back to token
    count divisibility checks.
    """
    if not rows:
        return rows, 0
    if n_ports <= 2 and columns == 1 + 2 * n_ports * n_ports:
        complete_freqs = [r[0] for r in rows if len(r) == columns and r]
        if len(complete_freqs) >= 2:
            ascending = complete_freqs[1] >= complete_freqs[0]
            prev_f: float | None = None
            for idx, row in enumerate(rows):
                if len(row) == columns and row:
                    cur_f = row[0]
                    if prev_f is not None and (
                        (ascending and cur_f <= prev_f) or (not ascending and cur_f >= prev_f)
                    ):
                        return rows[:idx], len(rows) - idx
                    prev_f = cur_f
        data = [r for r in rows if len(r) == columns]
        noise = sum(1 for r in rows if len(r) != columns and len(r) in (5, 6))
        return data, noise
    if filler_rows:
        data = [r for r in rows if len(r) == columns]
        noise = sum(1 for r in rows if len(r) != columns and len(r) in (5, 6))
        return data, noise
    needed = 1 + 2 * n_ports * n_ports
    total = sum(len(r) for r in rows)
    if total % needed == 0:
        return rows, 0
    trimmed = list(rows)
    noise = 0
    while trimmed and sum(len(r) for r in trimmed) % needed != 0 and len(trimmed[-1]) in (5, 6):
        trimmed.pop()
        noise += 1
    return trimmed, noise


def iter_points_1x(
    parsed: dict[str, Any],
    info: TouchstoneInfo,
) -> tuple[Iterator[tuple[float, list[str], list[tuple[float, float]]]], int]:
    """Iterate ``(freq_hz, names, pairs)`` over a Touchstone 1.x parsed stream.

    Returns ``(point_iterator, noise_rows)``.
    """
    n_ports = info.n_ports
    assert n_ports is not None
    rows = parsed["network_rows"]
    filler = bool(parsed.get("_filler_rows"))
    if n_ports >= 3 and info.columns == 2 * n_ports + 1 and "_filler_rows" not in parsed:
        # Double-check whether continuation rows exist without filler
        if len(rows) >= n_ports and all(len(r) == 2 * n_ports + 1 for r in rows[: n_ports]):
            filler = True
    data_rows, noise_rows = _separate_noise_rows(rows, n_ports, filler, info.columns)
    gen, _ = _rows_to_points(data_rows, n_ports, "Full", filler_rows=filler)
    order = matrix_order(n_ports, "Full")
    names = [param_name(r, c, n_ports) for r, c in order]
    mult = info.freq_multiplier

    def _wrapped() -> Iterator[tuple[float, list[str], list[tuple[float, float]]]]:
        for freq, pairs in gen:
            yield freq * mult, names, pairs

    return _wrapped(), noise_rows


def iter_points_2x(
    parsed: dict[str, Any],
) -> tuple[Iterator[tuple[float, list[str], list[tuple[float, float]]]], dict[str, Any]]:
    """Iterate ``(freq_hz, names, pairs)`` over a Touchstone 2.0 parsed stream.

    Handles Full, Lower and Upper ``[Matrix Format]`` (Lower/Upper are expanded
    into a symmetric full matrix). Sparse is not assembled.
    """
    stated = parsed["stated"]
    ports = int(stated["number of ports"]) if stated.get("number of ports", "").strip().isdigit() else None
    option = parsed["option"] or {}
    freq_unit = str(option.get("freq_unit") or "").upper()
    multiplier = _FREQ_MULTIPLIER.get(freq_unit, 1.0)
    mat_fmt = stated.get("matrix format", "Full").strip() or "Full"
    two_port_order = (
        parsed.get("two_port_data_order") or stated.get("two-port data order") or "21_12"
    ).strip() or "21_12"
    sparse = mat_fmt.lower().startswith("sparse")
    rows = parsed["network_rows"]
    meta: dict[str, Any] = {
        "n_ports": ports,
        "matrix_format": mat_fmt,
        "sparse": sparse,
        "freq_unit": freq_unit or None,
        "multiplier": multiplier,
        "assembled": False,
    }
    if parsed.get("two_port_data_order"):
        meta["two_port_data_order"] = parsed["two_port_data_order"]
    if not ports or not rows or sparse:
        return iter(()), meta

    first_width = len(rows[0])
    filler = (
        mat_fmt.lower().startswith("full")
        and ports >= 3
        and first_width == 2 * ports + 1
        and (
            len(rows) >= ports
            and all(len(r) == 2 * ports + 1 for r in rows[: min(len(rows), ports * 2)])
        )
    )
    # If every row has exact single-point full width, not filler
    n_pairs = pair_count_for_format(ports, mat_fmt)
    if first_width == 1 + 2 * n_pairs:
        filler = False

    # Filter out obviously malformed lines (e.g. a text line was already skipped in stream parse).
    # For filler mode, rows of wrong length are skipped inside _rows_to_points.
    if not filler:
        # Check if rows are uniform single-point width; skip stray wrong-width rows if so
        if first_width == 1 + 2 * n_pairs:
            rows = [r for r in rows if len(r) == first_width]
        elif sum(len(r) for r in rows) < 1 + 2 * n_pairs:
            return iter(()), meta

    order = matrix_order(ports, mat_fmt, two_port_order=two_port_order)
    is_triangular = mat_fmt.lower().startswith(("lower", "upper"))
    mm_tokens = [tok.strip().lower() for tok in str(parsed.get("mixed_mode_order") or "").split() if tok.strip()]
    is_mixed_mode = bool(mm_tokens)
    meta["mixed_mode"] = is_mixed_mode
    if is_mixed_mode:
        # Map Touchstone 2.0 [Mixed-Mode Order] tokens cleanly:
        # either explicit matrix entries (e.g. Sdd11 Sdc12 ...) or port labels (e.g. D1,2 C1,2)
        # whose count matches the number of ports.
        _mm_entry_re = re.compile(r"^s(?:dd|dc|cd|cc)\d+_?\d+$")
        mm_names: list[str] = []
        if len(mm_tokens) == len(order) and all(_mm_entry_re.match(tok) for tok in mm_tokens):
            mm_names = list(mm_tokens)
        elif len(mm_tokens) == ports:
            port_labels = [tok.replace(",", "") for tok in mm_tokens]
            if all(lbl.startswith(("d", "c", "s")) and len(lbl) >= 2 for lbl in port_labels):
                for r, c in order:
                    lr, lc = port_labels[r], port_labels[c]
                    if lr[0] in ("d", "c") and lc[0] in ("d", "c"):
                        mm_names.append(f"s{lr[0]}{lc[0]}{r + 1}{c + 1}")
                    else:
                        mm_names.append(param_name(r, c, ports))
        names = mm_names if len(mm_names) == len(order) else [param_name(r, c, ports) for r, c in order]
    else:
        names = [param_name(r, c, ports) for r, c in order]
    gen, _ = _rows_to_points(rows, ports, mat_fmt, filler_rows=filler)
    meta["assembled"] = True

    def _wrapped() -> Iterator[tuple[float, list[str], list[tuple[float, float]]]]:
        for freq, pairs in gen:
            if is_triangular:
                full_names, full_pairs = expand_triangular(order, pairs, ports)
                yield freq * multiplier, full_names, full_pairs
            else:
                yield freq * multiplier, names, pairs

    return _wrapped(), meta


def info_from_parsed(
    parsed: dict[str, Any], *, name: str = ""
) -> TouchstoneInfo:
    """Populate a :class:`TouchstoneInfo` from an already-parsed Touchstone stream."""
    info = TouchstoneInfo(n_ports_from_name=ports_from_name(name) if name else None)
    info.comment_lines = parsed["comment_lines"]
    info.truncated = parsed["truncated"]
    info.version_2 = parsed["version_2"]
    info.two_port_data_order = parsed.get("two_port_data_order")
    info.mixed_mode_order = parsed.get("mixed_mode_order")
    info.port_reference_ohms = parsed.get("port_reference_ohms")
    info.port_names = dict(parsed.get("port_names") or {})
    info.is_renormalized = parsed.get("is_renormalized")

    option = parsed["option"]
    if option is not None:
        info.freq_unit = option["freq_unit"]
        info.freq_multiplier = _FREQ_MULTIPLIER[info.freq_unit]
        info.parameter = option["parameter"]
        info.data_format = option["format"]
        info.reference_text = option["reference_impedance_comment"]

    if info.version_2:
        gen_2x, meta_2x = iter_points_2x(parsed)
        info.n_ports = meta_2x.get("n_ports")
        freqs_2x = [f for f, _n, _p in gen_2x if math.isfinite(f) and f >= 0.0]
        info.n_points = len(freqs_2x)
        if freqs_2x:
            info.f_min_hz = min(freqs_2x)
            info.f_max_hz = max(freqs_2x)
        if meta_2x.get("mixed_mode"):
            info.issues.append("mixed-mode matrix ordering declared via [Mixed-Mode Order]")
        return info

    rows: list[list[float]] = parsed["network_rows"]
    if not rows or sum(len(r) for r in rows) < 3:
        info.issues.append("no data rows")
        return info

    info.columns = len(rows[0])
    n_ports, _lines_per_point, guessed, filler_rows, _noise = _detect_1x_layout(
        rows, info.n_ports_from_name
    )
    if n_ports is None:
        info.issues.append(f"cannot infer the port count from {info.columns} columns")
        return info

    info.n_ports = n_ports
    parsed["_filler_rows"] = filler_rows
    if guessed:
        info.issues.append(f"port count of {n_ports} inferred from the layout of the data")
    elif info.n_ports_from_name not in (None, n_ports):
        info.issues.append(
            f"file name says {info.n_ports_from_name} ports, data has {n_ports}"
        )
    if info.data_format is None:
        info.issues.append("no option line; format and units are not recorded")

    data_rows, _noise_rows = _separate_noise_rows(rows, n_ports, filler_rows, info.columns)
    gen, _ = _rows_to_points(data_rows, n_ports, "Full", filler_rows=filler_rows)
    frequencies: list[float] = []
    all_zero: bool | None = True if (n_ports >= 2 and not info.truncated and info.parameter == "S") else None
    for freq, pairs in gen:
        if not math.isfinite(freq) or freq < 0.0:
            continue
        frequencies.append(freq)
        if all_zero:
            for idx, (mag_or_re, ang_or_im) in enumerate(pairs):
                if idx // n_ports == idx % n_ports:
                    continue
                if mag_or_re != 0.0 or ang_or_im != 0.0:
                    all_zero = False
                    break

    info.n_points = len(frequencies)
    if frequencies:
        info.f_min_hz = min(frequencies) * info.freq_multiplier
        info.f_max_hz = max(frequencies) * info.freq_multiplier
    if frequencies and n_ports >= 2 and not info.truncated and info.parameter == "S":
        info.offdiagonal_all_zero = all_zero
    return info


def read_touchstone(path: str | Path, *, max_points: int = 2_000_000) -> TouchstoneInfo:
    file_path = Path(path)
    with open(file_path, "rb") as handle:
        raw = handle.read(_MAX_BYTES)
    # Honor UTF-32/UTF-16/UTF-8 BOMs while keeping latin-1 safety for arbitrary bytes
    from ..textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(raw)

    hint = ports_from_name(file_path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint, max_points=max_points)
    return info_from_parsed(parsed, name=file_path.name)


def _infer_ports(
    columns: int, hint: int | None, rows: list[list[float]]
) -> tuple[int | None, int, bool]:
    """Return (ports, data lines per frequency point, whether this was a guess).

    One line holds a full matrix when ``columns == 1 + 2 * n * n``. For three or
    more ports the matrix is wrapped over ``n`` lines of ``2 * n + 1`` numbers.
    The two shapes collide whenever ``n * n`` ports fit on one line: a four-port
    wrapped matrix is nine columns wide, exactly like a two-port line.
    """
    half = (columns - 1) / 2
    if hint is not None and columns == 2 * hint + 1 and hint >= 3:
        return hint, hint, False
    if half != int(half):
        return None, 1, False
    area = int(half)
    square = math.isqrt(area)
    if square * square == area and square >= 1:
        wrapped = square * square
        if wrapped >= 3 and not _frequencies_monotonic(rows):
            return wrapped, wrapped, True
        return square, 1, False
    if area >= 3:
        return area, area, True
    return None, 1, False


def _frequencies_monotonic(rows: list[list[float]]) -> bool:
    """True when the first column runs strictly upward or downward, like a frequency axis."""
    first = [row[0] for row in rows[:12]]
    if len(first) < 2:
        return True
    increasing = all(later > earlier for earlier, later in zip(first, first[1:], strict=False))
    decreasing = all(later < earlier for earlier, later in zip(first, first[1:], strict=False))
    return increasing or decreasing


def _frequencies_increase(rows: list[list[float]]) -> bool:
    """True when the first column runs upwards, as a frequency axis would."""
    first = [row[0] for row in rows[:12]]
    return all(later > earlier for earlier, later in zip(first, first[1:], strict=False))
