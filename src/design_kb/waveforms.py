"""Compact S-parameter waveform signatures for mask and curve similarity search.

Pure stdlib implementation with optional ``numpy`` acceleration for resampling
and RMSE evaluation. All stored blobs use little-endian IEEE 754 float32 via
:class:`array.array`.

Every value computed here (resampled bins, extrema, -10 dB bandwidth, mask
margins/violations, similarity scores) is derived from the recorded frequency
sweep and marked with ``derived=True``.
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from array import array
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .readers.touchstone import (
    _FREQ_MULTIPLIER,
    _MAX_BYTES,
    TouchstoneInfo,
    _detect_1x_layout,
    iter_points_1x,
    iter_points_2x,
    parse_touchstone_stream,
    ports_from_name,
)
from .store import Store, utcnow

DEFAULT_BINS = 64

_DERIVED_METHOD = "linear_resample_float32"
_SIMILARITY_SCALE_DB = 5.0
_NOTE_PREFIX = "note:"
_HINT_KINDS = frozenset({"design_run", "design_note", "rule", "em_project"})
_DEFAULT_OPTION = {
    "freq_unit": "GHZ",
    "parameter": "S",
    "format": "MA",
    "reference_impedance_comment": "50",
}


def _get_numpy() -> Any | None:
    """Return numpy if installed, otherwise ``None`` (pure-stdlib fallback)."""
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def encode_f32(vals: Sequence[float] | None) -> bytes | None:
    """Encode a float sequence as a little-endian IEEE 754 float32 BLOB."""
    if vals is None:
        return None
    seq = [float(v) for v in vals]
    if not seq:
        return None
    arr = array("f", seq)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def decode_f32(blob: bytes | memoryview | None) -> list[float] | None:
    """Decode a little-endian IEEE 754 float32 BLOB back to a list of floats."""
    if blob is None:
        return None
    buf = bytes(blob)
    if not buf or len(buf) % 4 != 0:
        return None
    arr = array("f")
    arr.frombytes(buf)
    if sys.byteorder != "little":
        arr.byteswap()
    return list(arr)


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clean_series(
    freqs_hz: Sequence[float],
    values: Sequence[float],
) -> tuple[list[float], list[float]] | None:
    """Pair, validate finite values, sort by frequency, and average duplicates."""
    if len(freqs_hz) != len(values):
        return None
    pairs: list[tuple[float, float]] = []
    for f_raw, v_raw in zip(freqs_hz, values, strict=True):
        f = _to_finite_float(f_raw)
        v = _to_finite_float(v_raw)
        if f is not None and v is not None:
            pairs.append((f, v))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    ys: list[float] = []
    idx = 0
    total = len(pairs)
    while idx < total:
        freq = pairs[idx][0]
        acc = pairs[idx][1]
        count = 1
        idx += 1
        while idx < total and pairs[idx][0] == freq:
            acc += pairs[idx][1]
            count += 1
            idx += 1
        xs.append(freq)
        ys.append(acc / count)

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, ys


def _linspace(lo: float, hi: float, n: int) -> list[float]:
    if n <= 1:
        return [lo]
    step = (hi - lo) / (n - 1)
    grid = [lo + i * step for i in range(n - 1)]
    grid.append(hi)
    return grid


def _linear_resample(
    xs: list[float],
    ys: list[float],
    target_xs: list[float],
    np: Any | None = None,
) -> list[float]:
    if np is not None:
        return [float(v) for v in np.interp(target_xs, xs, ys).tolist()]
    out: list[float] = []
    n = len(xs)
    j = 0
    for tx in target_xs:
        if tx <= xs[0]:
            out.append(ys[0])
            continue
        if tx >= xs[-1]:
            out.append(ys[-1])
            continue
        while j < n - 2 and xs[j + 1] < tx:
            j += 1
        x0, x1 = xs[j], xs[j + 1]
        y0, y1 = ys[j], ys[j + 1]
        if x1 <= x0:
            out.append(y1)
        else:
            t = (tx - x0) / (x1 - x0)
            out.append(y0 + t * (y1 - y0))
    return out


def _bandwidth_below_db(
    freqs_ghz: list[float],
    values_db: list[float],
    threshold_db: float = -10.0,
) -> float:
    """Total frequency span (GHz) where a curve stays at or below ``threshold_db``.

    Uses linear interpolation at threshold crossings between adjacent points.
    """
    if len(freqs_ghz) < 2:
        return 0.0
    bw = 0.0
    for i in range(len(freqs_ghz) - 1):
        f0, f1 = freqs_ghz[i], freqs_ghz[i + 1]
        y0, y1 = values_db[i], values_db[i + 1]
        if f1 <= f0:
            continue
        b0 = y0 <= threshold_db
        b1 = y1 <= threshold_db
        if b0 and b1:
            bw += f1 - f0
        elif b0 and not b1:
            t = (threshold_db - y0) / (y1 - y0)
            bw += t * (f1 - f0)
        elif not b0 and b1:
            t = (threshold_db - y0) / (y1 - y0)
            bw += (1.0 - t) * (f1 - f0)
    return round(bw, 6)


def extract_waveform_signature(
    freqs_hz: Sequence[float],
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    s11_phase_rad: Sequence[float] | None = None,
    *,
    n_ports: int = 2,
    n_bins: int = DEFAULT_BINS,
) -> dict[str, Any] | None:
    """Build a compact resampled waveform signature dict from frequency-domain arrays.

    Validates finite values, sorts unsorted frequencies, averages duplicate
    frequency points, requires at least 2 distinct finite frequency points, and
    linearly resamples each available trace onto ``n_bins`` evenly spaced bins.
    Returns ``None`` if no valid signature can be constructed.
    """
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 2:
        return None
    if isinstance(n_ports, bool) or not isinstance(n_ports, int) or n_ports < 1:
        return None
    if s11_db is None and s21_db is None and s11_phase_rad is None:
        return None

    freqs_list = list(freqs_hz)
    if len(freqs_list) < 2:
        return None

    series_raw: dict[str, Sequence[float] | None] = {
        "s11_db": s11_db,
        "s21_db": s21_db,
        "s11_phase_rad": s11_phase_rad,
    }
    cleaned: dict[str, tuple[list[float], list[float]]] = {}
    for key, vals in series_raw.items():
        if vals is None:
            continue
        vals_list = list(vals)
        if len(vals_list) != len(freqs_list):
            return None
        pair = _clean_series(freqs_list, vals_list)
        if pair is not None:
            cleaned[key] = pair

    if not cleaned:
        return None

    f_min_hz = min(xs[0] for xs, _ in cleaned.values())
    f_max_hz = max(xs[-1] for xs, _ in cleaned.values())
    if not (math.isfinite(f_min_hz) and math.isfinite(f_max_hz)) or f_max_hz <= f_min_hz:
        return None

    np = _get_numpy()
    target_hz = _linspace(f_min_hz, f_max_hz, n_bins)

    resampled: dict[str, list[float] | None] = {
        "s11_db": None,
        "s21_db": None,
        "s11_phase_rad": None,
    }
    for key, (xs, ys) in cleaned.items():
        resampled[key] = _linear_resample(xs, ys, target_hz, np=np)

    n_points = max(len(xs) for xs, _ in cleaned.values())
    f_min_ghz = f_min_hz / 1e9
    f_max_ghz = f_max_hz / 1e9

    s11_min_db: float | None = None
    s11_min_freq_ghz: float | None = None
    s11_bw_10db_ghz: float | None = None
    if "s11_db" in cleaned:
        xs11, ys11 = cleaned["s11_db"]
        min_idx = min(range(len(ys11)), key=lambda i: ys11[i])
        s11_min_db = round(ys11[min_idx], 4)
        s11_min_freq_ghz = round(xs11[min_idx] / 1e9, 6)
        s11_bw_10db_ghz = _bandwidth_below_db([x / 1e9 for x in xs11], ys11, -10.0)

    s21_max_db: float | None = None
    s21_min_db: float | None = None
    if "s21_db" in cleaned:
        _, ys21 = cleaned["s21_db"]
        s21_max_db = round(max(ys21), 4)
        s21_min_db = round(min(ys21), 4)

    meta: dict[str, Any] = {
        "s11_min_db": s11_min_db,
        "s11_min_freq_ghz": s11_min_freq_ghz,
        "s11_bw_10db_ghz": s11_bw_10db_ghz,
        "s21_max_db": s21_max_db,
        "s21_min_db": s21_min_db,
        "derived": True,
        "derived_method": _DERIVED_METHOD,
    }

    return {
        "n_ports": n_ports,
        "f_min_ghz": float(f_min_ghz),
        "f_max_ghz": float(f_max_ghz),
        "n_points": int(n_points),
        "n_bins": int(n_bins),
        "s11_db": resampled["s11_db"],
        "s21_db": resampled["s21_db"],
        "s11_phase_rad": resampled["s11_phase_rad"],
        "meta": meta,
    }


def store_signature(
    store: Store,
    asset_id: str,
    sig: dict[str, Any],
    *,
    kind: str = "s_param",
) -> None:
    """Insert or update a waveform signature row in ``waveform_signatures``."""
    meta = sig.get("meta") if isinstance(sig.get("meta"), dict) else {}
    store.conn.execute(
        "INSERT INTO waveform_signatures "
        "(asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        "s11_db, s21_db, s11_phase_rad, meta_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(asset_id) DO UPDATE SET "
        "kind = excluded.kind, "
        "n_ports = excluded.n_ports, "
        "f_min_ghz = excluded.f_min_ghz, "
        "f_max_ghz = excluded.f_max_ghz, "
        "n_points = excluded.n_points, "
        "n_bins = excluded.n_bins, "
        "s11_db = excluded.s11_db, "
        "s21_db = excluded.s21_db, "
        "s11_phase_rad = excluded.s11_phase_rad, "
        "meta_json = excluded.meta_json, "
        "updated_at = excluded.updated_at",
        (
            str(asset_id),
            str(kind),
            int(sig["n_ports"]),
            float(sig["f_min_ghz"]),
            float(sig["f_max_ghz"]),
            int(sig["n_points"]),
            int(sig["n_bins"]),
            encode_f32(sig.get("s11_db")),
            encode_f32(sig.get("s21_db")),
            encode_f32(sig.get("s11_phase_rad")),
            json.dumps(meta, ensure_ascii=False),
            utcnow(),
        ),
    )


def _pair_to_db_phase(first: float, second: float, data_format: str) -> tuple[float, float]:
    """Convert a Touchstone data pair in ``RI``, ``MA``, or ``DB`` to ``(db, phase_rad)``."""
    fmt = data_format.upper()
    if fmt == "DB":
        return float(first), math.radians(float(second))
    if fmt == "MA":
        mag = float(first)
        ang_rad = math.radians(float(second))
        if mag < 0 or not math.isfinite(mag):
            return math.nan, ang_rad
        db = 20.0 * math.log10(mag) if mag > 0.0 else -math.inf
        return db, ang_rad
    if fmt == "RI":
        re_val = float(first)
        im_val = float(second)
        if not (math.isfinite(re_val) and math.isfinite(im_val)):
            return math.nan, math.nan
        mag = math.hypot(re_val, im_val)
        db = 20.0 * math.log10(mag) if mag > 0.0 else -math.inf
        return db, math.atan2(im_val, re_val)
    return math.nan, math.nan


def index_waveform_from_touchstone(
    store: Store,
    asset_id: str,
    path: str | Path,
    *,
    kind: str = "s_param",
    n_bins: int = DEFAULT_BINS,
) -> bool:
    """Parse a Touchstone 1.0/2.0 file via ``readers.touchstone`` and store its signature.

    Returns ``True`` when a signature was extracted and stored, ``False`` otherwise.
    """
    file_path = Path(path)
    try:
        with open(file_path, "rb") as handle:
            raw = handle.read(_MAX_BYTES)
    except OSError:
        return False

    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("latin-1")

    hint = ports_from_name(file_path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    option = parsed.get("option") or dict(_DEFAULT_OPTION)
    parameter = str(option.get("parameter") or "S").upper()
    data_format = str(option.get("format") or "MA").upper()
    freq_unit = str(option.get("freq_unit") or "GHZ").upper()

    if parameter != "S" or data_format not in ("DB", "MA", "RI"):
        return False
    freq_mult = _FREQ_MULTIPLIER.get(freq_unit, 1.0)

    if parsed.get("version_2"):
        point_iter, meta2 = iter_points_2x(parsed)
        if not meta2.get("assembled") or not meta2.get("n_ports"):
            return False
        n_ports = int(meta2["n_ports"])
    else:
        rows = parsed.get("network_rows") or []
        if not rows:
            return False
        n_ports_opt, _lines, _guessed, filler_rows, _noise = _detect_1x_layout(rows, hint)
        if n_ports_opt is None:
            return False
        n_ports = int(n_ports_opt)
        info = TouchstoneInfo(
            n_ports=n_ports,
            n_ports_from_name=hint,
            freq_unit=freq_unit,
            freq_multiplier=freq_mult,
            parameter=parameter,
            data_format=data_format,
            columns=len(rows[0]),
            version_2=False,
        )
        parsed["_filler_rows"] = filler_rows
        point_iter, _ = iter_points_1x(parsed, info)

    freqs_hz: list[float] = []
    s11_db: list[float] = []
    s11_phase_rad: list[float] = []
    s21_db: list[float] = []
    saw_s11 = False
    saw_s21 = False

    s11_keys = {"s11", "s1_1"}
    s21_keys = {"s21", "s2_1"}

    for freq_hz, names, pairs in point_iter:
        if not math.isfinite(freq_hz):
            continue
        by_name = {n.lower(): p for n, p in zip(names, pairs, strict=True)}
        p11 = next((by_name[k] for k in s11_keys if k in by_name), None)
        p21 = next((by_name[k] for k in s21_keys if k in by_name), None) if n_ports >= 2 else None
        if p11 is None and p21 is None:
            continue
        freqs_hz.append(float(freq_hz))
        if p11 is not None:
            saw_s11 = True
            db11, ph11 = _pair_to_db_phase(p11[0], p11[1], data_format)
            s11_db.append(db11)
            s11_phase_rad.append(ph11)
        else:
            s11_db.append(math.nan)
            s11_phase_rad.append(math.nan)
        if p21 is not None:
            saw_s21 = True
            db21, _ = _pair_to_db_phase(p21[0], p21[1], data_format)
            s21_db.append(db21)
        else:
            s21_db.append(math.nan)

    if len(freqs_hz) < 2:
        return False

    sig = extract_waveform_signature(
        freqs_hz,
        s11_db=s11_db if saw_s11 else None,
        s21_db=s21_db if saw_s21 else None,
        s11_phase_rad=s11_phase_rad if saw_s11 else None,
        n_ports=n_ports,
        n_bins=n_bins,
    )
    if sig is None:
        return False

    store_signature(store, asset_id, sig, kind=kind)
    return True


def index_waveform_from_csv(
    store: Store,
    asset_id: str,
    path: str | Path,
    *,
    kind: str = "s_param",
    n_bins: int = DEFAULT_BINS,
) -> bool:
    """Parse an S-parameter CSV (``freq_hz,re_S11,im_S11,...``) and store its signature."""
    from .readers.sparams_csv import parse_port_column

    file_path = Path(path)
    try:
        with open(file_path, encoding="utf-8-sig", errors="replace") as handle:
            header_line = handle.readline()
            if not header_line:
                return False
            headers = [cell.strip() for cell in header_line.split(",")]
            if not headers:
                return False
            freq_idx = 0
            freq_scale = 1.0
            for idx, col in enumerate(headers):
                low = col.lower()
                if low in ("freq_hz", "frequency_hz", "f_hz"):
                    freq_idx, freq_scale = idx, 1.0
                    break
                if low in ("freq_ghz", "frequency_ghz", "f_ghz"):
                    freq_idx, freq_scale = idx, 1e9
                    break
                if low in ("freq_mhz", "frequency_mhz", "f_mhz"):
                    freq_idx, freq_scale = idx, 1e6
                    break
                if low in ("freq_khz", "frequency_khz", "f_khz"):
                    freq_idx, freq_scale = idx, 1e3
                    break
                if low in ("freq", "frequency"):
                    freq_idx, freq_scale = idx, 1.0
                    break

            re_cols: dict[tuple[int, int], int] = {}
            im_cols: dict[tuple[int, int], int] = {}
            mag_cols: dict[tuple[int, int], int] = {}
            db_cols: dict[tuple[int, int], int] = {}
            max_port = 0
            for idx, col in enumerate(headers):
                parsed = parse_port_column(col)
                if parsed is None:
                    continue
                prefix, i, j = parsed
                max_port = max(max_port, i, j)
                if prefix == "re":
                    re_cols[(i, j)] = idx
                elif prefix == "im":
                    im_cols[(i, j)] = idx
                elif prefix == "mag":
                    mag_cols[(i, j)] = idx
                elif prefix == "db":
                    db_cols[(i, j)] = idx

            if max_port == 0:
                return False
            has_s11_ri = (1, 1) in re_cols and (1, 1) in im_cols
            has_s11_db = (1, 1) in db_cols
            has_s11_mag = (1, 1) in mag_cols
            has_s21_ri = (2, 1) in re_cols and (2, 1) in im_cols
            has_s21_db = (2, 1) in db_cols
            has_s21_mag = (2, 1) in mag_cols
            if not (has_s11_ri or has_s11_db or has_s11_mag or has_s21_ri or has_s21_db or has_s21_mag):
                return False

            freqs_hz: list[float] = []
            s11_db: list[float] = []
            s11_phase: list[float] = []
            s21_db: list[float] = []
            saw_s11 = False
            saw_s21 = False

            for row_idx, raw in enumerate(handle):
                if row_idx >= 200_000:
                    break
                cells = raw.split(",")
                if len(cells) <= freq_idx:
                    continue
                f_val = _to_finite_float(cells[freq_idx])
                if f_val is None:
                    continue
                freqs_hz.append(f_val * freq_scale)

                if has_s11_ri:
                    re_i, im_i = re_cols[(1, 1)], im_cols[(1, 1)]
                    if len(cells) > max(re_i, im_i):
                        rv, iv = _to_finite_float(cells[re_i]), _to_finite_float(cells[im_i])
                        if rv is not None and iv is not None:
                            db, ph = _pair_to_db_phase(rv, iv, "RI")
                            s11_db.append(db)
                            s11_phase.append(ph)
                            saw_s11 = True
                        else:
                            s11_db.append(math.nan)
                            s11_phase.append(math.nan)
                    else:
                        s11_db.append(math.nan)
                        s11_phase.append(math.nan)
                elif has_s11_db and len(cells) > db_cols[(1, 1)]:
                    dv = _to_finite_float(cells[db_cols[(1, 1)]])
                    s11_db.append(dv if dv is not None else math.nan)
                    s11_phase.append(math.nan)
                    saw_s11 = saw_s11 or (dv is not None)
                elif has_s11_mag and len(cells) > mag_cols[(1, 1)]:
                    mv = _to_finite_float(cells[mag_cols[(1, 1)]])
                    if mv is not None and mv > 0:
                        s11_db.append(20.0 * math.log10(mv))
                        saw_s11 = True
                    else:
                        s11_db.append(math.nan)
                    s11_phase.append(math.nan)
                else:
                    s11_db.append(math.nan)
                    s11_phase.append(math.nan)

                if has_s21_ri:
                    re_i, im_i = re_cols[(2, 1)], im_cols[(2, 1)]
                    if len(cells) > max(re_i, im_i):
                        rv, iv = _to_finite_float(cells[re_i]), _to_finite_float(cells[im_i])
                        if rv is not None and iv is not None:
                            db, _ = _pair_to_db_phase(rv, iv, "RI")
                            s21_db.append(db)
                            saw_s21 = True
                        else:
                            s21_db.append(math.nan)
                    else:
                        s21_db.append(math.nan)
                elif has_s21_db and len(cells) > db_cols[(2, 1)]:
                    dv = _to_finite_float(cells[db_cols[(2, 1)]])
                    s21_db.append(dv if dv is not None else math.nan)
                    saw_s21 = saw_s21 or (dv is not None)
                elif has_s21_mag and len(cells) > mag_cols[(2, 1)]:
                    mv = _to_finite_float(cells[mag_cols[(2, 1)]])
                    if mv is not None and mv > 0:
                        s21_db.append(20.0 * math.log10(mv))
                        saw_s21 = True
                    else:
                        s21_db.append(math.nan)
                else:
                    s21_db.append(math.nan)
    except OSError:
        return False

    if len(freqs_hz) < 2 or not (saw_s11 or saw_s21):
        return False
    sig = extract_waveform_signature(
        freqs_hz,
        s11_db=s11_db if saw_s11 else None,
        s21_db=s21_db if saw_s21 else None,
        s11_phase_rad=s11_phase if saw_s11 and has_s11_ri else None,
        n_ports=max_port,
        n_bins=n_bins,
    )
    if sig is None:
        return False
    store_signature(store, asset_id, sig, kind=kind)
    return True


_TS_EXTS = frozenset({"s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp", "ts"})


def rebuild_waveform_signatures(
    store: Store,
    *,
    n_bins: int = DEFAULT_BINS,
    limit: int | None = None,
) -> dict[str, int]:
    """Scan all on-disk ``s_param`` assets and populate ``waveform_signatures``."""
    sql = (
        "SELECT a.asset_id, r.path AS root_path, f.rel_path, f.ext "
        "FROM assets a "
        "JOIN file_assets fa ON fa.asset_id = a.asset_id "
        "JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE a.kind = 's_param' AND f.status != 'missing' AND f.container IS NULL "
        "GROUP BY a.asset_id"
    )
    if limit is not None and limit > 0:
        sql += f" LIMIT {int(limit)}"
    rows = store.conn.execute(sql).fetchall()
    indexed = 0
    skipped = 0
    failed = 0
    for row in rows:
        ext = str(row["ext"] or "").lstrip(".").lower()
        target = Path(str(row["root_path"])) / str(row["rel_path"])
        if not target.is_file():
            skipped += 1
            continue
        try:
            if ext in _TS_EXTS:
                ok = index_waveform_from_touchstone(store, row["asset_id"], target, n_bins=n_bins)
            elif ext == "csv":
                ok = index_waveform_from_csv(store, row["asset_id"], target, n_bins=n_bins)
            else:
                skipped += 1
                continue
        except Exception:
            failed += 1
            continue
        if ok:
            indexed += 1
        else:
            skipped += 1
    store.commit()
    return {"scanned": len(rows), "indexed": indexed, "skipped": skipped, "failed": failed}


def _load_meta(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _uniform_sample_window(
    f_lo: float,
    f_hi: float,
    vals: list[float],
    win_lo: float,
    win_hi: float,
    np: Any | None = None,
) -> list[float]:
    """Evaluate a uniformly sampled curve over ``[win_lo, win_hi]`` (inclusive)."""
    xs = _linspace(f_lo, f_hi, len(vals))
    inner = [(x, y) for x, y in zip(xs, vals, strict=True) if win_lo <= x <= win_hi]
    targets = [win_lo]
    for x, _ in inner:
        if win_lo < x < win_hi:
            targets.append(x)
    if win_hi > win_lo:
        targets.append(win_hi)
    return _linear_resample(xs, vals, targets, np=np)


def _query_candidates(
    store: Store,
    f_min_ghz: float,
    f_max_ghz: float,
    n_ports: int | None,
) -> list[sqlite3.Row]:
    if n_ports is not None:
        return store.conn.execute(
            "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
            "s11_db, s21_db, s11_phase_rad, meta_json "
            "FROM waveform_signatures "
            "WHERE n_ports = ? AND f_min_ghz <= ? AND f_max_ghz >= ?",
            (int(n_ports), float(f_max_ghz), float(f_min_ghz)),
        ).fetchall()
    return store.conn.execute(
        "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        "s11_db, s21_db, s11_phase_rad, meta_json "
        "FROM waveform_signatures "
        "WHERE f_min_ghz <= ? AND f_max_ghz >= ?",
        (float(f_max_ghz), float(f_min_ghz)),
    ).fetchall()


def search_by_mask(
    store: Store,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    n_ports: int | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Rank stored waveforms against an S-parameter specification mask.

    Filters overlapping frequency ranges through ``waveform_sig_freq`` first,
    then evaluates every bin (and window endpoints) in the overlapping band.
    Sorts by ``violation_db ASC, margin_db DESC``.
    """
    if limit <= 0:
        return []
    lo = _to_finite_float(f_min_ghz)
    hi = _to_finite_float(f_max_ghz)
    if lo is None or hi is None or hi < lo:
        return []

    s11_ub = _to_finite_float(s11_max_db)
    s21_lb = _to_finite_float(s21_min_db)
    s21_ub = _to_finite_float(s21_max_db)
    need_s11 = s11_ub is not None
    need_s21 = s21_lb is not None or s21_ub is not None

    np = _get_numpy()
    rows = _query_candidates(store, lo, hi, n_ports)
    results: list[dict[str, Any]] = []

    for row in rows:
        row_lo = float(row["f_min_ghz"])
        row_hi = float(row["f_max_ghz"])
        win_lo = max(lo, row_lo)
        win_hi = min(hi, row_hi)
        if win_hi < win_lo:
            continue

        s11_vals = decode_f32(row["s11_db"]) if need_s11 else None
        s21_vals = decode_f32(row["s21_db"]) if need_s21 else None
        if need_s11 and (not s11_vals or len(s11_vals) < 2):
            continue
        if need_s21 and (not s21_vals or len(s21_vals) < 2):
            continue

        margins: list[float] = []
        violations: list[float] = []

        if need_s11 and s11_vals is not None and s11_ub is not None:
            sampled = _uniform_sample_window(row_lo, row_hi, s11_vals, win_lo, win_hi, np=np)
            for val in sampled:
                margin = s11_ub - val
                margins.append(margin)
                violations.append(max(0.0, -margin))

        if need_s21 and s21_vals is not None:
            sampled = _uniform_sample_window(row_lo, row_hi, s21_vals, win_lo, win_hi, np=np)
            if s21_lb is not None:
                for val in sampled:
                    margin = val - s21_lb
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
            if s21_ub is not None:
                for val in sampled:
                    margin = s21_ub - val
                    margins.append(margin)
                    violations.append(max(0.0, -margin))

        if margins:
            margin_db = min(margins)
            violation_db = max(violations)
        else:
            margin_db = 0.0
            violation_db = 0.0

        results.append(
            {
                "asset_id": str(row["asset_id"]),
                "kind": str(row["kind"]),
                "n_ports": int(row["n_ports"]),
                "f_min_ghz": row_lo,
                "f_max_ghz": row_hi,
                "satisfied": violation_db == 0.0,
                "violation_db": round(violation_db, 4),
                "margin_db": round(margin_db, 4),
                "meta": _load_meta(row["meta_json"]),
                "derived": True,
            }
        )

    results.sort(key=lambda item: (item["violation_db"], -item["margin_db"], item["asset_id"]))
    return results[: int(limit)]


