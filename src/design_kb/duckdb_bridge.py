"""Optional read-only DuckDB bridge for columnar ``design_facets`` analytics.

``duckdb`` is strictly optional and imported lazily only when requested. When
DuckDB is disabled, absent, or its SQLite extension cannot be loaded offline,
analytics fall back seamlessly to pure SQLite with ``backend="sqlite_fallback"``
and a factual ``fallback_reason``.

Every summary explicitly carries ``derived=True`` and
``not_a_solver_result=True``.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import re
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .store import Store

_ALLOWED_JOIN_KEYS: frozenset[str] = frozenset(
    {"template", "band", "substrate", "solver", "run_id", "asset_id"}
)
_MAX_EXTERNAL_COLUMNS = 20

_OPENEMS_EXPR = (
    "(LOWER(TRIM(COALESCE(solver, ''))) IN ('openems', 'fdtd') "
    "OR LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('openems', 'fdtd'))"
)
_MEASURED_EXPR = (
    "(LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('measured', 'vna') "
    "OR LOWER(TRIM(COALESCE(solver, ''))) IN ('measured', 'vna'))"
)
_HIGH_FID_EXPR = (
    f"({_MEASURED_EXPR} "
    "OR LOWER(TRIM(COALESCE(solver, ''))) IN ('hfss', 'cst', 'ads', 'sonnet', 'fem') "
    "OR LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('hfss', 'cst', 'ads', 'sonnet', 'fem'))"
)
_FAKE_EXPR = "LOWER(TRIM(COALESCE(fidelity_tier, ''))) = 'fake'"


def duckdb_available() -> bool:
    """Return ``True`` when the optional ``duckdb`` package can be located."""
    try:
        return importlib.util.find_spec("duckdb") is not None
    except (ImportError, ValueError):
        return False


def _duckdb_version() -> str | None:
    if not duckdb_available():
        return None
    try:
        import duckdb  # type: ignore[import-not-found]

        ver = getattr(duckdb, "__version__", None)
        return str(ver) if ver is not None else None
    except Exception:
        return None


def _norm_template_family(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _template_matches(candidate: str, requested: str) -> bool:
    req = _norm_template_family(requested)
    if not req:
        return True
    cand = _norm_template_family(candidate)
    if not cand:
        return False
    return cand == req or cand.startswith(req) or req.startswith(cand)


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _matching_raw_templates(store: Store, requested: str) -> list[str]:
    if not _table_exists(store, "design_facets"):
        return []
    if requested.strip() and not _norm_template_family(requested):
        return []
    rows = store.conn.execute("SELECT DISTINCT template FROM design_facets").fetchall()
    return [str(r[0]) for r in rows if _template_matches(str(r[0] or ""), requested)]


def _count_facets(store: Store) -> int:
    if not _table_exists(store, "design_facets"):
        return 0
    row = store.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()
    return int(row[0]) if row else 0


def _escape_sql_literal(value: str) -> str:
    return value.replace("'", "''")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return num if math.isfinite(num) else None


def _open_duckdb_with_sqlite(db_path: Path, *, allow_install: bool = False) -> Any:
    import duckdb  # type: ignore[import-not-found]

    conn = duckdb.connect(":memory:")
    try:
        try:
            conn.execute("LOAD sqlite")
        except Exception:
            if not allow_install:
                raise
            conn.execute("INSTALL sqlite")
            conn.execute("LOAD sqlite")
        escaped_path = _escape_sql_literal(db_path.resolve().as_posix())
        conn.execute(f"ATTACH '{escaped_path}' AS dkb (TYPE SQLITE, READ_ONLY)")
        return conn
    except Exception:
        conn.close()
        raise


def _resolve_store_db_path(store: Store) -> Path | None:
    for attr_name in ("db_path", "path"):
        attr = getattr(store, attr_name, None)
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


def _source_db_fingerprint(db_path: Path, facet_count: int) -> dict[str, Any]:
    st = db_path.stat()
    raw = f"{db_path.resolve().as_posix()}|{st.st_size}|{st.st_mtime_ns}|{int(facet_count)}"
    return {
        "db_size": int(st.st_size),
        "db_mtime_ns": int(st.st_mtime_ns),
        "facet_count": int(facet_count),
        "fingerprint": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def _resolve_persistent_duckdb_path(
    store: Store,
    *,
    analytics_dir: str | Path | None = None,
    persistent_path: str | Path | None = None,
) -> Path | None:
    if persistent_path is not None:
        return Path(persistent_path)
    if analytics_dir is not None:
        return Path(analytics_dir) / "facets.duckdb"
    db_path = _resolve_store_db_path(store)
    if db_path is None:
        return None
    return db_path.parent / "analytics" / "facets.duckdb"


def sync_persistent_analytics(
    store: Store,
    analytics_dir: str | Path | None = None,
    *,
    persistent_path: str | Path | None = None,
    export_parquet: bool = True,
    force: bool = False,
    allow_install: bool = False,
) -> dict[str, Any]:
    """Materialize ``design_facets`` into an optional persistent DuckDB file + Parquet snapshot.

    Uses a deterministic source fingerprint (``db_size``, ``db_mtime_ns``, ``facet_count``)
    so repeated calls skip redundant rebuilds when the SQLite library has not changed.
    Falls back honestly with ``backend="sqlite_fallback"`` when ``duckdb`` is absent,
    the store is in-memory, or the target directory is not writable.
    """
    if not _table_exists(store, "design_facets"):
        return {
            "synced": False,
            "skipped_unchanged": False,
            "backend": "sqlite_fallback",
            "fallback_reason": "missing design_facets table",
            "persistent_path": None,
            "parquet_path": None,
            "row_count": 0,
            "derived": True,
            "not_a_solver_result": True,
        }
    row_count = _count_facets(store)
    if not duckdb_available():
        return {
            "synced": False,
            "skipped_unchanged": False,
            "backend": "sqlite_fallback",
            "fallback_reason": "duckdb not installed",
            "persistent_path": None,
            "parquet_path": None,
            "row_count": row_count,
            "derived": True,
            "not_a_solver_result": True,
        }
    db_path = _resolve_store_db_path(store)
    if db_path is None:
        return {
            "synced": False,
            "skipped_unchanged": False,
            "backend": "sqlite_fallback",
            "fallback_reason": "in-memory or unavailable database path",
            "persistent_path": None,
            "parquet_path": None,
            "row_count": row_count,
            "derived": True,
            "not_a_solver_result": True,
        }
    target_duck = _resolve_persistent_duckdb_path(
        store, analytics_dir=analytics_dir, persistent_path=persistent_path
    )
    if target_duck is None:
        return {
            "synced": False,
            "skipped_unchanged": False,
            "backend": "sqlite_fallback",
            "fallback_reason": "unable to resolve persistent analytics path",
            "persistent_path": None,
            "parquet_path": None,
            "row_count": row_count,
            "derived": True,
            "not_a_solver_result": True,
        }
    state_path = target_duck.parent / "sync_state.json"
    parquet_path = target_duck.parent / "design_facets.parquet"
    fp_info = _source_db_fingerprint(db_path, row_count)
    if not force and target_duck.is_file() and state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if isinstance(state, dict) and state.get("fingerprint") == fp_info["fingerprint"]:
            pq_ok = (not export_parquet) or parquet_path.is_file()
            if pq_ok:
                return {
                    "synced": False,
                    "skipped_unchanged": True,
                    "backend": "duckdb_persistent",
                    "fallback_reason": None,
                    "persistent_path": str(target_duck),
                    "parquet_path": str(parquet_path) if parquet_path.is_file() else None,
                    "row_count": row_count,
                    "fingerprint": fp_info["fingerprint"],
                    "derived": True,
                    "not_a_solver_result": True,
                }
    try:
        import duckdb  # type: ignore[import-not-found]

        target_duck.parent.mkdir(parents=True, exist_ok=True)
        conn = duckdb.connect(str(target_duck))
        try:
            try:
                conn.execute("LOAD sqlite")
            except Exception:
                if not allow_install:
                    raise
                conn.execute("INSTALL sqlite")
                conn.execute("LOAD sqlite")
            escaped_sqlite = _escape_sql_literal(db_path.resolve().as_posix())
            conn.execute(f"ATTACH '{escaped_sqlite}' AS dkb (TYPE SQLITE, READ_ONLY)")
            conn.execute("CREATE OR REPLACE TABLE design_facets AS SELECT * FROM dkb.design_facets")
            pq_written: str | None = None
            if export_parquet:
                escaped_pq = _escape_sql_literal(parquet_path.resolve().as_posix())
                conn.execute(f"COPY design_facets TO '{escaped_pq}' (FORMAT PARQUET)")
                pq_written = str(parquet_path)
            conn.execute("DETACH dkb")
        finally:
            conn.close()
        state_payload = {
            **fp_info,
            "row_count": row_count,
            "persistent_path": str(target_duck),
            "parquet_path": pq_written,
            "synced_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        state_path.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")
        return {
            "synced": True,
            "skipped_unchanged": False,
            "backend": "duckdb_persistent",
            "fallback_reason": None,
            "persistent_path": str(target_duck),
            "parquet_path": pq_written,
            "row_count": row_count,
            "fingerprint": fp_info["fingerprint"],
            "derived": True,
            "not_a_solver_result": True,
        }
    except Exception as exc:
        return {
            "synced": False,
            "skipped_unchanged": False,
            "backend": "sqlite_fallback",
            "fallback_reason": str(exc),
            "persistent_path": None,
            "parquet_path": None,
            "row_count": row_count,
            "derived": True,
            "not_a_solver_result": True,
        }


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
    if not _table_exists(store, "design_facets"):
        return {
            "backend": "sqlite_fallback",
            "fallback_reason": fallback_reason,
            "template_filter": template,
            "total_facets": 0,
            "templates": [],
            "fidelity_tiers": {},
            "derived": True,
            "not_a_solver_result": True,
        }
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


def _duckdb_facet_analytics_from_conn(
    conn: Any,
    *,
    table_ref: str,
    backend_name: str,
    template: str | None = None,
) -> dict[str, Any]:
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
        f"FROM {table_ref} {where_sql} "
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
        f"FROM {table_ref} {where_sql} "
        "GROUP BY tpl, tier "
        "ORDER BY tpl ASC, tier ASC",
        params,
    ).fetchall()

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
        "backend": backend_name,
        "fallback_reason": None,
        "template_filter": template,
        "total_facets": total_facets,
        "templates": templates,
        "fidelity_tiers": dict(sorted(overall_tiers.items())),
        "derived": True,
        "not_a_solver_result": True,
    }


def _duckdb_persistent_facet_analytics(
    duck_path: Path,
    *,
    template: str | None = None,
) -> dict[str, Any]:
    import duckdb  # type: ignore[import-not-found]

    conn = duckdb.connect(str(duck_path), read_only=True)
    try:
        return _duckdb_facet_analytics_from_conn(
            conn,
            table_ref="design_facets",
            backend_name="duckdb_persistent",
            template=template,
        )
    finally:
        conn.close()


def _duckdb_facet_analytics(
    db_path: Path,
    *,
    template: str | None = None,
    allow_install: bool = False,
) -> dict[str, Any]:
    conn = _open_duckdb_with_sqlite(db_path, allow_install=allow_install)
    try:
        return _duckdb_facet_analytics_from_conn(
            conn,
            table_ref="dkb.design_facets",
            backend_name="duckdb",
            template=template,
        )
    finally:
        conn.close()


def facet_analytics_summary(
    store: Store,
    *,
    use_duckdb: bool = False,
    template: str | None = None,
    min_rows_for_duckdb: int = 0,
    auto_route: bool = False,
    allow_install: bool = False,
    analytics_dir: str | Path | None = None,
    persistent_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compute per-template facet counts, feasibility rates, quantiles, and tiers.

    Checks an optional persistent DuckDB file first when ``use_duckdb=True`` and
    present, then falls back to an in-memory DuckDB read-only SQLite attach, and
    finally to pure SQLite with a factual ``fallback_reason``.
    """
    if not _table_exists(store, "design_facets"):
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason="missing design_facets table"
        )
    if not use_duckdb:
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason="use_duckdb is False"
        )
    if not duckdb_available():
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason="duckdb not installed"
        )
    if min_rows_for_duckdb > 0:
        row_count = _count_facets(store)
        if row_count < min_rows_for_duckdb:
            return _sqlite_facet_analytics(
                store,
                template=template,
                fallback_reason=f"below_duckdb_threshold:{row_count}<{min_rows_for_duckdb}",
            )
    if persistent_path is not None or analytics_dir is not None:
        duck_file = _resolve_persistent_duckdb_path(
            store, analytics_dir=analytics_dir, persistent_path=persistent_path
        )
        if duck_file is not None and duck_file.is_file():
            try:
                return _duckdb_persistent_facet_analytics(duck_file, template=template)
            except Exception:
                pass
    db_path = _resolve_store_db_path(store)
    if db_path is None:
        return _sqlite_facet_analytics(
            store,
            template=template,
            fallback_reason="in-memory or unavailable database path",
        )
    try:
        if allow_install:
            return _duckdb_facet_analytics(
                db_path, template=template, allow_install=True
            )
        return _duckdb_facet_analytics(db_path, template=template)
    except Exception as exc:
        return _sqlite_facet_analytics(
            store, template=template, fallback_reason=str(exc)
        )


