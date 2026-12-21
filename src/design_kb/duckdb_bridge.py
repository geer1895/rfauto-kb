"""Optional read-only DuckDB bridge for columnar ``design_facets`` analytics.

``duckdb`` is strictly optional and imported lazily only when requested. When
DuckDB is disabled, absent, or its SQLite extension cannot be loaded offline,
analytics fall back seamlessly to pure SQLite with ``backend="sqlite_fallback"``
and a factual ``fallback_reason``.

Every summary explicitly carries ``derived=True`` and
``not_a_solver_result=True``.
"""

from __future__ import annotations

import importlib.util
import math
import statistics
from pathlib import Path
from typing import Any

from .store import Store


def duckdb_available() -> bool:
    """Return ``True`` when the optional ``duckdb`` package can be located."""
    try:
        return importlib.util.find_spec("duckdb") is not None
    except (ImportError, ValueError):
        return False


def _resolve_store_db_path(store: Store) -> Path | None:
    attr = getattr(store, "path", None)
    if attr:
        p = Path(str(attr))
        if str(p) != ":memory:" and p.is_file():
            return p
    try:
        rows = store.conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        name = str(row[1]) if len(row) > 1 else ""
        file_path = str(row[2]) if len(row) > 2 and row[2] else ""
        if name == "main" and file_path and file_path != ":memory:":
            p = Path(file_path)
            if p.is_file():
                return p
    return None


def _summary_stats(values: list[float]) -> dict[str, Any]:
    finite = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not finite:
        return {"min": None, "median": None, "max": None, "count": 0}
    return {
        "min": round(min(finite), 6),
        "median": round(float(statistics.median(finite)), 6),
        "max": round(max(finite), 6),
        "count": len(finite),
    }


def _round_or_none(value: Any, ndigits: int = 6) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return round(num, ndigits) if math.isfinite(num) else None


