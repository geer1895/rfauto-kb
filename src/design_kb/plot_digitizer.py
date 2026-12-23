"""Plot-to-curve digitizer for paper/datasheet SVG and raster S-parameter figures.

SVG digitization uses only the Python standard library (``xml.etree.ElementTree``
with explicit entity/DOCTYPE rejection against XXE) with subdivided cubic and
quadratic Bézier sampling. Raster image digitization lazy-imports Pillow inside
the function, uses ``colorsys.rgb_to_hsv`` color likelihoods, suppresses
low-saturation horizontal/vertical gridlines via run-length filtering, detects
rectangular interior axis frames, and extracts curves globally with a Viterbi
dynamic-programming tracer. Every returned curve and exported Touchstone file is
explicitly flagged with ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import colorsys
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .contract_bridge import audit_touchstone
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
_CHROMATIC_COLORS: tuple[str, ...] = ("blue", "red", "green", "orange", "purple", "cyan")
_SUPPORTED_TRACE_COLORS = frozenset({"auto", *_CHROMATIC_COLORS, "dark"})
_BEZIER_STEPS = 8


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


def _sample_cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = _BEZIER_STEPS,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for k in range(1, steps + 1):
        t = k / steps
        mt = 1.0 - t
        bx = (mt**3) * p0[0] + 3.0 * (mt**2) * t * p1[0] + 3.0 * mt * (t**2) * p2[0] + (t**3) * p3[0]
        by = (mt**3) * p0[1] + 3.0 * (mt**2) * t * p1[1] + 3.0 * mt * (t**2) * p2[1] + (t**3) * p3[1]
        pts.append((bx, by))
    return pts


def _sample_quad_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    steps: int = _BEZIER_STEPS,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for k in range(1, steps + 1):
        t = k / steps
        mt = 1.0 - t
        bx = (mt**2) * p0[0] + 2.0 * mt * t * p1[0] + (t**2) * p2[0]
        by = (mt**2) * p0[1] + 2.0 * mt * t * p1[1] + (t**2) * p2[1]
        pts.append((bx, by))
    return pts


def _parse_svg_path(d: str) -> list[list[tuple[float, float]]]:
    """Parse SVG ``<path d=...>`` supporting M/L/H/V and subdivided C/S/Q/T Béziers."""
    tokens = _PATH_TOKEN_RE.findall(d)
    subpaths: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    x = y = start_x = start_y = 0.0
    prev_cmd = ""
    prev_c2: tuple[float, float] = (0.0, 0.0)
    prev_qc: tuple[float, float] = (0.0, 0.0)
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
            prev_cmd = cmd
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
            prev_cmd = cmd
        elif cmd in ("H", "h"):
            if i >= len(tokens) or is_cmd(tokens[i]):
                break
            nx = read_num()
            if cmd == "h":
                nx += x
            cur.append((nx, y))
            x = nx
            prev_cmd = cmd
        elif cmd in ("V", "v"):
            if i >= len(tokens) or is_cmd(tokens[i]):
                break
            ny = read_num()
            if cmd == "v":
                ny += y
            cur.append((x, ny))
            y = ny
            prev_cmd = cmd
        elif cmd in ("C", "c"):
            if i + 5 >= len(tokens):
                break
            c1x, c1y, c2x, c2y, nx, ny = (read_num() for _ in range(6))
            if cmd == "c":
                c1x += x
                c1y += y
                c2x += x
                c2y += y
                nx += x
                ny += y
            cur.extend(_sample_cubic_bezier((x, y), (c1x, c1y), (c2x, c2y), (nx, ny)))
            prev_c2 = (c2x, c2y)
            x, y = nx, ny
            prev_cmd = cmd
        elif cmd in ("S", "s"):
            if i + 3 >= len(tokens):
                break
            c2x, c2y, nx, ny = (read_num() for _ in range(4))
            if cmd == "s":
                c2x += x
                c2y += y
                nx += x
                ny += y
            if prev_cmd in ("C", "c", "S", "s"):
                c1x = 2.0 * x - prev_c2[0]
                c1y = 2.0 * y - prev_c2[1]
            else:
                c1x, c1y = x, y
            cur.extend(_sample_cubic_bezier((x, y), (c1x, c1y), (c2x, c2y), (nx, ny)))
            prev_c2 = (c2x, c2y)
            x, y = nx, ny
            prev_cmd = cmd
        elif cmd in ("Q", "q"):
            if i + 3 >= len(tokens):
                break
            cx, cy, nx, ny = (read_num() for _ in range(4))
            if cmd == "q":
                cx += x
                cy += y
                nx += x
                ny += y
            cur.extend(_sample_quad_bezier((x, y), (cx, cy), (nx, ny)))
            prev_qc = (cx, cy)
            x, y = nx, ny
            prev_cmd = cmd
        elif cmd in ("T", "t"):
            if i + 1 >= len(tokens):
                break
            nx, ny = read_num(), read_num()
            if cmd == "t":
                nx += x
                ny += y
            if prev_cmd in ("Q", "q", "T", "t"):
                cx = 2.0 * x - prev_qc[0]
                cy = 2.0 * y - prev_qc[1]
            else:
                cx, cy = x, y
            cur.extend(_sample_quad_bezier((x, y), (cx, cy), (nx, ny)))
            prev_qc = (cx, cy)
            x, y = nx, ny
            prev_cmd = cmd
        elif cmd in ("A", "a"):
            if i + 6 >= len(tokens):
                break
            _rx, _ry, _rot, _laf, _sf, nx, ny = (read_num() for _ in range(7))
            if cmd == "a":
                nx += x
                ny += y
            cur.append((nx, ny))
            x, y = nx, ny
            prev_cmd = cmd
        elif cmd in ("Z", "z"):
            if cur:
                cur.append((start_x, start_y))
                x, y = start_x, start_y
                subpaths.append(cur)
                cur = []
            prev_cmd = cmd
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
        if len(inside) == 2 and (
            abs(inside[0][0] - inside[1][0]) < 1e-6 or abs(inside[0][1] - inside[1][1]) < 1e-6
        ):
            continue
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
    span_lo = max(float(f_min_ghz), xs[0])
    span_hi = min(float(f_max_ghz), xs[-1])
    coverage_frac = round(
        min(1.0, max(0.0, (span_hi - span_lo) / (float(f_max_ghz) - float(f_min_ghz)))),
        4,
    )
    confidence = {
        "coverage_frac": coverage_frac,
        "gap_bridged_cols": 0,
        "gridline_suppression_ratio": 0.0,
        "rms_smoothness_db": _compute_rms_smoothness_db(grid_db),
    }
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
        "confidence": confidence,
        "source": "svg_digitized",
        "derived": True,
        "not_a_solver_result": True,
        "uncertainty_note": (
            "Curve values are linearly digitized from vector SVG coordinates "
            "(with subdivided Bézier sampling) and depend on caller-supplied axis "
            "limits; not a solver result."
        ),
    }


def _rgb_to_hsv_grid(
    pixels: Sequence[tuple[int, int, int]],
) -> list[tuple[float, float, float]]:
    return [colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0) for r, g, b in pixels]


def _hsv_likelihood(h: float, s: float, v: float, color: str) -> float:
    """Return a color likelihood in ``[0.0, 1.0]`` for a pixel in HSV space."""
    if color == "dark":
        if v >= 0.42 or s >= 0.30:
            return 0.0
        v_score = max(0.0, min(1.0, (0.42 - v) / 0.42))
        s_score = max(0.0, min(1.0, (0.30 - s) / 0.30))
        return round(0.65 * v_score + 0.35 * s_score, 4)

    if s < 0.24 or v < 0.20:
        return 0.0

    # Circular hue distance in [0, 0.5]
    def hue_score(center: float, half_width: float) -> float:
        d = abs(h - center)
        if d > 0.5:
            d = 1.0 - d
        if d > half_width:
            return 0.0
        return 1.0 - 0.5 * (d / half_width)

    hs = 0.0
    if color == "red":
        hs = hue_score(0.0, 0.06)
    elif color == "orange":
        hs = hue_score(0.09, 0.045)
    elif color == "green":
        hs = hue_score(0.33, 0.11)
    elif color == "cyan":
        hs = hue_score(0.50, 0.065)
    elif color == "blue":
        hs = hue_score(0.635, 0.085)
    elif color == "purple":
        hs = hue_score(0.81, 0.095)
    if hs <= 0.0:
        return 0.0
    return max(0.0, min(1.0, hs * (0.45 + 0.55 * s) * (0.40 + 0.60 * v)))


def _cluster_indices(indices: Sequence[int]) -> list[int]:
    """Collapse contiguous line indices into their representative center index."""
    if not indices:
        return []
    clusters: list[int] = []
    start = prev = indices[0]
    for idx in indices[1:]:
        if idx <= prev + 1:
            prev = idx
        else:
            clusters.append((start + prev) // 2)
            start = prev = idx
    clusters.append((start + prev) // 2)
    return clusters


def _detect_raster_plot_box(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    h: int,
) -> tuple[int, int, int, int]:
    """Detect the largest valid interior rectangular low-saturation axis frame."""
    def is_frame_px(idx: int) -> bool:
        _hh, ss, vv = hsv_pixels[idx]
        return ss < 0.25 and vv < 0.55

    row_counts = [0] * h
    col_counts = [0] * w
    for y in range(h):
        off = y * w
        for x in range(w):
            if is_frame_px(off + x):
                row_counts[y] += 1
                col_counts[x] += 1

    h_cands = _cluster_indices([y for y, c in enumerate(row_counts) if c >= int(0.35 * w)])
    v_cands = _cluster_indices([x for x, c in enumerate(col_counts) if c >= int(0.35 * h)])

    # Check candidate rectangular frames formed by horizontal and vertical pairs.
    best_frame: tuple[float, int, int, int, int] | None = None
    min_w = max(8, int(0.28 * w))
    min_h = max(8, int(0.28 * h))

    # Cap combinations to stay fast on busy images.
    h_use = h_cands[:12] if len(h_cands) > 12 else h_cands
    v_use = v_cands[:12] if len(v_cands) > 12 else v_cands

    for iy0 in range(len(h_use)):
        y0 = h_use[iy0]
        for iy1 in range(iy0 + 1, len(h_use)):
            y1 = h_use[iy1]
            bh = y1 - y0
            if bh < min_h:
                continue
            for ix0 in range(len(v_use)):
                x0 = v_use[ix0]
                for ix1 in range(ix0 + 1, len(v_use)):
                    x1 = v_use[ix1]
                    bw = x1 - x0
                    if bw < min_w:
                        continue
                    # Verify segment coverage along all 4 edges (allow 1px tolerance).
                    top = sum(
                        1
                        for x in range(x0, x1 + 1)
                        if is_frame_px(y0 * w + x)
                        or (y0 + 1 < h and is_frame_px((y0 + 1) * w + x))
                        or (y0 - 1 >= 0 and is_frame_px((y0 - 1) * w + x))
                    ) / (bw + 1)
                    bot = sum(
                        1
                        for x in range(x0, x1 + 1)
                        if is_frame_px(y1 * w + x)
                        or (y1 + 1 < h and is_frame_px((y1 + 1) * w + x))
                        or (y1 - 1 >= 0 and is_frame_px((y1 - 1) * w + x))
                    ) / (bw + 1)
                    left = sum(
                        1
                        for y in range(y0, y1 + 1)
                        if is_frame_px(y * w + x0)
                        or (x0 + 1 < w and is_frame_px(y * w + x0 + 1))
                        or (x0 - 1 >= 0 and is_frame_px(y * w + x0 - 1))
                    ) / (bh + 1)
                    right = sum(
                        1
                        for y in range(y0, y1 + 1)
                        if is_frame_px(y * w + x1)
                        or (x1 + 1 < w and is_frame_px(y * w + x1 + 1))
                        or (x1 - 1 >= 0 and is_frame_px(y * w + x1 - 1))
                    ) / (bh + 1)
                    if min(top, bot, left, right) < 0.72:
                        continue
                    area = float(bw * bh)
                    avg_cov = 0.25 * (top + bot + left + right)
                    # Slightly prefer interior frames over full-canvas 1px borders.
                    is_canvas_border = (x0 <= 1 and y0 <= 1 and x1 >= w - 2 and y1 >= h - 2)
                    score = area * avg_cov * (0.5 if is_canvas_border else 1.0)
                    if best_frame is None or score > best_frame[0]:
                        best_frame = (score, x0, y0, x1, y1)

    if best_frame is not None:
        _sc, x0, y0, x1, y1 = best_frame
        return min(x0 + 2, x1 - 1), min(y0 + 2, y1 - 1), max(x1 - 2, x0 + 1), max(y1 - 2, y0 + 1)

    return int(round(0.10 * w)), int(round(0.08 * h)), int(round(0.95 * w)), int(round(0.88 * h))


def _build_gridline_mask(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    h: int,
    box: tuple[int, int, int, int],
) -> set[tuple[int, int]]:
    """Detect low-saturation horizontal and vertical gridlines inside ``box``."""
    x0, y0, x1, y1 = box
    pw = x1 - x0 + 1
    ph = y1 - y0 + 1
    grid_px: set[tuple[int, int]] = set()
    min_h_run = max(12, int(0.35 * pw))
    min_v_run = max(12, int(0.35 * ph))

    def is_low_sat_ink(x: int, y: int) -> bool:
        _hh, ss, vv = hsv_pixels[y * w + x]
        return ss < 0.22 and vv < 0.90

    # Horizontal runs.
    for y in range(y0, y1 + 1):
        run: list[int] = []
        for x in range(x0, x1 + 1):
            if is_low_sat_ink(x, y):
                run.append(x)
            else:
                if len(run) >= min_h_run:
                    for rx in run:
                        grid_px.add((rx, y))
                run = []
        if len(run) >= min_h_run:
            for rx in run:
                grid_px.add((rx, y))

    # Vertical runs.
    for x in range(x0, x1 + 1):
        run_y: list[int] = []
        for y in range(y0, y1 + 1):
            if is_low_sat_ink(x, y):
                run_y.append(y)
            else:
                if len(run_y) >= min_v_run:
                    for ry in run_y:
                        grid_px.add((x, ry))
                run_y = []
        if len(run_y) >= min_v_run:
            for ry in run_y:
                grid_px.add((x, ry))

    return grid_px


def _compute_rms_smoothness_db(values_db: Sequence[float]) -> float:
    """Return RMS second-difference (dB) along a curve (raw diagnostic; lower = smoother)."""
    n = len(values_db)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(1, n - 1):
        d2 = float(values_db[i + 1]) - 2.0 * float(values_db[i]) + float(values_db[i - 1])
        acc += d2 * d2
    return round(math.sqrt(acc / (n - 2)), 4)


def _gridline_suppression_ratio(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    box: tuple[int, int, int, int],
    grid_mask: set[tuple[int, int]],
) -> float:
    """Return fraction of raw low-saturation candidate pixels suppressed as gridlines."""
    x0, y0, x1, y1 = box
    raw_low_sat = 0
    for y in range(y0, y1 + 1):
        off = y * w
        for x in range(x0, x1 + 1):
            _hh, ss, vv = hsv_pixels[off + x]
            if ss < 0.22 and vv < 0.90:
                raw_low_sat += 1
    if raw_low_sat == 0:
        return 0.0
    return round(min(1.0, max(0.0, len(grid_mask) / raw_low_sat)), 4)


def _column_candidates(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    box: tuple[int, int, int, int],
    grid_mask: set[tuple[int, int]],
    peeled_mask: set[tuple[int, int]],
    color: str,
    *,
    min_likelihood: float = 0.28,
) -> list[tuple[int, list[tuple[float, float]]]]:
    """Return per-column ``(x, [(centroid_y, data_cost), ...])`` for columns with hits."""
    x0, y0, x1, y1 = box
    active: list[tuple[int, list[tuple[float, float]]]] = []
    for x in range(x0, x1 + 1):
        scored_rows: list[tuple[int, float]] = []
        for y in range(y0, y1 + 1):
            if (x, y) in peeled_mask:
                continue
            hh, ss, vv = hsv_pixels[y * w + x]
            # Suppress low-saturation gridline pixels so grids never bias curves.
            if (x, y) in grid_mask and (color == "dark" or ss < 0.24):
                continue
            lik = _hsv_likelihood(hh, ss, vv, color)
            if lik >= min_likelihood:
                scored_rows.append((y, lik))
        if not scored_rows:
            continue
        # Group vertically contiguous runs into weighted sub-pixel centroids.
        groups: list[list[tuple[int, float]]] = [[scored_rows[0]]]
        for item in scored_rows[1:]:
            if item[0] <= groups[-1][-1][0] + 2:
                groups[-1].append(item)
            else:
                groups.append([item])
        cands: list[tuple[float, float]] = []
        for grp in groups:
            # Extremely tall vertical blobs (e.g. legend box border / text stroke block) are penalized.
            w_sum = sum(lik for _y, lik in grp)
            cy = sum(y * lik for y, lik in grp) / w_sum
            peak_lik = max(lik for _y, lik in grp)
            data_cost = max(0.0, 1.0 - peak_lik)
            if len(grp) > 14:
                data_cost += 0.6
            cands.append((cy, data_cost))
        if len(cands) > 12:
            cands.sort(key=lambda item: item[1])
            cands = cands[:12]
        active.append((x, cands))
    return active


def _viterbi_trace(
    active_cols: Sequence[tuple[int, Sequence[tuple[float, float]]]],
    *,
    lambda1: float = 0.08,
    lambda2: float = 0.65,
    delta: float = 10.0,
    skip_cost: float = 1.15,
    max_lookback: int = 35,
) -> list[tuple[float, float]]:
    """Trace the globally minimum-cost curve across ``active_cols`` via Viterbi DP.

    Transition penalty between states ``(x_j, y_p)`` and ``(x_i, y_k)`` is:
    ``skip_cost * (i - j - 1) + lambda1 * |dy| + lambda2 * max(0, |dy| - scaled_delta)``.
    Allowing lookback skips lets the global optimum bridge dashed/dotted gaps
    and completely ignore short stray legend swatches or text blobs above/below
    the true curve.
    """
    n = len(active_cols)
    if n == 0:
        return []
    if n == 1:
        x, cands = active_cols[0]
        best_y = min(cands, key=lambda c: c[1])[0]
        return [(float(x), float(best_y))]

    def trans_cost(y_prev: float, y_cur: float, dx: int) -> float:
        dy = abs(y_cur - y_prev)
        scaled_delta = delta * max(1.0, min(dx, 20) * 0.6)
        return lambda1 * dy + lambda2 * max(0.0, dy - scaled_delta)

    # dp_costs[i][k]: min cost ending at column i, candidate k (starting at any earlier col).
    # dp_prev[i][k]: (prev_col j, prev_cand p) or None if starting here.
    dp_costs: list[list[float]] = []
    dp_prev: list[list[tuple[int, int] | None]] = []

    for i in range(n):
        x_cur, cur_cands = active_cols[i]
        cur_row: list[float] = []
        cur_back: list[tuple[int, int] | None] = []
        j_start = max(0, i - max_lookback)
        for cy, data_cost in cur_cands:
            # Option 1: start the trajectory at column i (paying skip_cost for all prior cols).
            best_c = skip_cost * i + data_cost
            best_ptr: tuple[int, int] | None = None
            # Option 2: transition from any earlier column j in [j_start, i-1].
            for j in range(i - 1, j_start - 1, -1):
                x_prev, prev_cands = active_cols[j]
                dx = max(1, x_cur - x_prev)
                skipped = skip_cost * (i - j - 1)
                prev_row = dp_costs[j]
                for k, (py, _pdata) in enumerate(prev_cands):
                    c = prev_row[k] + skipped + trans_cost(py, cy, dx) + data_cost
                    if c < best_c:
                        best_c = c
                        best_ptr = (j, k)
            cur_row.append(best_c)
            cur_back.append(best_ptr)
        dp_costs.append(cur_row)
        dp_prev.append(cur_back)

    # Choose best terminal state including trailing skip penalties.
    best_total = math.inf
    end_state: tuple[int, int] = (n - 1, 0)
    i_start = max(0, n - max_lookback)
    for i in range(n - 1, i_start - 1, -1):
        trail = skip_cost * (n - 1 - i)
        for k, val in enumerate(dp_costs[i]):
            total = val + trail
            if total < best_total:
                best_total = total
                end_state = (i, k)

    # Backtrack winning sequence.
    path: list[tuple[float, float]] = []
    cur: tuple[int, int] | None = end_state
    while cur is not None:
        ci, ck = cur
        x_val = float(active_cols[ci][0])
        y_val = float(active_cols[ci][1][ck][0])
        path.append((x_val, y_val))
        cur = dp_prev[ci][ck]
    path.reverse()
    return path


def _load_raster_rgb(img_path: str | Path) -> tuple[list[tuple[int, int, int]], int, int]:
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
    return pixels, w, h


def _choose_auto_color(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    box: tuple[int, int, int, int],
    grid_mask: set[tuple[int, int]],
    peeled_mask: set[tuple[int, int]],
    *,
    exclude: set[str] | None = None,
) -> str:
    x0, y0, x1, y1 = box
    pw = x1 - x0 + 1
    counts: dict[str, int] = {c: 0 for c in _CHROMATIC_COLORS if not exclude or c not in exclude}
    for y in range(y0, y1 + 1):
        off = y * w
        for x in range(x0, x1 + 1):
            if (x, y) in peeled_mask:
                continue
            hh, ss, vv = hsv_pixels[off + x]
            if (x, y) in grid_mask and ss < 0.24:
                continue
            if ss < 0.24 or vv < 0.20:
                continue
            best_c = ""
            best_s = 0.28
            for cname in counts:
                score = _hsv_likelihood(hh, ss, vv, cname)
                if score > best_s:
                    best_s = score
                    best_c = cname
            if best_c:
                counts[best_c] += 1
    if counts:
        top_c = max(counts, key=lambda k: counts[k])
        if counts[top_c] >= max(5, int(0.25 * pw)):
            return top_c
    return "dark"


def _trace_single_curve(
    hsv_pixels: Sequence[tuple[float, float, float]],
    w: int,
    box: tuple[int, int, int, int],
    grid_mask: set[tuple[int, int]],
    peeled_mask: set[tuple[int, int]],
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    param: str,
    chosen_color: str,
    n_points: int,
    gridline_suppression_ratio: float = 0.0,
) -> tuple[dict[str, Any], list[tuple[float, float]]]:
    x0, y0, x1, y1 = box
    pw = x1 - x0
    ph = y1 - y0
    active = _column_candidates(hsv_pixels, w, box, grid_mask, peeled_mask, chosen_color)
    if len(active) < 2:
        raise ValueError(
            f"could not detect sufficient {chosen_color!r} trace pixels inside plot box {box}"
        )

    delta_px = max(6.0, 0.03 * ph)
    path_px = _viterbi_trace(active, lambda1=0.08, lambda2=0.65, delta=delta_px)
    if len(path_px) < 2:
        raise ValueError(
            f"could not trace a valid {chosen_color!r} curve inside plot box {box}"
        )

    mapped_f = [f_min_ghz + ((x - x0) / pw) * (f_max_ghz - f_min_ghz) for x, _y in path_px]
    mapped_db = [y_max_db - ((y - y0) / ph) * (y_max_db - y_min_db) for _x, y in path_px]
    grid_f = _linspace(float(f_min_ghz), float(f_max_ghz), n_points)
    grid_db = _interp_uniform(mapped_f, mapped_db, grid_f)

    total_cols = max(1, x1 - x0 + 1)
    coverage_frac = round(min(1.0, max(0.0, len(path_px) / total_cols)), 4)
    gap_bridged_cols = 0
    for idx in range(1, len(path_px)):
        dx = int(round(path_px[idx][0])) - int(round(path_px[idx - 1][0]))
        if dx > 1:
            gap_bridged_cols += dx - 1
    confidence = {
        "coverage_frac": coverage_frac,
        "gap_bridged_cols": int(gap_bridged_cols),
        "gridline_suppression_ratio": round(min(1.0, max(0.0, float(gridline_suppression_ratio))), 4),
        "rms_smoothness_db": _compute_rms_smoothness_db(grid_db),
    }

    result = {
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
        "columns_matched": len(path_px),
        "confidence": confidence,
        "tracer": "viterbi_dp",
        "source": "image_digitized",
        "derived": True,
        "not_a_solver_result": True,
        "uncertainty_note": (
            "Curve values are derived from HSV-filtered raster pixels with gridline "
            "suppression, Viterbi DP tracing, and caller-supplied axis bounds; "
            "not a solver result."
        ),
    }
    return result, path_px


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

    pixels, w, h = _load_raster_rgb(img_path)
    hsv_pixels = _rgb_to_hsv_grid(pixels)
    box = _detect_raster_plot_box(hsv_pixels, w, h)
    pw = box[2] - box[0]
    ph = box[3] - box[1]
    if pw < 2 or ph < 2:
        raise ValueError(f"degenerate detected plot box: {box}")

    grid_mask = _build_gridline_mask(hsv_pixels, w, h, box)
    grid_ratio = _gridline_suppression_ratio(hsv_pixels, w, box, grid_mask)
    peeled: set[tuple[int, int]] = set()
    chosen_color = (
        _choose_auto_color(hsv_pixels, w, box, grid_mask, peeled)
        if color_mode == "auto"
        else color_mode
    )
    result, _path = _trace_single_curve(
        hsv_pixels,
        w,
        box,
        grid_mask,
        peeled,
        f_min_ghz=f_min_ghz,
        f_max_ghz=f_max_ghz,
        y_min_db=y_min_db,
        y_max_db=y_max_db,
        param=param,
        chosen_color=chosen_color,
        n_points=n_points,
        gridline_suppression_ratio=grid_ratio,
    )
    return result


def digitize_image_multitrace(
    img_path: str | Path,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    params: Sequence[str] = ("S11", "S21"),
    colors: Sequence[str] | Mapping[str, str] | None = None,
    n_points: int = 101,
    peel_radius_px: int = 3,
) -> dict[str, Any]:
    """Extract multiple S-parameter traces from a raster plot via color channels and peeling."""
    _validate_axes(f_min_ghz, f_max_ghz, y_min_db, y_max_db, n_points)
    param_list = [str(p).strip() for p in params if str(p).strip()]
    if not param_list:
        raise ValueError("params must contain at least one trace label")

    pixels, w, h = _load_raster_rgb(img_path)
    hsv_pixels = _rgb_to_hsv_grid(pixels)
    box = _detect_raster_plot_box(hsv_pixels, w, h)
    pw = box[2] - box[0]
    ph = box[3] - box[1]
    if pw < 2 or ph < 2:
        raise ValueError(f"degenerate detected plot box: {box}")

    grid_mask = _build_gridline_mask(hsv_pixels, w, h, box)
    grid_ratio = _gridline_suppression_ratio(hsv_pixels, w, box, grid_mask)
    peeled: set[tuple[int, int]] = set()
    used_colors: set[str] = set()
    traces: dict[str, dict[str, Any]] = {}

    for idx, label in enumerate(param_list):
        if isinstance(colors, Mapping):
            raw_color = colors.get(label) or colors.get(label.upper()) or "auto"
        elif isinstance(colors, Sequence) and not isinstance(colors, (str, bytes)) and idx < len(colors):
            raw_color = colors[idx]
        else:
            raw_color = "auto"
        color_mode = str(raw_color).strip().lower()
        if color_mode not in _SUPPORTED_TRACE_COLORS:
            raise ValueError(
                f"unsupported trace_color {raw_color!r} (expected one of {sorted(_SUPPORTED_TRACE_COLORS)})"
            )
        chosen = (
            _choose_auto_color(hsv_pixels, w, box, grid_mask, peeled, exclude=used_colors)
            if color_mode == "auto"
            else color_mode
        )
        result, path_px = _trace_single_curve(
            hsv_pixels,
            w,
            box,
            grid_mask,
            peeled,
            f_min_ghz=f_min_ghz,
            f_max_ghz=f_max_ghz,
            y_min_db=y_min_db,
            y_max_db=y_max_db,
            param=label,
            chosen_color=chosen,
            n_points=n_points,
            gridline_suppression_ratio=grid_ratio,
        )
        traces[label] = result
        if chosen != "dark":
            used_colors.add(chosen)
        # Peel extracted trace corridor so subsequent passes isolate remaining traces.
        x0, y0, x1, y1 = box
        r = max(0, int(peel_radius_px))
        for fx, fy in path_px:
            ix = int(round(fx))
            iy = int(round(fy))
            for dy in range(-r, r + 1):
                ny = iy + dy
                if y0 <= ny <= y1 and x0 <= ix <= x1:
                    peeled.add((ix, ny))

    return {
        "traces": traces,
        "params": param_list,
        "plot_box_px": [box[0], box[1], box[2], box[3]],
        "source": "image_digitized_multitrace",
        "derived": True,
        "not_a_solver_result": True,
        "uncertainty_note": (
            "Multi-trace curves are derived via HSV channel scoring, gridline suppression, "
            "Viterbi DP tracing, and sequential trace peeling; not a solver result."
        ),
    }


def export_digitized_touchstone(
    digitized: Mapping[str, Any],
    out_path: str | Path,
    *,
    n_ports: int = 1,
    z0_ohm: float = 50.0,
    s21_curve: Mapping[str, Any] | None = None,
    source_asset_id: str = "",
    source_sha256: str = "",
    check_hygiene: bool = True,
) -> dict[str, Any]:
    """Export a digitized magnitude curve to Touchstone v1.1 (``.s1p`` or ``.s2p``).

    Never modifies the exported file or applies passivity enforcement. Phase is
    explicitly written as ``0.0`` deg placeholder because raster/vector magnitude
    plots do not contain phase data.
    """
    if n_ports not in (1, 2):
        raise ValueError(f"n_ports must be 1 or 2, got {n_ports!r}")
    if not math.isfinite(z0_ohm) or z0_ohm <= 0:
        raise ValueError(f"z0_ohm must be finite and > 0, got {z0_ohm!r}")

    freqs = [float(f) for f in (digitized.get("freqs_ghz") or ())]
    s11_vals = [float(v) for v in (digitized.get("values_db") or ())]
    if len(freqs) < 2 or len(freqs) != len(s11_vals):
        raise ValueError("digitized curve must have matching freqs_ghz and values_db with >= 2 points")
    if any(not (math.isfinite(f) and math.isfinite(v)) for f, v in zip(freqs, s11_vals, strict=True)):
        raise ValueError("digitized curve contains non-finite values")

    s21_aligned: list[float] | None = None
    if n_ports == 2:
        if s21_curve is None:
            raise ValueError("s21_curve is required when n_ports=2")
        f2 = [float(f) for f in (s21_curve.get("freqs_ghz") or ())]
        v2 = [float(v) for v in (s21_curve.get("values_db") or ())]
        if len(f2) < 2 or len(f2) != len(v2):
            raise ValueError("s21_curve must have matching freqs_ghz and values_db with >= 2 points")
        xs2, ys2 = _dedupe_sorted(list(zip(f2, v2, strict=True)))
        s21_aligned = _interp_uniform(xs2, ys2, freqs)

    raw_conf = digitized.get("confidence") if isinstance(digitized.get("confidence"), Mapping) else {}
    cov_raw = raw_conf.get("coverage_frac")
    gap_raw = raw_conf.get("gap_bridged_cols")
    grid_raw = raw_conf.get("gridline_suppression_ratio")
    rms_raw = raw_conf.get("rms_smoothness_db")
    if rms_raw is None:
        rms_raw = _compute_rms_smoothness_db(s11_vals)

    def _fmt_float(val: Any) -> str:
        return f"{float(val):.4f}" if isinstance(val, (int, float)) and not isinstance(val, bool) else "unavailable"

    def _fmt_int(val: Any) -> str:
        return str(int(val)) if isinstance(val, (int, float)) and not isinstance(val, bool) else "unavailable"

    cov_hdr = _fmt_float(cov_raw)
    gap_hdr = _fmt_int(gap_raw)
    grid_hdr = _fmt_float(grid_raw)
    rms_hdr = _fmt_float(rms_raw)

    confidence_out: dict[str, Any] = {
        "coverage_frac": round(float(cov_raw), 4)
        if isinstance(cov_raw, (int, float)) and not isinstance(cov_raw, bool)
        else None,
        "gap_bridged_cols": int(gap_raw)
        if isinstance(gap_raw, (int, float)) and not isinstance(gap_raw, bool)
        else None,
        "gridline_suppression_ratio": round(float(grid_raw), 4)
        if isinstance(grid_raw, (int, float)) and not isinstance(grid_raw, bool)
        else None,
        "rms_smoothness_db": round(float(rms_raw), 4)
        if isinstance(rms_raw, (int, float)) and not isinstance(rms_raw, bool)
        else None,
    }

    z0_text = f"{z0_ohm:g}"
    lines = [
        "! Touchstone v1.1 draft exported by design-kb plot_digitizer",
        "! derived=True",
        "! not_a_solver_result=True",
        "! is_health_verdict=False",
        f"! source_asset_id={source_asset_id}",
        f"! source_sha256={source_sha256}",
        "! phase_status=placeholder_zero_deg_magnitude_only",
        f"! coverage_frac={cov_hdr}",
        f"! gap_bridged_cols={gap_hdr}",
        f"! gridline_suppression_ratio={grid_hdr}",
        f"! rms_smoothness_db={rms_hdr}",
    ]
    if n_ports == 2:
        lines.append("! symmetry_assumption=S12_eq_S21_S22_eq_S11_from_magnitude_plot")
    lines.append(f"# GHz S DB R {z0_text}")

    if n_ports == 1:
        for f, s11 in zip(freqs, s11_vals, strict=True):
            lines.append(f"{f:.6f} {s11:.4f} 0.0")
    else:
        assert s21_aligned is not None
        for f, s11, s21 in zip(freqs, s11_vals, s21_aligned, strict=True):
            lines.append(f"{f:.6f} {s11:.4f} 0.0 {s21:.4f} 0.0 {s21:.4f} 0.0 {s11:.4f} 0.0")

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    hygiene: dict[str, Any] | None = None
    if check_hygiene:
        hygiene = audit_touchstone(
            target,
            origin="digitized_plot",
            allow_cli_fallback=False,
        )

    return {
        "out_path": str(target),
        "n_ports": n_ports,
        "z0_ohm": float(z0_ohm),
        "n_points": len(freqs),
        "source_asset_id": source_asset_id,
        "source_sha256": source_sha256,
        "phase_status": "placeholder_zero_deg_magnitude_only",
        "confidence": confidence_out,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
        "hygiene": hygiene,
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


def _ols_linear_bounds(
    samples: Sequence[tuple[float, float]],
    target_lo: float,
    target_hi: float,
) -> tuple[float, float] | None:
    """Fit ``val = a * px + b`` via OLS and evaluate at ``(target_lo, target_hi)``."""
    if len(samples) < 2:
        return None
    n = len(samples)
    mx = sum(p for p, _v in samples) / n
    my = sum(v for _p, v in samples) / n
    sxx = sum((p - mx) ** 2 for p, _v in samples)
    if sxx < 1e-9:
        return None
    sxy = sum((p - mx) * (v - my) for p, v in samples)
    slope = sxy / sxx
    intercept = my - slope * mx
    return intercept + slope * target_lo, intercept + slope * target_hi


def infer_plot_axes_from_ocr(
    img_path: str | Path,
    *,
    plot_box_px: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Infer ``(f_min_ghz, f_max_ghz, y_min_db, y_max_db)`` from tick labels using optional ``ocr``.

    Gracefully returns ``available=False`` when ``ocr`` or Pillow is unavailable.
    Never fabricates axis limits.
    """
    from . import ocr

    base: dict[str, Any] = {
        "available": False,
        "f_min_ghz": None,
        "f_max_ghz": None,
        "y_min_db": None,
        "y_max_db": None,
        "x_ticks_used": 0,
        "y_ticks_used": 0,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    if not ocr.available():
        return {**base, "reason": ocr.unavailable_reason()}

    target = Path(img_path)
    if not target.is_file():
        return {**base, "reason": f"image not found: {target.name}"}

    if plot_box_px is not None and len(plot_box_px) == 4:
        x0, y0, x1, y1 = (float(v) for v in plot_box_px)
    else:
        try:
            pixels, w, h = _load_raster_rgb(target)
            hsv = _rgb_to_hsv_grid(pixels)
            bx0, by0, bx1, by1 = _detect_raster_plot_box(hsv, w, h)
            x0, y0, x1, y1 = float(bx0), float(by0), float(bx1), float(by1)
        except Exception as exc:
            return {**base, "reason": f"plot_box_failed: {type(exc).__name__}: {exc}"}

    try:
        ocr_res = ocr.recognize(target)
    except Exception as exc:
        return {**base, "reason": f"ocr_failed: {type(exc).__name__}: {exc}"}

    unit_scale = 1.0
    for line in ocr_res.lines:
        low = line.text.lower()
        if "mhz" in low:
            unit_scale = 1e-3
            break
        if "khz" in low:
            unit_scale = 1e-6
            break
        if "ghz" in low:
            unit_scale = 1.0
            break

    x_ticks: list[tuple[float, float]] = []
    y_ticks: list[tuple[float, float]] = []
    for line in ocr_res.lines:
        m = _NUMBER_RE.search(line.text)
        if not m:
            continue
        val = float(m.group(0))
        if not math.isfinite(val):
            continue
        bx0, by0, bx1, by1 = line.box
        cx = 0.5 * (bx0 + bx1)
        cy = 0.5 * (by0 + by1)
        if cy > y1 and (x0 - 15.0) <= cx <= (x1 + 15.0):
            x_ticks.append((cx, val * unit_scale))
        elif cx < x0 and (y0 - 15.0) <= cy <= (y1 + 15.0):
            y_ticks.append((cy, val))

    f_bounds = _ols_linear_bounds(x_ticks, x0, x1)
    y_bounds = _ols_linear_bounds(y_ticks, y1, y0)
    if f_bounds is None or y_bounds is None:
        return {
            **base,
            "plot_box_px": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "x_ticks_used": len(x_ticks),
            "y_ticks_used": len(y_ticks),
            "reason": "insufficient_axis_ticks_detected",
        }
    f_min, f_max = min(f_bounds), max(f_bounds)
    y_min, y_max = min(y_bounds), max(y_bounds)
    if f_max <= f_min or y_max <= y_min:
        return {
            **base,
            "plot_box_px": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "reason": "degenerate_inferred_axis_bounds",
        }
    return {
        "available": True,
        "f_min_ghz": round(f_min, 6),
        "f_max_ghz": round(f_max, 6),
        "y_min_db": round(y_min, 4),
        "y_max_db": round(y_max, 4),
        "plot_box_px": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
        "x_ticks_used": len(x_ticks),
        "y_ticks_used": len(y_ticks),
        "freq_unit_scale_to_ghz": unit_scale,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def digitize_image_auto(
    img_path: str | Path,
    *,
    param: str = "S11",
    trace_color: str = "auto",
    n_points: int = 101,
    fallback_axes: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Digitize a raster S-parameter plot using OCR-inferred axes with optional explicit fallback."""
    inferred = infer_plot_axes_from_ocr(img_path)
    if inferred.get("available"):
        f_min = float(inferred["f_min_ghz"])
        f_max = float(inferred["f_max_ghz"])
        y_min = float(inferred["y_min_db"])
        y_max = float(inferred["y_max_db"])
        axis_source = "ocr_inferred"
    elif fallback_axes is not None and len(fallback_axes) == 4:
        f_min, f_max, y_min, y_max = (float(v) for v in fallback_axes)
        axis_source = "caller_fallback"
    else:
        raise ValueError(
            f"could not infer plot axes via OCR ({inferred.get('reason')}); supply fallback_axes"
        )
    res = digitize_image_plot(
        img_path,
        f_min_ghz=f_min,
        f_max_ghz=f_max,
        y_min_db=y_min,
        y_max_db=y_max,
        param=param,
        trace_color=trace_color,
        n_points=n_points,
    )
    res["axis_source"] = axis_source
    res["ocr_axes"] = inferred
    res["is_health_verdict"] = False
    return res


# ---------------------------------------------------------------------------
# Wave W8: Log-frequency axis, dual-Y axis, multi-panel SVG & substrate match
# ---------------------------------------------------------------------------


def _map_x_to_freq(
    x: float,
    x0: float,
    pw: float,
    f_min_ghz: float,
    f_max_ghz: float,
    x_scale: str = "linear",
) -> float:
    frac = (x - x0) / pw
    if x_scale == "log":
        if f_min_ghz <= 0.0 or f_max_ghz <= f_min_ghz:
            raise ValueError("log x_scale requires 0 < f_min_ghz < f_max_ghz")
        log_lo = math.log10(f_min_ghz)
        log_hi = math.log10(f_max_ghz)
        return 10.0 ** (log_lo + frac * (log_hi - log_lo))
    return f_min_ghz + frac * (f_max_ghz - f_min_ghz)


def _freq_grid(f_min_ghz: float, f_max_ghz: float, n_points: int, x_scale: str = "linear") -> list[float]:
    if x_scale == "log":
        if f_min_ghz <= 0.0 or f_max_ghz <= f_min_ghz:
            raise ValueError("log x_scale requires 0 < f_min_ghz < f_max_ghz")
        log_lo = math.log10(f_min_ghz)
        log_hi = math.log10(f_max_ghz)
        return [10.0 ** v for v in _linspace(log_lo, log_hi, n_points)]
    return _linspace(float(f_min_ghz), float(f_max_ghz), n_points)


def digitize_svg_advanced(
    svg_path_or_text: str | Path,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_left: float,
    y_max_left: float,
    x_scale: str = "linear",
    y_axis_right: tuple[float, float] | None = None,
    left_label: str = "S11",
    right_label: str = "S21_or_Phase",
    n_points: int = 101,
) -> dict[str, Any]:
    """Digitize SVG plot supporting log-frequency X axis, dual-Y scales, and multiple panels."""
    scale = str(x_scale or "linear").strip().lower()
    if scale not in ("linear", "log"):
        raise ValueError(f"unsupported x_scale {x_scale!r}; expected 'linear' or 'log'")
    if scale == "log" and float(f_min_ghz) <= 0.0:
        raise ValueError("log x_scale requires f_min_ghz > 0")
    _validate_axes(f_min_ghz, f_max_ghz, y_min_left, y_max_left, n_points)
    if y_axis_right is not None:
        if len(y_axis_right) != 2 or float(y_axis_right[1]) <= float(y_axis_right[0]):
            raise ValueError("y_axis_right must be (min_val, max_val) with max_val > min_val")

    if isinstance(svg_path_or_text, Path):
        svg_text = svg_path_or_text.read_text(encoding="utf-8")
    else:
        raw_str = str(svg_path_or_text)
        svg_text = raw_str if (raw_str.lstrip().startswith("<") or "<svg" in raw_str.lower()) else Path(raw_str).read_text(encoding="utf-8")

    upper_svg = svg_text.upper()
    if "<!ENTITY" in upper_svg or "<!DOCTYPE" in upper_svg:
        raise ValueError("SVG rejected: DTD/ENTITY declarations are not allowed")
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid SVG XML: {exc}") from exc

    # Detect explicit panel groups (<g id="panel..."> or groups owning a <rect> frame + curve).
    panel_elems: list[tuple[str, ET.Element, tuple[float, float, float, float]]] = []

    def _collect_panels(elem: ET.Element, xf: tuple[float, float, float, float]) -> None:
        cur_xf = _compose_transform(xf, _parse_transform(elem.attrib.get("transform")))
        tag = _local_tag(elem.tag)
        gid = str(elem.attrib.get("id") or "")
        if tag == "g" and gid.lower().startswith("panel"):
            panel_elems.append((gid, elem, cur_xf))
            return
        for ch in elem:
            _collect_panels(ch, cur_xf)

    _collect_panels(root, (1.0, 1.0, 0.0, 0.0))
    if not panel_elems:
        panel_elems = [("panel_0", root, (1.0, 1.0, 0.0, 0.0))]

    grid_f = _freq_grid(float(f_min_ghz), float(f_max_ghz), n_points, x_scale=scale)
    panels_out: list[dict[str, Any]] = []

    for pid, pelem, base_xf in panel_elems:
        curves: list[tuple[str, list[tuple[float, float]]]] = []
        rects: list[tuple[float, float, float, float]] = []

        def _walk_panel(
            node: ET.Element,
            xf: tuple[float, float, float, float],
            _rects: list[tuple[float, float, float, float]] = rects,
            _curves: list[tuple[str, list[tuple[float, float]]]] = curves,
        ) -> None:
            cur_xf = _compose_transform(xf, _parse_transform(node.attrib.get("transform")))
            tag = _local_tag(node.tag)
            axis_hint = str(node.attrib.get("data-axis") or node.attrib.get("class") or "").lower()
            if tag == "rect":
                try:
                    rx = float(node.attrib.get("x") or 0.0)
                    ry = float(node.attrib.get("y") or 0.0)
                    rw = float(node.attrib.get("width") or 0.0)
                    rh = float(node.attrib.get("height") or 0.0)
                except ValueError:
                    rw = rh = 0.0
                if rw > 0.0 and rh > 0.0:
                    p0 = _apply_transform([(rx, ry)], cur_xf)[0]
                    p1 = _apply_transform([(rx + rw, ry + rh)], cur_xf)[0]
                    _rects.append((min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1])))
            elif tag in ("polyline", "polygon"):
                pts = _parse_points_attr(node.attrib.get("points") or "")
                if len(pts) >= 2:
                    _curves.append((axis_hint, _apply_transform(pts, cur_xf)))
            elif tag == "path":
                for sub in _parse_svg_path(node.attrib.get("d") or ""):
                    if len(sub) >= 2:
                        _curves.append((axis_hint, _apply_transform(sub, cur_xf)))
            for ch in node:
                _walk_panel(ch, cur_xf, _rects, _curves)

        _walk_panel(pelem, base_xf)
        if not curves:
            continue
        if rects:
            rects.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
            box = rects[0]
        else:
            all_pts = [p for _h, c in curves for p in c]
            box = (
                min(p[0] for p in all_pts),
                min(p[1] for p in all_pts),
                max(p[0] for p in all_pts),
                max(p[1] for p in all_pts),
            )
        px0, py0, px1, py1 = box
        pw = px1 - px0
        ph = py1 - py0
        if pw <= 0.0 or ph <= 0.0:
            continue

        extracted_traces: list[dict[str, Any]] = []
        for idx, (hint, raw_pts) in enumerate(curves):
            if _is_frame_polygon(raw_pts, box):
                continue
            use_right = y_axis_right is not None and ("right" in hint or "secondary" in hint or (idx == 1 and "left" not in hint))
            y_lo, y_hi = (float(y_axis_right[0]), float(y_axis_right[1])) if (use_right and y_axis_right is not None) else (float(y_min_left), float(y_max_left))
            mapped = [
                (
                    _map_x_to_freq(x, px0, pw, float(f_min_ghz), float(f_max_ghz), x_scale=scale),
                    y_hi - ((y - py0) / ph) * (y_hi - y_lo),
                )
                for x, y in raw_pts
            ]
            xs, ys = _dedupe_sorted(mapped)
            if len(xs) < 2:
                continue
            if scale == "log":
                log_xs = [math.log10(max(1e-12, v)) for v in xs]
                log_grid = [math.log10(max(1e-12, v)) for v in grid_f]
                vals = _interp_uniform(log_xs, ys, log_grid)
            else:
                vals = _interp_uniform(xs, ys, grid_f)
            extracted_traces.append({
                "label": right_label if use_right else left_label,
                "axis": "right" if use_right else "left",
                "freqs_ghz": [round(f, 6) for f in grid_f],
                "values": [round(v, 4) for v in vals],
                "n_points": len(grid_f),
                "raw_points": len(raw_pts),
            })
        if extracted_traces:
            panels_out.append({
                "panel_id": pid,
                "plot_box_px": [round(px0, 2), round(py0, 2), round(px1, 2), round(py1, 2)],
                "x_scale": scale,
                "dual_y": y_axis_right is not None,
                "traces": extracted_traces,
            })

    if not panels_out:
        raise ValueError("no usable curve panels detected in SVG")
    return {
        "n_panels": len(panels_out),
        "x_scale": scale,
        "dual_y": y_axis_right is not None,
        "panels": panels_out,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def match_substrate_from_curve_or_meta(
    store: Any,
    *,
    er_est: float | None = None,
    tan_delta_est: float | None = None,
    name_hint: str | None = None,
    tolerance_er: float = 1.0,
    limit: int = 5,
) -> dict[str, Any]:
    """Match public/synthetic substrates in Schema v14 ``substrates_dispersion``."""
    from .engineering_assets import query_substrates

    res = query_substrates(store, name=name_hint, limit=100)
    rows = res.get("rows") or []
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        score = 0.0
        er_nom = row.get("er_nominal")
        td_nom = row.get("tan_delta_nominal")
        if er_est is not None and isinstance(er_nom, (int, float)):
            diff = abs(float(er_nom) - float(er_est))
            if diff > max(0.05, float(tolerance_er)) and not name_hint:
                continue
            score += 1.0 / (1.0 + diff)
        if tan_delta_est is not None and isinstance(td_nom, (int, float)):
            rel = abs(float(td_nom) - float(tan_delta_est)) / max(1e-4, float(tan_delta_est))
            score += 0.5 / (1.0 + rel)
        if name_hint and name_hint.strip().lower() in str(row.get("name") or "").lower():
            score += 1.0
        scored.append((score, {**row, "match_score": round(score, 4)}))
    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name") or "")))
    matches = [item for _s, item in scored[: max(1, min(int(limit), 50))]]
    return {
        "count": len(matches),
        "matches": matches,
        "er_est": er_est,
        "tan_delta_est": tan_delta_est,
        "name_hint": name_hint,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


# ---------------------------------------------------------------------------
# Wave W9: Smith chart, polar pattern, mag+phase Touchstone & datasheet table
# ---------------------------------------------------------------------------


def digitize_smith_points(
    points_px: Sequence[tuple[float, float]],
    *,
    center_px: tuple[float, float],
    radius_px: float,
    z0_ohm: float = 50.0,
) -> dict[str, Any]:
    """Map pixel/vector coordinates on a Smith chart to complex Gamma, z_norm, Z, and VSWR.

    Points outside the unit circle are honestly flagged with ``outside_unit_circle=True``
    and NEVER silently clamped.
    """
    r = float(radius_px)
    if r <= 0.0 or not math.isfinite(r):
        raise ValueError("radius_px must be positive and finite")
    z0 = float(z0_ohm)
    if z0 <= 0.0 or not math.isfinite(z0):
        raise ValueError("z0_ohm must be positive and finite")
    xc, yc = float(center_px[0]), float(center_px[1])
    out: list[dict[str, Any]] = []
    n_outside = 0
    for x, y in points_px:
        re_g = (float(x) - xc) / r
        im_g = (yc - float(y)) / r  # SVG/image Y increases downward
        g = complex(re_g, im_g)
        mag = abs(g)
        outside = mag > 1.0 + 1e-6
        if outside:
            n_outside += 1
        if abs(1.0 - g) > 1e-12:
            z_norm = (1.0 + g) / (1.0 - g)
            z_re: float | None = round(z_norm.real, 6)
            z_im: float | None = round(z_norm.imag, 6)
            r_ohm: float | None = round(z_norm.real * z0, 4)
            x_ohm: float | None = round(z_norm.imag * z0, 4)
        else:
            z_re = z_im = r_ohm = x_ohm = None
        vswr: float | None = round((1.0 + mag) / (1.0 - mag), 4) if mag < 1.0 - 1e-6 else None
        out.append({
            "gamma_re": round(re_g, 6),
            "gamma_im": round(im_g, 6),
            "gamma_mag": round(mag, 6),
            "gamma_deg": round(math.degrees(math.atan2(im_g, re_g)), 4),
            "z_norm_re": z_re,
            "z_norm_im": z_im,
            "r_ohm": r_ohm,
            "x_ohm": x_ohm,
            "vswr": vswr,
            "outside_unit_circle": outside,
        })
    return {
        "n_points": len(out),
        "n_outside_unit_circle": n_outside,
        "z0_ohm": z0,
        "center_px": [xc, yc],
        "radius_px": r,
        "points": out,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _extract_svg_circles_and_curves(svg_path_or_text: str | Path) -> tuple[list[tuple[float, float, float]], list[list[tuple[float, float]]]]:
    if isinstance(svg_path_or_text, Path):
        svg_text = svg_path_or_text.read_text(encoding="utf-8")
    else:
        raw_str = str(svg_path_or_text)
        svg_text = raw_str if (raw_str.lstrip().startswith("<") or "<svg" in raw_str.lower()) else Path(raw_str).read_text(encoding="utf-8")
    upper = svg_text.upper()
    if "<!ENTITY" in upper or "<!DOCTYPE" in upper:
        raise ValueError("SVG rejected: DTD/ENTITY declarations are not allowed")
    root = ET.fromstring(svg_text)
    circles: list[tuple[float, float, float]] = []
    curves: list[list[tuple[float, float]]] = []

    def _walk(elem: ET.Element, xf: tuple[float, float, float, float]) -> None:
        cur_xf = _compose_transform(xf, _parse_transform(elem.attrib.get("transform")))
        tag = _local_tag(elem.tag)
        if tag == "circle":
            try:
                cx = float(elem.attrib.get("cx") or 0.0)
                cy = float(elem.attrib.get("cy") or 0.0)
                rr = float(elem.attrib.get("r") or 0.0)
            except ValueError:
                rr = 0.0
            if rr > 0.0:
                p_c = _apply_transform([(cx, cy)], cur_xf)[0]
                sx = abs(cur_xf[0]) if cur_xf[0] else 1.0
                circles.append((p_c[0], p_c[1], rr * sx))
        elif tag in ("polyline", "polygon"):
            pts = _parse_points_attr(elem.attrib.get("points") or "")
            if len(pts) >= 2:
                curves.append(_apply_transform(pts, cur_xf))
        elif tag == "path":
            for sub in _parse_svg_path(elem.attrib.get("d") or ""):
                if len(sub) >= 2:
                    curves.append(_apply_transform(sub, cur_xf))
        for ch in elem:
            _walk(ch, cur_xf)

    _walk(root, (1.0, 1.0, 0.0, 0.0))
    return circles, curves


def digitize_smith_svg(
    svg_path_or_text: str | Path,
    *,
    center_px: tuple[float, float] | None = None,
    radius_px: float | None = None,
    z0_ohm: float = 50.0,
) -> dict[str, Any]:
    """Digitize a Smith chart SVG curve using explicit or auto-detected outer unit circle."""
    circles, curves = _extract_svg_circles_and_curves(svg_path_or_text)
    if center_px is None or radius_px is None:
        if not circles:
            raise ValueError("no <circle> unit boundary found in Smith SVG; supply center_px and radius_px")
        circles.sort(key=lambda c: c[2], reverse=True)
        cx, cy, rr = circles[0]
        if center_px is None:
            center_px = (cx, cy)
        if radius_px is None:
            radius_px = rr
    if not curves:
        raise ValueError("no curve path/polyline found in Smith SVG")
    curves.sort(key=lambda c: _polyline_length(c), reverse=True)
    return digitize_smith_points(curves[0], center_px=center_px, radius_px=radius_px, z0_ohm=z0_ohm)


def digitize_polar_svg(
    svg_path_or_text: str | Path,
    *,
    center_px: tuple[float, float] | None = None,
    radius_px: float | None = None,
    r_min_db: float = -40.0,
    r_max_db: float = 0.0,
    zero_deg_angle: float = 90.0,
    clockwise: bool = True,
) -> dict[str, Any]:
    """Digitize a polar radiation pattern SVG into sorted ``(theta_deg, value_db)`` samples."""
    if float(r_max_db) <= float(r_min_db):
        raise ValueError("r_max_db must be greater than r_min_db")
    circles, curves = _extract_svg_circles_and_curves(svg_path_or_text)
    if center_px is None or radius_px is None:
        if not circles:
            raise ValueError("no <circle> outer ring found in polar SVG; supply center_px and radius_px")
        circles.sort(key=lambda c: c[2], reverse=True)
        cx, cy, rr = circles[0]
        if center_px is None:
            center_px = (cx, cy)
        if radius_px is None:
            radius_px = rr
    if not curves:
        raise ValueError("no pattern curve found in polar SVG")
    curves.sort(key=lambda c: _polyline_length(c), reverse=True)
    xc, yc = float(center_px[0]), float(center_px[1])
    rmax_px = float(radius_px)
    if rmax_px <= 0.0:
        raise ValueError("radius_px must be positive")
    samples: list[tuple[float, float]] = []
    for x, y in curves[0]:
        dx = float(x) - xc
        dy = yc - float(y)
        r_frac = min(1.5, math.hypot(dx, dy) / rmax_px)
        val_db = float(r_min_db) + r_frac * (float(r_max_db) - float(r_min_db))
        math_deg = math.degrees(math.atan2(dy, dx))
        theta = (float(zero_deg_angle) - math_deg) if clockwise else (math_deg - float(zero_deg_angle))
        theta = theta % 360.0
        samples.append((round(theta, 4), round(val_db, 4)))
    samples.sort(key=lambda p: p[0])
    return {
        "n_points": len(samples),
        "theta_deg": [p[0] for p in samples],
        "values_db": [p[1] for p in samples],
        "r_min_db": float(r_min_db),
        "r_max_db": float(r_max_db),
        "center_px": [xc, yc],
        "radius_px": rmax_px,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def export_mag_phase_touchstone(
    freqs_ghz: Sequence[float],
    mag_db: Sequence[float],
    phase_deg: Sequence[float],
    out_path: str | Path,
    *,
    s21_mag_db: Sequence[float] | None = None,
    s21_phase_deg: Sequence[float] | None = None,
    z0_ohm: float = 50.0,
    source_asset_id: str = "digitized_mag_phase",
    confidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pair digitized magnitude (dB) and phase (deg) onto a Touchstone v1.1 ``.s1p``/``.s2p``."""
    n = len(freqs_ghz)
    if n < 2 or len(mag_db) != n or len(phase_deg) != n:
        raise ValueError("freqs_ghz, mag_db, and phase_deg must share equal length >= 2")
    two_port = s21_mag_db is not None and s21_phase_deg is not None
    if two_port and (len(s21_mag_db) != n or len(s21_phase_deg) != n):  # type: ignore[arg-type]
        raise ValueError("s21_mag_db and s21_phase_deg must match freqs_ghz length")
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "! Touchstone v1.1 paired mag+phase export from design-kb plot_digitizer",
        "! derived=True",
        "! not_a_solver_result=True",
        "! is_health_verdict=False",
        "! phase_status=digitized_paired",
        f"! source_asset_id={source_asset_id}",
    ]
    if isinstance(confidence, Mapping):
        for k in ("coverage_frac", "gap_bridged_cols", "gridline_suppression_ratio", "rms_smoothness_db"):
            if k in confidence:
                lines.append(f"! {k}={confidence[k]}")
    lines.append(f"# GHz S DB R {float(z0_ohm):g}")
    for i in range(n):
        f = float(freqs_ghz[i])
        m11 = float(mag_db[i])
        p11 = float(phase_deg[i])
        if two_port:
            m21 = float(s21_mag_db[i])  # type: ignore[index]
            p21 = float(s21_phase_deg[i])  # type: ignore[index]
            # Symmetric passive-template reciprocal pairing (S12=S21, S22=S11).
            lines.append(
                f"{f:.6f} {m11:.4f} {p11:.4f} {m21:.4f} {p21:.4f} {m21:.4f} {p21:.4f} {m11:.4f} {p11:.4f}"
            )
        else:
            lines.append(f"{f:.6f} {m11:.4f} {p11:.4f}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "out_path": str(dest),
        "n_ports": 2 if two_port else 1,
        "n_points": n,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def extract_datasheet_table(table_text_or_svg: str) -> dict[str, Any]:
    """Extract structured ``(parameter, condition, min, typ, max, unit)`` rows from Markdown/TSV/SVG."""
    raw = str(table_text_or_svg or "").strip()
    if not raw:
        return {
            "n_rows": 0,
            "rows": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    lines_grid: list[list[str]] = []
    if raw.lstrip().startswith("<") and "<svg" in raw.lower():
        upper = raw.upper()
        if "<!ENTITY" in upper or "<!DOCTYPE" in upper:
            raise ValueError("SVG rejected: DTD/ENTITY declarations are not allowed")
        root = ET.fromstring(raw)
        by_y: dict[int, list[tuple[float, str]]] = {}
        for elem in root.iter():
            if _local_tag(elem.tag) == "text" and elem.text and elem.text.strip():
                try:
                    tx = float(elem.attrib.get("x") or 0.0)
                    ty = float(elem.attrib.get("y") or 0.0)
                except ValueError:
                    continue
                row_bucket = int(round(ty / 4.0))
                by_y.setdefault(row_bucket, []).append((tx, elem.text.strip()))
        for rk in sorted(by_y):
            cells = [txt for _x, txt in sorted(by_y[rk], key=lambda item: item[0])]
            if cells:
                lines_grid.append(cells)
    else:
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or re.fullmatch(r"[\|\-\+\s:]+", s):
                continue
            if "|" in s:
                parts = [c.strip() for c in s.strip("|").split("|")]
            elif "\t" in s:
                parts = [c.strip() for c in s.split("\t")]
            else:
                parts = [c.strip() for c in re.split(r"\s{2,}", s)]
            if len(parts) >= 2:
                lines_grid.append(parts)

    if len(lines_grid) < 2:
        return {
            "n_rows": 0,
            "rows": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    header = [h.strip().lower() for h in lines_grid[0]]

    def _find_col(names: tuple[str, ...]) -> int | None:
        for i, h in enumerate(header):
            if any(nm in h for nm in names):
                return i
        return None

    c_param = _find_col(("param", "spec", "symbol", "name"))
    if c_param is None:
        c_param = 0
    c_cond = _find_col(("cond", "test"))
    c_min = _find_col(("min",))
    c_typ = _find_col(("typ", "nom"))
    c_max = _find_col(("max",))
    c_unit = _find_col(("unit",))

    def _cell(row: list[str], idx: int | None) -> str:
        return row[idx].strip() if (idx is not None and 0 <= idx < len(row)) else ""

    rows_out: list[dict[str, str]] = []
    for raw_row in lines_grid[1:]:
        param = _cell(raw_row, c_param)
        if not param:
            continue
        rows_out.append({
            "parameter": param,
            "condition": _cell(raw_row, c_cond),
            "min": _cell(raw_row, c_min),
            "typ": _cell(raw_row, c_typ),
            "max": _cell(raw_row, c_max),
            "unit": _cell(raw_row, c_unit),
        })
    return {
        "n_rows": len(rows_out),
        "rows": rows_out,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