def _rmse(a: list[float], b: list[float], np: Any | None = None) -> float:
    if not a:
        return math.inf
    if np is not None:
        arr_a = np.asarray(a, dtype=np.float64)
        arr_b = np.asarray(b, dtype=np.float64)
        return float(np.sqrt(np.mean((arr_a - arr_b) ** 2)))
    sq = sum((x - y) ** 2 for x, y in zip(a, b, strict=True))
    return math.sqrt(sq / len(a))


def _related_hints(
    store: Store,
    start_asset_id: str,
    *,
    max_hops: int = 2,
    max_hints: int = 20,
    max_fanout: int = 64,
) -> list[dict[str, Any]]:
    """Walk ``asset_edges`` around a waveform asset to gather diagnostic clues."""
    visited: set[str] = {start_asset_id}
    found: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, int]] = deque([(start_asset_id, 0)])

    while queue and len(found) < max_hints * 2:
        node, depth = queue.popleft()
        if depth >= max_hops:
            continue
        out_rows = store.conn.execute(
            "SELECT dst_id AS target, rel FROM asset_edges WHERE src_id = ? LIMIT ?",
            (node, max_fanout),
        ).fetchall()
        in_rows = store.conn.execute(
            "SELECT src_id AS target, rel FROM asset_edges WHERE dst_id = ? LIMIT ?",
            (node, max_fanout),
        ).fetchall()
        neighbors = [(str(r["target"]), str(r["rel"]), "out") for r in out_rows] + [
            (str(r["target"]), str(r["rel"]), "in") for r in in_rows
        ]
        for target, rel, direction in neighbors:
            if target in visited:
                continue
            visited.add(target)
            next_depth = depth + 1
            hint = _describe_hint_node(store, target, rel, direction, next_depth)
            if hint is not None and target not in found:
                found[target] = hint
            if next_depth < max_hops:
                queue.append((target, next_depth))

    hints = list(found.values())
    hints.sort(key=lambda h: (h["hops"], h["kind"], h["id"]))
    return hints[:max_hints]


