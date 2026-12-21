"""Evidence-locked automatic dossier generator for RF designs.

Aggregates recorded facts from ``design_facets``, ``waveform_features``,
``waveform_signatures``, ``sensitivity_ranking`` assets, active
``design_notes``, and matching ``rule`` assets into:

- ``markdown``: technical summary citing every recorded item with ``[cite: <asset_id>]``
- ``latex_tables``: IEEE-ready ``\\begin{tabular}`` snippets with escaped special characters
- ``svg_summary``: standalone zero-CDN SVG plot of ``S11 (dB)`` and ``S21 (dB)`` vs frequency
- ``citation_certificate``: live check via :func:`design_kb.citations.verify_citations`

Every output is marked ``derived=True`` and ``not_a_solver_result=True``.
Nothing is fabricated: quotes come verbatim from stored assets.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

from .citations import verify_citations
from .diagnose import _pick_quote
from .memory import notes_for
from .pareto import pareto_front
from .store import Store
from .waveforms import decode_f32
from .worked_case import _matching_rules, _top_sensitivities

_LATEX_ESCAPES = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_LATEX_ESCAPE_RE = re.compile(r"[\\&%$#_{}~^]")

_PURE_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def escape_latex(text: Any) -> str:
    """Escape LaTeX special characters in a single pass (prevents double-escaping)."""
    raw = "" if text is None else str(text)
    return _LATEX_ESCAPE_RE.sub(lambda match: _LATEX_ESCAPES[match.group(0)], raw)


def _fmt_num(val: Any, digits: int = 3) -> str:
    if isinstance(val, bool) or val is None:
        return "-"
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            return "-"
        return f"{fval:.{digits}f}".rstrip("0").rstrip(".") if digits > 0 else f"{fval:.0f}"
    return str(val)


def _md_cell(val: Any) -> str:
    return str("-" if val is None else val).replace("|", r"\|").replace("\n", " ").strip()


def _parse_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _is_valid_quote(quote: str) -> bool:
    norm = " ".join(str(quote or "").split()).casefold().strip("\"'“”‘’.,;: ")
    if not norm:
        return False
    core = re.sub(r"[\s\W_]+", "", norm, flags=re.UNICODE)
    if not core:
        return False
    if _PURE_NUMERIC_RE.fullmatch(norm):
        return len(re.sub(r"\D", "", norm)) >= 2
    return len(core) >= 3


def _verbatim_quote_for(asset: dict[str, Any] | None, preferred: str | None = None) -> str:
    """Select a genuine verbatim excerpt from ``asset`` accepted by ``verify_citations``."""
    if asset is None:
        return ""
    candidate = _pick_quote(asset, preferred)
    if _is_valid_quote(candidate):
        return candidate
    for raw_line in (asset.get("text") or "").splitlines():
        stripped = " ".join(raw_line.split()).strip()[:160].rstrip()
        if _is_valid_quote(stripped):
            return stripped
    fields = asset.get("fields") or {}
    if isinstance(fields, dict):
        for key, value in fields.items():
            if value is None or isinstance(value, (dict, list)):
                continue
            cand = f"{key}: {value}"
            if _is_valid_quote(cand):
                return cand
    title = str(asset.get("title") or "").strip()
    if _is_valid_quote(title):
        return title
    return str(asset.get("locator") or asset.get("asset_id") or "")


def _query_points(
    store: Store,
    template: str,
    *,
    run_id: str | None,
    allow_fake: bool,
    limit: int = 200,
) -> list[dict[str, Any]]:
    rows = store.query_facets(
        kinds=("verified_design", "design_run", "eval_point", "design_point"),
        template=template,
        template_match="family",
        limit=max(limit * 4, 200),
    )
    filtered: list[dict[str, Any]] = []
    for row in rows:
        tier = str(row.get("fidelity_tier") or "").strip().lower()
        if not allow_fake and tier == "fake":
            continue
        if run_id and str(row.get("run_id") or "") != run_id:
            continue
        if row.get("contract_verified") == 0:
            continue
        filtered.append(row)

    promoted = store.promotions()
    filtered.sort(
        key=lambda f: (
            0 if f["asset_id"] in promoted else 1,
            0 if f.get("real_solver") == 1 else 1,
            0 if f.get("feasible") == 1 else 1,
            0 if f.get("cost") is not None else 1,
            float(f["cost"]) if f.get("cost") is not None else float("inf"),
            f["asset_id"],
        )
    )
    for item in filtered:
        item["promoted"] = item["asset_id"] in promoted
    return filtered[:limit]


def _mark_pareto_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotate points with ``on_pareto`` using recorded ``(s11_max_db, s21_min_db)`` or ``(cost, s11_max_db)``."""
    if len(points) < 2:
        for pt in points:
            pt["on_pareto"] = bool(points)
        return points

    def _try_rank(objectives: list[dict[str, str]]) -> set[str]:
        candidates = [
            {
                "asset_id": pt["asset_id"],
                "cost": pt.get("cost"),
                "metrics": {
                    "s11_max_db": pt.get("s11_max_db"),
                    "s21_min_db": pt.get("s21_min_db"),
                    "cost": pt.get("cost"),
                },
            }
            for pt in points
        ]
        ranked = pareto_front(candidates, objectives)
        return {str(item["asset_id"]) for item in ranked if item.get("on_front")}

    front_ids = _try_rank(
        [
            {"metric": "s11_max_db", "direction": "min"},
            {"metric": "s21_min_db", "direction": "max"},
        ]
    )
    if not front_ids:
        front_ids = _try_rank(
            [
                {"metric": "cost", "direction": "min"},
                {"metric": "s11_max_db", "direction": "min"},
            ]
        )
    for pt in points:
        pt["on_pareto"] = pt["asset_id"] in front_ids
    return points


