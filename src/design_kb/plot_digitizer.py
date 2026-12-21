"""Plot-to-curve digitizer for paper/datasheet SVG and raster S-parameter figures.

SVG digitization uses only the Python standard library (``xml.etree.ElementTree``
with explicit entity/DOCTYPE rejection against XXE). Raster image digitization
lazy-imports Pillow inside the function. Every returned curve is explicitly
flagged with ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import math
import re
import statistics
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .store import Store

_PATH_TOKEN_RE = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_TRANSLATE_RE = re.compile(
    r"translate\(\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"
    r"(?:[\s,]+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?))?\s*\)"
)
_SCALE_RE = re.compile(
    r"scale\(\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"
    r"(?:[\s,]+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?))?\s*\)"
)
_SUPPORTED_TRACE_COLORS = frozenset({"auto", "blue", "red", "green", "dark"})


def _validate_axes(
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    n_points: int,
) -> None:
    if not (math.isfinite(f_min_ghz) and math.isfinite(f_max_ghz)) or f_max_ghz <= f_min_ghz:
        raise ValueError(f"invalid frequency axis range: [{f_min_ghz}, {f_max_ghz}]")
    if not (math.isfinite(y_min_db) and math.isfinite(y_max_db)) or y_max_db <= y_min_db:
        raise ValueError(f"invalid dB axis range: [{y_min_db}, {y_max_db}]")
    if isinstance(n_points, bool) or not isinstance(n_points, int) or n_points < 2:
        raise ValueError(f"n_points must be >= 2, got {n_points!r}")


def _linspace(lo: float, hi: float, n: int) -> list[float]:
    if n <= 1:
        return [lo]
    step = (hi - lo) / (n - 1)
    vals = [lo + i * step for i in range(n - 1)]
    vals.append(hi)
    return vals


def _interp_uniform(
    xs: Sequence[float],
    ys: Sequence[float],
    target_xs: Sequence[float],
) -> list[float]:
    if not xs:
        return []
    n = len(xs)
    j = 0
    out: list[float] = []
    for tx in target_xs:
        if tx <= xs[0]:
            out.append(float(ys[0]))
            continue
        if tx >= xs[-1]:
            out.append(float(ys[-1]))
            continue
        while j < n - 2 and xs[j + 1] < tx:
            j += 1
        x0, x1 = xs[j], xs[j + 1]
        y0, y1 = ys[j], ys[j + 1]
        if x1 <= x0:
            out.append(float(y1))
        else:
            t = (tx - x0) / (x1 - x0)
            out.append(float(y0 + t * (y1 - y0)))
    return out


def _dedupe_sorted(points: Sequence[tuple[float, float]]) -> tuple[list[float], list[float]]:
    ordered = sorted(points, key=lambda p: p[0])
    xs: list[float] = []
    ys: list[float] = []
    i = 0
    total = len(ordered)
    while i < total:
        x = ordered[i][0]
        acc = ordered[i][1]
        cnt = 1
        i += 1
        while i < total and abs(ordered[i][0] - x) <= 1e-12:
            acc += ordered[i][1]
            cnt += 1
            i += 1
        xs.append(x)
        ys.append(acc / cnt)
    return xs, ys


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_float(raw: str | None) -> float | None:
    if not raw:
        return None
    m = _NUMBER_RE.search(raw)
    if not m:
        return None
    val = float(m.group(0))
    return val if math.isfinite(val) else None


def _parse_transform(attr: str | None) -> tuple[float, float, float, float]:
    """Return ``(sx, sy, tx, ty)`` from simple SVG ``translate``/``scale`` transforms."""
    sx = sy = 1.0
    tx = ty = 0.0
    if not attr:
        return sx, sy, tx, ty
    tm = _TRANSLATE_RE.search(attr)
    if tm:
        tx = float(tm.group(1))
        ty = float(tm.group(2)) if tm.group(2) is not None else 0.0
    sm = _SCALE_RE.search(attr)
    if sm:
        sx = float(sm.group(1))
        sy = float(sm.group(2)) if sm.group(2) is not None else sx
    return sx, sy, tx, ty


def _compose_transform(
    parent: tuple[float, float, float, float],
    child: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    psx, psy, ptx, pty = parent
    csx, csy, ctx, cty = child
    return psx * csx, psy * csy, ptx + psx * ctx, pty + psy * cty


def _apply_transform(
    pts: list[tuple[float, float]],
    xf: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    sx, sy, tx, ty = xf
    return [(x * sx + tx, y * sy + ty) for x, y in pts]


def _parse_points_attr(raw: str) -> list[tuple[float, float]]:
    nums = [float(v) for v in _NUMBER_RE.findall(raw)]
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]


def _parse_svg_path(d: str) -> list[list[tuple[float, float]]]:
    """Parse SVG ``<path d=...>`` supporting M/L/H/V (and curve endpoints) into subpaths."""
    tokens = _PATH_TOKEN_RE.findall(d)
    subpaths: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    x = y = start_x = start_y = 0.0
    cmd = ""
    i = 0

    def is_cmd(tok: str) -> bool:
        return len(tok) == 1 and tok.isalpha()

    def read_num() -> float:
        nonlocal i
        val = float(tokens[i])
        i += 1
        return val

    while i < len(tokens):
        if is_cmd(tokens[i]):
            cmd = tokens[i]
            i += 1
        elif not cmd:
            break

        if cmd in ("M", "m"):
            if i + 1 >= len(tokens) or is_cmd(tokens[i]) or is_cmd(tokens[i + 1]):
                break
            nx, ny = read_num(), read_num()
            if cmd == "m":
                nx += x
                ny += y
            if len(cur) >= 2:
                subpaths.append(cur)
            cur = [(nx, ny)]
            x, y = nx, ny
            start_x, start_y = nx, ny
            # Implicit subsequent coordinate pairs after M/m are L/l.
            cmd = "L" if cmd == "M" else "l"
        elif cmd in ("L", "l"):
            if i + 1 >= len(tokens) or is_cmd(tokens[i]) or is_cmd(tokens[i + 1]):
                break
            nx, ny = read_num(), read_num()
            if cmd == "l":
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
        elif cmd in ("H", "h"):
            if i >= len(tokens) or is_cmd(tokens[i]):
                break
            nx = read_num()
            if cmd == "h":
                nx += x
            cur.append((nx, y))
            x = nx
        elif cmd in ("V", "v"):
            if i >= len(tokens) or is_cmd(tokens[i]):
                break
            ny = read_num()
            if cmd == "v":
                ny += y
            cur.append((x, ny))
            y = ny
        elif cmd in ("C", "c"):
            if i + 5 >= len(tokens):
                break
            _c1x, _c1y, _c2x, _c2y, nx, ny = (read_num() for _ in range(6))
            if cmd == "c":
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
        elif cmd in ("S", "s", "Q", "q"):
            if i + 3 >= len(tokens):
                break
            _cx, _cy, nx, ny = (read_num() for _ in range(4))
            if cmd in ("s", "q"):
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
        elif cmd in ("T", "t"):
            if i + 1 >= len(tokens):
                break
            nx, ny = read_num(), read_num()
            if cmd == "t":
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
        elif cmd in ("A", "a"):
            if i + 6 >= len(tokens):
                break
            _rx, _ry, _rot, _laf, _sf, nx, ny = (read_num() for _ in range(7))
            if cmd == "a":
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
        elif cmd in ("Z", "z"):
            if cur:
                cur.append((start_x, start_y))
                x, y = start_x, start_y
                subpaths.append(cur)
                cur = []
            cmd = ""
        else:
            break

    if len(cur) >= 2:
        subpaths.append(cur)
    return subpaths


def _polyline_length(pts: Sequence[tuple[float, float]]) -> float:
    return sum(
        math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        for i in range(len(pts) - 1)
    )


def _is_frame_polygon(pts: Sequence[tuple[float, float]], box: tuple[float, float, float, float]) -> bool:
    if len(pts) not in (4, 5):
        return False
    xs = {round(p[0], 1) for p in pts}
    ys = {round(p[1], 1) for p in pts}
    if len(xs) == 2 and len(ys) == 2:
        bx0, by0, bx1, by1 = box
        if abs(min(xs) - bx0) <= 2.0 and abs(max(xs) - bx1) <= 2.0:
            if abs(min(ys) - by0) <= 2.0 and abs(max(ys) - by1) <= 2.0:
                return True
    return False


def _detect_svg_plot_box(root: ET.Element) -> tuple[float, float, float, float] | None:
    vb_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    canvas: tuple[float, float, float, float] | None = None
    if vb_raw:
        nums = [float(v) for v in _NUMBER_RE.findall(vb_raw)]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            canvas = (nums[0], nums[1], nums[0] + nums[2], nums[1] + nums[3])
    if canvas is None:
        w = _parse_float(root.attrib.get("width"))
        h = _parse_float(root.attrib.get("height"))
        if w and h and w > 0 and h > 0:
            canvas = (0.0, 0.0, w, h)

    canvas_area = (canvas[2] - canvas[0]) * (canvas[3] - canvas[1]) if canvas else 0.0
    stroked_rects: list[tuple[float, tuple[float, float, float, float]]] = []
    inner_rects: list[tuple[float, tuple[float, float, float, float]]] = []

    def walk(elem: ET.Element, xf: tuple[float, float, float, float]) -> None:
        cur_xf = _compose_transform(xf, _parse_transform(elem.attrib.get("transform")))
        if _local_tag(elem.tag) == "rect":
            rx = _parse_float(elem.attrib.get("x")) or 0.0
            ry = _parse_float(elem.attrib.get("y")) or 0.0
            rw = _parse_float(elem.attrib.get("width"))
            rh = _parse_float(elem.attrib.get("height"))
            if rw and rh and rw > 0 and rh > 0:
                p0, p1 = _apply_transform([(rx, ry), (rx + rw, ry + rh)], cur_xf)
                box = (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))
                area = (box[2] - box[0]) * (box[3] - box[1])
                stroke = (elem.attrib.get("stroke") or "").strip().lower()
                style = (elem.attrib.get("style") or "").lower()
                has_stroke = (stroke not in ("", "none")) or ("stroke:" in style and "stroke:none" not in style)
                if canvas_area <= 0 or area >= 0.15 * canvas_area:
                    if has_stroke:
                        stroked_rects.append((area, box))
                    if canvas_area <= 0 or area <= 0.95 * canvas_area:
                        inner_rects.append((area, box))
        for child in elem:
            walk(child, cur_xf)

    walk(root, (1.0, 1.0, 0.0, 0.0))

    if inner_rects:
        inner_rects.sort(key=lambda item: item[0], reverse=True)
        # Prefer a stroked inner plot frame over an unstroked background rect.
        stroked_inner = [item for item in stroked_rects if canvas_area <= 0 or item[0] <= 0.95 * canvas_area]
        if stroked_inner:
            stroked_inner.sort(key=lambda item: item[0], reverse=True)
            return stroked_inner[0][1]
        return inner_rects[0][1]
    if stroked_rects:
        stroked_rects.sort(key=lambda item: item[0], reverse=True)
        return stroked_rects[0][1]
    return canvas


def digitize_svg_plot(
    svg_path_or_text: str | Path,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    param: str = "S11",
    n_points: int = 101,
) -> dict[str, Any]:
    """Digitize the dominant S-parameter curve from a vector SVG plot."""
    _validate_axes(f_min_ghz, f_max_ghz, y_min_db, y_max_db, n_points)
    if isinstance(svg_path_or_text, Path):
        svg_text = svg_path_or_text.read_text(encoding="utf-8")
    else:
        raw_str = str(svg_path_or_text)
        stripped = raw_str.lstrip()
        if stripped.startswith("<") or "<svg" in raw_str.lower():
            svg_text = raw_str
        else:
            svg_text = Path(raw_str).read_text(encoding="utf-8")

    # Reject DTD/entity declarations before XML parsing to prevent XXE / expansion attacks.
    upper_svg = svg_text.upper()
    if "<!ENTITY" in upper_svg or "<!DOCTYPE" in upper_svg:
        raise ValueError("SVG rejected: DTD/ENTITY declarations are not allowed")

    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid SVG XML: {exc}") from exc

    candidates: list[list[tuple[float, float]]] = []

    def walk(elem: ET.Element, xf: tuple[float, float, float, float]) -> None:
        cur_xf = _compose_transform(xf, _parse_transform(elem.attrib.get("transform")))
        tag = _local_tag(elem.tag)
        if tag in ("polyline", "polygon"):
            pts_raw = elem.attrib.get("points") or ""
            pts = _parse_points_attr(pts_raw)
            if len(pts) >= 2:
                candidates.append(_apply_transform(pts, cur_xf))
        elif tag == "path":
            d_raw = elem.attrib.get("d") or ""
            for sub in _parse_svg_path(d_raw):
                if len(sub) >= 2:
                    candidates.append(_apply_transform(sub, cur_xf))
        for child in elem:
            walk(child, cur_xf)

    walk(root, (1.0, 1.0, 0.0, 0.0))

    if not candidates:
        raise ValueError("no vector curve elements (<polyline>/<polygon>/<path>) found in SVG")

    plot_box = _detect_svg_plot_box(root)
    if plot_box is None:
        all_pts = [p for c in candidates for p in c]
        plot_box = (
            min(p[0] for p in all_pts),
            min(p[1] for p in all_pts),
            max(p[0] for p in all_pts),
            max(p[1] for p in all_pts),
        )

    px0, py0, px1, py1 = plot_box
    pw = px1 - px0
    ph = py1 - py0
    if pw <= 0 or ph <= 0:
        raise ValueError(f"degenerate SVG plot bounds: {plot_box}")

    tol_x = 0.02 * pw
    tol_y = 0.02 * ph

    scored: list[tuple[float, int, list[tuple[float, float]]]] = []
    for curve in candidates:
        if _is_frame_polygon(curve, plot_box):
            continue
        inside = [
            (x, y)
            for x, y in curve
            if (px0 - tol_x <= x <= px1 + tol_x) and (py0 - tol_y <= y <= py1 + tol_y)
        ]
        if len(inside) < 2:
            continue
        # Skip pure 2-point straight axis/grid lines unless they are diagonal.
        if len(inside) == 2 and (
            abs(inside[0][0] - inside[1][0]) < 1e-6 or abs(inside[0][1] - inside[1][1]) < 1e-6
        ):
            continue
        # Prefer curves with >= 3 points over 2-point diagonals, then longest arc length.
        multi_bonus = 1e9 if len(inside) >= 3 else 0.0
        scored.append((multi_bonus + _polyline_length(inside), len(inside), inside))

    if not scored:
        raise ValueError("no usable curve found inside SVG plot bounds")

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best_curve = scored[0][2]

    mapped: list[tuple[float, float]] = []
    for x, y in best_curve:
        freq = f_min_ghz + ((x - px0) / pw) * (f_max_ghz - f_min_ghz)
        val_db = y_max_db - ((y - py0) / ph) * (y_max_db - y_min_db)
        if math.isfinite(freq) and math.isfinite(val_db):
            mapped.append((freq, val_db))

    xs, ys = _dedupe_sorted(mapped)
    if len(xs) < 2:
        raise ValueError("digitized SVG curve contains fewer than 2 distinct frequency samples")

    grid_f = _linspace(float(f_min_ghz), float(f_max_ghz), n_points)
    grid_db = _interp_uniform(xs, ys, grid_f)
    return {
        "param": str(param),
        "freqs_ghz": [round(f, 6) for f in grid_f],
        "values_db": [round(v, 4) for v in grid_db],
        "n_points": len(grid_f),
        "f_min_ghz": float(f_min_ghz),
        "f_max_ghz": float(f_max_ghz),
        "y_min_db": float(y_min_db),
        "y_max_db": float(y_max_db),
        "plot_box_px": [round(px0, 2), round(py0, 2), round(px1, 2), round(py1, 2)],
        "raw_points": len(best_curve),
        "source": "svg_digitized",
        "derived": True,
        "not_a_solver_result": True,
        "uncertainty_note": (
            "Curve values are linearly digitized from vector SVG coordinates and "
            "depend on caller-supplied axis limits; not a solver result."
        ),
    }


def _detect_raster_plot_box(
    pixels: Sequence[tuple[int, int, int]],
    w: int,
    h: int,
) -> tuple[int, int, int, int]:
    """Detect a rectangular dark/gray plot border, or fall back to safe inset margins."""
    def is_dark(r: int, g: int, b: int) -> bool:
        return r < 110 and g < 110 and b < 110

    row_counts = [0] * h
    col_counts = [0] * w
    for y in range(h):
        off = y * w
        for x in range(w):
            r, g, b = pixels[off + x]
            if is_dark(r, g, b):
                row_counts[y] += 1
                col_counts[x] += 1

    h_lines = [y for y, c in enumerate(row_counts) if c >= int(0.45 * w)]
    v_lines = [x for x, c in enumerate(col_counts) if c >= int(0.45 * h)]

    if len(h_lines) >= 2 and len(v_lines) >= 2:
        y0, y1 = h_lines[0], h_lines[-1]
        x0, x1 = v_lines[0], v_lines[-1]
        if (x1 - x0) >= int(0.30 * w) and (y1 - y0) >= int(0.30 * h):
            # Inset past border stroke pixels.
            return min(x0 + 2, x1 - 1), min(y0 + 2, y1 - 1), max(x1 - 2, x0 + 1), max(y1 - 2, y0 + 1)

    return int(round(0.10 * w)), int(round(0.08 * h)), int(round(0.95 * w)), int(round(0.88 * h))


def _matches_trace_color(r: int, g: int, b: int, color: str) -> bool:
    if color == "blue":
        return b > 100 and (b - r) > 35 and (b - g) > 20
    if color == "red":
        return r > 100 and (r - b) > 35 and (r - g) > 25
    if color == "green":
        return g > 90 and (g - r) > 25 and (g - b) > 20
    if color == "dark":
        return r < 90 and g < 90 and b < 90
    return False


def digitize_image_plot(
    img_path: str | Path,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    param: str = "S11",
    trace_color: str = "auto",
    n_points: int = 101,
) -> dict[str, Any]:
    """Digitize an S-parameter trace from a raster plot image using lazy Pillow."""
    _validate_axes(f_min_ghz, f_max_ghz, y_min_db, y_max_db, n_points)
    color_mode = trace_color.strip().lower()
    if color_mode not in _SUPPORTED_TRACE_COLORS:
        raise ValueError(
            f"unsupported trace_color {trace_color!r} (expected one of {sorted(_SUPPORTED_TRACE_COLORS)})"
        )
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Pillow is required for raster image plot digitization") from exc

    path = Path(img_path)
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        raw_iter = rgb.get_flattened_data() if hasattr(rgb, "get_flattened_data") else rgb.getdata()
        pixels = list(raw_iter)

    if w < 10 or h < 10:
        raise ValueError(f"image too small to digitize: {w}x{h}")

    x0, y0, x1, y1 = _detect_raster_plot_box(pixels, w, h)
    pw = x1 - x0
    ph = y1 - y0
    if pw < 2 or ph < 2:
        raise ValueError(f"degenerate detected plot box: {(x0, y0, x1, y1)}")

    if color_mode == "auto":
        counts: dict[str, int] = {"blue": 0, "red": 0, "green": 0}
        for y in range(y0, y1 + 1):
            off = y * w
            for x in range(x0, x1 + 1):
                r, g, b = pixels[off + x]
                for cname in ("blue", "red", "green"):
                    if _matches_trace_color(r, g, b, cname):
                        counts[cname] += 1
        best_c = max(counts, key=lambda k: counts[k])
        chosen_color = best_c if counts[best_c] >= max(5, int(0.25 * pw)) else "dark"
    else:
        chosen_color = color_mode

    col_xs: list[float] = []
    col_ys: list[float] = []
    for x in range(x0, x1 + 1):
        hits_y: list[int] = []
        for y in range(y0, y1 + 1):
            r, g, b = pixels[y * w + x]
            if _matches_trace_color(r, g, b, chosen_color):
                hits_y.append(y)
        if hits_y:
            col_xs.append(float(x))
            col_ys.append(float(statistics.median(hits_y)))

    if len(col_xs) < 2:
        raise ValueError(
            f"could not detect sufficient {chosen_color!r} trace pixels inside plot box {(x0, y0, x1, y1)}"
        )

    mapped_f = [f_min_ghz + ((x - x0) / pw) * (f_max_ghz - f_min_ghz) for x in col_xs]
    mapped_db = [y_max_db - ((y - y0) / ph) * (y_max_db - y_min_db) for y in col_ys]
    grid_f = _linspace(float(f_min_ghz), float(f_max_ghz), n_points)
    grid_db = _interp_uniform(mapped_f, mapped_db, grid_f)

    return {
        "param": str(param),
        "freqs_ghz": [round(f, 6) for f in grid_f],
        "values_db": [round(v, 4) for v in grid_db],
        "n_points": len(grid_f),
        "f_min_ghz": float(f_min_ghz),
        "f_max_ghz": float(f_max_ghz),
        "y_min_db": float(y_min_db),
        "y_max_db": float(y_max_db),
        "plot_box_px": [x0, y0, x1, y1],
        "trace_color_used": chosen_color,
        "columns_matched": len(col_xs),
        "source": "image_digitized",
        "derived": True,
        "not_a_solver_result": True,
        "uncertainty_note": (
            "Curve values are derived from raster pixel medians with linear gap "
            "interpolation and caller-supplied axis bounds; not a solver result."
        ),
    }


def search_by_digitized_plot(
    store: Store,
    digitized: Mapping[str, Any],
    *,
    limit: int = 10,
    n_ports: int | None = None,
    kind: str = "similar",
) -> dict[str, Any]:
    """Search stored waveform signatures using a digitized SVG/image plot curve."""
    from .service import waveform_search

    freqs_ghz = digitized.get("freqs_ghz") or []
    values_db = digitized.get("values_db") or []
    if len(freqs_ghz) < 2 or len(freqs_ghz) != len(values_db):
        raise ValueError("digitized plot must have matching freqs_ghz and values_db with >= 2 points")

    query_freqs_hz = [float(f) * 1e9 for f in freqs_ghz]
    param = str(digitized.get("param") or "S11").strip().upper()
    s11_db: list[float] | None = None
    s21_db: list[float] | None = None
    if param in ("S21", "S12"):
        s21_db = [float(v) for v in values_db]
    else:
        s11_db = [float(v) for v in values_db]

    res = waveform_search(
        store,
        query_freqs_hz=query_freqs_hz,
        s11_db=s11_db,
        s21_db=s21_db,
        kind=kind,
        n_ports=n_ports,
        limit=limit,
    )
    res["param"] = param
    res["source"] = digitized.get("source", "digitized_plot")
    res["derived"] = True
    res["not_a_solver_result"] = True
    return res
