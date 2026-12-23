"""Standardized public/synthetic engineering asset tables (Schema v14, pure stdlib).

Manages four read-friendly reference tables:
- ``substrates_dispersion``: nominal dielectric & dispersion parameters
- ``stackups``: layered PCB/RF stackup definitions aligned with StackupIR
- ``vendor_components``: generic/synthetic passive & active RF component specs
- ``pdk_tech_nodes``: public open-source & synthetic BEOL/PDK reference nodes

All built-in seed entries are strictly public textbook/open-PDK nominal values
or explicitly tagged synthetic demo records (zero private or NDA data). All
query results explicitly mark ``derived=True``, ``not_a_solver_result=True``,
and ``is_health_verdict=False``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from .store import Store

SCHEMA_VERSION = "dkb.engineering_assets.v1"

_PUBLIC_SUBSTRATES: tuple[dict[str, Any], ...] = (
    {
        "substrate_id": "sub_fr4_generic",
        "name": "FR-4 (generic)",
        "vendor": "generic_reference",
        "er_nominal": 4.4,
        "tan_delta_nominal": 0.02,
        "ref_freq_ghz": 1.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 1.2,
        "thickness_min_mm": 0.1,
        "thickness_max_mm": 3.2,
        "notes": "Textbook nominal FR-4 glass-epoxy laminate parameters.",
        "source_ref": "textbook_nominal:ipc_generic_fr4",
        "license_or_origin": "textbook_reference",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_ro4350b",
        "name": "RO4350B",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 3.48,
        "tan_delta_nominal": 0.0037,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.6,
        "thickness_min_mm": 0.101,
        "thickness_max_mm": 1.524,
        "notes": "Public datasheet design Dk (10 GHz) for hydrocarbon/ceramic laminate.",
        "source_ref": "public_datasheet_nominal:ro4350b",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_ro4003c",
        "name": "RO4003C",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 3.38,
        "tan_delta_nominal": 0.0027,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.5,
        "thickness_min_mm": 0.203,
        "thickness_max_mm": 1.524,
        "notes": "Public datasheet design Dk (10 GHz) low-loss woven glass laminate.",
        "source_ref": "public_datasheet_nominal:ro4003c",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_rt5880",
        "name": "RT/duroid 5880",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 2.2,
        "tan_delta_nominal": 0.0009,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.3,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 3.175,
        "notes": "Public datasheet nominal PTFE microfiber composite (mmWave reference).",
        "source_ref": "public_datasheet_nominal:rt5880",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_alumina_995",
        "name": "Alumina 99.5%",
        "vendor": "generic_reference",
        "er_nominal": 9.8,
        "tan_delta_nominal": 0.0002,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.15,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 1.27,
        "notes": "Textbook thin-film ceramic substrate nominal parameters.",
        "source_ref": "textbook_nominal:alumina_995",
        "license_or_origin": "textbook_reference",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_hr_si",
        "name": "High-Resistivity Silicon",
        "vendor": "generic_reference",
        "er_nominal": 11.7,
        "tan_delta_nominal": 0.001,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "debye",
        "roughness_rq_um": 0.05,
        "thickness_min_mm": 0.1,
        "thickness_max_mm": 0.725,
        "notes": "Synthetic high-resistivity silicon reference for mmWave/IC demos.",
        "source_ref": "synthetic_demo:hr_si",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_PUBLIC_STACKUPS: tuple[dict[str, Any], ...] = (
    {
        "stackup_id": "stk_2l_fr4_ms",
        "name": "2-Layer FR-4 Microstrip (1.6 mm)",
        "layer_count": 2,
        "total_thickness_mm": 1.67,
        "layers": [
            {"name": "L1_TOP", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "CORE_FR4", "kind": "dielectric", "thickness_mm": 1.6, "substrate_id": "sub_fr4_generic"},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
        ],
        "freq_min_ghz": 0.1,
        "freq_max_ghz": 6.0,
        "notes": "Standard synthetic 2-layer microstrip teaching stackup.",
        "source_ref": "synthetic_demo:stk_2l_fr4",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "stackup_id": "stk_4l_ro4350b_hybrid",
        "name": "4-Layer RO4350B/FR-4 Hybrid RF Stackup",
        "layer_count": 4,
        "total_thickness_mm": 1.54,
        "layers": [
            {"name": "L1_RF", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "DIEL_RF", "kind": "dielectric", "thickness_mm": 0.254, "substrate_id": "sub_ro4350b"},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "CORE_FR4", "kind": "dielectric", "thickness_mm": 0.9, "substrate_id": "sub_fr4_generic"},
            {"name": "L3_PWR", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "PP_FR4", "kind": "dielectric", "thickness_mm": 0.246, "substrate_id": "sub_fr4_generic"},
            {"name": "L4_BOT", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
        ],
        "freq_min_ghz": 1.0,
        "freq_max_ghz": 40.0,
        "notes": "Hybrid 4-layer RF carrier reference stackup compatible with StackupIR.",
        "source_ref": "synthetic_demo:stk_4l_ro4350b_hybrid",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "stackup_id": "stk_6l_hs_sipi",
        "name": "6-Layer High-Speed SI/PI Reference Stackup",
        "layer_count": 6,
        "total_thickness_mm": 1.2,
        "layers": [
            {"name": "L1_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D1", "kind": "dielectric", "thickness_mm": 0.127, "substrate_id": "sub_ro4003c"},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D2", "kind": "dielectric", "thickness_mm": 0.25, "substrate_id": "sub_ro4003c"},
            {"name": "L3_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D3", "kind": "dielectric", "thickness_mm": 0.236, "substrate_id": "sub_fr4_generic"},
            {"name": "L4_PWR", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D4", "kind": "dielectric", "thickness_mm": 0.25, "substrate_id": "sub_ro4003c"},
            {"name": "L5_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D5", "kind": "dielectric", "thickness_mm": 0.127, "substrate_id": "sub_ro4003c"},
            {"name": "L6_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
        ],
        "freq_min_ghz": 0.01,
        "freq_max_ghz": 56.0,
        "notes": "Synthetic 6-layer 112G/224G channel and PDN demonstration stackup.",
        "source_ref": "synthetic_demo:stk_6l_hs_sipi",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_PUBLIC_COMPONENTS: tuple[dict[str, Any], ...] = (
    {
        "component_id": "cmp_cap_0402_1pf_ref",
        "part_number": "REF-CAP-0402-1P0",
        "vendor": "generic_reference",
        "category": "capacitor",
        "package": "0402",
        "nominal_value": 1.0,
        "nominal_unit": "pF",
        "srf_ghz": 8.5,
        "parasitics": {"esr_ohm": 0.12, "esl_nh": 0.35},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 20.0]},
        "notes": "Synthetic 0402 RF MLCC lumped equivalent for matching/PDN tests.",
        "source_ref": "synthetic_demo:cmp_cap_0402_1pf",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_ind_0402_2n2_ref",
        "part_number": "REF-IND-0402-2N2",
        "vendor": "generic_reference",
        "category": "inductor",
        "package": "0402",
        "nominal_value": 2.2,
        "nominal_unit": "nH",
        "srf_ghz": 9.2,
        "parasitics": {"dcr_ohm": 0.15, "cp_pf": 0.09},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 18.0]},
        "notes": "Synthetic 0402 RF inductor lumped equivalent for L-match tests.",
        "source_ref": "synthetic_demo:cmp_ind_0402_2n2",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_res_0402_100r_ref",
        "part_number": "REF-RES-0402-100R",
        "vendor": "generic_reference",
        "category": "resistor",
        "package": "0402",
        "nominal_value": 100.0,
        "nominal_unit": "Ohm",
        "srf_ghz": 15.0,
        "parasitics": {"esl_nh": 0.18, "cp_pf": 0.04},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.01, 20.0]},
        "notes": "Synthetic Wilkinson isolation resistor reference model.",
        "source_ref": "synthetic_demo:cmp_res_0402_100r",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_lna_mmwave_ref",
        "part_number": "REF-LNA-28G-DEMO",
        "vendor": "generic_reference",
        "category": "amplifier",
        "package": "QFN-16",
        "nominal_value": 18.0,
        "nominal_unit": "dB",
        "srf_ghz": None,
        "parasitics": {"nf_db": 2.4, "iip3_dbm": -5.0, "p1db_dbm": -15.0},
        "sparam_summary": {"n_ports": 2, "band_ghz": [24.0, 32.0]},
        "notes": "Synthetic 28 GHz LNA link-budget placeholder.",
        "source_ref": "synthetic_demo:cmp_lna_28g",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_PUBLIC_PDK_NODES: tuple[dict[str, Any], ...] = (
    {
        "node_id": "pdk_ihp_sg13g2_open",
        "name": "IHP SG13G2 (Open PDK Summary)",
        "foundry": "IHP (open PDK)",
        "process_family": "SiGe BiCMOS 130nm",
        "top_metal_thickness_um": 3.0,
        "top_metal_sigma_s_m": 3.7e7,
        "min_line_width_um": 1.0,
        "min_spacing_um": 1.0,
        "beol_stack": [
            {"layer": "TopMetal2", "thickness_um": 3.0, "material": "aluminum"},
            {"layer": "TopMetal1", "thickness_um": 2.0, "material": "aluminum"},
        ],
        "notes": "Publicly documented open-PDK BEOL nominal summary (Apache-2.0 compatible reference).",
        "source_ref": "open_pdk_summary:ihp_sg13g2",
        "license_or_origin": "open_pdk_public_summary",
        "is_synthetic": 0,
    },
    {
        "node_id": "pdk_sky130_open",
        "name": "Sky130 (Open PDK Summary)",
        "foundry": "SkyWater (open PDK)",
        "process_family": "CMOS 130nm",
        "top_metal_thickness_um": 1.26,
        "top_metal_sigma_s_m": 3.5e7,
        "min_line_width_um": 1.6,
        "min_spacing_um": 1.6,
        "beol_stack": [
            {"layer": "met5", "thickness_um": 1.26, "material": "aluminum"},
            {"layer": "met4", "thickness_um": 0.845, "material": "aluminum"},
        ],
        "notes": "Publicly documented open-PDK BEOL nominal summary.",
        "source_ref": "open_pdk_summary:sky130",
        "license_or_origin": "open_pdk_public_summary",
        "is_synthetic": 0,
    },
    {
        "node_id": "pdk_generic_cmos_28nm_demo",
        "name": "Generic 28nm RF CMOS (Synthetic Demo)",
        "foundry": "generic_reference",
        "process_family": "RF CMOS 28nm (synthetic)",
        "top_metal_thickness_um": 3.4,
        "top_metal_sigma_s_m": 5.8e7,
        "min_line_width_um": 0.5,
        "min_spacing_um": 0.5,
        "beol_stack": [
            {"layer": "RDL_CU", "thickness_um": 3.4, "material": "copper"},
            {"layer": "AP_CU", "thickness_um": 2.0, "material": "copper"},
        ],
        "notes": "Synthetic illustrative 28nm BEOL node; NOT derived from any foundry PDK.",
        "source_ref": "synthetic_demo:generic_cmos_28nm",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _wrap_result(table: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "table": table,
        "count": len(rows),
        "rows": rows,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def seed_public_engineering_assets(store: Store) -> dict[str, Any]:
    """Idempotently seed the 4 Schema v14 tables with public/synthetic reference records."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    counts: dict[str, int] = {}

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO substrates_dispersion (
            substrate_id, name, vendor, er_nominal, tan_delta_nominal, ref_freq_ghz,
            dispersion_model, roughness_rq_um, thickness_min_mm, thickness_max_mm,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["substrate_id"], r["name"], r["vendor"], r["er_nominal"], r["tan_delta_nominal"],
                r["ref_freq_ghz"], r["dispersion_model"], r["roughness_rq_um"],
                r["thickness_min_mm"], r["thickness_max_mm"], r["notes"],
                r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_SUBSTRATES
        ],
    )
    counts["substrates_dispersion"] = len(_PUBLIC_SUBSTRATES)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO stackups (
            stackup_id, name, layer_count, total_thickness_mm, layers_json,
            freq_min_ghz, freq_max_ghz, notes, source_ref, license_or_origin,
            is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["stackup_id"], r["name"], int(r["layer_count"]), r["total_thickness_mm"],
                json.dumps(r["layers"], ensure_ascii=False), r["freq_min_ghz"], r["freq_max_ghz"],
                r["notes"], r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_STACKUPS
        ],
    )
    counts["stackups"] = len(_PUBLIC_STACKUPS)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO vendor_components (
            component_id, part_number, vendor, category, package, nominal_value,
            nominal_unit, srf_ghz, parasitics_json, sparam_summary_json,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["component_id"], r["part_number"], r["vendor"], r["category"], r["package"],
                r["nominal_value"], r["nominal_unit"], r["srf_ghz"],
                json.dumps(r["parasitics"], ensure_ascii=False),
                json.dumps(r["sparam_summary"], ensure_ascii=False),
                r["notes"], r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_COMPONENTS
        ],
    )
    counts["vendor_components"] = len(_PUBLIC_COMPONENTS)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO pdk_tech_nodes (
            node_id, name, foundry, process_family, top_metal_thickness_um,
            top_metal_sigma_s_m, min_line_width_um, min_spacing_um, beol_stack_json,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["node_id"], r["name"], r["foundry"], r["process_family"],
                r["top_metal_thickness_um"], r["top_metal_sigma_s_m"],
                r["min_line_width_um"], r["min_spacing_um"],
                json.dumps(r["beol_stack"], ensure_ascii=False), r["notes"],
                r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_PDK_NODES
        ],
    )
    counts["pdk_tech_nodes"] = len(_PUBLIC_PDK_NODES)
    store.conn.commit()
    return {
        "schema": SCHEMA_VERSION,
        "seeded": counts,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def query_substrates(
    store: Store,
    *,
    name: str | None = None,
    dispersion_model: str | None = None,
    er_min: float | None = None,
    er_max: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "substrates_dispersion"):
        return _wrap_result("substrates_dispersion", [])
    clauses: list[str] = []
    params: list[Any] = []
    if name and name.strip():
        clauses.append("LOWER(name) LIKE ?")
        params.append(f"%{name.strip().lower()}%")
    if dispersion_model and dispersion_model.strip():
        clauses.append("LOWER(dispersion_model) = ?")
        params.append(dispersion_model.strip().lower())
    if er_min is not None:
        clauses.append("er_nominal >= ?")
        params.append(float(er_min))
    if er_max is not None:
        clauses.append("er_nominal <= ?")
        params.append(float(er_max))
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM substrates_dispersion {where_sql} ORDER BY er_nominal ASC, name ASC LIMIT ?",
        params,
    ).fetchall()
    rows = [dict(r) | {"is_synthetic": bool(r["is_synthetic"])} for r in raw]
    return _wrap_result("substrates_dispersion", rows)