def _sqlite_facet_analytics(
    store: Store,
    *,
    template: str | None = None,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    params: list[Any] = []
    where_sql = ""
    if template is not None:
        where_sql = "WHERE template = ?"
        params.append(template)

    rows = store.conn.execute(
        "SELECT template, feasible, s11_min_db, s21_min_db, fidelity_tier "
        f"FROM design_facets {where_sql}",
        params,
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    overall_tiers: dict[str, int] = {}

    for row in rows:
        tpl = str(row["template"] or "")
        tier = str(row["fidelity_tier"] or "").strip() or "unspecified"
        overall_tiers[tier] = overall_tiers.get(tier, 0) + 1

        bucket = grouped.setdefault(
            tpl,
            {
                "count": 0,
                "evaluated_count": 0,
                "feasible_count": 0,
                "s11_vals": [],
                "s21_vals": [],
                "fidelity_tiers": {},
            },
        )
        bucket["count"] += 1
        bucket["fidelity_tiers"][tier] = bucket["fidelity_tiers"].get(tier, 0) + 1
        feasible = row["feasible"]
        if feasible is not None:
            bucket["evaluated_count"] += 1
            if int(feasible) != 0:
                bucket["feasible_count"] += 1
        s11 = row["s11_min_db"]
        if s11 is not None and math.isfinite(float(s11)):
            bucket["s11_vals"].append(float(s11))
        s21 = row["s21_min_db"]
        if s21 is not None and math.isfinite(float(s21)):
            bucket["s21_vals"].append(float(s21))

    templates: list[dict[str, Any]] = []
    for tpl, bucket in grouped.items():
        eval_n = int(bucket["evaluated_count"])
        feas_n = int(bucket["feasible_count"])
        templates.append({
            "template": tpl,
            "count": int(bucket["count"]),
            "evaluated_count": eval_n,
            "feasible_count": feas_n,
            "feasibility_rate": round(feas_n / eval_n, 4) if eval_n > 0 else None,
            "s11_min_db": _summary_stats(bucket["s11_vals"]),
            "s21_min_db": _summary_stats(bucket["s21_vals"]),
            "fidelity_tiers": dict(sorted(bucket["fidelity_tiers"].items())),
        })
    templates.sort(key=lambda item: (-item["count"], item["template"]))

    return {
        "backend": "sqlite_fallback",
        "fallback_reason": fallback_reason,
        "template_filter": template,
        "total_facets": len(rows),
        "templates": templates,
        "fidelity_tiers": dict(sorted(overall_tiers.items())),
        "derived": True,
        "not_a_solver_result": True,
    }


def _duckdb_facet_analytics(
    db_path: Path,
    *,
    template: str | None = None,
) -> dict[str, Any]:
    import duckdb  # type: ignore[import-not-found]

    escaped_path = str(db_path.resolve()).replace("'", "''")
    conn = duckdb.connect(":memory:")
    try:
        conn.execute("LOAD sqlite")
        conn.execute(f"ATTACH '{escaped_path}' AS dkb (TYPE SQLITE, READ_ONLY)")

        params: list[Any] = []
        where_sql = ""
        if template is not None:
            where_sql = "WHERE template = ?"
            params.append(template)

        agg_rows = conn.execute(
            "SELECT "
            "  COALESCE(template, '') AS tpl, "
            "  COUNT(*) AS cnt, "
            "  COUNT(feasible) AS eval_cnt, "
            "  COALESCE(SUM(CASE WHEN feasible IS NOT NULL AND feasible != 0 THEN 1 ELSE 0 END), 0) AS feas_cnt, "
            "  MIN(s11_min_db) AS s11_min, "
            "  MEDIAN(s11_min_db) AS s11_med, "
            "  MAX(s11_min_db) AS s11_max, "
            "  COUNT(s11_min_db) AS s11_cnt, "
            "  MIN(s21_min_db) AS s21_min, "
            "  MEDIAN(s21_min_db) AS s21_med, "
            "  MAX(s21_min_db) AS s21_max, "
            "  COUNT(s21_min_db) AS s21_cnt "
            f"FROM dkb.design_facets {where_sql} "
            "GROUP BY tpl "
            "ORDER BY cnt DESC, tpl ASC",
            params,
        ).fetchall()

        tier_rows = conn.execute(
            "SELECT "
            "  COALESCE(template, '') AS tpl, "
            "  CASE WHEN fidelity_tier IS NULL OR TRIM(fidelity_tier) = '' "
            "       THEN 'unspecified' ELSE TRIM(fidelity_tier) END AS tier, "
            "  COUNT(*) AS cnt "
            f"FROM dkb.design_facets {where_sql} "
            "GROUP BY tpl, tier "
            "ORDER BY tpl ASC, tier ASC",
            params,
        ).fetchall()
    finally:
        conn.close()

    tiers_by_tpl: dict[str, dict[str, int]] = {}
    overall_tiers: dict[str, int] = {}
    for tpl, tier, cnt in tier_rows:
        tpl_s = str(tpl)
        tier_s = str(tier)
        cnt_i = int(cnt)
        tiers_by_tpl.setdefault(tpl_s, {})[tier_s] = cnt_i
        overall_tiers[tier_s] = overall_tiers.get(tier_s, 0) + cnt_i

    templates: list[dict[str, Any]] = []
    total_facets = 0
    for row in agg_rows:
        (
            tpl,
            cnt,
            eval_cnt,
            feas_cnt,
            s11_min,
            s11_med,
            s11_max,
            s11_cnt,
            s21_min,
            s21_med,
            s21_max,
            s21_cnt,
        ) = row
        tpl_s = str(tpl)
        cnt_i = int(cnt)
        eval_i = int(eval_cnt)
        feas_i = int(feas_cnt)
        total_facets += cnt_i
        templates.append({
            "template": tpl_s,
            "count": cnt_i,
            "evaluated_count": eval_i,
            "feasible_count": feas_i,
            "feasibility_rate": round(feas_i / eval_i, 4) if eval_i > 0 else None,
            "s11_min_db": {
                "min": _round_or_none(s11_min),
                "median": _round_or_none(s11_med),
                "max": _round_or_none(s11_max),
                "count": int(s11_cnt),
            },
            "s21_min_db": {
                "min": _round_or_none(s21_min),
                "median": _round_or_none(s21_med),
                "max": _round_or_none(s21_max),
                "count": int(s21_cnt),
            },
            "fidelity_tiers": tiers_by_tpl.get(tpl_s, {}),
        })

    return {
        "backend": "duckdb",
        "fallback_reason": None,
        "template_filter": template,
        "total_facets": total_facets,
        "templates": templates,
        "fidelity_tiers": dict(sorted(overall_tiers.items())),
        "derived": True,
        "not_a_solver_result": True,
    }


def facet_analytics_summary(
    store: Store,
    *,
    use_duckdb: bool = False,
    template: str | None = None,
) -> dict[str, Any]:
    """Compute per-template facet counts, feasibility rates, quantiles, and tiers.

    Uses an in-memory DuckDB read-only SQLite attach when ``use_duckdb=True``
    and the optional ``duckdb`` package plus its SQLite extension are usable;
    otherwise falls back seamlessly to pure SQLite.
    """
    if not use_duckdb:
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason="use_duckdb is False"
        )
    if not duckdb_available():
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason="duckdb not installed"
        )
    db_path = _resolve_store_db_path(store)
    if db_path is None:
        return _sqlite_facet_analytics(
            store,
            template=template,
            fallback_reason="in-memory or unavailable database path",
        )
    try:
        return _duckdb_facet_analytics(db_path, template=template)
    except Exception as exc:
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason=str(exc)
        )