def _describe_hint_node(
    store: Store,
    node_id: str,
    rel: str,
    direction: str,
    hops: int,
) -> dict[str, Any] | None:
    if node_id.startswith(_NOTE_PREFIX):
        note_id = node_id[len(_NOTE_PREFIX) :]
        row = store.conn.execute(
            "SELECT note_id, claim, status FROM design_notes WHERE note_id = ?",
            (note_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": node_id,
            "kind": "design_note",
            "title": str(row["claim"]),
            "status": str(row["status"]),
            "rel": rel,
            "direction": direction,
            "hops": hops,
        }
    row = store.conn.execute(
        "SELECT asset_id, kind, title FROM assets WHERE asset_id = ?",
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    asset_kind = str(row["kind"])
    if asset_kind not in _HINT_KINDS:
        return None
    return {
        "id": str(row["asset_id"]),
        "kind": asset_kind,
        "title": str(row["title"]),
        "rel": rel,
        "direction": direction,
        "hops": hops,
    }


def search_by_curve(
    store: Store,
    query_freqs_hz: Sequence[float],
    *,
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    kind: str = "similar",
    n_ports: int | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search stored waveforms by L2/RMSE similarity to a query curve.

    - ``kind="similar"`` returns the closest waveforms over their overlapping band.
    - ``kind="diagnose"`` additionally attaches ``related_hints`` found by walking
      ``asset_edges`` to nearby ``design_run``, ``design_note``, ``rule``, and
      ``em_project`` nodes.
    """
    if kind not in ("similar", "diagnose"):
        raise ValueError(f"unsupported search kind: {kind!r} (expected 'similar' or 'diagnose')")
    if limit <= 0:
        return []

    freqs_list = list(query_freqs_hz)
    if len(freqs_list) < 2:
        return []

    query_channels: dict[str, tuple[list[float], list[float]]] = {}
    for ch_name, raw_vals in (("s11_db", s11_db), ("s21_db", s21_db)):
        if raw_vals is None:
            continue
        cleaned = _clean_series(freqs_list, list(raw_vals))
        if cleaned is not None:
            xs_hz, ys = cleaned
            query_channels[ch_name] = ([x / 1e9 for x in xs_hz], ys)

    if not query_channels:
        return []

    q_min_ghz = min(xs[0] for xs, _ in query_channels.values())
    q_max_ghz = max(xs[-1] for xs, _ in query_channels.values())
    if q_max_ghz <= q_min_ghz:
        return []

    np = _get_numpy()
    rows = _query_candidates(store, q_min_ghz, q_max_ghz, n_ports)
    results: list[dict[str, Any]] = []

    for row in rows:
        cand_lo = float(row["f_min_ghz"])
        cand_hi = float(row["f_max_ghz"])
        if cand_hi <= cand_lo:
            continue

        eval_a: list[float] = []
        eval_b: list[float] = []
        compared: list[str] = []
        ov_lo_best: float | None = None
        ov_hi_best: float | None = None

        for ch_name, (q_xs, q_ys) in query_channels.items():
            blob = row[ch_name]
            if blob is None:
                continue
            cand_vals = decode_f32(blob)
            if not cand_vals or len(cand_vals) < 2:
                continue
            ov_lo = max(q_xs[0], cand_lo)
            ov_hi = min(q_xs[-1], cand_hi)
            if ov_hi <= ov_lo:
                continue
            n_eval = max(16, min(DEFAULT_BINS, max(int(row["n_bins"]), len(q_xs))))
            grid = _linspace(ov_lo, ov_hi, n_eval)
            cand_xs = _linspace(cand_lo, cand_hi, len(cand_vals))
            q_sample = _linear_resample(q_xs, q_ys, grid, np=np)
            c_sample = _linear_resample(cand_xs, cand_vals, grid, np=np)
            eval_a.extend(q_sample)
            eval_b.extend(c_sample)
            compared.append(ch_name)
            ov_lo_best = ov_lo if ov_lo_best is None else min(ov_lo_best, ov_lo)
            ov_hi_best = ov_hi if ov_hi_best is None else max(ov_hi_best, ov_hi)

        if not compared or ov_lo_best is None or ov_hi_best is None:
            continue

        rmse_db = _rmse(eval_a, eval_b, np=np)
        if not math.isfinite(rmse_db):
            continue
        score = 1.0 / (1.0 + rmse_db / _SIMILARITY_SCALE_DB)
        q_span = q_max_ghz - q_min_ghz
        overlap_ratio = min(1.0, (ov_hi_best - ov_lo_best) / q_span) if q_span > 0 else 0.0

        item: dict[str, Any] = {
            "asset_id": str(row["asset_id"]),
            "kind": str(row["kind"]),
            "n_ports": int(row["n_ports"]),
            "f_min_ghz": cand_lo,
            "f_max_ghz": cand_hi,
            "score": round(score, 6),
            "rmse_db": round(rmse_db, 4),
            "overlap_ghz": [round(ov_lo_best, 6), round(ov_hi_best, 6)],
            "overlap_ratio": round(overlap_ratio, 4),
            "channels_compared": compared,
            "meta": _load_meta(row["meta_json"]),
            "derived": True,
        }
        results.append(item)

    results.sort(key=lambda item: (-item["score"], item["rmse_db"], item["asset_id"]))
    top = results[: int(limit)]
    if kind == "diagnose":
        for item in top:
            item["related_hints"] = _related_hints(store, item["asset_id"])
    return top