def query_stackups(
    store: Store,
    *,
    layer_count: int | None = None,
    freq_ghz: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "stackups"):
        return _wrap_result("stackups", [])
    clauses: list[str] = []
    params: list[Any] = []
    if layer_count is not None:
        clauses.append("layer_count = ?")
        params.append(int(layer_count))
    if freq_ghz is not None:
        clauses.append("freq_min_ghz <= ? AND freq_max_ghz >= ?")
        params.extend([float(freq_ghz), float(freq_ghz)])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM stackups {where_sql} ORDER BY layer_count ASC, name ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        try:
            item["layers"] = json.loads(item.pop("layers_json", "[]") or "[]")
        except (ValueError, TypeError):
            item["layers"] = []
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("stackups", rows)


def query_vendor_components(
    store: Store,
    *,
    category: str | None = None,
    vendor: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "vendor_components"):
        return _wrap_result("vendor_components", [])
    clauses: list[str] = []
    params: list[Any] = []
    if category and category.strip():
        clauses.append("LOWER(category) = ?")
        params.append(category.strip().lower())
    if vendor and vendor.strip():
        clauses.append("LOWER(vendor) LIKE ?")
        params.append(f"%{vendor.strip().lower()}%")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM vendor_components {where_sql} ORDER BY category ASC, part_number ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        for jcol, out_key in (("parasitics_json", "parasitics"), ("sparam_summary_json", "sparam_summary")):
            try:
                item[out_key] = json.loads(item.pop(jcol, "{}") or "{}")
            except (ValueError, TypeError):
                item[out_key] = {}
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("vendor_components", rows)