def _gap_filter_clauses(
    matched_tpls: list[str] | None,
    *,
    allow_fake: bool,
) -> tuple[list[str], list[Any], list[str], list[Any]]:
    scope_clauses: list[str] = []
    scope_params: list[Any] = []
    if matched_tpls is not None:
        marks = ",".join("?" * len(matched_tpls))
        scope_clauses.append(f"template IN ({marks})")
        scope_params.extend(matched_tpls)
    active_clauses = list(scope_clauses)
    active_params = list(scope_params)
    if not allow_fake:
        active_clauses.append(f"NOT ({_FAKE_EXPR})")
    return scope_clauses, scope_params, active_clauses, active_params


def _sqlite_knowledge_gap_agg(
    store: Store,
    *,
    tpl_filter: str,
    matched_tpls: list[str] | None,
    allow_fake: bool,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    if not _table_exists(store, "design_facets"):
        return {
            "rows": [],
            "n_real_facets": 0,
            "n_excluded_fake": 0,
            "backend": "sqlite_fallback",
            "fallback_reason": fallback_reason,
            "template_filter": tpl_filter or None,
            "derived": True,
            "not_a_solver_result": True,
        }
    scope_clauses, scope_params, active_clauses, active_params = _gap_filter_clauses(
        matched_tpls, allow_fake=allow_fake
    )
    if allow_fake:
        n_excluded_fake = 0
    else:
        fake_clauses = [*scope_clauses, _FAKE_EXPR]
        fake_sql = f"SELECT COUNT(*) FROM design_facets WHERE {' AND '.join(fake_clauses)}"
        n_excluded_fake = int(store.conn.execute(fake_sql, scope_params).fetchone()[0])

    where_sql = f"WHERE {' AND '.join(active_clauses)}" if active_clauses else ""
    n_real_facets = int(
        store.conn.execute(
            f"SELECT COUNT(*) FROM design_facets {where_sql}", active_params
        ).fetchone()[0]
    )
    matrix_sql = f"""
        SELECT
            COALESCE(NULLIF(TRIM(template), ''), '(unspecified)') AS tpl,
            COALESCE(NULLIF(TRIM(band), ''), '(unspecified)') AS bnd,
            COALESCE(NULLIF(TRIM(substrate), ''), '(unspecified)') AS sub,
            COUNT(*) AS total_real,
            SUM(CASE WHEN {_OPENEMS_EXPR} THEN 1 ELSE 0 END) AS openems_count,
            SUM(CASE WHEN {_HIGH_FID_EXPR} THEN 1 ELSE 0 END) AS high_fidelity_count,
            SUM(CASE WHEN {_MEASURED_EXPR} THEN 1 ELSE 0 END) AS measured_count,
            SUM(CASE WHEN feasible = 1 THEN 1 ELSE 0 END) AS feasible_count
        FROM design_facets
        {where_sql}
        GROUP BY tpl, bnd, sub
        ORDER BY total_real DESC, tpl ASC, bnd ASC, sub ASC
    """
    raw_rows = store.conn.execute(matrix_sql, active_params).fetchall()
    rows = [
        {
            "tpl": str(r["tpl"]),
            "bnd": str(r["bnd"]),
            "sub": str(r["sub"]),
            "total_real": int(r["total_real"] or 0),
            "openems_count": int(r["openems_count"] or 0),
            "high_fidelity_count": int(r["high_fidelity_count"] or 0),
            "measured_count": int(r["measured_count"] or 0),
            "feasible_count": int(r["feasible_count"] or 0),
        }
        for r in raw_rows
    ]
    return {
        "rows": rows,
        "n_real_facets": n_real_facets,
        "n_excluded_fake": n_excluded_fake,
        "backend": "sqlite_fallback",
        "fallback_reason": fallback_reason,
        "template_filter": tpl_filter or None,
        "derived": True,
        "not_a_solver_result": True,
    }


def _duckdb_knowledge_gap_agg_exec(
    db_path: Path,
    *,
    tpl_filter: str,
    matched_tpls: list[str] | None,
    allow_fake: bool,
    allow_install: bool = False,
) -> dict[str, Any]:
    scope_clauses, scope_params, active_clauses, active_params = _gap_filter_clauses(
        matched_tpls, allow_fake=allow_fake
    )
    conn = _open_duckdb_with_sqlite(db_path, allow_install=allow_install)
    try:
        if allow_fake:
            n_excluded_fake = 0
        else:
            fake_clauses = [*scope_clauses, _FAKE_EXPR]
            fake_sql = (
                f"SELECT COUNT(*) FROM dkb.design_facets WHERE {' AND '.join(fake_clauses)}"
            )
            n_excluded_fake = int(conn.execute(fake_sql, scope_params).fetchone()[0])

        where_sql = f"WHERE {' AND '.join(active_clauses)}" if active_clauses else ""
        n_real_facets = int(
            conn.execute(
                f"SELECT COUNT(*) FROM dkb.design_facets {where_sql}", active_params
            ).fetchone()[0]
        )
        matrix_sql = f"""
            SELECT
                COALESCE(NULLIF(TRIM(template), ''), '(unspecified)') AS tpl,
                COALESCE(NULLIF(TRIM(band), ''), '(unspecified)') AS bnd,
                COALESCE(NULLIF(TRIM(substrate), ''), '(unspecified)') AS sub,
                COUNT(*) AS total_real,
                SUM(CASE WHEN {_OPENEMS_EXPR} THEN 1 ELSE 0 END) AS openems_count,
                SUM(CASE WHEN {_HIGH_FID_EXPR} THEN 1 ELSE 0 END) AS high_fidelity_count,
                SUM(CASE WHEN {_MEASURED_EXPR} THEN 1 ELSE 0 END) AS measured_count,
                SUM(CASE WHEN feasible IS NOT NULL AND CAST(feasible AS INTEGER) = 1 THEN 1 ELSE 0 END) AS feasible_count
            FROM dkb.design_facets
            {where_sql}
            GROUP BY tpl, bnd, sub
            ORDER BY total_real DESC, tpl ASC, bnd ASC, sub ASC
        """
        raw_rows = conn.execute(matrix_sql, active_params).fetchall()
    finally:
        conn.close()

    rows = [
        {
            "tpl": str(r[0]),
            "bnd": str(r[1]),
            "sub": str(r[2]),
            "total_real": int(r[3] or 0),
            "openems_count": int(r[4] or 0),
            "high_fidelity_count": int(r[5] or 0),
            "measured_count": int(r[6] or 0),
            "feasible_count": int(r[7] or 0),
        }
        for r in raw_rows
    ]
    return {
        "rows": rows,
        "n_real_facets": n_real_facets,
        "n_excluded_fake": n_excluded_fake,
        "backend": "duckdb",
        "fallback_reason": None,
        "template_filter": tpl_filter or None,
        "derived": True,
        "not_a_solver_result": True,
    }


def duckdb_knowledge_gap_agg(
    store: Store,
    *,
    template: str | None = None,
    allow_fake: bool = False,
    use_duckdb: bool = True,
    min_rows_for_duckdb: int = 10_000,
    auto_route: bool = True,
    allow_install: bool = False,
) -> dict[str, Any]:
    """Aggregate ``(template, band, substrate)`` coverage counts for knowledge-gap analysis.

    Matches the exact SQL semantics of ``knowledge_gap.analyze_knowledge_gaps``.
    Uses DuckDB read-only SQLite attach when enabled, installed, file-backed, and
    above ``min_rows_for_duckdb`` (unless ``auto_route=False``); otherwise falls
    back transparently to pure SQLite with identical row schema.
    """
    tpl_filter = (template or "").strip()
    if not _table_exists(store, "design_facets"):
        return _sqlite_knowledge_gap_agg(
            store,
            tpl_filter=tpl_filter,
            matched_tpls=None,
            allow_fake=allow_fake,
            fallback_reason="missing design_facets table",
        )
    matched_tpls: list[str] | None = None
    if tpl_filter:
        matched_tpls = _matching_raw_templates(store, tpl_filter)
        if not matched_tpls:
            return {
                "rows": [],
                "n_real_facets": 0,
                "n_excluded_fake": 0,
                "backend": "sqlite_fallback",
                "fallback_reason": "no_matching_templates",
                "template_filter": tpl_filter,
                "derived": True,
                "not_a_solver_result": True,
            }

    if not use_duckdb:
        return _sqlite_knowledge_gap_agg(
            store,
            tpl_filter=tpl_filter,
            matched_tpls=matched_tpls,
            allow_fake=allow_fake,
            fallback_reason="use_duckdb is False",
        )
    if not duckdb_available():
        return _sqlite_knowledge_gap_agg(
            store,
            tpl_filter=tpl_filter,
            matched_tpls=matched_tpls,
            allow_fake=allow_fake,
            fallback_reason="duckdb not installed",
        )
    db_path = _resolve_store_db_path(store)
    if db_path is None:
        return _sqlite_knowledge_gap_agg(
            store,
            tpl_filter=tpl_filter,
            matched_tpls=matched_tpls,
            allow_fake=allow_fake,
            fallback_reason="in-memory or unavailable database path",
        )
    if auto_route and min_rows_for_duckdb > 0:
        row_count = _count_facets(store)
        if row_count < min_rows_for_duckdb:
            return _sqlite_knowledge_gap_agg(
                store,
                tpl_filter=tpl_filter,
                matched_tpls=matched_tpls,
                allow_fake=allow_fake,
                fallback_reason=f"below_duckdb_threshold:{row_count}<{min_rows_for_duckdb}",
            )
    try:
        return _duckdb_knowledge_gap_agg_exec(
            db_path,
            tpl_filter=tpl_filter,
            matched_tpls=matched_tpls,
            allow_fake=allow_fake,
            allow_install=allow_install,
        )
    except Exception as exc:
        return _sqlite_knowledge_gap_agg(
            store,
            tpl_filter=tpl_filter,
            matched_tpls=matched_tpls,
            allow_fake=allow_fake,
            fallback_reason=str(exc),
        )


def _resolve_external_format(ext_path: Path, file_format: str) -> str:
    fmt = (file_format or "auto").strip().lower()
    if fmt == "auto":
        suffix = ext_path.suffix.lower()
        if suffix in {".parquet", ".pq"}:
            return "parquet"
        if suffix == ".csv":
            return "csv"
        raise ValueError(
            f"Unsupported external file suffix {suffix!r} for {ext_path.name!r}; "
            "expected .parquet, .pq, or .csv"
        )
    if fmt in {"parquet", "pq"}:
        return "parquet"
    if fmt == "csv":
        return "csv"
    raise ValueError(
        f"Unsupported file_format {file_format!r}; expected 'auto', 'parquet', or 'csv'"
    )


def _sqlite_csv_cross_query(
    store: Store,
    ext_path: Path,
    *,
    join_key: str,
    limit: int,
    fallback_reason: str | None,
) -> dict[str, Any]:
    if _table_exists(store, "design_facets"):
        rows_sql = store.conn.execute(
            f"SELECT {join_key}, feasible, s11_min_db FROM design_facets "
            f"WHERE {join_key} IS NOT NULL"
        ).fetchall()
    else:
        rows_sql = []

    facet_agg: dict[str, dict[str, Any]] = {}
    for key_raw, feas, s11 in rows_sql:
        key_val = str(key_raw)
        bucket = facet_agg.setdefault(
            key_val,
            {"facet_count": 0, "evaluated_count": 0, "feasible_count": 0, "s11_vals": []},
        )
        bucket["facet_count"] += 1
        if feas is not None:
            bucket["evaluated_count"] += 1
            if int(feas) != 0:
                bucket["feasible_count"] += 1
        if s11 is not None:
            fv = float(s11)
            if math.isfinite(fv):
                bucket["s11_vals"].append(fv)

    reserved_cols = {
        join_key,
        "facet_count",
        "evaluated_count",
        "feasible_count",
        "s11_min_db_min",
        "s11_min_db_median",
        "s11_min_db_max",
    }
    joined: list[dict[str, Any]] = []
    out_columns: list[str] = [
        join_key,
        "facet_count",
        "evaluated_count",
        "feasible_count",
        "s11_min_db_min",
        "s11_min_db_median",
        "s11_min_db_max",
    ]
    with ext_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = list(reader.fieldnames or [])
        if join_key not in fieldnames:
            raise ValueError(
                f"External CSV missing join_key column {join_key!r}; available: {fieldnames}"
            )
        extra_cols = [c for c in fieldnames if c != join_key][:_MAX_EXTERNAL_COLUMNS]
        alias_map: list[tuple[str, str]] = []
        for col in extra_cols:
            alias = f"ext_{col}" if col in reserved_cols else col
            alias_map.append((col, alias))
            out_columns.append(alias)

        for csv_row in reader:
            raw_k = csv_row.get(join_key)
            if raw_k is None:
                continue
            key_val = str(raw_k)
            bucket = facet_agg.get(key_val)
            if bucket is None:
                continue
            stats = _summary_stats(bucket["s11_vals"])
            item: dict[str, Any] = {
                join_key: key_val,
                "facet_count": int(bucket["facet_count"]),
                "evaluated_count": int(bucket["evaluated_count"]),
                "feasible_count": int(bucket["feasible_count"]),
                "s11_min_db_min": stats["min"],
                "s11_min_db_median": stats["median"],
                "s11_min_db_max": stats["max"],
            }
            for src_col, alias in alias_map:
                item[alias] = csv_row.get(src_col)
            joined.append(item)

    joined.sort(key=lambda r: (-int(r["facet_count"]), str(r[join_key])))
    joined = joined[:limit]
    return {
        "backend": "sqlite_csv_fallback",
        "fallback_reason": fallback_reason,
        "external_path": str(ext_path),
        "file_format": "csv",
        "join_key": join_key,
        "columns": out_columns,
        "row_count": len(joined),
        "rows": joined,
        "derived": True,
        "not_a_solver_result": True,
    }


def _duckdb_cross_query(
    db_path: Path,
    ext_path: Path,
    *,
    fmt: str,
    join_key: str,
    limit: int,
    allow_install: bool = False,
) -> dict[str, Any]:
    reader_fn = "read_parquet" if fmt == "parquet" else "read_csv_auto"
    ext_arg = ext_path.resolve().as_posix()
    conn = _open_duckdb_with_sqlite(db_path, allow_install=allow_install)
    try:
        desc_rows = conn.execute(
            f"DESCRIBE SELECT * FROM {reader_fn}(?)", [ext_arg]
        ).fetchall()
        ext_cols = [str(r[0]) for r in desc_rows]
        if join_key not in ext_cols:
            raise ValueError(
                f"External {fmt} missing join_key column {join_key!r}; available: {ext_cols}"
            )
        reserved_cols = {
            join_key,
            "facet_count",
            "evaluated_count",
            "feasible_count",
            "s11_min_db_min",
            "s11_min_db_median",
            "s11_min_db_max",
        }
        extra_cols = [c for c in ext_cols if c != join_key][:_MAX_EXTERNAL_COLUMNS]
        extra_select_parts: list[str] = []
        for col in extra_cols:
            alias = f"ext_{col}" if col in reserved_cols else col
            extra_select_parts.append(f"e.{_quote_ident(col)} AS {_quote_ident(alias)}")
        extra_select_sql = (
            ", " + ", ".join(extra_select_parts) if extra_select_parts else ""
        )
        quoted_join = _quote_ident(join_key)
        query_sql = f"""
            WITH facet_agg AS (
                SELECT
                    CAST({quoted_join} AS VARCHAR) AS join_key_val,
                    COUNT(*) AS facet_count,
                    COUNT(feasible) AS evaluated_count,
                    COALESCE(SUM(CASE WHEN feasible IS NOT NULL AND CAST(feasible AS INTEGER) != 0 THEN 1 ELSE 0 END), 0) AS feasible_count,
                    MIN(s11_min_db) AS s11_min_db_min,
                    MEDIAN(s11_min_db) AS s11_min_db_median,
                    MAX(s11_min_db) AS s11_min_db_max
                FROM dkb.design_facets
                WHERE {quoted_join} IS NOT NULL
                GROUP BY CAST({quoted_join} AS VARCHAR)
            )
            SELECT
                f.join_key_val AS {quoted_join},
                f.facet_count,
                f.evaluated_count,
                f.feasible_count,
                f.s11_min_db_min,
                f.s11_min_db_median,
                f.s11_min_db_max{extra_select_sql}
            FROM {reader_fn}(?) AS e
            INNER JOIN facet_agg AS f
                ON CAST(e.{quoted_join} AS VARCHAR) = f.join_key_val
            ORDER BY f.facet_count DESC, f.join_key_val ASC
            LIMIT ?
        """
        cur = conn.execute(query_sql, [ext_arg, int(limit)])
        out_columns = [str(desc[0]) for desc in (cur.description or ())]
        raw_rows = cur.fetchall()
    finally:
        conn.close()

    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        item: dict[str, Any] = {}
        for col, val in zip(out_columns, raw, strict=True):
            if col in {"s11_min_db_min", "s11_min_db_median", "s11_min_db_max"}:
                item[col] = _round_or_none(val)
            elif col in {"facet_count", "evaluated_count", "feasible_count"}:
                item[col] = int(val or 0)
            else:
                item[col] = _json_safe(val)
        rows.append(item)

    return {
        "backend": "duckdb",
        "fallback_reason": None,
        "external_path": str(ext_path),
        "file_format": fmt,
        "join_key": join_key,
        "columns": out_columns,
        "row_count": len(rows),
        "rows": rows,
        "derived": True,
        "not_a_solver_result": True,
    }


def cross_query_external_table(
    store: Store,
    external_path: str | Path,
    *,
    join_key: str = "template",
    file_format: str = "auto",
    limit: int = 100,
    use_duckdb: bool = True,
    allow_install: bool = False,
) -> dict[str, Any]:
    """Perform a read-only join between ``design_facets`` and an external CSV/Parquet file.

    ``join_key`` is strictly validated against ``_ALLOWED_JOIN_KEYS`` to prevent
    SQL injection. Falls back to stdlib ``csv.DictReader`` for ``.csv`` files or
    returns a structured ``backend="unavailable"`` response for ``.parquet``
    when DuckDB is disabled or unavailable.
    """
    if join_key not in _ALLOWED_JOIN_KEYS:
        raise ValueError(
            f"Unsupported join_key {join_key!r}; allowed: {sorted(_ALLOWED_JOIN_KEYS)}"
        )
    ext_path = Path(external_path)
    if not ext_path.exists():
        raise FileNotFoundError(f"External file not found: {ext_path}")
    if not ext_path.is_file():
        raise ValueError(f"External path is not a regular file: {ext_path}")
    fmt = _resolve_external_format(ext_path, file_format)
    row_limit = max(1, min(int(limit), 10_000))

    fallback_reason: str | None = None
    if not use_duckdb:
        fallback_reason = "use_duckdb is False"
    elif not duckdb_available():
        fallback_reason = "duckdb not installed"
    else:
        db_path = _resolve_store_db_path(store)
        if db_path is None:
            fallback_reason = "in-memory or unavailable database path"
        else:
            try:
                return _duckdb_cross_query(
                    db_path,
                    ext_path,
                    fmt=fmt,
                    join_key=join_key,
                    limit=row_limit,
                    allow_install=allow_install,
                )
            except ValueError:
                raise
            except Exception as exc:
                fallback_reason = str(exc)

    if fmt == "csv":
        return _sqlite_csv_cross_query(
            store,
            ext_path,
            join_key=join_key,
            limit=row_limit,
            fallback_reason=fallback_reason,
        )
    return {
        "backend": "unavailable",
        "fallback_reason": fallback_reason,
        "external_path": str(ext_path),
        "file_format": fmt,
        "join_key": join_key,
        "columns": [],
        "row_count": 0,
        "rows": [],
        "derived": True,
        "not_a_solver_result": True,
    }


def benchmark_duckdb_vs_sqlite(
    store: Store,
    *,
    template: str | None = None,
    warmup: bool = False,
    allow_install: bool = False,
) -> dict[str, Any]:
    """Benchmark facet analytics aggregation on SQLite vs optional DuckDB."""
    row_count = _count_facets(store)
    has_duckdb = duckdb_available()
    version = _duckdb_version() if has_duckdb else None

    t0 = time.perf_counter()
    sqlite_rep = _sqlite_facet_analytics(store, template=template)
    sqlite_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    sqlite_total = int(sqlite_rep["total_facets"])

    cold_ms: float | None = None
    warm_ms: float | None = None
    speedup_cold: float | None = None
    speedup_warm: float | None = None
    duckdb_total: int | None = None
    counts_match: bool | None = None
    duckdb_error: str | None = None

    db_path = _resolve_store_db_path(store)
    if not has_duckdb:
        duckdb_error = "duckdb not installed"
        recommendation = "Use SQLite (optional duckdb package is not installed)."
    elif db_path is None:
        duckdb_error = "in-memory or unavailable database path"
        recommendation = "Use SQLite (database is in-memory or file path is unavailable)."
    else:
        try:
            t1 = time.perf_counter()
            duck_rep = _duckdb_facet_analytics(
                db_path, template=template, allow_install=allow_install
            )
            cold_ms = round((time.perf_counter() - t1) * 1000.0, 3)
            duckdb_total = int(duck_rep["total_facets"])
            counts_match = sqlite_total == duckdb_total
            if cold_ms > 0:
                speedup_cold = round(sqlite_ms / cold_ms, 3)
            if warmup:
                t2 = time.perf_counter()
                duck_rep_warm = _duckdb_facet_analytics(
                    db_path, template=template, allow_install=allow_install
                )
                warm_ms = round((time.perf_counter() - t2) * 1000.0, 3)
                duckdb_total = int(duck_rep_warm["total_facets"])
                counts_match = counts_match and (sqlite_total == duckdb_total)
                if warm_ms > 0:
                    speedup_warm = round(sqlite_ms / warm_ms, 3)

            ref_ms = warm_ms if warm_ms is not None else cold_ms
            if ref_ms is not None and ref_ms < sqlite_ms:
                ratio = round(sqlite_ms / ref_ms, 2) if ref_ms > 0 else None
                recommendation = (
                    f"DuckDB was faster ({ref_ms} ms vs SQLite {sqlite_ms} ms, "
                    f"{ratio}x) on {row_count} row(s)."
                )
            else:
                recommendation = (
                    f"Prefer SQLite for {row_count} row(s) "
                    f"(SQLite {sqlite_ms} ms vs DuckDB {ref_ms} ms)."
                )
        except Exception as exc:
            duckdb_error = str(exc)
            recommendation = f"Use SQLite (DuckDB benchmark failed: {exc})."

    return {
        "row_count": row_count,
        "template_filter": template,
        "duckdb_available": has_duckdb,
        "duckdb_version": version,
        "sqlite_ms": sqlite_ms,
        "cold_ms": cold_ms,
        "warm_ms": warm_ms,
        "speedup_cold": speedup_cold,
        "speedup_warm": speedup_warm,
        "sqlite_total": sqlite_total,
        "duckdb_total": duckdb_total,
        "counts_match": counts_match,
        "duckdb_error": duckdb_error,
        "recommendation": recommendation,
        "derived": True,
        "not_a_solver_result": True,
    }