def _linked_sparam_ids(
    store: Store,
    template: str,
    *,
    run_id: str | None,
    seed_ids: list[str],
    allow_fake: bool,
) -> list[str]:
    """Discover waveform asset IDs linked directly, via graph edges, run_id, or template family."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _push(aid: str | None) -> None:
        if not aid or aid in seen:
            return
        seen.add(aid)
        ordered.append(aid)

    # 1. Direct seed assets
    for aid in seed_ids:
        _push(aid)

    # 2. 1-hop neighbors in asset_edges
    if seed_ids:
        marks = ",".join("?" for _ in seed_ids)
        rows = store.conn.execute(
            f"SELECT src_id, dst_id FROM asset_edges WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
            (*seed_ids, *seed_ids),
        ).fetchall()
        seed_set = set(seed_ids)
        for row in rows:
            for endpoint in (str(row["src_id"]), str(row["dst_id"])):
                if endpoint not in seed_set and not endpoint.startswith("note:"):
                    _push(endpoint)

    # 3. Same run_id / template family s_param facets
    sp_facets = store.query_facets(
        kinds=("s_param",),
        template=template,
        template_match="family",
        limit=200,
    )
    for f in sp_facets:
        tier = str(f.get("fidelity_tier") or "").strip().lower()
        if not allow_fake and tier == "fake":
            continue
        if run_id and str(f.get("run_id") or "") not in ("", run_id):
            continue
        if run_id and str(f.get("run_id") or "") != run_id:
            continue
        _push(str(f["asset_id"]))

    if not run_id:
        for f in sp_facets:
            tier = str(f.get("fidelity_tier") or "").strip().lower()
            if not allow_fake and tier == "fake":
                continue
            _push(str(f["asset_id"]))

    return ordered


def _query_waveform_features(
    store: Store,
    candidate_ids: list[str],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    if not candidate_ids:
        return []
    marks = ",".join("?" for _ in candidate_ids)
    rows = store.conn.execute(
        f"SELECT wf.asset_id, wf.f_res_ghz, wf.s11_min_db, wf.fbw_10db_pct, wf.q_loaded, "
        f"wf.s21_min_db, wf.s21_ripple_db, wf.gd_mean_ns, wf.gd_ripple_ns, "
        f"wf.amp_imbalance_db, wf.phase_diff_deg, wf.phase_imbalance_deg, "
        f"wf.isolation_min_db, wf.tdr_res_ps, wf.tdr_peaks_json, a.title "
        f"FROM waveform_features wf "
        f"LEFT JOIN assets a ON a.asset_id = wf.asset_id "
        f"WHERE wf.asset_id IN ({marks})",
        tuple(candidate_ids),
    ).fetchall()
    by_id = {str(row["asset_id"]): dict(row) for row in rows}
    out: list[dict[str, Any]] = []
    for aid in candidate_ids:
        row = by_id.get(aid)
        if row is None:
            continue
        row["tdr_peaks"] = _parse_json(row.pop("tdr_peaks_json", "[]"), [])
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _fetch_best_signature(store: Store, candidate_ids: list[str]) -> dict[str, Any] | None:
    if not candidate_ids:
        return None
    marks = ",".join("?" for _ in candidate_ids)
    rows = store.conn.execute(
        f"SELECT asset_id, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        f"s11_db, s21_db, meta_json "
        f"FROM waveform_signatures WHERE asset_id IN ({marks})",
        tuple(candidate_ids),
    ).fetchall()
    by_id = {str(row["asset_id"]): row for row in rows}
    for aid in candidate_ids:
        row = by_id.get(aid)
        if row is None:
            continue
        s11 = decode_f32(row["s11_db"])
        s21 = decode_f32(row["s21_db"])
        if not s11 and not s21:
            continue
        return {
            "asset_id": str(row["asset_id"]),
            "n_ports": int(row["n_ports"]),
            "f_min_ghz": float(row["f_min_ghz"]),
            "f_max_ghz": float(row["f_max_ghz"]),
            "n_points": int(row["n_points"]),
            "n_bins": int(row["n_bins"]),
            "s11_db": s11,
            "s21_db": s21,
            "meta": _parse_json(row["meta_json"], {}),
        }
    return None


def _finite_polyline_segments(
    freqs_ghz: list[float],
    values_db: list[float],
    *,
    x_map: Any,
    y_map: Any,
) -> list[str]:
    segments: list[str] = []
    cur: list[str] = []
    for f, v in zip(freqs_ghz, values_db, strict=False):
        if math.isfinite(f) and math.isfinite(v):
            cur.append(f"{x_map(f):.2f},{y_map(v):.2f}")
        else:
            if len(cur) >= 2:
                segments.append(" ".join(cur))
            cur = []
    if len(cur) >= 2:
        segments.append(" ".join(cur))
    return segments


def _render_svg_summary(sig: dict[str, Any], template: str) -> str:
    """Render a standalone zero-CDN SVG plot of S11 (dB) and S21 (dB) vs frequency."""
    width, height = 720, 400
    left, right, top, bottom = 70, 30, 48, 56
    plot_w = width - left - right
    plot_h = height - top - bottom

    f_min = float(sig["f_min_ghz"])
    f_max = float(sig["f_max_ghz"])
    if f_max <= f_min:
        f_max = f_min + 1.0

    s11 = sig.get("s11_db") or []
    s21 = sig.get("s21_db") or []
    n_bins = max(len(s11), len(s21), 2)
    step = (f_max - f_min) / (n_bins - 1) if n_bins > 1 else 1.0
    freqs = [f_min + i * step for i in range(n_bins)]

    finite_vals = [float(v) for v in (*s11, *s21) if math.isfinite(v)]
    if finite_vals:
        y_lo_raw = min(finite_vals)
        y_hi_raw = max(finite_vals)
        y_min = math.floor((y_lo_raw - 2.0) / 5.0) * 5.0
        y_max = math.ceil((y_hi_raw + 2.0) / 5.0) * 5.0
        if y_max <= y_min:
            y_max = y_min + 10.0
    else:
        y_min, y_max = -40.0, 0.0

    def x_map(freq: float) -> float:
        return left + ((freq - f_min) / (f_max - f_min)) * plot_w

    def y_map(val_db: float) -> float:
        return top + ((y_max - val_db) / (y_max - y_min)) * plot_h

    title_text = f"{template} — S-Parameters ({sig['asset_id']})"
    desc_text = (
        f"Derived plot from resampled float32 waveform signature {sig['asset_id']} "
        f"({f_min:g}–{f_max:g} GHz). Not a solver result."
    )

    lines: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label={xml_quoteattr(title_text)}>',
        f"  <title>{xml_escape(title_text)}</title>",
        f"  <desc>{xml_escape(desc_text)}</desc>",
        f'  <rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'  <text x="{width / 2:.1f}" y="26" text-anchor="middle" font-family="sans-serif" font-size="14" font-weight="bold" fill="#1e293b">{xml_escape(title_text)}</text>',
    ]

    # Grid lines & ticks
    n_ticks = 5
    for i in range(n_ticks + 1):
        frac = i / n_ticks
        gx = left + frac * plot_w
        fv = f_min + frac * (f_max - f_min)
        lines.append(f'  <line x1="{gx:.2f}" y1="{top}" x2="{gx:.2f}" y2="{top + plot_h}" stroke="#e2e8f0" stroke-width="1"/>')
        lines.append(f'  <text x="{gx:.2f}" y="{top + plot_h + 20}" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#475569">{xml_escape(f"{fv:.2f}")}</text>')

        gy = top + frac * plot_h
        yv = y_max - frac * (y_max - y_min)
        lines.append(f'  <line x1="{left}" y1="{gy:.2f}" x2="{left + plot_w}" y2="{gy:.2f}" stroke="#e2e8f0" stroke-width="1"/>')
        lines.append(f'  <text x="{left - 8}" y="{gy + 4:.2f}" text-anchor="end" font-family="sans-serif" font-size="11" fill="#475569">{xml_escape(f"{yv:.1f}")}</text>')

    # Plot frame
    lines.append(f'  <rect x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="none" stroke="#334155" stroke-width="1.2"/>')

    # Polylines
    legend_items: list[tuple[str, str]] = []
    if s11:
        f11 = freqs[: len(s11)]
        for pts_str in _finite_polyline_segments(f11, s11, x_map=x_map, y_map=y_map):
            lines.append(f'  <polyline fill="none" stroke="#2563eb" stroke-width="2" points="{pts_str}"/>')
        legend_items.append(("S11 (dB)", "#2563eb"))
    if s21:
        f21 = freqs[: len(s21)]
        for pts_str in _finite_polyline_segments(f21, s21, x_map=x_map, y_map=y_map):
            lines.append(f'  <polyline fill="none" stroke="#dc2626" stroke-width="2" stroke-dasharray="6,3" points="{pts_str}"/>')
        legend_items.append(("S21 (dB)", "#dc2626"))

    # Axis labels
    lines.append(
        f'  <text x="{left + plot_w / 2:.1f}" y="{height - 14}" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#1e293b">Frequency (GHz)</text>'
    )
    lines.append(
        f'  <text x="18" y="{top + plot_h / 2:.1f}" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#1e293b" transform="rotate(-90 18 {top + plot_h / 2:.1f})">Magnitude (dB)</text>'
    )

    # Legend
    lx = left + plot_w - 150
    ly = top + 16
    for idx, (label, color) in enumerate(legend_items):
        cy = ly + idx * 18
        dash = ' stroke-dasharray="6,3"' if "S21" in label else ""
        lines.append(f'  <line x1="{lx}" y1="{cy}" x2="{lx + 20}" y2="{cy}" stroke="{color}" stroke-width="2"{dash}/>')
        lines.append(f'  <text x="{lx + 26}" y="{cy + 4}" font-family="sans-serif" font-size="11" fill="#1e293b">{xml_escape(label)}</text>')

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _render_latex_tables(
    template: str,
    points: list[dict[str, Any]],
    wf_rows: list[dict[str, Any]],
    sensitivities: list[dict[str, Any]],
) -> str:
    """Render IEEE-ready ``\\begin{tabular}`` tables with escaped LaTeX special characters."""
    blocks: list[str] = []
    tpl_esc = escape_latex(template)

    if points:
        rows_tex = []
        for pt in points[:10]:
            pareto_flag = "Yes" if pt.get("on_pareto") else "No"
            rows_tex.append(
                " & ".join(
                    [
                        escape_latex(pt["asset_id"]),
                        escape_latex(pt.get("run_id") or "-"),
                        escape_latex(pt.get("fidelity_tier") or "-"),
                        escape_latex(_fmt_num(pt.get("cost"), 4)),
                        escape_latex(_fmt_num(pt.get("s11_max_db"), 2)),
                        escape_latex(_fmt_num(pt.get("s21_min_db"), 2)),
                        escape_latex(pareto_flag),
                    ]
                )
                + r" \\"
            )
        blocks.append(
            "\n".join(
                [
                    r"\begin{table}[t]",
                    r"\centering",
                    rf"\caption{{Best Recorded Operating Points for {tpl_esc} (Derived Summary, Not a Solver Result)}}",
                    r"\begin{tabular}{lllcrrr}",
                    r"\hline",
                    r"Asset ID & Run ID & Tier & Cost & $S_{11,\max}$ (dB) & $S_{21,\min}$ (dB) & Pareto \\",
                    r"\hline",
                    *rows_tex,
                    r"\hline",
                    r"\end{tabular}",
                    r"\end{table}",
                ]
            )
        )

    if wf_rows:
        rows_tex = []
        for wf in wf_rows[:10]:
            rows_tex.append(
                " & ".join(
                    [
                        escape_latex(wf["asset_id"]),
                        escape_latex(_fmt_num(wf.get("f_res_ghz"), 4)),
                        escape_latex(_fmt_num(wf.get("s11_min_db"), 2)),
                        escape_latex(_fmt_num(wf.get("fbw_10db_pct"), 2)),
                        escape_latex(_fmt_num(wf.get("q_loaded"), 2)),
                        escape_latex(_fmt_num(wf.get("s21_ripple_db"), 2)),
                    ]
                )
                + r" \\"
            )
        blocks.append(
            "\n".join(
                [
                    r"\begin{table}[t]",
                    r"\centering",
                    rf"\caption{{Derived Waveform Features for {tpl_esc}}}",
                    r"\begin{tabular}{lrrrrr}",
                    r"\hline",
                    r"Asset ID & $f_{\mathrm{res}}$ (GHz) & $S_{11,\min}$ (dB) & FBW$_{10\mathrm{dB}}$ (\%) & $Q_L$ & Ripple (dB) \\",
                    r"\hline",
                    *rows_tex,
                    r"\hline",
                    r"\end{tabular}",
                    r"\end{table}",
                ]
            )
        )

    if sensitivities:
        rows_tex = []
        for sens in sensitivities[:10]:
            rows_tex.append(
                " & ".join(
                    [
                        escape_latex(sens["param"]),
                        escape_latex(_fmt_num(sens.get("score"), 4)),
                        escape_latex(sens.get("method") or "-"),
                        escape_latex(sens.get("target") or "-"),
                        escape_latex(sens["asset_id"]),
                    ]
                )
                + r" \\"
            )
        blocks.append(
            "\n".join(
                [
                    r"\begin{table}[t]",
                    r"\centering",
                    rf"\caption{{Sensitivity Ranking for {tpl_esc}}}",
                    r"\begin{tabular}{lrlll}",
                    r"\hline",
                    r"Parameter & Score & Method & Target & Asset ID \\",
                    r"\hline",
                    *rows_tex,
                    r"\hline",
                    r"\end{tabular}",
                    r"\end{table}",
                ]
            )
        )

    if not blocks:
        blocks.append(
            "\n".join(
                [
                    r"\begin{table}[t]",
                    r"\centering",
                    rf"\caption{{Recorded Summary for {tpl_esc}}}",
                    r"\begin{tabular}{lr}",
                    r"\hline",
                    r"Metric & Count \\",
                    r"\hline",
                    rf"Points & {len(points)} \\",
                    rf"Waveform Summaries & {len(wf_rows)} \\",
                    rf"Sensitivities & {len(sensitivities)} \\",
                    r"\hline",
                    r"\end{tabular}",
                    r"\end{table}",
                ]
            )
        )

    return "\n\n".join(blocks) + "\n"


def _safe_write_files(
    out_dir: str | Path,
    payloads: dict[str, str],
) -> list[str]:
    """Safely write generated dossier artifacts into ``out_dir`` (UTF-8, LF-only).

    Rejects path traversal and symlink escapes leaving ``out_dir``.
    """
    raw_dir = Path(out_dir)
    if raw_dir.is_symlink():
        raise ValueError(f"out_dir must not be a symlink: {out_dir}")
    base = raw_dir.resolve()
    base.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    for filename, content in payloads.items():
        if "/" in filename or "\\" in filename or ".." in filename or Path(filename).is_absolute():
            raise ValueError(f"unsafe output filename rejected: {filename!r}")
        target = base / filename
        if target.is_symlink():
            raise ValueError(f"refusing to write through symlink: {target}")
        resolved = target.resolve()
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise ValueError(f"output path escapes out_dir: {target}") from exc
        with open(resolved, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        written.append(str(resolved))
    return written


def build_auto_dossier(
    store: Store,
    template: str,
    *,
    run_id: str | None = None,
    out_dir: str | Path | None = None,
    include_latex: bool = True,
    include_svg: bool = True,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Build an evidence-locked technical dossier for ``template``.

    Aggregates strictly recorded facts (real runs and Pareto-ranked operating
    points, derived waveform features, sensitivity rankings, active design
    notes, and matching troubleshooting rules) and verifies every cited asset
    through :func:`design_kb.citations.verify_citations`.
    """
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")
    clean_run_id = run_id.strip() if isinstance(run_id, str) and run_id.strip() else None

    points = _mark_pareto_points(
        _query_points(store, tpl, run_id=clean_run_id, allow_fake=allow_fake)
    )
    point_ids = [str(pt["asset_id"]) for pt in points]
    sparam_candidates = _linked_sparam_ids(
        store,
        tpl,
        run_id=clean_run_id,
        seed_ids=point_ids,
        allow_fake=allow_fake,
    )
    wf_rows = _query_waveform_features(store, sparam_candidates, limit=10)
    best_sig = _fetch_best_signature(store, sparam_candidates) if include_svg else None

    sensitivities = _top_sensitivities(store, tpl, limit=10)
    rules = _matching_rules(store, tpl, limit=12)
    notes = notes_for(store, template=tpl, limit=20)

    # Collect unique citations with genuine verbatim quotes and optional file path checks.
    claims: list[dict[str, Any]] = []
    seen_cite: set[str] = set()

    def _add_cite(asset_id: str, claim_text: str, preferred: str | None = None) -> None:
        if not asset_id or asset_id in seen_cite:
            return
        seen_cite.add(asset_id)
        asset = store.get_asset(asset_id)
        entry: dict[str, Any] = {
            "asset_id": asset_id,
            "claim": claim_text,
            "quote": _verbatim_quote_for(asset, preferred),
        }
        files = (asset or {}).get("files") or []
        if files and isinstance(files[0], dict) and files[0].get("rel_path"):
            entry["expected_path"] = str(files[0]["rel_path"])
        claims.append(entry)

    for pt in points:
        pref = f"cost: {pt['cost']}" if pt.get("cost") is not None else None
        _add_cite(str(pt["asset_id"]), f"Operating point {pt['asset_id']}", pref)
    for wf in wf_rows:
        _add_cite(str(wf["asset_id"]), f"Waveform features for {wf['asset_id']}")
    if best_sig is not None:
        _add_cite(str(best_sig["asset_id"]), f"Waveform signature plot for {best_sig['asset_id']}")
    for sens in sensitivities:
        _add_cite(str(sens["asset_id"]), f"Sensitivity ranking ({sens['param']})", sens.get("target"))
    for rule in rules:
        _add_cite(str(rule["asset_id"]), f"Rule {rule['rule_id'] or rule['title']}", rule.get("description"))
    for note in notes:
        for ev in note.get("evidence") or []:
            aid = str(ev.get("asset_id") or "")
            if aid and aid not in seen_cite:
                seen_cite.add(aid)
                asset = store.get_asset(aid)
                entry = {
                    "asset_id": aid,
                    "claim": f"Design note {note['note_id']}: {note['claim']}",
                    "quote": str(ev.get("quote") or _verbatim_quote_for(asset)),
                }
                files = (asset or {}).get("files") or []
                if files and isinstance(files[0], dict) and files[0].get("rel_path"):
                    entry["expected_path"] = str(files[0]["rel_path"])
                claims.append(entry)

    verification = verify_citations(store, claims)
    citation_certificate: dict[str, Any] = {
        "total": verification["total"],
        "verified": verification["verified"],
        "failed": verification["failed"],
        "all_ok": verification["failed"] == 0,
        "ratio": verification["ratio"],
        "items": verification["items"],
    }

    # Build Markdown dossier
    md: list[str] = [
        f"# Auto-Dossier: {tpl}",
        "",
        "> Derived summary assembled strictly from recorded library artifacts "
        "(`derived=True`, `not_a_solver_result=True`).",
        "",
        "## Summary",
        "",
        f"- **Template**: `{tpl}`",
        f"- **Run filter**: `{clean_run_id or 'all'}`",
        f"- **Include fake tier**: `{allow_fake}`",
        f"- **Recorded points**: {len(points)} ({sum(1 for p in points if p.get('on_pareto'))} Pareto-front)",
        f"- **Waveform feature rows**: {len(wf_rows)}",
        f"- **Sensitivity rankings**: {len(sensitivities)}",
        f"- **Active design notes**: {len(notes)}",
        f"- **Matching rules**: {len(rules)}",
        f"- **Citation certificate**: {citation_certificate['verified']}/{citation_certificate['total']} verified (`all_ok={citation_certificate['all_ok']}`)",
        "",
        "## Best Operating Points",
        "",
    ]

    if points:
        md.append("| Asset ID | Run ID | Tier | Cost | S11 max (dB) | S21 min (dB) | Pareto | Citation |")
        md.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for pt in points[:20]:
            aid = str(pt["asset_id"])
            md.append(
                f"| `{_md_cell(aid)}` | `{_md_cell(pt.get('run_id') or '-')}` "
                f"| {_md_cell(pt.get('fidelity_tier') or '-')} "
                f"| {_fmt_num(pt.get('cost'), 4)} "
                f"| {_fmt_num(pt.get('s11_max_db'), 2)} "
                f"| {_fmt_num(pt.get('s21_min_db'), 2)} "
                f"| {'Yes' if pt.get('on_pareto') else 'No'} "
                f"| [cite: {aid}] |"
            )
    else:
        md.append("_No matching recorded operating points found._")

    md.extend(["", "## Waveform Features", ""])
    if wf_rows:
        md.append("| Asset ID | f_res (GHz) | S11 min (dB) | FBW 10dB (%) | Q_L | S21 ripple (dB) | Citation |")
        md.append("| --- | --- | --- | --- | --- | --- | --- |")
        for wf in wf_rows:
            aid = str(wf["asset_id"])
            md.append(
                f"| `{_md_cell(aid)}` | {_fmt_num(wf.get('f_res_ghz'), 4)} "
                f"| {_fmt_num(wf.get('s11_min_db'), 2)} "
                f"| {_fmt_num(wf.get('fbw_10db_pct'), 2)} "
                f"| {_fmt_num(wf.get('q_loaded'), 2)} "
                f"| {_fmt_num(wf.get('s21_ripple_db'), 2)} "
                f"| [cite: {aid}] |"
            )
    else:
        md.append("_No linked waveform feature summaries recorded._")

    if include_svg and best_sig is not None:
        md.extend(
            [
                "",
                f"Waveform summary SVG generated from signature `{best_sig['asset_id']}` [cite: {best_sig['asset_id']}].",
            ]
        )

    md.extend(["", "## Sensitivity Ranking", ""])
    if sensitivities:
        md.append("| Parameter | Score | Method | Target | Citation |")
        md.append("| --- | --- | --- | --- | --- |")
        for sens in sensitivities:
            aid = str(sens["asset_id"])
            md.append(
                f"| `{_md_cell(sens['param'])}` | {_fmt_num(sens.get('score'), 4)} "
                f"| {_md_cell(sens.get('method') or '-')} "
                f"| {_md_cell(sens.get('target') or '-')} "
                f"| [cite: {aid}] |"
            )
    else:
        md.append("_No matching sensitivity rankings recorded._")

    md.extend(["", "## Active Design Notes", ""])
    if notes:
        for note in notes:
            ev_tags = " ".join(
                f"[cite: {ev['asset_id']}]" for ev in (note.get("evidence") or []) if ev.get("asset_id")
            )
            band_str = f" ({note['scope_band']})" if note.get("scope_band") else ""
            md.append(f"- **{note['note_id']}**{band_str}: {note['claim']} {ev_tags}".rstrip())
    else:
        md.append("_No active approved design notes for this template._")

    md.extend(["", "## Troubleshooting Rules", ""])
    if rules:
        for rule in rules:
            aid = str(rule["asset_id"])
            label = rule.get("rule_id") or rule.get("title") or aid
            desc = rule.get("description") or rule.get("title") or ""
            formula = f" (`{rule['formula']}`)" if rule.get("formula") else ""
            md.append(f"- **{label}**: {desc}{formula} [cite: {aid}]")
    else:
        md.append("_No matching troubleshooting rules found._")

    md.extend(["", "## Provenance / Citations", ""])
    if verification["items"]:
        for item in verification["items"]:
            status = "VERIFIED" if item["ok"] else f"FAILED ({item['reason']})"
            md.append(f"- [cite: {item['asset_id']}] — {status} — {item['claim']}")
    else:
        md.append("_No citations emitted._")

    markdown = "\n".join(md) + "\n"
    latex_tables = _render_latex_tables(tpl, points, wf_rows, sensitivities) if include_latex else ""
    svg_summary = _render_svg_summary(best_sig, tpl) if (include_svg and best_sig is not None) else None

    written_files: list[str] = []
    if out_dir is not None:
        payloads: dict[str, str] = {
            "dossier.md": markdown,
            "certificate.json": json.dumps(citation_certificate, ensure_ascii=False, indent=2) + "\n",
        }
        if include_latex and latex_tables:
            payloads["tables.tex"] = latex_tables
        if include_svg and svg_summary is not None:
            payloads["summary.svg"] = svg_summary
        written_files = _safe_write_files(out_dir, payloads)

    return {
        "template": tpl,
        "run_id": clean_run_id,
        "markdown": markdown,
        "latex_tables": latex_tables,
        "svg_summary": svg_summary,
        "citation_certificate": citation_certificate,
        "written_files": written_files,
        "n_points": len(points),
        "n_rules": len(rules),
        "n_notes": len(notes),
        "derived": True,
        "not_a_solver_result": True,
    }