def query_pdk_tech_nodes(
    store: Store,
    *,
    name: str | None = None,
    foundry: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "pdk_tech_nodes"):
        return _wrap_result("pdk_tech_nodes", [])
    clauses: list[str] = []
    params: list[Any] = []
    if name and name.strip():
        clauses.append("LOWER(name) LIKE ?")
        params.append(f"%{name.strip().lower()}%")
    if foundry and foundry.strip():
        clauses.append("LOWER(foundry) LIKE ?")
        params.append(f"%{foundry.strip().lower()}%")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM pdk_tech_nodes {where_sql} ORDER BY name ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        try:
            item["beol_stack"] = json.loads(item.pop("beol_stack_json", "[]") or "[]")
        except (ValueError, TypeError):
            item["beol_stack"] = []
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("pdk_tech_nodes", rows)


def engineering_assets_summary(store: Store) -> dict[str, Any]:
    tables = (
        "substrates_dispersion",
        "stackups",
        "vendor_components",
        "pdk_tech_nodes",
    )
    counts: dict[str, int] = {}
    for tbl in tables:
        if _table_exists(store, tbl):
            row = store.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
            counts[tbl] = int(row[0]) if row else 0
        else:
            counts[tbl] = 0
    return {
        "schema": SCHEMA_VERSION,
        "counts": counts,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "engineering_assets_summary",
    "query_pdk_tech_nodes",
    "query_stackups",
    "query_substrates",
    "query_vendor_components",
    "seed_public_engineering_assets",
]
